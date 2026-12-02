"""下载并启动 MinIO（Windows 二进制）——Milvus 的 S3 对象存储依赖。

背景：本机 Docker Hub 不可达，`minio/minio` 镜像在多个国内镜像源均被拒绝
（`denied`），而 MinIO 的官方二进制在 GitHub Release 中可用。
因此提供本脚本作为**等效替代**：在宿主机直接运行 MinIO，
Milvus 容器通过 `host.docker.internal` 访问它。

用法：
    python scripts/setup_minio.py            # 下载（若缺失）并启动
    python scripts/setup_minio.py --download-only

启动后 MinIO 监听：
    API   : http://127.0.0.1:9000
    控制台: http://127.0.0.1:9001

默认凭据取自 .env 的 MINIO_ACCESS_KEY / MINIO_SECRET_KEY（默认 minioadmin/minioadmin）。
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parents[1]
BACKEND_DIR = PROJECT_DIR / "backend"
TOOLS_DIR = PROJECT_DIR / "deploy" / "tools"
DATA_DIR = PROJECT_DIR / "deploy" / "minio-data"

RELEASE = "RELEASE.2024-12-18T13-15-44Z"
BINARY_URL = (
    f"https://github.com/minio/minio/releases/download/{RELEASE}/"
    f"minio.windows-amd64.{RELEASE}.exe"
)
BINARY_PATH = TOOLS_DIR / "minio.exe"


def load_env() -> dict[str, str]:
    """读取 .env 中的键值对（仅需少量变量，不引入额外依赖）。"""
    values: dict[str, str] = {}
    env_file = PROJECT_DIR / ".env"
    if env_file.exists():
        for raw in env_file.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip()
    return values


def download(force: bool = False) -> Path:
    """下载 MinIO 可执行文件。"""
    TOOLS_DIR.mkdir(parents=True, exist_ok=True)
    if BINARY_PATH.exists() and not force:
        print(f"[skip] MinIO 已存在：{BINARY_PATH}（{BINARY_PATH.stat().st_size / 1048576:.1f} MB）")
        return BINARY_PATH

    print(f"[download] {BINARY_URL}")
    # 关闭代理探测，避免使用本机失效的系统代理
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    urllib.request.install_opener(opener)

    temp_path = BINARY_PATH.with_suffix(".exe.part")
    started = time.perf_counter()
    with urllib.request.urlopen(BINARY_URL, timeout=120) as response, temp_path.open("wb") as out:
        total = int(response.headers.get("Content-Length", 0))
        received = 0
        while True:
            block = response.read(1024 * 256)
            if not block:
                break
            out.write(block)
            received += len(block)

    temp_path.replace(BINARY_PATH)
    print(
        f"[download] 完成：{BINARY_PATH.stat().st_size / 1048576:.1f} MB"
        f"（声明 {total / 1048576:.1f} MB，用时 {time.perf_counter() - started:.0f}s）"
    )
    return BINARY_PATH


def is_running(port: int = 9000) -> bool:
    """检测 MinIO 是否已在监听。"""
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(1.5)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def start(env: dict[str, str]) -> int:
    """启动 MinIO 服务（前台运行，建议放在独立终端或后台作业中）。"""
    access_key = env.get("MINIO_ACCESS_KEY", "minioadmin")
    secret_key = env.get("MINIO_SECRET_KEY", "minioadmin")
    api_port = env.get("MINIO_PORT", "9000")
    console_port = env.get("MINIO_CONSOLE_PORT", "9001")

    if is_running(int(api_port)):
        print(f"[skip] MinIO 已在 {api_port} 端口运行")
        return 0

    DATA_DIR.mkdir(parents=True, exist_ok=True)

    os.environ["MINIO_ROOT_USER"] = access_key
    os.environ["MINIO_ROOT_PASSWORD"] = secret_key

    command = [
        str(BINARY_PATH),
        "server",
        str(DATA_DIR),
        "--address",
        f":{api_port}",
        "--console-address",
        f":{console_port}",
    ]
    print(f"[start] {' '.join(command)}")
    print(f"[info] 控制台 http://127.0.0.1:{console_port}  账号 {access_key}")
    # 使用 inherit 让日志直达当前终端
    return subprocess.call(command)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="下载并启动 MinIO（Milvus 对象存储依赖）")
    parser.add_argument("--download-only", action="store_true", help="只下载不启动")
    parser.add_argument("--force", action="store_true", help="强制重新下载")
    args = parser.parse_args(argv)

    env = load_env()
    download(force=args.force)
    if args.download_only:
        return 0
    return start(env)


if __name__ == "__main__":
    sys.exit(main())
