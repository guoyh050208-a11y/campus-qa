"""管理端控制台 Schema：问答记录、反馈、审计日志、系统参数与运行统计。

隐私与安全约定：
- 问答记录**不返回**模型隐藏推理内容，只返回对外可见的回答、引用与过程元数据；
- 系统参数**不返回任何密钥**，只返回「是否已配置」与可公开的运行参数。
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

# =============================================================================
# 问答记录
# =============================================================================


class QaRecordItem(BaseModel):
    """问答记录列表项。"""

    model_config = ConfigDict(from_attributes=True)

    id: int
    user_id: int | None = None
    user_label: str = Field(default="", description="提问者显示名（姓名或用户名）")
    conversation_id: int | None = None
    request_id: str | None = None
    question: str
    category: str | None = None
    risk_level: str
    is_cross_domain: bool
    route_agents: list = Field(default_factory=list)
    answer_status: str
    evidence_status: str | None = None
    verify_passed: bool | None = None
    retrieval_ms: int
    generation_ms: int
    total_ms: int
    llm_calls: int
    model_name: str | None = None
    agent_steps: int = 0
    has_feedback: bool = False
    created_at: datetime


class QaRetrievalRefItem(BaseModel):
    """回答引用的知识片段。"""

    model_config = ConfigDict(from_attributes=True)

    id: int
    chunk_id: int | None = None
    document_id: int | None = None
    score: float
    rank: int
    doc_title: str | None = None
    department: str | None = None
    page_number: int | None = None


class QaRunItem(BaseModel):
    """节点执行记录（不含思维链）。"""

    node: str = ""
    label: str = ""
    status: str = ""
    elapsed_ms: int = 0
    llm_calls: int = 0
    detail: str = ""


class QaFeedbackItem(BaseModel):
    """反馈条目。"""

    model_config = ConfigDict(from_attributes=True)

    id: int
    rating: str
    reason_code: str | None = None
    comment: str | None = None
    handled: bool
    handled_at: datetime | None = None
    created_at: datetime


class QaRecordDetail(QaRecordItem):
    """问答记录详情：附带回答全文、引用、节点记录与反馈。"""

    answer: str | None = None
    normalized_question: str | None = None
    route_decision: dict | None = None
    verify_notes: list = Field(default_factory=list)
    refs: list[QaRetrievalRefItem] = Field(default_factory=list)
    runs: list[QaRunItem] = Field(default_factory=list)
    feedbacks: list[QaFeedbackItem] = Field(default_factory=list)


# =============================================================================
# 用户反馈
# =============================================================================


class FeedbackListItem(BaseModel):
    """反馈列表项（含被反馈的问题快照）。"""

    model_config = ConfigDict(from_attributes=True)

    id: int
    qa_record_id: int
    user_id: int | None = None
    user_label: str = ""
    rating: str
    reason_code: str | None = None
    comment: str | None = None
    handled: bool
    handled_by: int | None = None
    handled_at: datetime | None = None
    created_at: datetime
    question: str = ""
    category: str = ""


class FeedbackHandleRequest(BaseModel):
    """标记反馈已处理。"""

    handled: bool = True
    note: str | None = Field(default=None, max_length=255, description="处理说明，写入审计日志")


class FeedbackSummary(BaseModel):
    """反馈统计。"""

    total: int
    like: int
    dislike: int
    handled: int
    unhandled: int
    satisfaction_rate: float
    by_reason: list[dict] = Field(default_factory=list)


# =============================================================================
# 审计日志
# =============================================================================


class AuditLogItem(BaseModel):
    """审计日志条目。"""

    model_config = ConfigDict(from_attributes=True)

    id: int
    actor_id: int | None = None
    actor_username: str | None = None
    action: str
    target_type: str | None = None
    target_id: str | None = None
    detail: dict | None = None
    ip: str | None = None
    request_id: str | None = None
    result: str
    created_at: datetime


# =============================================================================
# 系统参数
# =============================================================================


class ConfigGroup(BaseModel):
    """一组配置项。"""

    group: str
    label: str
    items: list[dict] = Field(default_factory=list, description="[{key,label,value,note}]")


class SecretStatus(BaseModel):
    """密钥配置状态。只暴露「是否已配置」，绝不返回值。"""

    key: str
    label: str
    configured: bool


class SystemConfigSnapshot(BaseModel):
    """系统运行参数快照（脱敏）。"""

    app_env: str
    app_version: str
    groups: list[ConfigGroup] = Field(default_factory=list)
    secrets: list[SecretStatus] = Field(default_factory=list)
    components: list[dict] = Field(default_factory=list, description="依赖组件健康状态")


# =============================================================================
# 运行统计
# =============================================================================


class StatsOverview(BaseModel):
    """检索与模型运行统计（全部来自真实数据表）。"""

    generated_at: datetime
    knowledge: dict
    qa: dict
    retrieval: dict
    feedback: FeedbackSummary
    conversations: dict
    verification: dict
    agents: list[dict] = Field(default_factory=list)
    route_sources: list[dict] = Field(default_factory=list)
    answer_statuses: list[dict] = Field(default_factory=list)
    evidence_statuses: list[dict] = Field(default_factory=list)
    categories: list[dict] = Field(default_factory=list)
    risk_levels: list[dict] = Field(default_factory=list)
    recent_questions: list[dict] = Field(default_factory=list)


class CatalogSnapshot(BaseModel):
    """分类与部门目录（含真实文档数量）。"""

    categories: list[dict] = Field(default_factory=list, description="[{code,label,total,active,inactive}]")
    departments: list[dict] = Field(default_factory=list, description="[{name,total,active,inactive}]")
    effective_statuses: list[dict] = Field(default_factory=list)
    index_statuses: list[dict] = Field(default_factory=list)
