"""校园问答接口：SSE 流式问答、历史会话管理与反馈。

SSE 事件协议（前端按 event 名处理）：
    status  过程状态（识别问题 / 检索资料 / 生成回答 / 核对来源），**不含思维链**
    chunk   回答正文增量
    final   结构化结果（小节、引用、耗时、证据判定等）
    error   错误说明

安全约定：
- 只回传模型输出的正文，供应商可能返回的 reasoning_content 等思考字段一律丢弃；
- 会话与消息均按 user_id 隔离，越权访问返回 404。
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from fastapi.responses import StreamingResponse

from app.agents.state import NODE_LABELS
from app.api.deps import AuthCtx, CurrentUserDep, DbSession, require_permissions
from app.core.database import SessionLocal
from app.core.logging import get_logger, log_extra
from app.core.response import ApiResponse, BizError, NotFoundError, PageData, PageMeta
from app.repositories.pagination import PageParams
from app.schemas.qa import (
    AskRequest,
    AskResultOut,
    ConversationDetail,
    ConversationItem,
    DeleteConversationRequest,
    FeedbackRequest,
    MessageItem,
    QaServiceInfo,
    RenameConversationRequest,
    TraceEventOut,
)
from app.services.llm_client import get_llm_client
from app.services.prompts import HIGH_RISK_NOTICE
from app.services.qa_service import QaService
from app.services.qa_trace import trace_for_user
from app.services.retrieval_service import RetrievalFilters

logger = get_logger(__name__)

router = APIRouter(prefix="/qa", tags=["校园问答"])

SSE_HEADERS = {
    "Cache-Control": "no-cache, no-transform",
    "Connection": "keep-alive",
    # Nginx 反向代理下必须关闭缓冲，否则流式会被攒成一次性返回
    "X-Accel-Buffering": "no",
}


def _to_filters(payload: AskRequest) -> RetrievalFilters:
    filters = payload.filters
    if filters is None:
        return RetrievalFilters()
    return RetrievalFilters(
        categories=filters.categories,
        departments=filters.departments,
        effective_statuses=filters.effective_statuses,
        published_from=filters.published_from,
        published_to=filters.published_to,
        document_ids=filters.document_ids,
        include_inactive=filters.include_inactive,
    )


def _sse(event: str, data: dict) -> str:
    """按 SSE 规范格式化一条事件。"""
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


# ============================== 问答 ==============================


@router.post(
    "/ask",
    response_model=ApiResponse[AskResultOut],
    summary="提问（非流式）",
    description=(
        "多智能体协同问答链路：问题理解 → 主控结构化路由 → "
        "（单领域）专业智能体检索并生成 /（跨领域）多智能体协同 + 结果整合 → 答案核验 → 结构化回答。"
        "证据不足时返回固定的「无法确认」答复，不进行推测。"
        "响应包含路由决策、各节点执行记录与核验结论，但不包含模型推理过程。"
    ),
    dependencies=[Depends(require_permissions("qa:ask"))],
)
def ask(
    payload: AskRequest,
    db: DbSession,
    current: CurrentUserDep,
    ctx: AuthCtx,
) -> ApiResponse[AskResultOut]:
    service = QaService(db)
    result = service.orchestrate(
        user_id=current.id,
        question=payload.question,
        conversation_id=payload.conversation_id,
        filters=_to_filters(payload),
        use_llm_rewrite=payload.use_llm_rewrite,
        top_k=payload.top_k,
        use_agents=payload.use_agents,
        trace_enabled=True,
    )
    return ApiResponse.success(AskResultOut(**result.to_dict()))


@router.get(
    "/runs/{run_id}/trace",
    response_model=ApiResponse[list[TraceEventOut]],
    summary="按 run_id 回放本人问答执行轨迹",
    dependencies=[Depends(require_permissions("qa:history"))],
)
def get_run_trace(run_id: UUID, current: CurrentUserDep) -> ApiResponse[list[TraceEventOut]]:
    events = trace_for_user(str(run_id), current.id)
    if events is None:
        raise NotFoundError("轨迹不存在或无权访问")
    return ApiResponse.success([TraceEventOut(**event) for event in events])


@router.post(
    "/ask/stream",
    summary="提问（SSE 流式）",
    description=(
        "以 text/event-stream 返回：status（过程状态）、trace（真实执行事件）、"
        "chunk（正文增量）、final（结构化结果）。"
        "过程状态实时反映当前节点，例如「正在检索教务资料」「正在整合各部门答复」，"
        "只说明系统正在做什么，不包含模型推理过程。"
    ),
    dependencies=[Depends(require_permissions("qa:ask"))],
    response_class=StreamingResponse,
)
def ask_stream(
    payload: AskRequest,
    db: DbSession,
    current: CurrentUserDep,
    ctx: AuthCtx,
) -> StreamingResponse:
    user_id = current.id
    question = payload.question
    conversation_id = payload.conversation_id
    filters = _to_filters(payload)
    use_llm_rewrite = payload.use_llm_rewrite
    use_agents = payload.use_agents
    top_k = payload.top_k

    def event_stream() -> Iterator[str]:
        # 会话与问答记录在流内创建与写入：编排节点只读取数据、不访问数据库，
        # 因此长连接期间不会持有请求级会话，也不会跨线程复用 Session。
        stream_db = SessionLocal()
        try:
            streaming_service = QaService(stream_db)
            for event in streaming_service.stream_orchestrate(
                user_id=user_id,
                question=question,
                conversation_id=conversation_id,
                filters=filters,
                use_llm_rewrite=use_llm_rewrite,
                top_k=top_k,
                use_agents=use_agents,
            ):
                yield _sse(event.event, event.data)
        except BizError as exc:
            yield _sse(
                "error",
                {"message": exc.message, "code": int(exc.code), "conversation_id": conversation_id},
            )
        except Exception as exc:
            logger.error("问答流式处理异常", extra=log_extra(error=str(exc)), exc_info=True)
            yield _sse("error", {"message": "服务处理异常，请稍后重试", "code": 50000})
        finally:
            stream_db.close()

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream; charset=utf-8",
        headers=SSE_HEADERS,
    )


@router.get(
    "/service-info",
    response_model=ApiResponse[QaServiceInfo],
    summary="问答服务自检",
    description=(
        "返回当前模型配置、检索参数、熔断状态与多智能体协同配置（不含任何密钥）。"
        "agents 字段展示每个专业智能体的授权分类范围，便于核对越权风险。"
    ),
)
def service_info(current: CurrentUserDep) -> ApiResponse[QaServiceInfo]:
    from app.agents.domain_agents import AGENT_PROFILES, build_tool
    from app.agents.orchestrator import RunLimits
    from app.core.config import settings

    client = get_llm_client()
    info = client.describe()
    limits = RunLimits.from_settings()

    agents: list[dict] = []
    for name, profile in AGENT_PROFILES.items():
        tool = build_tool(name)
        agents.append(
            {
                "agent": name,
                "label": profile.label,
                "node": profile.node,
                "description": profile.description,
                "scope": tool.describe()["scope"],
                "scope_label": profile.scope_label,
                "status_message": profile.status_message,
            }
        )

    return ApiResponse.success(
        QaServiceInfo(
            llm_model=str(info["model"]),
            llm_configured=bool(info["configured"]),
            llm_base_url=str(info["base_url"]),
            llm_temperature=float(info["temperature"]),
            llm_timeout_seconds=int(info["timeout_seconds"]),
            llm_reasoning_effort=info.get("reasoning_effort"),
            circuit=info["circuit"],  # type: ignore[arg-type]
            retrieval_final_top_k=settings.retrieval_final_top_k,
            retrieval_rrf_k=settings.retrieval_rrf_k,
            min_evidence_score=settings.qa_min_evidence_score,
            rerank_enabled=settings.rerank_enabled,
            agents=agents,
            agent_limits={
                "max_steps": limits.max_steps,
                "max_llm_calls": limits.max_llm_calls,
                "timeout_seconds": limits.timeout_seconds,
                "max_retries": limits.max_retries,
                "max_concurrency": limits.max_concurrency,
                "max_input_chars": limits.max_input_chars,
            },
            simple_path_enabled=settings.agent_simple_path_enabled,
            graph_nodes=list(NODE_LABELS.keys()),
            node_labels=dict(NODE_LABELS),
        )
    )


# ============================== 历史会话 ==============================


def _page_params(
    page: Annotated[int, Query(ge=1, description="页码，从 1 开始")] = 1,
    page_size: Annotated[int, Query(ge=1, le=100, description="每页条数，最大 100")] = 20,
) -> PageParams:
    return PageParams(page=page, page_size=page_size)


@router.get(
    "/conversations",
    response_model=ApiResponse[PageData[ConversationItem]],
    summary="历史会话列表（分页）",
    dependencies=[Depends(require_permissions("qa:history"))],
)
def list_conversations(
    db: DbSession,
    current: CurrentUserDep,
    params: Annotated[PageParams, Depends(_page_params)],
    keyword: Annotated[str | None, Query(max_length=64, description="按标题搜索")] = None,
) -> ApiResponse[PageData[ConversationItem]]:
    result = QaService(db).list_conversations(current.id, params, keyword=keyword)
    return ApiResponse.success(
        PageData(
            items=[ConversationItem.model_validate(item) for item in result.items],
            meta=PageMeta.build(page=result.page, page_size=result.page_size, total=result.total),
        )
    )


@router.get(
    "/conversations/{conversation_id}",
    response_model=ApiResponse[ConversationDetail],
    summary="会话详情",
    dependencies=[Depends(require_permissions("qa:history"))],
)
def get_conversation(
    conversation_id: int, db: DbSession, current: CurrentUserDep
) -> ApiResponse[ConversationDetail]:
    conversation = QaService(db).get_conversation(current.id, conversation_id)
    return ApiResponse.success(ConversationDetail.model_validate(conversation))


@router.get(
    "/conversations/{conversation_id}/messages",
    response_model=ApiResponse[list[MessageItem]],
    summary="会话消息（含结构化回答与引用标识）",
    dependencies=[Depends(require_permissions("qa:history"))],
)
def list_messages(
    conversation_id: int, db: DbSession, current: CurrentUserDep
) -> ApiResponse[list[MessageItem]]:
    items = QaService(db).list_messages(current.id, conversation_id)
    return ApiResponse.success([MessageItem(**item) for item in items])


@router.patch(
    "/conversations/{conversation_id}",
    response_model=ApiResponse[ConversationDetail],
    summary="重命名会话",
    dependencies=[Depends(require_permissions("qa:history"))],
)
def rename_conversation(
    conversation_id: int,
    payload: RenameConversationRequest,
    db: DbSession,
    current: CurrentUserDep,
    ctx: AuthCtx,
) -> ApiResponse[ConversationDetail]:
    conversation = QaService(db).rename_conversation(current.id, conversation_id, payload.title)
    return ApiResponse.success(ConversationDetail.model_validate(conversation), message="会话已重命名")


@router.delete(
    "/conversations/{conversation_id}",
    response_model=ApiResponse[dict],
    summary="删除会话",
    description="软删除会话：界面不再展示，但问答记录保留用于审计与评测。需要显式确认。",
    dependencies=[Depends(require_permissions("qa:history"))],
)
def delete_conversation(
    conversation_id: int,
    payload: DeleteConversationRequest,
    db: DbSession,
    current: CurrentUserDep,
    ctx: AuthCtx,
) -> ApiResponse[dict]:
    result = QaService(db).delete_conversation(current.id, conversation_id)
    return ApiResponse.success(result, message="会话已删除")


# ============================== 反馈 ==============================


@router.post(
    "/records/{qa_record_id}/feedback",
    response_model=ApiResponse[dict],
    summary="对回答点赞或点踩",
    dependencies=[Depends(require_permissions("qa:feedback"))],
)
def submit_feedback(
    qa_record_id: int,
    payload: FeedbackRequest,
    db: DbSession,
    current: CurrentUserDep,
) -> ApiResponse[dict]:
    result = QaService(db).record_feedback(
        current.id, qa_record_id, payload.rating, payload.reason_code, payload.comment
    )
    return ApiResponse.success(result, message="反馈已提交")


@router.get(
    "/my/feedback",
    response_model=ApiResponse[dict],
    summary="我的反馈记录（分页）",
    description=(
        "只返回当前登录用户自己提交过的反馈，便于学生查看处理进度。"
        "不返回其他用户的反馈，也不返回管理员处理备注。"
    ),
    dependencies=[Depends(require_permissions("qa:feedback"))],
)
def my_feedback(
    db: DbSession,
    current: CurrentUserDep,
    page: Annotated[int, Query(ge=1, description="页码，从 1 开始")] = 1,
    page_size: Annotated[int, Query(ge=1, le=50, description="每页条数，最大 50")] = 10,
) -> ApiResponse[dict]:
    return ApiResponse.success(QaService(db).list_my_feedback(current.id, page, page_size))


@router.get(
    "/hints",
    response_model=ApiResponse[dict],
    summary="前端展示用文案",
    description="统一返回免责声明与高风险提示文案，避免前端硬编码不一致。",
)
def hints() -> ApiResponse[dict]:
    return ApiResponse.success(
        {
            "disclaimer": "请以学校最新正式通知为准。",
            "high_risk_notice": HIGH_RISK_NOTICE,
            "evidence_labels": {
                "sufficient": "证据较充分",
                "partial": "证据部分充分",
                "insufficient": "证据不足",
            },
        }
    )
