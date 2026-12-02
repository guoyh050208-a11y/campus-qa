"""开发环境依赖安装引导脚本。

背景：本机 Windows 系统代理（127.0.0.1:7897）对 HTTPS 请求返回
`SSL: UNEXPECTED_EOF_WHILE_READING`，而 pip 会读取该代理配置，导致所有安装失败。
pip 的 `--proxy=` 空值写法在此版本上不生效，因此在**进程内**patch 掉代理探测，
再调用 pip，可在不改动用户系统设置的前提下完成安装。

用法（在 backend/ 目录下）：
    .venv\\Scripts\\python.exe ..\\scripts\\ci_bootstrap.py
    .venv\\Scripts\\python.exe ..\\scripts\\ci_bootstrap.py -r requirements.txt
"""

from __future__ import annotations

import os
import sys
import urllib.request
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"

# 1) 关闭代理探测（含环境变量与系统注册表两条来源）
os.environ["NO_PROXY"] = "*"
os.environ["no_proxy"] = "*"
os.environ["PIP_PROXY"] = ""
os.environ["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
urllib.request.getproxies = lambda: {}          # type: ignore[assignment]
urllib.request.getproxies_environment = lambda: {}  # type: ignore[assignment]
urllib.request.getproxies_registry = lambda: {}     # type: ignore[assignment]


def main(argv: list[str]) -> int:
    args = argv[1:] or ["install", "-r", str(BACKEND_DIR / "requirements.txt")]
    from pip._internal.cli.main import main as pip_main

    print(f"[bootstrap] 代理探测已关闭，执行: pip {' '.join(args)}", flush=True)
    code = pip_main(["install", *args] if args and args[0] != "install" else args)
    print(f"[bootstrap] pip 退出码: {code}", flush=True)
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv))
