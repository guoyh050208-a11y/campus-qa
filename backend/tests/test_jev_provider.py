"""Jev 路由提供者测试（阶段 5.5 第五段核心）。

全部使用**假客户端**，不发起真实调用：
- `FakeJevClient` 模拟 Jev 可用/不可用、高/低置信度、超时、限流、异常响应；
- `FakeLLMClient` 模拟 DeepSeek 结构化路由输出。

覆盖要点：
- Jev 高置信度 → 采用 Jev，且**不调用 DeepSeek**（由 hybrid 测试断言）；
- 低置信度 / 无领域达标 / 主领域与所需智能体冲突 → 标记低置信度；
- 高风险 → `risk_level=high`，且不进入快速路径；
- 最多三个智能体、不会构造不存在的智能体；
- 失败（超时/限流/非法响应）→ 规则兜底且不抛异常。
"""

from __future__ import annotations

import pytest

from app.agents.domain_agents import AGENT_PROFILES
from app.agents.route_providers.base import PROVIDER_JEV
from app.agents.route_providers.jev_provider import (
    REASON_CONFLICT,
    REASON_LOW_PRIMARY,
    REASON_NO_AGENT,
    JevProvider,
    map_jev_decision,
)
from app.agents.router import should_use_fast_path
from app.agents.state import ROUTE_SOURCE_JEV
from app.core.config import settings
from app.schemas.privacy import RoutingEnvelope
from app.services.jev_client import (
    ERROR_RATE_LIMITED,
    ERROR_TIMEOUT,
    JevCallResult,
    JevDecision,
)
from app.services.query_understanding import understand_question

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# 假客户端
# ---------------------------------------------------------------------------


class FakeJevClient:
    """模拟 Jev 客户端。"""

    def __init__(
        self,
        *,
        decision: JevDecision | None = None,
        enabled: bool = True,
        configured: bool = True,
        error: str = "",
        error_message: str = "",
        available: bool | None = None,
    ) -> None:
        self.decision = decision
        self.enabled = enabled
        self.configured = configured
        self.error = error
        self.error_message = error_message
        self.calls = 0
        self._available = available

    @property
    def is_enabled(self) -> bool:
        return self.enabled

    @property
    def is_configured(self) -> bool:
        return self.configured

    @property
    def available(self) -> bool:
        if self._available is not None:
            return self._available
        return self.enabled and self.configured

    def status(self) -> str:
        if not self.enabled:
            return "disabled"
        if not self.configured:
            return "unavailable"
        return "configured"

    def decide(self, *, sanitized_query: str, summary: str = "") -> JevCallResult:
        self.calls += 1
        if self.error:
            return JevCallResult(error=self.error, error_message=self.error_message or self.error)
        return JevCallResult(decision=self.decision, elapsed_ms=12)


def make_decision(**overrides) -> JevDecision:
    """构造 Jev 判定。

    注意：`probability` 映射键使用客户端解析时的真实键名（`*_needed`），
    否则阈值门控拿不到概率，会被保守地判定为低置信度。
    """
    base = {
        "primary_domain": "academic",
        "primary_domain_probability": 0.93,
        "academic": True,
        "student_affairs": False,
        "campus_life": False,
        "high_risk": False,
        "human_review": False,
        "probabilities": {
            "primary_domain": 0.93,
            "academic_needed": 0.95,
            "student_affairs_needed": 0.1,
            "campus_life_needed": 0.1,
        },
        "elapsed_ms": 12,
    }
    base.update(overrides)
    return JevDecision(**base)


def decision_for(
    *,
    domain: str,
    agent: str,
    high_risk: bool = False,
    primary_prob: float | None = 0.93,
    agent_prob: float | None = 0.95,
) -> JevDecision:
    """构造「主领域与所需智能体一致」的判定，避免触发冲突规则。"""
    probabilities: dict[str, float | None] = {"primary_domain": primary_prob}
    flags = {
        "academic": agent == "academic",
        "student_affairs": agent == "student_affairs",
        "campus_life": agent == "campus_life",
    }
    for name in ("academic", "student_affairs", "campus_life"):
        probabilities[f"{name}_needed"] = agent_prob if flags[name] else 0.05
    return make_decision(
        primary_domain=domain,
        primary_domain_probability=primary_prob,
        high_risk=high_risk,
        probabilities=probabilities,
        **flags,
    )


def make_envelope(question: str = "重修怎么报名") -> RoutingEnvelope:
    return RoutingEnvelope(
        sanitized_query=question,
        available_agents=list(AGENT_PROFILES.keys()),
        detected_risk="low",
    )


def understanding_of(question: str):  # type: ignore[no-untyped-def]
    return understand_question(question, use_llm_rewrite=False)


# ---------------------------------------------------------------------------
# 映射规则
# ---------------------------------------------------------------------------


class TestMapping:
    def test_single_domain_maps_to_simple(self) -> None:
        u = understanding_of("重修怎么报名")
        mapping = map_jev_decision(make_decision(), u, envelope=make_envelope())
        assert mapping.decision is not None
        decision = mapping.decision
        assert decision.agents == ["academic"]
        assert decision.complexity == "simple"
        assert decision.is_cross_domain is False
        assert decision.source == ROUTE_SOURCE_JEV
        assert mapping.low_confidence is False

    def test_two_agents_map_to_complex_cross_domain(self) -> None:
        u = understanding_of("重修影响奖学金吗")
        decision = make_decision(
            academic=True,
            student_affairs=True,
            probabilities={
                "primary_domain": 0.9,
                "academic_needed": 0.9,
                "student_affairs_needed": 0.88,
                "campus_life_needed": 0.05,
            },
        )
        mapping = map_jev_decision(decision, u, envelope=make_envelope())
        assert mapping.decision is not None
        assert set(mapping.decision.agents) == {"academic", "student_affairs"}
        assert mapping.decision.complexity == "complex"
        assert mapping.decision.is_cross_domain is True

    def test_three_agents_allowed(self) -> None:
        u = understanding_of("重修、奖学金和宿舍一起问")
        decision = make_decision(
            academic=True,
            student_affairs=True,
            campus_life=True,
            probabilities={
                "primary_domain": 0.9,
                "academic_needed": 0.9,
                "student_affairs_needed": 0.9,
                "campus_life_needed": 0.9,
            },
        )
        mapping = map_jev_decision(decision, u, envelope=make_envelope())
        assert mapping.decision is not None
        assert len(mapping.decision.plans) == 3

    def test_never_exceeds_three_agents(self) -> None:
        u = understanding_of("全部都问")
        decision = make_decision(
            academic=True,
            student_affairs=True,
            campus_life=True,
            probabilities={"primary_domain": 0.9},
        )
        mapping = map_jev_decision(decision, u, envelope=make_envelope())
        assert mapping.decision is not None
        assert len(mapping.decision.plans) <= 3
        assert set(mapping.decision.agents) <= set(AGENT_PROFILES)

    def test_low_primary_confidence_is_flagged(self) -> None:
        u = understanding_of("这个怎么弄")
        decision = make_decision(primary_domain_probability=0.5)
        mapping = map_jev_decision(decision, u, envelope=make_envelope())
        assert mapping.decision is None
        assert mapping.low_confidence is True
        assert mapping.reason_code == REASON_LOW_PRIMARY

    def test_missing_probability_is_not_high_confidence(self) -> None:
        u = understanding_of("重修怎么报名")
        decision = make_decision(primary_domain_probability=None)
        mapping = map_jev_decision(decision, u, envelope=make_envelope())
        assert mapping.decision is None
        assert mapping.low_confidence is True

    def test_unknown_primary_domain_is_low_confidence(self) -> None:
        u = understanding_of("随便问问")
        decision = make_decision(primary_domain="unknown", primary_domain_probability=0.9)
        mapping = map_jev_decision(decision, u, envelope=make_envelope())
        assert mapping.decision is None

    def test_no_agent_above_threshold_is_flagged(self) -> None:
        """没有领域达标时**不得随意选择默认智能体**。"""
        u = understanding_of("重修怎么报名")
        decision = make_decision(
            academic=False,
            probabilities={"primary_domain": 0.9, "academic_needed": 0.1},
        )
        mapping = map_jev_decision(decision, u, envelope=make_envelope())
        assert mapping.decision is None
        assert mapping.reason_code in (REASON_NO_AGENT, REASON_CONFLICT)

    def test_primary_domain_conflict_is_flagged(self) -> None:
        """主领域是 academic，但 Jev 说只需要 campus_life → 冲突，交给下一级复核。"""
        u = understanding_of("宿舍报修")
        decision = make_decision(
            primary_domain="academic",
            academic=False,
            campus_life=True,
            probabilities={"primary_domain": 0.9, "academic_needed": 0.2, "campus_life_needed": 0.9},
        )
        mapping = map_jev_decision(decision, u, envelope=make_envelope())
        assert mapping.decision is None
        assert mapping.reason_code == REASON_CONFLICT

    def test_agent_below_threshold_is_excluded(self) -> None:
        u = understanding_of("重修和宿舍")
        decision = make_decision(
            academic=True,
            campus_life=True,
            probabilities={
                "primary_domain": 0.9,
                "academic_needed": 0.95,
                "campus_life_needed": 0.6,  # 低于 0.75
            },
        )
        mapping = map_jev_decision(decision, u, envelope=make_envelope())
        assert mapping.decision is not None
        assert mapping.decision.agents == ["academic"]

    def test_high_risk_sets_high_risk_level(self) -> None:
        u = understanding_of("重修怎么报名")
        decision = make_decision(high_risk=True)
        mapping = map_jev_decision(decision, u, envelope=make_envelope())
        assert mapping.decision is not None
        assert mapping.decision.risk_level == "high"

    def test_high_risk_never_uses_fast_path(self) -> None:
        u = understanding_of("我能不能拿到奖学金")
        decision = decision_for(domain="student_affairs", agent="student_affairs", high_risk=True)
        mapping = map_jev_decision(decision, u, envelope=make_envelope())
        assert mapping.decision is not None
        assert mapping.decision.risk_level == "high"
        assert should_use_fast_path(mapping.decision) is False

    def test_normal_question_can_use_fast_path(self) -> None:
        u = understanding_of("重修怎么报名")
        mapping = map_jev_decision(make_decision(), u, envelope=make_envelope())
        assert mapping.decision is not None
        assert should_use_fast_path(mapping.decision) is True

    def test_jev_does_not_decide_evidence_status(self) -> None:
        """Jev 不能决定「证据是否充分」——决策里不应出现该字段。"""
        u = understanding_of("重修怎么报名")
        mapping = map_jev_decision(make_decision(), u, envelope=make_envelope())
        assert mapping.decision is not None
        assert "evidence_status" not in mapping.decision.to_dict()

    def test_reason_is_generated_locally(self) -> None:
        u = understanding_of("重修怎么报名")
        mapping = map_jev_decision(make_decision(), u, envelope=make_envelope())
        assert mapping.decision is not None
        assert "Jev 判定" in mapping.decision.reason
        assert len(mapping.decision.reason) <= 120

    def test_confidence_comes_from_primary_probability(self) -> None:
        u = understanding_of("重修怎么报名")
        mapping = map_jev_decision(
            make_decision(primary_domain_probability=0.91), u, envelope=make_envelope()
        )
        assert mapping.confidence == pytest.approx(0.91)

    def test_sanitized_query_used_for_sub_question(self) -> None:
        """子问题必须取自脱敏后的文本，绝不回落到原始问题。"""
        envelope = make_envelope("我手机号[PHONE_1]，重修怎么报名")
        u = understanding_of("我手机号13812345678，重修怎么报名")
        mapping = map_jev_decision(make_decision(), u, envelope=envelope)
        assert mapping.decision is not None
        assert "[PHONE_1]" in mapping.decision.plans[0].sub_question
        assert "13812345678" not in mapping.decision.plans[0].sub_question


# ---------------------------------------------------------------------------
# 提供者行为
# ---------------------------------------------------------------------------


class TestProviderBehaviour:
    def test_high_confidence_produces_jev_result(self) -> None:
        provider = JevProvider(client=FakeJevClient(decision=make_decision()))  # type: ignore[arg-type]
        result = provider.route(understanding_of("重修怎么报名"), make_envelope())
        assert result.decision.source == ROUTE_SOURCE_JEV
        assert result.degraded is False
        assert result.fallback_used is False
        assert result.provider == PROVIDER_JEV
        assert result.confidence > 0.8

    def test_low_confidence_falls_back_to_rules(self) -> None:
        provider = JevProvider(  # type: ignore[arg-type]
            client=FakeJevClient(decision=make_decision(primary_domain_probability=0.4))
        )
        result = provider.route(understanding_of("重修怎么报名"), make_envelope())
        assert result.fallback_used is True
        assert result.degraded is True
        assert result.decision.plans, "兜底结果必须有可执行计划"
        assert result.decision.agents == ["academic"]

    def test_timeout_falls_back_to_rules(self) -> None:
        provider = JevProvider(  # type: ignore[arg-type]
            client=FakeJevClient(error=ERROR_TIMEOUT, error_message="Jev 调用超时（2.0s）")
        )
        result = provider.route(understanding_of("宿舍报修"), make_envelope())
        assert result.degraded is True
        assert result.decision.agents == ["campus_life"]
        assert result.error == ERROR_TIMEOUT

    def test_rate_limit_falls_back_to_rules(self) -> None:
        provider = JevProvider(  # type: ignore[arg-type]
            client=FakeJevClient(error=ERROR_RATE_LIMITED, error_message="限流")
        )
        result = provider.route(understanding_of("重修怎么报名"), make_envelope())
        assert result.degraded is True
        assert result.error == ERROR_RATE_LIMITED

    def test_disabled_client_falls_back(self) -> None:
        provider = JevProvider(client=FakeJevClient(enabled=False))  # type: ignore[arg-type]
        result = provider.route(understanding_of("重修怎么报名"), make_envelope())
        assert result.fallback_used is True
        assert result.decision.plans

    def test_configured_but_no_key_falls_back(self) -> None:
        provider = JevProvider(client=FakeJevClient(configured=False))  # type: ignore[arg-type]
        result = provider.route(understanding_of("重修怎么报名"), make_envelope())
        assert result.fallback_used is True

    def test_provider_never_raises(self) -> None:
        provider = JevProvider(client=FakeJevClient(error="unexpected"))  # type: ignore[arg-type]
        result = provider.route(understanding_of("重修"), make_envelope())
        assert result.decision.plans

    def test_evaluate_exposes_mapping_without_fallback(self) -> None:
        """hybrid 需要「先看 Jev 行不行」，因此提供 evaluate() 不兜底的入口。"""
        provider = JevProvider(  # type: ignore[arg-type]
            client=FakeJevClient(decision=make_decision(primary_domain_probability=0.5))
        )
        mapping, call = provider.evaluate(understanding_of("重修怎么报名"), make_envelope())
        assert mapping.decision is None
        assert mapping.low_confidence is True
        assert call.ok is True

    def test_evaluate_reports_call_failure(self) -> None:
        provider = JevProvider(client=FakeJevClient(error=ERROR_TIMEOUT))  # type: ignore[arg-type]
        mapping, call = provider.evaluate(understanding_of("重修"), make_envelope())
        assert mapping.decision is None
        assert call.ok is False


# ---------------------------------------------------------------------------
# 阈值配置化
# ---------------------------------------------------------------------------


class TestThresholds:
    def test_thresholds_come_from_settings(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """阈值必须集中配置，不允许散落在业务代码里。"""
        monkeypatch.setattr(settings, "jev_agent_threshold", 0.95)
        u = understanding_of("重修和宿舍")
        decision = make_decision(
            academic=True,
            campus_life=True,
            probabilities={
                "primary_domain": 0.9,
                "academic_needed": 0.9,  # 低于新阈值 0.95
                "campus_life_needed": 0.9,
            },
        )
        mapping = map_jev_decision(decision, u, envelope=make_envelope())
        # 提高阈值后所有领域都不达标 → 低置信度
        assert mapping.decision is None

    def test_primary_confidence_threshold_effective(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "jev_primary_confidence", 0.95)
        u = understanding_of("重修怎么报名")
        mapping = map_jev_decision(make_decision(primary_domain_probability=0.9), u, envelope=make_envelope())
        assert mapping.decision is None
