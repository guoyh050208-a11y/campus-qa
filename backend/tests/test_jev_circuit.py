"""Jev 熔断与重试策略测试。

策略（用户给定参数）：

| 事件 | 期望行为 |
|---|---|
| 超时 / 连接失败 / HTTP 500、502、503、504 | 计入连续失败；3 次 → 熔断 30 秒 |
| 熔断期间 | **不发网络请求**，直接返回 |
| 30 秒后 | 半开，只放 1 次探测 |
| 探测成功 | 恢复正常 |
| 探测失败 | 再熔断 60 秒 |
| 429 限流 | 不熔断，按 2s→4s→8s→16s 指数退避 |
| 401 / 403 | 不重试、不熔断 |
| 余额不足 | 长时间停止调用，不重试 |

时间用**注入的假时钟**推进，不真正 sleep；退避等待也通过 monkeypatch `time.sleep`
记录，因此整个文件在毫秒级完成。
"""

from __future__ import annotations

import json

import httpx
import pytest

from app.core.circuit_breaker import CircuitBreaker
from app.core.config import settings
from app.services.jev_circuit import COUNTED_KINDS, FailureKind
from app.services.jev_client import (
    ERROR_BAD_PAYLOAD,
    ERROR_CIRCUIT_OPEN,
    ERROR_CONNECTION,
    ERROR_INSUFFICIENT_BALANCE,
    ERROR_RATE_LIMITED,
    ERROR_SERVER,
    ERROR_TIMEOUT,
    ERROR_UNAUTHORIZED,
    JevClient,
    is_degraded_verdict,
    parse_jev_response,
    reset_jev_client,
)

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# 测试替身
# ---------------------------------------------------------------------------


class FakeClock:
    """可推进的单调时钟。"""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class ProgrammedTransport(httpx.BaseTransport):
    """按脚本依次返回响应的传输层；记录调用次数。"""

    def __init__(self, *responses: object) -> None:
        # 每项可以是 dict（JSON 响应）、int（状态码）、Exception（抛出）
        self.responses = list(responses)
        self.calls = 0

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        if not self.responses:
            raise AssertionError("传输层被调用的次数超出预期")
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        if isinstance(item, int):
            return httpx.Response(item, json={"detail": {"error_type": "server_error"}})
        return httpx.Response(200, json=item)


def make_answers(domain: str = "academic", confidence: float = 0.95, **flags: float) -> dict:
    """构造真实协议响应。"""
    probabilities = {"academic": 0.02, "student_affairs": 0.02, "campus_life": 0.02, "unknown": 0.02}
    probabilities[domain] = confidence
    return {
        "model": "jev-1.13.0",
        "answers": {
            "primary_domain": {
                "type": "choice",
                "choice": domain,
                "confidence": confidence,
                "probabilities": probabilities,
            },
            "academic_needed": {"type": "noul", "noul": flags.get("academic", 0.95)},
            "student_affairs_needed": {"type": "noul", "noul": flags.get("student_affairs", 0.05)},
            "campus_life_needed": {"type": "noul", "noul": flags.get("campus_life", 0.05)},
            "high_risk": {"type": "noul", "noul": 0.1},
            "human_review": {"type": "noul", "noul": 0.1},
        },
        "usage": {"input_tokens": 100, "output_tokens": 0},
    }


def degraded_answers() -> dict:
    """网关降级时实测的响应形态：unknown + 各领域概率都很低。"""
    return {
        "model": "jev-1.13.0",
        "answers": {
            "primary_domain": {
                "type": "choice",
                "choice": "unknown",
                "confidence": 1.0,
                "probabilities": {
                    "academic": 0.2,
                    "student_affairs": 0.2,
                    "campus_life": 0.2,
                    "unknown": 0.4,
                },
            },
            "academic_needed": {"type": "noul", "noul": 0.32},
            "student_affairs_needed": {"type": "noul", "noul": 0.22},
            "campus_life_needed": {"type": "noul", "noul": 0.21},
            "high_risk": {"type": "noul", "noul": 0.21},
            "human_review": {"type": "noul", "noul": 0.58},
        },
    }


@pytest.fixture
def jev_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "jev_enabled", True)
    monkeypatch.setattr(settings, "jev_api_key", "test-key-not-real")
    reset_jev_client()
    yield
    reset_jev_client()


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """记录退避等待，避免测试真的 sleep。"""
    recorded: list[float] = []
    monkeypatch.setattr("app.services.jev_client.time.sleep", lambda value: recorded.append(value))
    return recorded


def build_client(
    transport: httpx.BaseTransport,
    clock: FakeClock,
    *,
    threshold: int = 3,
    open_seconds: float = 30.0,
    extended: float = 60.0,
    suspended: float = 3600.0,
) -> JevClient:
    circuit = CircuitBreaker(
        counted_kinds=COUNTED_KINDS,
        failure_threshold=threshold,
        open_seconds=open_seconds,
        open_seconds_extended=extended,
        suspended_seconds=suspended,
        clock=clock,
    )
    return JevClient(
        api_key="test-key-not-real",
        base_url="https://example.invalid",
        decide_path="/api/v1/decide",
        timeout=12.0,
        connect_timeout=5.0,
        transport=transport,
        circuit=circuit,
    )


# ---------------------------------------------------------------------------
# 熔断状态机
# ---------------------------------------------------------------------------


class TestCircuitStateMachine:
    def test_opens_after_three_consecutive_timeouts(self, jev_enabled: None) -> None:
        clock = FakeClock()
        transport = ProgrammedTransport(
            httpx.ReadTimeout("t1"), httpx.ReadTimeout("t2"), httpx.ReadTimeout("t3")
        )
        client = build_client(transport, clock)

        for _ in range(3):
            result = client.decide(sanitized_query="重修怎么报名")
            assert result.error == ERROR_TIMEOUT

        snapshot = client.circuit.snapshot()
        assert snapshot.circuit_state == "OPEN"
        assert snapshot.trips == 1
        assert snapshot.open_seconds == 30.0
        assert snapshot.remaining_open_seconds == pytest.approx(30.0)

    @pytest.mark.parametrize("status", [500, 502, 503, 504])
    def test_server_errors_count_towards_circuit(self, jev_enabled: None, status: int) -> None:
        clock = FakeClock()
        client = build_client(ProgrammedTransport(status, status, status), clock)
        for _ in range(3):
            assert client.decide(sanitized_query="重修").error == ERROR_SERVER
        assert client.circuit.snapshot().circuit_state == "OPEN"

    def test_connection_failure_counts(self, jev_enabled: None, sleeps: list[float]) -> None:
        clock = FakeClock()
        # 每次调用会先原地重试一次连接错误，因此 3 次调用需要 6 个异常
        transport = ProgrammedTransport(*([httpx.ConnectError("boom")] * 6))
        client = build_client(transport, clock, threshold=2)
        for _ in range(2):
            assert client.decide(sanitized_query="重修").error == ERROR_CONNECTION
        assert client.circuit.snapshot().circuit_state == "OPEN"

    def test_open_circuit_skips_network_entirely(self, jev_enabled: None) -> None:
        """熔断期间必须**不发请求**——这正是熔断的意义。"""
        clock = FakeClock()
        transport = ProgrammedTransport(*([httpx.ReadTimeout("t")] * 3))
        client = build_client(transport, clock)
        for _ in range(3):
            client.decide(sanitized_query="重修")
        calls_after_trip = transport.calls

        result = client.decide(sanitized_query="重修")
        assert result.error == ERROR_CIRCUIT_OPEN
        assert "熔断" in result.error_message
        assert transport.calls == calls_after_trip, "熔断期间不得再发起网络请求"

    def test_half_open_after_cooldown_allows_one_probe(self, jev_enabled: None) -> None:
        clock = FakeClock()
        transport = ProgrammedTransport(
            httpx.ReadTimeout("t"), httpx.ReadTimeout("t"), httpx.ReadTimeout("t"), make_answers()
        )
        client = build_client(transport, clock)
        for _ in range(3):
            client.decide(sanitized_query="重修")
        assert client.circuit.snapshot().circuit_state == "OPEN"

        calls_at_trip = transport.calls
        clock.advance(30.0)
        # 半开：第一次放行，成功则恢复
        result = client.decide(sanitized_query="重修")
        assert result.ok
        assert transport.calls == calls_at_trip + 1
        assert client.circuit.snapshot().circuit_state == "CLOSED"
        assert client.circuit.snapshot().failure_count == 0

    def test_half_open_failure_opens_for_sixty_seconds(self, jev_enabled: None) -> None:
        clock = FakeClock()
        transport = ProgrammedTransport(
            httpx.ReadTimeout("t"), httpx.ReadTimeout("t"), httpx.ReadTimeout("t"), httpx.ReadTimeout("probe")
        )
        client = build_client(transport, clock)
        for _ in range(3):
            client.decide(sanitized_query="重修")

        clock.advance(30.0)
        assert client.decide(sanitized_query="重修").error == ERROR_TIMEOUT

        snapshot = client.circuit.snapshot()
        assert snapshot.circuit_state == "OPEN"
        assert snapshot.open_seconds == 60.0
        assert snapshot.remaining_open_seconds == pytest.approx(60.0)
        assert snapshot.trips == 2

        # 60 秒未到仍然拒绝
        clock.advance(59.0)
        assert client.decide(sanitized_query="重修").error == ERROR_CIRCUIT_OPEN

    def test_success_resets_failure_counter(self, jev_enabled: None) -> None:
        clock = FakeClock()
        transport = ProgrammedTransport(
            httpx.ReadTimeout("t"), httpx.ReadTimeout("t"), make_answers(), httpx.ReadTimeout("t")
        )
        client = build_client(transport, clock)
        client.decide(sanitized_query="重修")
        client.decide(sanitized_query="重修")
        assert client.circuit.snapshot().failure_count == 2

        assert client.decide(sanitized_query="重修").ok
        assert client.circuit.snapshot().failure_count == 0

        client.decide(sanitized_query="重修")
        assert client.circuit.snapshot().circuit_state == "CLOSED", "计数已清零，不应熔断"

    def test_concurrent_half_open_allows_single_probe(self, jev_enabled: None) -> None:
        """半开时并发请求只能有一个被放行。"""
        clock = FakeClock()
        client = build_client(ProgrammedTransport(make_answers()), clock)
        client.circuit.record_failure(FailureKind.TIMEOUT)
        client.circuit.record_failure(FailureKind.TIMEOUT)
        client.circuit.record_failure(FailureKind.TIMEOUT)
        clock.advance(30.0)

        allowed = [client.circuit.allow_request() for _ in range(5)]
        assert allowed.count(True) == 1


# ---------------------------------------------------------------------------
# 429：退避但不熔断
# ---------------------------------------------------------------------------


class TestRateLimit:
    def test_uses_exponential_backoff_and_does_not_trip(self, jev_enabled: None, sleeps: list[float]) -> None:
        clock = FakeClock()
        transport = ProgrammedTransport(429, 429, 429, 429, 429)
        client = build_client(transport, clock)

        result = client.decide(sanitized_query="重修")

        assert result.error == ERROR_RATE_LIMITED
        assert sleeps == [2, 4, 8, 16], "退避序列必须是 2s→4s→8s→16s"
        assert transport.calls == 5, "四次退避 + 最后一次确认失败"
        assert client.circuit.snapshot().circuit_state == "CLOSED", "限流不得触发熔断"
        assert client.circuit.snapshot().failure_count == 0

    def test_recovers_after_backoff(self, jev_enabled: None, sleeps: list[float]) -> None:
        clock = FakeClock()
        transport = ProgrammedTransport(429, 429, make_answers())
        client = build_client(transport, clock)

        assert client.decide(sanitized_query="重修").ok
        assert sleeps == [2, 4]
        assert client.circuit.snapshot().circuit_state == "CLOSED"


# ---------------------------------------------------------------------------
# 不重试、不熔断的错误
# ---------------------------------------------------------------------------


class TestNonRetryable:
    @pytest.mark.parametrize("status", [401, 403])
    def test_auth_errors_do_not_retry_or_trip(
        self, jev_enabled: None, sleeps: list[float], status: int
    ) -> None:
        clock = FakeClock()
        transport = ProgrammedTransport(status)
        client = build_client(transport, clock)

        result = client.decide(sanitized_query="重修")

        assert result.error == ERROR_UNAUTHORIZED
        assert transport.calls == 1, "认证错误不得重试"
        assert sleeps == []
        assert client.circuit.snapshot().circuit_state == "CLOSED", "认证错误不得熔断"
        assert client.circuit.snapshot().failure_count == 0

    def test_repeated_auth_errors_never_trip(self, jev_enabled: None) -> None:
        """即使连续 10 次 401，也不应熔断——否则 Key 过期会被静默掩盖。"""
        clock = FakeClock()
        client = build_client(ProgrammedTransport(*([401] * 10)), clock)
        for _ in range(10):
            assert client.decide(sanitized_query="重修").error == ERROR_UNAUTHORIZED
        assert client.circuit.snapshot().circuit_state == "CLOSED"

    def test_bad_request_does_not_trip(self, jev_enabled: None) -> None:
        clock = FakeClock()
        client = build_client(ProgrammedTransport(*([400] * 5)), clock)
        for _ in range(5):
            assert client.decide(sanitized_query="重修").error == ERROR_BAD_PAYLOAD
        assert client.circuit.snapshot().circuit_state == "CLOSED"


# ---------------------------------------------------------------------------
# 余额不足：停止调用
# ---------------------------------------------------------------------------


class TestInsufficientBalance:
    def test_http_402_suspends_calls(self, jev_enabled: None, sleeps: list[float]) -> None:
        clock = FakeClock()
        transport = ProgrammedTransport(402)
        client = build_client(transport, clock)

        result = client.decide(sanitized_query="重修")

        assert result.error == ERROR_INSUFFICIENT_BALANCE
        assert transport.calls == 1, "余额不足不得重试"
        assert sleeps == []
        snapshot = client.circuit.snapshot()
        assert snapshot.circuit_state == "OPEN"
        assert snapshot.remaining_open_seconds == pytest.approx(3600.0)
        assert "余额" in snapshot.suspended_reason

    def test_insufficient_keyword_in_body_suspends(self, jev_enabled: None) -> None:
        clock = FakeClock()

        class BodyTransport(httpx.BaseTransport):
            def handle_request(self, request: httpx.Request) -> httpx.Response:
                return httpx.Response(
                    400,
                    json={"error": "Insufficient credits remaining for this account"},
                )

        client = build_client(BodyTransport(), clock)
        result = client.decide(sanitized_query="重修")

        assert result.error == ERROR_INSUFFICIENT_BALANCE
        assert client.circuit.snapshot().circuit_state == "OPEN"

    def test_suspended_circuit_skips_network(self, jev_enabled: None) -> None:
        clock = FakeClock()
        transport = ProgrammedTransport(402, make_answers())
        client = build_client(transport, clock)
        client.decide(sanitized_query="重修")
        calls = transport.calls

        # 余额挂起后的再次调用：既不联网，也要把「余额不足」而不是笼统的「熔断」
        # 暴露给调用方——两者需要完全不同的处置动作（充值 vs 等待恢复）。
        again = client.decide(sanitized_query="重修")
        assert again.error == ERROR_INSUFFICIENT_BALANCE
        assert transport.calls == calls


# ---------------------------------------------------------------------------
# 判定退化
# ---------------------------------------------------------------------------


class TestDegradedVerdict:
    def test_detects_real_degraded_payload(self) -> None:
        decision = parse_jev_response(degraded_answers())
        assert decision.primary_domain == "unknown"
        assert is_degraded_verdict(decision) is True

    def test_healthy_unknown_is_not_degraded(self) -> None:
        """真正「与校园无关」的问题也会判 unknown，但它带着高置信度的领域概率。"""
        payload = degraded_answers()
        payload["answers"]["academic_needed"]["noul"] = 0.05
        payload["answers"]["student_affairs_needed"]["noul"] = 0.05
        payload["answers"]["campus_life_needed"]["noul"] = 0.9
        decision = parse_jev_response(payload)
        assert decision.primary_domain == "unknown"
        assert is_degraded_verdict(decision) is False

    def test_not_counted_by_default(self, jev_enabled: None) -> None:
        clock = FakeClock()
        client = build_client(ProgrammedTransport(*([degraded_answers()] * 5)), clock)
        for _ in range(5):
            assert client.decide(sanitized_query="重修").error != ERROR_CIRCUIT_OPEN
        assert client.circuit.snapshot().circuit_state == "CLOSED"

    def test_counted_when_enabled(self, jev_enabled: None, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "jev_circuit_trip_on_degraded", True)
        clock = FakeClock()
        client = build_client(ProgrammedTransport(*([degraded_answers()] * 3)), clock)
        for _ in range(3):
            client.decide(sanitized_query="重修")
        assert client.circuit.snapshot().circuit_state == "OPEN"


# ---------------------------------------------------------------------------
# 与既有链路的协作
# ---------------------------------------------------------------------------


class TestIntegration:
    def test_circuit_state_exposed_in_describe(self, jev_enabled: None) -> None:
        clock = FakeClock()
        client = build_client(ProgrammedTransport(), clock)
        info = client.describe()
        assert info["circuit"]["circuit_state"] == "CLOSED"
        assert "正常" in info["circuit"]["last_failure"] or info["circuit"]["circuit_state"] == "CLOSED"

    def test_health_reports_circuit(self, jev_enabled: None) -> None:
        from app.services.jev_client import check_jev, get_jev_client

        ok, detail = check_jev()
        assert ok and "configured" in detail

        get_jev_client().circuit.record_failure(FailureKind.TIMEOUT)
        get_jev_client().circuit.record_failure(FailureKind.TIMEOUT)
        get_jev_client().circuit.record_failure(FailureKind.TIMEOUT)
        ok, detail = check_jev()
        assert ok, "熔断不等于服务不健康（核心功能不受影响）"
        assert "熔断" in detail

    def test_circuit_rejects_unknown_failure_kind(self) -> None:
        circuit = CircuitBreaker(clock=FakeClock(), counted_kinds=COUNTED_KINDS)
        with pytest.raises(ValueError):
            circuit.record_failure("rate_limited")

    def test_reset_clears_state(self, jev_enabled: None) -> None:
        clock = FakeClock()
        client = build_client(ProgrammedTransport(*([httpx.ReadTimeout("t")] * 3)), clock)
        for _ in range(3):
            client.decide(sanitized_query="重修")
        assert client.circuit.snapshot().circuit_state == "OPEN"

        client.circuit.reset()
        assert client.circuit.snapshot().circuit_state == "CLOSED"
        assert client.circuit.snapshot().trips == 0

    def test_error_result_still_carries_timing(self, jev_enabled: None) -> None:
        clock = FakeClock()
        client = build_client(ProgrammedTransport(httpx.ReadTimeout("t")), clock)
        result = client.decide(sanitized_query="重修")
        assert result.elapsed_ms >= 0
        assert result.attempts >= 1

    def test_circuit_payload_is_json_serializable(self, jev_enabled: None) -> None:
        """describe() 的结果会经管理端接口返回，必须能序列化。"""
        clock = FakeClock()
        client = build_client(ProgrammedTransport(), clock)
        assert json.loads(json.dumps(client.describe(), ensure_ascii=False))
