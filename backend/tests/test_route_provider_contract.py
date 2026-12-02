"""路由提供者契约测试（阶段 5.5）。

契约的意义：LangGraph 只消费统一的 `RouteDecision`，
因此无论用哪种模式，必须满足同一组不变量：

1. 四种模式都可解析、都实现同一协议；
2. 全部返回 `RouteProviderResult`，字段齐全；
3. `decision.plans` 永远非空（可执行）；
4. 智能体名称只能取自现有三个，且不超过三个；
5. `source` 取值限定在已知集合内；
6. 高风险问题不进入无核验快速路径；
7. 任何模式都不抛异常；
8. 任何模式都无法绕过脱敏入口（对外文本来自 `envelope.sanitized_query`）。
"""

from __future__ import annotations

import pytest

from app.agents.domain_agents import AGENT_PROFILES
from app.agents.route_providers import (
    PROVIDER_CHOICES,
    PROVIDER_HYBRID,
    PROVIDER_JEV,
    PROVIDER_LLM,
    PROVIDER_RULE,
    RouteProvider,
    RouteProviderResult,
    available_provider_names,
    describe_providers,
    resolve_provider,
    route_with_provider,
)
from app.agents.router import should_use_fast_path
from app.agents.state import (
    COMPLEXITY_COMPLEX,
    COMPLEXITY_SIMPLE,
    ROUTE_SOURCE_FALLBACK,
    ROUTE_SOURCE_HYBRID,
    ROUTE_SOURCE_JEV,
    ROUTE_SOURCE_LLM,
    ROUTE_SOURCE_RULE,
    RouteDecision,
    RouteResult,
)
from app.core.config import settings
from app.models.qa import RiskLevel
from app.schemas.privacy import RoutingEnvelope
from app.services.query_understanding import understand_question

pytestmark = pytest.mark.unit

VALID_SOURCES = {
    ROUTE_SOURCE_RULE,
    ROUTE_SOURCE_LLM,
    ROUTE_SOURCE_JEV,
    ROUTE_SOURCE_HYBRID,
    ROUTE_SOURCE_FALLBACK,
}

SAMPLE_QUESTIONS = [
    "重修报名需要准备哪些材料？",
    "国家励志奖学金的申请条件是什么？",
    "宿舍设施损坏怎么报修？",
    "我重修导致成绩不理想，会不会影响国家励志奖学金的评定？",
    "推荐几款适合写论文的笔记本电脑",
    "我能不能拿到助学金",
]


def envelope_for(question: str) -> RoutingEnvelope:
    return RoutingEnvelope(
        sanitized_query=question,
        available_agents=list(AGENT_PROFILES.keys()),
        detected_risk="low",
    )


# ---------------------------------------------------------------------------
# 协议与注册表
# ---------------------------------------------------------------------------


class TestProtocolAndRegistry:
    @pytest.mark.parametrize("name", PROVIDER_CHOICES)
    def test_every_provider_implements_protocol(self, name: str) -> None:
        provider = resolve_provider(name)
        assert isinstance(provider, RouteProvider)
        assert provider.name == name
        assert callable(provider.route)

    def test_available_names_cover_four_modes(self) -> None:
        assert set(available_provider_names()) == {
            PROVIDER_RULE,
            PROVIDER_LLM,
            PROVIDER_JEV,
            PROVIDER_HYBRID,
        }

    def test_unknown_provider_falls_back_to_rule(self) -> None:
        provider = resolve_provider("no_such_provider")
        assert provider.name == PROVIDER_RULE

    def test_none_reads_configuration(self) -> None:
        provider = resolve_provider(None)
        assert provider.name == settings.agent_route_provider

    def test_describe_providers_shape(self) -> None:
        items = describe_providers()
        assert len(items) == 4
        for item in items:
            assert item["name"] in PROVIDER_CHOICES
            assert isinstance(item["available"], bool)
            assert isinstance(item["note"], str)
        # 恰好一个 active
        assert sum(1 for item in items if item["active"]) == 1


# ---------------------------------------------------------------------------
# 结果不变量
# ---------------------------------------------------------------------------


class TestResultInvariants:
    @pytest.mark.parametrize("name", PROVIDER_CHOICES)
    @pytest.mark.parametrize("question", SAMPLE_QUESTIONS)
    def test_always_runnable_decision(self, name: str, question: str) -> None:
        understanding = understand_question(question, use_llm_rewrite=False)
        result = route_with_provider(understanding, envelope_for(question), provider=name)

        assert isinstance(result, RouteProviderResult)
        assert isinstance(result.decision, RouteDecision)
        assert result.decision.plans, f"{name} 对「{question}」没有给出可执行计划"

    @pytest.mark.parametrize("name", PROVIDER_CHOICES)
    @pytest.mark.parametrize("question", SAMPLE_QUESTIONS)
    def test_agents_are_valid_and_bounded(self, name: str, question: str) -> None:
        understanding = understand_question(question, use_llm_rewrite=False)
        decision = route_with_provider(understanding, envelope_for(question), provider=name).decision
        assert set(decision.agents) <= set(AGENT_PROFILES), "构造了不存在的智能体"
        assert len(decision.plans) <= 3
        assert len(set(decision.agents)) == len(decision.agents), "同一智能体重复下发"

    @pytest.mark.parametrize("name", PROVIDER_CHOICES)
    @pytest.mark.parametrize("question", SAMPLE_QUESTIONS)
    def test_source_is_known(self, name: str, question: str) -> None:
        understanding = understand_question(question, use_llm_rewrite=False)
        decision = route_with_provider(understanding, envelope_for(question), provider=name).decision
        assert decision.source in VALID_SOURCES

    @pytest.mark.parametrize("name", PROVIDER_CHOICES)
    @pytest.mark.parametrize("question", SAMPLE_QUESTIONS)
    def test_complexity_matches_cross_domain(self, name: str, question: str) -> None:
        understanding = understand_question(question, use_llm_rewrite=False)
        decision = route_with_provider(understanding, envelope_for(question), provider=name).decision
        if decision.is_cross_domain:
            assert decision.complexity == COMPLEXITY_COMPLEX
            assert len(decision.plans) > 1
        elif len(decision.plans) == 1:
            assert decision.complexity == COMPLEXITY_SIMPLE

    @pytest.mark.parametrize("name", PROVIDER_CHOICES)
    def test_confidence_within_range(self, name: str) -> None:
        understanding = understand_question("重修怎么报名", use_llm_rewrite=False)
        result = route_with_provider(understanding, envelope_for("重修怎么报名"), provider=name)
        assert 0.0 <= float(result.confidence) <= 1.0

    @pytest.mark.parametrize("name", PROVIDER_CHOICES)
    def test_provider_never_raises(self, name: str) -> None:
        """即使输入是空问题，也必须返回结果而不是抛异常。"""
        understanding = understand_question("   ", use_llm_rewrite=False)
        result = route_with_provider(understanding, envelope_for(""), provider=name)
        assert result.decision is not None

    @pytest.mark.parametrize("name", PROVIDER_CHOICES)
    def test_result_serializes(self, name: str) -> None:
        import json

        understanding = understand_question("重修怎么报名", use_llm_rewrite=False)
        payload = route_with_provider(understanding, envelope_for("重修怎么报名"), provider=name).to_dict()
        serialized = json.dumps(payload, ensure_ascii=False)
        assert "provider" in payload
        # 不得出现思维链字段
        for forbidden in ("reasoning_content", "思维链", "chain_of_thought"):
            assert forbidden not in serialized

    @pytest.mark.parametrize("name", PROVIDER_CHOICES)
    def test_converts_to_stage5_route_result(self, name: str) -> None:
        understanding = understand_question("重修怎么报名", use_llm_rewrite=False)
        converted = route_with_provider(
            understanding, envelope_for("重修怎么报名"), provider=name
        ).to_route_result()
        assert isinstance(converted, RouteResult)
        assert converted.decision.plans
        assert converted.source == converted.decision.source


# ---------------------------------------------------------------------------
# 快速路径与风险
# ---------------------------------------------------------------------------


class TestFastPathInvariants:
    @pytest.mark.parametrize("name", PROVIDER_CHOICES)
    def test_high_risk_never_fast_path(self, name: str) -> None:
        """高风险问题一律不进无核验快速路径（由决策的 risk_level 决定）。"""
        question = "我能不能拿到国家励志奖学金"
        understanding = understand_question(question, use_llm_rewrite=False)
        assert understanding.risk_level == RiskLevel.HIGH, "本用例依赖高风险关键词识别"
        decision = route_with_provider(understanding, envelope_for(question), provider=name).decision
        if decision.risk_level == RiskLevel.HIGH:
            assert should_use_fast_path(decision) is False

    def test_high_risk_flag_forces_complex_path(self) -> None:
        decision = RouteDecision(
            domains=["academic"],
            primary_domain="academic",
            plans=[],
            risk_level=RiskLevel.HIGH,
        )
        assert should_use_fast_path(decision) is False


# ---------------------------------------------------------------------------
# 隐私边界
# ---------------------------------------------------------------------------


class TestPrivacyBoundary:
    @pytest.mark.parametrize("name", PROVIDER_CHOICES)
    def test_provider_receives_only_envelope(self, name: str) -> None:
        """提供者签名只接受 (understanding, envelope)，没有第三个泄密入口。"""
        provider = resolve_provider(name)
        result = provider.route(
            understand_question("重修怎么报名", use_llm_rewrite=False),
            envelope_for("重修怎么报名"),
        )
        assert result.decision.plans

    def test_rule_provider_not_affected_by_sanitized_text(self) -> None:
        """规则模式基于本地关键词，脱敏不改变其判定（占位符不参与匹配）。"""
        raw = "重修怎么报名"
        sanitized = "我手机号[PHONE_1]，重修怎么报名"
        understanding = understand_question(raw, use_llm_rewrite=False)
        plain = route_with_provider(understanding, envelope_for(raw), provider=PROVIDER_RULE).decision
        masked = route_with_provider(understanding, envelope_for(sanitized), provider=PROVIDER_RULE).decision
        assert plain.agents == masked.agents
