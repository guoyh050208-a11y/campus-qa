"""主控路由测试：单领域、跨领域、证据不足、路由失败。

本文件是**纯单元测试**：不访问数据库、Milvus 与真实模型。
主控模型的行为通过一个可编程的假客户端注入，因此可以稳定复现
「模型返回非法 JSON」「模型点名了不存在的智能体」等失败路径。
"""

from __future__ import annotations

import json

import pytest

from app.agents.domain_agents import (
    AGENT_ACADEMIC,
    AGENT_CAMPUS_LIFE,
    AGENT_PROFILES,
    AGENT_STUDENT_AFFAIRS,
    agent_for_domain,
)
from app.agents.errors import RouteFailedError
from app.agents.router import (
    MAX_PLANS,
    RouteDecisionSchema,
    fallback_plan,
    is_clear_single_domain,
    parse_route_payload,
    plan_by_rules,
    reconcile_cross_domain,
    route,
    should_use_fast_path,
)
from app.agents.state import (
    COMPLEXITY_COMPLEX,
    COMPLEXITY_SIMPLE,
    ROUTE_SOURCE_FALLBACK,
    ROUTE_SOURCE_LLM,
    ROUTE_SOURCE_RULE,
)
from app.services.llm_client import ChatResult, ChatUsage, LLMTimeoutError
from app.services.query_understanding import (
    ALL_CATEGORIES,
    DOMAIN_COMMON,
    ROUTABLE_DOMAINS,
    understand_question,
)

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# 假主控模型
# ---------------------------------------------------------------------------


class FakeLLM:
    """可编程的假模型客户端。`reply` 为 None 时抛出异常。"""

    def __init__(self, reply: str | None = None, *, configured: bool = True, error: Exception | None = None):
        self.reply = reply
        self.configured = configured
        self.error = error
        self.calls: list[list] = []

    @property
    def is_configured(self) -> bool:
        return self.configured

    def chat(self, messages, **kwargs):  # type: ignore[no-untyped-def]
        self.calls.append(list(messages))
        if self.error is not None:
            raise self.error
        return ChatResult(
            content=self.reply or "",
            model="fake",
            finish_reason="stop",
            usage=ChatUsage(prompt_tokens=10, completion_tokens=10),
            elapsed_ms=1,
        )


def _understanding(question: str):
    """只用规则做问题理解（不调用模型），保证测试确定性。"""
    return understand_question(question, use_llm_rewrite=False)


def _payload(**overrides) -> str:
    base = {
        "domains": ["academic"],
        "primary_domain": "academic",
        "is_cross_domain": False,
        "complexity": "simple",
        "risk_level": "low",
        "plans": [{"agent": "academic", "sub_question": "重修报名需要哪些材料", "domains": ["academic"]}],
        "reason": "单一领域：教务与学籍",
    }
    base.update(overrides)
    return json.dumps(base, ensure_ascii=False)


# ---------------------------------------------------------------------------
# 单领域
# ---------------------------------------------------------------------------


class TestSingleDomainRouting:
    """单领域问题：只启动一个专业智能体，走快速路径。"""

    def test_academic_keywords_route_to_academic_agent(self) -> None:
        decision = plan_by_rules(_understanding("重修报名需要准备哪些材料？"))
        assert decision.primary_domain == "academic"
        assert decision.agents == [AGENT_ACADEMIC]
        assert decision.is_cross_domain is False
        assert decision.complexity == COMPLEXITY_SIMPLE
        assert should_use_fast_path(decision) is True

    def test_student_affairs_keywords_route_to_student_affairs_agent(self) -> None:
        decision = plan_by_rules(_understanding("国家励志奖学金的申请条件是什么？"))
        assert decision.primary_domain == "student_affairs"
        assert decision.agents == [AGENT_STUDENT_AFFAIRS]
        assert should_use_fast_path(decision) is True

    def test_campus_life_keywords_route_to_campus_life_agent(self) -> None:
        decision = plan_by_rules(_understanding("宿舍设施损坏怎么报修？"))
        assert decision.primary_domain == "campus_life"
        assert decision.agents == [AGENT_CAMPUS_LIFE]
        assert should_use_fast_path(decision) is True

    @pytest.mark.parametrize(
        ("question", "expected_agent"),
        [
            ("优秀学生、优秀学生干部评选", AGENT_STUDENT_AFFAIRS),
            ("先进班级评选", AGENT_STUDENT_AFFAIRS),
            ("十佳大学生评选", AGENT_STUDENT_AFFAIRS),
            ("优秀毕业生评选条件", AGENT_STUDENT_AFFAIRS),
            ("校内张贴宣传品规定", AGENT_STUDENT_AFFAIRS),
            ("学生证管理规定", AGENT_STUDENT_AFFAIRS),
            ("校内网络直播行为规范", AGENT_STUDENT_AFFAIRS),
            ("班级称谓如何使用", AGENT_STUDENT_AFFAIRS),
            ("学生社团建设规定", AGENT_STUDENT_AFFAIRS),
            ("学生档案怎么管理", AGENT_STUDENT_AFFAIRS),
            ("学生军训规定", AGENT_STUDENT_AFFAIRS),
            ("学生集体户口怎么办理", AGENT_STUDENT_AFFAIRS),
            ("图书馆借阅规则", AGENT_CAMPUS_LIFE),
            ("体育场馆器材如何借用", AGENT_CAMPUS_LIFE),
            ("校园交通秩序规定", AGENT_CAMPUS_LIFE),
        ],
    )
    def test_handbook_specific_terms_use_single_agent(self, question: str, expected_agent: str) -> None:
        understanding = _understanding(question)
        decision = plan_by_rules(understanding)
        assert decision.agents == [expected_agent]
        assert is_clear_single_domain(understanding) is True

    def test_real_cross_domain_question_keeps_two_agents(self) -> None:
        understanding = _understanding("重修会影响优秀毕业生评选吗")
        decision = plan_by_rules(understanding)
        assert set(decision.agents) == {AGENT_ACADEMIC, AGENT_STUDENT_AFFAIRS}
        assert is_clear_single_domain(understanding) is False

    def test_academic_and_notice_share_one_agent(self) -> None:
        """教务与通知由同一智能体负责，不应被拆成两个子任务重复检索。"""
        decision = plan_by_rules(_understanding("在校证明怎么开具，需要哪些材料？"))
        assert set(decision.domains) <= {"academic", "notice"}
        assert decision.agents == [AGENT_ACADEMIC]
        assert decision.is_cross_domain is False

    def test_unknown_domain_uses_general_agent_without_cross_domain(self) -> None:
        decision = plan_by_rules(_understanding("今天天气怎么样"))
        assert decision.domains == []
        assert decision.agents == [AGENT_ACADEMIC]
        assert decision.is_cross_domain is False
        assert "通用智能体" in decision.reason

    def test_high_risk_question_skips_fast_path(self) -> None:
        """高风险问题（涉及个人资格判定）必须走完整协同路径，以便核验更严格地把关。"""
        decision = plan_by_rules(_understanding("我能不能申请到国家励志奖学金"))
        assert decision.risk_level == "high"
        assert should_use_fast_path(decision) is False

    def test_simple_path_can_be_disabled_by_configuration(self) -> None:
        decision = plan_by_rules(_understanding("重修怎么报名？"))
        assert should_use_fast_path(decision, enabled=False) is False

    def test_llm_route_accepted_when_schema_valid(self) -> None:
        result = route(
            _understanding("重修报名需要什么材料"),
            client=FakeLLM(_payload()),
            use_llm=True,
        )
        assert result.source == ROUTE_SOURCE_LLM
        assert result.fallback_used is False
        assert result.decision.agents == [AGENT_ACADEMIC]

    def test_rules_used_when_llm_disabled(self) -> None:
        result = route(_understanding("重修怎么报名"), client=FakeLLM(_payload()), use_llm=False)
        assert result.source == ROUTE_SOURCE_RULE
        assert result.decision.agents == [AGENT_ACADEMIC]

    def test_rules_used_when_client_not_configured(self) -> None:
        client = FakeLLM(_payload(), configured=False)
        result = route(_understanding("重修怎么报名"), client=client, use_llm=True)
        assert result.source == ROUTE_SOURCE_RULE
        assert client.calls == [], "未配置密钥时不应发起模型调用"


# ---------------------------------------------------------------------------
# 跨领域
# ---------------------------------------------------------------------------


class TestCrossDomainRouting:
    """跨领域问题：按领域拆分为多个子任务，走协同路径。"""

    def test_academic_plus_student_affairs_splits_into_two_plans(self) -> None:
        decision = plan_by_rules(_understanding("重修会不会影响我申请国家励志奖学金？"))
        assert decision.is_cross_domain is True
        assert decision.complexity == COMPLEXITY_COMPLEX
        assert set(decision.agents) == {AGENT_ACADEMIC, AGENT_STUDENT_AFFAIRS}
        assert should_use_fast_path(decision) is False

    def test_academic_plus_campus_life_splits_into_two_plans(self) -> None:
        decision = plan_by_rules(_understanding("宿舍网络坏了怎么报修，会不会影响我的选课成绩录入？"))
        assert decision.is_cross_domain is True
        assert AGENT_CAMPUS_LIFE in decision.agents and AGENT_ACADEMIC in decision.agents

    def test_three_domains_produce_three_plans(self) -> None:
        decision = plan_by_rules(_understanding("成绩复核期间能不能申请调宿，助学金材料还要不要重新交？"))
        assert len(decision.agents) == 3
        assert set(decision.agents) == {AGENT_ACADEMIC, AGENT_STUDENT_AFFAIRS, AGENT_CAMPUS_LIFE}

    def test_each_plan_has_self_contained_sub_question(self) -> None:
        decision = plan_by_rules(_understanding("重修会不会影响我申请国家励志奖学金？"))
        for plan in decision.plans:
            assert plan.sub_question.strip()
            assert len(plan.sub_question) <= 200
            assert plan.domains, "每个子任务都必须标注所属领域"

    def test_llm_cross_domain_plans_are_used(self) -> None:
        payload = _payload(
            domains=["academic", "student_affairs"],
            primary_domain="academic",
            is_cross_domain=True,
            complexity="complex",
            plans=[
                {
                    "agent": "academic",
                    "sub_question": "重修报名与成绩如何记载",
                    "domains": ["academic"],
                },
                {
                    "agent": "student_affairs",
                    "sub_question": "国家励志奖学金的申请条件中与课程成绩相关的要求",
                    "domains": ["student_affairs"],
                },
            ],
        )
        result = route(_understanding("重修会影响奖学金吗"), client=FakeLLM(payload), use_llm=True)
        assert result.decision.is_cross_domain is True
        assert len(result.decision.plans) == 2
        assert should_use_fast_path(result.decision) is False

    def test_llm_claiming_cross_domain_with_single_plan_is_corrected(self) -> None:
        """模型自称跨领域但只给一个计划时，必须按非跨领域处理，避免整合环节空转。"""
        payload = _payload(is_cross_domain=True, complexity="complex")
        decision = route(_understanding("重修怎么报名"), client=FakeLLM(payload), use_llm=True).decision
        assert decision.is_cross_domain is False
        assert decision.complexity == COMPLEXITY_SIMPLE

    def test_duplicate_agent_plans_are_merged(self) -> None:
        payload = _payload(
            domains=["academic", "notice"],
            is_cross_domain=True,
            complexity="complex",
            plans=[
                {"agent": "academic", "sub_question": "重修报名时间", "domains": ["academic"]},
                {"agent": "academic", "sub_question": "证明开具流程", "domains": ["notice"]},
            ],
        )
        decision = route(_understanding("重修报名与证明开具"), client=FakeLLM(payload), use_llm=True).decision
        assert len(decision.plans) == 1, "同一智能体重复下发时必须合并"

    def test_plans_are_capped(self) -> None:
        payload = _payload(
            domains=["academic", "student_affairs", "campus_life"],
            is_cross_domain=True,
            complexity="complex",
            plans=[
                {"agent": "academic", "sub_question": "问题一", "domains": ["academic"]},
                {"agent": "student_affairs", "sub_question": "问题二", "domains": ["student_affairs"]},
                {"agent": "campus_life", "sub_question": "问题三", "domains": ["campus_life"]},
            ],
        )
        decision = route(_understanding("跨领域问题"), client=FakeLLM(payload), use_llm=True).decision
        assert len(decision.plans) <= MAX_PLANS

    def test_llm_missing_a_domain_is_completed_by_rules(self) -> None:
        """主控漏判跨领域时按规则补齐，避免只回答一半。

        实测案例：「成绩复核期间如果课程需要重修，报名时间和材料怎么安排？」
        主控只分派了教务，而规则识别到教务 + 通知（办事指南）；
        若不补齐，回答会缺少材料与办理入口部分。
        """
        payload = _payload(
            domains=["academic"],
            primary_domain="academic",
            is_cross_domain=False,
            complexity="simple",
            plans=[
                {
                    "agent": "academic",
                    "sub_question": "成绩复核与重修报名安排",
                    "domains": ["academic"],
                }
            ],
        )
        result = route(
            _understanding("成绩复核期间如果课程需要重修，报名时间和材料怎么安排？"),
            client=FakeLLM(payload),
            use_llm=True,
        )
        assert result.decision.agents, "补齐后仍必须有可执行的智能体"
        assert result.source == ROUTE_SOURCE_LLM, "补全不改变路由来源"
        # 规则识别到多领域时，最终结果必须按跨领域处理
        rule_decision = plan_by_rules(
            _understanding("成绩复核期间如果课程需要重修，报名时间和材料怎么安排？")
        )
        if rule_decision.is_cross_domain:
            assert result.decision.is_cross_domain is True
            assert set(result.decision.agents) >= set(rule_decision.agents)

    def test_reconcile_returns_none_when_llm_already_cross_domain(self) -> None:
        rule_decision = plan_by_rules(_understanding("重修会不会影响我申请国家励志奖学金？"))
        llm_decision = plan_by_rules(_understanding("重修会不会影响我申请国家励志奖学金？"))
        assert rule_decision.is_cross_domain is True
        assert reconcile_cross_domain(llm_decision, rule_decision) is None

    def test_reconcile_returns_none_when_rules_are_single_domain(self) -> None:
        llm_decision = plan_by_rules(_understanding("重修怎么报名？"))
        rule_decision = plan_by_rules(_understanding("重修怎么报名？"))
        assert rule_decision.is_cross_domain is False
        assert reconcile_cross_domain(llm_decision, rule_decision) is None

    def test_reconcile_adds_missing_agents(self) -> None:
        # 规则识别到教务 + 奖助；主控只给教务
        rule_decision = plan_by_rules(_understanding("重修会不会影响我申请国家励志奖学金？"))
        llm_decision = plan_by_rules(_understanding("重修怎么报名？"))
        merged = reconcile_cross_domain(llm_decision, rule_decision)
        assert merged is not None
        assert set(merged.agents) >= set(rule_decision.agents)
        assert merged.is_cross_domain is True
        assert len(merged.plans) <= MAX_PLANS


# ---------------------------------------------------------------------------
# 路由失败
# ---------------------------------------------------------------------------


class TestRoutingFailure:
    """路由失败必须可解释、可兜底，绝不让问答中断。"""

    def test_invalid_json_falls_back_to_rules(self) -> None:
        result = route(
            _understanding("重修报名需要准备哪些材料？"),
            client=FakeLLM("这是一段说明文字，而不是 JSON"),
            use_llm=True,
        )
        assert result.fallback_used is True
        assert result.source == ROUTE_SOURCE_FALLBACK
        assert result.degraded is True
        assert result.decision.agents, "兜底路由必须给出可执行的计划"
        assert result.decision.agents == [AGENT_ACADEMIC]

    def test_unknown_agent_name_is_rejected_and_falls_back(self) -> None:
        """模型点名不存在的智能体时，Pydantic Literal 校验必须直接拦下。"""
        payload = _payload(
            plans=[{"agent": "finance_agent", "sub_question": "学费缴纳", "domains": ["academic"]}]
        )
        result = route(_understanding("重修怎么报名"), client=FakeLLM(payload), use_llm=True)
        assert result.fallback_used is True
        assert set(result.decision.agents) <= set(AGENT_PROFILES), "兜底结果不得包含未知智能体"

    def test_missing_required_field_is_rejected(self) -> None:
        payload = json.dumps({"domains": ["academic"], "reason": "缺少必填字段"}, ensure_ascii=False)
        with pytest.raises(RouteFailedError):
            parse_route_payload(payload)

    def test_empty_plan_list_is_rejected(self) -> None:
        with pytest.raises(RouteFailedError):
            parse_route_payload(_payload(plans=[]))

    def test_model_error_falls_back_to_rules(self) -> None:
        result = route(
            _understanding("宿舍报修怎么提交？"),
            client=FakeLLM(error=LLMTimeoutError("模型调用超时（测试注入）")),
            use_llm=True,
        )
        assert result.fallback_used is True
        assert result.decision.agents == [AGENT_CAMPUS_LIFE]

    def test_code_block_wrapped_json_is_accepted(self) -> None:
        wrapped = f"```json\n{_payload()}\n```"
        schema = parse_route_payload(wrapped)
        assert isinstance(schema, RouteDecisionSchema)
        assert schema.plans[0].agent == AGENT_ACADEMIC

    def test_json_with_surrounding_text_is_accepted(self) -> None:
        noisy = f"好的，以下是路由结果：\n{_payload()}\n以上。"
        schema = parse_route_payload(noisy)
        assert schema.primary_domain == "academic"

    def test_fallback_plan_always_executable(self) -> None:
        """兜底路由在任何输入下都必须产出至少一个合法计划。"""
        for question in ("", "？", "asdfghjkl", "完全无关的话题"):
            decision = fallback_plan(_understanding(question), reason="测试兜底")
            assert decision.plans
            assert all(plan.agent in AGENT_PROFILES for plan in decision.plans)
            assert decision.fallback_used is True

    def test_fallback_uses_unknown_domain_general_agent(self) -> None:
        """规则也无法识别领域时，用通用智能体承接，并在 reason 中标注兜底。"""
        result = route(
            _understanding("随便问问"),
            client=FakeLLM("不是 JSON"),
            use_llm=True,
        )
        assert result.decision.agents == [AGENT_ACADEMIC]
        assert result.decision.fallback_used is True
        assert result.degraded_reason


# ---------------------------------------------------------------------------
# 领域与智能体映射
# ---------------------------------------------------------------------------


class TestDomainAgentMapping:
    """领域 → 智能体的映射与授权范围必须自洽。"""

    @pytest.mark.parametrize("domain", list(ROUTABLE_DOMAINS))
    def test_every_routable_domain_maps_to_a_known_agent(self, domain: str) -> None:
        agent = agent_for_domain(domain)
        assert agent in AGENT_PROFILES
        assert domain in AGENT_PROFILES[agent].domains

    def test_shared_categories_are_not_routing_targets(self) -> None:
        """`common` 是共享检索分类，不得成为路由领域。"""
        assert DOMAIN_COMMON in ALL_CATEGORIES
        assert DOMAIN_COMMON not in ROUTABLE_DOMAINS
        for profile in AGENT_PROFILES.values():
            assert DOMAIN_COMMON not in profile.domains
            assert DOMAIN_COMMON in profile.scope

    def test_every_agent_has_non_empty_scope(self) -> None:
        """分类白名单为空会让工具拒绝检索，必须在配置层面就发现。"""
        for name, profile in AGENT_PROFILES.items():
            assert profile.scope, f"{name} 未配置分类白名单"
            assert set(profile.domains) <= set(profile.scope), "路由领域必须包含在检索范围内"

    def test_scopes_cover_all_categories(self) -> None:
        owned: set[str] = set()
        for profile in AGENT_PROFILES.values():
            owned |= set(profile.scope)
        assert owned == set(ALL_CATEGORIES), "所有知识分类都必须至少归属一个智能体"

    def test_only_shared_category_belongs_to_multiple_agents(self) -> None:
        """除 common 外，分类必须唯一归属某个智能体，避免检索范围互相渗透。"""
        counter: dict[str, int] = {}
        for profile in AGENT_PROFILES.values():
            for item in profile.scope:
                counter[item] = counter.get(item, 0) + 1
        shared = {key for key, value in counter.items() if value > 1}
        assert shared == {DOMAIN_COMMON}

    def test_agent_count_is_unchanged(self) -> None:
        """阶段 5.6 明确不新增智能体。"""
        assert len(AGENT_PROFILES) == 3
        assert set(AGENT_PROFILES) == {AGENT_ACADEMIC, AGENT_STUDENT_AFFAIRS, AGENT_CAMPUS_LIFE}
