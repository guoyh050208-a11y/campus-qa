"""Redis 客户端：用于缓存、限流与异步任务状态。

设计要点：
- 懒加载单例，避免导入时就连接（测试环境与未启动 Redis 时也能导入应用）。
- 统一加 key 前缀，便于与其他应用共库时隔离。
- 提供健康检查与安全关闭。
"""

from __future__ import annotations

import contextlib
import threading
from typing import Any

import redis
from redis.exceptions import RedisError

from app.core.config import settings
from app.core.logging import get_logger

logger = get_logger(__name__)

_client: redis.Redis | None = None
_lock = threading.Lock()


def get_redis() -> redis.Redis:
    """获取 Redis 客户端（懒加载单例）。"""
    global _client
    if _client is None:
        with _lock:
            if _client is None:
                _client = redis.Redis(
                    host=settings.redis_host,
                    port=settings.redis_port,
                    password=settings.redis_password or None,
                    db=settings.redis_db,
                    decode_responses=True,
                    socket_connect_timeout=3,
                    socket_timeout=5,
                    health_check_interval=30,
                )
    return _client


def close_redis() -> None:
    """关闭连接池（应用 shutdown 时调用）。"""
    global _client
    if _client is not None:
        with contextlib.suppress(Exception):  # 关闭失败不影响进程退出
            _client.close()
        _client = None


def key(*parts: Any) -> str:
    """构造带前缀的 Redis key，例如 key("session", 42) -> campusqa:session:42。"""
    return settings.redis_key_prefix + ":".join(str(part) for part in parts)


def check_redis() -> tuple[bool, str]:
    """健康检查：返回 (是否可用, 说明)。"""
    try:
        get_redis().ping()
        return True, "ok"
    except RedisError as exc:
        return False, f"{type(exc).__name__}: {exc}"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


class RateLimiter:
    """基于 Redis 固定窗口计数器的限流器。

    阶段 1 提供可复用实现；阶段 2 在登录等接口上启用。
    设计为「Redis 不可用时放行」，避免限流组件故障导致业务整体不可用，
    同时记录告警日志以便运维介入。
    """

    def __init__(self, prefix: str = "rl") -> None:
        self.prefix = prefix

    @staticmethod
    def parse_rule(rule: str) -> tuple[int, int]:
        """把 "20/minute" 解析为 (次数, 窗口秒数)。"""
        units = {"second": 1, "minute": 60, "hour": 3600, "day": 86400}
        try:
            limit_part, unit_part = rule.strip().split("/", 1)
            limit = int(limit_part)
            window = units[unit_part.strip().lower()]
        except (ValueError, KeyError) as exc:
            raise ValueError(f"非法限流规则: {rule!r}，示例: 20/minute") from exc
        return limit, window

    def hit(self, identity: str, rule: str) -> tuple[bool, int]:
        """记录一次访问。返回 (是否允许, 剩余可请求次数)。

        配置写错（例如把 "20/minute" 写成 "20"）时必须**放行并告警**，
        不能让一个配置笔误把登录接口变成 500——限流是保护措施，不是单点故障。
        """
        try:
            limit, window = self.parse_rule(rule)
        except ValueError as exc:
            logger.warning(f"限流规则非法，本次放行: {exc}")
            return True, 0
        redis_key = key(self.prefix, identity)
        try:
            client = get_redis()
            pipe = client.pipeline()
            pipe.incr(redis_key)
            pipe.ttl(redis_key)
            current, ttl = pipe.execute()
            current = int(current)
            if ttl is None or int(ttl) < 0:
                client.expire(redis_key, window)
            return current <= limit, max(0, limit - current)
        except RedisError as exc:
            logger.warning(f"限流组件不可用，本次放行: {type(exc).__name__}")
            return True, limit

    def reset(self, identity: str) -> None:
        with contextlib.suppress(RedisError):
            get_redis().delete(key(self.prefix, identity))


rate_limiter = RateLimiter()
