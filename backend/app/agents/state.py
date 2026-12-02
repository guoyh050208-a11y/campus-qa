"""统一 AgentState：多智能体协同的共享状态与节点记录。

设计要点
========

1. **统一状态**：所有节点读写同一个 `AgentState`。状态只承载「业务事实」——
   问题、路由决策、各领域检索到的证据、生成结果、核验结论、资源用量，
   不承载任何模型隐藏推理内容（思维链）。

2. **不暴露思维链**：状态中不存在存放模型思考过程的字段。
   `AgentRunRecord` 只记录「做了什么、用了多久、命中哪些资料、核验结论是什么」，
   即过程元数据，而非推理文本。序列化到接口与数据库前会经过 `to_public_dict()`。

3. **并行安全**：会被多个智能体在同一超步内写入的字段（`answers` / `evidence` /
   证据判定 / 节点记录等）都显式声明了归并函数，避免 LangGraph 默认的「后写覆盖」
   把其它领域的成果丢掉。

4. **可在无数据库环境下构造**：本模块只依赖数据类与 typing，便于单元测试。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Annotated, Any, TypedDict

from app.models.qa import EvidenceStatus, RiskLevel
from app.services.query_understanding import (
    DOMAIN_ACADEMIC,
    DOMAIN_CAMPUS_LIFE,
    DOMAIN_NOTICE,
    DOMAIN_STUDENT_AFFAIRS,
)
from app.vector.store import VectorHit

# =============================================================================
# 节点标识
# =============================================================================

# 注意：节点名不能与状态字段同名。
# LangGraph 的 StateGraph 会把节点名注册为内部状态键，若节点名恰好等于
# AgentState 的字段名（例如 "route"、"verify"、"sections"），
# add_node 会直接抛 ValueError("... is already being used as a state key")。
# 因此路由节点命名为 "plan_route"、核验节点命名为 "verify_answer"。
NODE_UNDERSTAND = "understand"
NODE_ROUTE = "plan_route"
NODE_RETRIEVE = "retrieve"
NODE_ACADEMIC = "academic_agent"
NODE_STUDENT_AFFAIRS = "student_affairs_agent"
NODE_CAMPUS_LIFE = "campus_life_agent"
NODE_AGGREGATE = "aggregate"
NODE_GENERATE = "generate"
NODE_VERIFY = "verify_answer"
NODE_FINALIZE = "finalize"
NODE_SKIP_RETRIEVAL = "skip_retrieval"

NODE_LABELS: dict[str, str] = {
    NODE_UNDERSTAND: "问题理解",
    NODE_ROUTE: "任务路由",
    NODE_RETRIEVE: "资料检索",
    NODE_ACADEMIC: "教务智能体",
    NODE_STUDENT_AFFAIRS: "学生事务智能体",
    NODE_CAMPUS_LIFE: "校园生活智能体",
    NODE_AGGREGATE: "结果整合",
    NODE_GENERATE: "回答生成",
    NODE_VERIFY: "答案核验",
    NODE_SKIP_RETRIEVAL: "证据不足检查",
    NODE_FINALIZE: "结果落库",
}

# 领域 → 专业智能体节点名
DOMAIN_NODE_MAP: dict[str, str] = {
    DOMAIN_ACADEMIC: NODE_ACADEMIC,
    DOMAIN_STUDENT_AFFAIRS: NODE_STUDENT_AFFAIRS,
    DOMAIN_CAMPUS_LIFE: NODE_CAMPUS_LIFE,
    DOMAIN_NOTICE: NODE_ACADEMIC,
}

# =============================================================================
# 面向学生的过程状态文案（只描述「系统正在做什么」）
# =============================================================================

STATUS_UNDERSTANDING = "正在识别问题"
STATUS_ROUTING = "正在分派任务"
STATUS_VERIFYING = "正在核对答案依据"
STATUS_AGGREGATING = "正在整合各部门答复"
STATUS_DONE = "回答完成"


def agent_status_message(node: str) -> str:
    """节点的默认过程状态文案。"""
    return {
        NODE_ACADEMIC: "正在检索教务资料",
        NODE_STUDENT_AFFAIRS: "正在检索学生事务资料",
        NODE_CAMPUS_LIFE: "正在检索校园生活资料",
        NODE_RETRIEVE: "正在检索校园资料",
        NODE_GENERATE: "正在生成回答",
        NODE_AGGREGATE: STATUS_AGGREGATING,
        NODE_VERIFY: STATUS_VERIFYING,
        NODE_ROUTE: STATUS_ROUTING,
        NODE_UNDERSTAND: STATUS_UNDERSTANDING,
    }.get(node, "正在处理")


# =============================================================================
# 节点记录
# =============================================================================


@dataclass
class RetrievedDocRef:
    """节点命中的一条知识片段（对外只暴露可追溯的元数据与摘录）。"""

    chunk_id: int
    document_id: int
    title: str
    category: str
    department: str
    heading: str
    page_number: int
    published_at: int
    score: float
    excerpt: str
    source_url: str = ""

    @classmethod
    def from_hit(cls, hit: VectorHit) -> RetrievedDocRef:
        return cls(
            chunk_id=hit.chunk_id,
            document_id=hit.document_id,
            title=hit.title or "",
            category=hit.category or "",
            department=hit.department or "",
            heading=hit.heading or "",
            page_number=hit.page_number or 0,
            published_at=hit.published_at or 0,
            score=round(float(hit.score or 0.0), 6),
            excerpt=(hit.content or "")[:200],
            source_url=hit.source_url or "",
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "chunk_id": self.chunk_id,
            "document_id": self.document_id,
            "title": self.title,
            "category": self.category,
            "department": self.department,
            "heading": self.heading,
            "page_number": self.page_number,
            "published_at": self.published_at,
            "score": self.score,
            "excerpt": self.excerpt,
            "source_url": self.source_url,
        }


@dataclass
class AgentRunRecord:
    """一个节点的执行记录。

    字段刻意保持「可对外展示」：状态、耗时、检索到的文档、核验结论。
    不包含提示词全文、模型原始输出与任何推理过程。
    """

    node: str
    agent: str
    status: str  # succeeded / degraded / skipped / failed
    elapsed_ms: int = 0
    documents: list[RetrievedDocRef] = field(default_factory=list)
    detail: str = ""
    llm_calls: int = 0
    step: int = 0
    started_offset_ms: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "node": self.node,
            "agent": self.agent,
            "label": NODE_LABELS.get(self.node, self.node),
            "status": self.status,
            "elapsed_ms": self.elapsed_ms,
            "document_count": len(self.documents),
            "documents": [item.to_dict() for item in self.documents],
            "detail": self.detail,
            "llm_calls": self.llm_calls,
            "step": self.step,
            "started_offset_ms": self.started_offset_ms,
        }


@dataclass
class StatusEvent:
    """前端过程状态事件（只含「正在做什么」）。"""

    stage: str
    node: str
    agent: str = ""
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage": self.stage,
            "node": self.node,
            "label": NODE_LABELS.get(self.node, self.node),
            "agent": self.agent,
            "detail": self.detail,
        }


# =============================================================================
# 路由决策
# =============================================================================

# 复杂度：simple 走快速路径，complex 走完整协同
COMPLEXITY_SIMPLE = "simple"
COMPLEXITY_COMPLEX = "complex"

# 路由来源
ROUTE_SOURCE_RULE = "rule"
ROUTE_SOURCE_LLM = "llm"
ROUTE_SOURCE_FALLBACK = "fallback"
# 阶段 5.5：外部类型安全判定服务（Jev）与混合链路
ROUTE_SOURCE_JEV = "jev"
ROUTE_SOURCE_HYBRID = "hybrid"


@dataclass
class RoutePlan:
    """领域智能体的检索批次（一个智能体可能带一条子问题）。"""

    agent: str
    sub_question: str
    domains: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {"agent": self.agent, "sub_question": self.sub_question, "domains": self.domains}


@dataclass
class RouteDecision:
    """主控路由决策。"""

    domains: list[str] = field(default_factory=list)
    primary_domain: str | None = None
    is_cross_domain: bool = False
    complexity: str = COMPLEXITY_SIMPLE
    risk_level: str = RiskLevel.LOW
    plans: list[RoutePlan] = field(default_factory=list)
    source: str = ROUTE_SOURCE_RULE
    confidence: float = 0.0
    reason: str = ""
    fallback_used: bool = False
    elapsed_ms: int = 0

    @property
    def agents(self) -> list[str]:
        return [item.agent for item in self.plans]

    def to_dict(self) -> dict[str, Any]:
        return {
            "domains": self.domains,
            "primary_domain": self.primary_domain,
            "is_cross_domain": self.is_cross_domain,
            "complexity": self.complexity,
            "risk_level": self.risk_level,
            "agents": self.agents,
            "plans": [item.to_dict() for item in self.plans],
            "source": self.source,
            "confidence": self.confidence,
            "reason": self.reason,
            "fallback_used": self.fallback_used,
            "elapsed_ms": self.elapsed_ms,
        }


@dataclass
class RouteResult:
    """路由结果及其来源。

    位置说明（阶段 5.5）：原先定义在 `app.agents.router`，
    为了让「路由提供者」基类在不引入循环导入的前提下复用本模型
    （base → router 会与 router → 各提供者构成环），
    将其上移到本模块。`app.agents.router` 仍然重导出该名字，
    因此既有导入路径 `from app.agents.router import RouteResult` 保持可用。
    """

    decision: RouteDecision
    fallback_used: bool = False
    source: str = ROUTE_SOURCE_RULE
    degraded: bool = False
    degraded_reason: str = ""


# =============================================================================
# 核验结论
# =============================================================================

# 核验问题类型
CHECK_COVERAGE = "evidence_coverage"
CHECK_FRESHNESS = "freshness"
CHECK_CONDITION = "condition_omission"
CHECK_UNSUPPORTED = "unsupported_claim"

CHECK_LABELS: dict[str, str] = {
    CHECK_COVERAGE: "证据覆盖",
    CHECK_FRESHNESS: "时效性",
    CHECK_CONDITION: "条件遗漏",
    CHECK_UNSUPPORTED: "无依据断言",
}

SEVERITY_WARNING = "warning"
SEVERITY_ERROR = "error"


@dataclass
class VerificationIssue:
    """一条核验发现。描述「问题是什么」，不描述模型的推理过程。"""

    check: str
    severity: str
    message: str
    evidence_indexes: list[int] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "check": self.check,
            "check_label": CHECK_LABELS.get(self.check, self.check),
            "severity": self.severity,
            "message": self.message,
            "evidence_indexes": self.evidence_indexes,
        }


@dataclass
class VerificationReport:
    """答案核验结论汇总。"""

    passed: bool = True
    issues: list[VerificationIssue] = field(default_factory=list)
    cited_count: int = 0
    citation_count: int = 0
    newest_published_at: int = 0
    method: str = "rule"  # rule / rule+llm
    elapsed_ms: int = 0
    note: str = ""

    def add(
        self,
        check: str,
        message: str,
        *,
        severity: str = SEVERITY_WARNING,
        evidence_indexes: list[int] | None = None,
    ) -> None:
        self.issues.append(
            VerificationIssue(
                check=check,
                severity=severity,
                message=message,
                evidence_indexes=list(evidence_indexes or []),
            )
        )

    @property
    def has_error(self) -> bool:
        return any(item.severity == SEVERITY_ERROR for item in self.issues)

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "method": self.method,
            "issues": [item.to_dict() for item in self.issues],
            "issue_count": len(self.issues),
            "cited_count": self.cited_count,
            "citation_count": self.citation_count,
            "newest_published_at": self.newest_published_at,
            "elapsed_ms": self.elapsed_ms,
            "note": self.note,
        }


# =============================================================================
# 状态归并函数（reducer）
# =============================================================================

# 重要：LangGraph 会把**同一个超步（superstep）内并行执行**的节点返回值归并到状态。
# 默认策略是「后写覆盖」，这对多智能体是致命的：
# 教务、学生事务、校园生活三个节点几乎同时返回 `{"answers": {...}}`，
# 覆盖后整合环节只会看到一个领域（实测导致跨领域回答只引用单领域资料、
# 「结果整合」节点误记为「整合 1 个领域」）。
# 因此凡是被多个智能体同时写入的字典/列表字段，都必须显式声明归并函数。


def merge_dicts(left: dict | None, right: dict | None) -> dict:
    """合并两个字典（右值优先）。

    用于 `answers` / `evidence` / `evidence_status` / `evidence_notes`：
    键是智能体名，正常不会冲突；即使冲突也只覆盖同名键，不会丢掉整个字典。
    """
    merged = dict(left or {})
    merged.update(right or {})
    return merged


def merge_lists(left: list | None, right: list | None) -> list:
    """按顺序拼接两个列表并去重（保持首次出现的顺序）。

    用于 `errors` / `degraded_reasons` / `status_events` 这类追加语义的字段。
    去重是必要的：同一个受控终止原因可能被多个节点同时写入。
    """
    merged: list = []
    seen: set = set()
    for item in [*(left or []), *(right or [])]:
        key = item if isinstance(item, str | int | float | bool | type(None)) else repr(item)
        if key in seen:
            continue
        seen.add(key)
        merged.append(item)
    return merged


def merge_runs(left: list | None, right: list | None) -> list:
    """合并节点记录：按 (node, agent, step, detail 前缀) 去重后追加。

    并行执行时同一节点可能写入多条记录（例如领域智能体的检索与生成各一条），
    这里只做去重与拼接，排序交给 `collect_public_runs()`。
    """
    merged: list = []
    seen: set = set()
    for item in [*(left or []), *(right or [])]:
        key = (
            str(item.get("node")),
            str(item.get("agent")),
            int(item.get("step") or 0),
            str(item.get("detail"))[:40],
        )
        if key in seen:
            continue
        seen.add(key)
        merged.append(item)
    return merged


# =============================================================================
# 统一状态
# =============================================================================


class AgentState(TypedDict, total=False):
    """多智能体协同的统一状态。

    所有节点函数签名统一为 `(state) -> dict`，返回值是**状态增量**。
    `total=False` 使节点可以只返回自己更新的字段。

    并行写入的字段必须带 reducer，见上方归并函数说明。
    """

    # ---- 输入 ----
    request_id: str
    user_id: int
    conversation_id: int
    qa_record_id: int
    question: str
    normalized_query: str
    history: list[tuple[str, str]]
    top_k: int | None
    use_llm_rewrite: bool
    # 调用方显式指定的检索过滤条件（智能体的分类白名单在其基础上收窄，不覆盖）
    base_filters: dict[str, Any]

    # ---- 问题理解 ----
    domains: list[str]
    primary_domain: str | None
    risk_level: str
    rewrite_queries: list[str]
    matched_keywords: list[str]

    # ---- 路由 ----
    route: dict[str, Any]
    plans: list[dict[str, Any]]

    # ---- 证据（并行写入 → 必须归并）----
    # agent → 该智能体本轮的知识片段
    evidence: Annotated[dict[str, list[VectorHit]], merge_dicts]
    # agent → 该智能体的证据充分性（sufficient/partial/insufficient）
    evidence_status: Annotated[dict[str, str], merge_dicts]
    # agent → 该智能体的证据说明
    evidence_notes: Annotated[dict[str, str], merge_dicts]
    # 合并去重后的最终证据（按 RRF 分排序，智能体节点按追加顺序合并）
    merged_hits: list[VectorHit]

    # ---- 生成（并行写入 → 必须归并）----
    # agent → 该智能体生成的局部回答（跨领域时是「分部门答复」）
    answers: Annotated[dict[str, str], merge_dicts]
    answer_text: str
    answer_status: str
    sections: dict[str, str]

    # ---- 核验 ----
    verification: dict[str, Any]

    # ---- 资源用量 ----
    step_count: int
    llm_calls: int
    retrieval_ms: int
    generation_ms: int
    verify_ms: int
    elapsed_ms: int
    fast_path: bool
    degraded: bool
    degraded_reasons: Annotated[list[str], merge_lists]

    # ---- 观测（追加语义）----
    agent_runs: Annotated[list[dict[str, Any]], merge_runs]
    status_events: Annotated[list[dict[str, Any]], merge_lists]
    errors: Annotated[list[str], merge_lists]


def initial_state(
    *,
    question: str,
    user_id: int,
    conversation_id: int = 0,
    qa_record_id: int = 0,
    request_id: str = "",
    history: list[tuple[str, str]] | None = None,
    base_filters: dict[str, Any] | None = None,
    top_k: int | None = None,
    use_llm_rewrite: bool = True,
) -> AgentState:
    """构造初始状态。所有后续节点都从这里派生。"""
    return AgentState(
        request_id=request_id,
        user_id=user_id,
        conversation_id=conversation_id,
        qa_record_id=qa_record_id,
        question=question,
        normalized_query="",
        history=list(history or []),
        top_k=top_k,
        use_llm_rewrite=use_llm_rewrite,
        base_filters=dict(base_filters or {}),
        domains=[],
        primary_domain=None,
        risk_level=RiskLevel.LOW,
        rewrite_queries=[],
        matched_keywords=[],
        route={},
        plans=[],
        evidence={},
        evidence_status={},
        evidence_notes={},
        merged_hits=[],
        answers={},
        answer_text="",
        answer_status="",
        sections={},
        verification={},
        step_count=0,
        llm_calls=0,
        retrieval_ms=0,
        generation_ms=0,
        verify_ms=0,
        elapsed_ms=0,
        fast_path=True,
        degraded=False,
        degraded_reasons=[],
        agent_runs=[],
        status_events=[],
        errors=[],
    )


def state_summary(state: AgentState) -> dict[str, Any]:
    """状态摘要，用于日志与调试验证（不含任何模型推理内容）。"""
    return {
        "domains": state.get("domains", []),
        "agents": state.get("route", {}).get("agents", []),
        "fast_path": state.get("fast_path", True),
        "step_count": state.get("step_count", 0),
        "llm_calls": state.get("llm_calls", 0),
        "evidence_agents": sorted(state.get("evidence", {}).keys()),
        "evidence_status": state.get("evidence_status", {}),
        "answer_status": state.get("answer_status", ""),
        "verify_passed": state.get("verification", {}).get("passed"),
        "degraded": state.get("degraded", False),
        "elapsed_ms": state.get("elapsed_ms", 0),
    }


def collect_public_runs(state: AgentState) -> list[dict[str, Any]]:
    """取出可对外展示的节点记录（已按 step 排序）。"""
    runs = list(state.get("agent_runs", []))
    runs.sort(key=lambda item: (item.get("step", 0), item.get("started_offset_ms", 0)))
    return runs


def overall_evidence_status(state: AgentState) -> tuple[str, str]:
    """汇总各智能体的证据充分性。

    规则：
    - 全部 insufficient 或没有任何证据 → insufficient；
    - 存在 insufficient 或存在 partial → partial；
    - 其余 → sufficient。
    """
    statuses = [value for value in state.get("evidence_status", {}).values() if value]
    if not statuses or all(item == EvidenceStatus.INSUFFICIENT for item in statuses):
        return EvidenceStatus.INSUFFICIENT, "未在已生效的校园资料中检索到与问题相关的内容"

    notes = [state.get("evidence_notes", {}).get(key, "") for key in state.get("evidence_status", {})]
    note = next((item for item in notes if item), "")

    if any(item == EvidenceStatus.INSUFFICIENT for item in statuses) or any(
        item == EvidenceStatus.PARTIAL for item in statuses
    ):
        if not note:
            note = "部分领域未检索到充分资料，回答只覆盖有依据的部分"
        return EvidenceStatus.PARTIAL, note

    return EvidenceStatus.SUFFICIENT, ""
