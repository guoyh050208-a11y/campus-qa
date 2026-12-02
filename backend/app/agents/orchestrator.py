"""LangGraph 多智能体编排器：状态图、预算控制、超时与节点追踪。

状态图（节点与条件边）
----------------------

    understand ─► plan_route ─┬─► retrieve ─┬─► academic_agent      ─┐
                              │             ├─► student_affairs_agent├─► aggregate
                              │             └─► campus_life_agent    ─┘      │
                              │                     （跨领域协同）            │
                              │             └─► skip_retrieval ─────────────┤
                              │                 （检索后证据全无，不调模型）  │
                              │                                             ▼
                              └─► generate ─────────────────────────► verify_answer ─► finalize
                                  （单领域快速路径，不启动多智能体协同）

节点名说明：`plan_route` 与 `verify_answer` 刻意不与状态字段同名，
因为 LangGraph 会把节点名注册为内部状态键，同名会在 add_node 时直接报错。

设计要点
--------

1. **统一状态**：所有节点读写同一个 `AgentState`（见 `app.agents.state`）；
2. **预算硬约束**：最大步数、最大模型调用次数、整体超时、单节点重试次数；
   任何一项触顶都**受控终止**——已有成果保留，剩余节点标记为 skipped，
   回答仍然产出，只是标注为「部分协同」；
3. **节点追踪**：每个节点写一条 `AgentRunRecord`（状态、耗时、命中的文档、核验结论），
   不记录任何模型隐藏推理内容；
4. **无数据库依赖的节点**：数据库读取（历史对话）通过注入的回调完成，
   因此本模块可以脱离数据库做单元测试。
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from langgraph.graph import END, StateGraph

from app.agents.aggregator import DomainAnswer, ResultAggregator, merge_hits
from app.agents.domain_agents import (
    AGENT_PROFILES,
    DomainAgent,
    build_agents,
    parse_agent_sections,
)
from app.agents.errors import AgentExecutionError, BudgetExceededError, OrchestrationTimeoutError
from app.agents.route_providers import RouteProvider, route_with_provider
from app.agents.router import is_clear_single_domain, should_use_fast_path
from app.agents.state import (
    NODE_AGGREGATE,
    NODE_FINALIZE,
    NODE_GENERATE,
    NODE_LABELS,
    NODE_RETRIEVE,
    NODE_ROUTE,
    NODE_SKIP_RETRIEVAL,
    NODE_UNDERSTAND,
    NODE_VERIFY,
    ROUTE_SOURCE_HYBRID,
    ROUTE_SOURCE_LLM,
    STATUS_DONE,
    AgentRunRecord,
    AgentState,
    RetrievedDocRef,
    RouteDecision,
    StatusEvent,
    collect_public_runs,
    initial_state,
    overall_evidence_status,
    state_summary,
)
from app.agents.verifier import VerifyInput, verify
from app.core.config import settings
from app.core.logging import get_logger, log_extra
from app.models.qa import AnswerStatus, EvidenceStatus, RiskLevel
from app.schemas.privacy import RoutingEnvelope
from app.services.indexing_service import collect_retrievable_filter
from app.services.llm_client import LLMClient, LLMError
from app.services.prompts import (
    INSUFFICIENT_ANSWER,
    build_insufficient_messages,
    hits_to_evidence,
)
from app.services.qa_trace import TraceJournal, jev_observer, public_source_url, public_summary
from app.services.query_understanding import (
    DOMAIN_LABELS,
    QueryUnderstanding,
    understand_question,
)
from app.services.retrieval_service import RetrievalFilters
from app.vector.store import MilvusStore

logger = get_logger(__name__)

# 路由兜底说明（用于前端与落库展示）
_ROUTE_FALLBACK_NOTE = "路由未获得可靠领域判断，已由通用智能体按全库生效资料处理"


# =============================================================================
# 预算
# =============================================================================


@dataclass(frozen=True)
class RunLimits:
    """单次问答的硬预算。"""

    max_steps: int
    max_llm_calls: int
    timeout_seconds: int
    max_retries: int
    max_input_chars: int
    max_concurrency: int

    @classmethod
    def from_settings(cls) -> RunLimits:
        return cls(
            max_steps=max(3, settings.agent_max_steps),
            # 模型调用预算至少覆盖「一次重试」：跨领域问题的正常路径就要
            # 改写(1) + 路由(1) + 两个领域各1次 + 整合(1) = 5 次，
            # 若预算过小，第一次抖动就会被拦下，白白浪费已完成的检索与生成。
            max_llm_calls=max(4, settings.agent_max_llm_calls),
            timeout_seconds=max(5, settings.agent_timeout_seconds),
            max_retries=max(0, settings.agent_max_retries),
            max_input_chars=max(2000, settings.agent_max_input_chars),
            max_concurrency=max(1, settings.agent_max_concurrency),
        )


# =============================================================================
# 运行时上下文
# =============================================================================


@dataclass
class AgentRuntime:
    """一次编排的运行上下文：预算计数、计时、状态回调。"""

    client: LLMClient
    store: MilvusStore | None = None
    limits: RunLimits = field(default_factory=RunLimits.from_settings)
    base_filters: RetrievalFilters | None = None
    use_llm_rewrite: bool = True
    use_llm_route: bool = field(default_factory=lambda: settings.agent_llm_route_enabled)
    use_llm_verify: bool = field(default_factory=lambda: settings.agent_llm_verify_enabled)
    use_llm_synthesis: bool = field(default_factory=lambda: settings.agent_llm_synthesis_enabled)
    fast_path_enabled: bool | None = None
    adaptive_simple_rag: bool = False
    history_loader: Callable[[int], list[tuple[str, str]]] | None = None
    status_sink: Callable[[dict[str, Any]], None] | None = None
    trace: TraceJournal | None = None

    # ---- 阶段 5.5：可插拔路由 ----
    # 路由提供者模式（rule / llm / jev / hybrid）。None 表示读配置。
    route_provider: str | RouteProvider | None = None
    # 已脱敏的路由输入封装。为 None 时由编排器自行构造（见 `build_envelope()`），
    # 保证「即使调用方忘记脱敏，也不会把原值发给外部服务」。
    routing_envelope: RoutingEnvelope | None = None

    started_at: float = field(default_factory=time.perf_counter)
    start_offset: float = field(default_factory=time.perf_counter)
    steps: int = 0
    llm_calls: int = 0
    retrieval_ms: int = 0
    generation_ms: int = 0
    verify_ms: int = 0
    errors: list[str] = field(default_factory=list)
    stops: list[str] = field(default_factory=list)
    _agents: dict[str, DomainAgent] = field(default_factory=dict)
    _domain_generation_start: float | None = field(default=None, repr=False)
    _domain_generation_end: float | None = field(default=None, repr=False)
    # 预算预占需要原子性：多个领域智能体在同一超步内并发执行
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _agent_slots: threading.BoundedSemaphore = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self._agent_slots = threading.BoundedSemaphore(max(1, self.limits.max_concurrency))

    # ------------------------------------------------------------------
    # 工具
    # ------------------------------------------------------------------

    @property
    def elapsed_ms(self) -> int:
        return int((time.perf_counter() - self.started_at) * 1000)

    # ------------------------------------------------------------------
    # 阶段 5.5：路由输入信封
    # ------------------------------------------------------------------

    def ensure_envelope(
        self,
        understanding: QueryUnderstanding,
        *,
        request_id: str = "",
    ) -> RoutingEnvelope:
        """取得（必要时构造）脱敏后的路由输入。

        这是**隐私边界的兜底**：即使调用方没有显式传入 `routing_envelope`，
        编排器也会在这里做一次脱敏，绝不让外部路由服务收到原始问题。
        """
        if self.routing_envelope is not None:
            return self.routing_envelope

        from app.agents.domain_agents import AGENT_PROFILES
        from app.services.privacy_filter import sanitize_query

        result = sanitize_query(
            understanding.raw_query or understanding.normalized_query,
            request_id=request_id,
            detected_risk=understanding.risk_level,
            available_agents=list(AGENT_PROFILES.keys()),
        )
        self.routing_envelope = result.envelope
        return self.routing_envelope

    def offset_ms(self) -> int:
        return int((time.perf_counter() - self.start_offset) * 1000)

    def emit(self, stage: str, node: str, *, agent: str = "", detail: str = "") -> dict[str, Any]:
        """推送一条过程状态（只说明「正在做什么」）。"""
        payload = StatusEvent(stage=stage, node=node, agent=agent, detail=detail).to_dict()
        if self.status_sink is not None:
            try:
                self.status_sink(payload)
            except Exception:  # pragma: no cover - 回调异常不应影响编排
                logger.warning("状态回调执行失败", exc_info=True)
        return payload

    def record(
        self,
        *,
        node: str,
        agent: str,
        status: str,
        started: float,
        documents: list[RetrievedDocRef] | None = None,
        detail: str = "",
        llm_calls: int = 0,
        step: int | None = None,
    ) -> dict[str, Any]:
        """生成一条节点记录（由节点函数原样返回给状态累加器）。"""
        return AgentRunRecord(
            node=node,
            agent=agent,
            status=status,
            elapsed_ms=int((time.perf_counter() - started) * 1000),
            documents=list(documents or []),
            detail=detail,
            llm_calls=llm_calls,
            step=self.steps if step is None else step,
            started_offset_ms=self.offset_ms(),
        ).to_dict()

    # ------------------------------------------------------------------
    # 预算检查
    # ------------------------------------------------------------------

    def check_budget(self, *, node: str) -> str:
        """检查预算。返回空串表示可以继续，否则返回跳过原因。"""
        if self.steps >= self.limits.max_steps:
            reason = f"已达最大步数限制（{self.limits.max_steps} 步），跳过「{NODE_LABELS.get(node, node)}」"
            if reason not in self.stops:
                self.stops.append(reason)
            return reason
        if self.llm_calls >= self.limits.max_llm_calls:
            reason = (
                f"已达最大模型调用次数限制（{self.limits.max_llm_calls} 次），"
                f"跳过「{NODE_LABELS.get(node, node)}」"
            )
            if reason not in self.stops:
                self.stops.append(reason)
            return reason
        if self.elapsed_ms >= self.limits.timeout_seconds * 1000:
            reason = (
                f"整体处理超时（{self.limits.timeout_seconds} 秒），跳过「{NODE_LABELS.get(node, node)}」"
            )
            if reason not in self.stops:
                self.stops.append(reason)
            return reason
        return ""

    def tick(self) -> None:
        with self._lock:
            self.steps += 1

    def add_generation_ms(self, elapsed_ms: int) -> None:
        with self._lock:
            self.generation_ms += elapsed_ms

    def add_parallel_generation_window(self, started: float, ended: float) -> None:
        """并行领域生成统计墙钟跨度，不把重叠耗时重复相加。"""
        with self._lock:
            old_span = (
                int((self._domain_generation_end - self._domain_generation_start) * 1000)
                if self._domain_generation_start is not None and self._domain_generation_end is not None
                else 0
            )
            self._domain_generation_start = min(self._domain_generation_start or started, started)
            self._domain_generation_end = max(self._domain_generation_end or ended, ended)
            new_span = int((self._domain_generation_end - self._domain_generation_start) * 1000)
            self.generation_ms += new_span - old_span

    def try_enter_step(self, *, node: str) -> str:
        """并发分支原子地检查并占用一个步骤。"""
        with self._lock:
            reason = self.check_budget(node=node)
            if not reason:
                self.steps += 1
            return reason

    def can_adapt_simple_rag(self) -> bool:
        provider = self.route_provider
        name = provider if isinstance(provider, str) else getattr(provider, "name", None)
        return self.adaptive_simple_rag and (name or settings.agent_route_provider) == "hybrid"

    def charge_llm(self, count: int = 1) -> None:
        with self._lock:
            self.llm_calls += count

    def try_reserve_llm(self, count: int = 1) -> bool:
        """在**发起模型调用之前**原子地预占预算。

        为什么必须预占：`check_budget()` + 调用 + `charge_llm()` 之间存在窗口，
        多个领域智能体几乎同时检查时会一起通过（实测出现「预算 2 次却调用 3 次」）。
        这里用锁把「检查 + 递增」合成一步，并把扣减放在调用之前：
        调用失败也不退还——失败的重试同样消耗供应商配额。
        """
        with self._lock:
            if self.llm_calls + count > self.limits.max_llm_calls:
                return False
            self.llm_calls += count
            return True

    # ------------------------------------------------------------------

    def agent(self, name: str) -> DomainAgent:
        """按需构造并缓存领域智能体。"""
        if name not in self._agents:
            self._agents[name] = build_agents([name], client=self.client, store=self.store)[0]
        return self._agents[name]

    def ensure_observable(self) -> None:
        """启动时自检：每个智能体的工具都必须带非空分类白名单。"""
        for profile in AGENT_PROFILES.values():
            if not profile.scope:
                raise AgentExecutionError(profile.label, "未配置知识分类白名单，拒绝启动")


# =============================================================================
# 节点实现
# =============================================================================


class CampusAgentGraph:
    """校园事务多智能体状态图。"""

    def __init__(self, runtime: AgentRuntime) -> None:
        self.runtime = runtime
        self.aggregator = ResultAggregator(client=runtime.client)
        self.graph = self._build()

    # ------------------------------------------------------------------
    # 节点
    # ------------------------------------------------------------------

    def _node_understand(self, state: AgentState) -> dict[str, Any]:
        started = time.perf_counter()
        self.runtime.tick()
        self.runtime.emit("正在识别问题", NODE_UNDERSTAND)

        question = state.get("question", "")
        rule_understanding = understand_question(question, use_llm_rewrite=False)
        if self.runtime.can_adapt_simple_rag() and is_clear_single_domain(
            rule_understanding, enabled=self.runtime.fast_path_enabled
        ):
            understanding = rule_understanding
        else:
            understanding = understand_question(
                question,
                client=self.runtime.client,
                use_llm_rewrite=state.get("use_llm_rewrite", True),
            )
        used_llm = 0
        if understanding.rewrite_source == "llm" and self.runtime.try_reserve_llm(1):
            used_llm = 1
        elif understanding.rewrite_source == "llm":
            logger.info("查询改写超出模型调用预算，已使用规则改写结果")

        detail = (
            f"识别领域：{'、'.join(DOMAIN_LABELS.get(item, item) for item in understanding.domains)}"
            if understanding.domains
            else "未识别到明确领域"
        )
        run = self.runtime.record(
            node=NODE_UNDERSTAND,
            agent="master",
            status="succeeded",
            started=started,
            detail=f"{detail}；风险等级 {understanding.risk_level}",
            llm_calls=used_llm,
        )

        return {
            "normalized_query": understanding.normalized_query,
            "domains": list(understanding.domains),
            "primary_domain": understanding.primary_domain,
            "risk_level": understanding.risk_level,
            "rewrite_queries": list(understanding.rewrite_queries),
            "matched_keywords": list(understanding.matched_keywords),
            "agent_runs": [run],
        }

    def _node_route(self, state: AgentState) -> dict[str, Any]:
        started = time.perf_counter()
        self.runtime.tick()
        self.runtime.emit("正在分派任务", NODE_ROUTE)

        understanding = _understanding_from_state(state)
        # 阶段 5.5：走可插拔路由提供者；提供者最终仍产出统一的 RouteDecision。
        # 未显式指定 provider 时读配置（AGENT_ROUTE_PROVIDER），
        # 因此「没有任何 Jev Key」的环境会自动落到 llm/rule，行为与阶段 5 一致。
        envelope = self.runtime.ensure_envelope(understanding, request_id=str(state.get("request_id") or ""))
        local_fast_route = self.runtime.can_adapt_simple_rag() and is_clear_single_domain(
            understanding, enabled=self.runtime.fast_path_enabled
        )
        result = route_with_provider(
            understanding,
            envelope,
            provider="rule" if local_fast_route else self.runtime.route_provider,
        )
        decision: RouteDecision = result.decision
        used_llm = 0
        # 只有真正调用了模型/外部服务才占用预算
        if decision.source in (ROUTE_SOURCE_LLM, ROUTE_SOURCE_HYBRID) and self.runtime.try_reserve_llm(1):
            used_llm = 1

        fast_path = should_use_fast_path(decision, enabled=self.runtime.fast_path_enabled)
        agent_labels = "、".join(AGENT_PROFILES[item].label for item in decision.agents)

        detail = (
            f"{'跨领域' if decision.is_cross_domain else '单领域'} · "
            f"{'快速路径' if fast_path else '多智能体协同'} · 分派：{agent_labels}"
        )
        status = "degraded" if result.degraded else "succeeded"
        run = self.runtime.record(
            node=NODE_ROUTE,
            agent="master",
            status=status,
            started=started,
            detail=f"{detail}；依据：{decision.reason}",
            llm_calls=used_llm,
        )
        # 一条状态即可：`emit` 在节点开头已经发过「正在分派任务」，
        # 这里再发一次会让前端出现连续的重复阶段（实测出现过），因此不再重复。

        route_payload = decision.to_dict()
        route_payload["local_fast_route"] = local_fast_route
        route_payload["fallback_used"] = result.fallback_used or decision.fallback_used
        if not route_payload["domains"]:
            route_payload["reason"] = route_payload.get("reason") or _ROUTE_FALLBACK_NOTE

        return {
            "route": route_payload,
            "plans": [item.to_dict() for item in decision.plans],
            "fast_path": fast_path,
            "agent_runs": [run],
            "errors": ([result.degraded_reason] if result.degraded and result.degraded_reason else []),
        }

    def _node_retrieve(self, state: AgentState) -> dict[str, Any]:
        """证据检索节点：由被分派的专业智能体在其分类白名单内检索。"""
        started = time.perf_counter()
        self.runtime.tick()

        understanding = _understanding_from_state(state)
        plans = state.get("plans", [])
        evidence: dict[str, list] = {}
        statuses: dict[str, str] = {}
        notes: dict[str, str] = {}
        runs: list[dict[str, Any]] = []
        errors: list[str] = []
        retrieval_ms = 0

        for plan in plans:
            agent_name = str(plan.get("agent", ""))
            if agent_name not in AGENT_PROFILES:
                errors.append(f"路由下发了未知智能体：{agent_name}")
                continue

            skip = self.runtime.check_budget(node=AGENT_PROFILES[agent_name].node)
            if skip:
                runs.append(
                    self.runtime.record(
                        node=AGENT_PROFILES[agent_name].node,
                        agent=agent_name,
                        status="skipped",
                        started=started,
                        detail=skip,
                    )
                )
                continue

            profile = AGENT_PROFILES[agent_name]
            self.runtime.tick()
            # 这里**不**发「正在检索 XX 资料」：每个领域智能体节点在真正执行
            # （检索 + 生成）时会发一次，本节点只发一条汇总状态，
            # 否则前端会出现「检索教务 → 检索学生事务 → 检索校园资料 → …」的重复序列。

            sub_question = str(plan.get("sub_question") or understanding.normalized_query)
            try:
                result = self._retrieve_with_retry(
                    agent_name=agent_name,
                    sub_question=sub_question,
                    understanding=understanding,
                    top_k=state.get("top_k"),
                )
            except AgentExecutionError as exc:
                errors.append(str(exc))
                runs.append(
                    self.runtime.record(
                        node=profile.node,
                        agent=agent_name,
                        status="failed",
                        started=started,
                        detail=str(exc),
                    )
                )
                continue

            evidence[agent_name] = list(result.hits)
            statuses[agent_name] = result.evidence_status
            notes[agent_name] = result.evidence_note
            retrieval_ms += result.elapsed_ms
            documents = [RetrievedDocRef.from_hit(hit) for hit in result.hits]
            runs.append(
                self.runtime.record(
                    node=profile.node,
                    agent=agent_name,
                    status="succeeded",
                    started=started,
                    documents=documents,
                    detail=(
                        f"授权范围：{profile.scope_label}；命中 {len(result.hits)} 条；"
                        f"证据判定 {result.evidence_status}"
                    ),
                )
            )

        self.runtime.retrieval_ms += retrieval_ms
        self.runtime.emit(
            "正在检索校园资料",
            NODE_RETRIEVE,
            detail=f"共命中 {sum(len(item) for item in evidence.values())} 条资料",
        )

        return {
            "evidence": evidence,
            "evidence_status": statuses,
            "evidence_notes": notes,
            "merged_hits": merge_hits(list(evidence.values())),
            "retrieval_ms": retrieval_ms,
            "agent_runs": runs,
            "errors": errors,
        }

    def _node_direct_generate(self, state: AgentState) -> dict[str, Any]:
        """快速路径：单领域问题由该领域智能体检索后直接生成完整回答。

        注意：快速路径**只省略「多智能体协同与结果整合」**，绝不省略检索与核验。
        检索同样由该领域智能体通过受限工具执行，因此分类白名单依然生效。
        """
        started = time.perf_counter()
        runs: list[dict[str, Any]] = []
        errors: list[str] = []

        plans = state.get("plans", [])
        agent_name = str(plans[0].get("agent")) if plans else "academic"
        profile = AGENT_PROFILES.get(agent_name)
        if profile is None:
            return self._fail_fast(state, reason=f"路由下发了未知智能体：{agent_name}")

        # ---- 第一步：在本领域授权范围内检索 ----
        skip = self.runtime.check_budget(node=profile.node)
        if skip:
            return self._skip_generate(state, reason=skip)

        self.runtime.tick()
        self.runtime.emit(profile.status_message, profile.node, agent=agent_name)

        understanding = _understanding_from_state(state)
        sub_question = _sub_question_for(state, agent_name) or understanding.normalized_query
        try:
            tool_result = self._retrieve_with_retry(
                agent_name=agent_name,
                sub_question=sub_question,
                understanding=understanding,
                top_k=state.get("top_k"),
            )
        except AgentExecutionError as exc:
            self.runtime.errors.append(str(exc))
            return self._skip_generate(state, reason=str(exc))

        hits = list(tool_result.hits)
        evidence_status = tool_result.evidence_status
        self.runtime.retrieval_ms += tool_result.elapsed_ms
        runs.append(
            self.runtime.record(
                node=profile.node,
                agent=agent_name,
                status="succeeded",
                started=started,
                documents=[RetrievedDocRef.from_hit(hit) for hit in hits],
                detail=(
                    f"授权范围：{profile.scope_label}；命中 {len(hits)} 条；" f"证据判定 {evidence_status}"
                ),
            )
        )

        # 本领域没有可用证据：不调用模型，直接给固定答复（与协同路径同一策略）
        if not hits or evidence_status == EvidenceStatus.INSUFFICIENT:
            note = tool_result.evidence_note or "未在已生效的校园资料中检索到相关内容"
            answer = INSUFFICIENT_ANSWER + build_insufficient_messages(
                state.get("question", ""), note, profile.scope_label
            )
            self.runtime.emit("正在核对答案依据", NODE_VERIFY, detail="证据不足，已停止生成")
            runs.append(
                self.runtime.record(
                    node=NODE_GENERATE,
                    agent=agent_name,
                    status="skipped",
                    started=started,
                    detail="证据不足，未调用模型，按固定答复返回",
                )
            )
            return {
                "answers": {},
                "answer_text": answer,
                "sections": parse_agent_sections(answer),
                "answer_status": AnswerStatus.REFUSED,
                "evidence": {agent_name: hits},
                "evidence_status": {agent_name: EvidenceStatus.INSUFFICIENT},
                "evidence_notes": {agent_name: note},
                "merged_hits": hits,
                "retrieval_ms": tool_result.elapsed_ms,
                "verification": {
                    "passed": True,
                    "method": "rule",
                    "issues": [],
                    "issue_count": 0,
                    "cited_count": 0,
                    "citation_count": 0,
                    "note": "证据不足，未调用模型，按固定答复返回",
                },
                "agent_runs": runs,
                "degraded_reasons": ["未检索到与问题相关的生效资料"],
            }

        # ---- 第二步：生成完整回答 ----
        skip = self.runtime.check_budget(node=NODE_GENERATE)
        if skip:
            return self._skip_generate(state, reason=skip)

        self.runtime.tick()
        self.runtime.emit("正在生成回答", NODE_GENERATE, agent=agent_name)

        agent = self.runtime.agent(agent_name)
        generation_started = time.perf_counter()
        try:
            text, calls = self._generate_with_retry(
                agent,
                question=understanding.normalized_query,
                hits=hits,
                evidence_status=evidence_status,
                risk_level=state.get("risk_level", RiskLevel.LOW),
                history=state.get("history", []),
                cross_domain=False,
            )
        except AgentExecutionError as exc:
            return self._fail_fast(state, reason=str(exc), started=generation_started, agent=agent_name)

        # 预算已在 _generate_with_retry 内预占，这里不再重复计数
        elapsed_ms = int((time.perf_counter() - generation_started) * 1000)
        self.runtime.generation_ms += elapsed_ms

        runs.append(
            self.runtime.record(
                node=NODE_GENERATE,
                agent=agent_name,
                status="succeeded",
                started=generation_started,
                documents=[RetrievedDocRef.from_hit(hit) for hit in hits],
                detail=f"{profile.label}直接生成（快速路径），引用资料 {len(hits)} 条",
                llm_calls=calls,
            )
        )
        return {
            "answers": {agent_name: text},
            "answer_text": text,
            "sections": parse_agent_sections(text),
            "evidence": {agent_name: hits},
            "evidence_status": {agent_name: evidence_status},
            "evidence_notes": {agent_name: tool_result.evidence_note},
            "merged_hits": hits,
            "retrieval_ms": tool_result.elapsed_ms,
            "fast_path": True,
            "generation_ms": elapsed_ms,
            "agent_runs": runs,
            "errors": errors,
        }

    def _node_skip_retrieval(self, state: AgentState) -> dict[str, Any]:
        """跨领域路由后未命中任何证据：不调用模型，直接给出固定答复。"""
        started = time.perf_counter()
        self.runtime.tick()

        plans = state.get("plans", [])
        understand = _understanding_from_state(state)
        domain_label = "、".join(DOMAIN_LABELS.get(item, item) for item in understand.domains) or "综合"
        note = overall_evidence_status(state)[1] or "未在已生效的校园资料中检索到相关内容"
        question = state.get("question", "")
        answer = INSUFFICIENT_ANSWER + build_insufficient_messages(question, note, domain_label)

        runs = [
            self.runtime.record(
                node=AGENT_PROFILES[str(plan.get("agent", "academic"))].node
                if str(plan.get("agent", "")) in AGENT_PROFILES
                else NODE_RETRIEVE,
                agent=str(plan.get("agent", "")),
                status="skipped",
                started=started,
                detail="未检索到与问题相关的生效资料，未启动该领域智能体",
            )
            for plan in plans
        ]
        self.runtime.emit("正在核对答案依据", NODE_VERIFY, detail="证据不足，已停止生成")

        return {
            "answer_text": answer,
            "sections": parse_agent_sections(answer),
            "answer_status": AnswerStatus.REFUSED,
            "verification": {
                "passed": True,
                "method": "rule",
                "issues": [],
                "issue_count": 0,
                "cited_count": 0,
                "citation_count": 0,
                "note": "证据不足，未调用模型，按固定答复返回",
            },
            "agent_runs": runs,
            "degraded_reasons": ["未检索到与问题相关的生效资料"],
        }

    def _node_aggregate(self, state: AgentState) -> dict[str, Any]:
        """跨领域结果整合节点。"""
        started = time.perf_counter()
        self.runtime.tick()
        self.runtime.emit("正在整合各部门答复", NODE_AGGREGATE)

        planning = state.get("plans", [])
        answers_state = state.get("answers", {})
        # 已由领域智能体检索得到的证据（缺失时按合并结果兜底）
        statuses = state.get("evidence_status", {})

        domain_answers: list[DomainAnswer] = []
        for plan in planning:
            agent_name = str(plan.get("agent", ""))
            text = answers_state.get(agent_name, "")
            if not text.strip():
                continue
            domain_answers.append(
                DomainAnswer(
                    agent=agent_name,
                    text=text,
                    hits=list(state.get("evidence", {}).get(agent_name, [])),
                    evidence_status=statuses.get(agent_name, EvidenceStatus.INSUFFICIENT),
                )
            )

        if not domain_answers:
            return self._fail_fast(state, reason="各领域智能体均未产出内容")

        # 一致性校验：分派的领域数与实际产出答复的领域数不一致时明确记录。
        # 正常情况下二者必须相等；不相等说明并行节点之间发生了状态覆盖，
        # 这是最难排查的一类缺陷，因此这里主动暴露而不是静默降级。
        planned_agents = [str(plan.get("agent", "")) for plan in planning if plan.get("agent")]
        missing = [item for item in planned_agents if item not in answers_state]
        integrity_note: list[str] = []
        if missing:
            message = (
                f"应有 {len(planned_agents)} 个领域参与整合，实际只收到 "
                f"{len(domain_answers)} 个（缺少：{'、'.join(missing)}）"
            )
            logger.error(
                "结果整合前置校验失败", extra=log_extra(missing=missing, planned=len(planned_agents))
            )
            integrity_note.append(message)

        overall_status = overall_evidence_status(state)[0]
        # 跨领域整合需要一次模型调用：先预占预算，避免整合已经发生却超支
        multi_domain = len(domain_answers) > 1
        question = state.get("normalized_query") or state.get("question", "")
        allow_synthesis = self.runtime.use_llm_synthesis and multi_domain
        if allow_synthesis and not self.runtime.try_reserve_llm(1):
            allow_synthesis = False
            integrity_note.append("模型调用预算不足，结果整合已改为确定性合并")

        result = self.aggregator.aggregate(
            question=question,
            answers=domain_answers,
            evidence_status=overall_status,
            risk_level=state.get("risk_level", RiskLevel.LOW),
            domains=list(state.get("domains", [])),
            use_llm=allow_synthesis,
        )
        elapsed_ms = result.elapsed_ms
        self.runtime.add_generation_ms(elapsed_ms)

        labels = "、".join(item.label for item in domain_answers)
        run = self.runtime.record(
            node=NODE_AGGREGATE,
            agent="aggregator",
            status="degraded" if (result.degraded or integrity_note) else "succeeded",
            started=started,
            documents=[RetrievedDocRef.from_hit(hit) for hit in result.hits],
            detail=(
                f"整合 {len(domain_answers)} 个领域（{labels}），方式 {result.mode}，"
                f"合并后引用 {len(result.hits)} 条"
                + (f"；{'；'.join(integrity_note)}" if integrity_note else "")
                + (f"；{result.degraded_reason}" if result.degraded_reason else "")
            ),
            llm_calls=result.llm_calls,
        )

        payload: dict[str, Any] = {
            "answer_text": result.text,
            "sections": result.sections,
            "merged_hits": result.hits,
            "generation_ms": elapsed_ms,
            "agent_runs": [run],
        }
        if result.degraded:
            payload["degraded"] = True
            payload["degraded_reasons"] = [result.degraded_reason or "结果整合降级"]
        if integrity_note:
            payload["degraded"] = True
            payload["degraded_reasons"] = [*payload.get("degraded_reasons", []), *integrity_note]
        return payload

    def _node_verify(self, state: AgentState) -> dict[str, Any]:
        started = time.perf_counter()
        self.runtime.tick()
        self.runtime.emit("正在核对答案依据", NODE_VERIFY)

        answer = state.get("answer_text", "")
        hits = state.get("merged_hits", [])
        overall_status, _note = overall_evidence_status(state)

        skip = self.runtime.check_budget(node=NODE_VERIFY)
        if skip:
            run = self.runtime.record(
                node=NODE_VERIFY, agent="verifier", status="skipped", started=started, detail=skip
            )
            return {
                "verification": {
                    "passed": None,
                    "method": "skipped",
                    "issues": [],
                    "issue_count": 0,
                    "note": skip,
                },
                "agent_runs": [run],
            }

        payload = VerifyInput(
            question=state.get("normalized_query") or state.get("question", ""),
            answer=answer,
            evidence=hits_to_evidence(hits),
            evidence_status=overall_status,
            sections=state.get("sections", {}),
            sub_answers=state.get("answers", {}),
        )
        report = verify(
            payload,
            client=self.runtime.client,
            use_llm=self.runtime.use_llm_verify,
        )
        used_llm = 0
        if report.method == "rule+llm" and self.runtime.try_reserve_llm(1):
            used_llm = 1

        self.runtime.verify_ms += report.elapsed_ms
        run = self.runtime.record(
            node=NODE_VERIFY,
            agent="verifier",
            status="succeeded" if report.passed else "degraded",
            started=started,
            documents=[RetrievedDocRef.from_hit(hit) for hit in hits],
            detail=(
                f"核验{'通过' if report.passed else '未通过'}（方式 {report.method}）"
                f"；引用 {report.cited_count}/{report.citation_count} 条"
                + (
                    f"；发现问题：{'、'.join(item.message for item in report.issues[:3])}"
                    if report.issues
                    else ""
                )
            ),
            llm_calls=used_llm,
        )
        return {
            "verification": report.to_dict(),
            "agent_runs": [run],
            "errors": ([] if report.passed else [item.message for item in report.issues[:3]]),
        }

    def _node_finalize(self, state: AgentState) -> dict[str, Any]:
        """收尾节点：汇总状态，不再调用任何模型。"""
        started = time.perf_counter()
        self.runtime.emit(STATUS_DONE, NODE_FINALIZE)

        answer = state.get("answer_text", "")
        if not answer.strip():
            answer = INSUFFICIENT_ANSWER

        if state.get("answer_status"):
            answer_status = state["answer_status"]
        elif state.get("degraded"):
            answer_status = AnswerStatus.FAILED
        else:
            answer_status = AnswerStatus.ANSWERED

        run = self.runtime.record(
            node=NODE_FINALIZE,
            agent="master",
            status="succeeded",
            started=started,
            detail=f"共执行 {self.runtime.steps} 步、模型调用 {self.runtime.llm_calls} 次",
        )
        return {
            "answer_text": answer,
            "answer_status": answer_status,
            "sections": state.get("sections") or parse_agent_sections(answer),
            "step_count": self.runtime.steps,
            "llm_calls": self.runtime.llm_calls,
            "elapsed_ms": self.runtime.elapsed_ms,
            "agent_runs": [run],
        }

    # ------------------------------------------------------------------
    # 辅助
    # ------------------------------------------------------------------

    def _retrieve_with_retry(
        self,
        *,
        agent_name: str,
        sub_question: str,
        understanding: QueryUnderstanding,
        top_k: int | None,
    ):
        """带重试的检索。重试次数由 AGENT_MAX_RETRIES 控制。"""
        agent = self.runtime.agent(agent_name)
        trace = self.runtime.trace
        trace_started = time.perf_counter()
        if trace is not None:
            trace.emit("retrieval", "started", details={"agent": agent_name})
        last_error: Exception | None = None
        for attempt in range(1, self.runtime.limits.max_retries + 2):
            try:
                outcome = agent.retrieve(
                    sub_question,
                    understanding=understanding,
                    base_filters=self.runtime.base_filters,
                    top_k=top_k,
                )
                if trace is not None:
                    documents = []
                    for hit in outcome.hits:
                        document = RetrievedDocRef.from_hit(hit).to_dict()
                        document["title"] = public_summary(document["title"], limit=100)
                        document["excerpt"] = public_summary(document["excerpt"], limit=200)
                        document["source_url"] = public_source_url(document["source_url"])
                        documents.append(document)
                    trace.emit(
                        "retrieval",
                        "succeeded",
                        elapsed_ms=int((time.perf_counter() - trace_started) * 1000),
                        details={
                            "agent": agent_name,
                            "evidence_status": outcome.evidence_status,
                            "documents": documents,
                        },
                    )
                return outcome
            except AgentExecutionError as exc:
                last_error = exc
                if attempt > self.runtime.limits.max_retries:
                    break
                logger.warning(
                    "检索失败，准备重试",
                    extra=log_extra(agent=agent_name, attempt=attempt, error=str(exc)),
                )
                time.sleep(min(2.0, 0.4 * attempt))
        assert last_error is not None
        if trace is not None:
            trace.emit(
                "retrieval",
                "failed",
                elapsed_ms=int((time.perf_counter() - trace_started) * 1000),
                details={"agent": agent_name, "error": public_summary(type(last_error).__name__)},
            )
        raise last_error

    def _generate_with_retry(self, agent: DomainAgent, **kwargs: Any) -> tuple[str, int]:
        """带重试的领域生成。返回 (文本, 编排层模型调用次数)。

        预算在**调用之前**预占（`try_reserve_llm`），因此并发执行时也不会超支。
        失败的重试不退还预算。客户端内部的供应商重试由 LLMClient 控制，
        不在这里重复发起，也不计入编排层调用次数。
        """
        last_error: Exception | None = None
        calls = 0
        for attempt in range(1, self.runtime.limits.max_retries + 2):
            if not self.runtime.try_reserve_llm(1):
                raise BudgetExceededError("已达最大模型调用次数限制", kind="llm_calls")
            try:
                text, used = agent.generate(**kwargs)
                return text, calls + used
            except AgentExecutionError as exc:
                calls += 1
                last_error = exc
                # DomainAgent 已经让 LLMClient 完成内部退避重试；再次从 Agent 层
                # 重发会把最多 3 次供应商请求放大为最多 9 次。
                if isinstance(exc.__cause__, LLMError):
                    break
                if attempt > self.runtime.limits.max_retries:
                    break
                logger.warning(
                    "领域生成失败，准备重试",
                    extra=log_extra(agent=agent.agent, attempt=attempt, error=str(exc)),
                )
                time.sleep(min(2.0, 0.5 * attempt))
        assert last_error is not None
        raise last_error

    def _skip_generate(self, state: AgentState, *, reason: str) -> dict[str, Any]:
        started = time.perf_counter()
        answer = INSUFFICIENT_ANSWER
        run = self.runtime.record(
            node=NODE_GENERATE, agent="master", status="skipped", started=started, detail=reason
        )
        return {
            "answer_text": answer,
            "sections": parse_agent_sections(answer),
            "answer_status": AnswerStatus.FAILED,
            "degraded": True,
            "degraded_reasons": [reason],
            "agent_runs": [run],
            "errors": [reason],
        }

    def _fail_fast(
        self,
        state: AgentState,
        *,
        reason: str,
        started: float | None = None,
        agent: str = "master",
    ) -> dict[str, Any]:
        """生成彻底失败：返回固定答复并记录失败原因。"""
        tick = time.perf_counter()
        answer = INSUFFICIENT_ANSWER
        run = self.runtime.record(
            node=NODE_GENERATE,
            agent=agent,
            status="failed",
            started=started or tick,
            detail=reason,
        )
        self.runtime.errors.append(reason)
        return {
            "answer_text": answer,
            "sections": parse_agent_sections(answer),
            "answer_status": AnswerStatus.FAILED,
            "degraded": True,
            "degraded_reasons": [reason],
            "agent_runs": [run],
            "errors": [reason],
        }

    # ------------------------------------------------------------------
    # 领域智能体节点（跨领域协同）
    # ------------------------------------------------------------------

    def _make_domain_node(self, agent_name: str):
        def _node(state: AgentState) -> dict[str, Any]:
            started = time.perf_counter()
            profile = AGENT_PROFILES[agent_name]

            # 本领域没有被主控分派：不执行、不记录额外状态
            if not _is_planned(state, agent_name):
                return {}

            hits = list(state.get("evidence", {}).get(agent_name, []))
            evidence_status = state.get("evidence_status", {}).get(agent_name, EvidenceStatus.INSUFFICIENT)

            # 本领域没有命中任何资料：不调用模型，标注为证据不足
            if not hits:
                return {
                    "answers": {agent_name: _insufficient_domain_text(profile.scope_label)},
                    "agent_runs": [
                        self.runtime.record(
                            node=profile.node,
                            agent=agent_name,
                            status="skipped",
                            started=started,
                            detail=f"{profile.label}未检索到本领域资料，未调用模型",
                        )
                    ],
                }

            skip = self.runtime.try_enter_step(node=profile.node)
            if skip:
                return {
                    "answers": {agent_name: _insufficient_domain_text(profile.scope_label)},
                    "agent_runs": [
                        self.runtime.record(
                            node=profile.node,
                            agent=agent_name,
                            status="skipped",
                            started=started,
                            detail=skip,
                        )
                    ],
                    "errors": [skip],
                }

            self.runtime.emit(profile.status_message, profile.node, agent=agent_name)

            agent = self.runtime.agent(agent_name)
            try:
                with self.runtime._agent_slots:
                    text, calls = self._generate_with_retry(
                        agent,
                        question=state.get("normalized_query") or state.get("question", ""),
                        hits=hits,
                        evidence_status=evidence_status,
                        risk_level=state.get("risk_level", RiskLevel.LOW),
                        history=[],
                        cross_domain=True,
                        domain_summary=_sub_question_for(state, agent_name),
                    )
            except (AgentExecutionError, BudgetExceededError) as exc:
                # 单个领域失败不影响整体：以「本领域无法确认」占位，其余领域继续
                self.runtime.add_parallel_generation_window(started, time.perf_counter())
                self.runtime.errors.append(str(exc))
                return {
                    "answers": {agent_name: _insufficient_domain_text(profile.scope_label)},
                    "agent_runs": [
                        self.runtime.record(
                            node=profile.node,
                            agent=agent_name,
                            status="failed",
                            started=started,
                            detail=str(exc),
                        )
                    ],
                    "errors": [str(exc)],
                }

            # 预算已在 _generate_with_retry 内预占，这里只记录耗时与节点记录
            self.runtime.add_parallel_generation_window(started, time.perf_counter())

            run = self.runtime.record(
                node=profile.node,
                agent=agent_name,
                status="succeeded",
                started=started,
                documents=[RetrievedDocRef.from_hit(hit) for hit in hits],
                detail=(
                    f"{profile.label}完成本领域答复；授权范围：{profile.scope_label}；"
                    f"依据 {len(hits)} 条资料；证据判定 {evidence_status}"
                ),
                llm_calls=calls,
            )
            return {
                "answers": {agent_name: text},
                "agent_runs": [run],
            }

        return _node

    # ------------------------------------------------------------------
    # 条件边
    # ------------------------------------------------------------------

    @staticmethod
    def _after_route(state: AgentState) -> str:
        if state.get("fast_path", True):
            return NODE_GENERATE
        # 规则判断需要多智能体，且领域可用 → 走协同检索
        if state.get("plans"):
            return NODE_RETRIEVE
        return NODE_GENERATE

    def _after_retrieve(self, state: AgentState) -> list[str] | str:
        evidence = state.get("evidence", {})
        if evidence and any(hits for hits in evidence.values()):
            return list(
                dict.fromkeys(
                    AGENT_PROFILES[str(plan["agent"])].node
                    for plan in state.get("plans", [])
                    if str(plan.get("agent", "")) in AGENT_PROFILES
                )
            )
        return NODE_SKIP_RETRIEVAL

    # ------------------------------------------------------------------
    # 构图
    # ------------------------------------------------------------------

    def _observed_node(self, node: str, func):  # type: ignore[no-untyped-def]
        """只包裹 LangGraph 真实节点，不改变状态输入、返回值或条件边。"""

        def observed(state: AgentState) -> dict[str, Any]:
            trace = self.runtime.trace
            if trace is None:
                return func(state)
            if node == NODE_RETRIEVE:
                result = func(state)
                for run in result.get("agent_runs", []):
                    if run.get("status") in {"skipped", "failed"}:
                        trace.emit(
                            str(run.get("node") or NODE_RETRIEVE),
                            str(run["status"]),
                            elapsed_ms=int(run.get("elapsed_ms") or 0),
                            details={
                                "agent": str(run.get("agent") or ""),
                                "reason": public_summary(run.get("detail") or ""),
                            },
                        )
                return result
            agent_name = next((name for name, profile in AGENT_PROFILES.items() if profile.node == node), "")
            if agent_name and not _is_planned(state, agent_name):
                return func(state)

            started = time.perf_counter()
            start_details: dict[str, Any] = {}
            if agent_name:
                start_details = {
                    "agent": agent_name,
                    "input_summary": public_summary(
                        _sub_question_for(state, agent_name)
                        or state.get("normalized_query")
                        or state.get("question", "")
                    ),
                }
            elif node == NODE_GENERATE:
                start_details = {
                    "agent": str((state.get("plans") or [{}])[0].get("agent") or ""),
                    "input_summary": public_summary(
                        state.get("normalized_query") or state.get("question", "")
                    ),
                }
            trace.emit(node, "started", details=start_details)
            jev_calls: list[dict[str, Any]] = []
            token = jev_observer.set(jev_calls.append) if node == NODE_ROUTE else None
            try:
                result = func(state)
            except Exception as exc:
                trace.emit(
                    node,
                    "failed",
                    elapsed_ms=int((time.perf_counter() - started) * 1000),
                    details={"agent": agent_name, "error": public_summary(type(exc).__name__)},
                )
                raise
            finally:
                if token is not None:
                    jev_observer.reset(token)

            runs = [item for item in result.get("agent_runs", []) if item.get("node") == node]
            status = str(runs[-1].get("status", "succeeded")) if runs else "succeeded"
            if status not in {"succeeded", "skipped", "failed", "degraded"}:
                status = "succeeded"
            details: dict[str, Any] = {"agent": agent_name} if agent_name else {}
            if node == NODE_ROUTE:
                route = result.get("route") or {}
                details.update(
                    selected_agents=list(route.get("agents") or []),
                    domains=list(route.get("domains") or []),
                    source=str(route.get("source") or ""),
                    fast_path=bool(result.get("fast_path")),
                )
                if jev_calls:
                    details["jev"] = jev_calls[-1]
            if agent_name or node == NODE_GENERATE:
                answers = result.get("answers") or {}
                output = answers.get(agent_name) if agent_name else result.get("answer_text")
                if output:
                    details["output_summary"] = public_summary(output)
                if node == NODE_GENERATE:
                    details["agent"] = str((state.get("plans") or [{}])[0].get("agent") or "")
            if node in {NODE_VERIFY, NODE_SKIP_RETRIEVAL}:
                verification = result.get("verification") or {}
                if node == NODE_SKIP_RETRIEVAL:
                    details["evidence_supported"] = False
                elif verification.get("passed") is None:
                    details["evidence_supported"] = None
                else:
                    evidence_status, _ = overall_evidence_status(state)
                    details["evidence_supported"] = bool(verification["passed"]) and (
                        evidence_status != EvidenceStatus.INSUFFICIENT
                    )
                details["method"] = str(verification.get("method") or "")
            if status in {"skipped", "failed", "degraded"}:
                details["reason"] = public_summary(runs[-1].get("detail", "")) if runs else ""
            trace.emit(
                node,
                status,
                elapsed_ms=int((time.perf_counter() - started) * 1000),
                details=details,
            )
            if node == NODE_SKIP_RETRIEVAL:
                for run in result.get("agent_runs", []):
                    if run.get("status") == "skipped":
                        trace.emit(
                            str(run.get("node") or NODE_SKIP_RETRIEVAL),
                            "skipped",
                            elapsed_ms=int(run.get("elapsed_ms") or 0),
                            details={
                                "agent": str(run.get("agent") or ""),
                                "reason": public_summary(run.get("detail") or ""),
                            },
                        )
            return result

        return observed

    def _build(self):  # type: ignore[no-untyped-def]
        builder = StateGraph(AgentState)

        builder.add_node(NODE_UNDERSTAND, self._observed_node(NODE_UNDERSTAND, self._node_understand))
        builder.add_node(NODE_ROUTE, self._observed_node(NODE_ROUTE, self._node_route))
        builder.add_node(NODE_RETRIEVE, self._observed_node(NODE_RETRIEVE, self._node_retrieve))
        builder.add_node(NODE_GENERATE, self._observed_node(NODE_GENERATE, self._node_direct_generate))
        builder.add_node(
            NODE_SKIP_RETRIEVAL,
            self._observed_node(NODE_SKIP_RETRIEVAL, self._node_skip_retrieval),
        )
        builder.add_node(NODE_AGGREGATE, self._observed_node(NODE_AGGREGATE, self._node_aggregate))
        builder.add_node(NODE_VERIFY, self._observed_node(NODE_VERIFY, self._node_verify))
        builder.add_node(NODE_FINALIZE, self._observed_node(NODE_FINALIZE, self._node_finalize))

        for name in AGENT_PROFILES:
            node = AGENT_PROFILES[name].node
            builder.add_node(node, self._observed_node(node, self._make_domain_node(name)))

        builder.set_entry_point(NODE_UNDERSTAND)
        builder.add_edge(NODE_UNDERSTAND, NODE_ROUTE)
        builder.add_conditional_edges(
            NODE_ROUTE,
            self._after_route,
            {
                NODE_RETRIEVE: NODE_RETRIEVE,
                NODE_GENERATE: NODE_GENERATE,
            },
        )
        builder.add_conditional_edges(
            NODE_RETRIEVE,
            self._after_retrieve,
            {
                **{profile.node: profile.node for profile in AGENT_PROFILES.values()},
                NODE_SKIP_RETRIEVAL: NODE_SKIP_RETRIEVAL,
            },
        )

        # 条件边仅派发实际分派的领域；同一超步并行，状态 reducer 合并结果。
        for profile in AGENT_PROFILES.values():
            builder.add_edge(profile.node, NODE_AGGREGATE)

        builder.add_edge(NODE_GENERATE, NODE_VERIFY)
        builder.add_edge(NODE_SKIP_RETRIEVAL, NODE_FINALIZE)
        builder.add_edge(NODE_AGGREGATE, NODE_VERIFY)
        builder.add_edge(NODE_VERIFY, NODE_FINALIZE)
        builder.add_edge(NODE_FINALIZE, END)

        return builder.compile()

    # ------------------------------------------------------------------
    # 执行
    # ------------------------------------------------------------------

    def run(self, state: AgentState) -> AgentState:
        """执行状态图。

        LangGraph 的 recursion_limit 按「最大步数」的两倍设置：
        图本身还有若干非业务步骤（条件边求值不计入），留出安全余量，
        真正的业务预算由 `AgentRuntime` 精确控制。
        """
        self.runtime.ensure_observable()
        config = {"recursion_limit": max(10, self.runtime.limits.max_steps * 2 + 5)}
        try:
            final = self.graph.invoke(state, config=config)  # type: ignore[arg-type]
        except OrchestrationTimeoutError as exc:
            logger.warning("编排超时终止", extra=log_extra(error=str(exc)))
            raise
        except Exception as exc:
            logger.error("编排执行异常", extra=log_extra(error=str(exc)), exc_info=True)
            raise

        self._finalize_runtime(final)
        return final  # type: ignore[return-value]

    def _finalize_runtime(self, state: AgentState) -> None:
        """把运行时统计写回状态（LangGraph 返回值不可变，需在此处合并）。"""
        state["step_count"] = self.runtime.steps
        state["llm_calls"] = self.runtime.llm_calls
        state["retrieval_ms"] = self.runtime.retrieval_ms
        state["generation_ms"] = self.runtime.generation_ms
        state["verify_ms"] = self.runtime.verify_ms
        state["elapsed_ms"] = self.runtime.elapsed_ms
        if self.runtime.stops and not state.get("degraded"):
            state["degraded"] = True
            state["degraded_reasons"] = list(
                dict.fromkeys([*state.get("degraded_reasons", []), *self.runtime.stops])
            )


# =============================================================================
# 辅助函数
# =============================================================================


def _first_domain_node() -> str:
    """第一个领域智能体节点：顺序按 AGENT_PROFILES 声明顺序固定。"""
    return _ordered_domain_nodes()[0][1]


def _ordered_domain_nodes() -> list[tuple[str, str]]:
    return [(name, AGENT_PROFILES[name].node) for name in AGENT_PROFILES]


def _understanding_from_state(state: AgentState) -> QueryUnderstanding:
    """从状态还原 `QueryUnderstanding`，供路由与检索复用。"""
    domains = list(state.get("domains", []))
    primary = state.get("primary_domain")
    return QueryUnderstanding(
        raw_query=state.get("question", ""),
        normalized_query=state.get("normalized_query") or state.get("question", ""),
        rewrite_queries=list(state.get("rewrite_queries", [])),
        domains=domains,
        primary_domain=primary,
        risk_level=state.get("risk_level", RiskLevel.LOW),
        is_multi_domain=len(domains) > 1,
        matched_keywords=list(state.get("matched_keywords", [])),
        rewrite_source="llm" if state.get("llm_calls") else "rule",
    )


def _sub_question_for(state: AgentState, agent_name: str) -> str | None:
    for plan in state.get("plans", []):
        if str(plan.get("agent")) == agent_name:
            return str(plan.get("sub_question") or "")
    return None


def _is_planned(state: AgentState, agent_name: str) -> bool:
    """该智能体是否被主控分派了任务。"""
    return any(str(plan.get("agent")) == agent_name for plan in state.get("plans", []))


def _insufficient_domain_text(scope_label: str) -> str:
    return f"### 结论\n本领域（{scope_label}）现有资料无法确认该问题。"


# =============================================================================
# 对外入口
# =============================================================================


@dataclass
class OrchestrationResult:
    """一次完整编排的结果（供服务层落库与返回）。"""

    state: AgentState
    answer_text: str
    answer_status: str
    sections: dict[str, str]
    hits: list
    evidence_status: str
    evidence_note: str
    route: dict[str, Any]
    verification: dict[str, Any]
    agent_runs: list[dict[str, Any]]
    domains: list[str]
    primary_domain: str | None
    is_cross_domain: bool
    fast_path: bool
    risk_level: str
    risk_notice: str
    normalized_query: str
    rewrite_queries: list[str]
    retrieval_ms: int
    generation_ms: int
    verify_ms: int
    total_ms: int
    llm_calls: int
    step_count: int
    degraded: bool
    degraded_reasons: list[str]
    errors: list[str]
    agent_labels: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "answer": self.answer_text,
            "answer_status": self.answer_status,
            "sections": self.sections,
            "evidence_status": self.evidence_status,
            "evidence_note": self.evidence_note,
            "route": self.route,
            "verification": self.verification,
            "agent_runs": self.agent_runs,
            "domains": self.domains,
            "primary_domain": self.primary_domain,
            "is_cross_domain": self.is_cross_domain,
            "fast_path": self.fast_path,
            "risk_level": self.risk_level,
            "normalized_query": self.normalized_query,
            "rewrite_queries": self.rewrite_queries,
            "retrieval_ms": self.retrieval_ms,
            "generation_ms": self.generation_ms,
            "verify_ms": self.verify_ms,
            "total_ms": self.total_ms,
            "llm_calls": self.llm_calls,
            "step_count": self.step_count,
            "degraded": self.degraded,
            "degraded_reasons": self.degraded_reasons,
        }


def build_initial_state(
    *,
    question: str,
    user_id: int,
    conversation_id: int = 0,
    qa_record_id: int = 0,
    request_id: str = "",
    history: list[tuple[str, str]] | None = None,
    base_filters: RetrievalFilters | None = None,
    top_k: int | None = None,
    use_llm_rewrite: bool = True,
) -> AgentState:
    """构造状态图入口状态。

    `base_filters` 只保留「非类别」条件：类别由各智能体的分类白名单决定，
    调用方传入的类别不会影响智能体的授权范围。
    """
    filters = base_filters or RetrievalFilters()
    return initial_state(
        question=question,
        user_id=user_id,
        conversation_id=conversation_id,
        qa_record_id=qa_record_id,
        request_id=request_id,
        history=history,
        base_filters={
            "departments": list(filters.departments),
            "effective_statuses": list(filters.effective_statuses),
            "published_from": filters.published_from,
            "published_to": filters.published_to,
            "document_ids": list(filters.document_ids),
            "include_inactive": filters.include_inactive,
        },
        top_k=top_k,
        use_llm_rewrite=use_llm_rewrite,
    )


def to_orchestration_result(
    state: AgentState,
    *,
    runtime: AgentRuntime,
    risk_notice: str = "",
) -> OrchestrationResult:
    """把最终状态转换为服务层可直接使用的结构化结果。"""
    hits = list(state.get("merged_hits", []))
    evidence_status, evidence_note = overall_evidence_status(state)
    sections = dict(state.get("sections") or {})
    route_payload = dict(state.get("route") or {})
    verification = dict(state.get("verification") or {})

    domains = list(state.get("domains", []))
    degraded_reasons = list(dict.fromkeys(state.get("degraded_reasons", [])))
    degraded = bool(state.get("degraded")) or bool(degraded_reasons)

    return OrchestrationResult(
        state=state,
        answer_text=state.get("answer_text", ""),
        answer_status=state.get("answer_status") or AnswerStatus.ANSWERED,
        sections=sections,
        hits=hits,
        evidence_status=evidence_status,
        evidence_note=evidence_note,
        route=route_payload,
        verification=verification,
        agent_runs=collect_public_runs(state),
        domains=domains,
        primary_domain=state.get("primary_domain"),
        is_cross_domain=bool(route_payload.get("is_cross_domain", False)),
        fast_path=bool(state.get("fast_path", True)),
        risk_level=state.get("risk_level", RiskLevel.LOW),
        risk_notice=risk_notice,
        normalized_query=state.get("normalized_query", ""),
        rewrite_queries=list(state.get("rewrite_queries", [])),
        retrieval_ms=int(state.get("retrieval_ms", 0) or 0),
        generation_ms=int(state.get("generation_ms", 0) or 0),
        verify_ms=int(state.get("verify_ms", 0) or 0),
        total_ms=int(state.get("elapsed_ms", 0) or 0),
        llm_calls=int(state.get("llm_calls", 0) or 0),
        step_count=int(state.get("step_count", 0) or 0),
        degraded=degraded,
        degraded_reasons=degraded_reasons,
        errors=list(state.get("errors", [])),
        agent_labels=[
            AGENT_PROFILES[name].label for name in route_payload.get("agents", []) if name in AGENT_PROFILES
        ],
    )


def describe_graph() -> dict[str, Any]:
    """状态图自检信息（供管理端与文档使用）。"""
    return {
        "nodes": [
            NODE_UNDERSTAND,
            NODE_ROUTE,
            NODE_RETRIEVE,
            *[AGENT_PROFILES[name].node for name in AGENT_PROFILES],
            NODE_GENERATE,
            NODE_SKIP_RETRIEVAL,
            NODE_AGGREGATE,
            NODE_VERIFY,
            NODE_FINALIZE,
        ],
        "node_labels": NODE_LABELS,
        "agents": [AGENT_PROFILES[name].__dict__ for name in AGENT_PROFILES],
        "limits": RunLimits.from_settings().__dict__,
        "simple_path_enabled": settings.agent_simple_path_enabled,
        "adaptive_simple_rag_enabled": settings.agent_adaptive_simple_rag_enabled,
        "retrievable_filter": collect_retrievable_filter(),
    }


__all__ = [
    "AgentRuntime",
    "CampusAgentGraph",
    "OrchestrationResult",
    "RunLimits",
    "build_initial_state",
    "describe_graph",
    "state_summary",
    "to_orchestration_result",
]
