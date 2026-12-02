"""文档索引服务：解析 → 清洗 → 分块 → 向量化 → 写入 Milvus。

流程（对应开题报告的知识库构建环节）：

    上传文件 → 解析正文与页码 → 清洗页眉页脚/空白/乱码
             → 按标题层级与语义长度分块 → 写入 MySQL document_chunks
             → BGE-M3 生成稠密向量 → Milvus 写入（BM25 稀疏向量由服务端生成）

一致性保证：
- 先写 MySQL 拿到 chunk_id，再以 chunk_id 作为 Milvus 主键写入；
- 重新索引与删除前，先按 document_id 删除 Milvus 中的历史向量，避免孤儿向量；
- 任何阶段失败都更新 IndexTask.status = failed 并记录原因，同时把文档标记为 failed。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.logging import get_logger, log_extra
from app.core.response import BizCode, BizError, NotFoundError
from app.models.document import (
    Document,
    DocumentChunk,
    EffectiveStatus,
    IndexStatus,
    IndexTask,
    TaskStatus,
)
from app.repositories.document_repo import DocumentRepository
from app.services.chunking import TextChunk, chunk_document
from app.services.document_parser import ParseError, parse_document
from app.vector.embedding import EmbeddingError, get_embedder
from app.vector.milvus_schema import row_to_entity
from app.vector.store import MilvusStore

logger = get_logger(__name__)

# 单次写入 Milvus 的实体数
_WRITE_BATCH = 64


@dataclass
class IndexResult:
    """一次索引的结果摘要。"""

    document_id: int
    task_id: int
    chunk_count: int
    vector_count: int
    page_count: int
    char_count: int
    elapsed_ms: int
    warnings: list[str] = field(default_factory=list)
    headings: list[str] = field(default_factory=list)
    # 实际解析引擎与文本质量结论（阶段 5.6）
    parser_engine: str = ""
    parser_version: str = ""
    quality_score: float = 1.0
    quality_grade: str = "ok"


def publish_date_to_int(value) -> int:
    """把日期转换为 yyyymmdd 整数，便于 Milvus 范围过滤；无日期返回 0。"""
    if value is None:
        return 0
    try:
        return int(f"{value.year:04d}{value.month:02d}{value.day:02d}")
    except AttributeError:
        return 0


class IndexingService:
    """文档索引服务。"""

    def __init__(self, db: Session, store: MilvusStore | None = None) -> None:
        self.db = db
        self.documents = DocumentRepository(db)
        self.store = store or MilvusStore()

    # ============================== 对外入口 ==============================

    def index_document(self, document_id: int, *, task_type: str = "index") -> IndexResult:
        """索引（或重新索引）一份文档。"""
        document = self.documents.get_by_id(document_id)
        if document is None:
            raise NotFoundError("文档不存在")
        if document.is_archive_only:
            # 学生手册拆分清单中的末尾条目（上级文件目录等）只归档、不向量化
            raise BizError(
                "该记录标记为「仅归档」，不参与向量化索引与问答检索",
                BizCode.DOCUMENT_ERROR,
                http_status=400,
            )

        file_path = self._resolve_file_path(document)
        task = self.documents.create_task(
            IndexTask(
                document_id=document.id,
                task_type=task_type,
                status=TaskStatus.RUNNING,
                progress=5,
                stage="解析文档",
                started_at=datetime.now(UTC).replace(tzinfo=None),
            )
        )
        self.documents.update(document, {"index_status": IndexStatus.PARSING, "index_error": None})
        self.db.commit()

        started = time.perf_counter()
        try:
            result = self._run_pipeline(document, task, file_path)
        except (ParseError, EmbeddingError, BizError) as exc:
            self._mark_failed(document, task, str(exc))
            raise
        except Exception as exc:
            self._mark_failed(document, task, f"{type(exc).__name__}: {exc}")
            logger.error("索引失败", extra=log_extra(document_id=document_id), exc_info=True)
            raise BizError(f"索引失败：{exc}", BizCode.INDEX_ERROR, http_status=500) from exc

        result.elapsed_ms = int((time.perf_counter() - started) * 1000)
        return result

    def delete_document_vectors(self, document_id: int) -> int:
        """删除文档对应的向量（文档删除/停用/重新索引前调用）。"""
        try:
            return self.store.delete_by_document(document_id)
        except Exception as exc:
            logger.error(
                "删除向量失败",
                extra=log_extra(document_id=document_id, error=type(exc).__name__),
            )
            raise BizError(
                "无法删除向量索引，请确认 Milvus 服务可用", BizCode.INDEX_ERROR, http_status=503
            ) from exc

    # ============================== 内部流程 ==============================

    def _resolve_file_path(self, document: Document) -> Path:
        if not document.file_path:
            raise BizError("文档缺少存储路径，无法索引", BizCode.DOCUMENT_ERROR, http_status=400)
        base = settings.upload_path.parent.resolve()
        path = (base / document.file_path).resolve()
        if not path.is_relative_to(base):
            raise BizError("文档存储路径非法", BizCode.DOCUMENT_ERROR, http_status=400)
        if not path.is_file():
            raise BizError(f"源文件已丢失：{document.file_path}", BizCode.DOCUMENT_ERROR, http_status=400)
        return path

    def _run_pipeline(self, document: Document, task: IndexTask, file_path: Path) -> IndexResult:
        # ---- 1. 解析（含多引擎择优与文本质量闸门：不合格会抛 TextQualityError）----
        parsed = parse_document(file_path)
        self._update_task(task, progress=25, stage="清洗与分块")
        self.documents.update(
            document,
            {
                "index_status": IndexStatus.CHUNKING,
                "page_count": parsed.page_count,
                # 记录实际解析引擎与质量结论，便于审计与复现
                "parser_engine": parsed.parser_engine or None,
                "parser_version": parsed.parser_version or None,
                "text_quality_score": round(parsed.quality_score, 4),
                "text_quality_grade": parsed.quality_grade,
            },
        )
        self.db.commit()

        # ---- 2. 分块 ----
        # 传入政策标题，保证「第一个标题行之前」的内容也能带上所属政策这一层上下文
        chunks: list[TextChunk] = chunk_document(parsed, document_title=document.title)
        if not chunks:
            raise BizError(
                "未能从文档中提取到有效内容，请检查文件是否为空或为扫描件",
                BizCode.PARSE_ERROR,
                http_status=400,
            )

        # 先完成向量计算；模型失败时不提前覆盖数据库中的旧分块。
        embedder = get_embedder()
        vectors = embedder.encode([item.content for item in chunks])

        # ---- 3. 写入 MySQL 分块表（先删除旧分块，保证重新索引不重复）----
        #
        # 页码换算（阶段 5.6）：
        # - 普通文档：page_number = 解析出的 PDF 物理页，print_page/pdf_page 留空；
        # - 学生手册拆分文档：page_number 改写为**原书印刷页**，这样引用可以直接
        #   写成「第 247 页」；原 PDF 物理页同时记入 pdf_page，可回到 352 页原件。
        use_print_page = document.page_basis == "print"
        records: list[DocumentChunk] = []
        for item in chunks:
            local_page = item.page_number or 0
            print_page = document.local_page_to_print_page(local_page) if use_print_page else None
            pdf_page = document.local_page_to_pdf_page(local_page) if use_print_page else None
            records.append(
                DocumentChunk(
                    document_id=document.id,
                    version=document.current_version,
                    chunk_index=item.index,
                    content=item.content,
                    char_count=item.char_count,
                    heading=item.heading,
                    page_number=print_page or (local_page or None),
                    print_page=print_page,
                    pdf_page=pdf_page,
                )
            )

        if use_print_page:
            mapped = [item for item in records if item.print_page]
            logger.info(
                "已按清单页码范围换算引用页码",
                extra=log_extra(
                    document_id=document.id,
                    source_item_no=document.source_item_no,
                    print_start=document.source_print_page_start,
                    pdf_start=document.source_pdf_page_start,
                    chunks=len(records),
                    mapped=len(mapped),
                ),
            )

        self.documents.replace_chunks(document.id, records)
        self.documents.update(
            document,
            {
                "index_status": IndexStatus.EMBEDDING,
                "chunk_count": len(records),
                "char_count": parsed.char_count,
            },
        )
        self.db.commit()

        # chunk_id 由数据库生成，作为 Milvus 主键，保证引用可回溯
        chunk_ids = [int(item.id) for item in records]

        # ---- 4. 向量化已在替换分块前完成 ----
        self._update_task(task, progress=70, stage="写入向量库", total_chunks=len(records))

        # ---- 5. 先清理旧向量，再写入新向量 ----
        removed = self.store.delete_by_document(document.id)
        if removed:
            logger.info("重新索引前清理历史向量", extra=log_extra(document_id=document.id, removed=removed))

        published = publish_date_to_int(document.published_at)
        entities = [
            row_to_entity(
                chunk_id=chunk_ids[offset],
                document_id=document.id,
                content=records[offset].content,
                dense_vector=vectors[offset],
                title=document.title,
                department=document.department,
                category=document.category,
                published_at=published,
                effective_status=document.effective_status,
                version=document.current_version,
                source_url=document.source_url,
                # 拆分文档写入的是原书印刷页（见上文页码换算说明）
                page_number=int(records[offset].page_number or 0),
                chunk_index=records[offset].chunk_index,
                heading=records[offset].heading,
            )
            for offset in range(len(records))
        ]

        written = 0
        for start in range(0, len(entities), _WRITE_BATCH):
            written += self.store.upsert(entities[start : start + _WRITE_BATCH])
        self.store.load()

        # ---- 6. 写回向量主键与状态 ----
        for record in records:
            record.vector_id = str(record.id)
            self.db.add(record)

        self.documents.update(
            document,
            {
                "index_status": IndexStatus.INDEXED,
                "indexed_at": datetime.now(UTC).replace(tzinfo=None),
                "index_error": None,
            },
        )
        self._update_task(
            task,
            progress=100,
            stage="完成",
            status=TaskStatus.SUCCEEDED,
            done_chunks=len(records),
            finished=True,
        )
        self.db.commit()

        headings = [item.heading for item in chunks if item.heading]
        # 去重并保持顺序
        unique_headings = list(dict.fromkeys(headings))[:30]

        logger.info(
            "文档索引完成",
            extra=log_extra(
                document_id=document.id,
                chunks=len(records),
                vectors=written,
                pages=parsed.page_count,
                engine=parsed.parser_engine,
                quality_grade=parsed.quality_grade,
            ),
        )
        return IndexResult(
            document_id=document.id,
            task_id=int(task.id),
            chunk_count=len(records),
            vector_count=written,
            page_count=parsed.page_count,
            char_count=parsed.char_count,
            elapsed_ms=0,
            warnings=parsed.warnings,
            headings=unique_headings,
            parser_engine=parsed.parser_engine,
            parser_version=parsed.parser_version,
            quality_score=parsed.quality_score,
            quality_grade=parsed.quality_grade,
        )

    def _update_task(
        self,
        task: IndexTask,
        *,
        progress: int,
        stage: str,
        status: str | None = None,
        total_chunks: int | None = None,
        done_chunks: int | None = None,
        finished: bool = False,
    ) -> None:
        task.progress = progress
        task.stage = stage
        if status:
            task.status = status
        if total_chunks is not None:
            task.total_chunks = total_chunks
        if done_chunks is not None:
            task.done_chunks = done_chunks
        if finished:
            task.finished_at = datetime.now(UTC).replace(tzinfo=None)
        self.db.add(task)
        self.db.flush()

    def _mark_failed(self, document: Document, task: IndexTask, message: str) -> None:
        """索引失败时尽力清理残留向量；检索端另以数据库状态做最终拦截。"""
        # 丢弃本次索引尚未提交的分块/向量 ID 更新，避免把半成品随失败状态一起提交。
        self.db.rollback()
        try:
            self.store.delete_by_document(document.id)
        except Exception as exc:
            logger.warning(
                "索引失败后清理向量未完成，检索端将拒绝该文档",
                extra=log_extra(document_id=document.id, error=type(exc).__name__),
            )
        short = message[:500]
        self.documents.update(document, {"index_status": IndexStatus.FAILED, "index_error": short})
        self._update_task(task, progress=100, stage="失败", status=TaskStatus.FAILED, finished=True)
        task.error_message = short
        self.db.add(task)
        self.db.commit()
        logger.warning("索引失败已记录", extra=log_extra(document_id=document.id, reason=short))


def collect_retrievable_filter() -> str:
    """构造「仅生效资料可检索」的 Milvus 过滤表达式。

    过期或停用资料不能参与正常回答，这是开题报告中明确的可信性要求。
    """
    if settings.retrieval_allow_inactive_docs:
        return ""
    allowed = ", ".join(f'"{item}"' for item in EffectiveStatus.RETRIEVABLE)
    return f"effective_status in [{allowed}]"
