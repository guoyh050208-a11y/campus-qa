"""系统信息接口：供前端启动时自检与展示，不泄露任何密钥。"""

from __future__ import annotations

from fastapi import APIRouter
from sqlalchemy import func

from app import __version__
from app.api.deps import DbSession
from app.core.config import settings
from app.core.milvus_client import PYMILVUS_AVAILABLE
from app.core.response import ApiResponse
from app.models.document import Document, DocumentChunk, EffectiveStatus
from app.schemas.health import KnowledgeOverview, SystemMeta
from app.services.document_service import CATEGORY_CHOICES, CATEGORY_LABELS

router = APIRouter(prefix="/meta", tags=["系统"])


@router.get("", response_model=ApiResponse[SystemMeta], summary="系统基础信息")
def get_meta() -> ApiResponse[SystemMeta]:
    return ApiResponse.success(
        SystemMeta(
            app=settings.app_name,
            version=__version__,
            env=settings.app_env,
            llm_model=settings.llm_model,
            llm_configured=bool(settings.llm_api_key),
            embedding_model=settings.embedding_model_name,
            embedding_device=settings.embedding_device,
            milvus_collection=settings.milvus_collection,
            milvus_sdk_installed=PYMILVUS_AVAILABLE,
            retrieval_final_top_k=settings.retrieval_final_top_k,
            agent_max_steps=settings.agent_max_steps,
        )
    )


@router.get(
    "/knowledge",
    response_model=ApiResponse[KnowledgeOverview],
    summary="公开资料概览（学生端首页用）",
    description=(
        "只统计**已生效**的公开资料数量与分类分布，用于首页展示「已收录多少资料」。"
        "不返回任何草稿、停用资料或内部统计口径，也不包含管理员视图中的检索指标。"
    ),
)
def get_knowledge_overview(db: DbSession) -> ApiResponse[KnowledgeOverview]:
    retrievable = EffectiveStatus.RETRIEVABLE

    total_documents = int(
        db.query(func.count(Document.id)).filter(Document.effective_status.in_(retrievable)).scalar() or 0
    )
    total_chunks = int(
        db.query(func.count(DocumentChunk.id))
        .join(Document, Document.id == DocumentChunk.document_id)
        .filter(Document.effective_status.in_(retrievable))
        .scalar()
        or 0
    )

    rows = (
        db.query(Document.category, func.count(Document.id))
        .filter(Document.effective_status.in_(retrievable))
        .group_by(Document.category)
        .all()
    )
    counts = {str(code or ""): int(count) for code, count in rows}
    # 分类按系统预设顺序返回，没有资料的分类也列出（数量为 0），
    # 这样首页的分类导航不会因为某类暂时没有资料而消失。
    categories = [
        {"code": code, "label": CATEGORY_LABELS.get(code, code), "documents": counts.get(code, 0)}
        for code in CATEGORY_CHOICES
    ]

    departments = sorted(
        {
            str(row.department)
            for row in db.query(Document.department)
            .filter(Document.effective_status.in_(retrievable))
            .filter(Document.department.isnot(None))
            .distinct()
            .all()
            if row.department
        }
    )

    return ApiResponse.success(
        KnowledgeOverview(
            documents=total_documents,
            chunks=total_chunks,
            categories=categories,
            departments=departments,
            updated_at=db.query(func.max(Document.updated_at))
            .filter(Document.effective_status.in_(retrievable))
            .scalar(),
        )
    )
