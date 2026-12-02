"""（开发工具）把阶段 8 空环境验收报告摘要打印成人可读形式。

用法（在 backend/ 目录下）：
    .venv\\Scripts\\python.exe ..\\scripts\\show_acceptance.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

REPORT = Path(__file__).resolve().parents[1] / "docs" / "reports" / "阶段8-空环境验收.json"


def main() -> int:
    document = json.loads(REPORT.read_text(encoding="utf-8"))
    print("Docker:", document.get("environment"))
    print("统计 :", document["counts"], "耗时", document["elapsed_seconds"], "s")
    print("-" * 78)
    for step in document["steps"]:
        seconds = step.get("seconds")
        seconds_text = f"{seconds:>7.1f}s" if isinstance(seconds, (int, float)) else "      —"
        print(f"{step['status']:<8} {step['step'][:44]:<46} {seconds_text}")
    failed = [step for step in document["steps"] if step["status"] == "failed"]
    if failed:
        print("-" * 78)
        for step in failed:
            print("FAILED:", step["step"])
            print("  ", (step.get("detail") or "")[:300])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
