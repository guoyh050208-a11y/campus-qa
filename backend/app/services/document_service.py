"""知识文档服务：上传、更新、状态管理、重新索引、删除。

职责边界：
- 文件校验与落盘交给 `file_storage`；
- 解析、分块、向量化交给 `indexing_service`；
- 本模块负责业务流程编排、事务边界与审计留痕。
"""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.logging import get_logger, log_extra
from app.core.response import BizCode, BizError, ConflictError, NotFoundError
from app.models.document import (
    Document,
    DocumentChunk,
    DocumentVersion,
    EffectiveStatus,
    IndexStatus,
    IndexTask,
)
from app.models.identity import User
from app.models.qa import AuditAction, AuditLog
from app.repositories.audit_repo import AuditRepository
from app.repositories.document_repo import DocumentRepository
from app.repositories.pagination import PageParams, PageResult
from app.services.file_storage import (
    StoredFile,
    delete_stored_file,
    save_upload,
    validate_upload,
)
from app.services.indexing_service import IndexingService, IndexResult

logger = get_logger(__name__)

# 文档分类与智能体领域的对应关系（路由与检索的分类依据）
#
# 阶段 5.6 新增两个分类（**不新增智能体**）：
# - common：跨教务、学生事务、校园生活通用的学生制度，三个智能体都能检索；
# - safety：信息安全、治安、交通、消防、大型活动及安全防范须知，
#   检索上与校园生活智能体绑定（`AGENT_PROFILES[campus_life].scope`）。
CATEGORY_CHOICES = (
    "academic",
    "student_affairs",
    "campus_life",
    "notice",
    "safety",
    "common",
)
CATEGORY_LABELS = {
    "academic": "教务与学籍",
    "student_affairs": "奖助与评优",
    "campus_life": "宿舍与后勤",
    "notice": "通知与办事指南",
    "safety": "安全与防范",
    "common": "学生通用制度",
}


class DocumentService:
    """文档服务。"""

    def __init__(self, db: Session) -> None:
        self.db = db
        self.documents = DocumentRepository(db)
        self.audits = AuditRepository(db)

    # ============================== 上传 ==============================

    def upload(
        self,
        *,
        filename: str | None,
        declared_mime: str | None,
        content: bytes,
        title: str | None,
        category: str,
        department: str | None,
        version: str,
        effective_status: str,
        published_at: date | None,
        effective_from: date | None,
        effective_to: date | None,
        doc_number: str | None,
        source_url: str | None,
        summary: str | None,
        actor: User,
        auto_index: bool = True,
        allow_duplicate: bool = False,
        supersedes_document_id: int | None = None,
        changelog: str | None = None,
    ) -> tuple[Document, IndexResult | None]:
        """上传并（可选）建立索引。

        步骤：校验 → 查重 → 临时落盘（用哈希命名目录）→ 建库记录 → 索引。
        """
        safe_name, extension = validate_upload(
            filename=filename, declared_mime=declared_mime, content=content
        )

        # 1) 先按内容哈希查重，避免同一份资料重复入库
        import hashlib

        content_hash = hashlib.sha256(content).hexdigest()
        if not allow_duplicate:
            existing = self.documents.exists_by_hash(content_hash)
            if existing is not None:
                raise ConflictError(
                    f"该文件已存在（文档《{existing.title}》，ID={existing.id}）；"
                    f"如确需重复上传，请勾选「允许重复」"
                )

        doc_title = (title or Path(safe_name).stem).strip()[:255]
        if category not in CATEGORY_CHOICES:
            raise BizError(
                f"分类取值不合法，允许：{', '.join(CATEGORY_CHOICES)}",
                BizCode.PARAM_ERROR,
                http_status=400,
            )
        if effective_status not in EffectiveStatus.ALL:
            raise BizError("生效状态取值不合法", BizCode.PARAM_ERROR, http_status=400)

        # 2) 落盘：目录与文件名由服务端生成，原始文件名只作为元数据
        stored: StoredFile = save_upload(
            content=content,
            original_name=safe_name,
            extension=extension,
            document_key="pending",
        )

        # 3) 建文档记录
        document = Document(
            title=doc_title,
            category=category,
            department=department,
            current_version=version or "v1.0",
            effective_status=effective_status,
            published_at=published_at,
            effective_from=effective_from,
            effective_to=effective_to,
            doc_number=doc_number,
            source_url=source_url,
            summary=summary,
            file_name=safe_name,
            file_path=stored.relative_path,
            file_type=extension.lstrip("."),
            file_size=stored.size,
            content_hash=content_hash,
            index_status=IndexStatus.PENDING,
            uploaded_by=actor.id,
            supersedes_document_id=supersedes_document_id,
        )
        self.documents.create(document)

        # 4) 记录首个版本
        self.documents.create_version(
            DocumentVersion(
                document_id=document.id,
                version=document.current_version,
                file_name=safe_name,
                file_path=stored.relative_path,
                file_size=stored.size,
                content_hash=content_hash,
                changelog=changelog or "首次上传",
                published_at=published_at,
                effective_from=effective_from,
                effective_to=effective_to,
                effective_status=effective_status,
                is_current=True,
                created_by=actor.id,
            )
        )

        self._audit(
            AuditAction.DOCUMENT_UPLOADED,
            actor=actor,
            document_id=document.id,
            detail={
                "title": document.title,
                "category": category,
                "effective_status": effective_status,
                "size": stored.size,
                "sha256": content_hash[:16],
                "supersedes_document_id": supersedes_document_id,
            },
        )
        self.db.commit()
        self.db.refresh(document)

        logger.info(
            "文档已上传",
            extra=log_extra(document_id=document.id, title=document.title, size=stored.size),
        )

        # 5) 索引
        result: IndexResult | None = None
        if auto_index:
            result = IndexingService(self.db).index_document(document.id, task_type="index")
            self.db.refresh(document)

        return document, result

    def upload_revision(
        self,
        document_id: int,
        *,
        filename: str | None,
        declared_mime: str | None,
        content: bytes,
        version: str,
        changelog: str,
        published_at: date | None,
        actor: User,
    ) -> tuple[Document, IndexResult | None]:
        """把新版作为独立草稿索引；原生效文档在发布前保持可检索。"""
        old = self.get_document(document_id)
        if old.is_handbook_item or old.is_archive_only:
            raise BizError(
                "学生手册拆分条目须通过手册清单更新，以保留原书页码和父文件关联",
                BizCode.DOCUMENT_ERROR,
                http_status=400,
            )
        if old.effective_status != EffectiveStatus.EFFECTIVE or old.index_status != IndexStatus.INDEXED:
            raise ConflictError("仅已索引且生效中的政策可上传替代版本")
        if not version.strip() or version.strip() == old.current_version:
            raise BizError("新版版本号必须与现行版本不同", BizCode.PARAM_ERROR, http_status=400)
        if not changelog.strip():
            raise BizError("请填写新版修订说明", BizCode.PARAM_ERROR, http_status=400)
        successor = self.db.scalar(select(Document.id).where(Document.supersedes_document_id == document_id))
        if successor is not None:
            raise ConflictError(f"已有替代版本（文档 ID={successor}），请先处理该版本")
        return self.upload(
            filename=filename,
            declared_mime=declared_mime,
            content=content,
            title=old.title,
            category=old.category,
            department=old.department,
            version=version.strip(),
            effective_status=EffectiveStatus.DRAFT,
            published_at=published_at,
            # 这些字段可能随修订改变；不能静默沿用旧版并误导回答引用。
            effective_from=None,
            effective_to=None,
            doc_number=None,
            source_url=None,
            summary=None,
            actor=actor,
            auto_index=True,
            supersedes_document_id=old.id,
            changelog=changelog.strip(),
        )

    def publish_revision(
        self, document_id: int, actor: User, reason: str | None = None
    ) -> tuple[Document, int, str | None]:
        """先激活候选向量，再在 MySQL 中一次切换两个文档的检索状态。

        检索端还会按 MySQL 当前状态过滤命中，因此跨库更新期间不会泄漏草稿。
        旧版 Milvus 标量字段在数据库提交后清理；清理失败时旧版仍被 MySQL 拦截。
        """
        candidate = self.db.scalar(select(Document).where(Document.id == document_id).with_for_update())
        if candidate is None:
            raise NotFoundError("候选文档不存在")
        old_id = candidate.supersedes_document_id
        if old_id is None:
            raise BizError("该文档不是替代版本", BizCode.PARAM_ERROR, http_status=400)
        old = self.db.scalar(select(Document).where(Document.id == old_id).with_for_update())
        if old is None:
            raise ConflictError("被替代的原文档已不存在")
        if (
            candidate.effective_status != EffectiveStatus.DRAFT
            or candidate.index_status != IndexStatus.INDEXED
        ):
            raise ConflictError("新版必须为已索引的草稿，核验后才能发布")
        if old.effective_status != EffectiveStatus.EFFECTIVE:
            raise ConflictError("旧版已不生效，请先核对版本状态")
        if candidate.chunk_count <= 0:
            raise ConflictError("新版没有有效知识分块，不能发布")

        try:
            candidate.effective_status = EffectiveStatus.EFFECTIVE
            self._sync_status_to_vectors(candidate)
            old.effective_status = EffectiveStatus.SUPERSEDED
            for document, status in (
                (candidate, EffectiveStatus.EFFECTIVE),
                (old, EffectiveStatus.SUPERSEDED),
            ):
                versions = self.db.scalars(
                    select(DocumentVersion).where(
                        DocumentVersion.document_id == document.id,
                        DocumentVersion.is_current.is_(True),
                    )
                ).all()
                for item in versions:
                    item.effective_status = status
            self._audit(
                AuditAction.DOCUMENT_STATUS_UPDATED,
                actor=actor,
                document_id=candidate.id,
                detail={
                    "action": "publish_revision",
                    "superseded_document_id": old.id,
                    "reason": reason,
                },
            )
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise

        warning = None
        try:
            self._sync_status_to_vectors(old)
        except Exception:
            warning = "新版已生效；旧版向量元数据同步失败，检索仍由数据库拦截旧版，请稍后修复向量状态"
            logger.warning("旧版向量状态同步失败", extra=log_extra(document_id=old.id), exc_info=True)
        self.db.refresh(candidate)
        return candidate, old.id, warning

    # ============================== 查询 ==============================

    def list_documents(
        self,
        params: PageParams,
        *,
        keyword: str | None = None,
        category: str | None = None,
        department: str | None = None,
        effective_status: str | None = None,
        index_status: str | None = None,
    ) -> PageResult[Document]:
        return self.documents.list_documents(
            params,
            keyword=keyword,
            category=category,
            department=department,
            effective_status=effective_status,
            index_status=index_status,
        )

    def get_document(self, document_id: int) -> Document:
        document = self.documents.get_by_id(document_id)
        if document is None:
            raise NotFoundError("文档不存在")
        return document

    def list_versions(self, document_id: int) -> list[DocumentVersion]:
        self.get_document(document_id)
        return self.documents.list_versions(document_id)

    def list_chunks(self, document_id: int, limit: int, offset: int) -> list:
        self.get_document(document_id)
        return self.documents.list_chunks(document_id, limit=limit, offset=offset)

    def count_chunks(self, document_id: int) -> int:
        return self.documents.count_chunks(document_id)

    def latest_task(self, document_id: int) -> IndexTask | None:
        return self.documents.latest_task(document_id)

    def statistics(self) -> dict[str, object]:
        """知识库概览（文档数、分块数、生效与索引状态分布）。"""
        base = self.documents.knowledge_statistics()
        base["effective_status_distribution"] = self.documents.count_by_status()
        base["index_status_distribution"] = self.documents.count_index_status()
        base["categories"] = [
            {"code": code, "label": CATEGORY_LABELS.get(code, code)} for code in CATEGORY_CHOICES
        ]
        return base

    # ============================== 更新 ==============================

    def update_metadata(
        self,
        document_id: int,
        *,
        values: dict,
        version: str | None,
        changelog: str | None,
        regenerate_version: bool,
        actor: User,
    ) -> Document:
        """修改元数据；可选生成新版本记录。"""
        document = self.get_document(document_id)

        if "category" in values and values["category"] not in CATEGORY_CHOICES:
            raise BizError("分类取值不合法", BizCode.PARAM_ERROR, http_status=400)
        if "effective_status" in values and values["effective_status"] not in EffectiveStatus.ALL:
            raise BizError("生效状态取值不合法", BizCode.PARAM_ERROR, http_status=400)

        if values.get("effective_status") == EffectiveStatus.EFFECTIVE:
            self._check_activation_allowed(document)

        old_status = document.effective_status
        nullable_fields = {
            "department",
            "published_at",
            "effective_from",
            "effective_to",
            "doc_number",
            "source_url",
            "summary",
        }
        changed = {key: value for key, value in values.items() if value is not None or key in nullable_fields}
        if changed:
            self.documents.update(document, changed)
            if "effective_status" in changed:
                self.db.execute(
                    update(DocumentVersion)
                    .where(
                        DocumentVersion.document_id == document.id,
                        DocumentVersion.is_current.is_(True),
                    )
                    .values(effective_status=document.effective_status)
                )

        if version and version != document.current_version:
            self.documents.clear_current_version(document.id)
            self.documents.update(document, {"current_version": version})
            # 只有元数据换版、不重新切分时，现有分块仍属于同一份正文。
            self.db.execute(
                update(DocumentChunk).where(DocumentChunk.document_id == document.id).values(version=version)
            )
            self.documents.create_version(
                DocumentVersion(
                    document_id=document.id,
                    version=version,
                    file_name=document.file_name,
                    file_path=document.file_path,
                    file_size=document.file_size,
                    content_hash=document.content_hash,
                    changelog=changelog or "元数据更新",
                    published_at=document.published_at,
                    effective_from=document.effective_from,
                    effective_to=document.effective_to,
                    effective_status=document.effective_status,
                    is_current=True,
                    created_by=actor.id,
                )
            )
        elif regenerate_version:
            self.documents.create_version(
                DocumentVersion(
                    document_id=document.id,
                    version=document.current_version,
                    file_name=document.file_name,
                    file_path=document.file_path,
                    file_size=document.file_size,
                    content_hash=document.content_hash,
                    changelog=changelog or "元数据更新",
                    published_at=document.published_at,
                    effective_from=document.effective_from,
                    effective_to=document.effective_to,
                    effective_status=document.effective_status,
                    is_current=True,
                    created_by=actor.id,
                )
            )

        try:
            vector_fields = {
                "effective_status",
                "title",
                "category",
                "department",
                "published_at",
                "source_url",
            }
            if vector_fields.intersection(changed) or version:
                self._sync_status_to_vectors(document)
            self._audit(
                AuditAction.DOCUMENT_STATUS_UPDATED,
                actor=actor,
                document_id=document.id,
                detail={
                    "changed_fields": sorted(changed.keys()),
                    "status_from": old_status,
                    "status_to": document.effective_status,
                    "new_version": version,
                },
            )
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise
        self.db.refresh(document)
        return document

    def set_effective_status(
        self, document_id: int, status: str, actor: User, reason: str | None = None
    ) -> Document:
        """设置生效状态。

        停用/失效的资料必须同步把 Milvus 中的 `effective_status` 更新，
        否则检索过滤仍会命中它；这里选择「重新索引元数据」的方式：
        仅更新向量库中的标量字段，无需重新计算向量。
        """
        document = self.get_document(document_id)
        if status not in EffectiveStatus.ALL:
            raise BizError("生效状态取值不合法", BizCode.PARAM_ERROR, http_status=400)
        if status == EffectiveStatus.EFFECTIVE:
            self._check_activation_allowed(document)

        old_status = document.effective_status
        self.documents.update(document, {"effective_status": status})
        self.db.execute(
            update(DocumentVersion)
            .where(
                DocumentVersion.document_id == document.id,
                DocumentVersion.is_current.is_(True),
            )
            .values(effective_status=status)
        )

        try:
            updated_vectors = self._sync_status_to_vectors(document)
            self._audit(
                AuditAction.DOCUMENT_STATUS_UPDATED,
                actor=actor,
                document_id=document.id,
                detail={
                    "from": old_status,
                    "to": status,
                    "reason": reason,
                    "vectors_updated": updated_vectors,
                },
            )
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise
        self.db.refresh(document)
        logger.info(
            "文档生效状态已更新",
            extra=log_extra(document_id=document.id, old=old_status, new=status),
        )
        return document

    def _check_activation_allowed(self, document: Document) -> None:
        if document.index_status != IndexStatus.INDEXED:
            raise ConflictError("文档尚未成功索引，不能设为生效")
        if document.supersedes_document_id is not None:
            raise ConflictError("替代版本必须通过“发布新版”操作生效，以同步停用旧版")
        successor = self.db.scalar(
            select(Document.id).where(
                Document.supersedes_document_id == document.id,
                Document.effective_status == EffectiveStatus.EFFECTIVE,
            )
        )
        if successor is not None:
            raise ConflictError("该文档已有生效的新版，不能直接重新生效旧版")

    def _sync_status_to_vectors(self, document: Document) -> int:
        """把生效状态同步到 Milvus（通过 upsert 覆盖标量字段，复用已有向量）。

        实现方式：从 MySQL 读取分块，用 Milvus query 取回已有稠密向量，
        再以相同主键 upsert 更新元数据字段。若文档尚未索引则直接返回 0。
        """
        if document.index_status != IndexStatus.INDEXED:
            return 0

        store = IndexingService(self.db).store
        chunks = self.documents.list_chunks(document.id, limit=10000)
        if not chunks:
            return 0

        try:
            existing = store.client.query(
                collection_name=store.collection_name,
                filter=f"document_id == {int(document.id)}",
                output_fields=["pk", "dense_vector", "content", "chunk_index"],
                limit=len(chunks),
            )
        except Exception as exc:
            raise BizError(
                "无法同步向量库中的文档状态，请确认 Milvus 服务可用",
                BizCode.INDEX_ERROR,
                http_status=503,
            ) from exc

        vector_by_pk = {str(item["pk"]): item for item in existing}
        if len(vector_by_pk) != len(chunks) or any(str(chunk.id) not in vector_by_pk for chunk in chunks):
            raise BizError(
                "向量库与文档分块数量不一致，请先重新索引文档",
                BizCode.INDEX_ERROR,
                http_status=503,
            )
        entities = []
        from app.services.indexing_service import publish_date_to_int
        from app.vector.milvus_schema import row_to_entity

        for chunk in chunks:
            record = vector_by_pk.get(str(chunk.id))
            if record is None:
                continue
            entities.append(
                row_to_entity(
                    chunk_id=int(chunk.id),
                    document_id=document.id,
                    content=record.get("content") or chunk.content,
                    dense_vector=list(record["dense_vector"]),
                    title=document.title,
                    department=document.department,
                    category=document.category,
                    published_at=publish_date_to_int(document.published_at),
                    effective_status=document.effective_status,
                    version=document.current_version,
                    source_url=document.source_url,
                    page_number=int(chunk.page_number or 0),
                    chunk_index=chunk.chunk_index,
                    heading=chunk.heading,
                )
            )

        if not entities:
            return 0
        return store.upsert(entities)

    # ============================== 删除 ==============================

    def delete_document(self, document_id: int, actor: User, reason: str | None = None) -> dict:
        """删除文档：先删向量，再删文件，最后删数据库记录。"""
        document = self.get_document(document_id)
        successor = self.db.scalar(select(Document.id).where(Document.supersedes_document_id == document_id))
        if successor is not None:
            raise ConflictError("存在关联的替代版本，请先处理新版，保留政策版本溯源")
        title = document.title
        file_path = document.file_path
        chunk_count = self.documents.count_chunks(document_id)

        # 1) 删除 Milvus 向量（必须在数据库记录删除前完成，否则失去关联字段）
        removed_vectors = 0
        try:
            removed_vectors = IndexingService(self.db).delete_document_vectors(document_id)
        except BizError:
            # 向量库不可用时中止删除，避免留下孤儿向量
            raise

        # 2) 记录审计（在删除前写入，保留文档标题快照）
        self._audit(
            AuditAction.DOCUMENT_DELETED,
            actor=actor,
            document_id=document_id,
            detail={
                "title": title,
                "reason": reason,
                "removed_vectors": removed_vectors,
                "removed_chunks": chunk_count,
            },
        )

        # 3) 删除数据库记录（版本、分块、任务由外键级联删除）
        self.documents.delete(document)
        self.db.commit()

        # 4) 删除物理文件（失败不影响已完成的逻辑删除，仅记录日志）
        file_deleted = delete_stored_file(
            file_path, base_dir=settings.upload_path.parent if file_path else None
        )
        if not file_deleted:
            logger.warning("物理文件未删除或不存在", extra=log_extra(document_id=document_id, path=file_path))

        logger.info(
            "文档已删除",
            extra=log_extra(
                document_id=document_id,
                removed_vectors=removed_vectors,
                removed_chunks=chunk_count,
                file_deleted=file_deleted,
            ),
        )
        return {
            "document_id": document_id,
            "title": title,
            "removed_vectors": removed_vectors,
            "removed_chunks": chunk_count,
            "file_deleted": file_deleted,
        }

    # ============================== 索引操作 ==============================

    def reindex(self, document_id: int, actor: User) -> IndexResult:
        """重新索引：解析 → 分块 → 向量化 → 覆盖写入。"""
        # 先确认文档存在（不存在时直接 404，避免创建无意义的索引任务）
        self.get_document(document_id)
        result = IndexingService(self.db).index_document(document_id, task_type="reindex")

        self._audit(
            AuditAction.DOCUMENT_INDEXED,
            actor=actor,
            document_id=document_id,
            detail={
                "action": "reindex",
                "chunks": result.chunk_count,
                "vectors": result.vector_count,
                "elapsed_ms": result.elapsed_ms,
            },
        )
        self.db.commit()
        logger.info(
            "文档重新索引完成",
            extra=log_extra(document_id=document_id, chunks=result.chunk_count),
        )
        return result

    def list_tasks(self, params: PageParams, *, document_id: int | None = None, status: str | None = None):
        return self.documents.list_tasks(params, document_id=document_id, status=status)

    def task_progress(self, task_id: int) -> dict:
        """查询任务进度（供前端轮询）。"""
        task = self.documents.get_task(task_id)
        if task is None:
            raise NotFoundError("索引任务不存在")
        return {
            "task_id": task.id,
            "document_id": task.document_id,
            "task_type": task.task_type,
            "status": task.status,
            "progress": task.progress,
            "stage": task.stage,
            "total_chunks": task.total_chunks,
            "done_chunks": task.done_chunks,
            "error_message": task.error_message,
            "started_at": task.started_at.isoformat() if task.started_at else None,
            "finished_at": task.finished_at.isoformat() if task.finished_at else None,
        }

    # ============================== 内部 ==============================

    def _audit(
        self,
        action: str,
        *,
        actor: User,
        document_id: int | None,
        detail: dict | None = None,
    ) -> None:
        self.audits.create(
            AuditLog(
                actor_id=actor.id,
                actor_username=actor.username,
                action=action,
                target_type="document",
                target_id=str(document_id) if document_id is not None else None,
                detail=detail,
                result="success",
            )
        )


def default_version_for_now() -> str:
    """按日期生成默认版本号，如 v2026.09。"""
    now: datetime = datetime.now()
    return f"v{now.year}.{now.month:02d}"
