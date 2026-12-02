"""Jev 调用的熔断策略与调用统计。

熔断器本身是通用模块（`app/core/circuit_breaker.py`）；本模块只负责
**把 Jev 的错误分类映射到熔断器**，并记录调用统计。

计入熔断的失败（瞬时故障）
--------------------------
超时、连接失败、HTTP 500 / 502 / 503 / 504。

不计入熔断的失败
----------------
- **HTTP 429 限流**：按 2s → 4s → 8s → 16s 指数退避重试；限流会自愈，
  熔断反而会放大问题；
- **HTTP 401 / 403**：Key 或权限问题，重试与熔断都会掩盖它，必须让人看见；
- **余额不足**：不重试，直接长时间停用（`suspend`）并进入降级流程；
- **其它 4xx**：请求体/模型名等配置问题，熔断解决不了。

统计口径见 `JevMetrics`：调用次数、成功/失败、429、熔断次数、
平均响应时间、累计 cost_usd、最后一次 credits_remaining_usd。
`cost_usd` 与 `credits_remaining_usd` **只取接口真实返回的字段**，
接口没返回就记 `None`，绝不按 token 数推算。
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field

from app.core.circuit_breaker import CircuitBreaker, CircuitSnapshot, CircuitState
from app.core.config import settings


class FailureKind:
    """Jev 的失败分类。"""

    TIMEOUT = "timeout"
    CONNECTION = "connection_error"
    SERVER = "server_error"  # HTTP 500/502/503/504
    DEGRADED = "degraded"  # 判定退化（可选计入）


#: 计入熔断的失败类型（瞬时故障）
COUNTED_KINDS: tuple[str, ...] = (
    FailureKind.TIMEOUT,
    FailureKind.CONNECTION,
    FailureKind.SERVER,
    FailureKind.DEGRADED,
)


def build_jev_circuit_breaker() -> CircuitBreaker:
    """按配置构造 Jev 熔断器。"""
    return CircuitBreaker(
        failure_threshold=settings.jev_circuit_failure_threshold,
        open_seconds=settings.jev_circuit_open_seconds,
        open_seconds_extended=settings.jev_circuit_open_seconds_extended,
        suspended_seconds=settings.jev_circuit_suspended_seconds,
        counted_kinds=COUNTED_KINDS,
    )


@dataclass
class JevMetrics:
    """Jev 调用统计（进程内，线程安全）。

    `cost_usd_total` 与 `last_credits_remaining_usd` 只来自接口返回值；
    接口未提供时保持 `None` / 0，不做任何推测。
    """

    calls: int = 0
    successes: int = 0
    failures: int = 0
    rate_limited: int = 0
    circuit_open: int = 0
    insufficient_balance: int = 0
    degraded: int = 0
    trips: int = 0
    latency_ms_total: int = 0
    latency_ms_max: int = 0
    cost_usd_total: float = 0.0
    cost_samples: int = 0
    last_cost_usd: float | None = None
    last_credits_remaining_usd: float | None = None
    last_error: str = ""
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    # ------------------------------------------------------------------

    def record_call(self) -> None:
        with self._lock:
            self.calls += 1

    def record_success(
        self,
        *,
        latency_ms: int,
        cost_usd: float | None = None,
        credits_remaining_usd: float | None = None,
        degraded: bool = False,
    ) -> None:
        with self._lock:
            self.successes += 1
            self._record_latency(latency_ms)
            if degraded:
                self.degraded += 1
            if cost_usd is not None:
                self.cost_usd_total += float(cost_usd)
                self.cost_samples += 1
                self.last_cost_usd = float(cost_usd)
            if credits_remaining_usd is not None:
                self.last_credits_remaining_usd = float(credits_remaining_usd)

    def record_failure(self, *, error: str, latency_ms: int = 0, rate_limited: bool = False) -> None:
        with self._lock:
            self.failures += 1
            self.last_error = error
            if rate_limited:
                self.rate_limited += 1
            self._record_latency(latency_ms)

    def record_circuit_open(self) -> None:
        """熔断期间被跳过调用（没有发出网络请求）。"""
        with self._lock:
            self.circuit_open += 1

    def record_insufficient_balance(self) -> None:
        with self._lock:
            self.insufficient_balance += 1

    def record_trip(self) -> None:
        with self._lock:
            self.trips += 1

    # ------------------------------------------------------------------

    def snapshot(self) -> dict:
        with self._lock:
            avg = round(self.latency_ms_total / self.successes, 1) if self.successes else 0.0
            return {
                "calls": self.calls,
                "successes": self.successes,
                "failures": self.failures,
                "rate_limited": self.rate_limited,
                "circuit_open": self.circuit_open,
                "insufficient_balance": self.insufficient_balance,
                "degraded": self.degraded,
                "trips": self.trips,
                "success_rate": (
                    round(self.successes / self.calls, 4) if self.calls else 0.0
                ),
                "avg_latency_ms": avg,
                "max_latency_ms": self.latency_ms_max,
                "cost_usd_total": round(self.cost_usd_total, 6),
                "cost_samples": self.cost_samples,
                "last_cost_usd": self.last_cost_usd,
                "last_credits_remaining_usd": self.last_credits_remaining_usd,
                "last_error": self.last_error,
            }

    def reset(self) -> None:
        with self._lock:
            self.calls = 0
            self.successes = 0
            self.failures = 0
            self.rate_limited = 0
            self.circuit_open = 0
            self.insufficient_balance = 0
            self.degraded = 0
            self.latency_ms_total = 0
            self.latency_ms_max = 0
            self.cost_usd_total = 0.0
            self.cost_samples = 0
            self.last_cost_usd = None
            self.last_credits_remaining_usd = None
            self.last_error = ""
            self.trips = 0

    # ------------------------------------------------------------------

    def _record_latency(self, latency_ms: int) -> None:
        """只统计**成功调用**的耗时，失败耗时会被超时值污染。"""
        value = max(0, int(latency_ms))
        if value:
            self.latency_ms_total += value
            self.latency_ms_max = max(self.latency_ms_max, value)


#: 进程内单例（统计本身无状态依赖，进程重启即清零）
_metrics = JevMetrics()


def get_jev_metrics() -> JevMetrics:
    return _metrics


def reset_jev_metrics() -> None:
    _metrics.reset()


def extract_usage(body: dict) -> tuple[float | None, float | None]:
    """从 Jev 响应中提取真实费用字段。

    真实协议（含兼容网关）会在 `usage` 里给出：
    `{"input_tokens":…, "output_tokens":…, "cost_usd":…, "credits_remaining_usd":…}`。

    **只读取确实存在的字段**：没有就返回 `(None, None)`，
    绝不用 token 数推算费用。
    """
    usage = body.get("usage")
    if not isinstance(usage, dict):
        return None, None

    def _as_float(value: object) -> float | None:
        if isinstance(value, bool) or value is None:
            return None
        if isinstance(value, int | float):
            return float(value)
        if isinstance(value, str):
            try:
                return float(value)
            except ValueError:
                return None
        return None

    return _as_float(usage.get("cost_usd")), _as_float(usage.get("credits_remaining_usd"))


__all__ = [
    "COUNTED_KINDS",
    "CircuitSnapshot",
    "CircuitState",
    "FailureKind",
    "JevMetrics",
    "build_jev_circuit_breaker",
    "extract_usage",
    "get_jev_metrics",
    "reset_jev_metrics",
]
