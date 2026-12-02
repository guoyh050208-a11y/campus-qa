"""检索相关 Schema。

`RetrievalPreviewHit` / `RetrievalPreviewResult` 定义在此模块（而不是 document.py），
避免 document 与 retrieval 之间的循环导入。
"""

from __future__ import annotations

from pydantic import BaseModel, Field, field_validator

from app.core.config import settings
from app.models.qa import EvidenceStatus


class RetrievalPreviewHit(BaseModel):
    """检索预览命中项。"""

    chunk_id: int
    document_id: int
    score: float = Field(description="RRF 融合得分（仅反映名次，不是相似度）")
    rank: int
    channel: str = Field(default="", description="命中的召回通道：dense/sparse/dense+sparse")
    content: str = ""
    title: str = ""
    department: str = ""
    category: str = ""
    page_number: int = 0
    heading: str = ""
    effective_status: str = ""
    version: str = ""
    source_url: str = ""
    published_at: int = Field(default=0, description="发布日期，格式 yyyymmdd；0 表示未知")
    dense_similarity: float | None = Field(default=None, description="稠密余弦相似度，用于判断语义相关性")


class RetrievalPreviewRequest(BaseModel):
    """检索预览请求。"""

    query: str = Field(min_length=1, max_length=500, description="检索内容")
    category: str | None = Field(default=None, max_length=32, description="按业务类别过滤")
    department: str | None = Field(default=None, max_length=64, description="按归口部门过滤")
    effective_statuses: list[str] = Field(
        default_factory=list, description="按生效状态过滤；留空则只检索生效中的资料"
    )
    published_from: str | None = Field(default=None, max_length=10, description="发布起始日期 yyyy-MM-dd")
    published_to: str | None = Field(default=None, max_length=10, description="发布截止日期 yyyy-MM-dd")
    document_id: int | None = Field(default=None, ge=1, description="限定在某份文档内检索")
    include_inactive: bool = Field(
        default=False, description="是否包含已停用/过期资料（默认否，正常回答不应命中）"
    )
    use_llm_rewrite: bool = Field(
        default=False, description="是否使用模型做查询改写（管理端调试默认关闭，避免额外消耗）"
    )
    final_top_k: int | None = Field(default=None, ge=1, le=50, description="融合后返回条数")

    @field_validator("query")
    @classmethod
    def _strip_query(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("检索内容不能为空")
        return cleaned


class RetrievalPreviewResult(BaseModel):
    """检索预览结果：展示问题理解、三个阶段命中与证据充分性，便于验证召回质量。"""

    query: str = Field(description="规范化后的问题")
    filter_expr: str = ""
    normalized_query: str = ""
    rewrite_queries: list[str] = Field(default_factory=list, description="改写后的检索式")
    rewrite_source: str = Field(default="rule", description="改写来源：rule / llm")
    domains: list[str] = Field(default_factory=list)
    primary_domain: str | None = None
    risk_level: str = "low"
    is_multi_domain: bool = False
    evidence_status: str = Field(default=EvidenceStatus.INSUFFICIENT, description="证据充分性")
    evidence_note: str = ""
    dense_hits: list[RetrievalPreviewHit] = Field(default_factory=list)
    sparse_hits: list[RetrievalPreviewHit] = Field(default_factory=list)
    fused_hits: list[RetrievalPreviewHit] = Field(default_factory=list)
    elapsed_ms: int = 0
    dense_ms: int = 0
    sparse_ms: int = 0


class RetrievalConfigInfo(BaseModel):
    """当前检索参数（管理端展示）。"""

    dense_top_k: int = Field(default_factory=lambda: settings.retrieval_dense_top_k)
    sparse_top_k: int = Field(default_factory=lambda: settings.retrieval_sparse_top_k)
    rrf_k: int = Field(default_factory=lambda: settings.retrieval_rrf_k)
    final_top_k: int = Field(default_factory=lambda: settings.retrieval_final_top_k)
    allow_inactive_docs: bool = Field(default_factory=lambda: settings.retrieval_allow_inactive_docs)
    rerank_enabled: bool = Field(default_factory=lambda: settings.rerank_enabled)
    min_evidence_score: float = Field(default_factory=lambda: settings.qa_min_evidence_score)
