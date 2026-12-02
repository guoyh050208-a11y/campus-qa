"""校园问答编排服务：问题理解 → 检索 → 证据判定 → 基于证据生成 → 持久化。

阶段 5 起，本服务的执行内核由「线性 RAG 流程」升级为
**LangGraph 多智能体协同**（见 `app.agents.orchestrator`）：

    单领域简单问题 ─► 快速路径：检索 → 领域智能体生成 → 核验
    跨领域问题     ─► 协同路径：主控路由 → 多领域智能体并行 → 结果整合 → 核验

对外契约保持不变（`prepare` / `answer` / `stream_answer` 的签名与
SSE 事件协议、`qa_records` / `messages` / `qa_retrieval_refs` 的写入方式都不变），
因此历史会话与既有前端无需改动即可继续工作；新增字段（路由决策、节点记录、
核验结论）以可空字段追加，旧记录读取时按「无协同信息」处理。

职责：
1. 编排检索与生成（DeepSeek V4.1 Flash）；
2. **证据不足时拒绝推测**：直接返回固定答复，不调用模型，避免其自由发挥；
3. 流式生成：把编排过程中产生的过程状态实时回传，随后回传回答正文与结构化结果；
4. 保存会话、用户消息、助手消息、问答记录、检索日志与引用片段；
5. 模型不可用（超时/限流/熔断）时按配置降级，绝不编造内容。

隐私与安全：
- 问答记录只保存问题与回答文本，不保存模型隐藏推理内容；
- 节点记录只保存状态、耗时、命中的文档与核验结论；
- 检索日志只保存查询文本与统计指标，不保存用户身份信息（仅通过外键关联）。
"""

from __future__ import annotations

import queue
import re
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.agents.orchestrator import (
    AgentRuntime,
    CampusAgentGraph,
    OrchestrationResult,
    RunLimits,
    build_initial_state,
    to_orchestration_result,
)
from app.agents.route_providers import RouteProvider
from app.agents.state import (
    NODE_FINALIZE,
    NODE_LABELS,
)
from app.agents.state import (
    STATUS_AGGREGATING as STATUS_AGGREGATING,
)
from app.agents.state import (
    STATUS_DONE as STATUS_DONE,
)
from app.agents.state import (
    STATUS_ROUTING as STATUS_ROUTING,
)
from app.agents.state import (
    STATUS_UNDERSTANDING as STATUS_UNDERSTANDING,
)
from app.agents.state import (
    STATUS_VERIFYING as STATUS_VERIFYING,
)
from app.core.config import settings
from app.core.logging import get_logger, log_extra
from app.core.response import BizCode, BizError, ConflictError, NotFoundError
from app.models.qa import (
    AnswerStatus,
    Conversation,
    Message,
    MessageRole,
    QaRecord,
    QaRetrievalRef,
    RetrievalLog,
)
from app.repositories.conversation_repo import (
    CitationRepository,
    ConversationRepository,
    MessageRepository,
    QaRecordRepository,
    RetrievalLogRepository,
)
from app.services.llm_client import (
    ChatMessage,
    LLMCircuitOpenError,
    LLMClient,
    LLMError,
    LLMNotConfiguredError,
    LLMRateLimitError,
    LLMResponseError,
    LLMTimeoutError,
    get_llm_client,
)
from app.services.prompts import (
    HIGH_RISK_NOTICE,
    INSUFFICIENT_ANSWER,
    SECTION_CONCLUSION,
    SECTION_CONDITIONS,
    SECTION_MATERIALS,
    SECTION_ORDER,
    SECTION_RISKS,
    SECTION_STEPS,
    SECTION_TIME_PLACE,
    EvidenceItem,
    build_answer_messages,
    build_insufficient_messages,
    format_published_at,
    hits_to_evidence,
)
from app.services.qa_trace import TraceJournal, persist_without_interrupt
from app.services.retrieval_service import RetrievalFilters, RetrievalOutcome, retrieve
from app.vector.store import VectorHit

logger = get_logger(__name__)

# 过程状态回调：编排器每进入一个节点就回调一次（只含「正在做什么」）
StatusSink = Callable[[dict], None]

# 引用标记：[1] [2] 或 ［1］ 形式
_CITATION_PATTERN = re.compile(r"[\[［](\d{1,2})[\]］]")

# 前端展示用的过程状态在 app.agents.state 中统一定义（阶段 5 起由编排器产生，
# 例如「正在检索教务资料」「正在分派任务」），这里保留阶段 4 的同名常量，
# 供既有调用方与测试继续引用。
STATUS_RETRIEVING = "正在检索校园资料"
STATUS_GENERATING = "正在生成回答"


# =============================================================================
# 数据结构
# =============================================================================


@dataclass
class Citation:
    """一条引用来源。"""

    index: int
    chunk_id: int
    document_id: int
    title: str
    department: str
    category: str
    page_number: int
    heading: str
    version: str
    source_url: str
    published_at: int
    published_text: str
    effective_status: str
    excerpt: str
    score: float
    dense_similarity: float | None = None
    cited: bool = False

    @property
    def location(self) -> str:
        parts = []
        if self.heading:
            parts.append(self.heading)
        if self.page_number:
            parts.append(f"第 {self.page_number} 页")
        return " · ".join(parts)

    def to_dict(self) -> dict:
        return {
            "index": self.index,
            "chunk_id": self.chunk_id,
            "document_id": self.document_id,
            "title": self.title,
            "department": self.department,
            "category": self.category,
            "page_number": self.page_number,
            "heading": self.heading,
            "version": self.version,
            "source_url": self.source_url,
            "published_at": self.published_at,
            "published_text": self.published_text,
            "effective_status": self.effective_status,
            "excerpt": self.excerpt,
            "score": self.score,
            "dense_similarity": self.dense_similarity,
            "cited": self.cited,
        }


@dataclass
class AnswerSections:
    """结构化回答的小节。"""

    conclusion: str = ""
    conditions: str = ""
    steps: str = ""
    materials: str = ""
    time_place: str = ""
    risks: str = ""

    def to_dict(self) -> dict[str, str]:
        return {
            "conclusion": self.conclusion,
            "conditions": self.conditions,
            "steps": self.steps,
            "materials": self.materials,
            "time_place": self.time_place,
            "risks": self.risks,
        }

    @property
    def is_empty(self) -> bool:
        return not any(self.to_dict().values())


@dataclass
class PreparedAnswer:
    """生成前的准备结果。"""

    conversation_id: int
    qa_record_id: int
    question: str
    answer_status: str
    evidence_status: str
    evidence_note: str
    risk_level: str
    domain_label: str
    primary_domain: str | None
    is_multi_domain: bool
    citations: list[Citation] = field(default_factory=list)
    messages: list[tuple[str, str]] = field(default_factory=list)
    retrieval: RetrievalOutcome | None = None
    risk_notice: str = ""

    @property
    def can_generate(self) -> bool:
        return self.answer_status == AnswerStatus.ANSWERED and bool(self.messages)


@dataclass
class QaResult:
    """一次问答的完整结果（落库后返回给前端）。"""

    conversation_id: int
    qa_record_id: int
    message_id: int | None
    question: str
    answer: str
    answer_status: str
    evidence_status: str
    evidence_note: str
    risk_level: str
    risk_notice: str
    sections: AnswerSections
    citations: list[Citation]
    domains: list[str]
    primary_domain: str | None
    is_multi_domain: bool
    normalized_query: str
    rewrite_queries: list[str]
    retrieval_ms: int
    generation_ms: int
    total_ms: int
    llm_calls: int
    prompt_tokens: int
    completion_tokens: int
    model_name: str
    degraded: bool = False
    disclaimer: str = "请以学校最新正式通知为准。"
    # ---- 阶段 5：多智能体协同信息（历史记录缺失时为空，向后兼容）----
    route: dict = field(default_factory=dict)
    verification: dict = field(default_factory=dict)
    agent_runs: list[dict] = field(default_factory=list)
    fast_path: bool = True
    verify_ms: int = 0
    step_count: int = 0
    degraded_reasons: list[str] = field(default_factory=list)
    run_id: str = ""

    @property
    def is_cross_domain(self) -> bool:
        """`is_multi_domain` 的同义属性。

        对外 Schema 沿用阶段 4 的 `is_multi_domain` 字段名以保持兼容；
        编排层（`OrchestrationResult`）使用 `is_cross_domain` 表达同一含义，
        这里提供别名避免两处命名不一致造成误用。
        """
        return self.is_multi_domain

    def to_dict(self) -> dict:
        return {
            "conversation_id": self.conversation_id,
            "qa_record_id": self.qa_record_id,
            "message_id": self.message_id,
            "question": self.question,
            "answer": self.answer,
            "answer_status": self.answer_status,
            "evidence_status": self.evidence_status,
            "evidence_note": self.evidence_note,
            "risk_level": self.risk_level,
            "risk_notice": self.risk_notice,
            "sections": self.sections.to_dict(),
            "citations": [item.to_dict() for item in self.citations],
            "domains": self.domains,
            "primary_domain": self.primary_domain,
            "is_multi_domain": self.is_multi_domain,
            "normalized_query": self.normalized_query,
            "rewrite_queries": self.rewrite_queries,
            "retrieval_ms": self.retrieval_ms,
            "generation_ms": self.generation_ms,
            "verify_ms": self.verify_ms,
            "total_ms": self.total_ms,
            "llm_calls": self.llm_calls,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "model_name": self.model_name,
            "degraded": self.degraded,
            "degraded_reasons": self.degraded_reasons,
            "disclaimer": self.disclaimer,
            "route": self.route,
            "verification": self.verification,
            "agent_runs": self.agent_runs,
            "fast_path": self.fast_path,
            "step_count": self.step_count,
            "run_id": self.run_id,
        }


@dataclass
class StreamEvent:
    """SSE 事件。"""

    event: str
    data: dict


# =============================================================================
# 回答解析
# =============================================================================


def parse_sections(answer: str) -> AnswerSections:
    """从回答文本中解析出结构化小节。

    容忍模型输出的细微差异：小节标题不带 ###、全角冒号、标题后换行等。
    """
    sections = AnswerSections()
    if not answer.strip():
        return sections

    mapping = {
        SECTION_CONCLUSION: "conclusion",
        SECTION_CONDITIONS: "conditions",
        SECTION_STEPS: "steps",
        SECTION_MATERIALS: "materials",
        SECTION_TIME_PLACE: "time_place",
        SECTION_RISKS: "risks",
    }

    # 统一处理：先用「标题独立成行」的定位方式找到所有小节起点，
    # 再对每个小节的开头剥离多余的 #、冒号与空白。
    #
    # 注意：空白类必须排除换行（用 [ \t] 而不是 \s），
    # 否则 [#\s:：]* 会吞掉换行并跨行贪婪匹配，把整段解析成一个小节。
    heading_only = re.compile(
        r"^[# \t]*(?:" + "|".join(re.escape(item) for item in SECTION_ORDER) + r")[# \t]*$",
        re.MULTILINE,
    )
    inline_heading = re.compile(
        r"^[# \t]*(" + "|".join(re.escape(item) for item in SECTION_ORDER) + r")[ \t]*[:：][ \t]*",
        re.MULTILINE,
    )

    # 收集 (起点, 标题, 内容起点)
    found: list[tuple[int, str, int]] = []
    for match in inline_heading.finditer(answer):
        found.append((match.start(), match.group(1), match.end()))
    for match in heading_only.finditer(answer):
        heading_text = match.group(0).strip("# \t")
        if heading_text in mapping and not any(item[0] == match.start() for item in found):
            found.append((match.start(), heading_text, match.end()))

    if not found:
        # 模型未按格式输出：整体作为结论，避免信息丢失
        sections.conclusion = answer.strip()
        return sections

    found.sort(key=lambda item: item[0])
    for index, (_start, heading_text, content_start) in enumerate(found):
        end = found[index + 1][0] if index + 1 < len(found) else len(answer)
        # 标题与内容同行时已跳过冒号；独立成行时先剥掉行首冒号
        body = answer[content_start:end].lstrip(" \t:：").strip()
        field_name = mapping.get(heading_text)
        if field_name:
            setattr(sections, field_name, body)

    return sections


def extract_citation_indexes(answer: str, max_index: int) -> set[int]:
    """从回答中提取被引用的编号。"""
    found: set[int] = set()
    for match in _CITATION_PATTERN.finditer(answer):
        value = int(match.group(1))
        if 1 <= value <= max_index:
            found.add(value)
    return found


def build_citations(hits: list[VectorHit], answer: str) -> list[Citation]:
    """构造引用列表，并标记哪些编号在回答中被实际引用。"""
    items: list[EvidenceItem] = hits_to_evidence(hits)
    cited_indexes = extract_citation_indexes(answer, len(items))

    citations: list[Citation] = []
    for item in items:
        citations.append(
            Citation(
                index=item.index,
                chunk_id=item.chunk_id,
                document_id=item.document_id,
                title=item.title,
                department=item.department,
                category=item.category,
                page_number=item.page_number,
                heading=item.heading,
                version=item.version,
                source_url=item.source_url,
                published_at=item.published_at,
                published_text=format_published_at(item.published_at),
                effective_status=item.effective_status,
                excerpt=item.content[:400],
                score=item.score,
                dense_similarity=item.dense_similarity,
                cited=item.index in cited_indexes,
            )
        )
    # 被引用的排在前面，方便前端优先展示真正用到的来源
    citations.sort(key=lambda item: (not item.cited, item.index))
    return citations


# =============================================================================
# 服务
# =============================================================================


class QaService:
    """校园问答服务。"""

    def __init__(
        self,
        db: Session,
        client: LLMClient | None = None,
        *,
        route_provider: str | RouteProvider | None = None,
    ) -> None:
        self.db = db
        self.conversations = ConversationRepository(db)
        self.messages = MessageRepository(db)
        self.records = QaRecordRepository(db)
        self.retrieval_logs = RetrievalLogRepository(db)
        self.citations = CitationRepository(db)
        self.client = client or get_llm_client()
        # 阶段 5.5：路由提供者覆盖。
        # 普通学生接口**不会**传这个参数（只读后端配置）；
        # 只有管理员评测接口会显式传入，用于对照实验。
        self._route_provider = route_provider

    # ============================== 会话管理 ==============================

    def ensure_conversation(
        self, *, user_id: int, conversation_id: int | None, first_question: str
    ) -> Conversation:
        """获取或创建会话。"""
        if conversation_id is None:
            title = self._make_title(first_question)
            return self.conversations.create(Conversation(user_id=user_id, title=title, message_count=0))

        conversation = self.conversations.get_by_id(conversation_id, user_id=user_id)
        if conversation is None:
            raise NotFoundError("会话不存在或不属于当前用户")

        if int(conversation.message_count or 0) >= settings.qa_max_messages_per_conversation:
            raise ConflictError(
                f"当前会话消息数已达上限（{settings.qa_max_messages_per_conversation} 条），请新建会话"
            )
        return conversation

    @staticmethod
    def _make_title(question: str) -> str:
        """用问题前若干字生成会话标题。"""
        cleaned = re.sub(r"\s+", " ", question).strip()
        return cleaned[:30] if cleaned else "新会话"

    def list_conversations(self, user_id: int, params, keyword: str | None = None):  # type: ignore[no-untyped-def]
        return self.conversations.list_by_user(user_id, params, keyword=keyword)

    def get_conversation(self, user_id: int, conversation_id: int) -> Conversation:
        conversation = self.conversations.get_by_id(conversation_id, user_id=user_id)
        if conversation is None:
            raise NotFoundError("会话不存在或不属于当前用户")
        return conversation

    def rename_conversation(self, user_id: int, conversation_id: int, title: str) -> Conversation:
        conversation = self.get_conversation(user_id, conversation_id)
        cleaned = title.strip()
        if not cleaned:
            raise BizError("会话标题不能为空", BizCode.PARAM_ERROR, http_status=400)
        updated = self.conversations.rename(conversation, cleaned)
        self.db.commit()
        return updated

    def delete_conversation(self, user_id: int, conversation_id: int) -> dict:
        conversation = self.get_conversation(user_id, conversation_id)
        message_count = self.messages.count_by_conversation(conversation_id)
        self.conversations.soft_delete(conversation)
        self.db.commit()
        logger.info(
            "会话已删除",
            extra=log_extra(user_id=user_id, conversation_id=conversation_id, messages=message_count),
        )
        return {"conversation_id": conversation_id, "deleted_messages": message_count}

    def list_messages(self, user_id: int, conversation_id: int) -> list[dict]:
        """返回会话内的问答历史（含结构化回答、引用与协同节点记录）。"""
        self.get_conversation(user_id, conversation_id)
        messages = self.messages.list_by_conversation(conversation_id)
        records = {item.message_id: item for item in self.records.list_by_conversation(conversation_id)}

        # 检索日志按问答记录分组，用于回放「每个智能体命中了多少资料」
        logs_by_record: dict[int, list[RetrievalLog]] = {}
        for record_item in records.values():
            logs = self.retrieval_logs.list_by_qa_record(record_item.id)
            logs_by_record[record_item.id] = logs

        result: list[dict] = []
        for message in messages:
            item: dict = {
                "id": message.id,
                "role": message.role,
                "content": message.content,
                "created_at": message.created_at.isoformat() if message.created_at else None,
                "structured_content": message.structured_content,
            }
            record = records.get(message.id)
            if record is not None:
                item["qa_record_id"] = record.id
                item["evidence_status"] = record.evidence_status
                item["risk_level"] = record.risk_level
                # 阶段 5：历史会话同样可以回放路由决策与节点轨迹
                item["route"] = record.route_decision
                item["agent_runs"] = record.agent_runs or []
                item["verify_passed"] = record.verify_passed
                item["verify_notes"] = record.verify_notes or []
                item["retrieval_logs"] = [
                    {
                        "agent_name": log.agent_name,
                        "final_count": log.final_count,
                        "elapsed_ms": log.elapsed_ms,
                    }
                    for log in logs_by_record.get(record.id, [])
                ]
            result.append(item)
        return result

    def record_feedback(
        self, user_id: int, qa_record_id: int, rating: str, reason_code: str | None, comment: str | None
    ) -> dict:
        """记录点赞/点踩。同一用户对同一问答只保留一条反馈（可覆盖）。"""
        from app.models.qa import Feedback, FeedbackRating

        if rating not in FeedbackRating.ALL:
            raise BizError("反馈类型不合法", BizCode.PARAM_ERROR, http_status=400)

        record = self.records.get_by_id(qa_record_id)
        if record is None or record.user_id != user_id:
            raise NotFoundError("问答记录不存在")

        from app.repositories.conversation_repo import FeedbackRepository

        repo = FeedbackRepository(self.db)
        feedback = repo.get_by_record_and_user(qa_record_id, user_id)
        if feedback is None:
            feedback = Feedback(qa_record_id=qa_record_id, user_id=user_id, rating=rating)
        feedback.rating = rating
        feedback.reason_code = reason_code
        feedback.comment = comment
        repo.upsert(feedback)
        self.db.commit()
        return {"qa_record_id": qa_record_id, "rating": rating}

    def list_my_feedback(self, user_id: int, page: int, page_size: int) -> dict:
        """当前用户自己的反馈记录（分页）。

        只返回本人反馈，并附上被反馈问题的摘要与处理状态；
        管理员处理备注属于内部信息，不在此返回。
        """
        from app.models.qa import Feedback, QaRecord
        from app.repositories.pagination import PageParams, paginate

        params = PageParams(page=page, page_size=page_size)
        stmt = select(Feedback).where(Feedback.user_id == user_id).order_by(Feedback.id.desc())
        result = paginate(self.db, stmt, params)

        record_ids = [int(item.qa_record_id) for item in result.items]
        questions: dict[int, tuple[str, str]] = {}
        if record_ids:
            rows = self.db.execute(
                select(QaRecord.id, QaRecord.question, QaRecord.category).where(QaRecord.id.in_(record_ids))
            ).all()
            questions = {int(row.id): (row.question, row.category or "") for row in rows}

        items = []
        for item in result.items:
            question, category = questions.get(int(item.qa_record_id), ("", ""))
            items.append(
                {
                    "id": int(item.id),
                    "qa_record_id": int(item.qa_record_id),
                    "rating": item.rating,
                    "reason_code": item.reason_code,
                    "comment": item.comment,
                    "handled": bool(item.handled),
                    "handled_at": item.handled_at.isoformat() if item.handled_at else None,
                    "created_at": item.created_at.isoformat() if item.created_at else None,
                    "question": question,
                    "category": category,
                }
            )
        return {
            "items": items,
            "meta": {
                "page": result.page,
                "page_size": result.page_size,
                "total": result.total,
                "pages": result.pages,
            },
        }

    # ============================== 问答主流程 ==============================

    def prepare(
        self,
        *,
        user_id: int,
        question: str,
        conversation_id: int | None = None,
        filters: RetrievalFilters | None = None,
        use_llm_rewrite: bool = True,
        top_k: int | None = None,
    ) -> PreparedAnswer:
        """检索 + 证据判定 + 构造提示词，并写入问答记录（状态为进行中）。"""
        cleaned = (question or "").strip()
        if not cleaned:
            raise BizError("问题不能为空", BizCode.PARAM_ERROR, http_status=400)
        if len(cleaned) > 500:
            raise BizError("问题长度不能超过 500 字", BizCode.PARAM_ERROR, http_status=400)

        conversation = self.ensure_conversation(
            user_id=user_id, conversation_id=conversation_id, first_question=cleaned
        )

        # ---- 检索 ----
        outcome = retrieve(
            cleaned,
            filters=filters,
            use_llm_rewrite=use_llm_rewrite,
            top_k=top_k,
        )
        understanding = outcome.understanding

        answer_status = AnswerStatus.ANSWERED if outcome.has_evidence else AnswerStatus.REFUSED
        citations = build_citations(outcome.top_hits, answer="")
        evidence_items = hits_to_evidence(outcome.top_hits)

        history = self.messages.recent_pairs(conversation.id, turns=3)
        messages: list[tuple[str, str]] = []
        if answer_status == AnswerStatus.ANSWERED:
            messages, evidence_items = build_answer_messages(
                question=understanding.normalized_query,
                evidence=evidence_items,
                evidence_status=outcome.evidence_status,
                risk_level=understanding.risk_level,
                domain_label=understanding.domain_label,
                history=history,
            )

        # ---- 落库：问题消息 + 问答记录 + 检索日志 ----
        self.messages.create(
            Message(
                conversation_id=conversation.id,
                role=MessageRole.USER,
                content=cleaned,
                token_count=len(cleaned),
            )
        )
        record = self.records.create(
            QaRecord(
                user_id=user_id,
                conversation_id=conversation.id,
                request_id=None,
                question=cleaned,
                normalized_question=understanding.normalized_query,
                intent=understanding.primary_domain,
                category=understanding.primary_domain,
                risk_level=understanding.risk_level,
                is_cross_domain=understanding.is_multi_domain,
                route_agents=[],
                answer_status=answer_status,
                evidence_status=outcome.evidence_status,
                retrieval_ms=outcome.elapsed_ms,
                model_name=settings.llm_model,
            )
        )
        self.retrieval_logs.create(
            RetrievalLog(
                qa_record_id=record.id,
                agent_name=understanding.primary_domain,
                query_text=understanding.normalized_query[:500],
                filters=filters.as_log_dict() if filters else None,
                dense_top_k=len(outcome.dense_hits),
                sparse_top_k=len(outcome.sparse_hits),
                fused_count=len(outcome.fused_hits),
                final_count=len(outcome.top_hits),
                rerank_used=settings.rerank_enabled,
                elapsed_ms=outcome.elapsed_ms,
            )
        )
        self.db.commit()

        return PreparedAnswer(
            conversation_id=conversation.id,
            qa_record_id=record.id,
            question=cleaned,
            answer_status=answer_status,
            evidence_status=outcome.evidence_status,
            evidence_note=outcome.evidence_note,
            risk_level=understanding.risk_level,
            domain_label=understanding.domain_label,
            primary_domain=understanding.primary_domain,
            is_multi_domain=understanding.is_multi_domain,
            citations=citations,
            messages=messages,
            retrieval=outcome,
            risk_notice=HIGH_RISK_NOTICE if understanding.risk_level == "high" else "",
        )

    # ============================== 阶段 5：多智能体编排 ==============================

    def orchestrate(
        self,
        *,
        user_id: int,
        question: str,
        conversation_id: int | None = None,
        filters: RetrievalFilters | None = None,
        use_llm_rewrite: bool = True,
        top_k: int | None = None,
        use_agents: bool = True,
        on_status: StatusSink | None = None,
        trace_enabled: bool = False,
        trace: TraceJournal | None = None,
    ) -> QaResult:
        """执行多智能体协同问答（非流式）。

        与阶段 4 的 `prepare + answer` 相比，这里把「检索 → 生成 → 核验」整条链路
        交给 LangGraph 状态图编排：单领域走快速路径，跨领域启动多个专业智能体。
        返回值结构与阶段 4 一致，并附带路由决策、节点记录与核验结论。
        """
        prepared = self._prepare_orchestration(
            user_id=user_id,
            question=question,
            conversation_id=conversation_id,
            filters=filters,
            use_llm_rewrite=use_llm_rewrite,
            top_k=top_k,
        )
        if trace is not None:
            trace.run_id = prepared["run_id"]
            trace.qa_record_id = prepared["qa_record_id"]
        elif trace_enabled:
            trace = TraceJournal(
                run_id=prepared["run_id"],
                qa_record_id=prepared["qa_record_id"],
                on_event=lambda event: persist_without_interrupt(prepared["qa_record_id"], event),
            )
        runtime, state = self._build_graph_runtime(
            prepared=prepared,
            user_id=user_id,
            conversation_id=conversation_id,
            question=question,
            filters=filters,
            top_k=top_k,
            use_llm_rewrite=use_llm_rewrite,
            on_status=on_status,
            trace=trace,
        )
        started = time.perf_counter()
        try:
            final_state = CampusAgentGraph(runtime).run(state)
        except Exception as exc:
            if trace is not None:
                trace.emit("answer", "failed", details={"error": type(exc).__name__})
            raise
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        result = to_orchestration_result(
            final_state,
            runtime=runtime,
            risk_notice=HIGH_RISK_NOTICE if prepared["risk_level"] == "high" else "",
        )
        try:
            answer = self._persist_orchestration(
                prepared=prepared,
                result=result,
                user_id=user_id,
                elapsed_ms=elapsed_ms,
                use_agents=use_agents,
            )
        except Exception as exc:
            if trace is not None:
                trace.emit("answer", "failed", elapsed_ms=elapsed_ms, details={"error": type(exc).__name__})
            raise
        if trace is not None:
            trace.emit(
                "answer",
                "succeeded" if answer.answer_status != AnswerStatus.FAILED else "failed",
                elapsed_ms=elapsed_ms,
                details={"citations": [item.chunk_id for item in answer.citations if item.cited]},
            )
        return answer

    def stream_orchestrate(
        self,
        *,
        user_id: int,
        question: str,
        conversation_id: int | None = None,
        filters: RetrievalFilters | None = None,
        use_llm_rewrite: bool = True,
        top_k: int | None = None,
        use_agents: bool = True,
    ) -> Iterator[StreamEvent]:
        """执行多智能体协同问答并流式回传过程状态。

        事件序列：status（简要状态）与 trace（真实节点事件）按执行顺序交错，
        最后是 chunk（回答正文）与 final（结构化结果）。

        实现要点：状态图在**后台线程**中执行，主线程通过队列边收状态边下发，
        因此用户能看到真实的分阶段进度，而不是长时间无响应；
        数据库写入始终发生在主线程（编排节点不访问数据库），避免会话串用。
        """
        prepared = self._prepare_orchestration(
            user_id=user_id,
            question=question,
            conversation_id=conversation_id,
            filters=filters,
            use_llm_rewrite=use_llm_rewrite,
            top_k=top_k,
        )

        # 说明：这里**不**发「已接收问题」这类占位状态。
        # 状态图的第一个节点（understand）会立即产生「正在识别问题」，
        # 早期实现额外发了占位状态，导致前端出现连续两条相同阶段。
        # 前端在收到第一条 status 之前会显示自己的「正在识别问题」默认文案。

        pending: queue.Queue = queue.Queue()
        box: dict = {}
        trace = TraceJournal(
            run_id=prepared["run_id"],
            qa_record_id=prepared["qa_record_id"],
            on_event=lambda event: (
                persist_without_interrupt(prepared["qa_record_id"], event),
                pending.put(StreamEvent(event="trace", data=event)),
            ),
        )
        runtime, state = self._build_graph_runtime(
            prepared=prepared,
            user_id=user_id,
            conversation_id=conversation_id,
            question=question,
            filters=filters,
            top_k=top_k,
            use_llm_rewrite=use_llm_rewrite,
            on_status=pending.put,
            trace=trace,
        )

        def worker() -> None:
            try:
                box["state"] = CampusAgentGraph(runtime).run(state)
            except Exception as exc:  # pragma: no cover - 兜底保护，正常流程不会走到
                box["error"] = exc

        started = time.perf_counter()
        thread = threading.Thread(target=worker, name="qa-agent-graph", daemon=True)
        thread.start()

        while True:
            timed_out = False
            try:
                payload = pending.get(timeout=0.2)
            except queue.Empty:
                timed_out = True
            if not timed_out:
                yield (
                    payload if isinstance(payload, StreamEvent) else StreamEvent(event="status", data=payload)
                )
            if not thread.is_alive() and pending.empty():
                break

        thread.join(timeout=5)
        elapsed_ms = int((time.perf_counter() - started) * 1000)

        error = box.get("error")
        if error is not None or "state" not in box:
            reason = str(error) if error is not None else "编排未返回结果"
            logger.error("多智能体编排失败", extra=log_extra(error=reason), exc_info=error is not None)
            answer_text = INSUFFICIENT_ANSWER
            yield StreamEvent(
                event="status",
                data={"stage": STATUS_VERIFYING, "message": "处理过程异常，已返回可确认范围内的说明"},
            )
            for piece in _chunk_text(answer_text):
                yield StreamEvent(event="chunk", data={"content": piece})
            result = self._persist_failed_orchestration(
                prepared=prepared, user_id=user_id, reason=reason, elapsed_ms=elapsed_ms
            )
            trace.on_event = lambda event: persist_without_interrupt(prepared["qa_record_id"], event)
            yield StreamEvent(
                event="trace",
                data=trace.emit("answer", "failed", elapsed_ms=elapsed_ms, details={"error": "编排失败"}),
            )
            yield StreamEvent(event="final", data=result.to_dict())
            return

        final_state = box["state"]
        awaitable = to_orchestration_result(
            final_state,
            runtime=runtime,
            risk_notice=HIGH_RISK_NOTICE if prepared["risk_level"] == "high" else "",
        )

        # 事件顺序说明：
        # 节点状态（含「回答完成」）已经通过队列按顺序下发完毕，这里只补一条
        # 「正在输出回答正文」提示，然后下发正文分片与最终结构化结果。
        # `node` 用 NODE_FINALIZE，使前端能显示「结果落库」这一环节；
        # 不再重复发「正在核对答案依据」——核验是状态图节点，其状态已在前一阶段下发，
        # 重复下发会让前端的处理轨迹出现前后矛盾的顺序（实测出现过）。
        yield StreamEvent(
            event="status",
            data={
                "stage": STATUS_GENERATING,
                "node": NODE_FINALIZE,
                "label": NODE_LABELS[NODE_FINALIZE],
                "message": f"已依据 {len(awaitable.hits)} 条资料生成回答，正在输出正文",
                "citations": len(awaitable.hits),
                "verify_passed": awaitable.verification.get("passed"),
            },
        )
        for piece in _chunk_text(awaitable.answer_text):
            yield StreamEvent(event="chunk", data={"content": piece})

        try:
            result = self._persist_orchestration(
                prepared=prepared,
                result=awaitable,
                user_id=user_id,
                elapsed_ms=elapsed_ms,
                use_agents=use_agents,
            )
        except Exception as exc:
            trace.on_event = lambda event: persist_without_interrupt(prepared["qa_record_id"], event)
            yield StreamEvent(
                event="trace",
                data=trace.emit(
                    "answer", "failed", elapsed_ms=elapsed_ms, details={"error": type(exc).__name__}
                ),
            )
            raise
        trace.on_event = lambda event: persist_without_interrupt(prepared["qa_record_id"], event)
        yield StreamEvent(
            event="trace",
            data=trace.emit(
                "answer",
                "succeeded" if result.answer_status != AnswerStatus.FAILED else "failed",
                elapsed_ms=elapsed_ms,
                details={"citations": [item.chunk_id for item in result.citations if item.cited]},
            ),
        )
        yield StreamEvent(event="final", data=result.to_dict())

    # ------------------------------------------------------------------
    # 编排辅助
    # ------------------------------------------------------------------

    def _prepare_orchestration(
        self,
        *,
        user_id: int,
        question: str,
        conversation_id: int | None,
        filters: RetrievalFilters | None,
        use_llm_rewrite: bool,
        top_k: int | None,
    ) -> dict:
        """校验问题、确保会话存在，并预先创建问答记录。

        问答记录在编排开始前创建，因此即使生成阶段失败也留有可追溯的记录。
        """
        cleaned = (question or "").strip()
        if not cleaned:
            raise BizError("问题不能为空", BizCode.PARAM_ERROR, http_status=400)
        if len(cleaned) > 500:
            raise BizError("问题长度不能超过 500 字", BizCode.PARAM_ERROR, http_status=400)

        conversation = self.ensure_conversation(
            user_id=user_id, conversation_id=conversation_id, first_question=cleaned
        )
        history = self.messages.recent_pairs(conversation.id, turns=3)

        message = self.messages.create(
            Message(
                conversation_id=conversation.id,
                role=MessageRole.USER,
                content=cleaned,
                token_count=len(cleaned),
            )
        )
        run_id = str(uuid4())
        record = self.records.create(
            QaRecord(
                user_id=user_id,
                conversation_id=conversation.id,
                request_id=None,
                run_id=run_id,
                question=cleaned,
                normalized_question=cleaned[:500],
                answer_status=AnswerStatus.ANSWERED,
                model_name=settings.llm_model,
            )
        )
        self.db.commit()

        return {
            "conversation_id": conversation.id,
            "qa_record_id": record.id,
            "run_id": run_id,
            "message_id": message.id,
            "question": cleaned,
            "history": history,
            "risk_level": "low",
            "filters": filters or RetrievalFilters(),
            "top_k": top_k,
            "use_llm_rewrite": use_llm_rewrite,
        }

    def _build_graph_runtime(
        self,
        *,
        prepared: dict,
        user_id: int,
        conversation_id: int | None,
        question: str,
        filters: RetrievalFilters | None,
        top_k: int | None,
        use_llm_rewrite: bool,
        on_status: StatusSink | None,
        trace: TraceJournal | None = None,
    ) -> tuple[AgentRuntime, dict]:
        """构造运行时与入口状态。

        阶段 5.5：在这里构造**脱敏后的路由信封**，并读取请求级的路由提供者覆盖。

        隐私边界：`sanitize_query()` 是唯一入口。发给 Jev / DeepSeek 的文本
        都取自 `envelope.sanitized_query`；原始问题只用于落库与本地检索。
        """
        from app.agents.domain_agents import AGENT_PROFILES
        from app.core.context import get_request_id
        from app.services.privacy_filter import sanitize_query

        envelope = None
        if settings.privacy_filter_enabled:
            envelope = sanitize_query(
                question,
                request_id=get_request_id(),
                detected_risk=prepared.get("risk_level", "low"),
                available_agents=list(AGENT_PROFILES.keys()),
            ).envelope

        runtime = AgentRuntime(
            client=self.client,
            store=None,
            limits=RunLimits.from_settings(),
            base_filters=prepared.get("filters"),
            use_llm_rewrite=use_llm_rewrite,
            adaptive_simple_rag=settings.agent_adaptive_simple_rag_enabled,
            history_loader=None,
            status_sink=on_status,
            trace=trace,
            route_provider=self._route_provider,
            routing_envelope=envelope,
        )
        state = build_initial_state(
            question=question,
            user_id=user_id,
            conversation_id=prepared["conversation_id"],
            qa_record_id=prepared["qa_record_id"],
            history=prepared.get("history") or [],
            base_filters=prepared.get("filters"),
            top_k=top_k,
            use_llm_rewrite=use_llm_rewrite,
        )
        return runtime, state

    def _log_retrieval(
        self,
        *,
        qa_record_id: int,
        result: OrchestrationResult,
        filters: RetrievalFilters | None,
    ) -> None:
        """按智能体分别写入检索日志，指标与阶段 4 保持同一含义。"""
        repo = self.retrieval_logs
        route_agents = list(result.route.get("agents") or []) or ["master"]
        per_agent_ms = result.retrieval_ms // len(route_agents) if result.retrieval_ms else 0
        for agent_name in route_agents:
            hits = [item for item in result.agent_runs if item.get("agent") == agent_name]
            document_count = sum(int(item.get("document_count") or 0) for item in hits)
            repo.create(
                RetrievalLog(
                    qa_record_id=qa_record_id,
                    agent_name=agent_name,
                    query_text=(result.normalized_query or "")[:500],
                    filters=filters.as_log_dict() if filters else None,
                    dense_top_k=document_count,
                    sparse_top_k=document_count,
                    fused_count=document_count,
                    final_count=len(result.hits),
                    rerank_used=settings.rerank_enabled,
                    elapsed_ms=per_agent_ms,
                )
            )

    def _persist_orchestration(
        self,
        *,
        prepared: dict,
        result: OrchestrationResult,
        user_id: int,
        elapsed_ms: int,
        use_agents: bool,
    ) -> QaResult:
        """把编排结果写入消息、问答记录与引用片段。"""
        answer_text = result.answer_text or INSUFFICIENT_ANSWER
        # 编排器给出的分节以中文小节标题为键（与提示词、前端展示一致），
        # 这里统一转换为 AnswerSections 的英文字段名；缺失或为空时回退到文本解析。
        sections = _to_answer_sections(result.sections) or parse_sections(answer_text)

        citations = build_citations(result.hits, answer_text)
        verification = dict(result.verification or {})
        verify_passed = verification.get("passed")
        verify_notes = [item.get("message", "") for item in verification.get("issues", [])]
        primary_domain = result.primary_domain or (result.domains[0] if result.domains else None)

        structured = {
            **sections.to_dict(),
            "run_id": prepared["run_id"],
            "evidence_status": result.evidence_status,
            "risk_level": result.risk_level,
            "risk_notice": result.risk_notice,
            "degraded": result.degraded,
            "citation_count": len(citations),
            "cited_count": sum(1 for item in citations if item.cited),
            "domains": result.domains,
            "is_cross_domain": result.is_cross_domain,
            "fast_path": result.fast_path,
            "route": result.route,
            "verification": verification,
            "agent_runs": result.agent_runs,
        }

        message = self.messages.create(
            Message(
                conversation_id=prepared["conversation_id"],
                role=MessageRole.ASSISTANT,
                content=answer_text,
                structured_content=structured,
                token_count=len(answer_text),
            )
        )

        record = self.records.get_by_id(prepared["qa_record_id"])
        if record is not None:
            self.records.update(
                record,
                {
                    "message_id": message.id,
                    "answer": answer_text,
                    "answer_status": result.answer_status,
                    "normalized_question": (result.normalized_query or prepared["question"])[:500],
                    "intent": primary_domain,
                    "category": primary_domain,
                    "risk_level": result.risk_level,
                    "is_cross_domain": result.is_cross_domain,
                    "route_agents": list(result.route.get("agents") or []),
                    "route_decision": result.route,
                    "agent_runs": [
                        {
                            "node": item.get("node"),
                            "agent": item.get("agent"),
                            "status": item.get("status"),
                            "elapsed_ms": item.get("elapsed_ms"),
                            "document_count": item.get("document_count"),
                            "detail": item.get("detail"),
                        }
                        for item in result.agent_runs
                    ],
                    "agent_steps": result.step_count,
                    "evidence_status": result.evidence_status,
                    "verify_passed": verify_passed if isinstance(verify_passed, bool) else None,
                    "verify_notes": verify_notes or None,
                    "retrieval_ms": result.retrieval_ms,
                    "generation_ms": result.generation_ms,
                    "verify_ms": result.verify_ms,
                    "total_ms": elapsed_ms,
                    "llm_calls": result.llm_calls,
                    "model_name": settings.llm_model,
                },
            )

        refs = [
            QaRetrievalRef(
                qa_record_id=prepared["qa_record_id"],
                chunk_id=item.chunk_id,
                document_id=item.document_id,
                vector_id=str(item.chunk_id),
                score=item.score,
                rank=item.index,
                doc_title=item.title,
                department=item.department,
                page_number=item.page_number or None,
            )
            for item in citations
            if item.chunk_id > 0
        ]
        self.citations.replace_for_record(prepared["qa_record_id"], refs)

        self._log_retrieval(
            qa_record_id=prepared["qa_record_id"],
            result=result,
            filters=prepared.get("filters"),
        )

        conversation = self.conversations.get_by_id(prepared["conversation_id"])
        if conversation is not None:
            self.conversations.touch(conversation, message_delta=2)

        self.db.commit()

        logger.info(
            "多智能体问答完成",
            extra=log_extra(
                qa_record_id=prepared["qa_record_id"],
                conversation_id=prepared["conversation_id"],
                answer_status=result.answer_status,
                evidence_status=result.evidence_status,
                cross_domain=result.is_cross_domain,
                fast_path=result.fast_path,
                agents=result.route.get("agents", []),
                route_source=result.route.get("source"),
                verify_passed=verify_passed,
                verify_issues=len(verify_notes),
                steps=result.step_count,
                citations=len(citations),
                cited=sum(1 for item in citations if item.cited),
                degraded=result.degraded,
                retrieval_ms=result.retrieval_ms,
                generation_ms=result.generation_ms,
                verify_ms=result.verify_ms,
                total_ms=elapsed_ms,
                use_agents=use_agents,
            ),
        )

        return QaResult(
            conversation_id=prepared["conversation_id"],
            qa_record_id=prepared["qa_record_id"],
            run_id=prepared["run_id"],
            message_id=message.id,
            question=prepared["question"],
            answer=answer_text,
            answer_status=result.answer_status,
            evidence_status=result.evidence_status,
            evidence_note=result.evidence_note,
            risk_level=result.risk_level,
            risk_notice=result.risk_notice,
            sections=sections,
            citations=citations,
            domains=result.domains,
            primary_domain=primary_domain,
            is_multi_domain=result.is_cross_domain,
            normalized_query=result.normalized_query,
            rewrite_queries=result.rewrite_queries,
            retrieval_ms=result.retrieval_ms,
            generation_ms=result.generation_ms,
            total_ms=elapsed_ms,
            llm_calls=result.llm_calls,
            prompt_tokens=0,
            completion_tokens=0,
            model_name=settings.llm_model,
            degraded=result.degraded,
            route=result.route,
            verification=verification,
            agent_runs=result.agent_runs,
            fast_path=result.fast_path,
            verify_ms=result.verify_ms,
            step_count=result.step_count,
            degraded_reasons=result.degraded_reasons,
        )

    def _persist_failed_orchestration(
        self, *, prepared: dict, user_id: int, reason: str, elapsed_ms: int
    ) -> QaResult:
        """编排彻底失败时的落库：保留固定答复与失败原因，避免留下半条记录。"""
        answer_text = INSUFFICIENT_ANSWER
        sections = parse_sections(answer_text)
        verification = {
            "passed": False,
            "method": "skipped",
            "issues": [],
            "issue_count": 0,
            "note": reason[:500],
        }
        message = self.messages.create(
            Message(
                conversation_id=prepared["conversation_id"],
                role=MessageRole.ASSISTANT,
                content=answer_text,
                structured_content={
                    **sections.to_dict(),
                    "run_id": prepared["run_id"],
                    "degraded": True,
                    "verification": verification,
                },
                token_count=len(answer_text),
            )
        )
        record = self.records.get_by_id(prepared["qa_record_id"])
        if record is not None:
            self.records.update(
                record,
                {
                    "message_id": message.id,
                    "answer": answer_text,
                    "answer_status": AnswerStatus.FAILED,
                    "verify_passed": False,
                    "verify_notes": [reason[:200]],
                    "total_ms": elapsed_ms,
                },
            )
        conversation = self.conversations.get_by_id(prepared["conversation_id"])
        if conversation is not None:
            self.conversations.touch(conversation, message_delta=2)
        self.db.commit()

        return QaResult(
            conversation_id=prepared["conversation_id"],
            qa_record_id=prepared["qa_record_id"],
            run_id=prepared["run_id"],
            message_id=message.id,
            question=prepared["question"],
            answer=answer_text,
            answer_status=AnswerStatus.FAILED,
            evidence_status="insufficient",
            evidence_note="处理过程异常，未能完成检索与生成",
            risk_level="low",
            risk_notice="",
            sections=sections,
            citations=[],
            domains=[],
            primary_domain=None,
            is_multi_domain=False,
            normalized_query="",
            rewrite_queries=[],
            retrieval_ms=0,
            generation_ms=0,
            total_ms=elapsed_ms,
            llm_calls=0,
            prompt_tokens=0,
            completion_tokens=0,
            model_name=settings.llm_model,
            degraded=True,
            verification=verification,
            degraded_reasons=[reason[:200]],
        )

    # ------------------------------ 非流式生成 ------------------------------

    def answer(self, prepared: PreparedAnswer, *, user_id: int) -> QaResult:
        """基于证据的结构化回答（阶段 4 路径，保留用于回归对比与内部调用）。"""
        started = time.perf_counter()
        generation_ms = 0
        prompt_tokens = 0
        completion_tokens = 0
        llm_calls = 0
        degraded = False

        if not prepared.can_generate:
            answer_text = INSUFFICIENT_ANSWER + build_insufficient_messages(
                prepared.question, prepared.evidence_note, prepared.domain_label
            )
            answer_status = AnswerStatus.REFUSED
        else:
            answer_status = AnswerStatus.ANSWERED
            try:
                result = self.client.chat(
                    [ChatMessage(role=role, content=content) for role, content in prepared.messages]
                )
                answer_text = result.content
                generation_ms = result.elapsed_ms
                prompt_tokens = result.usage.prompt_tokens
                completion_tokens = result.usage.completion_tokens
                llm_calls = 1
            except (LLMTimeoutError, LLMCircuitOpenError, LLMError) as exc:
                if not settings.qa_allow_evidence_only_fallback:
                    raise BizError(f"模型服务暂时不可用：{exc}", BizCode.LLM_ERROR, http_status=503) from exc
                answer_text = self._fallback_answer(prepared)
                answer_status = AnswerStatus.FAILED
                degraded = True
                logger.warning(
                    "模型调用失败，已降级为证据摘要",
                    extra=log_extra(qa_record_id=prepared.qa_record_id, error=str(exc)),
                )

        total_ms = int((time.perf_counter() - started) * 1000)
        result = self._persist_answer(
            prepared,
            user_id=user_id,
            answer_text=answer_text,
            answer_status=answer_status,
            generation_ms=generation_ms,
            total_ms=total_ms,
            llm_calls=llm_calls,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            degraded=degraded,
        )
        return result

    # ------------------------------ 流式生成 ------------------------------

    def stream_answer(self, prepared: PreparedAnswer, *, user_id: int) -> Iterator[StreamEvent]:
        """流式生成回答。

        事件序列：
            status(检索完成) → status(生成中) → chunk* → final(结构化结果)
        证据不足时不调用模型，直接返回固定答复。
        """
        started = time.perf_counter()
        yield StreamEvent(
            event="status",
            data={
                "stage": STATUS_UNDERSTANDING,
                "message": f"已识别领域：{prepared.domain_label}",
                "domains": prepared.retrieval.understanding.domains if prepared.retrieval else [],
                "risk_level": prepared.risk_level,
                "evidence_status": prepared.evidence_status,
            },
        )

        if not prepared.can_generate:
            answer_text = INSUFFICIENT_ANSWER + build_insufficient_messages(
                prepared.question, prepared.evidence_note, prepared.domain_label
            )
            yield StreamEvent(
                event="status",
                data={
                    "stage": STATUS_VERIFYING,
                    "message": "未检索到可依据的资料，已停止生成并说明原因",
                },
            )
            # 固定答复也按段落流式输出，保持前端渲染一致
            for piece in _chunk_text(answer_text):
                yield StreamEvent(event="chunk", data={"content": piece})
            total_ms = int((time.perf_counter() - started) * 1000)
            result = self._persist_answer(
                prepared,
                user_id=user_id,
                answer_text=answer_text,
                answer_status=AnswerStatus.REFUSED,
                generation_ms=0,
                total_ms=total_ms,
                llm_calls=0,
                prompt_tokens=0,
                completion_tokens=0,
                degraded=False,
            )
            yield StreamEvent(event="final", data=result.to_dict())
            return

        yield StreamEvent(
            event="status",
            data={
                "stage": STATUS_RETRIEVING,
                "message": f"已找到 {len(prepared.citations)} 条相关资料，正在生成回答",
                "citations": len(prepared.citations),
            },
        )

        buffer: list[str] = []
        generation_started = time.perf_counter()
        degraded = False
        answer_status = AnswerStatus.ANSWERED
        llm_calls = 0

        try:
            for delta in self.client.chat_stream(
                [ChatMessage(role=role, content=content) for role, content in prepared.messages]
            ):
                if delta.content:
                    buffer.append(delta.content)
                    yield StreamEvent(event="chunk", data={"content": delta.content})
            llm_calls = 1
        except LLMNotConfiguredError as exc:
            yield StreamEvent(event="error", data={"message": str(exc), "code": int(BizCode.LLM_ERROR)})
            self._abort(prepared, str(exc))
            return
        except (LLMTimeoutError, LLMCircuitOpenError, LLMRateLimitError, LLMResponseError, LLMError) as exc:
            logger.warning(
                "流式生成失败",
                extra=log_extra(qa_record_id=prepared.qa_record_id, error=str(exc)),
            )
            if not settings.qa_allow_evidence_only_fallback:
                yield StreamEvent(
                    event="error",
                    data={"message": f"模型服务暂时不可用：{exc}", "code": int(BizCode.LLM_ERROR)},
                )
                self._abort(prepared, str(exc))
                return

            degraded = True
            answer_status = AnswerStatus.FAILED
            answer_text = self._fallback_answer(prepared)
            yield StreamEvent(
                event="status",
                data={
                    "stage": STATUS_VERIFYING,
                    "message": f"模型服务暂时不可用（{exc}），已改为返回检索到的资料原文",
                },
            )
            for piece in _chunk_text(answer_text):
                yield StreamEvent(event="chunk", data={"content": piece})
        else:
            answer_text = "".join(buffer).strip()
            if not answer_text:
                degraded = True
                answer_status = AnswerStatus.FAILED
                answer_text = self._fallback_answer(prepared)
                yield StreamEvent(
                    event="status",
                    data={"stage": STATUS_VERIFYING, "message": "模型未返回内容，已改为返回资料原文"},
                )
                for piece in _chunk_text(answer_text):
                    yield StreamEvent(event="chunk", data={"content": piece})

        generation_ms = int((time.perf_counter() - generation_started) * 1000)
        total_ms = int((time.perf_counter() - started) * 1000)

        yield StreamEvent(event="status", data={"stage": STATUS_VERIFYING, "message": "正在核对引用来源"})

        result = self._persist_answer(
            prepared,
            user_id=user_id,
            answer_text=answer_text,
            answer_status=answer_status,
            generation_ms=generation_ms,
            total_ms=total_ms,
            llm_calls=llm_calls,
            prompt_tokens=0,
            completion_tokens=0,
            degraded=degraded,
        )
        yield StreamEvent(event="final", data=result.to_dict())

    # ============================== 内部方法 ==============================

    def _fallback_answer(self, prepared: PreparedAnswer) -> str:
        """模型不可用时的降级回答：只展示检索到的资料原文，不做任何生成。"""
        lines = [
            "### 结论",
            "模型服务当前不可用，无法生成受证据约束的回答。以下列出与问题相关的资料原文，供你自行查阅。",
            "",
            "### 适用条件",
            "未能生成，请参考下方资料原文。",
            "",
            "### 办理步骤",
            "未能生成，请参考下方资料原文。",
            "",
            "### 所需材料",
            "未能生成，请参考下方资料原文。",
            "",
            "### 办理时间与地点",
            "未能生成，请参考下方资料原文。",
            "",
            "### 风险与注意事项",
            "以下内容为资料原文摘录，未经模型归纳，可能存在与当前问题不完全对应的部分。",
            "请以学校最新正式通知为准；如需准确答复，请稍后重试或咨询归口部门。",
            "",
            "### 资料原文",
        ]
        for item in prepared.citations:
            location = f"（{item.location}）" if item.location else ""
            lines.append(f"[{item.index}]《{item.title}》{location}")
            lines.append(item.excerpt)
            lines.append("")
        return "\n".join(lines).strip()

    def _persist_answer(
        self,
        prepared: PreparedAnswer,
        *,
        user_id: int,
        answer_text: str,
        answer_status: str,
        generation_ms: int,
        total_ms: int,
        llm_calls: int,
        prompt_tokens: int,
        completion_tokens: int,
        degraded: bool,
    ) -> QaResult:
        """保存助手消息、问答记录指标与引用片段。"""
        sections = parse_sections(answer_text)
        citations = build_citations(prepared.retrieval.top_hits if prepared.retrieval else [], answer_text)
        structured = {
            **sections.to_dict(),
            "evidence_status": prepared.evidence_status,
            "risk_level": prepared.risk_level,
            "risk_notice": prepared.risk_notice,
            "degraded": degraded,
            "citation_count": len(citations),
            "cited_count": sum(1 for item in citations if item.cited),
        }

        message = self.messages.create(
            Message(
                conversation_id=prepared.conversation_id,
                role=MessageRole.ASSISTANT,
                content=answer_text,
                structured_content=structured,
                token_count=len(answer_text),
            )
        )

        record = self.records.get_by_id(prepared.qa_record_id)
        if record is not None:
            self.records.update(
                record,
                {
                    "message_id": message.id,
                    "answer": answer_text,
                    "answer_status": answer_status,
                    "generation_ms": generation_ms,
                    "total_ms": total_ms,
                    "llm_calls": llm_calls,
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "verify_passed": None,
                    "verify_notes": None,
                },
            )

        refs = [
            QaRetrievalRef(
                qa_record_id=prepared.qa_record_id,
                chunk_id=item.chunk_id,
                document_id=item.document_id,
                vector_id=str(item.chunk_id),
                score=item.score,
                rank=item.index,
                doc_title=item.title,
                department=item.department,
                page_number=item.page_number or None,
            )
            for item in citations
            # 防御：分块主键无效时跳过引用写入，避免外键失败导致整次问答落库失败
            if item.chunk_id > 0
        ]
        if len(refs) != len(citations):
            logger.warning(
                "存在无法关联的分块主键，已跳过对应引用",
                extra=log_extra(
                    qa_record_id=prepared.qa_record_id,
                    citations=len(citations),
                    saved=len(refs),
                ),
            )
        self.citations.replace_for_record(prepared.qa_record_id, refs)

        conversation = self.conversations.get_by_id(prepared.conversation_id)
        if conversation is not None:
            self.conversations.touch(conversation, message_delta=2)

        self.db.commit()

        logger.info(
            "问答完成",
            extra=log_extra(
                qa_record_id=prepared.qa_record_id,
                conversation_id=prepared.conversation_id,
                answer_status=answer_status,
                evidence_status=prepared.evidence_status,
                citations=len(citations),
                cited=sum(1 for item in citations if item.cited),
                degraded=degraded,
                retrieval_ms=prepared.retrieval.elapsed_ms if prepared.retrieval else 0,
                generation_ms=generation_ms,
                total_ms=total_ms,
            ),
        )

        return QaResult(
            conversation_id=prepared.conversation_id,
            qa_record_id=prepared.qa_record_id,
            message_id=message.id,
            question=prepared.question,
            answer=answer_text,
            answer_status=answer_status,
            evidence_status=prepared.evidence_status,
            evidence_note=prepared.evidence_note,
            risk_level=prepared.risk_level,
            risk_notice=prepared.risk_notice,
            sections=sections,
            citations=citations,
            domains=prepared.retrieval.understanding.domains if prepared.retrieval else [],
            primary_domain=prepared.primary_domain,
            is_multi_domain=prepared.is_multi_domain,
            normalized_query=(
                prepared.retrieval.understanding.normalized_query if prepared.retrieval else ""
            ),
            rewrite_queries=(prepared.retrieval.understanding.rewrite_queries if prepared.retrieval else []),
            retrieval_ms=prepared.retrieval.elapsed_ms if prepared.retrieval else 0,
            generation_ms=generation_ms,
            total_ms=total_ms,
            llm_calls=llm_calls,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            model_name=settings.llm_model,
            degraded=degraded,
        )

    def _abort(self, prepared: PreparedAnswer, reason: str) -> None:
        """生成彻底失败时记录状态，避免留下「半条」问答记录。"""
        record = self.records.get_by_id(prepared.qa_record_id)
        if record is not None:
            self.records.update(
                record,
                {"answer_status": AnswerStatus.FAILED, "answer": None, "verify_notes": [reason]},
            )
        self.db.commit()


def _chunk_text(text: str, size: int = 24) -> Iterator[str]:
    """把固定答复切分为小块，便于前端按流式渲染。"""
    for start in range(0, len(text), size):
        yield text[start : start + size]


# 便于测试与路由引用的重导出
__all__ = [
    "STATUS_DONE",
    "STATUS_GENERATING",
    "STATUS_RETRIEVING",
    "STATUS_UNDERSTANDING",
    "STATUS_VERIFYING",
    "AnswerSections",
    "Citation",
    "PreparedAnswer",
    "QaResult",
    "QaService",
    "StreamEvent",
    "build_citations",
    "extract_citation_indexes",
    "parse_sections",
]


# 中文小节标题 → AnswerSections 字段名
_SECTION_KEY_MAP = {
    SECTION_CONCLUSION: "conclusion",
    SECTION_CONDITIONS: "conditions",
    SECTION_STEPS: "steps",
    SECTION_MATERIALS: "materials",
    SECTION_TIME_PLACE: "time_place",
    SECTION_RISKS: "risks",
}


def _to_answer_sections(raw: dict | None) -> AnswerSections | None:
    """把编排器输出的分节（中文标题为键）转换为 `AnswerSections`。

    同时兼容键名本身就是英文字段名的情况；全部为空时返回 None，
    由调用方回退到 `parse_sections()`（从回答全文解析）。
    """
    if not raw:
        return None
    converted: dict[str, str] = {}
    for key, value in raw.items():
        field = _SECTION_KEY_MAP.get(str(key), str(key))
        if field in AnswerSections().to_dict():
            converted[field] = str(value or "").strip()
    if not converted or not any(converted.values()):
        return None
    return AnswerSections(**converted)
