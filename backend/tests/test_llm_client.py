"""LLM 调用封装测试：配置、响应解析、异常分类、熔断与流式解析。

通过替换底层 HTTP 打开函数来构造各类响应，不发起真实模型调用；
真实模型调用在端到端验证脚本中进行。
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from app.core.config import settings
from app.services.llm_client import (
    ChatMessage,
    CircuitBreaker,
    LLMCircuitOpenError,
    LLMClient,
    LLMNotConfiguredError,
    LLMRateLimitError,
    LLMResponseError,
    LLMTimeoutError,
    check_llm,
)

pytestmark = pytest.mark.unit


class FakeResponse:
    """模拟 urllib 响应对象。"""

    def __init__(self, payload: str | bytes, status: int = 200) -> None:
        self._payload = payload.encode("utf-8") if isinstance(payload, str) else payload
        self.status = status

    def read(self) -> bytes:
        return self._payload

    def __enter__(self) -> FakeResponse:
        return self

    def __exit__(self, *args: Any) -> None:
        return None

    def close(self) -> None:
        return None


class FakeStream:
    """模拟 SSE 流：按行迭代。"""

    def __init__(self, lines: list[str]) -> None:
        self._lines = [line.encode("utf-8") for line in lines]

    def __iter__(self):  # type: ignore[no-untyped-def]
        return iter(self._lines)

    def close(self) -> None:
        return None


def _chat_payload(content: str = "回答内容", model: str = "deepseek-flash") -> str:
    return json.dumps(
        {
            "id": "chatcmpl-1",
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": content},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
        },
        ensure_ascii=False,
    )


@pytest.fixture
def client_with_key(monkeypatch) -> LLMClient:  # type: ignore[no-untyped-def]
    """带 API Key 的客户端。"""
    monkeypatch.setattr(settings, "llm_api_key", "sk-test-key")
    monkeypatch.setattr(settings, "llm_max_retries", 0)
    return LLMClient(CircuitBreaker(3, 60))


class TestConfiguration:
    """配置与自检。"""

    def test_describe_masks_key(self, client_with_key: LLMClient) -> None:
        info = client_with_key.describe()
        assert info["configured"] is True
        assert "sk-test-key" not in json.dumps(info)
        assert info["model"] == settings.llm_model

    def test_missing_key_raises_not_configured(self, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        monkeypatch.setattr(settings, "llm_api_key", "")
        client = LLMClient()
        assert client.is_configured is False
        with pytest.raises(LLMNotConfiguredError):
            client.chat([ChatMessage(role="user", content="你好")])

    def test_health_check_reports_configuration(self, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        monkeypatch.setattr(settings, "llm_api_key", "")
        ok, detail = check_llm()
        assert ok is False
        assert detail.startswith("not_configured")

        monkeypatch.setattr(settings, "llm_api_key", "sk-x")
        ok, detail = check_llm()
        assert ok is True
        assert "ok" in detail

    def test_model_name_and_params_from_env(self, monkeypatch, client_with_key: LLMClient) -> None:  # type: ignore[no-untyped-def]
        monkeypatch.setattr(settings, "llm_model", "custom-model")
        monkeypatch.setattr(settings, "llm_temperature", 0.7)
        monkeypatch.setattr(settings, "llm_reasoning_effort", "high")
        payload = client_with_key._build_payload([ChatMessage(role="user", content="hi")], stream=False)
        assert payload["model"] == "custom-model"
        assert payload["temperature"] == 0.7
        assert payload["reasoning_effort"] == "high"

    def test_empty_reasoning_effort_not_sent(self, monkeypatch, client_with_key: LLMClient) -> None:  # type: ignore[no-untyped-def]
        """留空时不应传 reasoning_effort，避免不支持的模型报错。"""
        monkeypatch.setattr(settings, "llm_reasoning_effort", "")
        payload = client_with_key._build_payload([ChatMessage(role="user", content="hi")], stream=False)
        assert "reasoning_effort" not in payload

    def test_extra_body_merged(self, monkeypatch, client_with_key: LLMClient) -> None:  # type: ignore[no-untyped-def]
        monkeypatch.setattr(settings, "llm_extra_body", '{"seed": 42}')
        payload = client_with_key._build_payload([ChatMessage(role="user", content="hi")], stream=False)
        assert payload["seed"] == 42

    def test_invalid_extra_body_ignored(self, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        monkeypatch.setattr(settings, "llm_extra_body", "not-json")
        assert settings.llm_extra_params == {}

    def test_chat_completions_url_normalized(self, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        monkeypatch.setattr(settings, "llm_base_url", "https://api.deepseek.com")
        assert settings.llm_chat_completions_url == "https://api.deepseek.com/v1/chat/completions"
        monkeypatch.setattr(settings, "llm_base_url", "https://api.deepseek.com/v1/")
        assert settings.llm_chat_completions_url == "https://api.deepseek.com/v1/chat/completions"


class TestChatResponseParsing:
    """非流式响应解析。"""

    def test_parses_content_and_usage(self, monkeypatch, client_with_key: LLMClient) -> None:  # type: ignore[no-untyped-def]
        monkeypatch.setattr(
            client_with_key, "_open", lambda payload, timeout=None: FakeResponse(_chat_payload("你好"))
        )
        result = client_with_key.chat([ChatMessage(role="user", content="hi")])
        assert result.content == "你好"
        assert result.usage.prompt_tokens == 100
        assert result.usage.completion_tokens == 20
        assert result.finish_reason == "stop"

    def test_ignores_reasoning_content(self, monkeypatch, client_with_key: LLMClient) -> None:  # type: ignore[no-untyped-def]
        """供应商返回的隐藏推理字段必须被丢弃，不能进入回答。"""
        payload_json = json.dumps(
            {
                "model": "deepseek-flash",
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "正式回答",
                            "reasoning_content": "这是我的内部推理过程，绝不应展示",
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {},
            },
            ensure_ascii=False,
        )
        monkeypatch.setattr(
            client_with_key, "_open", lambda payload, timeout=None: FakeResponse(payload_json)
        )
        result = client_with_key.chat([ChatMessage(role="user", content="hi")])
        assert result.content == "正式回答"
        assert "推理过程" not in result.content
        assert not hasattr(result, "reasoning_content")

    def test_empty_response_raises(self, monkeypatch, client_with_key: LLMClient) -> None:  # type: ignore[no-untyped-def]
        monkeypatch.setattr(client_with_key, "_open", lambda payload, timeout=None: FakeResponse(""))
        with pytest.raises(LLMResponseError, match="空响应"):
            client_with_key.chat([ChatMessage(role="user", content="hi")])

    def test_non_json_response_raises(self, monkeypatch, client_with_key: LLMClient) -> None:  # type: ignore[no-untyped-def]
        monkeypatch.setattr(
            client_with_key, "_open", lambda payload, timeout=None: FakeResponse("<html>502</html>")
        )
        with pytest.raises(LLMResponseError, match="合法 JSON"):
            client_with_key.chat([ChatMessage(role="user", content="hi")])

    def test_missing_choices_raises(self, monkeypatch, client_with_key: LLMClient) -> None:  # type: ignore[no-untyped-def]
        monkeypatch.setattr(
            client_with_key,
            "_open",
            lambda payload, timeout=None: FakeResponse(json.dumps({"model": "x"})),
        )
        with pytest.raises(LLMResponseError, match="choices"):
            client_with_key.chat([ChatMessage(role="user", content="hi")])

    def test_empty_content_raises(self, monkeypatch, client_with_key: LLMClient) -> None:  # type: ignore[no-untyped-def]
        monkeypatch.setattr(
            client_with_key,
            "_open",
            lambda payload, timeout=None: FakeResponse(
                json.dumps({"choices": [{"message": {"content": "   "}, "finish_reason": "stop"}]})
            ),
        )
        with pytest.raises(LLMResponseError, match="内容为空"):
            client_with_key.chat([ChatMessage(role="user", content="hi")])

    def test_transient_empty_content_retries_only_once(self, monkeypatch, client_with_key: LLMClient) -> None:  # type: ignore[no-untyped-def]
        attempts = []

        def fake_open(payload, timeout=None):  # type: ignore[no-untyped-def]
            attempts.append(1)
            return FakeResponse(
                json.dumps({"choices": [{"message": {"content": ""}, "finish_reason": "stop"}]})
            )

        monkeypatch.setattr(client_with_key, "_open", fake_open)
        monkeypatch.setattr(client_with_key, "_sleep_backoff", lambda attempt: None)
        monkeypatch.setattr(settings, "llm_max_retries", 3)
        with pytest.raises(LLMResponseError, match="finish_reason=stop"):
            client_with_key.chat([ChatMessage(role="user", content="hi")])
        assert len(attempts) == 2

    def test_transient_empty_content_can_recover(self, monkeypatch, client_with_key: LLMClient) -> None:  # type: ignore[no-untyped-def]
        answers = iter(["", "正式回答"])
        attempts = []

        def fake_open(payload, timeout=None):  # type: ignore[no-untyped-def]
            attempts.append(1)
            content = next(answers)
            return FakeResponse(
                json.dumps({"choices": [{"message": {"content": content}, "finish_reason": "stop"}]})
            )

        monkeypatch.setattr(client_with_key, "_open", fake_open)
        monkeypatch.setattr(client_with_key, "_sleep_backoff", lambda attempt: None)
        monkeypatch.setattr(settings, "llm_max_retries", 3)
        result = client_with_key.chat([ChatMessage(role="user", content="hi")])
        assert result.content == "正式回答"
        assert len(attempts) == 2

    def test_length_empty_content_is_not_retried(self, monkeypatch, client_with_key: LLMClient) -> None:  # type: ignore[no-untyped-def]
        attempts = []

        def fake_open(payload, timeout=None):  # type: ignore[no-untyped-def]
            attempts.append(1)
            return FakeResponse(
                json.dumps(
                    {
                        "choices": [{"message": {"content": ""}, "finish_reason": "length"}],
                        "usage": {"completion_tokens": 2048},
                    }
                )
            )

        monkeypatch.setattr(client_with_key, "_open", fake_open)
        monkeypatch.setattr(settings, "llm_max_retries", 3)
        with pytest.raises(LLMResponseError, match="finish_reason=length, completion_tokens=2048"):
            client_with_key.chat([ChatMessage(role="user", content="hi")])
        assert len(attempts) == 1

    def test_error_payload_raises(self, monkeypatch, client_with_key: LLMClient) -> None:  # type: ignore[no-untyped-def]
        monkeypatch.setattr(
            client_with_key,
            "_open",
            lambda payload, timeout=None: FakeResponse(
                json.dumps({"error": {"message": "invalid api key", "type": "auth"}})
            ),
        )
        with pytest.raises(LLMResponseError, match="invalid api key"):
            client_with_key.chat([ChatMessage(role="user", content="hi")])


class TestHttpErrorHandling:
    """HTTP 错误分类与重试。"""

    def _http_error(self, code: int, body: str = "") -> Exception:
        import io
        import urllib.error

        return urllib.error.HTTPError(
            url="http://x",
            code=code,
            msg="err",
            hdrs=None,  # type: ignore[arg-type]
            fp=io.BytesIO(body.encode("utf-8")),
        )

    def test_429_becomes_rate_limit_error(self, monkeypatch, client_with_key: LLMClient) -> None:  # type: ignore[no-untyped-def]
        def fake_open(payload, timeout=None):  # type: ignore[no-untyped-def]
            raise self._http_error(429, json.dumps({"error": {"message": "rate limit"}}))

        monkeypatch.setattr(client_with_key, "_open", fake_open)
        with pytest.raises(LLMRateLimitError):
            client_with_key.chat([ChatMessage(role="user", content="hi")])

    def test_401_not_retried(self, monkeypatch, client_with_key: LLMClient) -> None:  # type: ignore[no-untyped-def]
        calls = {"count": 0}

        def fake_open(payload, timeout=None):  # type: ignore[no-untyped-def]
            calls["count"] += 1
            raise self._http_error(401, json.dumps({"error": {"message": "unauthorized"}}))

        monkeypatch.setattr(client_with_key, "_open", fake_open)
        monkeypatch.setattr(settings, "llm_max_retries", 2)
        with pytest.raises(Exception, match="401"):
            client_with_key.chat([ChatMessage(role="user", content="hi")])
        assert calls["count"] == 1, "4xx 参数类错误不应重试"

    def test_500_retried_then_fails(self, monkeypatch, client_with_key: LLMClient) -> None:  # type: ignore[no-untyped-def]
        calls = {"count": 0}

        def fake_open(payload, timeout=None):  # type: ignore[no-untyped-def]
            calls["count"] += 1
            raise self._http_error(503, "service unavailable")

        monkeypatch.setattr(client_with_key, "_open", fake_open)
        monkeypatch.setattr(settings, "llm_max_retries", 2)
        monkeypatch.setattr(client_with_key, "_sleep_backoff", lambda attempt: None)
        with pytest.raises(Exception, match="503"):
            client_with_key.chat([ChatMessage(role="user", content="hi")])
        assert calls["count"] == 3, "5xx 应重试到上限"

    def test_timeout_raises_timeout_error(self, monkeypatch, client_with_key: LLMClient) -> None:  # type: ignore[no-untyped-def]
        def fake_open(payload, timeout=None):  # type: ignore[no-untyped-def]
            raise TimeoutError("timed out")

        monkeypatch.setattr(client_with_key, "_open", fake_open)
        with pytest.raises(LLMTimeoutError, match="超时"):
            client_with_key.chat([ChatMessage(role="user", content="hi")])

    def test_connection_error_becomes_timeout_error(self, monkeypatch, client_with_key: LLMClient) -> None:  # type: ignore[no-untyped-def]
        import urllib.error

        def fake_open(payload, timeout=None):  # type: ignore[no-untyped-def]
            raise urllib.error.URLError("connection refused")

        monkeypatch.setattr(client_with_key, "_open", fake_open)
        with pytest.raises(LLMTimeoutError, match="连接失败"):
            client_with_key.chat([ChatMessage(role="user", content="hi")])


class TestCircuitBreaker:
    """熔断器。"""

    def test_opens_after_threshold(self) -> None:
        breaker = CircuitBreaker(fail_threshold=2, cooldown_seconds=60)
        breaker.record_failure()
        breaker.check()  # 未达阈值仍放行
        breaker.record_failure()
        with pytest.raises(LLMCircuitOpenError):
            breaker.check()
        assert breaker.state["circuit_state"] == "OPEN"

    def test_success_resets(self) -> None:
        breaker = CircuitBreaker(fail_threshold=2, cooldown_seconds=60)
        breaker.record_failure()
        breaker.record_failure()
        breaker.record_success()
        breaker.check()
        assert breaker.state["failure_count"] == 0

    def test_cooldown_expires_and_allows_probe(self, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        breaker = CircuitBreaker(fail_threshold=1, cooldown_seconds=1)
        breaker.record_failure()
        with pytest.raises(LLMCircuitOpenError):
            breaker.check()

        import time

        time.sleep(1.1)
        breaker.check()  # 冷却结束应放行探测

    def test_breaker_blocks_before_http_call(self, monkeypatch, client_with_key: LLMClient) -> None:  # type: ignore[no-untyped-def]
        called = {"count": 0}

        def fake_open(payload, timeout=None):  # type: ignore[no-untyped-def]
            called["count"] += 1
            return FakeResponse(_chat_payload())

        monkeypatch.setattr(client_with_key, "_open", fake_open)
        client_with_key.circuit = CircuitBreaker(fail_threshold=1, cooldown_seconds=60)
        client_with_key.circuit.record_failure()

        with pytest.raises(LLMCircuitOpenError):
            client_with_key.chat([ChatMessage(role="user", content="hi")])
        assert called["count"] == 0, "熔断开启时不应发起 HTTP 请求"


class TestStreamParsing:
    """流式响应解析。"""

    def test_streams_content_deltas(self, monkeypatch, client_with_key: LLMClient) -> None:  # type: ignore[no-untyped-def]
        lines = [
            'data: {"choices":[{"delta":{"content":"校园"}}]}',
            "",
            'data: {"choices":[{"delta":{"content":"重修"}}]}',
            "",
            'data: {"choices":[{"delta":{"content":"流程"}}]}',
            "",
            'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}',
            "",
            "data: [DONE]",
            "",
        ]
        monkeypatch.setattr(client_with_key, "_open", lambda payload, timeout=None: FakeStream(lines))

        chunks = [
            item.content for item in client_with_key.chat_stream([ChatMessage(role="user", content="hi")])
        ]
        assert "".join(chunks) == "校园重修流程"

    def test_stream_ignores_reasoning_content(self, monkeypatch, client_with_key: LLMClient) -> None:  # type: ignore[no-untyped-def]
        lines = [
            'data: {"choices":[{"delta":{"reasoning_content":"思考中…"}}]}',
            'data: {"choices":[{"delta":{"content":"正式内容"}}]}',
            "data: [DONE]",
        ]
        monkeypatch.setattr(client_with_key, "_open", lambda payload, timeout=None: FakeStream(lines))
        chunks = [
            item.content for item in client_with_key.chat_stream([ChatMessage(role="user", content="hi")])
        ]
        joined = "".join(chunks)
        assert joined == "正式内容"
        assert "思考中" not in joined

    def test_stream_without_content_raises(self, monkeypatch, client_with_key: LLMClient) -> None:  # type: ignore[no-untyped-def]
        monkeypatch.setattr(
            client_with_key,
            "_open",
            lambda payload, timeout=None: FakeStream(["data: [DONE]", ""]),
        )
        with pytest.raises(LLMResponseError, match="未产出任何内容"):
            list(client_with_key.chat_stream([ChatMessage(role="user", content="hi")]))

    def test_corrupted_chunk_skipped(self, monkeypatch, client_with_key: LLMClient) -> None:  # type: ignore[no-untyped-def]
        lines = [
            "data: {not valid json",
            'data: {"choices":[{"delta":{"content":"ok"}}]}',
            "data: [DONE]",
        ]
        monkeypatch.setattr(client_with_key, "_open", lambda payload, timeout=None: FakeStream(lines))
        chunks = [
            item.content for item in client_with_key.chat_stream([ChatMessage(role="user", content="hi")])
        ]
        assert "".join(chunks) == "ok"

    def test_stream_error_payload_raises(self, monkeypatch, client_with_key: LLMClient) -> None:  # type: ignore[no-untyped-def]
        lines = ['data: {"error":{"message":"quota exceeded"}}']
        monkeypatch.setattr(client_with_key, "_open", lambda payload, timeout=None: FakeStream(lines))
        with pytest.raises(LLMResponseError, match="quota exceeded"):
            list(client_with_key.chat_stream([ChatMessage(role="user", content="hi")]))
