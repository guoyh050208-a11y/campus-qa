"""下载 BGE-M3 模型权重到 backend/models/bge-m3。

为什么需要本脚本：
- 模型约 2.2 GB，不能放进版本库，需要每台开发机自行下载；
- huggingface.co 在部分网络环境下不可达，本脚本默认使用 hf-mirror.com 镜像；
- huggingface_hub 走 requests，会读取系统代理；本机失效代理会导致下载失败，
  因此脚本在开始前显式关闭代理探测。

用法（在 backend/ 目录下）：
    .venv\\Scripts\\python.exe ..\\scripts\\download_bge_m3.py
    .venv\\Scripts\\python.exe ..\\scripts\\download_bge_m3.py --source huggingface
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parents[1]
TARGET_DIR = PROJECT_DIR / "backend" / "models" / "bge-m3"
REPO_ID = "BAAI/bge-m3"

# 只下载推理必需的权重与配置，跳过 onnx / 演示图片 / colbert 线性层
ALLOW_PATTERNS = ["*.json", "*.txt", "*.model", "*.safetensors", "*.bin"]
IGNORE_PATTERNS = [
    "onnx/*",
    "imgs/*",
    "*.jpg",
    "*.webp",
    "*.png",
    "*.DS_Store",
    "colbert_linear.pt",
    "*.h5",
    "*.msgpack",
    "*.ot",
]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="下载 BGE-M3 稠密向量模型")
    parser.add_argument(
        "--source",
        choices=["hf-mirror", "huggingface"],
        default="hf-mirror",
        help="下载源，默认使用国内镜像 hf-mirror.com",
    )
    parser.add_argument("--force", action="store_true", help="强制重新下载")
    args = parser.parse_args(argv)

    # 关闭代理探测：requests 会读取系统（注册表）代理，本机代理失效会导致 SSL EOF
    os.environ["NO_PROXY"] = "*"
    os.environ["no_proxy"] = "*"
    if args.source == "hf-mirror":
        os.environ["HF_ENDPOINT"] = "https://hf-mirror.com"

    endpoint = os.environ.get("HF_ENDPOINT", "https://huggingface.co")
    print(f"[info] 下载源：{endpoint}")
    print(f"[info] 目标目录：{TARGET_DIR}")

    if TARGET_DIR.exists() and any(TARGET_DIR.glob("*.bin")) and not args.force:
        size = sum(item.stat().st_size for item in TARGET_DIR.rglob("*") if item.is_file())
        print(f"[skip] 模型已存在（{size / 1048576:.1f} MB）；如需重新下载请加 --force")
        return 0

    try:
        from huggingface_hub import snapshot_download
    except ImportError:
        print("[error] 未安装 huggingface_hub，请先执行：pip install -r requirements.txt")
        return 2

    started = time.perf_counter()
    path = snapshot_download(
        repo_id=REPO_ID,
        local_dir=str(TARGET_DIR),
        allow_patterns=ALLOW_PATTERNS,
        ignore_patterns=IGNORE_PATTERNS,
        max_workers=4,
        force_download=args.force,
    )
    size = sum(item.stat().st_size for item in Path(path).rglob("*") if item.is_file())
    print(f"[done] 模型下载完成：{path}（{size / 1048576:.1f} MB，用时 {time.perf_counter() - started:.0f}s）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
