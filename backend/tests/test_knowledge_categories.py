"""知识分类扩展与路由测试（阶段 5.6 步骤 2）。

设计约束（用户明确要求）：
1. **保留现有三个智能体，不新增智能体**；
2. `common`、`safety` **只作为知识库分类**；
3. `common` 是跨三个智能体共享的检索分类，**不是路由目标**；
4. `safety` 在检索与路由上都归入校园生活智能体；
5. **Jev 开关打开或关闭时都必须能正确路由**。

本文件同时校验后端分类定义与前端分类选项一致，避免两端漂移。
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from app.agents.domain_agents import (
    AGENT_ACADEMIC,
    AGENT_CAMPUS_LIFE,
    AGENT_PROFILES,
    AGENT_STUDENT_AFFAIRS,
    agent_for_domain,
    build_tool,
)
from app.agents.route_providers import (
    PROVIDER_RULE,
    route_with_provider,
)
from app.agents.router import DomainName, plan_by_rules
from app.agents.state import ROUTE_SOURCE_RULE
from app.services.document_service import CATEGORY_CHOICES, CATEGORY_LABELS
from app.services.query_understanding import (
    ALL_CATEGORIES,
    DOMAIN_COMMON,
    DOMAIN_LABELS,
    DOMAIN_SAFETY,
    ROUTABLE_DOMAINS,
    SHARED_DOMAINS,
    understand_question,
)

pytestmark = pytest.mark.unit

FRONTEND = Path(__file__).resolve().parents[2] / "frontend" / "src"

SAFETY_QUESTION = "学生宿舍发生火灾时应当如何疏散和报警？"
SAFETY_QUESTION_2 = "校园内骑电动车和停放自行车有哪些规定？"
COMMON_QUESTION = "学生手册对学生权利和义务是怎么规定的？"


class TestCategoryDefinitions:
    """分类定义必须在各模块之间保持一致。"""

    def test_document_service_choices_are_complete(self) -> None:
        assert set(CATEGORY_CHOICES) == set(ALL_CATEGORIES)
        assert len(CATEGORY_CHOICES) == 6
        for code in ("common", "safety"):
            assert code in CATEGORY_CHOICES

    def test_every_category_has_a_label(self) -> None:
        for code in CATEGORY_CHOICES:
            assert CATEGORY_LABELS.get(code), f"{code} 缺少中文标签"
        assert CATEGORY_LABELS["safety"] == "安全与防范"
        assert CATEGORY_LABELS["common"] == "学生通用制度"

    def test_domain_labels_cover_categories(self) -> None:
        assert set(DOMAIN_LABELS) == set(ALL_CATEGORIES)

    def test_shared_and_routable_partition(self) -> None:
        assert set(ROUTABLE_DOMAINS) | set(SHARED_DOMAINS) == set(ALL_CATEGORIES)
        assert not (set(ROUTABLE_DOMAINS) & set(SHARED_DOMAINS))
        assert DOMAIN_SAFETY in ROUTABLE_DOMAINS
        assert DOMAIN_COMMON not in ROUTABLE_DOMAINS

    def test_router_literal_excludes_common(self) -> None:
        import typing

        allowed = set(typing.get_args(DomainName))
        assert DOMAIN_SAFETY in allowed
        assert DOMAIN_COMMON not in allowed


class TestAgentScopes:
    """三个智能体的检索范围（不新增智能体）。"""

    def test_agent_count_is_three(self) -> None:
        assert list(AGENT_PROFILES) == [AGENT_ACADEMIC, AGENT_STUDENT_AFFAIRS, AGENT_CAMPUS_LIFE]

    def test_scopes_match_the_planning_document(self) -> None:
        assert build_tool(AGENT_ACADEMIC).scope == ["academic", "notice", "common"]
        assert build_tool(AGENT_STUDENT_AFFAIRS).scope == ["student_affairs", "common"]
        assert build_tool(AGENT_CAMPUS_LIFE).scope == ["campus_life", "safety", "common"]

    def test_safety_belongs_only_to_campus_life(self) -> None:
        owners = [name for name, profile in AGENT_PROFILES.items() if DOMAIN_SAFETY in profile.scope]
        assert owners == [AGENT_CAMPUS_LIFE]

    def test_common_is_shared_by_all_three(self) -> None:
        owners = [name for name, profile in AGENT_PROFILES.items() if DOMAIN_COMMON in profile.scope]
        assert set(owners) == {AGENT_ACADEMIC, AGENT_STUDENT_AFFAIRS, AGENT_CAMPUS_LIFE}

    def test_common_is_retrievable_but_not_owned(self) -> None:
        """common 必须能被子智能体检索到，但不能被当成某个智能体的领域。"""
        for profile in AGENT_PROFILES.values():
            assert DOMAIN_COMMON in profile.scope
            assert DOMAIN_COMMON not in profile.domains

    def test_tool_filter_includes_shared_category(self) -> None:
        for agent in AGENT_PROFILES:
            tool = build_tool(agent)
            assert DOMAIN_COMMON in tool.scope

    def test_safety_domain_maps_to_campus_life(self) -> None:
        assert agent_for_domain(DOMAIN_SAFETY) == AGENT_CAMPUS_LIFE


class TestSafetyRouting:
    """安全类问题必须被路由到校园生活智能体。"""

    @pytest.mark.parametrize("question", [SAFETY_QUESTION, SAFETY_QUESTION_2])
    def test_safety_recognised_as_domain(self, question: str) -> None:
        understanding = understand_question(question, use_llm_rewrite=False)
        assert DOMAIN_SAFETY in understanding.domains

    @pytest.mark.parametrize("question", [SAFETY_QUESTION, SAFETY_QUESTION_2])
    def test_rule_routing_sends_safety_to_campus_life(self, question: str) -> None:
        understanding = understand_question(question, use_llm_rewrite=False)
        decision = plan_by_rules(understanding)
        assert decision.agents == [AGENT_CAMPUS_LIFE]
        assert DOMAIN_SAFETY in decision.domains
        assert decision.source == ROUTE_SOURCE_RULE

    def test_common_question_does_not_produce_common_domain(self) -> None:
        """通用制度类问题不得产出 `common` 领域（它不是路由目标）。"""
        understanding = understand_question(COMMON_QUESTION, use_llm_rewrite=False)
        assert DOMAIN_COMMON not in understanding.domains
        decision = plan_by_rules(understanding)
        for domain in decision.domains:
            assert domain in ROUTABLE_DOMAINS

    def test_safety_and_life_share_one_agent_so_not_cross_domain(self) -> None:
        """安全与后勤同属一个智能体，合起来仍应是单领域（不浪费协同开销）。"""
        question = "宿舍楼消防通道被自行车堵住，报修和消防规定分别怎么说？"
        understanding = understand_question(question, use_llm_rewrite=False)
        decision = plan_by_rules(understanding)
        assert decision.agents == [AGENT_CAMPUS_LIFE]
        assert decision.is_cross_domain is False


class TestProviderRoutingWithSafety:
    """Jev 开关两种状态下都必须能路由安全类问题（阶段 5.5 契约不变）。"""

    @staticmethod
    def _envelope(question: str):
        from app.services.privacy_filter import sanitize_query

        return sanitize_query(question).envelope

    @pytest.mark.parametrize("provider", ["rule", "llm", "jev", "hybrid"])
    def test_all_providers_handle_safety_question(self, provider: str) -> None:
        """四种路由提供者都必须返回可执行的决策。

        未配置模型 / 未启用 Jev 时提供者会自动降级到规则，这是既有设计，
        因此这里只断言「不抛异常 + 决策可执行 + 分派到已知智能体」。
        """
        understanding = understand_question(SAFETY_QUESTION, use_llm_rewrite=False)
        result = route_with_provider(understanding, self._envelope(SAFETY_QUESTION), provider=provider)
        agents = result.decision.agents

        assert agents, f"{provider} 必须给出至少一个智能体"
        for agent in agents:
            assert agent in AGENT_PROFILES
        assert DOMAIN_SAFETY in result.decision.domains or agents == [AGENT_CAMPUS_LIFE]

    def test_rule_provider_is_deterministic_and_offline(self) -> None:
        understanding = understand_question(SAFETY_QUESTION, use_llm_rewrite=False)
        envelope = self._envelope(SAFETY_QUESTION)
        first = route_with_provider(understanding, envelope, provider=PROVIDER_RULE)
        second = route_with_provider(understanding, envelope, provider=PROVIDER_RULE)
        assert first.decision.agents == second.decision.agents == [AGENT_CAMPUS_LIFE]

    def test_jev_provider_degrades_to_rule_when_disabled(self) -> None:
        """Jev 未启用（默认）时，jev 模式必须回退到本地规则且仍能路由安全类问题。"""
        understanding = understand_question(SAFETY_QUESTION, use_llm_rewrite=False)
        result = route_with_provider(understanding, self._envelope(SAFETY_QUESTION), provider="jev")
        assert result.decision.agents == [AGENT_CAMPUS_LIFE]


class TestFrontendCategoryOptions:
    """前端分类选项必须与后端保持一致（防止两端漂移）。"""

    def _read(self, relative: str) -> str:
        path = FRONTEND / relative
        if not path.is_file():  # pragma: no cover - 前端不在仓库时跳过
            pytest.skip(f"前端文件不存在：{relative}")
        return path.read_text(encoding="utf-8")

    def test_affairs_config_lists_all_categories(self) -> None:
        content = self._read("config/affairs.ts")
        keys = set(re.findall(r"key:\s*'([a-z_]+)'", content))
        assert keys == set(CATEGORY_CHOICES)

    def test_affairs_config_includes_safety_and_common(self) -> None:
        content = self._read("config/affairs.ts")
        assert "安全与防范" in content
        assert "学生通用制度" in content

    def test_admin_documents_view_lists_all_categories(self) -> None:
        content = self._read("views/admin/AdminDocumentsView.vue")
        # 只截取 CATEGORY_OPTIONS 块，避免把生效状态/索引状态选项一并匹配进来
        start = content.index("const CATEGORY_OPTIONS")
        block = content[start : content.index("]", start)]
        codes = set(re.findall(r"code:\s*'([a-z_]+)'", block))
        assert codes == set(CATEGORY_CHOICES)
