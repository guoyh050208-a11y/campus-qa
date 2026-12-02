"""管理端控制台接口：问答记录、用户反馈、审计日志、系统参数与运行统计。

权限：全部要求管理端角色 + 具体权限点（`qa:read_all` / `feedback:read` /
`audit:read` / `config:read` / `stats:read`）。前端只用来决定是否展示入口，
真正的校验在这里完成。

隐私与安全：
- 问答记录不返回模型隐藏推理内容，只返回对外可见的回答、引用与过程元数据；
- 系统参数不返回任何密钥，只返回「是否已配置」；
- 反馈处理写入审计日志。
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select

from app import __version__
from app.api.deps import AuthCtx, DbSession, FullAdminDep, require_admin_role, require_permissions
from app.core.config import settings
from app.core.logging import get_logger, log_extra
from app.core.response import ApiResponse, BizCode, BizError, PageData, PageMeta
from app.models.document import EffectiveStatus, IndexStatus
from app.models.qa import (
    AnswerStatus,
    AuditAction,
    AuditLog,
    EvidenceStatus,
    Feedback,
    FeedbackRating,
    RiskLevel,
)
from app.repositories.admin_console_repo import (
    AuditRepository,
    FeedbackRepository,
    QaRecordRepository,
    StatsRepository,
)
from app.repositories.audit_repo import AuditRepository as AuditWriter
from app.repositories.pagination import PageParams
from app.schemas.admin_console import (
    AuditLogItem,
    CatalogSnapshot,
    ConfigGroup,
    FeedbackHandleRequest,
    FeedbackListItem,
    FeedbackSummary,
    QaFeedbackItem,
    QaRecordDetail,
    QaRecordItem,
    QaRetrievalRefItem,
    QaRunItem,
    SecretStatus,
    StatsOverview,
    SystemConfigSnapshot,
)
from app.services.document_service import CATEGORY_CHOICES, CATEGORY_LABELS

logger = get_logger(__name__)

router = APIRouter(prefix="/admin", tags=["管理端-控制台"])


def _page_params(
    page: Annotated[int, Query(ge=1, description="页码，从 1 开始")] = 1,
    page_size: Annotated[int, Query(ge=1, le=100, description="每页条数，最大 100")] = 20,
) -> PageParams:
    return PageParams(page=page, page_size=page_size)


PageParamsDep = Annotated[PageParams, Depends(_page_params)]


def _to_page(items: list, params: PageParams, total: int) -> PageData:
    return PageData(items=items, meta=PageMeta.build(params.page, params.page_size, total))


# =============================================================================
# 问答记录
# =============================================================================


@router.get(
    "/qa-records",
    response_model=ApiResponse[PageData[QaRecordItem]],
    summary="问答记录列表（分页）",
    description="支持关键词、领域、风险等级、回答状态、证据充分性与时间区间过滤。",
    dependencies=[Depends(require_admin_role), Depends(require_permissions("qa:read_all"))],
)
def list_qa_records(
    db: DbSession,
    params: PageParamsDep,
    keyword: Annotated[str | None, Query(max_length=64)] = None,
    category: Annotated[str | None, Query(max_length=32)] = None,
    risk_level: Annotated[str | None, Query(max_length=16)] = None,
    answer_status: Annotated[str | None, Query(max_length=16)] = None,
    evidence_status: Annotated[str | None, Query(max_length=16)] = None,
    user_id: Annotated[int | None, Query(ge=1)] = None,
    is_cross_domain: Annotated[bool | None, Query()] = None,
    has_feedback: Annotated[bool | None, Query()] = None,
    date_from: Annotated[datetime | None, Query()] = None,
    date_to: Annotated[datetime | None, Query()] = None,
) -> ApiResponse[PageData[QaRecordItem]]:
    for value, allowed, label in (
        (category, CATEGORY_CHOICES, "领域"),
        (risk_level, RiskLevel.ALL, "风险等级"),
        (answer_status, AnswerStatus.ALL, "回答状态"),
        (evidence_status, EvidenceStatus.ALL, "证据充分性"),
    ):
        if value is not None and value not in allowed:
            raise BizError(f"{label}取值不合法", BizCode.PARAM_ERROR, http_status=400)

    repo = QaRecordRepository(db)
    result = repo.list_records(
        params,
        keyword=keyword,
        category=category,
        risk_level=risk_level,
        answer_status=answer_status,
        evidence_status=evidence_status,
        user_id=user_id,
        is_cross_domain=is_cross_domain,
        has_feedback=has_feedback,
        date_from=date_from,
        date_to=date_to,
    )

    names = repo.usernames([int(row.user_id) for row in result.items if row.user_id])
    # 一次性取回本页记录的「是否已有反馈」，避免逐条查询
    record_ids = [int(row.id) for row in result.items]
    feedback_ids: set[int] = set()
    if record_ids:
        stmt = select(Feedback.qa_record_id).where(Feedback.qa_record_id.in_(record_ids))
        feedback_ids = {int(item) for item in db.execute(stmt).scalars().all()}

    items = [
        QaRecordItem(
            id=int(row.id),
            user_id=int(row.user_id) if row.user_id else None,
            user_label=names.get(int(row.user_id), "") if row.user_id else "匿名",
            conversation_id=int(row.conversation_id) if row.conversation_id else None,
            request_id=row.request_id,
            question=row.question,
            category=row.category,
            risk_level=row.risk_level,
            is_cross_domain=bool(row.is_cross_domain),
            route_agents=list(row.route_agents or []),
            answer_status=row.answer_status,
            evidence_status=row.evidence_status,
            verify_passed=row.verify_passed,
            retrieval_ms=int(row.retrieval_ms or 0),
            generation_ms=int(row.generation_ms or 0),
            total_ms=int(row.total_ms or 0),
            llm_calls=int(row.llm_calls or 0),
            model_name=row.model_name,
            agent_steps=int(row.agent_steps or 0),
            has_feedback=int(row.id) in feedback_ids,
            created_at=row.created_at,
        )
        for row in result.items
    ]
    return ApiResponse.success(_to_page(items, params, result.total))


@router.get(
    "/qa-records/{record_id}",
    response_model=ApiResponse[QaRecordDetail],
    summary="问答记录详情",
    description="包含回答全文、引用片段、节点执行记录与反馈。**不含模型隐藏推理内容**。",
    dependencies=[Depends(require_admin_role), Depends(require_permissions("qa:read_all"))],
)
def get_qa_record(
    record_id: int,
    db: DbSession,
) -> ApiResponse[QaRecordDetail]:
    repo = QaRecordRepository(db)
    record = repo.get_record(record_id)
    if record is None:
        raise BizError("问答记录不存在", BizCode.NOT_FOUND, http_status=404)

    names = repo.usernames([int(record.user_id)] if record.user_id else [])
    refs = repo.list_refs(record_id)
    feedbacks = repo.list_feedbacks(record_id)
    runs = [
        QaRunItem(
            node=str(item.get("node", "")),
            label=str(item.get("label", "")),
            status=str(item.get("status", "")),
            elapsed_ms=int(item.get("elapsed_ms") or 0),
            llm_calls=int(item.get("llm_calls") or 0),
            detail=str(item.get("detail", ""))[:500],
        )
        for item in (record.agent_runs or [])
        if isinstance(item, dict)
    ]

    return ApiResponse.success(
        QaRecordDetail(
            id=int(record.id),
            user_id=int(record.user_id) if record.user_id else None,
            user_label=names.get(int(record.user_id), "") if record.user_id else "匿名",
            conversation_id=int(record.conversation_id) if record.conversation_id else None,
            request_id=record.request_id,
            question=record.question,
            category=record.category,
            risk_level=record.risk_level,
            is_cross_domain=bool(record.is_cross_domain),
            route_agents=list(record.route_agents or []),
            answer_status=record.answer_status,
            evidence_status=record.evidence_status,
            verify_passed=record.verify_passed,
            retrieval_ms=int(record.retrieval_ms or 0),
            generation_ms=int(record.generation_ms or 0),
            total_ms=int(record.total_ms or 0),
            llm_calls=int(record.llm_calls or 0),
            model_name=record.model_name,
            agent_steps=int(record.agent_steps or 0),
            has_feedback=bool(feedbacks),
            created_at=record.created_at,
            answer=record.answer,
            normalized_question=record.normalized_question,
            route_decision=record.route_decision,
            verify_notes=list(record.verify_notes or []),
            refs=[QaRetrievalRefItem.model_validate(item) for item in refs],
            runs=runs,
            feedbacks=[QaFeedbackItem.model_validate(item) for item in feedbacks],
        )
    )


# =============================================================================
# 用户反馈
# =============================================================================


@router.get(
    "/feedback/summary",
    response_model=ApiResponse[FeedbackSummary],
    summary="反馈统计",
    dependencies=[Depends(require_admin_role), Depends(require_permissions("feedback:read"))],
)
def feedback_summary(db: DbSession) -> ApiResponse[FeedbackSummary]:
    data = StatsRepository(db).feedback_overview()
    return ApiResponse.success(FeedbackSummary(**data))


@router.get(
    "/feedback",
    response_model=ApiResponse[PageData[FeedbackListItem]],
    summary="用户反馈列表（分页）",
    dependencies=[Depends(require_admin_role), Depends(require_permissions("feedback:read"))],
)
def list_feedback(
    db: DbSession,
    params: PageParamsDep,
    rating: Annotated[str | None, Query(max_length=16)] = None,
    handled: Annotated[bool | None, Query()] = None,
    reason_code: Annotated[str | None, Query(max_length=32)] = None,
    keyword: Annotated[str | None, Query(max_length=64)] = None,
    date_from: Annotated[datetime | None, Query()] = None,
    date_to: Annotated[datetime | None, Query()] = None,
) -> ApiResponse[PageData[FeedbackListItem]]:
    if rating is not None and rating not in FeedbackRating.ALL:
        raise BizError("反馈类型取值不合法", BizCode.PARAM_ERROR, http_status=400)

    repo = FeedbackRepository(db)
    result = repo.list_feedbacks(
        params,
        rating=rating,
        handled=handled,
        reason_code=reason_code,
        keyword=keyword,
        date_from=date_from,
        date_to=date_to,
    )
    record_ids = [int(row.qa_record_id) for row in result.items]
    questions = repo.questions_for(record_ids)
    categories = repo.categories_for(record_ids)
    names = QaRecordRepository(db).usernames([int(row.user_id) for row in result.items if row.user_id])

    items = [
        FeedbackListItem(
            id=int(row.id),
            qa_record_id=int(row.qa_record_id),
            user_id=int(row.user_id) if row.user_id else None,
            user_label=names.get(int(row.user_id), "") if row.user_id else "匿名",
            rating=row.rating,
            reason_code=row.reason_code,
            comment=row.comment,
            handled=bool(row.handled),
            handled_by=int(row.handled_by) if row.handled_by else None,
            handled_at=row.handled_at,
            created_at=row.created_at,
            question=questions.get(int(row.qa_record_id), ""),
            category=categories.get(int(row.qa_record_id), ""),
        )
        for row in result.items
    ]
    return ApiResponse.success(_to_page(items, params, result.total))


@router.patch(
    "/feedback/{feedback_id}",
    response_model=ApiResponse[FeedbackListItem],
    summary="标记反馈处理状态",
    dependencies=[
        Depends(require_admin_role),
        Depends(require_permissions("feedback:read")),
    ],
)
def handle_feedback(
    feedback_id: int,
    payload: FeedbackHandleRequest,
    db: DbSession,
    current: FullAdminDep,
    ctx: AuthCtx,
) -> ApiResponse[FeedbackListItem]:
    repo = FeedbackRepository(db)
    feedback = repo.get(feedback_id)
    if feedback is None:
        raise BizError("反馈不存在", BizCode.NOT_FOUND, http_status=404)

    feedback.handled = payload.handled
    feedback.handled_by = int(current.user.id) if payload.handled else None
    feedback.handled_at = datetime.now(UTC).replace(tzinfo=None) if payload.handled else None
    db.add(feedback)

    AuditWriter(db).create(
        AuditLog(
            actor_id=current.user.id,
            actor_username=current.user.username,
            action=AuditAction.FEEDBACK_HANDLED,
            target_type="feedback",
            target_id=str(feedback_id),
            detail={"handled": payload.handled, "note": payload.note or ""},
            ip=ctx.ip,
            request_id=ctx.request_id,
            result="success",
        )
    )
    db.commit()
    logger.info(
        "反馈处理状态已更新",
        extra=log_extra(feedback_id=feedback_id, handled=payload.handled),
    )

    questions = repo.questions_for([int(feedback.qa_record_id)])
    categories = repo.categories_for([int(feedback.qa_record_id)])
    names = QaRecordRepository(db).usernames([int(feedback.user_id)] if feedback.user_id else [])
    return ApiResponse.success(
        FeedbackListItem(
            id=int(feedback.id),
            qa_record_id=int(feedback.qa_record_id),
            user_id=int(feedback.user_id) if feedback.user_id else None,
            user_label=names.get(int(feedback.user_id), "") if feedback.user_id else "匿名",
            rating=feedback.rating,
            reason_code=feedback.reason_code,
            comment=feedback.comment,
            handled=bool(feedback.handled),
            handled_by=int(feedback.handled_by) if feedback.handled_by else None,
            handled_at=feedback.handled_at,
            created_at=feedback.created_at,
            question=questions.get(int(feedback.qa_record_id), ""),
            category=categories.get(int(feedback.qa_record_id), ""),
        ),
        message="反馈已标记为已处理" if payload.handled else "反馈已标记为待处理",
    )


# =============================================================================
# 审计日志
# =============================================================================


@router.get(
    "/audit-logs/actions",
    response_model=ApiResponse[list[str]],
    summary="审计操作类型清单",
    dependencies=[Depends(require_admin_role), Depends(require_permissions("audit:read"))],
)
def audit_actions(db: DbSession) -> ApiResponse[list[str]]:
    return ApiResponse.success(AuditRepository(db).actions())


@router.get(
    "/audit-logs",
    response_model=ApiResponse[PageData[AuditLogItem]],
    summary="审计日志（分页）",
    dependencies=[Depends(require_admin_role), Depends(require_permissions("audit:read"))],
)
def list_audit_logs(
    db: DbSession,
    params: PageParamsDep,
    action: Annotated[str | None, Query(max_length=64)] = None,
    actor: Annotated[str | None, Query(max_length=64)] = None,
    result: Annotated[str | None, Query(pattern="^(success|failure)$")] = None,
    keyword: Annotated[str | None, Query(max_length=64)] = None,
    date_from: Annotated[datetime | None, Query()] = None,
    date_to: Annotated[datetime | None, Query()] = None,
) -> ApiResponse[PageData[AuditLogItem]]:
    repo = AuditRepository(db)
    page = repo.list_logs(
        params,
        action=action,
        actor=actor,
        result=result,
        keyword=keyword,
        date_from=date_from,
        date_to=date_to,
    )
    items = [AuditLogItem.model_validate(row) for row in page.items]
    return ApiResponse.success(_to_page(items, params, page.total))


# =============================================================================
# 分类与部门目录
# =============================================================================


@router.get(
    "/catalog",
    response_model=ApiResponse[CatalogSnapshot],
    summary="分类与部门目录（真实文档数量）",
    dependencies=[Depends(require_admin_role), Depends(require_permissions("document:read"))],
)
def get_catalog(db: DbSession) -> ApiResponse[CatalogSnapshot]:
    data = StatsRepository(db).catalog()
    # 补上标签，且把「有文档但不在预设分类里」的取值也列出来（不隐藏异常数据）
    for item in data["categories"]:
        item["label"] = CATEGORY_LABELS.get(item["code"], item["code"])
    return ApiResponse.success(CatalogSnapshot(**data))


# =============================================================================
# 系统参数
# =============================================================================


def _mask(value: object) -> str:
    return "已配置" if value else "未配置"


def _jev_circuit_summary() -> str:
    """熔断器的实时状态摘要（供管理端展示，不含任何密钥）。"""
    try:
        from app.services.jev_client import get_jev_client

        return get_jev_client().circuit.snapshot().describe()
    except Exception as exc:  # pragma: no cover - 读取失败不应让配置页 500
        logger.warning("读取 Jev 熔断状态失败", extra=log_extra(error=type(exc).__name__))
        return "未知"


@router.get(
    "/system/config",
    response_model=ApiResponse[SystemConfigSnapshot],
    summary="系统运行参数（脱敏）",
    description="只返回可公开的运行参数与「密钥是否已配置」，**绝不返回密钥内容**。",
    dependencies=[Depends(require_admin_role), Depends(require_permissions("config:read"))],
)
def get_system_config() -> ApiResponse[SystemConfigSnapshot]:
    from app.services.pdf_extractors import describe_engines

    groups = [
        ConfigGroup(
            group="model",
            label="模型与生成",
            items=[
                {"key": "LLM_MODEL", "label": "对话模型", "value": settings.llm_model},
                {"key": "LLM_BASE_URL", "label": "接口地址", "value": settings.llm_base_url},
                {
                    "key": "LLM_TIMEOUT_SECONDS",
                    "label": "单次超时（秒）",
                    "value": settings.llm_timeout_seconds,
                },
                {"key": "LLM_MAX_RETRIES", "label": "最大重试次数", "value": settings.llm_max_retries},
                {
                    "key": "EMBEDDING_MODEL",
                    "label": "向量模型",
                    "value": settings.embedding_model_name,
                    "note": f"本地目录 {settings.embedding_model_dir}",
                },
            ],
        ),
        ConfigGroup(
            group="retrieval",
            label="检索",
            items=[
                {
                    "key": "RETRIEVAL_DENSE_TOP_K",
                    "label": "稠密召回数",
                    "value": settings.retrieval_dense_top_k,
                },
                {
                    "key": "RETRIEVAL_SPARSE_TOP_K",
                    "label": "稀疏召回数",
                    "value": settings.retrieval_sparse_top_k,
                },
                {"key": "RETRIEVAL_RRF_K", "label": "RRF 常数 k", "value": settings.retrieval_rrf_k},
                {
                    "key": "RETRIEVAL_FINAL_TOP_K",
                    "label": "最终返回条数",
                    "value": settings.retrieval_final_top_k,
                },
                {
                    "key": "QA_MIN_EVIDENCE_SCORE",
                    "label": "证据充分性下限",
                    "value": settings.qa_min_evidence_score,
                },
                {
                    "key": "RETRIEVAL_ALLOW_INACTIVE_DOCS",
                    "label": "允许检索未生效资料",
                    "value": settings.retrieval_allow_inactive_docs,
                    "note": "生产环境必须为 false，否则过期资料会被引用",
                },
            ],
        ),
        ConfigGroup(
            group="agent",
            label="多智能体",
            items=[
                {"key": "AGENT_ROUTE_PROVIDER", "label": "路由模式", "value": settings.agent_route_provider},
                {
                    "key": "AGENT_MAX_LLM_CALLS",
                    "label": "单次问答模型调用上限",
                    "value": settings.agent_max_llm_calls,
                },
                {
                    "key": "AGENT_TIMEOUT_SECONDS",
                    "label": "编排超时（秒）",
                    "value": settings.agent_timeout_seconds,
                },
                {
                    "key": "AGENT_SIMPLE_PATH_ENABLED",
                    "label": "启用快速路径",
                    "value": settings.agent_simple_path_enabled,
                },
                {
                    "key": "AGENT_LLM_ROUTE_ENABLED",
                    "label": "使用模型路由",
                    "value": settings.agent_llm_route_enabled,
                },
                {
                    "key": "AGENT_LLM_VERIFY_ENABLED",
                    "label": "追加模型核验",
                    "value": settings.agent_llm_verify_enabled,
                },
            ],
        ),
        ConfigGroup(
            group="privacy",
            label="隐私与外部服务",
            items=[
                {
                    "key": "PRIVACY_FILTER_ENABLED",
                    "label": "启用脱敏",
                    "value": settings.privacy_filter_enabled,
                },
                {
                    "key": "PRIVACY_MAX_QUERY_CHARS",
                    "label": "外发文本长度上限",
                    "value": settings.privacy_max_query_chars,
                },
                {"key": "JEV_ENABLED", "label": "启用 Jev 外部判定", "value": settings.jev_enabled},
                {"key": "JEV_BASE_URL", "label": "Jev 地址", "value": settings.jev_base_url},
                {"key": "JEV_DECIDE_PATH", "label": "Jev 判定路径", "value": settings.jev_decide_path},
                {"key": "JEV_MODEL", "label": "Jev 判定模型", "value": settings.jev_model},
                {
                    "key": "JEV_TIMEOUT_SECONDS",
                    "label": "Jev 超时（秒）",
                    "value": settings.jev_timeout_seconds,
                },
                {
                    "key": "JEV_CIRCUIT_FAILURE_THRESHOLD",
                    "label": "熔断阈值（连续失败次数）",
                    "value": settings.jev_circuit_failure_threshold,
                },
                {
                    "key": "JEV_CIRCUIT_OPEN_SECONDS",
                    "label": "熔断时长（秒）",
                    "value": settings.jev_circuit_open_seconds,
                    "note": "到期后半开，只放 1 次探测；探测失败则熔断更久",
                },
                {
                    "key": "JEV_CIRCUIT_OPEN_SECONDS_EXTENDED",
                    "label": "半开探测失败后的熔断时长（秒）",
                    "value": settings.jev_circuit_open_seconds_extended,
                },
                {
                    "key": "JEV_RATE_LIMIT_BACKOFF_SECONDS",
                    "label": "429 指数退避序列（秒）",
                    "value": settings.jev_rate_limit_backoff_seconds,
                    "note": "限流不计入熔断，只退避重试",
                },
                {
                    "key": "JEV_CIRCUIT_TRIP_ON_DEGRADED",
                    "label": "判定退化是否计入熔断",
                    "value": settings.jev_circuit_trip_on_degraded,
                    "note": "默认为否：判定退化只是这一题判不准，交给下一级路由即可",
                },
                {
                    "key": "JEV_CIRCUIT_STATE",
                    "label": "熔断器当前状态",
                    "value": _jev_circuit_summary(),
                },
            ],
        ),
        ConfigGroup(
            group="parsing",
            label="文档解析",
            items=[
                {
                    "key": "PDF_TEXT_QUALITY_ENABLED",
                    "label": "启用文本质量闸门",
                    "value": settings.pdf_text_quality_enabled,
                },
                {
                    "key": "PDF_MIN_COMMON_HANZI_COVERAGE",
                    "label": "常用字覆盖率下限",
                    "value": settings.pdf_min_common_hanzi_coverage,
                },
                {"key": "PDFTOTEXT_PATH", "label": "pdftotext 路径", "value": settings.pdftotext_path},
                {
                    "key": "PDF_ENGINES",
                    "label": "解析引擎",
                    "value": describe_engines(),
                },
            ],
        ),
        ConfigGroup(
            group="chunk",
            label="分块",
            items=[
                {"key": "CHUNK_MAX_CHARS", "label": "单块上限", "value": settings.chunk_max_chars},
                {"key": "CHUNK_OVERLAP_CHARS", "label": "重叠字符数", "value": settings.chunk_overlap_chars},
                {"key": "CHUNK_MIN_CHARS", "label": "单块下限", "value": settings.chunk_min_chars},
            ],
        ),
        ConfigGroup(
            group="security",
            label="限流与会话",
            items=[
                {"key": "RATE_LIMIT_ENABLED", "label": "启用限流", "value": settings.rate_limit_enabled},
                {"key": "RATE_LIMIT_ASK", "label": "问答限流", "value": settings.rate_limit_ask},
                {"key": "RATE_LIMIT_LOGIN", "label": "登录限流", "value": settings.rate_limit_login},
                {
                    "key": "ACCESS_TOKEN_EXPIRE_MINUTES",
                    "label": "访问令牌有效期（分钟）",
                    "value": settings.access_token_expire_minutes,
                },
            ],
        ),
        ConfigGroup(
            group="status",
            label="运行状态",
            items=[
                {"key": "APP_ENV", "label": "运行环境", "value": settings.app_env},
                {"key": "MILVUS_COLLECTION", "label": "向量集合", "value": settings.milvus_collection},
                {
                    "key": "UPLOAD_MAX_SIZE_MB",
                    "label": "上传大小上限（MB）",
                    "value": settings.upload_max_size_mb,
                },
                {
                    "key": "EFFECTIVE_STATUSES",
                    "label": "可检索的生效状态",
                    "value": list(EffectiveStatus.RETRIEVABLE),
                },
                {"key": "INDEX_STATUSES", "label": "索引状态取值", "value": list(IndexStatus.ALL)},
            ],
        ),
    ]

    secrets = [
        SecretStatus(key="LLM_API_KEY", label="对话模型密钥", configured=bool(settings.llm_api_key)),
        SecretStatus(key="JEV_API_KEY", label="Jev 密钥", configured=bool(settings.jev_api_key)),
    ]

    components: list[dict] = []
    try:
        from app.api.v1.routes.health import _collect

        report = _collect([])
        components = [
            {"name": item.name, "status": item.status, "detail": item.detail, "latency_ms": item.latency_ms}
            for item in report.components
        ]
    except Exception as exc:  # pragma: no cover - 健康检查失败不应让配置页 500
        logger.warning("系统参数页读取组件状态失败", extra=log_extra(error=type(exc).__name__))

    return ApiResponse.success(
        SystemConfigSnapshot(
            app_env=settings.app_env,
            app_version=__version__,
            groups=groups,
            secrets=secrets,
            components=components,
        )
    )


# =============================================================================
# 运行统计
# =============================================================================


@router.get(
    "/stats/overview",
    response_model=ApiResponse[StatsOverview],
    summary="检索与模型运行统计",
    description="全部指标由真实数据表聚合得出，不含任何示例或估算数字。",
    dependencies=[Depends(require_admin_role), Depends(require_permissions("stats:read"))],
)
def stats_overview(db: DbSession) -> ApiResponse[StatsOverview]:
    repo = StatsRepository(db)
    feedback = repo.feedback_overview()
    data = StatsOverview(
        generated_at=datetime.now(UTC),
        knowledge=repo.knowledge(),
        qa=repo.qa_overview(),
        retrieval=repo.retrieval_overview(),
        feedback=FeedbackSummary(**feedback),
        conversations=repo.conversation_overview(),
        verification=repo.verification(),
        agents=repo.agent_usage(),
        route_sources=repo.route_source_distribution(),
        answer_statuses=repo.answer_status_distribution(),
        evidence_statuses=repo.evidence_distribution(),
        categories=repo.category_distribution(),
        risk_levels=repo.risk_distribution(),
        recent_questions=repo.recent_questions(),
    )
    return ApiResponse.success(data)
