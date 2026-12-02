"""生产环境备份脚本（跨平台，Windows / Linux 通用）。

**为什么用 Python 而不是 shell**：本项目开发机是 Windows、部署目标是 Linux 容器。
shell 版本只能在 Git Bash/WSL 下运行，容易出现「文档说能跑、答辩机上跑不了」。
Python 脚本直接调用 docker CLI，两边行为一致，并且能自己校验产物。

用法（在仓库根目录执行）：

    python deploy/scripts/backup.py                       # 默认 backup/ 目录
    python deploy/scripts/backup.py --backup-dir D:/bak    # 指定目录
    python deploy/scripts/backup.py --project campus-qa-prod

产物结构：

    <backup-dir>/<时间戳>/
        mysql.sql.gz      MySQL 逻辑备份（mysqldump --single-transaction）
        uploads.tar.gz    上传的原文档（uploads-data 卷）
        volumes.tar.gz    Milvus / etcd / MinIO 三个数据卷
                          （三者必须同批备份：Milvus 的段文件与 etcd 里的集合
                            元数据分属两边，错批恢复会出现「集合存在但数据缺失」）
        config/           非密钥配置快照 + 迁移版本
        MANIFEST.txt      时间、项目名、产物大小与 sha256、迁移版本

**备份不含任何密钥**：SECRET_KEY / LLM_API_KEY / JEV_API_KEY / 数据库口令
需要单独用密码管理器保存，恢复时重新写入 deploy/.env.prod。
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_COMPOSE = REPO_ROOT / "deploy" / "docker-compose.prod.yml"
DEFAULT_ENV = REPO_ROOT / "deploy" / ".env.prod"
#: 打包用的临时容器镜像（本机 Docker Hub 不可达，默认走镜像源；可用 --tar-image 覆盖）
DEFAULT_TAR_IMAGE = "docker.m.daocloud.io/library/python:3.11-slim"

REDACT_PATTERN = re.compile(
    r"^(SECRET\w*|MYSQL_ROOT_PASSWORD|MYSQL_PASSWORD|REDIS_PASSWORD|MINIO_ACCESS_KEY|"
    r"MINIO_SECRET_KEY|LLM_API_KEY|JEV_API_KEY|BOOTSTRAP_ADMIN_PASSWORD)=",
    re.IGNORECASE | re.MULTILINE,
)


def run(command: list[str], *, check: bool = True, capture: bool = False,
        timeout: int = 1800) -> subprocess.CompletedProcess:
    """执行命令；失败时把 stderr 一并抛出，便于定位。"""
    result = subprocess.run(  # noqa: S603 - 参数由本脚本构造，无用户输入拼接
        command,
        cwd=REPO_ROOT,
        capture_output=capture,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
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


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def dump_mysql(compose: Path, env_file: Path, target: Path) -> Path:
    """mysqldump 在容器内执行，口令通过容器内环境变量读取，不出现在命令行历史里。"""
    database = read_env(env_file).get("MYSQL_DATABASE", "campus_qa")
    shell = (
        'mysqldump -uroot -p"$MYSQL_ROOT_PASSWORD" --single-transaction --routines --events '
        f"--default-character-set=utf8mb4 {database}"
    )
    result = run(compose_cmd(compose, env_file, "exec", "-T", "mysql", "sh", "-c", shell), capture=True)
    out = target / "mysql.sql.gz"
    with gzip.open(out, "wb", compresslevel=9) as handle:
        handle.write(result.stdout.encode("utf-8"))
    return out


def tar_volumes(project: str, volumes: list[str], target: Path, tar_image: str,
                *, hot: bool = False) -> Path:
    """用一次性容器把多个数据卷打成同一个 tar.gz。

    归档内的目录名必须与卷的语义名一致（milvus/ etcd/ minio/），因为恢复脚本按
    这些名字回填。卷键是 `milvus-data` 这种形式，这里去掉 `-data` 后缀作为挂载点名，
    保证归档顶层就是 milvus/ etcd/ minio/。
    第一版实现把卷挂到 /src0、/src1、/src2，归档里就成了 src0/ src1/ src2/，
    恢复端按 milvus/ 去取会取不到——这个缺陷是**实际做恢复时**才暴露的（阶段 8 验收），
    所以恢复脚本现在会先校验归档内容再动数据。

    **一致性**：Milvus 在运行时会持续写段文件与 `rdb_data/*.log`，
    直接 tar 活目录会拿到跨时刻的混合状态（tar 还会报
    `file changed as we read it` 并以退出码 1 结束）。因此默认**先停写方再打包**，
    打完立即启动；`hot=True` 时不停服务，只把 tar 的告警降级为可接受
    （适合能容忍模糊快照、但完全不能停机的场景）。
    """
    out = target / "volumes.tar.gz"
    mounts: list[str] = []
    short_names: list[str] = []
    for name in volumes:
        short = name[: -len("-data")] if name.endswith("-data") else name
        short_names.append(short)
        mounts += ["-v", f"{project}_{name}:/vol/{short}:ro"]
    names = " ".join(short_names)
    # --warning=no-file-changed：hot 模式下把「读取时文件被改写」降级为告警；
    # 非 hot 模式不会出现该告警（写方已停），保留严格退出码。
    warning_flag = "--warning=no-file-changed " if hot else ""
    shell = (
        f"mkdir -p /vol && tar {warning_flag}czf /backup/volumes.tar.gz -C /vol {names} "
        "&& echo TAR_OK"
    )
    result = run(
        [
            "docker", "run", "--rm",
            *mounts,
            "-v", f"{target}:/backup",
            tar_image,
            "sh", "-c", shell,
        ],
        capture=True,
    )
    if "TAR_OK" not in result.stdout:
        raise SystemExit(f"打包数据卷失败：{result.stdout} {result.stderr}")
    return out


def tar_uploads(project: str, target: Path, tar_image: str) -> Path:
    result = run(
        [
            "docker", "run", "--rm",
            "-v", f"{project}_uploads-data:/data:ro",
            "-v", f"{target}:/backup",
            tar_image,
            "sh", "-c", "tar czf /backup/uploads.tar.gz -C /data . && echo TAR_OK",
        ],
        capture=True,
    )
    if "TAR_OK" not in result.stdout:
        raise SystemExit(f"打包上传卷失败：{result.stdout} {result.stderr}")
    return target / "uploads.tar.gz"


def collect_rowcounts(compose: Path, env_file: Path) -> dict:
    """记录关键表的行数，供恢复后逐项比对（抽查的基准）。"""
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
    result = run(compose_cmd(compose, env_file, "exec", "-T", "api", "python", "-c", probe),
                 check=False, capture=True)
    for line in (result.stdout or "").splitlines():
        if line.startswith("ROWCOUNTS="):
            return json.loads(line.split("=", 1)[1])
    print("[backup] 警告：无法读取行数（api 容器未运行？），恢复时将跳过逐项比对")
    return {}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="生产环境备份（MySQL + 数据卷 + 上传文件）")
    parser.add_argument("--compose", default=str(DEFAULT_COMPOSE))
    parser.add_argument("--env-file", default=str(DEFAULT_ENV))
    parser.add_argument("--backup-dir", default=str(REPO_ROOT / "backups"))
    parser.add_argument("--project", default="", help="Compose 项目名，默认取 env 文件中的 COMPOSE_PROJECT_NAME")
    parser.add_argument("--tar-image", default=DEFAULT_TAR_IMAGE)
    parser.add_argument("--skip-volumes", action="store_true", help="只备份 MySQL 与上传文件")
    parser.add_argument("--hot", action="store_true",
                        help="不停 Milvus/etcd/MinIO 直接打包数据卷（快照可能不一致，仅在不能停机时使用）")
    args = parser.parse_args(argv)

    compose = Path(args.compose).resolve()
    env_file = Path(args.env_file).resolve()
    if not env_file.is_file():
        raise SystemExit(f"找不到环境文件：{env_file}（请从 deploy/env.prod.example 复制并填写）")

    project = args.project or read_env(env_file).get("COMPOSE_PROJECT_NAME", "campus-qa-prod")
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    target = Path(args.backup_dir).resolve() / stamp
    (target / "config").mkdir(parents=True, exist_ok=True)

    print(f"[backup] 项目={project}")
    print(f"[backup] 目标={target}")

    print("[backup] 1/4 导出 MySQL ...")
    mysql_file = dump_mysql(compose, env_file, target)
    print(f"         {mysql_file.name}  {mysql_file.stat().st_size / 1024:.0f} KB")

    print("[backup] 2/4 打包上传文件卷 ...")
    uploads_file = tar_uploads(project, target, args.tar_image)
    print(f"         {uploads_file.name}  {uploads_file.stat().st_size / 1024:.0f} KB")

    volumes_file: Path | None = None
    if args.skip_volumes:
        print("[backup] 3/4 跳过数据卷（--skip-volumes）")
    else:
        # 一致性快照：先停写方（Milvus/etcd/MinIO），打包后立即启动。
        # 不停写方直接 tar 会得到跨时刻的混合状态，并触发
        # `tar: ... file changed as we read it`（退出码 1 → 备份被判失败）。
        writers = ["milvus", "etcd", "minio"]
        if args.hot:
            print("[backup] 3/4 打包 Milvus / etcd / MinIO 数据卷（--hot：不停服务，快照可能不一致）")
        else:
            print("[backup] 3/4 停止写方（milvus/etcd/minio）以保证快照一致 ...")
            run(compose_cmd(compose, env_file, "stop", *writers), check=False, timeout=600)
        try:
            volumes_file = tar_volumes(
                project, ["milvus-data", "etcd-data", "minio-data"], target, args.tar_image,
                hot=args.hot,
            )
            print(f"         {volumes_file.name}  {volumes_file.stat().st_size / 1024 / 1024:.1f} MB")
        finally:
            if not args.hot:
                print("[backup] 重新启动写方 ...")
                run(compose_cmd(compose, env_file, "start", *writers), check=False, timeout=600)
                # 等 Milvus 重新就绪，避免下一步（读取行数/迁移版本）与后续恢复验证撞上启动中
                run(compose_cmd(compose, env_file, "up", "-d", "--wait", "milvus", "minio", "etcd"),
                    check=False, timeout=900)

    print("[backup] 4/4 记录配置快照与清单 ...")
    redacted = REDACT_PATTERN.sub(lambda m: f"{m.group(1)}=***REDACTED***", env_file.read_text(encoding="utf-8"))
    (target / "config" / "env.prod.redacted").write_text(redacted, encoding="utf-8")
    (target / "config" / "docker-compose.prod.yml").write_text(compose.read_text(encoding="utf-8"), encoding="utf-8")
    current = run(compose_cmd(compose, env_file, "exec", "-T", "api", "alembic", "current"), check=False, capture=True)
    (target / "config" / "alembic-current.txt").write_text((current.stdout or "unknown").strip(), encoding="utf-8")
    rowcounts = collect_rowcounts(compose, env_file)
    (target / "config" / "rowcounts.json").write_text(
        json.dumps(rowcounts, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    manifest_lines = [
        f"备份时间：{datetime.now().astimezone().isoformat(timespec='seconds')}",
        f"Compose 项目：{project}",
        f"数据库：{read_env(env_file).get('MYSQL_DATABASE', 'campus_qa')}",
        f"迁移版本：{(current.stdout or 'unknown').strip()}",
        "产物校验：",
    ]
    for path in (mysql_file, uploads_file, volumes_file):
        if path is None or not path.exists():
            continue
        manifest_lines.append(f"  {path.name}  bytes={path.stat().st_size}  sha256={sha256_of(path)}")
    manifest_lines.append("注意：本备份不含任何密钥，恢复前需重新提供 deploy/.env.prod。")
    manifest = "\n".join(manifest_lines) + "\n"
    (target / "MANIFEST.txt").write_text(manifest, encoding="utf-8")

    print(manifest)
    print(f"[backup] 完成：{target}")

    # 机器可读的元数据，供恢复脚本使用
    (target / "manifest.json").write_text(
        json.dumps(
            {
                "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                "project": project,
                "files": [p.name for p in (mysql_file, uploads_file, volumes_file) if p is not None],
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
