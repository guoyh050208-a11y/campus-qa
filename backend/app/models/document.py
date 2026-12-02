"""知识库文档模型：文档、文档版本、知识分块、索引任务。"""

from __future__ import annotations

from datetime import date, datetime
from typing import TYPE_CHECKING

from sqlalchemy import (
    BigInteger,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin

if TYPE_CHECKING:
    from app.models.identity import User


class EffectiveStatus:
    """资料生效状态。过期或停用资料不得参与正常回答。"""

    DRAFT = "draft"
    EFFECTIVE = "effective"
    SUPERSEDED = "superseded"
    EXPIRED = "expired"
    DISABLED = "disabled"

    ALL = (DRAFT, EFFECTIVE, SUPERSEDED, EXPIRED, DISABLED)
    # 仅该状态可参与检索
    RETRIEVABLE = (EFFECTIVE,)


class IndexStatus:
    """文档向量化索引状态，用于管理端任务进度展示。"""

    PENDING = "pending"
    PARSING = "parsing"
    CHUNKING = "chunking"
    EMBEDDING = "embedding"
    INDEXED = "indexed"
    FAILED = "failed"

    ALL = (PENDING, PARSING, CHUNKING, EMBEDDING, INDEXED, FAILED)


class TaskStatus:
    """异步任务状态。"""

    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class IngestAction:
    """文档处理方式。学生手册拆分清单中末尾条目仅归档、不入向量库。"""

    INDEX = "index"
    ARCHIVE = "archive"

    ALL = (INDEX, ARCHIVE)


class Document(Base, TimestampMixin):
    """校园知识文档。一条记录代表一份资料的当前生效版本。"""

    __tablename__ = "documents"
    __table_args__ = (
        Index("ix_documents_category_status", "category", "effective_status"),
        Index("ix_documents_department", "department"),
        Index("ix_documents_parent_document_id", "parent_document_id"),
        {"comment": "知识文档表"},
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    title: Mapped[str] = mapped_column(String(255), nullable=False, comment="文档标题")
    category: Mapped[str] = mapped_column(
        String(32), nullable=False, default="notice", comment="业务类别，对应智能体领域"
    )
    department: Mapped[str | None] = mapped_column(String(64), nullable=True, comment="归口部门")

    current_version: Mapped[str] = mapped_column(
        String(32), default="v1.0", nullable=False, comment="当前版本号"
    )
    effective_status: Mapped[str] = mapped_column(
        String(16),
        default=EffectiveStatus.DRAFT,
        nullable=False,
        comment="生效状态：draft/effective/superseded/expired/disabled",
    )
    published_at: Mapped[date | None] = mapped_column(Date, nullable=True, comment="发布日期")
    effective_from: Mapped[date | None] = mapped_column(Date, nullable=True, comment="生效日期")
    effective_to: Mapped[date | None] = mapped_column(Date, nullable=True, comment="失效日期")

    doc_number: Mapped[str | None] = mapped_column(
        String(64), nullable=True, comment="文号，如「校教字〔2025〕12 号」"
    )
    source_url: Mapped[str | None] = mapped_column(String(512), nullable=True, comment="原文链接")
    summary: Mapped[str | None] = mapped_column(String(512), nullable=True, comment="摘要，便于管理端检索")

    file_name: Mapped[str | None] = mapped_column(String(255), nullable=True, comment="原始文件名")
    file_path: Mapped[str | None] = mapped_column(String(512), nullable=True, comment="相对存储路径")
    file_type: Mapped[str | None] = mapped_column(String(16), nullable=True, comment="文件类型 pdf/docx/txt")
    file_size: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False, comment="文件字节数")
    content_hash: Mapped[str | None] = mapped_column(
        String(64), nullable=True, comment="文件 SHA-256，用于去重"
    )

    page_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False, comment="页数")
    char_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False, comment="字符数")
    chunk_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False, comment="分块数")

    index_status: Mapped[str] = mapped_column(
        String(16), default=IndexStatus.PENDING, nullable=False, comment="索引状态"
    )
    index_error: Mapped[str | None] = mapped_column(String(512), nullable=True, comment="索引失败原因")
    indexed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="索引完成时间")

    # 解析引擎与文本质量（阶段 5.6）：审计元数据，用于判断资料是否可信
    parser_engine: Mapped[str | None] = mapped_column(
        String(32), nullable=True, comment="实际解析引擎：pypdf/pdftotext/python-docx/builtin-text"
    )
    parser_version: Mapped[str | None] = mapped_column(String(32), nullable=True, comment="解析引擎版本号")
    text_quality_score: Mapped[float | None] = mapped_column(
        Float, nullable=True, comment="文本质量综合评分 0~1"
    )
    text_quality_grade: Mapped[str | None] = mapped_column(
        String(16), nullable=True, comment="文本质量等级：ok/suspect/unusable"
    )

    uploaded_by: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, comment="上传人"
    )

    supersedes_document_id: Mapped[int | None] = mapped_column(
        BigInteger,
        ForeignKey("documents.id", ondelete="SET NULL"),
        unique=True,
        nullable=True,
        comment="本文件拟替代的上一版文档",
    )

    # ---------------- 父子文档与来源页码（阶段 5.6：学生手册拆分） ----------------
    # 学生手册是多份规章的汇编：整本作为父文档，每一份独立规章拆成一个子文档。
    # 子文档保留「原书印刷页」与「原 PDF 物理页」两套页码，引用可精确定位。
    parent_document_id: Mapped[int | None] = mapped_column(
        BigInteger,
        ForeignKey("documents.id", ondelete="SET NULL"),
        nullable=True,
        comment="父文档 ID（整本学生手册记录）",
    )
    parent_sha256: Mapped[str | None] = mapped_column(
        String(64), nullable=True, comment="父文件 SHA-256，用于校验来源版本"
    )
    source_title: Mapped[str | None] = mapped_column(
        String(255), nullable=True, comment="来源合集标题，如「学生手册（2026年版）」"
    )
    handbook_edition: Mapped[str | None] = mapped_column(String(16), nullable=True, comment="来源合集版次")
    source_item_no: Mapped[int | None] = mapped_column(Integer, nullable=True, comment="在拆分清单中的序号")
    source_print_page_start: Mapped[int | None] = mapped_column(
        Integer, nullable=True, comment="原书印刷页起（闭区间）"
    )
    source_print_page_end: Mapped[int | None] = mapped_column(
        Integer, nullable=True, comment="原书印刷页止（闭区间）"
    )
    source_pdf_page_start: Mapped[int | None] = mapped_column(
        Integer, nullable=True, comment="原 PDF 物理页起（闭区间）"
    )
    source_pdf_page_end: Mapped[int | None] = mapped_column(
        Integer, nullable=True, comment="原 PDF 物理页止（闭区间）"
    )
    source_page_offset: Mapped[int | None] = mapped_column(
        Integer, nullable=True, comment="子文档本地页换算为原书印刷页的偏移"
    )
    ingest_action: Mapped[str] = mapped_column(
        String(16),
        default=IngestAction.INDEX,
        server_default=IngestAction.INDEX,
        nullable=False,
        comment="处理方式：index 入向量库 / archive 仅归档",
    )

    uploader: Mapped[User | None] = relationship(lazy="noload")
    versions: Mapped[list[DocumentVersion]] = relationship(
        back_populates="document",
        cascade="all, delete-orphan",
        lazy="noload",
        order_by="DocumentVersion.id.desc()",
    )
    chunks: Mapped[list[DocumentChunk]] = relationship(
        back_populates="document", cascade="all, delete-orphan", lazy="noload"
    )

    @property
    def is_retrievable(self) -> bool:
        """是否可参与检索：必须为生效状态。"""
        return self.effective_status in EffectiveStatus.RETRIEVABLE

    # ---------------- 页码语义（阶段 5.6） ----------------

    @property
    def page_basis(self) -> str:
        """`document_chunks.page_number` 与 Milvus `page_number` 的语义。

        - `print`：学生手册拆分文档，保存的是**原书印刷页**（引用可直接写「第 247 页」）；
        - `pdf`：普通文档，保存的是 PDF 物理页（阶段 3 起的既有行为）。
        """
        if self.source_pdf_page_start and self.source_print_page_start:
            return "print"
        return "pdf"

    @property
    def is_handbook_item(self) -> bool:
        """是否为从合集拆分出来的子文档。"""
        return self.parent_document_id is not None or self.source_item_no is not None

    @property
    def is_archive_only(self) -> bool:
        """是否仅归档（不入向量库，不参与问答）。"""
        return self.ingest_action == IngestAction.ARCHIVE

    def local_page_to_print_page(self, local_page: int) -> int | None:
        """子文档本地页 → 原书印刷页；非拆分文档返回 None。"""
        if not local_page or self.source_print_page_start is None:
            return None
        return self.source_print_page_start + local_page - 1

    def local_page_to_pdf_page(self, local_page: int) -> int | None:
        """子文档本地页 → 原 PDF 物理页；非拆分文档返回 None。"""
        if not local_page or self.source_pdf_page_start is None:
            return None
        return self.source_pdf_page_start + local_page - 1

    def __repr__(self) -> str:
        return f"<Document {self.id} {self.title[:20]}>"


class DocumentVersion(Base, TimestampMixin):
    """文档版本。修订后新增一条版本记录，历史版本保留以便追溯。"""

    __tablename__ = "document_versions"
    __table_args__ = (
        Index("ix_document_versions_document_id_version", "document_id", "version"),
        {"comment": "文档版本表"},
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    document_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("documents.id", ondelete="CASCADE"), nullable=False, comment="文档 ID"
    )
    version: Mapped[str] = mapped_column(String(32), nullable=False, comment="版本号")
    file_name: Mapped[str | None] = mapped_column(String(255), nullable=True, comment="文件名")
    file_path: Mapped[str | None] = mapped_column(String(512), nullable=True, comment="存储路径")
    file_size: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False, comment="文件字节数")
    content_hash: Mapped[str | None] = mapped_column(String(64), nullable=True, comment="SHA-256")

    changelog: Mapped[str | None] = mapped_column(String(512), nullable=True, comment="修订说明")
    published_at: Mapped[date | None] = mapped_column(Date, nullable=True, comment="发布日期")
    effective_from: Mapped[date | None] = mapped_column(Date, nullable=True, comment="生效日期")
    effective_to: Mapped[date | None] = mapped_column(Date, nullable=True, comment="失效日期")
    effective_status: Mapped[str] = mapped_column(
        String(16), default=EffectiveStatus.DRAFT, nullable=False, comment="该版本的生效状态"
    )
    is_current: Mapped[bool] = mapped_column(default=False, nullable=False, comment="是否为当前版本")
    created_by: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, comment="操作人"
    )

    document: Mapped[Document] = relationship(back_populates="versions", lazy="noload")

    def __repr__(self) -> str:
        return f"<DocumentVersion doc={self.document_id} {self.version}>"


class DocumentChunk(Base, TimestampMixin):
    """知识分块。向量存于 Milvus，此处保存原文与页码，用于回答引用溯源。"""

    __tablename__ = "document_chunks"
    __table_args__ = (
        Index("ix_document_chunks_document_id_chunk_index", "document_id", "chunk_index"),
        {"comment": "文档分块表"},
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    document_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("documents.id", ondelete="CASCADE"), nullable=False, comment="文档 ID"
    )
    version: Mapped[str] = mapped_column(String(32), nullable=False, comment="所属文档版本")
    chunk_index: Mapped[int] = mapped_column(Integer, nullable=False, comment="分块序号，从 0 开始")
    content: Mapped[str] = mapped_column(Text, nullable=False, comment="分块正文")
    char_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False, comment="字符数")
    heading: Mapped[str | None] = mapped_column(String(255), nullable=True, comment="所属章节标题")
    page_number: Mapped[int | None] = mapped_column(
        Integer, nullable=True, comment="面向用户的页码：普通文档为 PDF 页，拆分文档为原书印刷页"
    )
    # 拆分文档的页码关联（阶段 5.6）：同一个分块同时记录印刷页与原 PDF 物理页
    print_page: Mapped[int | None] = mapped_column(Integer, nullable=True, comment="原书印刷页")
    pdf_page: Mapped[int | None] = mapped_column(Integer, nullable=True, comment="原 PDF 物理页")

    # 与 Milvus 中的主键对应，便于按 ID 批量删除向量
    vector_id: Mapped[str | None] = mapped_column(String(64), nullable=True, comment="Milvus 主键")

    document: Mapped[Document] = relationship(back_populates="chunks", lazy="noload")

    def __repr__(self) -> str:
        return f"<DocumentChunk doc={self.document_id} #{self.chunk_index}>"


class IndexTask(Base, TimestampMixin):
    """文档索引任务。状态同时写入 Redis 供前端轮询进度。"""

    __tablename__ = "index_tasks"
    __table_args__ = (
        Index("ix_index_tasks_document_id_status", "document_id", "status"),
        {"comment": "索引任务表"},
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    document_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("documents.id", ondelete="CASCADE"), nullable=False, comment="文档 ID"
    )
    task_type: Mapped[str] = mapped_column(
        String(16), default="index", nullable=False, comment="任务类型：index/reindex/delete"
    )
    status: Mapped[str] = mapped_column(
        String(16), default=TaskStatus.PENDING, nullable=False, comment="任务状态"
    )
    progress: Mapped[int] = mapped_column(Integer, default=0, nullable=False, comment="进度百分比 0-100")
    stage: Mapped[str | None] = mapped_column(String(32), nullable=True, comment="当前阶段说明")
    total_chunks: Mapped[int] = mapped_column(Integer, default=0, nullable=False, comment="总分块数")
    done_chunks: Mapped[int] = mapped_column(Integer, default=0, nullable=False, comment="已完成分块数")
    error_message: Mapped[str | None] = mapped_column(String(512), nullable=True, comment="失败原因")
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="开始时间")
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="结束时间")
