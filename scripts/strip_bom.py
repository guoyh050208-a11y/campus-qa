"""（开发工具）检查并去除仓库内文本文件的 UTF-8 BOM。

背景：Windows 上用 PowerShell 的 `Set-Content -Encoding UTF8` 写文件会**自动加 BOM**，
导致 Python 文件出现 `SyntaxError: invalid non-printable character U+FEFF`，
`.env` 的第一个键也会被污染。阶段 8 实测踩到过一次。

用法（仓库根目录）：
    python scripts/strip_bom.py --check     # 只报告
    python scripts/strip_bom.py --fix       # 去掉 BOM（只删除 3 字节前缀，不改内容）
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
BOM = b"\xef\xbb\xbf"
SUFFIXES = (".py", ".sh", ".yml", ".yaml", ".conf", ".json", ".jsonl", ".md", ".txt", ".ts", ".vue")
SKIP_TOKENS = ("node_modules", ".venv", "minio-data", ".git", "dist", "storage", "models", "backups")


def candidates() -> list[Path]:
    files: list[Path] = []
    for path in REPO_ROOT.rglob("*"):
        if not path.is_file():
            continue
        text = str(path).replace("\\", "/")
        if any(token in text for token in SKIP_TOKENS):
            continue
        if path.suffix in SUFFIXES or path.name.startswith(".env"):
            files.append(path)
    return files


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="检查/去除 UTF-8 BOM")
    parser.add_argument("--fix", action="store_true", help="去掉 BOM（不加 --fix 时只报告）")
    args = parser.parse_args(argv)

    found: list[str] = []
    for path in candidates():
        try:
            head = path.read_bytes()[:3]
        except OSError:
            continue
        if head != BOM:
            continue
        rel = str(path.relative_to(REPO_ROOT)).replace("\\", "/")
        found.append(rel)
        if args.fix:
            data = path.read_bytes()[3:]
            path.write_bytes(data)

    if not found:
        print("未发现带 BOM 的文件")
        return 0
    action = "已去除 BOM" if args.fix else "发现带 BOM 的文件（用 --fix 去除）"
    print(f"{action}：{len(found)} 个")
    for item in found:
        print(f"  {item}")
    return 0 if args.fix else 1


if __name__ == "__main__":
    sys.exit(main())
