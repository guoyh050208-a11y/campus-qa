"""问答相关 Schema。"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models.qa import FeedbackRating, RiskLevel


class QaFilters(BaseModel):
    """检索过滤条件（部门、分类、生效状态、发布时间）。"""

    categories: list[str] = Field(default_factory=list, max_length=8, description="业务分类")
    departments: list[str] = Field(default_factory=list, max_length=8, description="归口部门")
    effective_statuses: list[str] = Field(
        default_factory=list,
        max_length=8,
        description="生效状态；留空则只检索生效中的资料",
    )
    published_from: str | None = Field(default=None, max_length=10, description="发布起始日期 yyyy-MM-dd")
    published_to: str | None = Field(default=None, max_length=10, description="发布截止日期 yyyy-MM-dd")
    document_ids: list[int] = Field(default_factory=list, max_length=20, description="限定文档范围")
    include_inactive: bool = Field(default=False, description="是否包含停用/过期资料")


class AskRequest(BaseModel):
    """提问请求。"""

    question: str = Field(min_length=1, max_length=500, description="校园事务问题")
    conversation_id: int | None = Field(default=None, ge=1, description="续接的历史会话 ID")
    filters: QaFilters | None = Field(default=None, description="可选的检索过滤条件")
    top_k: int | None = Field(default=None, ge=1, le=20, description="返回的知识片段数")
    use_llm_rewrite: bool = Field(default=True, description="是否使用模型做查询改写（关闭可降低延迟与消耗）")
    use_agents: bool = Field(
        default=True,
        description=(
            "是否启用多智能体协同（阶段 5）："
            "开启后由主控路由决定走单领域快速路径还是跨领域协同；"
            "关闭则按单一智能体的快速路径处理。"
        ),
    )

    @field_validator("question")
    @classmethod
    def _strip_question(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("问题不能为空")
        return cleaned


class AgentRunOut(BaseModel):
    """一个节点的执行记录（状态、耗时、命中文档、核验结论）。

    只包含过程元数据，**不包含模型隐藏推理内容**。
    """

    node: str = Field(description="节点标识，如 academic_agent")
    agent: str = Field(default="", description="执行的智能体标识")
    label: str = Field(default="", description="节点中文名，如「教务智能体」")
    status: str = Field(default="", description="succeeded / degraded / skipped / failed")
    elapsed_ms: int = 0
    document_count: int = 0
    documents: list[dict] = Field(default_factory=list, description="命中的知识片段元数据")
    detail: str = Field(default="", description="面向管理端的一句话说明")
    llm_calls: int = 0
    step: int = 0
    started_offset_ms: int = 0


class RouteDecisionOut(BaseModel):
    """主控的结构化路由决策。"""

    domains: list[str] = Field(default_factory=list)
    primary_domain: str | None = None
    is_cross_domain: bool = False
    complexity: str = Field(default="simple", description="simple / complex")
    risk_level: str = RiskLevel.LOW
    agents: list[str] = Field(default_factory=list, description="参与处理的智能体")
    plans: list[dict] = Field(default_factory=list, description="下发给各智能体的子任务")
    source: str = Field(default="rule", description="rule / llm / fallback")
    confidence: float = 0.0
    reason: str = ""
    fallback_used: bool = Field(default=False, description="是否走了兜底路由")
    elapsed_ms: int = 0


class VerificationIssueOut(BaseModel):
    """一条核验发现。"""

    check: str = Field(description="evidence_coverage / freshness / condition_omission / unsupported_claim")
    check_label: str = ""
    severity: str = Field(default="warning", description="warning / error")
    message: str = ""
    evidence_indexes: list[int] = Field(default_factory=list)


class VerificationOut(BaseModel):
    """答案核验结论。"""

    passed: bool | None = Field(default=None, description="是否通过；null 表示因预算限制未执行")
    method: str = Field(default="rule", description="rule / rule+llm / skipped")
    issues: list[VerificationIssueOut] = Field(default_factory=list)
    issue_count: int = 0
    cited_count: int = 0
    citation_count: int = 0
    newest_published_at: int = 0
    elapsed_ms: int = 0
    note: str = ""


class AnswerSectionsOut(BaseModel):
    """结构化回答小节。"""

    conclusion: str = ""
    conditions: str = ""
    steps: str = ""
    materials: str = ""
    time_place: str = ""
    risks: str = ""


class CitationOut(BaseModel):
    """引用来源。"""

    index: int = Field(description="引用编号，与回答中的 [编号] 对应")
    chunk_id: int
    document_id: int
    title: str = ""
    department: str = ""
    category: str = ""
    page_number: int = 0
    heading: str = ""
    version: str = ""
    source_url: str = ""
    published_at: int = 0
    published_text: str = Field(default="", description="格式化后的发布日期")
    effective_status: str = ""
    excerpt: str = Field(default="", description="片段摘录，供前端预览")
    score: float = 0.0
    dense_similarity: float | None = None
    cited: bool = Field(default=False, description="回答中是否实际引用了该来源")


class AskResultOut(BaseModel):
    """问答结果。"""

    conversation_id: int
    qa_record_id: int
    run_id: str = Field(default="", description="执行轨迹 ID，用于断线后回放")
    message_id: int | None = None
    question: str
    answer: str = ""
    answer_status: str = Field(description="answered / refused / failed")
    evidence_status: str = Field(description="sufficient / partial / insufficient")
    evidence_note: str = ""
    risk_level: str = RiskLevel.LOW
    risk_notice: str = Field(default="", description="高风险问题的边界提示")
    sections: AnswerSectionsOut = Field(default_factory=AnswerSectionsOut)
    citations: list[CitationOut] = Field(default_factory=list)
    domains: list[str] = Field(default_factory=list)
    primary_domain: str | None = None
    is_multi_domain: bool = False
    normalized_query: str = ""
    rewrite_queries: list[str] = Field(default_factory=list)
    retrieval_ms: int = 0
    generation_ms: int = 0
    total_ms: int = 0
    llm_calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    model_name: str = ""
    degraded: bool = Field(default=False, description="是否因模型不可用而降级为资料原文")
    disclaimer: str = "请以学校最新正式通知为准。"
    # ---- 阶段 5：多智能体协同信息（历史记录缺失时为空）----
    route: RouteDecisionOut = Field(default_factory=RouteDecisionOut, description="主控路由决策")
    verification: VerificationOut = Field(default_factory=VerificationOut, description="答案核验结论")
    agent_runs: list[AgentRunOut] = Field(
        default_factory=list, description="各节点执行记录（状态/耗时/检索文档/核验结论）"
    )
    fast_path: bool = Field(default=True, description="是否走了单领域快速路径")
    verify_ms: int = 0
    step_count: int = 0
    degraded_reasons: list[str] = Field(default_factory=list, description="降级或受控终止的原因")


class TraceEventOut(BaseModel):
    run_id: str
    sequence: int
    node_type: str
    status: str
    timestamp: str
    elapsed_ms: int
    details: dict = Field(default_factory=dict)


class ConversationItem(BaseModel):
    """会话列表项。"""

    model_config = ConfigDict(from_attributes=True)

    id: int
    title: str
    category: str | None = None
    message_count: int = 0
    last_message_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class ConversationDetail(ConversationItem):
    """会话详情。"""

    is_deleted: bool = False


class MessageItem(BaseModel):
    """会话内的一条消息。"""

    id: int
    role: str
    content: str
    created_at: datetime | None = None
    structured_content: dict | None = None
    qa_record_id: int | None = None
    evidence_status: str | None = None
    risk_level: str | None = None
    # ---- 阶段 5：历史会话可回放协同轨迹（旧记录为空）----
    route: dict | None = None
    agent_runs: list[dict] = Field(default_factory=list)
    verify_passed: bool | None = None
    verify_notes: list[str] = Field(default_factory=list)
    retrieval_logs: list[dict] = Field(default_factory=list)


class RenameConversationRequest(BaseModel):
    """重命名会话。"""

    title: str = Field(min_length=1, max_length=128, description="新的会话标题")

    @field_validator("title")
    @classmethod
    def _strip_title(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("会话标题不能为空")
        return cleaned


class DeleteConversationRequest(BaseModel):
    """删除会话。"""

    confirm: bool = Field(description="删除操作需要显式确认")

    @field_validator("confirm")
    @classmethod
    def _must_confirm(cls, value: bool) -> bool:
        if not value:
            raise ValueError("删除操作需要显式确认（confirm=true）")
        return value


class FeedbackRequest(BaseModel):
    """回答反馈。"""

    rating: str = Field(description="like / dislike")
    reason_code: str | None = Field(
        default=None, max_length=32, description="点踩原因：outdated/wrong_source/incomplete/irrelevant/other"
    )
    comment: str | None = Field(default=None, max_length=1000, description="补充说明")

    @field_validator("rating")
    @classmethod
    def _check_rating(cls, value: str) -> str:
        cleaned = value.strip().lower()
        if cleaned not in FeedbackRating.ALL:
            raise ValueError(f"反馈类型必须是：{'/'.join(FeedbackRating.ALL)}")
        return cleaned


class QaServiceInfo(BaseModel):
    """问答服务运行信息（供自检与前端展示）。"""

    llm_model: str
    llm_configured: bool
    llm_base_url: str
    llm_temperature: float
    llm_timeout_seconds: int
    llm_reasoning_effort: str | None = None
    circuit: dict = Field(default_factory=dict)
    retrieval_final_top_k: int = 0
    retrieval_rrf_k: int = 0
    min_evidence_score: float = 0.0
    rerank_enabled: bool = False
    disclaimer: str = "请以学校最新正式通知为准。"
    # ---- 阶段 5：多智能体协同自检信息 ----
    agents: list[dict] = Field(default_factory=list, description="各专业智能体及其授权分类范围")
    agent_limits: dict = Field(default_factory=dict, description="步数/调用次数/超时/重试预算")
    simple_path_enabled: bool = True
    graph_nodes: list[str] = Field(default_factory=list)
    node_labels: dict = Field(default_factory=dict)
