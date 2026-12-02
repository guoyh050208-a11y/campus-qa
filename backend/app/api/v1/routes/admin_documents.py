"""管理端知识文档接口：上传、列表、详情、版本、状态、索引与删除。

权限点：
- `document:upload`：上传文档
- `document:manage`：修改元数据、状态、重新索引、删除
- `document:read`：查看列表与详情
- `stats:read`：查看知识库统计
"""

from __future__ import annotations

from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, Query, UploadFile

from app.api.deps import (
    AuthCtx,
    DbSession,
    FullAdminDep,
    require_admin_role,
    require_permissions,
)
from app.core.config import settings
from app.core.response import ApiResponse, BizCode, BizError, PageData, PageMeta
from app.repositories.pagination import PageParams
from app.schemas.document import (
    ChunkItem,
    DeleteDocumentRequest,
    DeleteResult,
    DocumentDetail,
    DocumentItem,
    IndexOutcome,
    IndexTaskItem,
    KnowledgeStatistics,
    PublishRevisionRequest,
    PublishRevisionResult,
    UpdateDocumentRequest,
    UpdateStatusRequest,
    UploadResult,
    VectorStoreInfo,
    VersionItem,
)
from app.schemas.retrieval import RetrievalPreviewHit, RetrievalPreviewRequest, RetrievalPreviewResult
from app.services.document_service import DocumentService
from app.services.retrieval_service import RetrievalFilters, retrieve
from app.vector.embedding import get_embedder
from app.vector.store import MilvusStore, VectorHit

router = APIRouter(prefix="/admin/documents", tags=["管理端-知识文档"])


def _page_params(
    page: Annotated[int, Query(ge=1, description="页码，从 1 开始")] = 1,
    page_size: Annotated[int, Query(ge=1, le=100, description="每页条数，最大 100")] = 20,
) -> PageParams:
    return PageParams(page=page, page_size=page_size)


PageParamsDep = Annotated[PageParams, Depends(_page_params)]


def _to_detail(document, service: DocumentService) -> DocumentDetail:  # type: ignore[no-untyped-def]
    """把 ORM 文档转换为详情响应，并附带最近一次索引任务。"""
    detail = DocumentDetail.model_validate(document)
    task = service.latest_task(document.id)
    if task is not None:
        detail.latest_task = IndexTaskItem.model_validate(task)
    return detail


def _hit_to_schema(hit: VectorHit) -> RetrievalPreviewHit:
    """把检索命中转换为接口响应模型。

    注意：必须显式映射 `published_at` 与 `dense_similarity`，
    遗漏字段会静默回落到模型默认值（0 / None），
    曾导致「发布时间过滤看似失效」的误判。
    """
    return RetrievalPreviewHit(
        chunk_id=hit.chunk_id,
        document_id=hit.document_id,
        score=hit.score,
        rank=hit.rank,
        channel=hit.channel,
        content=hit.content,
        title=hit.title,
        department=hit.department,
        category=hit.category,
        page_number=hit.page_number,
        heading=hit.heading,
        effective_status=hit.effective_status,
        version=hit.version,
        source_url=hit.source_url,
        published_at=hit.published_at,
        dense_similarity=hit.dense_similarity,
    )


# ============================== 概览 ==============================


@router.get(
    "/statistics",
    response_model=ApiResponse[KnowledgeStatistics],
    summary="知识库概览",
    dependencies=[Depends(require_admin_role), Depends(require_permissions("document:read"))],
)
def knowledge_statistics(db: DbSession) -> ApiResponse[KnowledgeStatistics]:
    data = DocumentService(db).statistics()
    store = MilvusStore()
    vector_count = 0
    try:
        if store.has_collection():
            vector_count = store.count()
    except Exception:
        vector_count = 0

    return ApiResponse.success(
        KnowledgeStatistics(
            documents=int(data["documents"]),
            effective_documents=int(data["effective_documents"]),
            chunks=int(data["chunks"]),
            indexed_documents=int(data["indexed_documents"]),
            effective_status_distribution=data["effective_status_distribution"],  # type: ignore[arg-type]
            index_status_distribution=data["index_status_distribution"],  # type: ignore[arg-type]
            categories=data["categories"],  # type: ignore[arg-type]
            vector_row_count=vector_count,
        )
    )


@router.get(
    "/vector-store",
    response_model=ApiResponse[VectorStoreInfo],
    summary="向量库结构自检",
    description="展示 Milvus Collection 的字段、索引类型与 BM25 Function，用于确认第 8-10 项要求。",
    dependencies=[Depends(require_admin_role), Depends(require_permissions("document:read"))],
)
def vector_store_info() -> ApiResponse[VectorStoreInfo]:
    store = MilvusStore()
    info = store.describe()
    index_types: dict[str, str] = {}
    try:
        if info.get("exists"):
            for item in store.client.list_indexes(store.collection_name):
                described = store.client.describe_index(store.collection_name, item)
                index_types[str(item)] = str(described.get("index_type", ""))
    except Exception:
        index_types = {}

    embedder_info = get_embedder().info()
    return ApiResponse.success(
        VectorStoreInfo(
            collection=str(info.get("collection", settings.milvus_collection)),
            exists=bool(info.get("exists")),
            row_count=int(info.get("row_count", 0) or 0),
            dimension=settings.embedding_dense_dim,
            fields=list(info.get("fields", [])),
            functions=[
                {
                    "name": item.get("name"),
                    "type": str(item.get("type")),
                    "input_field_names": item.get("input_field_names"),
                    "output_field_names": item.get("output_field_names"),
                }
                for item in info.get("functions", [])
            ],
            index_types=index_types,
            embedding_model=embedder_info.model_name,
            embedding_device=embedder_info.device,
        )
    )


# ============================== 索引任务 ==============================
# 注意：静态路径（/tasks/list）必须声明在动态路径（/{document_id}）之前，
# 否则 FastAPI 会先用 /{document_id} 匹配到 "tasks" 并触发 int 解析失败。


@router.get(
    "/tasks/list",
    response_model=ApiResponse[PageData[IndexTaskItem]],
    summary="索引任务列表（分页）",
    dependencies=[Depends(require_admin_role), Depends(require_permissions("document:read"))],
)
def list_tasks(
    db: DbSession,
    params: PageParamsDep,
    document_id: Annotated[int | None, Query(ge=1)] = None,
    status: Annotated[str | None, Query(max_length=16)] = None,
) -> ApiResponse[PageData[IndexTaskItem]]:
    result = DocumentService(db).list_tasks(params, document_id=document_id, status=status)
    return ApiResponse.success(
        PageData(
            items=[IndexTaskItem.model_validate(item) for item in result.items],
            meta=PageMeta.build(page=result.page, page_size=result.page_size, total=result.total),
        )
    )


@router.get(
    "/tasks/{task_id}",
    response_model=ApiResponse[dict],
    summary="索引任务进度",
    description="供前端轮询索引进度（解析/分块/向量化/完成）。",
    dependencies=[Depends(require_admin_role), Depends(require_permissions("document:read"))],
)
def task_progress(task_id: int, db: DbSession) -> ApiResponse[dict]:
    return ApiResponse.success(DocumentService(db).task_progress(task_id))


# ============================== 列表与详情 ==============================


@router.get(
    "",
    response_model=ApiResponse[PageData[DocumentItem]],
    summary="文档列表（分页）",
    dependencies=[Depends(require_admin_role), Depends(require_permissions("document:read"))],
)
def list_documents(
    db: DbSession,
    params: PageParamsDep,
    keyword: Annotated[str | None, Query(max_length=128, description="按标题模糊匹配")] = None,
    category: Annotated[str | None, Query(max_length=32)] = None,
    department: Annotated[str | None, Query(max_length=64)] = None,
    effective_status: Annotated[str | None, Query(max_length=16)] = None,
    index_status: Annotated[str | None, Query(max_length=16)] = None,
) -> ApiResponse[PageData[DocumentItem]]:
    result = DocumentService(db).list_documents(
        params,
        keyword=keyword,
        category=category,
        department=department,
        effective_status=effective_status,
        index_status=index_status,
    )
    return ApiResponse.success(
        PageData(
            items=[DocumentItem.model_validate(item) for item in result.items],
            meta=PageMeta.build(page=result.page, page_size=result.page_size, total=result.total),
        )
    )


@router.get(
    "/{document_id}",
    response_model=ApiResponse[DocumentDetail],
    summary="文档详情",
    dependencies=[Depends(require_admin_role), Depends(require_permissions("document:read"))],
)
def get_document(document_id: int, db: DbSession) -> ApiResponse[DocumentDetail]:
    service = DocumentService(db)
    document = service.get_document(document_id)
    return ApiResponse.success(_to_detail(document, service))


@router.get(
    "/{document_id}/versions",
    response_model=ApiResponse[list[VersionItem]],
    summary="文档版本列表",
    dependencies=[Depends(require_admin_role), Depends(require_permissions("document:read"))],
)
def list_versions(document_id: int, db: DbSession) -> ApiResponse[list[VersionItem]]:
    items = DocumentService(db).list_versions(document_id)
    return ApiResponse.success([VersionItem.model_validate(item) for item in items])


@router.get(
    "/{document_id}/chunks",
    response_model=ApiResponse[PageData[ChunkItem]],
    summary="文档分块列表（分页）",
    dependencies=[Depends(require_admin_role), Depends(require_permissions("document:read"))],
)
def list_chunks(
    document_id: int,
    db: DbSession,
    params: PageParamsDep,
) -> ApiResponse[PageData[ChunkItem]]:
    service = DocumentService(db)
    items = service.list_chunks(document_id, limit=params.limit, offset=params.offset)
    total = service.count_chunks(document_id)
    return ApiResponse.success(
        PageData(
            items=[ChunkItem.model_validate(item) for item in items],
            meta=PageMeta.build(page=params.page, page_size=params.page_size, total=total),
        )
    )


# ============================== 上传与更新 ==============================


@router.post(
    "/upload",
    response_model=ApiResponse[UploadResult],
    summary="上传知识文档并建立索引",
    description=(
        "支持 PDF / DOCX / TXT / Markdown。服务端会依次校验文件名、扩展名、MIME、"
        "内容签名与大小，随后解析正文与页码、清洗页眉页脚、按标题层级分块、"
        "生成 BGE-M3 稠密向量并写入 Milvus（BM25 稀疏向量由 Milvus 自动生成）。"
    ),
    dependencies=[Depends(require_permissions("document:upload"))],
)
async def upload_document(
    db: DbSession,
    current: FullAdminDep,
    ctx: AuthCtx,
    file: Annotated[UploadFile, File(description="待上传的文档")],
    title: Annotated[str | None, Form(max_length=255)] = None,
    category: Annotated[str, Form(max_length=32)] = "notice",
    department: Annotated[str | None, Form(max_length=64)] = None,
    version: Annotated[str, Form(max_length=32)] = "v1.0",
    effective_status: Annotated[str, Form(max_length=16)] = "draft",
    published_at: Annotated[date | None, Form()] = None,
    effective_from: Annotated[date | None, Form()] = None,
    effective_to: Annotated[date | None, Form()] = None,
    doc_number: Annotated[str | None, Form(max_length=64)] = None,
    source_url: Annotated[str | None, Form(max_length=512)] = None,
    summary: Annotated[str | None, Form(max_length=512)] = None,
    auto_index: Annotated[bool, Form(description="是否立即建立索引")] = True,
    allow_duplicate: Annotated[bool, Form(description="允许内容重复的文件")] = False,
) -> ApiResponse[UploadResult]:
    if effective_status != "draft":
        raise BizError(
            "新上传政策须先以草稿入库并核验，再通过状态操作发布",
            BizCode.PARAM_ERROR,
            http_status=400,
        )
    # 最多读到上限后 1 字节，超大上传不能先被完整读入内存。
    content = await file.read(settings.upload_max_size_mb * 1024 * 1024 + 1)

    service = DocumentService(db)
    document, index_result = service.upload(
        filename=file.filename,
        declared_mime=file.content_type,
        content=content,
        title=title,
        category=category,
        department=department,
        version=version,
        effective_status=effective_status,
        published_at=published_at,
        effective_from=effective_from,
        effective_to=effective_to,
        doc_number=doc_number,
        source_url=source_url,
        summary=summary,
        actor=current.user,
        auto_index=auto_index,
        allow_duplicate=allow_duplicate,
    )

    outcome = None
    if index_result is not None:
        outcome = IndexOutcome.from_result(index_result)

    message = "上传成功并已完成索引" if outcome else "上传成功，尚未建立索引"
    return ApiResponse.success(
        UploadResult(
            document=_to_detail(document, service),
            index_result=outcome,
            message=message,
        ),
        message=message,
    )


@router.post(
    "/{document_id}/revisions/upload",
    response_model=ApiResponse[UploadResult],
    summary="上传政策新版并以草稿建立独立索引",
    dependencies=[
        Depends(require_permissions("document:upload")),
        Depends(require_permissions("document:manage")),
    ],
)
async def upload_document_revision(
    document_id: int,
    db: DbSession,
    current: FullAdminDep,
    ctx: AuthCtx,
    file: Annotated[UploadFile, File(description="新版政策文件")],
    version: Annotated[str, Form(min_length=1, max_length=32)],
    changelog: Annotated[str, Form(min_length=1, max_length=512)],
    published_at: Annotated[date | None, Form()] = None,
) -> ApiResponse[UploadResult]:
    content = await file.read(settings.upload_max_size_mb * 1024 * 1024 + 1)
    service = DocumentService(db)
    document, result = service.upload_revision(
        document_id,
        filename=file.filename,
        declared_mime=file.content_type,
        content=content,
        version=version,
        changelog=changelog,
        published_at=published_at,
        actor=current.user,
    )
    return ApiResponse.success(
        UploadResult(
            document=_to_detail(document, service),
            index_result=IndexOutcome.from_result(result) if result else None,
            message="新版已索引为草稿，请核验后发布",
        )
    )


@router.post(
    "/{document_id}/publish",
    response_model=ApiResponse[PublishRevisionResult],
    summary="发布已核验的政策新版并替代旧版",
    dependencies=[Depends(require_permissions("document:manage"))],
)
def publish_document_revision(
    document_id: int,
    payload: PublishRevisionRequest,
    db: DbSession,
    current: FullAdminDep,
    ctx: AuthCtx,
) -> ApiResponse[PublishRevisionResult]:
    service = DocumentService(db)
    candidate, old_id, warning = service.publish_revision(document_id, current.user, payload.reason)
    return ApiResponse.success(
        PublishRevisionResult(
            document=_to_detail(candidate, service),
            superseded_document_id=old_id,
            warning=warning,
        ),
        message=warning or "新版已生效，旧版已被替代",
    )


@router.put(
    "/{document_id}",
    response_model=ApiResponse[DocumentDetail],
    summary="修改文档元数据",
    dependencies=[Depends(require_permissions("document:manage"))],
)
def update_document(
    document_id: int,
    payload: UpdateDocumentRequest,
    db: DbSession,
    current: FullAdminDep,
    ctx: AuthCtx,
) -> ApiResponse[DocumentDetail]:
    values = payload.model_dump(exclude={"version", "changelog", "regenerate_version"}, exclude_unset=True)
    service = DocumentService(db)
    document = service.update_metadata(
        document_id,
        values=values,
        version=payload.version,
        changelog=payload.changelog,
        regenerate_version=payload.regenerate_version,
        actor=current.user,
    )
    return ApiResponse.success(_to_detail(document, service), message="文档已更新")


@router.patch(
    "/{document_id}/status",
    response_model=ApiResponse[DocumentDetail],
    summary="修改生效状态",
    description="停用或失效后，该文档不再参与正常检索与回答。",
    dependencies=[Depends(require_permissions("document:manage"))],
)
def update_status(
    document_id: int,
    payload: UpdateStatusRequest,
    db: DbSession,
    current: FullAdminDep,
    ctx: AuthCtx,
) -> ApiResponse[DocumentDetail]:
    service = DocumentService(db)
    document = service.set_effective_status(
        document_id, payload.effective_status, current.user, payload.reason
    )
    return ApiResponse.success(_to_detail(document, service), message="生效状态已更新")


@router.post(
    "/{document_id}/reindex",
    response_model=ApiResponse[IndexOutcome],
    summary="重新索引",
    description="重新解析、分块、向量化并覆盖写入；旧向量会先被删除，避免重复与孤儿向量。",
    dependencies=[Depends(require_permissions("document:manage"))],
)
def reindex_document(
    document_id: int,
    db: DbSession,
    current: FullAdminDep,
    ctx: AuthCtx,
) -> ApiResponse[IndexOutcome]:
    result = DocumentService(db).reindex(document_id, current.user)
    return ApiResponse.success(
        IndexOutcome.from_result(result),
        message="重新索引完成",
    )


@router.delete(
    "/{document_id}",
    response_model=ApiResponse[DeleteResult],
    summary="删除文档",
    description="先删除 Milvus 中该文档的全部向量，再删除数据库记录与物理文件；需要显式确认。",
    dependencies=[Depends(require_permissions("document:manage"))],
)
def delete_document(
    document_id: int,
    payload: DeleteDocumentRequest,
    db: DbSession,
    current: FullAdminDep,
    ctx: AuthCtx,
) -> ApiResponse[DeleteResult]:
    result = DocumentService(db).delete_document(document_id, current.user, payload.reason)
    return ApiResponse.success(
        DeleteResult(**result),  # type: ignore[arg-type]
        message="文档及其向量索引已删除",
    )


# ============================== 检索预览 ==============================


@router.post(
    "/retrieval-preview",
    response_model=ApiResponse[RetrievalPreviewResult],
    summary="检索预览（验证文档已可检索）",
    description=(
        "对已索引的知识执行一次完整混合检索：问题规范化与查询改写 → 元数据过滤 → "
        "BGE-M3 稠密检索 → Milvus BM25 全文检索 → RRF 融合排序，并给出证据充分性判定。"
        "用于管理端确认入库结果是否可被召回以及召回质量。"
    ),
    dependencies=[Depends(require_admin_role), Depends(require_permissions("document:read"))],
)
def retrieval_preview(payload: RetrievalPreviewRequest) -> ApiResponse[RetrievalPreviewResult]:
    filters = RetrievalFilters(
        categories=[payload.category] if payload.category else [],
        departments=[payload.department] if payload.department else [],
        effective_statuses=payload.effective_statuses or [],
        published_from=payload.published_from,
        published_to=payload.published_to,
        document_ids=[payload.document_id] if payload.document_id else [],
        include_inactive=payload.include_inactive,
    )
    outcome = retrieve(
        payload.query,
        filters=filters,
        use_llm_rewrite=payload.use_llm_rewrite,
        top_k=payload.final_top_k,
    )

    understanding = outcome.understanding
    return ApiResponse.success(
        RetrievalPreviewResult(
            query=understanding.normalized_query,
            filter_expr=outcome.filter_expr,
            normalized_query=understanding.normalized_query,
            rewrite_queries=understanding.rewrite_queries,
            rewrite_source=understanding.rewrite_source,
            domains=understanding.domains,
            primary_domain=understanding.primary_domain,
            risk_level=understanding.risk_level,
            is_multi_domain=understanding.is_multi_domain,
            evidence_status=outcome.evidence_status,
            evidence_note=outcome.evidence_note,
            dense_hits=[_hit_to_schema(item) for item in outcome.dense_hits],
            sparse_hits=[_hit_to_schema(item) for item in outcome.sparse_hits],
            fused_hits=[_hit_to_schema(item) for item in outcome.top_hits],
            elapsed_ms=outcome.elapsed_ms,
            dense_ms=outcome.dense_ms,
            sparse_ms=outcome.sparse_ms,
        )
    )
