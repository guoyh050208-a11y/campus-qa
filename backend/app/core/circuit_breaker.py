"""通用熔断器：独立、可测试、与具体服务解耦。

为什么独立成模块
----------------
熔断是**跨服务**的通用模式：对话模型（DeepSeek）与结构化判定服务（Jev）
都需要它，但两者的阈值、退避与错误分类完全不同。因此这里只实现状态机本身，
「哪些错误算失败」由调用方决定（见 `record_failure` 的 `kind` 参数与
`counted_kinds` 白名单），配置也由调用方注入。

状态
----
```
       失败达阈值               冷却到期
CLOSED ──────────► OPEN ──────────────────► HALF_OPEN
  ▲                 ▲                           │
  │  探测成功        │  探测失败（熔断更久）        │
  └─────────────────┴───────────────────────────┘
```

记录字段（对外 `snapshot()`）
-----------------------------
`failure_count`、`circuit_state`、`opened_at`、`last_failure`、`last_success`
——这是需求明确要求的五项；另附 `remaining_open_seconds`、`trips`、
`half_open_probe_in_flight`、`suspended_reason` 便于运维定位。

设计要点
--------
1. **时间源可注入**：测试用假时钟精确验证 30 秒 / 60 秒时序，不真正 sleep；
2. **线程安全**：FastAPI 同步端点在线程池中执行，必须加锁；
3. **熔断期间不发请求**：由调用方在 `allow_request()` 返回 False 时直接短路，
   这是熔断唯一的意义；
4. **半开只放一个探测**：并发请求也只放行一个，避免「半开瞬间被打满」。
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime


class CircuitState:
    """熔断状态。"""

    CLOSED = "CLOSED"
    OPEN = "OPEN"
    HALF_OPEN = "HALF_OPEN"

    ALL = (CLOSED, OPEN, HALF_OPEN)


def _iso(timestamp: float | None) -> str | None:
    """把墙钟时间戳转成 ISO 字符串（供日志与报告阅读）。"""
    if timestamp is None:
        return None
    return datetime.fromtimestamp(timestamp, tz=UTC).isoformat()


@dataclass(frozen=True)
class CircuitSnapshot:
    """熔断器状态快照（可直接序列化为 JSON 写入日志或接口响应）。"""

    failure_count: int
    circuit_state: str
    opened_at: float | None
    last_failure: str
    last_success: float | None
    open_seconds: float = 0.0
    remaining_open_seconds: float = 0.0
    trips: int = 0
    half_open_probe_in_flight: bool = False
    suspended_reason: str = ""
    counted_kinds: tuple[str, ...] = field(default_factory=tuple)

    @property
    def is_open(self) -> bool:
        return self.circuit_state == CircuitState.OPEN

    @property
    def opened_at_iso(self) -> str | None:
        return _iso(self.opened_at)

    @property
    def last_success_iso(self) -> str | None:
        return _iso(self.last_success)

    def describe(self) -> str:
        """一句话说明，用于健康检查与管理端展示。"""
        if self.circuit_state == CircuitState.CLOSED:
            return f"正常（连续失败 {self.failure_count}）"
        if self.circuit_state == CircuitState.HALF_OPEN:
            return "半开：正在探测"
        reason = f"：{self.suspended_reason}" if self.suspended_reason else ""
        return f"熔断中，{self.remaining_open_seconds:.0f} 秒后重试{reason}"

    def to_dict(self) -> dict:
        """给日志/接口用的扁平结构（不含任何密钥）。"""
        return {
            "failure_count": self.failure_count,
            "circuit_state": self.circuit_state,
            "opened_at": self.opened_at_iso,
            "last_failure": self.last_failure,
            "last_success": self.last_success_iso,
            "open_seconds": self.open_seconds,
            "remaining_open_seconds": round(self.remaining_open_seconds, 1),
            "trips": self.trips,
            "half_open_probe_in_flight": self.half_open_probe_in_flight,
            "suspended_reason": self.suspended_reason,
        }


class CircuitBreaker:
    """连续失败熔断器。

    参数
    ----
    failure_threshold: 连续失败多少次后熔断（`>= 1`）
    open_seconds: 首次熔断时长
    open_seconds_extended: 半开探测失败后的熔断时长（通常更长）
    suspended_seconds: `suspend()` 的默认停用时长（需要人工处理的故障）
    counted_kinds: 计入失败的错误类型白名单；空表示接受任意类型
    clock: 单调时钟，可注入用于测试（驱动熔断时序）
    wall_clock: 墙钟时间，可注入用于测试（只用于记录可读时间戳）
    """

    def __init__(
        self,
        *,
        failure_threshold: int = 3,
        open_seconds: float = 30.0,
        open_seconds_extended: float = 60.0,
        suspended_seconds: float = 3600.0,
        counted_kinds: tuple[str, ...] = (),
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        self.failure_threshold = max(1, int(failure_threshold))
        self.open_seconds = max(0.0, float(open_seconds))
        self.open_seconds_extended = max(0.0, float(open_seconds_extended))
        self.suspended_seconds = max(0.0, float(suspended_seconds))
        self.counted_kinds = tuple(counted_kinds)
        self._clock = clock
        self._wall_clock = wall_clock

        self._lock = threading.Lock()
        self._state = CircuitState.CLOSED
        self._failures = 0
        self._open_until = 0.0
        self._current_open_seconds = 0.0
        self._opened_at: float | None = None
        self._trips = 0
        self._probe_in_flight = False
        self._last_failure = ""
        self._last_failure_at: float | None = None
        self._last_success: float | None = None
        self._suspended_reason = ""

    # ------------------------------------------------------------------
    # 调用方接口
    # ------------------------------------------------------------------

    def allow_request(self) -> bool:
        """是否放行本次请求。

        - CLOSED：放行；
        - OPEN 且未到期：拒绝（调用方必须**直接返回、不发请求**）；
        - OPEN 且已到期：转 HALF_OPEN，放行**唯一一次**探测；
        - HALF_OPEN：已有探测在途则拒绝。
        """
        now = self._clock()
        with self._lock:
            if self._state == CircuitState.CLOSED:
                return True

            if self._state == CircuitState.OPEN:
                if now < self._open_until:
                    return False
                self._state = CircuitState.HALF_OPEN
                self._probe_in_flight = True
                return True

            if self._probe_in_flight:
                return False
            self._probe_in_flight = True
            return True

    def record_success(self) -> None:
        """成功：关闭熔断并清零失败计数。"""
        wall = self._wall_clock()
        with self._lock:
            self._state = CircuitState.CLOSED
            self._failures = 0
            self._open_until = 0.0
            self._current_open_seconds = 0.0
            self._opened_at = None
            self._probe_in_flight = False
            self._suspended_reason = ""
            self._last_success = wall

    def record_failure(self, kind: str) -> bool:
        """记录一次失败，返回是否因此**触发了熔断**。

        `kind` 必须属于构造时给出的 `counted_kinds`（白名单为空时不校验）。
        不在白名单内的错误（如 429 限流、401/403 鉴权问题）由调用方**不要调用本方法**，
        因为它们需要的是退避或人工处理，而不是熔断。
        """
        if self.counted_kinds and kind not in self.counted_kinds:
            raise ValueError(f"该错误类型不计入熔断：{kind}")

        now = self._clock()
        wall = self._wall_clock()
        with self._lock:
            self._last_failure = kind
            self._last_failure_at = wall

            if self._state == CircuitState.HALF_OPEN or self._probe_in_flight:
                # 半开探测失败 → 立刻再熔断，时长更长
                self._probe_in_flight = False
                self._open(self.open_seconds_extended, now, wall)
                return True

            self._failures += 1
            if self._failures >= self.failure_threshold:
                self._open(self.open_seconds, now, wall)
                return True
            return False

    def suspend(self, reason: str, *, seconds: float | None = None) -> None:
        """长时间停止调用（余额不足、额度耗尽等需要人工处理的情况）。"""
        now = self._clock()
        wall = self._wall_clock()
        with self._lock:
            self._suspended_reason = reason
            self._open(self.suspended_seconds if seconds is None else seconds, now, wall)

    def snapshot(self) -> CircuitSnapshot:
        now = self._clock()
        with self._lock:
            remaining = max(0.0, self._open_until - now) if self._state == CircuitState.OPEN else 0.0
            return CircuitSnapshot(
                failure_count=self._failures,
                circuit_state=self._state,
                opened_at=self._opened_at,
                last_failure=self._last_failure,
                last_success=self._last_success,
                open_seconds=self._current_open_seconds,
                remaining_open_seconds=remaining,
                trips=self._trips,
                half_open_probe_in_flight=self._probe_in_flight,
                suspended_reason=self._suspended_reason,
                counted_kinds=self.counted_kinds,
            )

    def reset(self) -> None:
        """彻底复位（配置变更后或测试中使用）。"""
        with self._lock:
            self._state = CircuitState.CLOSED
            self._failures = 0
            self._open_until = 0.0
            self._current_open_seconds = 0.0
            self._opened_at = None
            self._trips = 0
            self._probe_in_flight = False
            self._last_failure = ""
            self._last_failure_at = None
            self._last_success = None
            self._suspended_reason = ""

    # ------------------------------------------------------------------

    def _open(self, seconds: float, now: float, wall: float) -> None:
        """进入熔断（调用方必须已持锁）。

        `_open_until` 用单调时钟驱动判断；`_opened_at` 记录墙钟时间，
        只用于日志与报告展示（单调时钟无法换算成人类可读时间）。
        """
        self._state = CircuitState.OPEN
        self._current_open_seconds = seconds
        self._open_until = now + seconds
        self._opened_at = wall
        self._probe_in_flight = False
        self._trips += 1


__all__ = [
    "CircuitBreaker",
    "CircuitSnapshot",
    "CircuitState",
]
