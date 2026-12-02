"""三种**严格隔离**的论文对比实验模式。

| 模式 | 链路 | 禁止使用 |
|---|---|---|
| A `direct_llm` | 问题 → LLM → 回答 | 向量检索、RAG、Jev、多智能体 |
| B `rag` | 问题 → 检索 → 上下文 → LLM → 回答 | Jev、多智能体 |
| C `multi_agent` | 问题 → Jev 路由 → Agent → RAG/Tool → LLM → 回答 | ——（完整系统） |

隔离如何保证
------------
1. **按构造隔离**：三个函数只依赖各自允许的模块。模式 A 的实现里没有检索相关
   的任何 import 或调用；模式 B 不触碰 Jev 与 LangGraph。
2. **按测试隔离**：`tests/test_experiment_modes.py` 用注入的探针断言
   ——模式 A 执行时 Milvus 与 Embedding 一旦被访问就抛错；
   模式 B 执行时 Jev 与编排器一旦被访问就抛错。
3. **同模型同参数**：三种模式共用 `ModelParams`（同一 `LLMClient`、同一温度、
   同一 `max_tokens`），实验比较的是**架构差异**而不是模型差异。

计时拆分
--------
每个模式都返回 `total / retrieval / jev / agent / llm` 五段耗时（毫秒）。
模式 C 的 Jev 与 Agent 耗时来自路由结果与节点记录；模式 A/B 对应字段为 0。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

from app.core.config import settings
from app.core.logging import get_logger, log_extra
from app.services.llm_client import ChatMessage, LLMClient, LLMError
from app.services.prompts import (
    INSUFFICIENT_ANSWER,
    build_answer_messages,
    build_insufficient_messages,
    hits_to_evidence,
)
from app.services.qa_trace import TraceJournal, public_source_url, public_summary
from app.services.retrieval_service import RetrievalFilters, retrieve

logger = get_logger(__name__)


MODE_DIRECT_LLM = "direct_llm"
MODE_RAG = "rag"
MODE_MULTI_AGENT = "multi_agent"
ALL_MODES: tuple[str, ...] = (MODE_DIRECT_LLM, MODE_RAG, MODE_MULTI_AGENT)

MODE_LABELS: dict[str, str] = {
    MODE_DIRECT_LLM: "A · 直接大模型（无检索、无智能体）",
    MODE_RAG: "B · 大模型 + RAG（无 Jev、无智能体）",
    MODE_MULTI_AGENT: "C · 大模型 + RAG + 多智能体（完整系统）",
}


@dataclass(frozen=True)
class ModelParams:
    """三种模式共用的模型参数。

    固定这些参数，保证实验差异只来自**系统架构**，而不是采样策略。
    """

    temperature: float = settings.llm_temperature
    max_tokens: int = settings.llm_max_tokens
    timeout: int = settings.llm_timeout_seconds
    json_object: bool = False


@dataclass
class ModeResult:
    """一次实验运行的原始结果（未评分）。"""

    mode: str
    question_id: str
    question: str
    answer: str = ""
    answer_status: str = "answered"  # answered / refused / failed
    error_type: str = ""
    error_message: str = ""
    # 检索与来源
    retrieved_sources: list[str] = field(default_factory=list)
    retrieved_chunks: list[dict] = field(default_factory=list)
    evidence_status: str = ""
    # 路由与智能体（模式 C）
    selected_agents: list[str] = field(default_factory=list)
    route_source: str = ""
    routing_success: bool | None = None
    # 调用计数
    llm_call_count: int = 0
    embedding_call_count: int = 0
    retrieval_count: int = 0
    jev_call_count: int = 0
    agent_call_count: int = 0
    # 耗时拆分（毫秒）
    total_latency_ms: int = 0
    retrieval_latency_ms: int = 0
    jev_latency_ms: int = 0
    agent_latency_ms: int = 0
    llm_latency_ms: int = 0
    # 真实费用（仅当接口返回时才有值，否则 None）
    jev_cost_usd: float | None = None
    # 实际送入模型的证据文本（用于复核 evidence_support，可人工逐条稽核）
    retrieved_context: str = ""
    # 本次运行是否执行了检索链路：
    # 模式 A 恒为 False；B/C 在检索/编排返回后置 True。
    # 该标记决定「证据支撑度/来源正确性」是否适用（不适用记 None，而不是记 0）。
    retrieval_performed: bool = False
    # 诚实性标记
    data_origin: str = "actual"

    def to_dict(self) -> dict:
        return {
            "experiment_mode": self.mode,
            "question_id": self.question_id,
            "question": self.question,
            "answer": self.answer,
            "answer_status": self.answer_status,
            "error_type": self.error_type,
            "error_message": self.error_message,
            "retrieved_sources": list(self.retrieved_sources),
            "evidence_status": self.evidence_status,
            "selected_agent": (self.selected_agents[0] if self.selected_agents else None),
            "selected_agents": list(self.selected_agents),
            "route_source": self.route_source,
            "routing_success": self.routing_success,
            "llm_call_count": self.llm_call_count,
            "embedding_call_count": self.embedding_call_count,
            "retrieval_count": self.retrieval_count,
            "jev_call_count": self.jev_call_count,
            "agent_call_count": self.agent_call_count,
            "total_latency_ms": self.total_latency_ms,
            "retrieval_latency_ms": self.retrieval_latency_ms,
            "jev_latency_ms": self.jev_latency_ms,
            "agent_latency_ms": self.agent_latency_ms,
            "llm_latency_ms": self.llm_latency_ms,
            "jev_cost_usd": self.jev_cost_usd,
            "retrieved_context": self.retrieved_context,
            "retrieval_performed": self.retrieval_performed,
            "data_origin": self.data_origin,
        }


class _CountingLLM:
    """给 LLM 客户端套一层调用计数（不改变任何行为）。"""

    def __init__(self, client: LLMClient) -> None:
        self._client = client
        self.calls = 0

    def __getattr__(self, item: str) -> Any:
        return getattr(self._client, item)

    @property
    def is_configured(self) -> bool:
        return bool(self._client.is_configured)

    def chat(self, messages, **kwargs):  # type: ignore[no-untyped-def]
        self.calls += 1
        return self._client.chat(messages, **kwargs)


def _as_messages(question: str, evidence: list | None, *, params: ModelParams):
    """构造提示词。

    模式 A 不带任何证据（`evidence=None`）——这正是「没有 RAG」的定义；
    模式 B/C 使用既有 `build_answer_messages`，与线上回答风格完全一致。
    与线上调用保持一致：提示词先产出 `(role, content)` 元组，再转 `ChatMessage`。
    """
    if evidence is None:
        return [
            ChatMessage(
                role="system",
                content=(
                    "你是高校校园事务咨询助手。请依据你已有的知识回答学生的问题。\n"
                    "如果无法确认，请直接说明不能确认。请用简体中文回答。"
                ),
            ),
            ChatMessage(role="user", content=question),
        ], "no_evidence"

    messages, _sections = build_answer_messages(
        question=question,
        evidence=evidence,
        evidence_status="sufficient",
        risk_level="low",
        # 模式 B 不做领域区分，标签固定为「综合事务」，避免把路由信息泄漏进对照组
        domain_label="综合事务",
    )
    return [ChatMessage(role=role, content=content) for role, content in messages], "with_evidence"


def run_direct_llm(
    case,  # type: ignore[no-untyped-def]
    *,
    client: LLMClient,
    params: ModelParams | None = None,
    trace: TraceJournal | None = None,
) -> ModeResult:
    """模式 A：问题 → LLM → 回答。

    **不允许**使用向量检索、RAG、Jev 或多智能体：本函数没有相关调用。
    """
    active = params or ModelParams()
    counted = _CountingLLM(client)
    result = ModeResult(mode=MODE_DIRECT_LLM, question_id=case.id, question=case.question)
    started = time.perf_counter()

    messages, _ = _as_messages(case.question, None, params=active)
    llm_started = time.perf_counter()
    if trace is not None:
        trace.emit("direct_llm", "started")
    try:
        response = counted.chat(
            messages, temperature=active.temperature, max_tokens=active.max_tokens, timeout=active.timeout
        )
    except LLMError as exc:
        result.answer_status = "failed"
        result.error_type = "MODEL_ERROR"
        result.error_message = str(exc)[:300]
        result.llm_call_count = counted.calls
        result.total_latency_ms = int((time.perf_counter() - started) * 1000)
        result.llm_latency_ms = int((time.perf_counter() - llm_started) * 1000)
        if trace is not None:
            trace.emit(
                "direct_llm", "failed", elapsed_ms=result.llm_latency_ms, details={"error": "MODEL_ERROR"}
            )
        return result

    result.answer = (response.content or "").strip()
    result.llm_latency_ms = int((time.perf_counter() - llm_started) * 1000)
    result.llm_call_count = counted.calls
    result.total_latency_ms = int((time.perf_counter() - started) * 1000)
    result.answer_status = "answered" if result.answer else "failed"
    if not result.answer:
        result.error_type = "MODEL_ERROR"
        result.error_message = "模型返回空内容"
    if trace is not None:
        trace.emit(
            "direct_llm",
            "succeeded" if result.answer else "failed",
            elapsed_ms=result.llm_latency_ms,
            details={"output_summary": public_summary(result.answer)},
        )
    return result


def run_rag(
    case,  # type: ignore[no-untyped-def]
    *,
    client: LLMClient,
    params: ModelParams | None = None,
    filters: RetrievalFilters | None = None,
    top_k: int | None = None,
    store=None,  # type: ignore[no-untyped-def]
    trace: TraceJournal | None = None,
) -> ModeResult:
    """模式 B：问题 → 检索 → 上下文 → LLM → 回答。

    **不允许**使用 Jev 与多智能体：本函数不引用路由提供者与 LangGraph 编排器。
    检索结果不足以回答时**如实拒答**（与线上策略一致），不强行生成。
    """
    active = params or ModelParams()
    counted = _CountingLLM(client)
    result = ModeResult(mode=MODE_RAG, question_id=case.id, question=case.question)
    started = time.perf_counter()

    retrieval_started = time.perf_counter()
    if trace is not None:
        trace.emit("retrieval", "started")
    embedding_before = _embedding_calls()
    try:
        outcome = retrieve(
            case.question,
            filters=filters or RetrievalFilters(),
            store=store,
            top_k=top_k,
            use_llm_rewrite=False,
        )
    except Exception as exc:  # 单题检索故障不能中断整场实验，按失败记录
        result.answer_status = "failed"
        result.error_type = "retrieval_error"
        result.error_message = f"{type(exc).__name__}: {exc}"[:300]
        result.total_latency_ms = int((time.perf_counter() - started) * 1000)
        if trace is not None:
            trace.emit("retrieval", "failed", details={"error": type(exc).__name__})
        logger.warning("模式 B 检索失败", extra=log_extra(question_id=case.id, error=type(exc).__name__))
        return result
    result.retrieval_latency_ms = int((time.perf_counter() - retrieval_started) * 1000)
    result.retrieval_count = 1
    result.embedding_call_count = max(0, _embedding_calls() - embedding_before)
    result.retrieval_performed = True
    result.evidence_status = outcome.evidence_status
    hits = list(outcome.top_hits)
    if trace is not None:
        trace.emit(
            "retrieval",
            "succeeded",
            elapsed_ms=result.retrieval_latency_ms,
            details={
                "evidence_status": outcome.evidence_status,
                "documents": [
                    {
                        "chunk_id": hit.chunk_id,
                        "title": public_summary(hit.title, limit=100),
                        "excerpt": public_summary(hit.content, limit=200),
                        "page_number": hit.page_number,
                        "source_url": public_source_url(hit.source_url),
                    }
                    for hit in hits
                ],
            },
        )
    result.retrieved_sources = list(dict.fromkeys(hit.title for hit in hits if hit.title))
    result.retrieved_chunks = [
        {
            "document_id": hit.document_id,
            "title": hit.title,
            "page_number": hit.page_number,
            "score": round(float(hit.score or 0.0), 4),
        }
        for hit in hits
    ]

    if not outcome.has_evidence:
        # 与线上策略一致：证据不足时如实拒答，不调用生成模型强行作答
        result.answer = INSUFFICIENT_ANSWER + build_insufficient_messages(
            case.question, outcome.evidence_note, "综合事务"
        )
        result.answer_status = "refused"
        result.total_latency_ms = int((time.perf_counter() - started) * 1000)
        if trace is not None:
            trace.emit("rag", "skipped", details={"reason": "证据不足，未调用生成模型"})
        return result

    messages, _ = _as_messages(case.question, hits_to_evidence(hits), params=active)
    evidence = hits_to_evidence(hits)
    result.retrieved_context = "\n\n".join(item.content for item in evidence)
    llm_started = time.perf_counter()
    if trace is not None:
        trace.emit("rag", "started")
    try:
        response = counted.chat(
            messages, temperature=active.temperature, max_tokens=active.max_tokens, timeout=active.timeout
        )
    except LLMError as exc:
        result.answer_status = "failed"
        result.error_type = "MODEL_ERROR"
        result.error_message = str(exc)[:300]
        result.llm_call_count = counted.calls
        result.llm_latency_ms = int((time.perf_counter() - llm_started) * 1000)
        result.total_latency_ms = int((time.perf_counter() - started) * 1000)
        if trace is not None:
            trace.emit("rag", "failed", elapsed_ms=result.llm_latency_ms, details={"error": "MODEL_ERROR"})
        return result

    result.answer = (response.content or "").strip()
    result.llm_latency_ms = int((time.perf_counter() - llm_started) * 1000)
    result.llm_call_count = counted.calls
    result.total_latency_ms = int((time.perf_counter() - started) * 1000)
    result.answer_status = "answered" if result.answer else "failed"
    if not result.answer:
        result.error_type = "MODEL_ERROR"
        result.error_message = "模型返回空内容"
    if trace is not None:
        trace.emit(
            "rag",
            "succeeded" if result.answer else "failed",
            elapsed_ms=result.llm_latency_ms,
            details={"output_summary": public_summary(result.answer)},
        )
    return result


class _ExperimentClient:
    """将实验参数应用于模式 C 的每一次普通 LLM 调用。"""

    def __init__(self, client: LLMClient, params: ModelParams) -> None:
        self._client = client
        self._params = params

    def chat(self, messages, **kwargs):  # type: ignore[no-untyped-def]
        kwargs.update(
            temperature=self._params.temperature,
            max_tokens=self._params.max_tokens,
            timeout=self._params.timeout,
        )
        return self._client.chat(messages, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client, name)


def run_multi_agent(
    case,  # type: ignore[no-untyped-def]
    *,
    db,  # type: ignore[no-untyped-def]
    user_id: int,
    client: LLMClient | None = None,
    params: ModelParams | None = None,
    top_k: int | None = None,
    route_provider: str | None = None,
    jev_calls_before: int = 0,
    jev_cost_before: float = 0.0,
    jev_cost_samples_before: int = 0,
    trace: TraceJournal | None = None,
) -> ModeResult:
    """模式 C：完整系统（Jev 路由 + 多智能体 + RAG + LLM）。

    直接复用线上编排链路 `QaService.orchestrate`，保证实验对象就是真实系统，
    而不是为实验另写一条「简化链路」。

    Jev 费用按**本次运行的增量**计算（`cost_usd_total` 是进程内累计值，
    直接取用会把「累计费用」当成「单次费用」，实验数据会成倍虚高）。
    """
    from app.agents.route_providers.hybrid_provider import HybridProvider
    from app.agents.route_providers.llm_provider import LlmProvider
    from app.models.qa import AnswerStatus
    from app.services.jev_circuit import get_jev_metrics
    from app.services.qa_service import QaService

    result = ModeResult(mode=MODE_MULTI_AGENT, question_id=case.id, question=case.question)
    started = time.perf_counter()

    experiment_client = _ExperimentClient(client or LLMClient(), params or ModelParams())
    selected_route = route_provider or settings.agent_route_provider
    if selected_route == "llm":
        provider = LlmProvider(client=experiment_client)
    elif selected_route == "hybrid":
        provider = HybridProvider(llm=LlmProvider(client=experiment_client))
    else:
        provider = selected_route
    service = QaService(db, experiment_client, route_provider=provider)
    try:
        if trace is None:
            outcome = service.orchestrate(user_id=user_id, question=case.question, top_k=top_k)
        else:
            outcome = service.orchestrate(user_id=user_id, question=case.question, top_k=top_k, trace=trace)
    except Exception as exc:  # 编排链路自身异常也要落到错误分类，而不是中断实验
        result.answer_status = "failed"
        result.error_type = "UNKNOWN_ERROR"
        result.error_message = f"{type(exc).__name__}: {exc}"[:300]
        result.total_latency_ms = int((time.perf_counter() - started) * 1000)
        logger.warning("模式 C 执行失败", extra=log_extra(question_id=case.id, error=type(exc).__name__))
        return result

    result.total_latency_ms = int((time.perf_counter() - started) * 1000)
    result.retrieval_performed = True
    result.answer = (outcome.answer or "").strip()
    result.evidence_status = outcome.evidence_status
    result.answer_status = "refused" if outcome.answer_status == AnswerStatus.REFUSED else "answered"

    route = outcome.route or {}
    result.selected_agents = list(route.get("agents") or [])
    result.route_source = str(route.get("source") or "")
    expected = list(getattr(case, "expected_agents", []) or [])
    if expected:
        result.routing_success = any(agent in result.selected_agents for agent in expected)

    result.retrieved_sources = list(dict.fromkeys(item.title for item in outcome.citations if item.title))
    result.retrieved_context = "\n\n".join((item.excerpt or "") for item in outcome.citations if item.excerpt)
    result.retrieved_chunks = [
        {
            "document_id": item.document_id,
            "title": item.title,
            "page_number": item.page_number,
            "score": round(float(item.score or 0.0), 4),
        }
        for item in outcome.citations
    ]

    runs = list(outcome.agent_runs or [])
    result.agent_call_count = sum(1 for item in runs if str(item.get("node", "")).endswith("_agent"))
    result.retrieval_latency_ms = int(outcome.retrieval_ms or 0)
    result.llm_latency_ms = int(outcome.generation_ms or 0)
    result.llm_call_count = int(outcome.llm_calls or 0)
    result.retrieval_count = sum(1 for item in runs if item.get("node") == "retrieve")
    # Jev 耗时：编排把路由耗时记在 route.elapsed_ms 上；仅当来源确实是 Jev 时计入
    if result.route_source in ("jev", "hybrid"):
        result.jev_latency_ms = int(route.get("elapsed_ms") or 0)

    metrics = get_jev_metrics().snapshot()
    result.jev_call_count = max(0, int(metrics["calls"]) - int(jev_calls_before))
    # 费用取本次增量：cost_usd_total 是进程内累计值，直接取用会成倍虚高。
    # 只有本次运行真的新增了带 usage 的样本时才给值，否则为空（不估算）。
    new_samples = int(metrics.get("cost_samples") or 0) - int(jev_cost_samples_before)
    if new_samples > 0:
        delta = float(metrics.get("cost_usd_total") or 0.0) - float(jev_cost_before)
        result.jev_cost_usd = round(max(0.0, delta), 8)
    return result


def run_case(
    case,  # type: ignore[no-untyped-def]
    *,
    mode: str,
    client: LLMClient,
    db=None,  # type: ignore[no-untyped-def]
    user_id: int | None = None,
    params: ModelParams | None = None,
    filters: RetrievalFilters | None = None,
    top_k: int | None = None,
    store=None,  # type: ignore[no-untyped-def]
    route_provider: str | None = None,
    trace: TraceJournal | None = None,
) -> ModeResult:
    """按模式执行一道题（统一入口，便于实验脚本与测试复用）。"""
    if mode == MODE_DIRECT_LLM:
        return run_direct_llm(case, client=client, params=params, trace=trace)
    if mode == MODE_RAG:
        return run_rag(
            case, client=client, params=params, filters=filters, top_k=top_k, store=store, trace=trace
        )
    if mode == MODE_MULTI_AGENT:
        if db is None or user_id is None:
            raise ValueError("模式 C 需要 db 与 user_id")
        before_calls = 0
        before_cost = 0.0
        before_samples = 0
        embedding_before = 0
        try:
            from app.services.jev_circuit import get_jev_metrics
            from app.vector.embedding import get_embedding_metrics

            snapshot = get_jev_metrics().snapshot()
            before_calls = int(snapshot.get("calls") or 0)
            before_cost = float(snapshot.get("cost_usd_total") or 0.0)
            before_samples = int(snapshot.get("cost_samples") or 0)
            embedding_before = int(get_embedding_metrics().snapshot()["calls"])
        except Exception:  # pragma: no cover - 统计不可用时不影响实验
            pass
        result = run_multi_agent(
            case,
            db=db,
            user_id=user_id,
            client=client,
            params=params,
            top_k=top_k,
            trace=trace,
            route_provider=route_provider,
            jev_calls_before=before_calls,
            jev_cost_before=before_cost,
            jev_cost_samples_before=before_samples,
        )
        result.embedding_call_count = max(0, _embedding_calls() - embedding_before)
        return result
    raise ValueError(f"未知的实验模式：{mode}")


def _embedding_calls() -> int:
    """当前进程累计的嵌入调用次数（统计不可用时返回 0）。"""
    try:
        from app.vector.embedding import get_embedding_metrics

        return int(get_embedding_metrics().snapshot()["calls"])
    except Exception:  # pragma: no cover
        return 0


__all__ = [
    "ALL_MODES",
    "MODE_DIRECT_LLM",
    "MODE_LABELS",
    "MODE_MULTI_AGENT",
    "MODE_RAG",
    "ModeResult",
    "ModelParams",
    "run_case",
    "run_direct_llm",
    "run_multi_agent",
    "run_rag",
]
