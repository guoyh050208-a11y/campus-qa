"""知识文档数据访问层。

所有文档、版本、分块、索引任务相关 SQL 集中于此。
"""

from __future__ import annotations

from sqlalchemy import Select, delete, func, select
from sqlalchemy.orm import Session, selectinload

from app.models.document import (
    Document,
    DocumentChunk,
    DocumentVersion,
    EffectiveStatus,
    IndexTask,
)
from app.repositories.pagination import PageParams, PageResult, paginate


class DocumentRepository:
    """文档仓储。"""

    def __init__(self, db: Session) -> None:
        self.db = db

    # ------------------------------ 文档 ------------------------------

    def get_by_id(self, document_id: int) -> Document | None:
        stmt = select(Document).where(Document.id == document_id).options(selectinload(Document.uploader))
        return self.db.execute(stmt).scalar_one_or_none()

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
        stmt: Select = select(Document)

        conditions = []
        if keyword:
            pattern = f"%{keyword.strip()}%"
            conditions.append(Document.title.like(pattern))
        if category:
            conditions.append(Document.category == category)
        if department:
            conditions.append(Document.department == department)
        if effective_status:
            conditions.append(Document.effective_status == effective_status)
        if index_status:
            conditions.append(Document.index_status == index_status)
        if conditions:
            stmt = stmt.where(*conditions)

        stmt = stmt.order_by(Document.id.desc())
        return paginate(self.db, stmt, params)

    def list_categories(self) -> list[str]:
        stmt = select(Document.category).distinct().order_by(Document.category)
        return [item for item in self.db.execute(stmt).scalars().all() if item]

    def list_departments(self) -> list[str]:
        stmt = (
            select(Document.department)
            .where(Document.department.is_not(None))
            .distinct()
            .order_by(Document.department)
        )
        return [item for item in self.db.execute(stmt).scalars().all() if item]

    def exists_by_hash(self, content_hash: str) -> Document | None:
        """按文件指纹查重，避免同一份资料重复入库。"""
        stmt = select(Document).where(Document.content_hash == content_hash).limit(1)
        return self.db.execute(stmt).scalar_one_or_none()

    def count_by_status(self) -> dict[str, int]:
        stmt = select(Document.effective_status, func.count(Document.id)).group_by(Document.effective_status)
        return {str(status): int(count) for status, count in self.db.execute(stmt).all()}

    def count_index_status(self) -> dict[str, int]:
        stmt = select(Document.index_status, func.count(Document.id)).group_by(Document.index_status)
        return {str(status): int(count) for status, count in self.db.execute(stmt).all()}

    def create(self, document: Document) -> Document:
        self.db.add(document)
        self.db.flush()
        return document

    def update(self, document: Document, values: dict) -> Document:
        for field, value in values.items():
            setattr(document, field, value)
        self.db.add(document)
        self.db.flush()
        return document

    def delete(self, document: Document) -> None:
        """物理删除文档（关联的版本、分块、任务由外键级联删除）。"""
        self.db.delete(document)
        self.db.flush()

    # ------------------------------ 版本 ------------------------------

    def create_version(self, version: DocumentVersion) -> DocumentVersion:
        self.db.add(version)
        self.db.flush()
        return version

    def list_versions(self, document_id: int) -> list[DocumentVersion]:
        stmt = (
            select(DocumentVersion)
            .where(DocumentVersion.document_id == document_id)
            .order_by(DocumentVersion.id.desc())
        )
        return list(self.db.execute(stmt).scalars().all())

    def clear_current_version(self, document_id: int) -> None:
        stmt = select(DocumentVersion).where(
            DocumentVersion.document_id == document_id, DocumentVersion.is_current.is_(True)
        )
        for item in self.db.execute(stmt).scalars().all():
            item.is_current = False
            self.db.add(item)
        self.db.flush()

    # ------------------------------ 分块 ------------------------------

    def replace_chunks(self, document_id: int, chunks: list[DocumentChunk]) -> int:
        """整体替换某文档的分块（重新索引时使用）。"""
        self.db.execute(delete(DocumentChunk).where(DocumentChunk.document_id == document_id))
        self.db.flush()
        for chunk in chunks:
            self.db.add(chunk)
        self.db.flush()
        return len(chunks)

    def delete_chunks(self, document_id: int) -> int:
        result = self.db.execute(delete(DocumentChunk).where(DocumentChunk.document_id == document_id))
        self.db.flush()
        return int(result.rowcount or 0)

    def list_chunks(self, document_id: int, limit: int = 200, offset: int = 0) -> list[DocumentChunk]:
        stmt = (
            select(DocumentChunk)
            .where(DocumentChunk.document_id == document_id)
            .order_by(DocumentChunk.chunk_index.asc())
            .limit(limit)
            .offset(offset)
        )
        return list(self.db.execute(stmt).scalars().all())

    def count_chunks(self, document_id: int) -> int:
        stmt = select(func.count(DocumentChunk.id)).where(DocumentChunk.document_id == document_id)
        return int(self.db.execute(stmt).scalar_one())

    def get_chunks_by_ids(self, chunk_ids: list[int]) -> list[DocumentChunk]:
        if not chunk_ids:
            return []
        stmt = select(DocumentChunk).where(DocumentChunk.id.in_(chunk_ids))
        return list(self.db.execute(stmt).scalars().all())

    # ------------------------------ 索引任务 ------------------------------

    def create_task(self, task: IndexTask) -> IndexTask:
        self.db.add(task)
        self.db.flush()
        return task

    def get_task(self, task_id: int) -> IndexTask | None:
        return self.db.get(IndexTask, task_id)

    def list_tasks(
        self, params: PageParams, *, document_id: int | None = None, status: str | None = None
    ) -> PageResult[IndexTask]:
        stmt: Select = select(IndexTask)
        if document_id is not None:
            stmt = stmt.where(IndexTask.document_id == document_id)
        if status:
            stmt = stmt.where(IndexTask.status == status)
        stmt = stmt.order_by(IndexTask.id.desc())
        return paginate(self.db, stmt, params)

    def latest_task(self, document_id: int) -> IndexTask | None:
        stmt = (
            select(IndexTask)
            .where(IndexTask.document_id == document_id)
            .order_by(IndexTask.id.desc())
            .limit(1)
        )
        return self.db.execute(stmt).scalar_one_or_none()

    # ------------------------------ 统计 ------------------------------

    def knowledge_statistics(self) -> dict[str, int]:
        """知识库概览：文档数、生效文档数、分块数、已索引文档数。"""
        total_documents = int(self.db.execute(select(func.count(Document.id))).scalar_one())
        effective_documents = int(
            self.db.execute(
                select(func.count(Document.id)).where(Document.effective_status == EffectiveStatus.EFFECTIVE)
            ).scalar_one()
        )
        total_chunks = int(self.db.execute(select(func.count(DocumentChunk.id))).scalar_one())
        indexed_documents = int(
            self.db.execute(
                select(func.count(Document.id)).where(Document.index_status == "indexed")
            ).scalar_one()
        )
        return {
            "documents": total_documents,
            "effective_documents": effective_documents,
            "chunks": total_chunks,
            "indexed_documents": indexed_documents,
        }
