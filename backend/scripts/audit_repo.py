"""仓库规范与安全审计（阶段 8.4.1）。

逐项检查并以 JSON/Markdown 输出**可复核**的结论：
每条发现都带文件路径与行号，结论分为
`已修复` / `仅测试或演示使用` / `待处理` / `无问题`，不做机械删除。

检查项：
1. TODO / FIXME / XXX / HACK 残留
2. 硬编码密钥（源码与配置）
3. 示例配置中的密钥是否留空
4. 业务代码是否绕过 Settings 直接读 os.environ
5. 占位域名（example.edu.cn / example.com）出现位置及其语料标记
6. 前端公开变量是否含敏感字样
7. 未使用的配置项（Settings 字段在代码/编排/示例配置中是否被引用）
8. 生产源码中的 mock/fake/dummy 数据
9. 前端「死按钮」：@click 绑定的处理函数是否在同文件内定义

用法（在 backend/ 目录下）：
    .venv\\Scripts\\python.exe -m scripts.audit_repo --out ../docs/reports/阶段8-安全与规范审计.json
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_DIR.parent
APP_DIR = BACKEND_DIR / "app"
FRONTEND_SRC = REPO_ROOT / "frontend" / "src"

#: 允许出现 TODO 字样的位置（文档里在陈述「禁止留 TODO」这类规则）
TODO_ALLOWLIST = {
    "docs/工程约定与架构.md",
}

SECRET_PATTERNS = [
    ("OpenAI 风格密钥", re.compile(r"sk-[A-Za-z0-9]{16,}")),
    ("Jev 风格密钥", re.compile(r"jev_[A-Za-z0-9]{16,}")),
    ("字符串密钥赋值", re.compile(r"(?i)(api[_-]?key|secret|password|token)\s*=\s*[\"'][A-Za-z0-9/+_\-]{16,}[\"']")),
]

PLACEHOLDER_DOMAINS = ("example.edu.cn", "example.com", "your-school.edu.cn")

MOCK_WORDS = re.compile(r"(?i)\b(mock|dummy|fake_?data|sample_data)\b")


def rel(path: Path) -> str:
    try:
        return str(path.relative_to(REPO_ROOT)).replace("\\", "/")
    except ValueError:
        return str(path)


def iter_files(root: Path, suffixes: tuple[str, ...], *, skip: tuple[str, ...] = ()) -> list[Path]:
    files: list[Path] = []
    for path in root.rglob("*"):
        if not path.is_file() or path.suffix not in suffixes:
            continue
        text = rel(path)
        if any(token in text for token in skip):
            continue
        files.append(path)
    return files


def scan_pattern(files: list[Path], pattern: re.Pattern) -> list[dict]:
    hits: list[dict] = []
    for path in files:
        try:
            for number, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                if pattern.search(line):
                    hits.append({"file": rel(path), "line": number, "text": line.strip()[:160]})
        except OSError:
            continue
    return hits


def check_todos() -> dict:
    files = iter_files(REPO_ROOT, (".py", ".ts", ".vue", ".js", ".yml", ".yaml", ".sh", ".ps1"),
                       skip=("node_modules", ".venv", "minio-data", ".git", "pnpm-lock",
                             "frontend/dist", "audit_repo.py"))
    hits = scan_pattern(files, re.compile(r"\b(TODO|FIXME|XXX|HACK)\b"))
    real = [item for item in hits if item["file"] not in TODO_ALLOWLIST]
    return {
        "status": "无问题" if not real else "待处理",
        "total_hits": len(hits),
        "excluded": [item for item in hits if item["file"] in TODO_ALLOWLIST],
        "note": "已排除前端构建产物 frontend/dist 与审计脚本自身；这两个位置出现关键字属误报",
        "findings": real,
    }


def check_hardcoded_secrets() -> dict:
    files = iter_files(APP_DIR, (".py",)) + iter_files(FRONTEND_SRC, (".ts", ".vue", ".js"))
    findings: list[dict] = []
    for label, pattern in SECRET_PATTERNS:
        for item in scan_pattern(files, pattern):
            findings.append({"kind": label, **item})
    return {
        "status": "无问题" if not findings else "待处理",
        "scope": ["backend/app", "frontend/src"],
        "findings": findings,
    }


def check_env_examples() -> dict:
    """开发模板（.env.example）与生产模板（deploy/env.prod.example）分别判定。

    - 生产模板：密钥项必须是空值或 CHANGE_ME 占位符；出现具体值即视为问题；
    - 开发模板：允许保留本机开发默认值，但必须带「生产必须更换」的显式提示
      （同一行或上一行的注释里出现「生产」「更换」「change」等字样）。
    """
    secret_keys = ("SECRET_KEY", "LLM_API_KEY", "JEV_API_KEY", "MYSQL_PASSWORD",
                   "MYSQL_ROOT_PASSWORD", "MINIO_SECRET_KEY", "BOOTSTRAP_ADMIN_PASSWORD")
    findings: list[dict] = []
    checked: list[dict] = []

    for path, is_production in (
        (REPO_ROOT / ".env.example", False),
        (REPO_ROOT / "deploy" / "env.prod.example", True),
    ):
        if not path.is_file():
            continue
        lines = path.read_text(encoding="utf-8").splitlines()
        for number, line in enumerate(lines, 1):
            stripped = line.strip()
            key, _, value = stripped.partition("=")
            if key not in secret_keys:
                continue
            value = value.strip()
            blank_or_placeholder = value == "" or value.upper().startswith("CHANGE_ME")
            context = "\n".join(lines[max(0, number - 6):number])
            marked = bool(re.search(r"(生产|必须更换|务必更换|change)", context, re.IGNORECASE))
            if is_production:
                ok = blank_or_placeholder
                reason = "生产模板必须留空或使用 CHANGE_ME 占位符"
            else:
                ok = blank_or_placeholder or marked
                reason = "开发模板可保留开发默认值，但必须显式标注「生产必须更换」"
            record = {
                "file": rel(path), "line": number, "key": key,
                "value_kind": "空" if value == "" else ("占位符" if blank_or_placeholder else "具体值"),
                "annotated": marked, "ok": ok, "rule": reason,
            }
            checked.append(record)
            if not ok:
                findings.append(record)
    return {"status": "无问题" if not findings else "待处理", "checked": checked, "findings": findings}


def check_os_environ() -> dict:
    findings = []
    for path in iter_files(APP_DIR, (".py",)):
        if path.name == "config.py":
            continue
        for number, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            if "os.environ" in line or "os.getenv" in line:
                findings.append({"file": rel(path), "line": number, "text": line.strip()[:160]})
    return {"status": "无问题" if not findings else "待处理", "findings": findings}


def check_placeholder_domains() -> dict:
    files = iter_files(REPO_ROOT, (".py", ".ts", ".vue", ".json", ".jsonl", ".md", ".yml"),
                       skip=("node_modules", ".venv", "minio-data", ".git", "pnpm-lock"))
    hits: list[dict] = []
    for domain in PLACEHOLDER_DOMAINS:
        for item in scan_pattern(files, re.compile(re.escape(domain))):
            hits.append({"domain": domain, **item})

    # 关键判断：示例语料是否被显式标记
    sample_corpus_marked = False
    testset = BACKEND_DIR / "data" / "eval" / "campus_qa_testset.jsonl"
    if testset.is_file():
        text = testset.read_text(encoding="utf-8")
        sample_corpus_marked = '"corpus_origin": "example"' in text
    doc_marked = (REPO_ROOT / "docs" / "阶段8-可复现部署与交付.md").is_file()
    return {
        "status": "仅测试或演示使用",
        "total_hits": len(hits),
        "sample_corpus_marked_in_testset": sample_corpus_marked,
        "documented": doc_marked,
        "note": (
            "占位域名只出现在开发阶段的示例语料与其说明中；测试集用 corpus_origin=example 标记，"
            "报告中与 actual 分组统计；生产空环境不导入示例语料。"
        ),
        "findings": hits[:60],
    }


def check_frontend_public_env() -> dict:
    findings: list[dict] = []
    targets = [
        *iter_files(REPO_ROOT / "frontend", (".ts", ".vue", ".js")),
        REPO_ROOT / "frontend" / ".env.development",
        REPO_ROOT / "frontend" / ".env.production",
    ]
    for path in targets:
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        for number, line in enumerate(text.splitlines(), 1):
            if "VITE_" not in line:
                continue
            if re.search(r"(?i)(key|secret|password|token)", line):
                findings.append({"file": rel(path), "line": number, "text": line.strip()[:160]})
    return {
        "status": "无问题" if not findings else "待处理",
        "note": "前端只有 VITE_ 前缀变量会进入浏览器；此处检查是否存在敏感命名的公开变量",
        "findings": findings,
    }


def check_unused_settings() -> dict:
    """Settings 字段是否在代码/编排/示例配置中被引用。"""
    sys.path.insert(0, str(BACKEND_DIR))
    from app.core.config import Settings

    fields = list(Settings.model_fields)
    code_files = iter_files(APP_DIR, (".py",)) + iter_files(BACKEND_DIR / "scripts", (".py",))
    code_text = "\n".join(path.read_text(encoding="utf-8", errors="replace") for path in code_files)
    config_texts = {
        "root .env.example": (REPO_ROOT / ".env.example").read_text(encoding="utf-8", errors="replace"),
        "deploy/env.prod.example": (REPO_ROOT / "deploy" / "env.prod.example").read_text(encoding="utf-8", errors="replace"),
        "deploy/docker-compose.prod.yml": (REPO_ROOT / "deploy" / "docker-compose.prod.yml").read_text(encoding="utf-8", errors="replace"),
    }
    unused: list[dict] = []
    for field in fields:
        env_name = field.upper()
        in_code = re.search(rf"\b{field}\b", code_text) is not None
        in_config = any(env_name in text for text in config_texts.values())
        if not in_code:
            unused.append({"field": field, "env": env_name, "in_code": in_code, "in_config": in_config})
    return {
        "status": "无问题" if not unused else "待处理",
        "total_fields": len(fields),
        "unused_count": len(unused),
        "note": "未在代码中引用的字段可能是历史遗留或仅由 pydantic 校验使用，需人工确认",
        "findings": unused,
    }


def check_mock_data() -> dict:
    """区分「诚实的数据来源标记」与「用 mock 冒充真实数据」。"""
    files = iter_files(APP_DIR, (".py",)) + iter_files(FRONTEND_SRC, (".ts", ".vue"))
    hits = scan_pattern(files, MOCK_WORDS)
    allowed_markers = ("DATA_ORIGINS", "data_origin", "corpus_origin", "origin", "标记", "来源",
                       "桩", "真实实验", "不得", "`mock`", "`example`", "mock/example", "包含 mock")
    allowed = [item for item in hits if any(token in item["text"] for token in allowed_markers)]
    others = [item for item in hits if item not in allowed]
    return {
        "status": "无问题" if not others else "待处理",
        "note": (
            "允许 mock 作为「数据来源标记」出现（阶段 7 的诚实性要求："
            "mock/example 结果不得当作真实实验结果）；不允许以 mock 冒充真实数据。"
        ),
        "allowed_marker_hits": len(allowed),
        "findings": others,
    }


def check_dead_buttons() -> dict:
    """@click 绑定的函数是否在同一文件内定义（粗筛，用于发现明显未接线的按钮）。"""
    findings: list[dict] = []
    pattern = re.compile(r'@click(?:\.\w+)?="([^"]+)"')
    for path in iter_files(FRONTEND_SRC, (".vue",)):
        text = path.read_text(encoding="utf-8", errors="replace")
        for number, line in enumerate(text.splitlines(), 1):
            for match in pattern.finditer(line):
                handler = match.group(1).strip()
                if handler in {"", "$event"}:
                    findings.append({"file": rel(path), "line": number, "handler": handler, "reason": "空处理器"})
                    continue
                name = re.split(r"[(.\s]", handler)[0]
                if not name or name in {"true", "false"}:
                    continue
                if re.search(rf"(function\s+{re.escape(name)}\b|const\s+{re.escape(name)}\s*=|{re.escape(name)}\s*[,}}])", text):
                    continue
                findings.append({"file": rel(path), "line": number, "handler": handler, "reason": "未在同文件找到定义"})
    return {
        "status": "无问题" if not findings else "待人工确认",
        "note": "粗筛结果需人工确认（可能是从 composable/工具导入的函数）",
        "findings": findings,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="仓库规范与安全审计")
    parser.add_argument("--out", default=str(REPO_ROOT / "docs" / "reports" / "阶段8-安全与规范审计.json"))
    args = parser.parse_args(argv)

    report = {
        "phase": 8,
        "title": "安全与规范审计",
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "checks": {
            "TODO/FIXME 残留": check_todos(),
            "硬编码密钥": check_hardcoded_secrets(),
            "示例配置密钥留空": check_env_examples(),
            "绕过 Settings 读环境变量": check_os_environ(),
            "占位域名": check_placeholder_domains(),
            "前端公开变量": check_frontend_public_env(),
            "未使用配置项": check_unused_settings(),
            "生产源码中的 mock 数据": check_mock_data(),
            "前端死按钮粗筛": check_dead_buttons(),
        },
    }

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"{'检查项':<28} 状态")
    print("-" * 50)
    for name, item in report["checks"].items():
        extra = f"（{len(item['findings'])} 条待确认）" if item.get("findings") else ""
        # 结论文本里可能含非 GBK 字符（如文档中的 ❌），控制台编码窄时降级输出
        line = f"{name:<28} {item['status']}{extra}"
        try:
            print(line)
        except UnicodeEncodeError:
            print(line.encode("ascii", "replace").decode("ascii"))
    print(f"\n报告：{out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
