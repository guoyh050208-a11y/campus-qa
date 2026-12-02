"""Milvus 向量库客户端。

阶段 1 只提供连接管理与健康检查；Collection 定义、索引与混合检索在阶段 4 实现。
pymilvus 为可选依赖：未安装时应用仍可正常启动，健康检查返回 not_configured，
以便在不启动 Milvus 的开发环境下先完成其他阶段。
"""

from __future__ import annotations

from app.core.config import settings
from app.core.logging import get_logger

logger = get_logger(__name__)

try:  # pragma: no cover - 取决于运行环境是否安装 pymilvus
    from pymilvus import MilvusClient as _MilvusClient  # type: ignore[import-not-found]

    PYMILVUS_AVAILABLE = True
except ImportError:  # pragma: no cover
    _MilvusClient = None  # type: ignore[assignment]
    PYMILVUS_AVAILABLE = False


_client: object | None = None


def get_milvus_client() -> object:
    """获取 Milvus 客户端（懒加载单例）。未安装 pymilvus 时抛出 RuntimeError。"""
    global _client
    if not PYMILVUS_AVAILABLE:
        raise RuntimeError("未安装 pymilvus，无法连接 Milvus（阶段 4 安装）")
    if _client is None:
        _client = _MilvusClient(
            uri=settings.milvus_uri,
            timeout=settings.milvus_timeout_seconds,
        )
    return _client


def close_milvus() -> None:
    global _client
    _client = None


def check_milvus() -> tuple[bool, str]:
    """健康检查：返回 (是否可用, 说明)。

    阶段 1 尚未安装 pymilvus 时返回 (False, "not_configured")，
    /health 接口会把它标记为 skipped 而非 failed。
    """
    if not PYMILVUS_AVAILABLE:
        return False, "not_configured: 阶段 4 安装 pymilvus 后启用"
    try:
        client = get_milvus_client()
        client.list_collections()  # type: ignore[attr-defined]
        return True, "ok"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"
