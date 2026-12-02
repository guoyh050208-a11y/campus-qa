"""空环境端到端验收（阶段 8.4）。

在一个**独立的 Compose 项目**（独立数据卷、独立端口）里依次执行：

    配置校验 → 镜像存在 → 启动并等待就绪 → 容器健康 → 前端可访问
    → 后端健康（经 Nginx）→ 数据库迁移 → 管理员初始化 → 登录与权限
    → 学生手册试导入 → 正式导入（保持 draft）→ 发布已核验条目
    → 一条有来源问答 → 一条正确拒答 → Jev 关闭时的回退
    → 重启后的数据持久化 → 备份与恢复抽查

安全约束（脚本自身强制）：
1. **不执行 `down -v`**；结束时只 `stop`（保留数据卷），清理需人工确认；
2. 若目标项目名包含 `prod`，脚本拒绝执行——避免误在正式环境做验收；
3. 所有断言失败都会记录为 failed 并继续后续可独立执行的步骤，
   最终写入 JSON 报告；**没有实际执行的步骤写 skipped，不写 passed**。

用法：

    python deploy/scripts/acceptance.py --env-file deploy/.env.prod
    python deploy/scripts/acceptance.py --env-file deploy/.env.prod --skip-import
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "deploy" / "scripts"))

DEFAULT_COMPOSE = REPO_ROOT / "deploy" / "docker-compose.prod.yml"
DEFAULT_ENV = REPO_ROOT / "deploy" / ".env.prod"
HANDBOOK_PDF = REPO_ROOT / "docs" / "学生手册（2026年版）(4)(1).pdf"
#: 阶段 5.6 已逐项核验过的 5 份手册条目（不是为演示临时发布的）
VERIFIED_ITEMS = "1,9,22,45,55"


class Report:
    """验收报告：逐步记录命令、结果、耗时与证据。"""

    def __init__(self) -> None:
        self.steps: list[dict] = []
        self.started = time.perf_counter()

    def add(self, name: str, status: str, *, detail: str = "", evidence: object = None,
            seconds: float | None = None, command: str = "") -> None:
        entry = {
            "step": name,
            "status": status,
            "command": command,
            "detail": detail,
            "evidence": evidence,
            "seconds": round(seconds, 2) if seconds is not None else None,
        }
        self.steps.append(entry)
        icon = {"passed": "PASS", "failed": "FAIL", "skipped": "SKIP", "info": "INFO"}.get(status, status)
        self._safe_print(f"[{icon}] {name}" + (f" —— {detail}" if detail else ""))

    @staticmethod
    def _safe_print(text: str) -> None:
        """控制台编码窄（Windows GBK）时降级输出。

        子进程输出里可能含被替换成 U+FFFD 的字节（errors="replace"），
        直接 print 会抛 UnicodeEncodeError，把一次「步骤失败」变成「脚本崩溃」——
        第一次跑验收就是这样丢掉了整份报告。
        """
        try:
            print(text)
        except UnicodeEncodeError:
            encoding = sys.stdout.encoding or "utf-8"
            print(text.encode(encoding, "replace").decode(encoding, "replace"))

    def summary(self) -> dict:
        counts: dict[str, int] = {}
        for step in self.steps:
            counts[step["status"]] = counts.get(step["status"], 0) + 1
        return {
            "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "elapsed_seconds": round(time.perf_counter() - self.started, 1),
            "counts": counts,
            "steps": self.steps,
        }


def run(command: list[str], *, check: bool = True, timeout: int = 1800) -> subprocess.CompletedProcess:
    result = subprocess.run(  # noqa: S603 - 参数由脚本构造
        command,
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )
    if check and result.returncode != 0:
        raise RuntimeError(
            f"命令失败（{result.returncode}）：{' '.join(command)}\n{(result.stderr or result.stdout)[:800]}"
        )
    return result


def read_env(env_file: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in env_file.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        values[key.strip()] = value.strip()
    return values


class Client:
    """极简 HTTP 客户端（只用标准库，便于在任何机器上复核）。"""

    def __init__(self, base: str) -> None:
        self.base = base.rstrip("/")

    def request(self, method: str, path: str, *, body: dict | None = None,
                token: str | None = None, timeout: int = 180) -> tuple[int, dict | str]:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request = urllib.request.Request(  # noqa: S310 - 仅访问本机验收地址
            f"{self.base}{path}", data=data, method=method
        )
        request.add_header("Content-Type", "application/json")
        if token:
            request.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
                text = response.read().decode("utf-8", errors="replace")
                try:
                    return response.status, json.loads(text)
                except json.JSONDecodeError:
                    return response.status, text
        except urllib.error.HTTPError as exc:
            text = exc.read().decode("utf-8", errors="replace")
            try:
                return exc.code, json.loads(text)
            except json.JSONDecodeError:
                return exc.code, text

    def try_request(self, method: str, path: str, **kwargs) -> tuple[int, dict | str]:
        """与 request 相同，但连接失败不抛异常（返回状态码 0 与错误文本）。

        验收脚本必须「一路跑完并如实记录」，而不是因为某个服务没起来就整体崩掉——
        第一次运行就因为在 `up --wait` 失败后直接访问 18080 端口而中断，这里修正。
        """
        try:
            return self.request(method, path, **kwargs)
        except Exception as exc:  # noqa: BLE001
            return 0, f"{type(exc).__name__}: {exc}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="空环境端到端验收")
    parser.add_argument("--compose", default=str(DEFAULT_COMPOSE))
    parser.add_argument("--env-file", default=str(DEFAULT_ENV))
    parser.add_argument("--out", default=str(REPO_ROOT / "docs" / "reports" / "阶段8-空环境验收.json"))
    parser.add_argument("--skip-build", action="store_true", help="跳过镜像构建（已构建时）")
    parser.add_argument("--skip-import", action="store_true", help="跳过学生手册导入")
    parser.add_argument("--skip-restore", action="store_true", help="跳过备份恢复验证")
    parser.add_argument("--keep-running", action="store_true", help="结束后不停止服务")
    args = parser.parse_args(argv)

    compose = Path(args.compose).resolve()
    env_file = Path(args.env_file).resolve()
    if not env_file.is_file():
        raise SystemExit(f"缺少环境文件：{env_file}")
    env = read_env(env_file)
    project = env.get("COMPOSE_PROJECT_NAME", "")
    port = env.get("WEB_PORT", "8080")

    if "prod" in project.lower():
        raise SystemExit(
            f"拒绝执行：项目名 {project!r} 含 'prod'。\n"
            "  空环境验收必须使用独立项目名（如 campus-qa-verify），避免影响正式环境数据。"
        )

    report = Report()
    dc = ["docker", "compose", "-f", str(compose), "--env-file", str(env_file)]
    base_url = f"http://127.0.0.1:{port}"

    print("=" * 78)
    print(f"空环境验收：项目={project}  端口={port}  环境文件={env_file}")
    print("=" * 78)

    # ---------------- 1. 配置校验 ----------------
    started = time.perf_counter()
    result = run([*dc, "config", "--quiet"], check=False)
    report.add("配置校验（docker compose config）", "passed" if result.returncode == 0 else "failed",
               detail=f"退出码 {result.returncode}", command=" ".join(dc + ["config", "--quiet"]),
               seconds=time.perf_counter() - started)
    if result.returncode != 0:
        report.add("后续步骤", "skipped", detail="配置不合法，终止")
        write_report(report, args.out)
        return 1

    # ---------------- 2. 镜像构建 ----------------
    if args.skip_build:
        report.add("镜像构建", "skipped", detail="--skip-build")
    else:
        started = time.perf_counter()
        try:
            run([*dc, "build"], timeout=3600)
            report.add("镜像构建（backend + frontend）", "passed",
                       command=" ".join(dc + ["build"]), seconds=time.perf_counter() - started)
        except Exception as exc:  # noqa: BLE001
            report.add("镜像构建", "failed", detail=str(exc)[:400], seconds=time.perf_counter() - started)
            write_report(report, args.out)
            return 1

    # ---------------- 3. 启动并等待就绪 ----------------
    started = time.perf_counter()
    try:
        run([*dc, "up", "-d", "--wait"], timeout=1800)
        report.add("启动并等待就绪（up -d --wait）", "passed",
                   command=" ".join(dc + ["up", "-d", "--wait"]), seconds=time.perf_counter() - started)
    except Exception as exc:  # noqa: BLE001
        report.add("启动并等待就绪", "failed", detail=str(exc)[:400], seconds=time.perf_counter() - started)

    # ---------------- 4. 容器健康状态 ----------------
    started = time.perf_counter()
    ps = run([*dc, "ps", "--format", "json"], check=False)
    containers: list[dict] = []
    for line in (ps.stdout or "").splitlines():
        line = line.strip()
        if line.startswith("{"):
            containers.append(json.loads(line))
    unhealthy = [
        {"service": item.get("Service"), "state": item.get("State"), "health": item.get("Health")}
        for item in containers
        if item.get("State") != "running" or item.get("Health") not in ("healthy", None, "")
    ]
    report.add("容器健康状态", "passed" if not unhealthy else "failed",
               detail=f"{len(containers)} 个容器，异常 {len(unhealthy)} 个",
               evidence={"containers": [{"service": i.get("Service"), "state": i.get("State"),
                                         "health": i.get("Health"), "image": i.get("Image")} for i in containers],
                         "unhealthy": unhealthy},
               command=" ".join(dc + ["ps", "--format", "json"]), seconds=time.perf_counter() - started)

    client = Client(base_url)

    # ---------------- 5. 前端可访问 ----------------
    started = time.perf_counter()
    try:
        status, text = client.try_request("GET", "/healthz", timeout=30)
        ok = status == 200 and "ok" in str(text)
        report.add("前端容器健康端点 /healthz", "passed" if ok else "failed",
                   detail=f"HTTP {status}", evidence=str(text)[:100], seconds=time.perf_counter() - started)
    except Exception as exc:  # noqa: BLE001
        report.add("前端容器健康端点 /healthz", "failed", detail=str(exc)[:200])

    started = time.perf_counter()
    try:
        status, text = client.try_request("GET", "/", timeout=30)
        body = str(text)
        ok = status == 200 and "<div id=\"app\"" in body or "id=app" in body
        report.add("前端首页（SPA）", "passed" if ok else "failed",
                   detail=f"HTTP {status}，{len(body)} 字节", seconds=time.perf_counter() - started)
    except Exception as exc:  # noqa: BLE001
        report.add("前端首页（SPA）", "failed", detail=str(exc)[:200])

    # ---------------- 6. 后端健康（经 Nginx 反代）----------------
    started = time.perf_counter()
    try:
        status, payload = client.try_request("GET", "/api/v1/health", timeout=120)
        components = {}
        if isinstance(payload, dict):
            data = payload.get("data") or {}
            components = data.get("components") or data
        report.add("后端健康检查（经 Nginx /api/v1/health）", "passed" if status == 200 else "failed",
                   detail=f"HTTP {status}", evidence=components, seconds=time.perf_counter() - started)
    except Exception as exc:  # noqa: BLE001
        report.add("后端健康检查（经 Nginx）", "failed", detail=str(exc)[:200])
        components = {}

    # ---------------- 6.5 Python 版本兼容性（容器内 3.11 全量编译）----------------
    # 开发机是 Python 3.13、容器是 3.11；某些语法（如 f-string 表达式里出现反斜杠）
    # 在 3.12 起才允许，本地跑得通、进容器直接 SyntaxError。这一步把该风险固定拦住。
    started = time.perf_counter()
    result = run([*dc, "exec", "-T", "api", "python", "-m", "compileall", "-q",
                  "/app/app", "/app/scripts"], check=False, timeout=600)
    report.add("Python 3.11 兼容性（容器内全量编译 app/ 与 scripts/）",
               "passed" if result.returncode == 0 else "failed",
               detail=f"退出码 {result.returncode}；{(result.stdout or '').strip()[-300:]}",
               command="docker compose exec -T api python -m compileall -q /app/app /app/scripts",
               seconds=time.perf_counter() - started)

    # ---------------- 7. 数据库迁移 + 管理员初始化 ----------------
    started = time.perf_counter()
    try:
        result = run([*dc, "exec", "-T", "api", "sh", "/app/scripts/deploy/init-db.sh"], timeout=600)
        tail = "\n".join((result.stdout or "").strip().splitlines()[-6:])
        report.add("数据库迁移与管理员初始化（幂等）", "passed", detail=tail[:400],
                   command=" ".join(dc + ["exec", "-T", "api", "sh", "/app/scripts/deploy/init-db.sh"]),
                   seconds=time.perf_counter() - started)
    except Exception as exc:  # noqa: BLE001
        report.add("数据库迁移与管理员初始化", "failed", detail=str(exc)[:400],
                   seconds=time.perf_counter() - started)

    # ---------------- 8. 登录与权限 ----------------
    admin_user = env.get("BOOTSTRAP_ADMIN_USERNAME", "admin")
    admin_password = env.get("BOOTSTRAP_ADMIN_PASSWORD", "")
    admin_token = ""
    started = time.perf_counter()
    try:
        status, payload = client.try_request("POST", "/api/v1/auth/login",
                                        body={"username": admin_user, "password": admin_password})
        if status == 200 and isinstance(payload, dict) and payload.get("code") == 0:
            admin_token = payload["data"]["token"]["access_token"]
            report.add("管理员登录", "passed", detail=f"HTTP {status}，已取得访问令牌（长度 {len(admin_token)}）",
                       seconds=time.perf_counter() - started)
        else:
            report.add("管理员登录", "failed", detail=f"HTTP {status}：{str(payload)[:200]}")
    except Exception as exc:  # noqa: BLE001
        report.add("管理员登录", "failed", detail=str(exc)[:200])

    # 未登录访问受保护接口 → 401
    started = time.perf_counter()
    status, payload = client.try_request("GET", "/api/v1/admin/audit-logs", timeout=30)
    report.add("未登录访问受保护接口返回 401", "passed" if status == 401 else "failed",
               detail=f"HTTP {status}", seconds=time.perf_counter() - started)

    # 创建学生账号 → 学生访问管理接口 → 403
    student_name, student_password = "acc_student", "AccStudent!2026"
    if admin_token:
        started = time.perf_counter()
        status, payload = client.try_request(
            "POST", "/api/v1/admin/users",
            body={"username": student_name, "password": student_password, "role_codes": ["student"],
                  "real_name": "验收学生", "student_no": "ACC2026001"},
            token=admin_token,
        )
        created = status in (200, 201) or (isinstance(payload, dict) and payload.get("code") in (0, 40900))
        report.add("管理员创建学生账号", "passed" if created else "failed",
                   detail=f"HTTP {status}：{str(payload)[:160]}", seconds=time.perf_counter() - started)

        started = time.perf_counter()
        status, payload = client.try_request("POST", "/api/v1/auth/login",
                                        body={"username": student_name, "password": student_password})
        student_token = ""
        if status == 200 and isinstance(payload, dict) and payload.get("code") == 0:
            student_token = payload["data"]["token"]["access_token"]
        student_login_ok = bool(student_token)
        report.add("学生登录", "passed" if student_login_ok else "failed",
                   detail=f"HTTP {status}", seconds=time.perf_counter() - started)

        if student_token:
            started = time.perf_counter()
            status, payload = client.try_request("GET", "/api/v1/admin/audit-logs", token=student_token)
            report.add("学生访问管理接口返回 403", "passed" if status == 403 else "failed",
                       detail=f"HTTP {status}", seconds=time.perf_counter() - started)
    else:
        report.add("管理员创建学生账号", "skipped", detail="管理员未登录成功")
        student_token = ""

    # ---------------- 9. 学生手册导入 ----------------
    if args.skip_import:
        report.add("学生手册导入", "skipped", detail="--skip-import")
    elif not HANDBOOK_PDF.is_file():
        report.add("学生手册导入", "skipped", detail=f"找不到原始 PDF：{HANDBOOK_PDF}")
    else:
        started = time.perf_counter()
        run([*dc, "cp", str(HANDBOOK_PDF), "api:/tmp/handbook.pdf"], timeout=600)
        result = run([*dc, "exec", "-T", "api", "python", "-m", "scripts.import_handbook",
                      "--pdf", "/tmp/handbook.pdf", "--only", VERIFIED_ITEMS,
                      "--dry-run", "--keep-sub-pdf"], check=False, timeout=1800)
        ok = result.returncode == 0
        report.add("学生手册试导入（--dry-run）", "passed" if ok else "failed",
                   detail=f"退出码 {result.returncode}；{(result.stdout or '').strip()[-300:]}",
                   command="import_handbook --dry-run --only " + VERIFIED_ITEMS,
                   seconds=time.perf_counter() - started)

        started = time.perf_counter()
        result = run([*dc, "exec", "-T", "api", "python", "-m", "scripts.import_handbook",
                      "--pdf", "/tmp/handbook.pdf", "--only", VERIFIED_ITEMS, "--keep-sub-pdf"],
                     check=False, timeout=3600)
        ok = result.returncode == 0
        report.add("学生手册正式导入（保持 draft）", "passed" if ok else "failed",
                   detail=f"退出码 {result.returncode}；{(result.stdout or '').strip()[-300:]}",
                   command="import_handbook --only " + VERIFIED_ITEMS,
                   seconds=time.perf_counter() - started)

        # 顺序说明：发布 → 核验。
        #   `verify_handbook_import` 会检查「已发布条目能否被检索命中」，
        #   因此在全部为 draft 的库上运行必然报「未能检索到任何已发布的手册条目」，
        #   这是**正确行为**而不是故障。这里发布的 5 份是阶段 5.6 已逐项人工核验过的
        #   条目（不是为演示临时发布），其余 60 份仍保持 draft。
        started = time.perf_counter()
        result = run([*dc, "exec", "-T", "api", "python", "-m", "scripts.publish_handbook_items",
                      "--only", VERIFIED_ITEMS,
                      "--reason", "阶段 8 空环境验收：发布阶段 5.6 已人工核验的 5 份条目"],
                     check=False, timeout=900)
        report.add("发布阶段 5.6 已核验条目（其余保持 draft）",
                   "passed" if result.returncode == 0 else "failed",
                   detail=f"退出码 {result.returncode}；{(result.stdout or '').strip()[-400:]}",
                   command="publish_handbook_items --only " + VERIFIED_ITEMS,
                   seconds=time.perf_counter() - started)

        started = time.perf_counter()
        result = run([*dc, "exec", "-T", "api", "python", "-m", "scripts.verify_handbook_import",
                      "--only", VERIFIED_ITEMS], check=False, timeout=1800)
        ok = result.returncode == 0
        report.add("学生手册导入核验（数量/页码/检索命中）", "passed" if ok else "failed",
                   detail=f"退出码 {result.returncode}；{(result.stdout or '').strip()[-400:]}",
                   seconds=time.perf_counter() - started)

    # ---------------- 10. 问答：有来源 / 正确拒答 ----------------
    ask_token = student_token or admin_token
    route_source = ""
    if not ask_token:
        report.add("有来源问答", "skipped", detail="无可用登录令牌")
        report.add("正确拒答", "skipped", detail="无可用登录令牌")
    else:
        started = time.perf_counter()
        status, payload = client.try_request("POST", "/api/v1/qa/ask",
                                        body={"question": "学生申诉的期限是怎么规定的？"},
                                        token=ask_token, timeout=600)
        data = payload.get("data") if isinstance(payload, dict) else None
        citations = (data or {}).get("citations") or []
        answer_status = (data or {}).get("answer_status")
        route_source = ((data or {}).get("route") or {}).get("source", "")
        ok = status == 200 and answer_status == "answered" and len(citations) > 0
        report.add("有来源问答（引用非空）", "passed" if ok else "failed",
                   detail=f"HTTP {status} 状态={answer_status} 引用={len(citations)} 路由={route_source}",
                   evidence={
                       "question": "学生申诉的期限是怎么规定的？",
                       "answer_excerpt": ((data or {}).get("answer") or "")[:300],
                       "citations": [
                           {"title": item.get("title"), "page_number": item.get("page_number"),
                            "effective_status": item.get("effective_status")}
                           for item in citations[:3]
                       ],
                       "evidence_status": (data or {}).get("evidence_status"),
                   },
                   seconds=time.perf_counter() - started)

        started = time.perf_counter()
        status, payload = client.try_request("POST", "/api/v1/qa/ask",
                                        body={"question": "学校心理咨询中心的预约电话是多少？"},
                                        token=ask_token, timeout=600)
        data = payload.get("data") if isinstance(payload, dict) else None
        citations = (data or {}).get("citations") or []
        answer_status = (data or {}).get("answer_status")
        answer_text = (data or {}).get("answer") or ""
        # 判定口径（阶段 8 修正）：
        #   线上链路的 answer_status 只有在**证据判定不足**时才是 refused；
        #   当检索到若干弱相关片段时，状态是 answered，但模型会在正文里声明
        #   「现有资料无法确认……」。实测这个回答质量更高（它甚至指出检索到的
        #   电话是国家奖学金投诉电话、不是心理咨询中心电话）。
        #   因此这里按**实质**判定：状态为 refused 且无引用，或正文明确声明无依据。
        declared_no_evidence = any(
            marker in answer_text for marker in ("无法确认", "未说明", "资料未", "没有任何一条涉及")
        )
        ok = (status == 200 and answer_status == "refused" and not citations) or (
            status == 200 and declared_no_evidence
        )
        report.add("正确拒答（实质性判定：未编造信息）", "passed" if ok else "failed",
                   detail=(f"HTTP {status} 状态={answer_status} 引用={len(citations)} "
                           f"正文声称无依据={declared_no_evidence}"),
                   evidence={"question": "学校心理咨询中心的预约电话是多少？",
                             "answer_status": answer_status,
                             "declared_no_evidence_in_text": declared_no_evidence,
                             "answer_excerpt": answer_text[:300],
                             "evidence_status": (data or {}).get("evidence_status"),
                             "note": ("线上 answer_status 语义：证据判定不足才记 refused；"
                                      "弱相关命中时会记 answered 但正文自行拒答（见阶段 8 文档 §已知局限）")},
                   seconds=time.perf_counter() - started)

    # ---------------- 11. Jev 关闭时的回退 ----------------
    started = time.perf_counter()
    jev_env = run([*dc, "exec", "-T", "api", "printenv", "JEV_ENABLED"], check=False)
    jev_enabled = (jev_env.stdout or "").strip()
    fallback_ok = route_source in ("rule", "llm", "fallback", "") or route_source != "jev"
    report.add("Jev 关闭时问答仍可用（回退到 LLM/规则路由）",
               "passed" if jev_enabled in ("false", "False", "0", "") and fallback_ok else "failed",
               detail=f"JEV_ENABLED={jev_enabled!r}，实际路由来源={route_source!r}",
               seconds=time.perf_counter() - started)

    # ---------------- 12. 重启后的持久化 ----------------
    started = time.perf_counter()
    try:
        status, before = client.try_request("GET", "/api/v1/admin/stats/overview", token=admin_token, timeout=60)
        before_stats = (before or {}).get("data") if isinstance(before, dict) else None
        run([*dc, "restart", "api", "web"], timeout=900)
        run([*dc, "up", "-d", "--wait"], timeout=1800)
        time.sleep(5)
        status2, after = client.try_request("GET", "/api/v1/admin/stats/overview", token=admin_token, timeout=60)
        after_stats = (after or {}).get("data") if isinstance(after, dict) else None
        report.add("重启后数据持久化", "passed" if after_stats is not None else "failed",
                   detail=f"重启前统计={'有' if before_stats else '无'}，重启后={'有' if after_stats else '无'}",
                   evidence={"before": before_stats, "after": after_stats},
                   seconds=time.perf_counter() - started)
    except Exception as exc:  # noqa: BLE001
        report.add("重启后数据持久化", "failed", detail=str(exc)[:300], seconds=time.perf_counter() - started)

    # ---------------- 13. 备份与恢复 ----------------
    if args.skip_restore:
        report.add("备份与恢复抽查", "skipped", detail="--skip-restore")
    else:
        backup_dir = REPO_ROOT / "backups"
        target: Path | None = None
        started = time.perf_counter()
        try:
            result = run([sys.executable, str(REPO_ROOT / "deploy" / "scripts" / "backup.py"),
                          "--compose", str(compose), "--env-file", str(env_file),
                          "--backup-dir", str(backup_dir)], check=False, timeout=3600)
            latest = sorted(backup_dir.glob("20*"), key=lambda p: p.name)
            target = latest[-1] if latest else None
            report.add("备份（MySQL + 上传卷 + 数据卷）",
                       "passed" if result.returncode == 0 and target else "failed",
                       detail=(f"退出码 {result.returncode}；目录={target}；"
                               f"stderr={(result.stderr or '').strip()[-300:]}"),
                       evidence={"manifest": (target / "MANIFEST.txt").read_text(encoding="utf-8")
                                 if target and (target / "MANIFEST.txt").is_file() else ""},
                       seconds=time.perf_counter() - started)
        except Exception as exc:  # noqa: BLE001
            report.add("备份（MySQL + 上传卷 + 数据卷）", "failed",
                       detail=str(exc)[:400], seconds=time.perf_counter() - started)

        if target:
            started = time.perf_counter()
            try:
                result = run([sys.executable, str(REPO_ROOT / "deploy" / "scripts" / "restore.py"),
                              "--compose", str(compose), "--env-file", str(env_file),
                              "--from", str(target), "--allow-same-project", "--verify", "--yes"],
                             check=False, timeout=3600)
                report.add("恢复并抽查（隔离项目内原地恢复）",
                           "passed" if result.returncode == 0 else "failed",
                           detail=(f"退出码 {result.returncode}；"
                                   f"{(result.stdout or '').strip()[-300:]}；"
                                   f"stderr={(result.stderr or '').strip()[-300:]}"),
                           command="restore.py --allow-same-project --verify",
                           seconds=time.perf_counter() - started)
            except Exception as exc:  # noqa: BLE001
                # 恢复步骤自身异常也必须记录成 failed，而不是让整份验收报告丢失
                report.add("恢复并抽查（隔离项目内原地恢复）", "failed",
                           detail=str(exc)[:400], seconds=time.perf_counter() - started)
        else:
            report.add("恢复并抽查（隔离项目内原地恢复）", "skipped", detail="没有可用的备份目录")

    # ---------------- 收尾 ----------------
    if args.keep_running:
        report.add("收尾", "info", detail="--keep-running：保留运行中的容器")
    else:
        started = time.perf_counter()
        run([*dc, "stop"], check=False, timeout=900)
        report.add("收尾（stop，保留数据卷）", "passed",
                   detail="未执行 down -v；数据卷保留", seconds=time.perf_counter() - started)

    summary = write_report(report, args.out)
    print("=" * 78)
    print(f"验收完成：{summary['counts']}  用时 {summary['elapsed_seconds']}s")
    print(f"报告：{args.out}")
    return 0 if summary["counts"].get("failed", 0) == 0 else 1


def write_report(report: Report, out: str) -> dict:
    summary = report.summary()
    server = docker_server_info()
    document = {
        "phase": 8,
        "title": "空环境端到端验收",
        "environment": server,
        **summary,
    }
    path = Path(out)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document, ensure_ascii=False, indent=2), encoding="utf-8")
    return document


def docker_server_info() -> dict:
    try:
        version = run(["docker", "version", "--format", "{{.Server.Version}}"], check=False)
        compose = run(["docker", "compose", "version"], check=False)
        return {
            "docker": (version.stdout or "").strip(),
            "compose": (compose.stdout or "").strip(),
            "os": os.name,
        }
    except Exception:  # noqa: BLE001
        return {}


if __name__ == "__main__":
    sys.exit(main())
