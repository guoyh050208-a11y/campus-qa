"""Jev 客户端测试（阶段 5.5）。

全部使用 `httpx.MockTransport` 注入，**不发起任何真实网络请求、不需要真实 API Key**。

覆盖：高置信度单领域 / 高置信度跨领域 / 低置信度 / 冲突 / 未知智能体 / 字段缺失 /
非 JSON / 401 / 403 / 429 / 500 / 连接超时 / 未配置 Key / Jev 关闭，
以及「日志不泄露 Key 与原始问题」与「一次请求并行提交多个判定问题」。
"""

from __future__ import annotations

import json
import logging

import httpx
import pytest

from app.core.circuit_breaker import CircuitState
from app.core.config import settings
from app.services.jev_client import (
    DOMAIN_ACADEMIC,
    DOMAIN_STUDENT_AFFAIRS,
    DOMAIN_UNKNOWN,
    ERROR_BAD_PAYLOAD,
    ERROR_CONNECTION,
    ERROR_DISABLED,
    ERROR_NOT_CONFIGURED,
    ERROR_RATE_LIMITED,
    ERROR_SERVER,
    ERROR_TIMEOUT,
    ERROR_UNAUTHORIZED,
    ERROR_UNKNOWN_AGENT,
    JevClient,
    build_questions,
    build_request_payload,
    check_jev,
    parse_jev_response,
    reset_jev_client,
)

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# Mock Transport
# ---------------------------------------------------------------------------


class RecordingTransport(httpx.BaseTransport):
    """记录请求并按脚本返回响应。

    支持两种脚本：
    - `responses`：按调用顺序依次返回（用于测重试）；
    - `handler`：按请求动态返回（用于测请求体断言）。
    """

    def __init__(
        self,
        *,
        status_code: int = 200,
        payload: dict | list | str | None = None,
        responses: list[tuple[int, object]] | None = None,
        raise_error: Exception | None = None,
    ) -> None:
        self.status_code = status_code
        self.payload = payload
        self.responses = list(responses or [])
        self.raise_error = raise_error
        self.requests: list[httpx.Request] = []
        self.bodies: list[dict] = []

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        raw = request.read()
        if raw:
            try:
                self.bodies.append(json.loads(raw.decode("utf-8")))
            except (json.JSONDecodeError, UnicodeDecodeError):
                self.bodies.append({})

        if self.raise_error is not None:
            raise self.raise_error

        if self.responses:
            status_code, payload = self.responses.pop(0)
        else:
            status_code, payload = self.status_code, self.payload

        if isinstance(payload, str):
            return httpx.Response(status_code, text=payload)
        return httpx.Response(status_code, json=payload)


def make_answers(
    *,
    domain: str = "academic",
    domain_prob: float | None = 0.93,
    academic: bool = True,
    academic_prob: float | None = 0.95,
    student_affairs: bool = False,
    student_prob: float | None = 0.1,
    campus_life: bool = False,
    campus_prob: float | None = 0.1,
    high_risk: bool = False,
    human_review: bool = False,
) -> dict:
    """构造**真实协议**（TypeSafe `POST /v1/systemone`）的响应体。

    真实响应的 `answers` 是「问题名 → 答案对象」的映射：
    - 选择型：`{"type":"choice","choice":...,"confidence":...,"probabilities":{...}}`
    - 是/否型：`{"type":"noul","noul":<「是」的概率>}`

    因此布尔参数在这里被翻译成概率（显式给出的 `*_prob` 优先）：
    真 → 0.95，假 → 0.05。这与旧装置（`answer` 布尔 + 独立 `probability`）语义不同——
    真实协议里只有一个概率，没有单独的布尔字段。
    """

    def noul(flag: bool, prob: float | None) -> float:
        if prob is not None:
            return prob
        return 0.95 if flag else 0.05

    other = [item for item in ("academic", "student_affairs", "campus_life", "safety") if item != domain]
    remainder = max(0.0, 1.0 - (domain_prob if domain_prob is not None else 0.9))
    share = round(remainder / max(1, len(other) + 1), 4)
    probabilities = {item: share for item in other}
    probabilities["unknown"] = share
    if domain in probabilities:
        probabilities[domain] = domain_prob if domain_prob is not None else 0.9

    return {
        "model": "jev-1.13.0",
        "answers": {
            "primary_domain": {
                "type": "choice",
                "choice": domain,
                "confidence": domain_prob,
                "probabilities": probabilities,
            },
            "academic_needed": {"type": "noul", "noul": noul(academic, academic_prob)},
            "student_affairs_needed": {
                "type": "noul",
                "noul": noul(student_affairs, student_prob),
            },
            "campus_life_needed": {"type": "noul", "noul": noul(campus_life, campus_prob)},
            "high_risk": {"type": "noul", "noul": 0.9 if high_risk else 0.05},
            "human_review": {"type": "noul", "noul": 0.8 if human_review else 0.1},
        },
        "usage": {"input_tokens": 190, "output_tokens": 0},
    }


@pytest.fixture
def jev_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """启用 Jev 并配置一个**假的** Key（仅存在于测试进程内）。"""
    monkeypatch.setattr(settings, "jev_enabled", True)
    monkeypatch.setattr(settings, "jev_api_key", "test-key-not-real")
    reset_jev_client()
    yield
    reset_jev_client()


@pytest.fixture(autouse=True)
def _no_real_sleep(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """把退避等待换成记录，避免测试真的睡 2+4+8+16 秒。

    退避序列本身由 `test_jev_circuit.py` 逐值断言。
    """
    recorded: list[float] = []
    monkeypatch.setattr("app.services.jev_client.time.sleep", lambda value: recorded.append(value))
    return recorded


def build_client(
    transport: httpx.BaseTransport,
    *,
    max_retries: int = 1,
    decide_path: str | None = "/v1/systemone",
) -> JevClient:
    """构造测试用客户端。

    `decide_path` 默认写死官方路径，避免测试结果随 `.env` 里的网关配置漂移。
    """
    return JevClient(
        api_key="test-key-not-real",
        base_url="https://api.typesafe.ai",
        decide_path=decide_path,
        timeout=2.0,
        connect_timeout=1.0,
        transport=transport,
        max_retries=max_retries,
    )


# ---------------------------------------------------------------------------
# 请求构造
# ---------------------------------------------------------------------------


class TestRequestShape:
    def test_six_questions_submitted_in_one_request(self) -> None:
        questions = build_questions()
        ids = [item.id for item in questions]
        assert len(questions) == 6
        assert ids == [
            "primary_domain",
            "academic_needed",
            "student_affairs_needed",
            "campus_life_needed",
            "high_risk",
            "human_review",
        ]

    def test_primary_domain_is_choice_and_flags_are_noul(self) -> None:
        """真实协议：选择型是 choice，是/否型是 noul（返回概率而不是布尔）。"""
        payload = {item.id: item for item in build_questions()}
        assert payload["primary_domain"].kind == "choice"
        assert payload["academic_needed"].kind == "noul"
        assert payload["student_affairs_needed"].kind == "noul"
        assert payload["campus_life_needed"].kind == "noul"

    def test_choice_criteria_are_limited_to_known_domains(self) -> None:
        choice = next(item for item in build_questions() if item.id == "primary_domain")
        criteria = choice.to_payload()["criteria"]
        assert list(criteria) == ["academic", "student_affairs", "campus_life", "safety", "unknown"]
        # criteria 的语义是「该选项在什么情况下适用」，必须有说明文字
        assert all(text.strip() for text in criteria.values())

    def test_questions_are_a_mapping_keyed_by_name(self) -> None:
        payload = build_request_payload(model="jev-latest", sanitized_query="重修怎么报名")
        assert set(payload) == {"model", "state", "questions"}
        assert isinstance(payload["questions"], dict)
        assert set(payload["questions"]) == {
            "primary_domain",
            "academic_needed",
            "student_affairs_needed",
            "campus_life_needed",
            "high_risk",
            "human_review",
        }

    def test_request_contains_only_sanitized_query(self) -> None:
        payload = build_request_payload(
            model="jev-latest",
            sanitized_query="我手机号是[PHONE_1]，想问重修",
            summary="用户咨询重修 [PHONE_1]",
        )
        state = payload["state"]
        assert "[PHONE_1]" in state
        assert "13812345678" not in state
        assert "questions" in payload
        # 真实协议没有系统提示词字段，state 里也不应出现对话历史以外的内容
        assert "messages" not in payload

    def test_single_network_call_for_all_questions(self, jev_enabled: None) -> None:
        transport = RecordingTransport(payload=make_answers())
        result = build_client(transport).decide(sanitized_query="重修怎么报名")
        assert result.ok
        assert len(transport.requests) == 1, "六个判定问题必须在一次请求内提交"

    def test_bearer_auth_header_sent(self, jev_enabled: None) -> None:
        transport = RecordingTransport(payload=make_answers())
        build_client(transport).decide(sanitized_query="重修怎么报名")
        assert transport.requests[0].headers["authorization"] == "Bearer test-key-not-real"

    def test_endpoint_path(self, jev_enabled: None) -> None:
        """默认端点为官方 `/v1/systemone`；第三方网关可用 JEV_DECIDE_PATH 覆盖。"""
        transport = RecordingTransport(payload=make_answers())
        build_client(transport, decide_path="/v1/systemone").decide(sanitized_query="重修怎么报名")
        assert str(transport.requests[0].url) == "https://api.typesafe.ai/v1/systemone"

    def test_endpoint_path_is_configurable(self, jev_enabled: None) -> None:
        """网关形态的路径（如 /api/v1/decide）必须能通过配置生效。"""
        transport = RecordingTransport(payload=make_answers())
        build_client(transport, decide_path="/api/v1/decide").decide(sanitized_query="重修怎么报名")
        assert str(transport.requests[0].url) == "https://api.typesafe.ai/api/v1/decide"

    def test_endpoint_path_falls_back_to_settings(self, jev_enabled: None) -> None:
        """不显式传路径时读配置；配置缺失时回落到官方路径。"""
        from app.core.config import settings

        assert JevClient(api_key="k").decide_path == settings.jev_decide_path
        original = settings.jev_decide_path
        settings.jev_decide_path = ""
        try:
            assert JevClient(api_key="k").decide_path == "/v1/systemone"
        finally:
            settings.jev_decide_path = original


# ---------------------------------------------------------------------------
# 正常结果
# ---------------------------------------------------------------------------


class TestHappyPath:
    def test_high_confidence_single_domain(self, jev_enabled: None) -> None:
        transport = RecordingTransport(payload=make_answers())
        result = build_client(transport).decide(sanitized_query="重修怎么报名")

        assert result.ok and result.decision is not None
        decision = result.decision
        assert decision.primary_domain == DOMAIN_ACADEMIC
        assert decision.academic is True
        assert decision.student_affairs is False
        assert decision.needed_agents == ["academic"]
        assert decision.primary_domain_probability == pytest.approx(0.93)
        assert result.elapsed_ms >= 0

    def test_high_confidence_cross_domain(self, jev_enabled: None) -> None:
        payload = make_answers(
            domain="academic",
            student_affairs=True,
            student_prob=0.88,
        )
        transport = RecordingTransport(payload=payload)
        result = build_client(transport).decide(sanitized_query="重修影响奖学金吗")

        assert result.ok and result.decision is not None
        assert set(result.decision.needed_agents) == {"academic", "student_affairs"}

    def test_low_confidence_propagates_probability(self, jev_enabled: None) -> None:
        transport = RecordingTransport(payload=make_answers(domain_prob=0.52))
        result = build_client(transport).decide(sanitized_query="这个怎么弄")
        assert result.ok and result.decision is not None
        assert result.decision.primary_domain_probability == pytest.approx(0.52)

    def test_high_risk_flag_parsed(self, jev_enabled: None) -> None:
        transport = RecordingTransport(payload=make_answers(high_risk=True, human_review=True))
        result = build_client(transport).decide(sanitized_query="我能不能拿到奖学金")
        assert result.ok and result.decision is not None
        assert result.decision.high_risk is True
        assert result.decision.human_review is True

    def test_answers_wrapped_in_choices_content(self, jev_enabled: None) -> None:
        """兼容 OpenAI 风格：内容在 choices[0].message.content 的 JSON 字符串里。"""
        body = json.dumps(make_answers())
        payload = {"model": "jev", "choices": [{"message": {"content": f"```json\n{body}\n```"}}]}
        transport = RecordingTransport(payload=payload)
        result = build_client(transport).decide(sanitized_query="重修怎么报名")
        assert result.ok and result.decision is not None
        assert result.decision.primary_domain == DOMAIN_ACADEMIC

    def test_flat_answers_map_is_supported(self, jev_enabled: None) -> None:
        """answers 为映射（真实形态）时，缺少的判定项按 False 处理。"""
        payload = {
            "model": "jev-1.13.0",
            "answers": {
                "primary_domain": {
                    "type": "choice",
                    "choice": "campus_life",
                    "confidence": 0.9,
                    "probabilities": {"campus_life": 0.9},
                },
                "campus_life_needed": {"type": "noul", "noul": 0.88},
            },
        }
        transport = RecordingTransport(payload=payload)
        result = build_client(transport).decide(sanitized_query="宿舍报修")
        assert result.ok and result.decision is not None
        assert result.decision.primary_domain == "campus_life"
        assert result.decision.campus_life is True
        assert result.decision.academic is False
        assert result.decision.needed_agents == ["campus_life"]


# ---------------------------------------------------------------------------
# 异常响应
# ---------------------------------------------------------------------------


class TestErrorHandling:
    def test_unknown_domain_rejected(self, jev_enabled: None) -> None:
        transport = RecordingTransport(payload=make_answers(domain="finance_department"))
        result = build_client(transport).decide(sanitized_query="学费")
        assert not result.ok
        assert result.error == ERROR_UNKNOWN_AGENT

    def test_missing_primary_domain_rejected(self, jev_enabled: None) -> None:
        payload = {"answers": [{"id": "academic_needed", "answer": True}]}
        transport = RecordingTransport(payload=payload)
        result = build_client(transport).decide(sanitized_query="重修")
        assert not result.ok
        assert result.error == ERROR_BAD_PAYLOAD

    def test_missing_field_defaults_to_false(self, jev_enabled: None) -> None:
        """缺少某个 *_needed 时按 False 处理，而不是整体失败。"""
        payload = {
            "answers": [
                {"id": "primary_domain", "label": "academic", "probability": 0.9},
            ]
        }
        transport = RecordingTransport(payload=payload)
        result = build_client(transport).decide(sanitized_query="重修")
        assert result.ok and result.decision is not None
        assert result.decision.academic is False
        assert result.decision.needed_agents == []

    def test_non_json_response(self, jev_enabled: None) -> None:
        transport = RecordingTransport(payload="<html>502 Bad Gateway</html>")
        result = build_client(transport).decide(sanitized_query="重修")
        assert not result.ok
        assert result.error == ERROR_BAD_PAYLOAD

    def test_unauthorized(self, jev_enabled: None) -> None:
        transport = RecordingTransport(status_code=401, payload={"error": "invalid key"})
        result = build_client(transport).decide(sanitized_query="重修")
        assert not result.ok
        assert result.error == ERROR_UNAUTHORIZED
        assert len(transport.requests) == 1, "401 不应重试"

    def test_forbidden(self, jev_enabled: None) -> None:
        transport = RecordingTransport(status_code=403, payload={"error": "forbidden"})
        result = build_client(transport).decide(sanitized_query="重修")
        assert not result.ok
        assert result.error == ERROR_UNAUTHORIZED

    def test_rate_limited_retries_with_backoff(self, jev_enabled: None) -> None:
        transport = RecordingTransport(responses=[(429, {"error": "slow down"}), (200, make_answers())])
        result = build_client(transport, max_retries=1).decide(sanitized_query="重修")
        assert result.ok
        assert len(transport.requests) == 2

    def test_rate_limited_exhausted(self, jev_enabled: None) -> None:
        """429 按 2s→4s→8s→16s 退避，共 4 次重试后放弃（且不熔断）。"""
        transport = RecordingTransport(status_code=429, payload={"error": "slow down"})
        client = build_client(transport)
        result = client.decide(sanitized_query="重修")
        assert not result.ok
        assert result.error == ERROR_RATE_LIMITED
        assert len(transport.requests) == 5, "1 次首发 + 4 次退避重试"
        # 退避序列由专门的熔断测试文件逐值断言，这里只确认没有熔断
        assert client.circuit.snapshot().circuit_state == CircuitState.CLOSED

    def test_server_error_does_not_retry_inline(self, jev_enabled: None) -> None:
        """5xx 不在请求内重试：交给熔断器统一决策（连续 3 次才熔断）。"""
        transport = RecordingTransport(status_code=500, payload={"error": "boom"})
        client = build_client(transport, max_retries=1)
        result = client.decide(sanitized_query="重修")
        assert not result.ok
        assert result.error == ERROR_SERVER
        assert len(transport.requests) == 1, "5xx 不应在请求内重试"
        assert client.circuit.snapshot().failure_count == 1

    def test_server_error_exhausted(self, jev_enabled: None) -> None:
        transport = RecordingTransport(status_code=503, payload={"error": "unavailable"})
        result = build_client(transport, max_retries=1).decide(sanitized_query="重修")
        assert not result.ok
        assert result.error == ERROR_SERVER

    def test_connect_timeout(self, jev_enabled: None) -> None:
        transport = RecordingTransport(raise_error=httpx.ConnectTimeout("connect timeout"))
        result = build_client(transport).decide(sanitized_query="重修")
        assert not result.ok
        assert result.error == ERROR_TIMEOUT

    def test_read_timeout(self, jev_enabled: None) -> None:
        transport = RecordingTransport(raise_error=httpx.ReadTimeout("read timeout"))
        result = build_client(transport).decide(sanitized_query="重修")
        assert not result.ok
        assert result.error == ERROR_TIMEOUT

    def test_connection_error(self, jev_enabled: None) -> None:
        transport = RecordingTransport(raise_error=httpx.ConnectError("dns failure"))
        result = build_client(transport).decide(sanitized_query="重修")
        assert not result.ok
        assert result.error == ERROR_CONNECTION

    def test_client_never_raises(self, jev_enabled: None) -> None:
        """任何异常都必须转成结果对象，路由链路不允许被外部服务打断。"""
        transport = RecordingTransport(raise_error=RuntimeError("unexpected"))
        result = build_client(transport).decide(sanitized_query="重修")
        assert isinstance(result.error, str)
        assert not result.ok


# ---------------------------------------------------------------------------
# 开关与配置
# ---------------------------------------------------------------------------


class TestAvailability:
    def test_disabled_by_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "jev_enabled", False)
        monkeypatch.setattr(settings, "jev_api_key", "")
        reset_jev_client()
        try:
            client = JevClient()
            assert client.status() == "disabled"
            assert client.available is False
            result = client.decide(sanitized_query="重修")
            assert result.error == ERROR_DISABLED
        finally:
            reset_jev_client()

    def test_enabled_without_key_is_unavailable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "jev_enabled", True)
        monkeypatch.setattr(settings, "jev_api_key", "")
        reset_jev_client()
        try:
            client = JevClient()
            assert client.status() == "unavailable"
            result = client.decide(sanitized_query="重修")
            assert result.error == ERROR_NOT_CONFIGURED
        finally:
            reset_jev_client()

    def test_configured_status(self, jev_enabled: None) -> None:
        assert JevClient().status() == "configured"
        assert JevClient().available is True

    def test_check_jev_does_not_call_network(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """健康检查只读配置，不发起真实调用（避免产生外部费用）。"""
        monkeypatch.setattr(settings, "jev_enabled", True)
        monkeypatch.setattr(settings, "jev_api_key", "test-key-not-real")
        reset_jev_client()
        try:
            ok, detail = check_jev()
            assert ok is True
            assert "configured" in detail
        finally:
            reset_jev_client()

    def test_check_jev_disabled_is_ok(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "jev_enabled", False)
        reset_jev_client()
        try:
            ok, detail = check_jev()
            assert ok is True
            assert "disabled" in detail
        finally:
            reset_jev_client()

    def test_describe_has_no_api_key(self, jev_enabled: None) -> None:
        described = JevClient().describe()
        assert "api_key" not in described
        assert "test-key-not-real" not in json.dumps(described)


# ---------------------------------------------------------------------------
# 日志安全
# ---------------------------------------------------------------------------


class TestLoggingSafety:
    def test_api_key_not_in_logs(self, jev_enabled: None, caplog: pytest.LogCaptureFixture) -> None:
        transport = RecordingTransport(payload=make_answers())
        with caplog.at_level(logging.DEBUG):
            build_client(transport).decide(sanitized_query="重修怎么报名")
        joined = "\n".join(
            record.getMessage() + str(getattr(record, "extra", "")) for record in caplog.records
        )
        assert "test-key-not-real" not in joined

    def test_raw_question_not_in_failure_logs(
        self, jev_enabled: None, caplog: pytest.LogCaptureFixture
    ) -> None:
        transport = RecordingTransport(status_code=500, payload={"error": "boom"})
        with caplog.at_level(logging.DEBUG):
            build_client(transport).decide(sanitized_query="我手机号是13812345678")
        joined = "\n".join(
            record.getMessage() + str(getattr(record, "extra", "")) for record in caplog.records
        )
        assert "13812345678" not in joined

    def test_error_message_does_not_echo_body(self, jev_enabled: None) -> None:
        transport = RecordingTransport(status_code=400, payload={"detail": "13812345678 leaked"})
        result = build_client(transport).decide(sanitized_query="我手机号是13812345678")
        assert "13812345678" not in result.error_message


# ---------------------------------------------------------------------------
# 解析函数单测
# ---------------------------------------------------------------------------


class TestParseResponse:
    def test_parse_boolean_from_label(self) -> None:
        payload = {
            "answers": [
                {"id": "primary_domain", "label": "academic", "probability": 0.9},
                {"id": "academic_needed", "label": "true", "probability": 0.9},
            ]
        }
        decision = parse_jev_response(payload)
        assert decision.academic is True

    def test_parse_boolean_from_chinese_answer(self) -> None:
        payload = {
            "answers": [
                {"id": "primary_domain", "label": "academic", "probability": 0.9},
                {"id": "academic_needed", "answer": "需要", "probability": 0.9},
            ]
        }
        assert parse_jev_response(payload).academic is True

    def test_unknown_domain_raises(self) -> None:
        from app.services.jev_client import JevResponseError

        payload = {"answers": [{"id": "primary_domain", "label": "unknown_thing"}]}
        with pytest.raises(JevResponseError):
            parse_jev_response(payload)

    def test_not_a_dict_raises(self) -> None:
        from app.services.jev_client import JevResponseError

        with pytest.raises(JevResponseError):
            parse_jev_response([])  # type: ignore[arg-type]

    def test_unknown_domain_constant_handled(self) -> None:
        payload = {
            "answers": [
                {"id": "primary_domain", "label": DOMAIN_UNKNOWN, "probability": 0.4},
            ]
        }
        assert parse_jev_response(payload).primary_domain == DOMAIN_UNKNOWN

    def test_student_affairs_only(self) -> None:
        payload = make_answers(
            domain="student_affairs",
            academic=False,
            academic_prob=0.05,
            student_affairs=True,
            student_prob=0.9,
        )
        decision = parse_jev_response(payload)
        assert decision.needed_agents == [DOMAIN_STUDENT_AFFAIRS]
