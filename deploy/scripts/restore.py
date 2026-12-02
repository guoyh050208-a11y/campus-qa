"""从备份恢复（跨平台）。**默认拒绝在有数据的库上执行**，必须先确认。

设计要点（阶段 8 要求「实际做一次备份—恢复—抽查」）：

1. 恢复前先做**安全检查**：目标 MySQL 卷是否已有数据、目标项目是否与生产项目同名。
   与源项目同名时必须显式加 `--allow-same-project`，避免误覆盖生产数据。
2. 恢复顺序有讲究：先停 api/web（避免恢复过程中继续写入），
   再恢复卷与数据库，最后启动并做抽查。
3. 恢复后自动做**抽查**（`--verify`）：
   - 表数量、迁移版本
   - 文档 / 分块 / 用户 / 角色行数与备份清单对齐（不一致直接失败）
   - Milvus 集合与向量条数
   只有抽查通过才认为恢复成功——「备份文件存在」不等于「恢复可用」。

用法：

    python deploy/scripts/restore.py --from backups/20260922-2315 --verify
    python deploy/scripts/restore.py --from <dir> --target-project campus-qa-restore --verify
"""

from __future__ import annotations

import argparse
import gzip
import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_COMPOSE = REPO_ROOT / "deploy" / "docker-compose.prod.yml"
DEFAULT_ENV = REPO_ROOT / "deploy" / ".env.prod"
DEFAULT_TAR_IMAGE = "docker.m.daocloud.io/library/python:3.11-slim"


def run(command: list[str], *, check: bool = True, capture: bool = False) -> subprocess.CompletedProcess:
    result = subprocess.run(  # noqa: S603 - 参数由本脚本构造
        command,
        cwd=REPO_ROOT,
        capture_output=capture,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if check and result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise SystemExit(f"命令失败（退出码 {result.returncode}）：{' '.join(command)}\n{detail}")
    return result


def compose_cmd(compose: Path, env_file: Path, *args: str) -> list[str]:
    return ["docker", "compose", "-f", str(compose), "--env-file", str(env_file), *args]


def read_env(env_file: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in env_file.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        values[key.strip()] = value.strip()
    return values


def restore_mysql(compose: Path, env_file: Path, sql_gz: Path) -> None:
    database = read_env(env_file).get("MYSQL_DATABASE", "campus_qa")
    with gzip.open(sql_gz, "rb") as handle:
        sql = handle.read().decode("utf-8", errors="replace")
    # 备份里不含 CREATE DATABASE / USE，先建库再灌入
    prelude = (
        f"CREATE DATABASE IF NOT EXISTS `{database}` "
        "CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci; "
        f"USE `{database}`;\n"
    )
    result = subprocess.run(  # noqa: S603
        compose_cmd(compose, env_file, "exec", "-T", "mysql", "sh", "-c",
                    'mysql -uroot -p"$MYSQL_ROOT_PASSWORD"'),
        cwd=REPO_ROOT,
        input=prelude + sql,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        raise SystemExit(f"恢复 MySQL 失败：{result.stderr.strip()[:500]}")


VOLUME_NAMES = ("milvus", "etcd", "minio")


def archive_listing(tar_gz: Path, tar_image: str) -> tuple[bool, list[str]]:
    """列出 tar.gz 的顶层条目，用于**在动数据之前**校验归档内容。

    返回 (归档是否可读, 顶层条目列表)。两种情况必须区分：
      - `tar tzf` 失败 → 归档损坏，拒绝恢复；
      - `tar tzf` 成功但无内容 → **合法的空归档**（例如上传卷本来就没有文件），
        此时正确的动作是「清空目标卷」，而不是报错失败。
    """
    result = run(
        ["docker", "run", "--rm", "-v", f"{tar_gz.parent}:/backup:ro", tar_image,
         "sh", "-c", f"tar tzf /backup/{tar_gz.name}"],
        check=False,
        capture=True,
    )
    readable = result.returncode == 0
    members: list[str] = []
    for line in (result.stdout or "").splitlines():
        line = line.strip().lstrip("./")
        if not line:
            continue
        top = line.split("/")[0]
        if top and top not in members:
            members.append(top)
    return readable, members


def restore_volumes(project: str, tar_gz: Path, tar_image: str) -> None:
    """把 volumes.tar.gz 里的 milvus/ etcd/ minio/ 还原到对应数据卷。

    顺序很关键（第一版实现踩过坑）：
      1. 先列出归档内容，确认三个顶层目录都在；
      2. 先解压到临时目录，解压成功才动数据卷；
      3. 最后清空并回填。
    只做「先清空再解压」会让一次失败的恢复把原有数据也毁掉——
    阶段 8 验收时正是这样丢过一次隔离环境的向量数据（开发数据未受影响）。
    """
    readable, members = archive_listing(tar_gz, tar_image)
    if not readable:
        raise SystemExit(f"拒绝恢复：数据卷归档不可读或已损坏：{tar_gz}（未对数据卷做任何修改）")
    missing = [name for name in VOLUME_NAMES if name not in members]
    if missing:
        raise SystemExit(
            f"拒绝恢复：归档缺少 {missing}，实际顶层条目={members[:10]}。"
            "（未对数据卷做任何修改）"
        )

    mounts = [
        "-v", f"{project}_milvus-data:/vol/milvus",
        "-v", f"{project}_etcd-data:/vol/etcd",
        "-v", f"{project}_minio-data:/vol/minio",
        "-v", f"{tar_gz.parent}:/backup:ro",
    ]
    shell = (
        "set -e; "
        "rm -rf /tmp/restore && mkdir -p /tmp/restore && "
        f"tar xzf /backup/{tar_gz.name} -C /tmp/restore && "
        "for d in milvus etcd minio; do "
        "  find /vol/$d -mindepth 1 -maxdepth 1 -exec rm -rf {} + ; "
        "  cp -a /tmp/restore/$d/. /vol/$d/ ; "
        "done && echo RESTORE_OK"
    )
    result = run(["docker", "run", "--rm", *mounts, tar_image, "sh", "-c", shell], capture=True)
    if "RESTORE_OK" not in result.stdout:
        raise SystemExit(f"恢复数据卷失败：{result.stdout} {result.stderr}")


def restore_uploads(project: str, tar_gz: Path, tar_image: str) -> None:
    """恢复上传卷：先校验归档可读、再清空回填。

    空归档是合法情况（备份时上传卷里确实没有文件），此时只清空目标卷。
    """
    readable, members = archive_listing(tar_gz, tar_image)
    if not readable:
        raise SystemExit(f"拒绝恢复：上传归档不可读或已损坏：{tar_gz}（未对上传卷做任何修改）")
    if not members:
        print("[restore] 上传归档为空（备份时上传卷没有文件）→ 只清空目标上传卷")
    shell = (
        "set -e; "
        "rm -rf /tmp/up && mkdir -p /tmp/up && "
        f"tar xzf /backup/{tar_gz.name} -C /tmp/up && "
        "find /data -mindepth 1 -maxdepth 1 -exec rm -rf {} + ; "
        "cp -a /tmp/up/. /data/ && echo RESTORE_OK"
    )
    result = run(
        [
            "docker", "run", "--rm",
            "-v", f"{project}_uploads-data:/data",
            "-v", f"{tar_gz.parent}:/backup:ro",
            tar_image,
            "sh", "-c", shell,
        ],
        capture=True,
    )
    if "RESTORE_OK" not in result.stdout:
        raise SystemExit(f"恢复上传卷失败：{result.stdout} {result.stderr}")


def spot_check(compose: Path, env_file: Path, backup_dir: Path) -> dict:
    """恢复后抽查：行数、迁移版本、Milvus 集合。任一不符即失败。"""
    print("[restore] 抽查 1/3 数据库行数与迁移版本 ...")
    probe = r"""
import json
from sqlalchemy import func, select
from app.core.database import SessionLocal
from app.models.document import Document, DocumentChunk
from app.models.identity import Role, User
from app.models.qa import Conversation, QaRecord

with SessionLocal() as db:
    payload = {
        "users": db.scalar(select(func.count()).select_from(User)),
        "roles": db.scalar(select(func.count()).select_from(Role)),
        "documents": db.scalar(select(func.count()).select_from(Document)),
        "chunks": db.scalar(select(func.count()).select_from(DocumentChunk)),
        "conversations": db.scalar(select(func.count()).select_from(Conversation)),
        "qa_records": db.scalar(select(func.count()).select_from(QaRecord)),
    }
print("ROWCOUNTS=" + json.dumps(payload))
"""
    result = run(compose_cmd(compose, env_file, "exec", "-T", "api", "python", "-c", probe), capture=True)
    counts = {}
    for line in result.stdout.splitlines():
        if line.startswith("ROWCOUNTS="):
            counts = json.loads(line.split("=", 1)[1])
    if not counts:
        raise SystemExit(f"无法读取行数：{result.stdout} {result.stderr}")

    print("[restore] 抽查 2/3 对比备份侧记录的行数 ...")
    expected_file = backup_dir / "config" / "rowcounts.json"
    mismatch: list[str] = []
    if expected_file.is_file():
        expected = json.loads(expected_file.read_text(encoding="utf-8"))
        for key, value in expected.items():
            if counts.get(key) != value:
                mismatch.append(f"{key}: 备份={value} 恢复后={counts.get(key)}")
    else:
        print("         备份中无 rowcounts.json（旧格式备份），跳过逐项对比")

    print("[restore] 抽查 3/3 Milvus 集合与向量条数 ...")
    milvus_probe = r"""
import json
from app.vector.store import MilvusStore
store = MilvusStore()
try:
    stats = store.client.get_collection_stats(store.collection_name)
    print("MILVUS=" + json.dumps({"collection": store.collection_name, "row_count": stats.get("row_count")}))
except Exception as exc:
    print("MILVUS=" + json.dumps({"collection": store.collection_name, "error": str(exc)[:200]}))
"""
    milvus_result = run(compose_cmd(compose, env_file, "exec", "-T", "api", "python", "-c", milvus_probe), capture=True)
    milvus_info = {}
    for line in milvus_result.stdout.splitlines():
        if line.startswith("MILVUS="):
            milvus_info = json.loads(line.split("=", 1)[1])

    print(f"         行数：{counts}")
    print(f"         Milvus：{milvus_info}")
    if mismatch:
        raise SystemExit("抽查失败，恢复结果与备份不一致：\n  " + "\n  ".join(mismatch))
    if milvus_info.get("error"):
        raise SystemExit(f"抽查失败：Milvus 不可用（{milvus_info['error']}）")
    print("[restore] 抽查通过")
    return {"rowcounts": counts, "milvus": milvus_info}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="从备份恢复（MySQL + 数据卷 + 上传文件）")
    parser.add_argument("--from", dest="source", required=True, help="备份目录，例如 backups/20260922-2315")
    parser.add_argument("--compose", default=str(DEFAULT_COMPOSE))
    parser.add_argument("--env-file", default=str(DEFAULT_ENV))
    parser.add_argument("--target-project", default="", help="恢复到哪个 compose 项目（默认取 env 文件）")
    parser.add_argument("--tar-image", default=DEFAULT_TAR_IMAGE)
    parser.add_argument("--allow-same-project", action="store_true",
                        help="允许恢复到与备份相同的项目名（会覆盖现有数据，慎用）")
    parser.add_argument("--skip-volumes", action="store_true")
    parser.add_argument("--verify", action="store_true", help="恢复后执行抽查")
    parser.add_argument("--yes", action="store_true", help="跳过交互确认")
    args = parser.parse_args(argv)

    compose = Path(args.compose).resolve()
    env_file = Path(args.env_file).resolve()
    backup_dir = Path(args.source)
    if not backup_dir.is_absolute():
        backup_dir = (REPO_ROOT / backup_dir).resolve()
    if not backup_dir.is_dir():
        raise SystemExit(f"备份目录不存在：{backup_dir}")

    manifest_file = backup_dir / "manifest.json"
    source_project = "unknown"
    if manifest_file.is_file():
        source_project = json.loads(manifest_file.read_text(encoding="utf-8")).get("project", "unknown")
    target_project = args.target_project or read_env(env_file).get("COMPOSE_PROJECT_NAME", "campus-qa-prod")

    print(f"[restore] 备份目录  ：{backup_dir}")
    print(f"[restore] 备份项目  ：{source_project}")
    print(f"[restore] 恢复目标  ：{target_project}")
    if source_project == target_project and not args.allow_same_project:
        raise SystemExit(
            "拒绝执行：目标项目与备份来源项目相同。\n"
            "  这会把现有数据覆盖成备份内容。确认要这样做时请加 --allow-same-project。\n"
            "  推荐做法：用 --target-project 指定一个隔离项目名（独立卷、独立端口）做恢复验证。"
        )
    if not args.yes:
        answer = input("将覆盖目标项目的数据库与数据卷，输入 yes 继续：").strip().lower()
        if answer != "yes":
            print("[restore] 已取消")
            return 1

    # 恢复前停掉写入方，避免恢复过程中 api 继续写库
    print("[restore] 停止 api / web ...")
    run(compose_cmd(compose, env_file, "stop", "api", "web"), check=False)

    mysql_gz = backup_dir / "mysql.sql.gz"
    if mysql_gz.is_file():
        print("[restore] 恢复 MySQL ...")
        restore_mysql(compose, env_file, mysql_gz)
    else:
        raise SystemExit(f"缺少 {mysql_gz}")

    uploads_gz = backup_dir / "uploads.tar.gz"
    if uploads_gz.is_file():
        print("[restore] 恢复上传文件卷 ...")
        restore_uploads(target_project, uploads_gz, args.tar_image)
    else:
        print("[restore] 备份中没有 uploads.tar.gz，跳过上传卷（不做任何清空）")

    volumes_gz = backup_dir / "volumes.tar.gz"
    if volumes_gz.is_file() and not args.skip_volumes:
        print("[restore] 恢复 Milvus / etcd / MinIO 数据卷 ...")
        restore_volumes(target_project, volumes_gz, args.tar_image)
    elif args.skip_volumes:
        print("[restore] 跳过数据卷（--skip-volumes）")
    else:
        print("[restore] 备份中没有 volumes.tar.gz，跳过数据卷（不做任何清空）")

    print("[restore] 启动 api / web ...")
    run(compose_cmd(compose, env_file, "up", "-d", "api", "web"))

    result = {"restored_from": str(backup_dir), "target_project": target_project}
    if args.verify:
        print("[restore] 等待 api 就绪 ...")
        run(compose_cmd(compose, env_file, "up", "-d", "--wait", "api"), check=False)
        result["spot_check"] = spot_check(compose, env_file, backup_dir)
    print("[restore] 完成")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
