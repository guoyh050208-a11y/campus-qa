"""知识文档相关 Schema。"""

from __future__ import annotations

from datetime import date, datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models.document import EffectiveStatus
from app.schemas.retrieval import RetrievalPreviewHit, RetrievalPreviewResult  # noqa: F401


class DocumentItem(BaseModel):
    """文档列表项。"""

    model_config = ConfigDict(from_attributes=True)

    id: int
    title: str
    category: str
    department: str | None = None
    current_version: str
    effective_status: str
    published_at: date | None = None
    effective_from: date | None = None
    effective_to: date | None = None
    doc_number: str | None = None
    source_url: str | None = None
    summary: str | None = None

    file_name: str | None = None
    file_type: str | None = None
    file_size: int = 0
    content_hash: str | None = None
    file_path: str | None = Field(
        default=None, description="服务端存储的相对路径（uploads/<key>/<uuid>.<ext>）"
    )

    page_count: int = 0
    char_count: int = 0
    chunk_count: int = 0

    index_status: str
    index_error: str | None = None
    indexed_at: datetime | None = None
    uploaded_by: int | None = None
    supersedes_document_id: int | None = None

    # 解析引擎与文本质量（阶段 5.6）：用于判断资料是否可信、是否需要重新解析
    parser_engine: str | None = None
    parser_version: str | None = None
    text_quality_score: float | None = None
    text_quality_grade: str | None = None

    # 父子文档与来源页码（阶段 5.6：学生手册拆分）
    parent_document_id: int | None = None
    parent_sha256: str | None = None
    source_title: str | None = None
    handbook_edition: str | None = None
    source_item_no: int | None = None
    source_print_page_start: int | None = None
    source_print_page_end: int | None = None
    source_pdf_page_start: int | None = None
    source_pdf_page_end: int | None = None
    source_page_offset: int | None = None
    ingest_action: str = "index"
    page_basis: str = Field(
        default="pdf",
        description="page_number 语义：pdf=PDF 物理页，print=原书印刷页（学生手册拆分文档）",
    )

    created_at: datetime
    updated_at: datetime


class DocumentDetail(DocumentItem):
    """文档详情：附带最近一次索引任务。"""

    latest_task: IndexTaskItem | None = None


class VersionItem(BaseModel):
    """文档版本记录。"""

    model_config = ConfigDict(from_attributes=True)

    id: int
    document_id: int
    version: str
    file_name: str | None = None
    file_size: int = 0
    changelog: str | None = None
    published_at: date | None = None
    effective_from: date | None = None
    effective_to: date | None = None
    effective_status: str
    is_current: bool
    created_by: int | None = None
    created_at: datetime


class ChunkItem(BaseModel):
    """知识分块。"""

    model_config = ConfigDict(from_attributes=True)

    id: int
    document_id: int
    version: str
    chunk_index: int
    content: str
    char_count: int
    heading: str | None = None
    page_number: int | None = Field(
        default=None,
        description="面向用户的页码：普通文档为 PDF 物理页，学生手册拆分文档为原书印刷页",
    )
    print_page: int | None = Field(default=None, description="原书印刷页（拆分文档）")
    pdf_page: int | None = Field(default=None, description="原 PDF 物理页（拆分文档）")
    vector_id: str | None = None
    created_at: datetime


class IndexTaskItem(BaseModel):
    """索引任务。"""

    model_config = ConfigDict(from_attributes=True)

    id: int
    document_id: int
    task_type: str
    status: str
    progress: int
    stage: str | None = None
    total_chunks: int = 0
    done_chunks: int = 0
    error_message: str | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    created_at: datetime


class IndexOutcome(BaseModel):
    """索引结果摘要。"""

    document_id: int
    task_id: int
    chunk_count: int
    vector_count: int
    page_count: int
    char_count: int
    elapsed_ms: int
    warnings: list[str] = Field(default_factory=list, description="解析告警，如乱码、扫描件提示")
    headings: list[str] = Field(default_factory=list, description="识别到的章节标题")
    parser_engine: str = Field(default="", description="实际解析引擎（pypdf/pdftotext/…）")
    parser_version: str = Field(default="", description="解析引擎版本号")
    quality_score: float = Field(default=1.0, description="文本质量综合评分 0~1")
    quality_grade: str = Field(default="ok", description="文本质量等级：ok/suspect/unusable")

    @classmethod
    def from_result(cls, result: object) -> IndexOutcome:
        """由索引结果构造响应。

        用鸭子类型读取字段，避免 `schemas` 反向依赖 `services`（保持分层方向）。
        """
        return cls(
            document_id=result.document_id,  # type: ignore[attr-defined]
            task_id=result.task_id,  # type: ignore[attr-defined]
            chunk_count=result.chunk_count,  # type: ignore[attr-defined]
            vector_count=result.vector_count,  # type: ignore[attr-defined]
            page_count=result.page_count,  # type: ignore[attr-defined]
            char_count=result.char_count,  # type: ignore[attr-defined]
            elapsed_ms=result.elapsed_ms,  # type: ignore[attr-defined]
            warnings=list(getattr(result, "warnings", []) or []),
            headings=list(getattr(result, "headings", []) or []),
            parser_engine=getattr(result, "parser_engine", "") or "",
            parser_version=getattr(result, "parser_version", "") or "",
            quality_score=float(getattr(result, "quality_score", 1.0)),
            quality_grade=getattr(result, "quality_grade", "ok") or "ok",
        )


class UploadResult(BaseModel):
    """上传结果。"""

    document: DocumentDetail
    index_result: IndexOutcome | None = Field(
        default=None, description="自动索引结果；未启用自动索引时为 null"
    )
    message: str = ""


class PublishRevisionResult(BaseModel):
    document: DocumentDetail
    superseded_document_id: int
    warning: str | None = None


class PublishRevisionRequest(BaseModel):
    reason: str | None = Field(default=None, max_length=255)


class UpdateDocumentRequest(BaseModel):
    """修改文档元数据。"""

    title: str | None = Field(default=None, max_length=255)
    category: str | None = Field(default=None, max_length=32)
    department: str | None = Field(default=None, max_length=64)
    effective_status: str | None = Field(default=None, description="生效状态")
    published_at: date | None = None
    effective_from: date | None = None
    effective_to: date | None = None
    doc_number: str | None = Field(default=None, max_length=64)
    source_url: str | None = Field(default=None, max_length=512)
    summary: str | None = Field(default=None, max_length=512)

    version: str | None = Field(default=None, max_length=32, description="填写则生成新版本")
    changelog: str | None = Field(default=None, max_length=512, description="版本修订说明")
    regenerate_version: bool = Field(default=False, description="是否额外生成一条版本记录")

    @field_validator("title", "department", "doc_number", "source_url", "summary", "changelog")
    @classmethod
    def _strip(cls, value: str | None) -> str | None:
        if isinstance(value, str):
            cleaned = value.strip()
            return cleaned or None
        return value

    @field_validator("effective_status")
    @classmethod
    def _check_status(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if value not in EffectiveStatus.ALL:
            raise ValueError(f"生效状态必须是：{'/'.join(EffectiveStatus.ALL)}")
        return value


class UpdateStatusRequest(BaseModel):
    """修改生效状态。"""

    effective_status: str = Field(description="目标状态：draft/effective/superseded/expired/disabled")
    reason: str | None = Field(default=None, max_length=255, description="操作原因，写入审计日志")

    @field_validator("effective_status")
    @classmethod
    def _check_status(cls, value: str) -> str:
        cleaned = value.strip().lower()
        if cleaned not in EffectiveStatus.ALL:
            raise ValueError(f"生效状态必须是：{'/'.join(EffectiveStatus.ALL)}")
        return cleaned


class DeleteDocumentRequest(BaseModel):
    """删除文档。"""

    reason: str | None = Field(default=None, max_length=255, description="删除原因，写入审计日志")
    confirm: bool = Field(description="必须显式确认删除")

    @field_validator("confirm")
    @classmethod
    def _must_confirm(cls, value: bool) -> bool:
        if not value:
            raise ValueError("删除操作需要显式确认（confirm=true）")
        return value


class DeleteResult(BaseModel):
    """删除结果。"""

    document_id: int
    title: str
    removed_vectors: int
    removed_chunks: int
    file_deleted: bool


class CategoryOption(BaseModel):
    """分类选项。"""

    code: str
    label: str


class KnowledgeStatistics(BaseModel):
    """知识库概览。"""

    documents: int
    effective_documents: int
    chunks: int
    indexed_documents: int
    effective_status_distribution: dict[str, int] = Field(default_factory=dict)
    index_status_distribution: dict[str, int] = Field(default_factory=dict)
    categories: list[CategoryOption] = Field(default_factory=list)
    vector_row_count: int = Field(default=0, description="Milvus 中的向量总数")


class VectorStoreInfo(BaseModel):
    """向量库结构自检信息（管理端展示，用于确认字段与 BM25 配置）。"""

    collection: str
    exists: bool
    row_count: int = 0
    dimension: int = 0
    fields: list[dict] = Field(default_factory=list)
    functions: list[dict] = Field(default_factory=list)
    index_types: dict[str, str] = Field(default_factory=dict)
    embedding_model: str = ""
    embedding_device: str = ""
