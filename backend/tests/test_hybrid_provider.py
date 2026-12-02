"""混合路由提供者测试（阶段 5.5）。

核心断言：
- Jev 高置信度时**不调用 DeepSeek**（这是引入 Jev 的主要收益）；
- Jev 低置信度时自动交给 DeepSeek；
- DeepSeek 失败时退回关键词规则兜底；
- Jev 未启用或无 Key 时**自动等价于 llm 模式**，不影响原有问答功能。

全部使用假客户端，不产生真实调用与费用。
"""

from __future__ import annotations

import pytest

from app.agents.route_providers.base import (
    PROVIDER_HYBRID,
    PROVIDER_JEV,
    PROVIDER_LLM,
    PROVIDER_RULE,
)
from app.agents.route_providers.hybrid_provider import HybridProvider
from app.agents.route_providers.jev_provider import JevProvider
from app.agents.route_providers.llm_provider import LlmProvider
from app.agents.route_providers.rule_provider import RuleProvider
from app.agents.state import ROUTE_SOURCE_FALLBACK, ROUTE_SOURCE_JEV, ROUTE_SOURCE_LLM, ROUTE_SOURCE_RULE
from app.services.jev_client import ERROR_TIMEOUT
from app.services.llm_client import ChatResult, ChatUsage, LLMError
from app.services.query_understanding import understand_question
from tests.test_jev_provider import (  # 复用同一套假 Jev 客户端与判定构造器
    FakeJevClient,
    decision_for,
    make_decision,
    make_envelope,
)

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# 假模型客户端（DeepSeek 结构化路由）
# ---------------------------------------------------------------------------


class FakeLLMClient:
    """模拟 DeepSeek 结构化路由输出。"""

    def __init__(
        self,
        *,
        payload: str | None = None,
        configured: bool = True,
        error: Exception | None = None,
    ) -> None:
        self.payload = payload
        self._configured = configured
        self.error = error
        self.calls = 0

    @property
    def is_configured(self) -> bool:
        return self._configured

    def chat(self, messages, **kwargs):  # type: ignore[no-untyped-def]
        self.calls += 1
        if self.error is not None:
            raise self.error
        content = self.payload or _default_payload()
        return ChatResult(
            content=content,
            model="fake",
            finish_reason="stop",
            usage=ChatUsage(prompt_tokens=1, completion_tokens=1),
            elapsed_ms=3,
        )


def _default_payload(agent: str = "academic", *, cross: bool = False) -> str:
    import json

    plans = [{"agent": agent, "sub_question": "子问题", "domains": [agent]}]
    if cross:
        plans.append(
            {"agent": "student_affairs", "sub_question": "另一子问题", "domains": ["student_affairs"]}
        )
    return json.dumps(
        {
            "domains": [item["agent"] for item in plans],
            "primary_domain": agent,
            "is_cross_domain": cross,
            "complexity": "complex" if cross else "simple",
            "risk_level": "low",
            "plans": plans,
            "reason": "模型判定",
        },
        ensure_ascii=False,
    )


def build_hybrid(
    *,
    jev_client: FakeJevClient,
    llm_client: FakeLLMClient,
) -> tuple[HybridProvider, FakeJevClient, FakeLLMClient]:
    provider = HybridProvider(
        jev=JevProvider(client=jev_client),  # type: ignore[arg-type]
        llm=LlmProvider(client=llm_client),  # type: ignore[arg-type]
        rule=RuleProvider(),
    )
    return provider, jev_client, llm_client


def understanding_of(question: str):  # type: ignore[no-untyped-def]
    return understand_question(question, use_llm_rewrite=False)


# ---------------------------------------------------------------------------
# 第一级：Jev 高置信度
# ---------------------------------------------------------------------------


class TestJevShortCircuits:
    def test_high_confidence_uses_jev_and_skips_deepseek(self) -> None:
        provider, jev, llm = build_hybrid(
            jev_client=FakeJevClient(decision=make_decision()),
            llm_client=FakeLLMClient(),
        )
        result, trace = provider.route_with_trace(understanding_of("重修怎么报名"), make_envelope())

        assert result.decision.source == ROUTE_SOURCE_JEV
        assert result.provider == PROVIDER_HYBRID
        assert jev.calls == 1
        assert llm.calls == 0, "Jev 高置信度时绝不能重复调用 DeepSeek"
        assert trace.jev_called is True
        assert trace.llm_called is False
        assert trace.produced_by == PROVIDER_JEV

    def test_high_confidence_cross_domain(self) -> None:
        decision = decision_for(domain="academic", agent="academic")
        decision.student_affairs = True
        decision.probabilities["student_affairs_needed"] = 0.9
        provider, jev, llm = build_hybrid(
            jev_client=FakeJevClient(decision=decision),
            llm_client=FakeLLMClient(),
        )
        result, _trace = provider.route_with_trace(understanding_of("重修影响奖学金吗"), make_envelope())
        assert result.decision.is_cross_domain is True
        assert llm.calls == 0

    def test_hybrid_is_not_degraded_on_happy_path(self) -> None:
        provider, _jev, _llm = build_hybrid(
            jev_client=FakeJevClient(decision=make_decision()),
            llm_client=FakeLLMClient(),
        )
        result = provider.route(understanding_of("重修怎么报名"), make_envelope())
        assert result.degraded is False
        assert result.fallback_used is False


# ---------------------------------------------------------------------------
# 第二级：Jev 低置信度 → DeepSeek
# ---------------------------------------------------------------------------


class TestFallsBackToDeepSeek:
    def test_low_confidence_calls_deepseek(self) -> None:
        provider, jev, llm = build_hybrid(
            jev_client=FakeJevClient(decision=make_decision(primary_domain_probability=0.42)),
            llm_client=FakeLLMClient(payload=_default_payload("campus_life")),
        )
        result, trace = provider.route_with_trace(understanding_of("宿舍报修怎么弄"), make_envelope())
        assert jev.calls == 1
        assert llm.calls == 1, "Jev 低置信度必须交给 DeepSeek"
        assert result.decision.source == ROUTE_SOURCE_LLM
        assert trace.produced_by == PROVIDER_LLM
        assert result.fallback_used is False, "Jev→DeepSeek 属于正常降级，不算系统兜底"

    def test_conflicting_jev_result_goes_to_deepseek(self) -> None:
        """主领域与所需智能体冲突时视为低置信度。"""
        conflicting = make_decision(
            primary_domain="academic",
            academic=False,
            campus_life=True,
            probabilities={"primary_domain": 0.9, "academic_needed": 0.2, "campus_life_needed": 0.9},
        )
        provider, jev, llm = build_hybrid(
            jev_client=FakeJevClient(decision=conflicting),
            llm_client=FakeLLMClient(),
        )
        _result, trace = provider.route_with_trace(understanding_of("宿舍报修"), make_envelope())
        assert jev.calls == 1
        assert llm.calls == 1
        assert trace.produced_by == PROVIDER_LLM

    def test_jev_timeout_goes_to_deepseek(self) -> None:
        provider, jev, llm = build_hybrid(
            jev_client=FakeJevClient(error=ERROR_TIMEOUT, error_message="超时"),
            llm_client=FakeLLMClient(),
        )
        _result, trace = provider.route_with_trace(understanding_of("重修怎么报名"), make_envelope())
        assert jev.calls == 1
        assert llm.calls == 1
        assert trace.produced_by == PROVIDER_LLM

    def test_no_agent_above_threshold_goes_to_deepseek(self) -> None:
        provider, jev, llm = build_hybrid(
            jev_client=FakeJevClient(
                decision=make_decision(
                    academic=False,
                    probabilities={"primary_domain": 0.9, "academic_needed": 0.05},
                )
            ),
            llm_client=FakeLLMClient(),
        )
        _result, trace = provider.route_with_trace(understanding_of("重修怎么报名"), make_envelope())
        assert jev.calls == 1
        assert llm.calls == 1

    def test_deepseek_failure_falls_back_to_rules(self) -> None:
        provider, jev, llm = build_hybrid(
            jev_client=FakeJevClient(decision=make_decision(primary_domain_probability=0.4)),
            llm_client=FakeLLMClient(error=LLMError("模型服务不可用")),
        )
        result, trace = provider.route_with_trace(understanding_of("重修怎么报名"), make_envelope())
        assert jev.calls == 1
        assert llm.calls >= 1
        assert result.decision.source == ROUTE_SOURCE_FALLBACK
        assert result.fallback_used is True
        assert result.degraded is True
        assert result.decision.plans, "兜底也必须给出可执行计划"
        assert trace.produced_by == PROVIDER_RULE
        assert trace.fallback_used is True

    def test_deepseek_invalid_payload_falls_back_to_rules(self) -> None:
        provider, _jev, llm = build_hybrid(
            jev_client=FakeJevClient(decision=make_decision(primary_domain_probability=0.4)),
            llm_client=FakeLLMClient(payload="这不是 JSON"),
        )
        result, _trace = provider.route_with_trace(understanding_of("重修怎么报名"), make_envelope())
        assert result.decision.source == ROUTE_SOURCE_FALLBACK
        assert llm.calls == 1

    def test_both_fail_still_returns_runnable_decision(self) -> None:
        provider, _jev, _llm = build_hybrid(
            jev_client=FakeJevClient(error=ERROR_TIMEOUT),
            llm_client=FakeLLMClient(error=LLMError("down")),
        )
        result = provider.route(understanding_of("重修怎么报名"), make_envelope())
        assert result.decision.plans
        assert set(result.decision.agents) <= {"academic", "student_affairs", "campus_life"}


# ---------------------------------------------------------------------------
# Jev 未启用 / 无 Key → 等价 llm
# ---------------------------------------------------------------------------


class TestJevUnavailable:
    def test_disabled_jev_equals_llm_mode(self) -> None:
        provider, jev, llm = build_hybrid(
            jev_client=FakeJevClient(enabled=False),
            llm_client=FakeLLMClient(),
        )
        result, trace = provider.route_with_trace(understanding_of("重修怎么报名"), make_envelope())
        assert jev.calls == 0, "未启用时不应发起任何 Jev 调用"
        assert llm.calls == 1
        assert result.decision.source == ROUTE_SOURCE_LLM
        assert trace.produced_by == PROVIDER_LLM

    def test_missing_key_equals_llm_mode(self) -> None:
        provider, jev, llm = build_hybrid(
            jev_client=FakeJevClient(configured=False),
            llm_client=FakeLLMClient(),
        )
        result, trace = provider.route_with_trace(understanding_of("重修怎么报名"), make_envelope())
        assert jev.calls == 0
        assert llm.calls == 1
        assert result.decision.source == ROUTE_SOURCE_LLM

    def test_disabled_jev_and_missing_llm_key_uses_rules(self) -> None:
        """Jev 关闭 + DeepSeek 未配置 → 规则兜底，问答功能照常可用。"""
        provider, _jev, _llm = build_hybrid(
            jev_client=FakeJevClient(enabled=False),
            llm_client=FakeLLMClient(configured=False),
        )
        result = provider.route(understanding_of("重修怎么报名"), make_envelope())
        assert result.decision.plans
        assert result.decision.agents == ["academic"]
        assert result.fallback_used is True

    def test_llm_result_equals_llm_only_mode(self) -> None:
        """hybrid 在 Jev 不可用时，结果应与纯 llm 模式一致。"""
        question = "宿舍报修怎么提交"
        envelope = make_envelope(question)
        understanding = understanding_of(question)

        hybrid, _jev, _llm = build_hybrid(
            jev_client=FakeJevClient(enabled=False),
            llm_client=FakeLLMClient(payload=_default_payload("campus_life")),
        )
        llm_only = LlmProvider(client=FakeLLMClient(payload=_default_payload("campus_life")))  # type: ignore[arg-type]

        hybrid_result = hybrid.route(understanding, envelope)
        llm_result = llm_only.route(understanding, envelope)

        assert hybrid_result.decision.agents == llm_result.decision.agents
        assert hybrid_result.decision.source == llm_result.decision.source


# ---------------------------------------------------------------------------
# 轨迹与可观测性
# ---------------------------------------------------------------------------


class TestChainTrace:
    def test_trace_records_jev_success(self) -> None:
        provider, _jev, _llm = build_hybrid(
            jev_client=FakeJevClient(decision=make_decision()),
            llm_client=FakeLLMClient(),
        )
        _result, trace = provider.route_with_trace(understanding_of("重修"), make_envelope())
        assert trace.to_dict() == {
            "jev_called": True,
            "jev_ok": True,
            "llm_called": False,
            "llm_ok": False,
            "fallback_used": False,
            "produced_by": PROVIDER_JEV,
            "errors": [],
        }

    def test_trace_records_fallback(self) -> None:
        provider, _jev, _llm = build_hybrid(
            jev_client=FakeJevClient(error=ERROR_TIMEOUT),
            llm_client=FakeLLMClient(error=LLMError("down")),
        )
        _result, trace = provider.route_with_trace(understanding_of("重修"), make_envelope())
        assert trace.fallback_used is True
        assert trace.produced_by == PROVIDER_RULE
        assert trace.errors, "失败原因应被记录，便于评测统计"

    def test_trace_errors_do_not_leak_sensitive_text(self) -> None:
        provider, _jev, _llm = build_hybrid(
            jev_client=FakeJevClient(error=ERROR_TIMEOUT, error_message="Jev 调用超时"),
            llm_client=FakeLLMClient(error=LLMError("down")),
        )
        envelope = make_envelope("我手机号[PHONE_1]的重修问题")
        _result, trace = provider.route_with_trace(understanding_of("重修"), envelope)
        joined = " ".join(trace.errors)
        assert "13812345678" not in joined

    def test_provider_field_is_always_hybrid(self) -> None:
        provider, _jev, _llm = build_hybrid(
            jev_client=FakeJevClient(decision=make_decision()),
            llm_client=FakeLLMClient(),
        )
        result = provider.route(understanding_of("重修"), make_envelope())
        assert result.provider == PROVIDER_HYBRID


# ---------------------------------------------------------------------------
# rule / llm 提供者本身
# ---------------------------------------------------------------------------


class TestIndividualProviders:
    def test_rule_provider_matches_stage5_behaviour(self) -> None:
        decision = RuleProvider().route(understanding_of("重修怎么报名"), make_envelope()).decision
        from app.agents.router import plan_by_rules

        expected = plan_by_rules(understanding_of("重修怎么报名"))
        assert decision.agents == expected.agents
        assert decision.source == ROUTE_SOURCE_RULE
        assert decision.is_cross_domain == expected.is_cross_domain

    def test_rule_provider_never_degraded(self) -> None:
        result = RuleProvider().route(understanding_of("重修怎么报名"), make_envelope())
        assert result.degraded is False
        assert result.fallback_used is False

    def test_llm_provider_uses_sanitized_query(self) -> None:
        """发给 DeepSeek 的文本必须是脱敏后的版本。"""
        captured: list[str] = []

        class CapturingLLM(FakeLLMClient):
            def chat(self, messages, **kwargs):  # type: ignore[no-untyped-def]
                captured.extend(item.content for item in messages)
                return super().chat(messages, **kwargs)

        envelope = make_envelope("我手机号[PHONE_1]，重修怎么报名")
        LlmProvider(client=CapturingLLM()).route(understanding_of("我手机号13812345678，重修"), envelope)
        joined = "\n".join(captured)
        assert "[PHONE_1]" in joined
        assert "13812345678" not in joined

    def test_llm_provider_falls_back_when_not_configured(self) -> None:
        result = LlmProvider(client=FakeLLMClient(configured=False)).route(  # type: ignore[arg-type]
            understanding_of("重修怎么报名"), make_envelope()
        )
        assert result.fallback_used is True
        assert result.decision.source == ROUTE_SOURCE_FALLBACK

    def test_llm_provider_marks_degraded_on_error(self) -> None:
        result = LlmProvider(client=FakeLLMClient(error=LLMError("boom"))).route(  # type: ignore[arg-type]
            understanding_of("重修怎么报名"), make_envelope()
        )
        assert result.degraded is True
        assert result.error
