"""统一状态、状态图、预算与节点追踪测试。

分两部分：

1. **纯单元部分**：状态结构、节点记录、证据汇总、工具白名单、结果整合、
   预算计算与状态图拓扑。向量化与向量库被替换为假实现，但检索流程
   （过滤表达式 → 稠密/稀疏 → RRF → 证据判定）仍然真实执行。
2. **集成部分**（标记 integration/slow）：真实 Milvus + 真实 BGE-M3，
   验证「专业智能体只能访问对应分类」这一硬约束在真实过滤表达式下成立。
"""

from __future__ import annotations

import json
import threading
import time

import pytest

from app.agents.aggregator import (
    SECTION_FALLBACKS,
    DomainAnswer,
    ResultAggregator,
    fill_missing_sections,
    merge_hits,
    render_sections,
)
from app.agents.domain_agents import (
    AGENT_ACADEMIC,
    AGENT_CAMPUS_LIFE,
    AGENT_PROFILES,
    AGENT_STUDENT_AFFAIRS,
    DomainAgent,
    agent_for_domain,
    build_agents,
    build_tool,
    parse_agent_sections,
)
from app.agents.errors import AgentExecutionError
from app.agents.orchestrator import (
    AgentRuntime,
    CampusAgentGraph,
    RunLimits,
    build_initial_state,
    describe_graph,
)
from app.agents.state import (
    NODE_ACADEMIC,
    NODE_AGGREGATE,
    NODE_FINALIZE,
    NODE_GENERATE,
    NODE_LABELS,
    NODE_RETRIEVE,
    NODE_ROUTE,
    NODE_STUDENT_AFFAIRS,
    NODE_UNDERSTAND,
    NODE_VERIFY,
    AgentRunRecord,
    StatusEvent,
    collect_public_runs,
    initial_state,
    overall_evidence_status,
    state_summary,
)
from app.agents.tools import KnowledgeTool, ScopeViolationError
from app.models.qa import EvidenceStatus, RiskLevel
from app.services.llm_client import ChatResult, ChatUsage, LLMError
from app.services.prompts import (
    SECTION_CONCLUSION,
    SECTION_CONDITIONS,
    SECTION_MATERIALS,
    SECTION_RISKS,
    SECTION_STEPS,
    SECTION_TIME_PLACE,
)
from app.vector.store import VectorHit

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# 假模型：按提示词内容返回可预测的结果
# ---------------------------------------------------------------------------


class ScriptedLLM:
    """按调用类型返回预设内容的假模型。

    路由调用返回结构化 JSON；生成调用返回六小节文本；
    `fail_all=True` 时所有生成类调用失败，用于验证重试与降级。
    """

    def __init__(
        self,
        *,
        route_payload: str | None = None,
        answer_text: str = "",
        fail_all: bool = False,
    ) -> None:
        self.route_payload = route_payload
        self.answer_text = answer_text
        self.fail_all = fail_all
        self.calls: list[str] = []

    @property
    def is_configured(self) -> bool:
        return True

    @staticmethod
    def _is_router(messages) -> bool:  # type: ignore[no-untyped-def]
        return any("主控路由模块" in str(item.content) for item in messages)

    def chat(self, messages, **kwargs):  # type: ignore[no-untyped-def]
        is_router = self._is_router(messages)
        self.calls.append("router" if is_router else "generate")

        if not is_router and self.fail_all:
            raise LLMError("模型调用失败（测试注入）")

        content = (
            (self.route_payload or json.dumps(SIMPLE_ROUTE, ensure_ascii=False))
            if is_router
            else (self.answer_text or SIX_SECTIONS)
        )

        return ChatResult(
            content=content,
            model="fake",
            finish_reason="stop",
            usage=ChatUsage(prompt_tokens=100, completion_tokens=100),
            elapsed_ms=5,
        )


SIMPLE_ROUTE = {
    "domains": ["academic"],
    "primary_domain": "academic",
    "is_cross_domain": False,
    "complexity": "simple",
    "risk_level": "low",
    "plans": [{"agent": "academic", "sub_question": "重修报名需要哪些材料", "domains": ["academic"]}],
    "reason": "单一领域",
}

CROSS_ROUTE = {
    "domains": ["academic", "student_affairs"],
    "primary_domain": "academic",
    "is_cross_domain": True,
    "complexity": "complex",
    "risk_level": "low",
    "plans": [
        {"agent": "academic", "sub_question": "重修报名要求", "domains": ["academic"]},
        {"agent": "student_affairs", "sub_question": "奖学金申请条件", "domains": ["student_affairs"]},
    ],
    "reason": "跨领域",
}

SIX_SECTIONS = """### 结论
重修报名需要提交申请表与学生证复印件 [1]。

### 适用条件
应当为本校全日制本科学生 [1]。

### 办理步骤
网上申请、学院审核、教务处审批 [1]。

### 所需材料
《课程重修申请表》一份、本人学生证复印件一份 [1]。

### 办理时间与地点
每学期开学后两周内，教务处 [1]。

### 风险与注意事项
逾期不予受理 [1]。"""


def make_hit(chunk_id: int, category: str, *, score: float = 0.7, similarity: float = 0.75) -> VectorHit:
    return VectorHit(
        chunk_id=chunk_id,
        document_id=100 + chunk_id,
        score=score,
        dense_similarity=similarity,
        content="第三条 学生应当在每学期开学后两周内提交重修报名申请，逾期不予受理。",
        title="珠海科技学院课程重修管理办法",
        category=category,
        department="教务处",
        published_at=20260901,
        effective_status="effective",
        chunk_index=0,
        page_number=1,
        heading="第二章 报名条件与时间",
        version="v2026.09",
        source_url="https://www.example.edu.cn/1.html",
        channel="dense",
        rank=1,
    )


class FakeStore:
    """假向量库：让智能体检索返回固定命中，无需真实 Milvus 与 BGE-M3。"""

    def __init__(self, *, hits: list[VectorHit] | None = None) -> None:
        self._hits = hits if hits is not None else [make_hit(1, "academic")]
        self.searches: list[tuple[str, str]] = []

    def has_collection(self) -> bool:
        return True

    def search_dense(self, vector, *, top_k: int = 10, filter_expr: str = "") -> list[VectorHit]:  # type: ignore[no-untyped-def]
        self.searches.append(("dense", filter_expr))
        return list(self._hits[:top_k])

    def search_sparse(self, query: str, *, top_k: int = 10, filter_expr: str = "") -> list[VectorHit]:
        self.searches.append(("sparse", filter_expr))
        return list(self._hits[:top_k])


class FakeEncoder:
    """假向量编码器：不加载 BGE-M3，直接给出固定维度的零向量。"""

    dimension = 4

    def encode(self, texts, **kwargs):  # type: ignore[no-untyped-def]
        return [[0.0] * self.dimension for _ in texts]


@pytest.fixture
def fake_retrieval(monkeypatch):  # type: ignore[no-untyped-def]
    """把检索链路的向量化与向量库替换为假实现。

    只替换「模型推理」与「向量库 IO」两个外部依赖，
    过滤表达式构造、RRF 融合与证据判定仍然真实执行。
    """
    from app.services import retrieval_service

    store = FakeStore()
    monkeypatch.setattr(retrieval_service, "get_embedder", lambda: FakeEncoder())
    monkeypatch.setattr(retrieval_service, "MilvusStore", lambda *args, **kwargs: store)
    return store


# ---------------------------------------------------------------------------
# 一、统一状态与节点记录
# ---------------------------------------------------------------------------


class TestAgentState:
    def test_initial_state_has_all_required_keys(self) -> None:
        state = initial_state(question="重修怎么报名", user_id=7)
        for key in (
            "question",
            "domains",
            "route",
            "plans",
            "evidence",
            "evidence_status",
            "merged_hits",
            "answers",
            "answer_text",
            "verification",
            "step_count",
            "llm_calls",
            "agent_runs",
            "errors",
        ):
            assert key in state, f"状态缺少字段：{key}"

    def test_initial_state_is_independent_between_calls(self) -> None:
        """两个请求的状态不能共享可变对象，否则会互相污染。"""
        first = initial_state(question="问题一", user_id=1)
        second = initial_state(question="问题二", user_id=1)
        first["agent_runs"].append({"node": "x"})
        assert second["agent_runs"] == []

    def test_node_labels_cover_all_nodes(self) -> None:
        for node in describe_graph()["nodes"]:
            assert node in NODE_LABELS, f"节点 {node} 缺少中文标签"

    def test_node_names_do_not_collide_with_state_keys(self) -> None:
        """LangGraph 会把节点名当作状态键；同名会在 add_node 时直接报错。"""
        state_keys = set(initial_state(question="x", user_id=1).keys())
        for node in describe_graph()["nodes"]:
            assert node not in state_keys, f"节点名 {node} 与状态字段冲突"

    def test_agent_run_record_exposes_status_elapsed_and_documents(self) -> None:
        record = AgentRunRecord(
            node=NODE_STUDENT_AFFAIRS,
            agent=AGENT_STUDENT_AFFAIRS,
            status="succeeded",
            elapsed_ms=88,
            detail="证据判定 sufficient",
        )
        payload = record.to_dict()
        assert payload["label"] == "学生事务智能体"
        assert payload["status"] == "succeeded"
        assert payload["elapsed_ms"] == 88
        assert payload["document_count"] == 0
        assert "documents" in payload and "detail" in payload
        assert json.dumps(payload, ensure_ascii=False)

    def test_public_runs_are_sorted_by_step(self) -> None:
        state = initial_state(question="x", user_id=1)
        state["agent_runs"] = [
            {"node": NODE_VERIFY, "step": 4, "started_offset_ms": 400},
            {"node": NODE_UNDERSTAND, "step": 1, "started_offset_ms": 0},
            {"node": NODE_ROUTE, "step": 2, "started_offset_ms": 100},
        ]
        ordered = [item["node"] for item in collect_public_runs(state)]
        assert ordered == [NODE_UNDERSTAND, NODE_ROUTE, NODE_VERIFY]

    def test_status_event_contains_only_process_information(self) -> None:
        payload = StatusEvent(stage="正在检索教务资料", node=NODE_ACADEMIC, agent=AGENT_ACADEMIC).to_dict()
        assert payload["label"] == "教务智能体"
        serialized = json.dumps(payload, ensure_ascii=False)
        for forbidden in ("推理", "思考", "chain", "reasoning"):
            assert forbidden not in serialized

    def test_state_summary_has_no_chain_of_thought(self) -> None:
        summary = json.dumps(state_summary(initial_state(question="x", user_id=1)), ensure_ascii=False)
        assert "推理" not in summary and "思维链" not in summary


class TestEvidenceAggregation:
    def test_all_insufficient_yields_insufficient(self) -> None:
        state = initial_state(question="x", user_id=1)
        state["evidence_status"] = {AGENT_ACADEMIC: EvidenceStatus.INSUFFICIENT}
        status, note = overall_evidence_status(state)
        assert status == EvidenceStatus.INSUFFICIENT
        assert note

    def test_any_partial_yields_partial(self) -> None:
        state = initial_state(question="x", user_id=1)
        state["evidence_status"] = {
            AGENT_ACADEMIC: EvidenceStatus.SUFFICIENT,
            AGENT_CAMPUS_LIFE: EvidenceStatus.PARTIAL,
        }
        assert overall_evidence_status(state)[0] == EvidenceStatus.PARTIAL

    def test_all_sufficient_yields_sufficient(self) -> None:
        state = initial_state(question="x", user_id=1)
        state["evidence_status"] = {
            AGENT_ACADEMIC: EvidenceStatus.SUFFICIENT,
            AGENT_STUDENT_AFFAIRS: EvidenceStatus.SUFFICIENT,
        }
        assert overall_evidence_status(state)[0] == EvidenceStatus.SUFFICIENT

    def test_merge_hits_deduplicates_by_chunk_id(self) -> None:
        merged = merge_hits([[make_hit(1, "academic", score=0.3)], [make_hit(1, "academic", score=0.9)]])
        assert len(merged) == 1
        assert merged[0].score == 0.9

    def test_merge_hits_keeps_metadata_from_both_channels(self) -> None:
        """稀疏命中缺少 published_at，合并时必须原地补齐而不是整体替换。"""
        dense = make_hit(5, "academic")
        dense.published_at = 20260901
        sparse = make_hit(5, "academic")
        sparse.published_at = 0
        sparse.dense_similarity = None
        sparse.channel = "sparse"
        merged = merge_hits([[dense], [sparse]])
        assert merged[0].published_at == 20260901
        assert merged[0].dense_similarity == 0.75

    def test_merge_hits_ignores_invalid_chunk_id(self) -> None:
        assert merge_hits([[make_hit(0, "academic")]]) == []


# ---------------------------------------------------------------------------
# 二、智能体分类白名单（工具层强制）
# ---------------------------------------------------------------------------


class TestAgentScopeEnforcement:
    def test_each_agent_owns_its_domain(self) -> None:
        # 阶段 5.6：全部智能体都额外获得共享分类 common；
        # 校园生活智能体额外获得安全分类 safety（不新增智能体）。
        assert build_tool(AGENT_ACADEMIC).scope == ["academic", "notice", "common"]
        assert build_tool(AGENT_STUDENT_AFFAIRS).scope == ["student_affairs", "common"]
        assert build_tool(AGENT_CAMPUS_LIFE).scope == ["campus_life", "safety", "common"]

    def test_empty_scope_is_rejected(self) -> None:
        with pytest.raises(ScopeViolationError, match="拒绝检索"):
            KnowledgeTool(scope=[], scope_label="无", owner="测试智能体")

    def test_student_affairs_agent_cannot_read_academic(self) -> None:
        agent = DomainAgent(AGENT_STUDENT_AFFAIRS, client=ScriptedLLM())
        assert "academic" not in agent.scope
        assert "campus_life" not in agent.scope
        assert "safety" not in agent.scope

    def test_agent_describe_exposes_scope_for_audit(self) -> None:
        info = DomainAgent(AGENT_CAMPUS_LIFE, client=ScriptedLLM()).describe()
        assert info["scope"] == ["campus_life", "safety", "common"]
        assert info["scope_label"]
        assert info["status_message"] == "正在检索校园生活与安全资料"

    def test_build_agents_deduplicates_and_keeps_order(self) -> None:
        agents = build_agents([AGENT_CAMPUS_LIFE, AGENT_ACADEMIC, AGENT_CAMPUS_LIFE], client=ScriptedLLM())
        assert [item.agent for item in agents] == [AGENT_CAMPUS_LIFE, AGENT_ACADEMIC]

    def test_unknown_agent_is_rejected(self) -> None:
        with pytest.raises(KeyError):
            DomainAgent("finance_agent", client=ScriptedLLM())

    def test_domain_to_agent_mapping_is_total(self) -> None:
        assert agent_for_domain("notice") == AGENT_ACADEMIC
        assert agent_for_domain("unknown_domain") == AGENT_ACADEMIC
        # 阶段 5.6：safety 归入校园生活智能体，common 是共享分类（走兜底）
        assert agent_for_domain("safety") == AGENT_CAMPUS_LIFE

    def test_agent_profile_scope_matches_tool_scope(self) -> None:
        for name, profile in AGENT_PROFILES.items():
            assert build_tool(name).scope == list(profile.scope)

    def test_scope_is_not_shared_between_tool_instances(self) -> None:
        tool = build_tool(AGENT_ACADEMIC)
        tool.scope.append("student_affairs")
        assert build_tool(AGENT_ACADEMIC).scope == ["academic", "notice", "common"]


# ---------------------------------------------------------------------------
# 三、分节解析与结果整合
# ---------------------------------------------------------------------------


class TestSectionsAndAggregation:
    def test_parse_three_level_headings(self) -> None:
        sections = parse_agent_sections(SIX_SECTIONS)
        assert "申请表" in sections[SECTION_MATERIALS]
        assert "两周内" in sections[SECTION_TIME_PLACE]

    def test_parse_headings_without_hashes(self) -> None:
        sections = parse_agent_sections("结论\n可以申请。\n适用条件\n应当为困难学生。\n办理步骤\n提交申请。")
        assert sections[SECTION_CONCLUSION] == "可以申请。"
        assert sections[SECTION_CONDITIONS] == "应当为困难学生。"

    def test_parse_inline_heading_with_colon(self) -> None:
        sections = parse_agent_sections("结论：可以申请。\n所需材料：申请表一份。")
        assert sections[SECTION_CONCLUSION] == "可以申请。"
        assert sections[SECTION_MATERIALS] == "申请表一份。"

    def test_parse_unstructured_text_keeps_content(self) -> None:
        sections = parse_agent_sections("这是一段没有小节的说明。")
        assert sections[SECTION_CONCLUSION] == "这是一段没有小节的说明。"

    def test_fill_missing_sections_leaves_optional_sections_empty(self) -> None:
        filled = fill_missing_sections({SECTION_CONCLUSION: "可以申请。"})
        assert filled[SECTION_CONCLUSION] == "可以申请。"
        assert filled[SECTION_MATERIALS] == ""
        assert "所需材料" not in render_sections(filled)

    def test_sparse_answer_keeps_citations_without_empty_sections(self) -> None:
        answer = "### 结论\n学生可按规定申请 [1]。"
        result = ResultAggregator(client=ScriptedLLM()).aggregate(
            question="可以申请吗",
            answers=[DomainAnswer(agent=AGENT_ACADEMIC, text=answer, hits=[make_hit(1, "academic")])],
            evidence_status=EvidenceStatus.SUFFICIENT,
            risk_level=RiskLevel.LOW,
            domains=["academic"],
        )
        assert result.text == answer
        assert result.sections[SECTION_MATERIALS] == ""
        assert result.mode == "single" and result.llm_calls == 0

    def test_deterministic_merge_omits_irrelevant_sections(self) -> None:
        result = ResultAggregator(client=ScriptedLLM()).aggregate(
            question="两个领域分别怎么规定",
            answers=[
                DomainAnswer(
                    agent=AGENT_ACADEMIC, text="### 结论\n教务规定 [1]。", hits=[make_hit(1, "academic")]
                ),
                DomainAnswer(
                    agent=AGENT_STUDENT_AFFAIRS,
                    text="### 结论\n学生事务规定 [1]。",
                    hits=[make_hit(2, "student_affairs")],
                ),
            ],
            evidence_status=EvidenceStatus.SUFFICIENT,
            risk_level=RiskLevel.LOW,
            domains=["academic", "student_affairs"],
            use_llm=False,
        )
        assert result.text.count("### 结论") == 1
        assert "教务规定 [1]" in result.text and "学生事务规定 [2]" in result.text
        assert "### 所需材料" not in result.text

    def test_render_sections_keeps_fixed_order(self) -> None:
        text = render_sections(
            fill_missing_sections(
                {SECTION_RISKS: "注意时限。", SECTION_STEPS: "提交申请。", SECTION_CONCLUSION: "可以申请。"}
            )
        )
        positions = [text.index(name) for name in (SECTION_CONCLUSION, SECTION_STEPS, SECTION_RISKS)]
        assert positions == sorted(positions)

    def test_single_domain_aggregation_does_not_call_model(self) -> None:
        client = ScriptedLLM()
        result = ResultAggregator(client=client).aggregate(
            question="重修怎么报名",
            answers=[DomainAnswer(agent=AGENT_ACADEMIC, text=SIX_SECTIONS, hits=[make_hit(1, "academic")])],
            evidence_status=EvidenceStatus.SUFFICIENT,
            risk_level=RiskLevel.LOW,
            domains=["academic"],
        )
        assert result.mode == "single"
        assert result.llm_calls == 0
        assert client.calls == []
        assert "申请表" in result.sections[SECTION_MATERIALS]

    def test_cross_domain_aggregation_uses_model_when_available(self) -> None:
        client = ScriptedLLM(answer_text=SIX_SECTIONS)
        result = ResultAggregator(client=client).aggregate(
            question="重修会影响奖学金吗",
            answers=[
                DomainAnswer(agent=AGENT_ACADEMIC, text=SIX_SECTIONS, hits=[make_hit(1, "academic")]),
                DomainAnswer(
                    agent=AGENT_STUDENT_AFFAIRS,
                    text=SIX_SECTIONS,
                    hits=[make_hit(2, "student_affairs")],
                ),
            ],
            evidence_status=EvidenceStatus.SUFFICIENT,
            risk_level=RiskLevel.LOW,
            domains=["academic", "student_affairs"],
        )
        assert result.mode == "synthesis"
        assert result.llm_calls == 1
        assert len(result.hits) == 2, "跨领域证据必须按 chunk_id 去重合并"

    def test_synthesis_uses_same_citation_order_as_returned_hits(self) -> None:
        class CapturingLLM(ScriptedLLM):
            def chat(self, messages, **kwargs):  # type: ignore[no-untyped-def]
                self.prompt = messages[-1].content
                return super().chat(messages, **kwargs)

        academic = make_hit(1, "academic", score=0.9)
        extra_academic = make_hit(3, "academic", score=0.8)
        student = make_hit(2, "student_affairs", score=0.5)
        academic.title = "教务来源"
        extra_academic.title = "另一教务来源"
        student.title = "奖学金来源"
        client = CapturingLLM()
        result = ResultAggregator(client=client).aggregate(
            question="重修和奖学金分别如何规定？",
            answers=[
                DomainAnswer(agent=AGENT_ACADEMIC, text="### 结论\n教务事实 [1]。", hits=[academic, extra_academic]),
                DomainAnswer(agent=AGENT_STUDENT_AFFAIRS, text="### 结论\n奖学金事实 [1]。", hits=[student]),
            ],
            evidence_status=EvidenceStatus.SUFFICIENT,
            risk_level=RiskLevel.LOW,
            domains=["academic", "student_affairs"],
        )
        assert [hit.chunk_id for hit in result.hits] == [1, 2, 3]
        assert "奖学金事实 [2]" in client.prompt
        assert "[片段 1]\n文档标题：教务来源" in client.prompt
        assert "[片段 2]\n文档标题：奖学金来源" in client.prompt

    def test_cross_domain_aggregation_falls_back_without_model(self) -> None:
        result = ResultAggregator(client=ScriptedLLM(fail_all=True)).aggregate(
            question="重修会影响奖学金吗",
            answers=[
                DomainAnswer(agent=AGENT_ACADEMIC, text=SIX_SECTIONS, hits=[make_hit(1, "academic")]),
                DomainAnswer(
                    agent=AGENT_STUDENT_AFFAIRS,
                    text=SIX_SECTIONS,
                    hits=[make_hit(2, "student_affairs")],
                ),
            ],
            evidence_status=EvidenceStatus.SUFFICIENT,
            risk_level=RiskLevel.LOW,
            domains=["academic", "student_affairs"],
        )
        assert result.mode == "deterministic"
        assert result.degraded is True
        assert "教务智能体" in result.text and "学生事务智能体" in result.text

    def test_intentional_merge_renumbers_domain_local_citations(self) -> None:
        client = ScriptedLLM()
        result = ResultAggregator(client=client).aggregate(
            question="重修和奖学金分别需要什么材料？",
            answers=[
                DomainAnswer(
                    agent=AGENT_ACADEMIC, text=SIX_SECTIONS, hits=[make_hit(1, "academic", score=0.9)]
                ),
                DomainAnswer(
                    agent=AGENT_STUDENT_AFFAIRS,
                    text=SIX_SECTIONS,
                    hits=[make_hit(2, "student_affairs", score=0.8)],
                ),
            ],
            evidence_status=EvidenceStatus.SUFFICIENT,
            risk_level=RiskLevel.LOW,
            domains=["academic", "student_affairs"],
            use_llm=False,
        )
        assert result.mode == "deterministic" and not result.degraded
        assert client.calls == []
        assert "**教务智能体**\n重修报名需要提交申请表与学生证复印件 [1]" in result.text
        assert "**学生事务智能体**\n重修报名需要提交申请表与学生证复印件 [2]" in result.text

    def test_aggregation_without_answers_degrades_gracefully(self) -> None:
        result = ResultAggregator(client=ScriptedLLM()).aggregate(
            question="x",
            answers=[],
            evidence_status=EvidenceStatus.INSUFFICIENT,
            risk_level=RiskLevel.LOW,
            domains=[],
        )
        assert result.degraded is True
        assert SECTION_FALLBACKS[SECTION_CONCLUSION] in result.text


# ---------------------------------------------------------------------------
# 四、状态图拓扑与预算
# ---------------------------------------------------------------------------


class TestGraphTopology:
    def test_graph_contains_expected_nodes(self) -> None:
        nodes = set(CampusAgentGraph(AgentRuntime(client=ScriptedLLM())).graph.get_graph().nodes)
        for expected in (
            NODE_UNDERSTAND,
            NODE_ROUTE,
            NODE_RETRIEVE,
            NODE_ACADEMIC,
            NODE_STUDENT_AFFAIRS,
            NODE_AGGREGATE,
            NODE_GENERATE,
            NODE_VERIFY,
            NODE_FINALIZE,
        ):
            assert expected in nodes, f"状态图缺少节点 {expected}"

    def test_run_limits_read_from_settings(self) -> None:
        limits = RunLimits.from_settings()
        assert limits.max_steps >= 3
        assert limits.max_llm_calls >= 1
        assert limits.timeout_seconds >= 5
        assert limits.max_concurrency >= 1

    def test_budget_check_reports_steps_exhausted(self) -> None:
        runtime = AgentRuntime(client=ScriptedLLM(), limits=RunLimits(2, 8, 60, 1, 12000, 3))
        runtime.steps = 2
        assert "最大步数" in runtime.check_budget(node=NODE_GENERATE)
        assert runtime.stops

    def test_budget_check_reports_llm_calls_exhausted(self) -> None:
        runtime = AgentRuntime(client=ScriptedLLM(), limits=RunLimits(12, 2, 60, 1, 12000, 3))
        runtime.llm_calls = 2
        assert "模型调用次数" in runtime.check_budget(node=NODE_VERIFY)

    def test_budget_check_reports_timeout(self) -> None:
        runtime = AgentRuntime(client=ScriptedLLM(), limits=RunLimits(12, 8, 5, 1, 12000, 3))
        runtime.started_at -= 10
        assert "超时" in runtime.check_budget(node=NODE_VERIFY)

    def test_status_sink_receives_process_stages(self) -> None:
        received: list[dict] = []
        runtime = AgentRuntime(client=ScriptedLLM(), status_sink=received.append)
        runtime.emit("正在检索教务资料", NODE_ACADEMIC, agent=AGENT_ACADEMIC)
        assert received and received[0]["stage"] == "正在检索教务资料"
        assert received[0]["label"] == "教务智能体"

    def test_broken_status_sink_does_not_break_orchestration(self) -> None:
        def boom(_payload: dict) -> None:
            raise RuntimeError("回调异常（测试注入）")

        AgentRuntime(client=ScriptedLLM(), status_sink=boom).emit("正在识别问题", NODE_UNDERSTAND)

    def test_ensure_observable_rejects_agent_without_scope(self, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        from app.agents import orchestrator as module
        from app.agents.domain_agents import AgentProfile

        broken = AgentProfile(
            name="broken",
            label="空范围智能体",
            node="broken_agent",
            scope=[],
            scope_label="无",
            domains=[],
            status_message="正在处理",
            description="用于测试",
        )
        monkeypatch.setitem(module.AGENT_PROFILES, "broken", broken)
        with pytest.raises(AgentExecutionError, match="白名单"):
            AgentRuntime(client=ScriptedLLM()).ensure_observable()


# ---------------------------------------------------------------------------
# 五、真实状态图执行（假模型 + 假向量库）
# ---------------------------------------------------------------------------


class TestGraphExecution:
    """用假模型与假向量库驱动整张状态图，验证真实的图执行路径。"""

    @pytest.fixture(autouse=True)
    def fake_store_has_no_database_rows(self, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        # 本组只测图拓扑；假向量命中没有对应 MySQL 分块。
        # 生产中的数据库二次校验由 test_consistency_guards 单独覆盖。
        from app.services import retrieval_service

        monkeypatch.setattr(
            retrieval_service,
            "_filter_current_chunks",
            lambda hits, **_kwargs: hits,
        )

    @staticmethod
    def _state(question: str) -> dict:
        return build_initial_state(
            question=question,
            user_id=1,
            conversation_id=1,
            qa_record_id=1,
            use_llm_rewrite=False,
        )

    @staticmethod
    def _runtime(client: ScriptedLLM, store: FakeStore, limits: RunLimits | None = None) -> AgentRuntime:
        return AgentRuntime(client=client, store=store, limits=limits or RunLimits.from_settings())

    def test_fast_path_skips_aggregate_when_single_domain(self, fake_retrieval) -> None:  # type: ignore[no-untyped-def]
        """单领域问题不应经过结果整合节点（避免无意义的额外模型调用）。"""
        runtime = self._runtime(
            ScriptedLLM(route_payload=json.dumps(SIMPLE_ROUTE, ensure_ascii=False)), fake_retrieval
        )
        state = CampusAgentGraph(runtime).run(self._state("重修怎么报名？"))
        nodes = [item["node"] for item in state["agent_runs"]]
        assert NODE_AGGREGATE not in nodes
        assert state.get("fast_path") is True

    def test_adaptive_simple_question_uses_one_model_call(self, fake_retrieval) -> None:  # type: ignore[no-untyped-def]
        client = ScriptedLLM()
        runtime = AgentRuntime(
            client=client, store=fake_retrieval, route_provider="hybrid", adaptive_simple_rag=True
        )
        state = CampusAgentGraph(runtime).run(self._state("重修怎么报名？"))
        assert client.calls == ["generate"]
        assert state["route"]["local_fast_route"] is True
        assert state["route"]["source"] == "rule"
        assert state["merged_hits"] and state["verification"]

    def test_cross_domain_agents_execute_in_parallel(self, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        from app.services import retrieval_service

        store = FakeStore(hits=[make_hit(1, "academic"), make_hit(2, "student_affairs")])
        monkeypatch.setattr(retrieval_service, "get_embedder", lambda: FakeEncoder())
        monkeypatch.setattr(retrieval_service, "MilvusStore", lambda *a, **k: store)
        barrier = threading.Barrier(2, timeout=3)
        client = ScriptedLLM(route_payload=json.dumps(CROSS_ROUTE, ensure_ascii=False))
        runtime = AgentRuntime(
            client=client, store=store, route_provider="rule", limits=RunLimits(12, 8, 60, 0, 12000, 2)
        )
        graph = CampusAgentGraph(runtime)

        def synchronized_generate(_agent, **_kwargs):  # type: ignore[no-untyped-def]
            barrier.wait()
            time.sleep(0.04)
            return SIX_SECTIONS, 1

        monkeypatch.setattr(graph, "_generate_with_retry", synchronized_generate)
        state = graph.run(self._state("重修会影响国家励志奖学金吗？"))
        nodes = [item["node"] for item in state["agent_runs"]]
        assert NODE_ACADEMIC in nodes and NODE_STUDENT_AFFAIRS in nodes
        assert NODE_AGGREGATE in nodes
        agent_elapsed = sum(
            item["elapsed_ms"]
            for item in state["agent_runs"]
            if item["node"] in {NODE_ACADEMIC, NODE_STUDENT_AFFAIRS}
        )
        assert runtime.generation_ms < agent_elapsed, "重叠生成不能按两个分支累计计时"

    def test_parallel_limit_one_still_runs_both_agents(self, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        from app.services import retrieval_service

        store = FakeStore(hits=[make_hit(1, "academic"), make_hit(2, "student_affairs")])
        monkeypatch.setattr(retrieval_service, "get_embedder", lambda: FakeEncoder())
        monkeypatch.setattr(retrieval_service, "MilvusStore", lambda *a, **k: store)
        runtime = AgentRuntime(
            client=ScriptedLLM(),
            store=store,
            route_provider="rule",
            limits=RunLimits(12, 8, 60, 0, 12000, 1),
        )
        graph = CampusAgentGraph(runtime)
        active = 0
        peak = 0
        guard = threading.Lock()

        def measured_generate(_agent, **_kwargs):  # type: ignore[no-untyped-def]
            nonlocal active, peak
            with guard:
                active += 1
                peak = max(peak, active)
            time.sleep(0.03)
            with guard:
                active -= 1
            return SIX_SECTIONS, 1

        monkeypatch.setattr(graph, "_generate_with_retry", measured_generate)
        state = graph.run(self._state("重修会影响国家励志奖学金吗？"))
        nodes = [item["node"] for item in state["agent_runs"]]
        assert peak == 1
        assert NODE_ACADEMIC in nodes and NODE_STUDENT_AFFAIRS in nodes

    def test_independent_cross_domain_uses_synthesis(self, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        from app.services import retrieval_service

        store = FakeStore(hits=[make_hit(1, "academic"), make_hit(2, "student_affairs")])
        monkeypatch.setattr(retrieval_service, "get_embedder", lambda: FakeEncoder())
        monkeypatch.setattr(retrieval_service, "MilvusStore", lambda *a, **k: store)
        client = ScriptedLLM(route_payload=json.dumps(CROSS_ROUTE, ensure_ascii=False))
        state = CampusAgentGraph(AgentRuntime(client=client, store=store, route_provider="rule")).run(
            self._state("重修和奖学金分别需要哪些材料？")
        )
        aggregate = next(item for item in state["agent_runs"] if item["node"] == NODE_AGGREGATE)
        assert aggregate["llm_calls"] == 1
        assert "[1]" in state["answer_text"]

    def test_related_cross_domain_keeps_model_synthesis(self, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        from app.services import retrieval_service

        store = FakeStore(hits=[make_hit(1, "academic"), make_hit(2, "student_affairs")])
        monkeypatch.setattr(retrieval_service, "get_embedder", lambda: FakeEncoder())
        monkeypatch.setattr(retrieval_service, "MilvusStore", lambda *a, **k: store)
        client = ScriptedLLM()
        state = CampusAgentGraph(AgentRuntime(client=client, store=store, route_provider="rule")).run(
            self._state("重修会影响国家励志奖学金吗？")
        )
        aggregate = next(item for item in state["agent_runs"] if item["node"] == NODE_AGGREGATE)
        assert aggregate["llm_calls"] == 1

    def test_fast_path_still_retrieves_and_cites(self, fake_retrieval) -> None:  # type: ignore[no-untyped-def]
        """快速路径只省略协同，不省略检索：必须命中资料并产生引用。"""
        state = CampusAgentGraph(self._runtime(ScriptedLLM(), fake_retrieval)).run(
            self._state("重修怎么报名？")
        )
        assert state.get("merged_hits"), "快速路径必须完成检索"
        assert any(item["document_count"] > 0 for item in state["agent_runs"])
        assert "[1]" in state["answer_text"]

    def test_fast_path_generation_time_excludes_retrieval(self, fake_retrieval, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """单领域生成计时从模型调用开始，不能把先前的检索重复计入。"""
        original_search = fake_retrieval.search_dense

        def slow_search(*args, **kwargs):  # type: ignore[no-untyped-def]
            time.sleep(0.06)
            return original_search(*args, **kwargs)

        monkeypatch.setattr(fake_retrieval, "search_dense", slow_search)
        state = CampusAgentGraph(self._runtime(ScriptedLLM(), fake_retrieval)).run(
            self._state("重修怎么报名？")
        )
        generation_run = next(run for run in state["agent_runs"] if run["node"] == NODE_GENERATE)

        assert state["retrieval_ms"] >= 50
        assert state["generation_ms"] < state["retrieval_ms"]
        assert abs(state["generation_ms"] - generation_run["elapsed_ms"]) <= 1

    def test_cross_domain_reaches_aggregate_and_verify(self, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        from app.services import retrieval_service

        store = FakeStore(hits=[make_hit(1, "academic"), make_hit(2, "student_affairs", score=0.6)])
        monkeypatch.setattr(retrieval_service, "get_embedder", lambda: FakeEncoder())
        monkeypatch.setattr(retrieval_service, "MilvusStore", lambda *a, **k: store)

        runtime = self._runtime(ScriptedLLM(route_payload=json.dumps(CROSS_ROUTE, ensure_ascii=False)), store)
        state = CampusAgentGraph(runtime).run(self._state("重修会影响国家励志奖学金吗？"))
        nodes = [item["node"] for item in state["agent_runs"]]
        assert NODE_ACADEMIC in nodes and NODE_STUDENT_AFFAIRS in nodes
        assert NODE_AGGREGATE in nodes
        assert NODE_VERIFY in nodes
        assert state.get("verification")

    def test_cross_domain_without_evidence_refuses_without_calling_model(self, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """跨领域但检索为空时，不得调用生成模型，直接给固定答复。"""
        from app.services import retrieval_service

        empty_store = FakeStore(hits=[])
        monkeypatch.setattr(retrieval_service, "get_embedder", lambda: FakeEncoder())
        monkeypatch.setattr(retrieval_service, "MilvusStore", lambda *a, **k: empty_store)

        client = ScriptedLLM(route_payload=json.dumps(CROSS_ROUTE, ensure_ascii=False))
        state = CampusAgentGraph(self._runtime(client, empty_store)).run(
            self._state("重修会影响国家励志奖学金吗？")
        )
        assert state["answer_status"] == "refused"
        assert "无法确认" in state["answer_text"]
        assert "generate" not in client.calls, "证据不足时不应调用生成模型"

    def test_step_budget_stops_further_nodes(self, fake_retrieval) -> None:  # type: ignore[no-untyped-def]
        runtime = self._runtime(
            ScriptedLLM(route_payload=json.dumps(SIMPLE_ROUTE, ensure_ascii=False)),
            fake_retrieval,
            limits=RunLimits(3, 8, 60, 1, 12000, 3),
        )
        state = CampusAgentGraph(runtime).run(self._state("重修怎么报名？"))
        assert runtime.stops, "超出步数预算时必须记录受控终止原因"
        assert state.get("degraded") is True
        assert state.get("answer_text"), "受控终止也必须给出回答，而不是空响应"

    def test_llm_call_budget_never_exceeded(self, fake_retrieval) -> None:  # type: ignore[no-untyped-def]
        runtime = self._runtime(
            ScriptedLLM(route_payload=json.dumps(CROSS_ROUTE, ensure_ascii=False)),
            fake_retrieval,
            limits=RunLimits(12, 2, 60, 1, 12000, 3),
        )
        state = CampusAgentGraph(runtime).run(self._state("重修会影响国家励志奖学金吗？"))
        assert state["llm_calls"] <= 2, "模型调用次数不得超过预算"
        assert state.get("answer_text")

    def test_generation_failure_retries_then_degrades(self, fake_retrieval) -> None:  # type: ignore[no-untyped-def]
        client = ScriptedLLM(fail_all=True)
        runtime = self._runtime(client, fake_retrieval, limits=RunLimits(12, 8, 60, 2, 12000, 3))
        state = CampusAgentGraph(runtime).run(self._state("重修怎么报名？"))
        assert state["answer_text"], "生成失败也必须给出固定答复"
        assert state.get("degraded") is True
        assert state.get("errors")
        assert client.calls.count("generate") == 1, "客户端失败后不应由 Agent 层再次重发模型请求"

    def test_timeout_stops_run_and_keeps_answer(self, fake_retrieval) -> None:  # type: ignore[no-untyped-def]
        runtime = self._runtime(ScriptedLLM(), fake_retrieval, limits=RunLimits(12, 8, 5, 0, 12000, 3))
        runtime.started_at -= 30
        state = CampusAgentGraph(runtime).run(self._state("重修怎么报名？"))
        assert runtime.stops
        assert state.get("answer_text")

    def test_node_tracking_records_status_elapsed_and_documents(self, fake_retrieval) -> None:  # type: ignore[no-untyped-def]
        state = CampusAgentGraph(self._runtime(ScriptedLLM(), fake_retrieval)).run(
            self._state("重修怎么报名？")
        )
        runs = collect_public_runs(state)
        assert runs
        for item in runs:
            assert item["status"] in {"succeeded", "degraded", "skipped", "failed"}
            assert item["elapsed_ms"] >= 0
            assert item["label"]
            assert "documents" in item
        assert any(item["document_count"] > 0 for item in runs)

    def test_verification_result_is_recorded(self, fake_retrieval) -> None:  # type: ignore[no-untyped-def]
        state = CampusAgentGraph(self._runtime(ScriptedLLM(), fake_retrieval)).run(
            self._state("重修怎么报名？")
        )
        verification = state.get("verification") or {}
        assert "passed" in verification
        assert "issues" in verification
        verify_run = [item for item in state["agent_runs"] if item["node"] == NODE_VERIFY]
        assert verify_run and "核验" in verify_run[0]["detail"]

    def test_no_chain_of_thought_in_state_output(self, fake_retrieval) -> None:  # type: ignore[no-untyped-def]
        state = CampusAgentGraph(self._runtime(ScriptedLLM(), fake_retrieval)).run(
            self._state("重修怎么报名？")
        )
        serialized = json.dumps(collect_public_runs(state), ensure_ascii=False)
        for forbidden in ("推理过程", "思考步骤", "思维链", "reasoning_content"):
            assert forbidden not in serialized

    def test_status_events_reach_sink_in_node_order(self, fake_retrieval) -> None:  # type: ignore[no-untyped-def]
        received: list[dict] = []
        runtime = self._runtime(ScriptedLLM(), fake_retrieval)
        runtime.status_sink = received.append
        CampusAgentGraph(runtime).run(self._state("重修怎么报名？"))
        stages = [item["stage"] for item in received]
        assert "正在识别问题" in stages
        assert any("检索" in item for item in stages)
        assert "正在生成回答" in stages


# ---------------------------------------------------------------------------
# 六、真实 Milvus + BGE-M3：分类白名单硬约束
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.slow
class TestRealScopeEnforcement:
    """真实向量库下验证过滤表达式确实按分类收窄。"""

    @pytest.fixture
    def scoped_corpus(self, db_session, admin_auth, vector_env):  # type: ignore[no-untyped-def]
        from tests.test_agent_scope_corpus import build_scoped_corpus

        return build_scoped_corpus(db_session, vector_env)

    def test_academic_agent_never_returns_other_categories(self, scoped_corpus) -> None:
        from app.services.query_understanding import understand_question

        agent = DomainAgent(AGENT_ACADEMIC, client=ScriptedLLM(), store=scoped_corpus["store"])
        understanding = understand_question("奖学金申请条件是什么", use_llm_rewrite=False)
        result = agent.retrieve("奖学金申请条件是什么", understanding=understanding, top_k=20)
        assert result.hits, "应能在自身授权范围内检索到内容"
        assert {hit.category for hit in result.hits} <= {"academic", "notice"}
        assert "category in" in result.filter_expr

    def test_student_affairs_agent_only_returns_own_category(self, scoped_corpus) -> None:
        from app.services.query_understanding import understand_question

        agent = DomainAgent(AGENT_STUDENT_AFFAIRS, client=ScriptedLLM(), store=scoped_corpus["store"])
        understanding = understand_question("重修报名时间", use_llm_rewrite=False)
        result = agent.retrieve("重修报名时间", understanding=understanding, top_k=20)
        assert all(hit.category == "student_affairs" for hit in result.hits)

    def test_base_filters_cannot_widen_agent_scope(self, scoped_corpus) -> None:
        from app.services.query_understanding import understand_question
        from app.services.retrieval_service import RetrievalFilters

        agent = DomainAgent(AGENT_CAMPUS_LIFE, client=ScriptedLLM(), store=scoped_corpus["store"])
        understanding = understand_question("重修报名时间", use_llm_rewrite=False)
        # 调用方故意传入 academic 类别，工具必须忽略它
        result = agent.retrieve(
            "重修报名时间",
            understanding=understanding,
            base_filters=RetrievalFilters(categories=["academic"]),
            top_k=20,
        )
        assert all(hit.category == "campus_life" for hit in result.hits)
        assert "academic" not in result.filter_expr

    def test_scope_filter_only_allows_effective_documents(self, scoped_corpus) -> None:
        """停用资料即使在授权分类内也不得被检索到（过滤表达式必须限制生效状态）。"""
        from app.services.query_understanding import understand_question

        agent = DomainAgent(AGENT_ACADEMIC, client=ScriptedLLM(), store=scoped_corpus["store"])
        understanding = understand_question("重修报名时间", use_llm_rewrite=False)
        result = agent.retrieve("重修报名时间", understanding=understanding, top_k=20)
        assert "effective" in result.filter_expr
