"""问答与治理模型：会话、消息、问答记录、检索记录、反馈、审计日志、系统配置。"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    JSON,
    BigInteger,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import NOW_DEFAULT, Base, TimestampMixin


class MessageRole:
    """消息角色。只保存用户与助手两类可见消息，不落库模型隐藏推理。"""

    USER = "user"
    ASSISTANT = "assistant"

    ALL = (USER, ASSISTANT)


class RiskLevel:
    """风险等级，决定回答的谨慎程度与是否提示人工核验。"""

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"

    ALL = (LOW, MEDIUM, HIGH)


class EvidenceStatus:
    """证据充分性。"""

    SUFFICIENT = "sufficient"
    PARTIAL = "partial"
    INSUFFICIENT = "insufficient"

    ALL = (SUFFICIENT, PARTIAL, INSUFFICIENT)


class AnswerStatus:
    """回答状态：已生成 / 证据不足拒答 / 生成失败。"""

    ANSWERED = "answered"
    REFUSED = "refused"
    FAILED = "failed"

    ALL = (ANSWERED, REFUSED, FAILED)


class FeedbackRating:
    """反馈类型。"""

    LIKE = "like"
    DISLIKE = "dislike"

    ALL = (LIKE, DISLIKE)


class AuditAction:
    """需要留痕的关键操作。"""

    USER_REGISTER = "user.register"
    USER_LOGIN = "user.login"
    USER_LOGIN_FAILED = "user.login_failed"
    USER_LOGOUT = "user.logout"
    USER_REFRESH = "user.refresh_token"
    USER_PASSWORD_CHANGED = "user.password_changed"
    USER_PROFILE_UPDATED = "user.profile_updated"
    ADMIN_USER_STATUS_UPDATED = "admin.user_status_updated"
    ADMIN_USER_ROLES_UPDATED = "admin.user_roles_updated"
    ADMIN_USER_CREATED = "admin.user_created"
    DOCUMENT_UPLOADED = "document.uploaded"
    DOCUMENT_INDEXED = "document.indexed"
    DOCUMENT_STATUS_UPDATED = "document.status_updated"
    DOCUMENT_DELETED = "document.deleted"
    FEEDBACK_HANDLED = "feedback.handled"
    SYSTEM_CONFIG_UPDATED = "system.config_updated"

    ALL = (
        USER_REGISTER,
        USER_LOGIN,
        USER_LOGIN_FAILED,
        USER_LOGOUT,
        USER_REFRESH,
        USER_PASSWORD_CHANGED,
        USER_PROFILE_UPDATED,
        ADMIN_USER_STATUS_UPDATED,
        ADMIN_USER_ROLES_UPDATED,
        ADMIN_USER_CREATED,
        DOCUMENT_UPLOADED,
        DOCUMENT_INDEXED,
        DOCUMENT_STATUS_UPDATED,
        DOCUMENT_DELETED,
        FEEDBACK_HANDLED,
        SYSTEM_CONFIG_UPDATED,
    )


class Conversation(Base, TimestampMixin):
    """多轮对话会话。用户删除会话时级联删除消息与问答记录。"""

    __tablename__ = "conversations"
    __table_args__ = (
        Index("ix_conversations_user_id_updated_at", "user_id", "updated_at"),
        {"comment": "对话会话表"},
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, comment="用户 ID"
    )
    title: Mapped[str] = mapped_column(
        String(128), default="新会话", nullable=False, comment="会话标题，取首个问题前若干字"
    )
    # 会话级领域标签，便于按教务/奖助/宿舍筛选历史
    category: Mapped[str | None] = mapped_column(String(32), nullable=True, comment="主要涉及领域")
    message_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False, comment="消息条数")
    last_message_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="最近消息时间")
    is_deleted: Mapped[bool] = mapped_column(
        default=False, nullable=False, comment="软删除标记，便于审计追溯"
    )

    messages: Mapped[list[Message]] = relationship(
        back_populates="conversation",
        cascade="all, delete-orphan",
        lazy="noload",
        order_by="Message.id.asc()",
    )

    def __repr__(self) -> str:
        return f"<Conversation {self.id} user={self.user_id}>"


class Message(Base, TimestampMixin):
    """会话消息。只保存用户可见的问答文本与结构化回答，不保存模型思维链。"""

    __tablename__ = "messages"
    __table_args__ = (
        Index("ix_messages_conversation_id_created_at", "conversation_id", "created_at"),
        {"comment": "对话消息表"},
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    conversation_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False, comment="会话 ID"
    )
    role: Mapped[str] = mapped_column(String(16), nullable=False, comment="角色：user/assistant")
    content: Mapped[str] = mapped_column(Text, nullable=False, comment="消息正文")
    # 结构化回答：结论、适用条件、办理步骤、所需材料、风险提示等
    structured_content: Mapped[dict | None] = mapped_column(
        JSON, nullable=True, comment="结构化回答内容；用户消息为空"
    )
    token_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False, comment="令牌数估算")

    conversation: Mapped[Conversation] = relationship(back_populates="messages", lazy="noload")

    def __repr__(self) -> str:
        return f"<Message {self.id} {self.role}>"


class QaRecord(Base, TimestampMixin):
    """问答记录。字段按「可评测」设计，用于阶段 9 的三方案对比实验。

    隐私约束：不保存用户身份信息，仅保存 user_id 关联；不保存模型思维链。
    """

    __tablename__ = "qa_records"
    __table_args__ = (
        Index("ix_qa_records_user_id_created_at", "user_id", "created_at"),
        Index("ix_qa_records_category_risk_level", "category", "risk_level"),
        {"comment": "问答记录表"},
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, comment="提问用户"
    )
    conversation_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("conversations.id", ondelete="SET NULL"), nullable=True, comment="所属会话"
    )
    message_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("messages.id", ondelete="SET NULL"), nullable=True, comment="助手消息"
    )
    request_id: Mapped[str | None] = mapped_column(
        String(64), nullable=True, comment="请求追踪标识，与日志串联"
    )
    run_id: Mapped[str | None] = mapped_column(
        String(36), unique=True, nullable=True, comment="问答执行轨迹 ID；历史记录可为空"
    )

    question: Mapped[str] = mapped_column(Text, nullable=False, comment="用户原始问题")
    normalized_question: Mapped[str | None] = mapped_column(
        String(512), nullable=True, comment="规范化后的问题"
    )

    # 路由与编排信息
    intent: Mapped[str | None] = mapped_column(String(64), nullable=True, comment="意图标识")
    category: Mapped[str | None] = mapped_column(String(32), nullable=True, comment="领域分类")
    risk_level: Mapped[str] = mapped_column(
        String(16), default=RiskLevel.LOW, nullable=False, comment="风险等级"
    )
    is_cross_domain: Mapped[bool] = mapped_column(default=False, nullable=False, comment="是否跨领域问题")
    route_agents: Mapped[list | None] = mapped_column(JSON, nullable=True, comment="参与处理的智能体列表")
    agent_steps: Mapped[int] = mapped_column(Integer, default=0, nullable=False, comment="智能体步数")
    # 阶段 5：主控的结构化路由决策（领域、复杂度、分派结果、是否兜底）
    route_decision: Mapped[dict | None] = mapped_column(JSON, nullable=True, comment="主控结构化路由决策")
    # 阶段 5：各节点执行记录（状态、耗时、检索命中的文档、核验结论）。
    # 只保存过程元数据，不保存模型隐藏推理内容。
    agent_runs: Mapped[list | None] = mapped_column(JSON, nullable=True, comment="节点执行记录（不含思维链）")

    # 回答与生成指标
    answer: Mapped[str | None] = mapped_column(Text, nullable=True, comment="最终回答全文")
    answer_status: Mapped[str] = mapped_column(
        String(16), default=AnswerStatus.ANSWERED, nullable=False, comment="回答状态"
    )
    evidence_status: Mapped[str | None] = mapped_column(String(16), nullable=True, comment="证据充分性")
    verify_passed: Mapped[bool | None] = mapped_column(
        default=None, nullable=True, comment="答案核验是否通过"
    )
    verify_notes: Mapped[list | None] = mapped_column(
        JSON, nullable=True, comment="核验问题清单（不含思维链）"
    )

    # 性能指标
    retrieval_ms: Mapped[int] = mapped_column(Integer, default=0, nullable=False, comment="检索耗时")
    generation_ms: Mapped[int] = mapped_column(Integer, default=0, nullable=False, comment="生成耗时")
    verify_ms: Mapped[int] = mapped_column(Integer, default=0, nullable=False, comment="核验耗时")
    total_ms: Mapped[int] = mapped_column(Integer, default=0, nullable=False, comment="总耗时")
    llm_calls: Mapped[int] = mapped_column(Integer, default=0, nullable=False, comment="模型调用次数")
    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False, comment="输入令牌数")
    completion_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False, comment="输出令牌数")
    model_name: Mapped[str | None] = mapped_column(String(64), nullable=True, comment="使用的模型")

    refs: Mapped[list[QaRetrievalRef]] = relationship(
        back_populates="qa_record", cascade="all, delete-orphan", lazy="noload"
    )

    def __repr__(self) -> str:
        return f"<QaRecord {self.id} {self.category}>"


class QaTraceEvent(Base):
    """可回放的公开执行事件；不保存原始提示词和模型推理内容。"""

    __tablename__ = "qa_trace_events"
    __table_args__ = (
        UniqueConstraint("run_id", "sequence", name="uq_qa_trace_run_sequence"),
        Index("ix_qa_trace_record", "qa_record_id"),
        {"comment": "问答执行轨迹事件"},
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    qa_record_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("qa_records.id", ondelete="CASCADE"), nullable=False
    )
    run_id: Mapped[str] = mapped_column(String(36), nullable=False)
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    node_type: Mapped[str] = mapped_column(String(48), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    elapsed_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    details: Mapped[dict] = mapped_column(JSON, nullable=False)


class RetrievalLog(Base, TimestampMixin):
    """检索记录。一次问答可能有多次检索（跨领域时按子任务分别检索）。"""

    __tablename__ = "retrieval_logs"
    __table_args__ = (
        Index("ix_retrieval_logs_qa_record_id", "qa_record_id"),
        {"comment": "检索记录表"},
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    qa_record_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("qa_records.id", ondelete="CASCADE"), nullable=True, comment="问答记录"
    )
    agent_name: Mapped[str | None] = mapped_column(String(32), nullable=True, comment="发起检索的智能体")
    query_text: Mapped[str] = mapped_column(String(512), nullable=False, comment="检索查询文本")

    # 检索参数与结果统计（用于评测调参）
    filters: Mapped[dict | None] = mapped_column(JSON, nullable=True, comment="元数据过滤条件")
    dense_top_k: Mapped[int] = mapped_column(Integer, default=0, nullable=False, comment="稠密召回数")
    sparse_top_k: Mapped[int] = mapped_column(Integer, default=0, nullable=False, comment="稀疏召回数")
    fused_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False, comment="融合后条数")
    final_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False, comment="最终条数")
    rerank_used: Mapped[bool] = mapped_column(default=False, nullable=False, comment="是否启用重排")
    elapsed_ms: Mapped[int] = mapped_column(Integer, default=0, nullable=False, comment="检索耗时")

    def __repr__(self) -> str:
        return f"<RetrievalLog {self.id}>"


class QaRetrievalRef(Base, TimestampMixin):
    """问答引用的知识片段。回答的可追溯性由本表支撑。"""

    __tablename__ = "qa_retrieval_refs"
    __table_args__ = (
        UniqueConstraint("qa_record_id", "chunk_id", name="uq_qa_retrieval_refs_qa_record_id_chunk_id"),
        {"comment": "问答引用片段表"},
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    qa_record_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("qa_records.id", ondelete="CASCADE"), nullable=False, comment="问答记录"
    )
    chunk_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("document_chunks.id", ondelete="SET NULL"), nullable=True, comment="分块 ID"
    )
    document_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("documents.id", ondelete="SET NULL"), nullable=True, comment="文档 ID"
    )
    vector_id: Mapped[str | None] = mapped_column(String(64), nullable=True, comment="Milvus 主键")
    score: Mapped[float] = mapped_column(default=0.0, nullable=False, comment="最终得分")
    rank: Mapped[int] = mapped_column(Integer, default=0, nullable=False, comment="最终排序位次")
    # 引用快照：文档被替换后仍能解释当时依据的资料
    doc_title: Mapped[str | None] = mapped_column(String(255), nullable=True, comment="文档标题快照")
    department: Mapped[str | None] = mapped_column(String(64), nullable=True, comment="部门快照")
    page_number: Mapped[int | None] = mapped_column(Integer, nullable=True, comment="页码快照")

    qa_record: Mapped[QaRecord] = relationship(back_populates="refs", lazy="noload")

    def __repr__(self) -> str:
        return f"<QaRetrievalRef qa={self.qa_record_id} rank={self.rank}>"


class Feedback(Base, TimestampMixin):
    """用户对回答的反馈。点踩必须给出原因，便于定位检索或生成问题。"""

    __tablename__ = "feedbacks"
    __table_args__ = (
        UniqueConstraint("qa_record_id", "user_id", name="uq_feedbacks_qa_record_id_user_id"),
        {"comment": "回答反馈表"},
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    qa_record_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("qa_records.id", ondelete="CASCADE"), nullable=False, comment="问答记录"
    )
    user_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, comment="反馈用户"
    )
    rating: Mapped[str] = mapped_column(String(16), nullable=False, comment="like/dislike")
    # 点踩原因分类：资料过期、答非所问、来源不可信、信息不全、其他
    reason_code: Mapped[str | None] = mapped_column(String(32), nullable=True, comment="原因分类")
    comment: Mapped[str | None] = mapped_column(String(1000), nullable=True, comment="补充说明")
    # 处理状态，供管理端跟进
    handled: Mapped[bool] = mapped_column(default=False, nullable=False, comment="管理员是否已处理")
    handled_by: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, comment="处理人"
    )
    handled_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="处理时间")

    def __repr__(self) -> str:
        return f"<Feedback {self.id} {self.rating}>"


class AuditLog(Base):
    """审计日志。关键操作留痕，不记录任何密码、令牌与完整用户输入。"""

    __tablename__ = "audit_logs"
    __table_args__ = (
        Index("ix_audit_logs_actor_id_created_at", "actor_id", "created_at"),
        Index("ix_audit_logs_action_created_at", "action", "created_at"),
        {"comment": "审计日志表"},
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    actor_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, comment="操作人"
    )
    actor_username: Mapped[str | None] = mapped_column(String(64), nullable=True, comment="操作人名称快照")
    action: Mapped[str] = mapped_column(String(64), nullable=False, comment="操作编码")
    target_type: Mapped[str | None] = mapped_column(String(32), nullable=True, comment="对象类型")
    target_id: Mapped[str | None] = mapped_column(String(64), nullable=True, comment="对象 ID")
    detail: Mapped[dict | None] = mapped_column(JSON, nullable=True, comment="变更要点（已脱敏）")
    ip: Mapped[str | None] = mapped_column(String(64), nullable=True, comment="来源 IP")
    request_id: Mapped[str | None] = mapped_column(String(64), nullable=True, comment="请求追踪标识")
    result: Mapped[str] = mapped_column(
        String(16), default="success", nullable=False, comment="结果：success/failure"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=NOW_DEFAULT, nullable=False, comment="发生时间"
    )

    def __repr__(self) -> str:
        return f"<AuditLog {self.action} actor={self.actor_id}>"


class SystemConfig(Base, TimestampMixin):
    """系统配置项。模型、检索参数与系统提示词由管理端在此维护。

    出于安全考虑，密钥类配置（LLM_API_KEY 等）不落库，只从环境变量读取。
    """

    __tablename__ = "system_configs"
    __table_args__ = (
        Index("ix_system_configs_group_key", "group", "key"),
        {"comment": "系统配置表"},
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    group: Mapped[str] = mapped_column(
        String(32), nullable=False, comment="分组：model/retrieval/prompt/security"
    )
    key: Mapped[str] = mapped_column(String(64), nullable=False, comment="配置键")
    value: Mapped[str | None] = mapped_column(Text, nullable=True, comment="配置值（JSON 或纯文本）")
    # 非密钥配置默认落库；密钥类配置只读环境变量，禁止写库
    is_secret: Mapped[bool] = mapped_column(default=False, nullable=False, comment="是否密钥类，密钥不落库")
    description: Mapped[str] = mapped_column(String(255), default="", nullable=False, comment="说明")
    updated_by: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, comment="最后修改人"
    )
