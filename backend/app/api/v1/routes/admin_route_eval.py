"""管理员路由评测接口（阶段 5.5）。

定位
----
只做**路由对照实验**：同一个问题分别用 rule / llm / jev / hybrid 跑一遍路由，
返回各自的选择结果与耗时。**不调用完整问答生成**，因此：
- 不会写 qa_records、不消耗生成配额；
- 不给学生开放：普通学生接口不接受 `route_provider` 参数。

安全约束
--------
1. 双门校验：`require_admin_role` + 具体权限点（`config:read`）；
2. 生产环境可用 `ROUTE_EVALUATION_ENABLED=false` 完全关闭；
3. 响应只回问题**长度**与脱敏统计，不回原文、不回 API Key、不回模型原始输出；
4. 评测输入同样经过统一脱敏入口，绝不把原值发给外部服务。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends

from app.agents.domain_agents import AGENT_PROFILES
from app.agents.route_providers import (
    PROVIDER_CHOICES,
    PROVIDER_LABELS,
    resolve_provider,
)
from app.api.deps import require_admin_role, require_permissions
from app.core.config import settings
from app.core.logging import get_logger, log_extra
from app.core.response import ApiResponse, BizCode, BizError
from app.schemas.route_evaluation import (
    RouteEvaluationItem,
    RouteEvaluationRequest,
    RouteEvaluationResponse,
)
from app.services.jev_client import get_jev_client
from app.services.privacy_filter import sanitize_query
from app.services.query_understanding import understand_question

logger = get_logger(__name__)

router = APIRouter(prefix="/admin", tags=["管理端"])


def _ensure_enabled() -> None:
    if not settings.route_evaluation_enabled:
        raise BizError("路由评测接口已关闭", BizCode.FORBIDDEN, http_status=403)


@router.post(
    "/route-evaluation",
    response_model=ApiResponse[RouteEvaluationResponse],
    summary="路由对照评测（管理员）",
    description=(
        "对同一问题分别运行 rule / llm / jev / hybrid 四种路由，返回各自的选择结果、"
        "置信度、耗时与错误摘要。只做路由，不生成回答；输入统一脱敏。"
    ),
    dependencies=[Depends(require_admin_role), Depends(require_permissions("config:read"))],
)
def evaluate_route(payload: RouteEvaluationRequest) -> ApiResponse[RouteEvaluationResponse]:
    _ensure_enabled()

    question = payload.question
    # 统一脱敏入口：与正式问答链路使用同一套规则
    sanitized = sanitize_query(
        question,
        detected_risk="low",
        available_agents=list(AGENT_PROFILES.keys()),
    )
    envelope = sanitized.envelope
    understanding = understand_question(question, use_llm_rewrite=False)

    results: list[RouteEvaluationItem] = []
    for name in payload.resolved_providers():
        # 每个模式独立构造实例，避免相互影响内部状态
        instance = resolve_provider(name)
        try:
            outcome = instance.route(understanding, envelope)
        except Exception as exc:  # pragma: no cover - 防御性
            logger.error(
                "路由评测失败",
                extra=log_extra(provider=name, error=f"{type(exc).__name__}"),
            )
            results.append(
                RouteEvaluationItem(
                    provider=name,
                    available=False,
                    error=f"{type(exc).__name__}: {str(exc)[:120]}",
                )
            )
            continue

        decision = outcome.decision
        results.append(
            RouteEvaluationItem(
                provider=name,
                produced_by=outcome.provider,
                available=True,
                agents=list(decision.agents),
                primary_domain=decision.primary_domain,
                is_cross_domain=decision.is_cross_domain,
                complexity=decision.complexity,
                risk_level=decision.risk_level,
                confidence=round(float(outcome.confidence or decision.confidence or 0.0), 4),
                source=decision.source,
                fallback_used=outcome.fallback_used,
                degraded=outcome.degraded,
                elapsed_ms=outcome.elapsed_ms,
                # reason 由本地生成，不含模型原始输出
                reason=decision.reason[:120],
                error=outcome.error,
            )
        )

    jev_status = get_jev_client().status()
    logger.info(
        "路由评测完成",
        extra=log_extra(
            providers=payload.resolved_providers(),
            redactions=len(sanitized.records),
            jev_status=jev_status,
        ),
    )

    return ApiResponse.success(
        RouteEvaluationResponse(
            question_length=len(question),
            contains_personal_data=envelope.contains_personal_data,
            redaction_types=list(envelope.redaction_types),
            injection_risk=envelope.injection_risk,
            active_provider=settings.agent_route_provider,
            jev_status=jev_status,
            results=results,
        )
    )


@router.get(
    "/route-providers",
    response_model=ApiResponse[dict],
    summary="查看路由模式可用性（管理员）",
    description="返回四种路由模式的可用性、当前生效模式与 Jev 状态（不含任何密钥）。",
    dependencies=[Depends(require_admin_role), Depends(require_permissions("config:read"))],
)
def list_route_providers() -> ApiResponse[dict]:
    from app.agents.route_providers import describe_providers

    return ApiResponse.success(
        {
            "active": settings.agent_route_provider,
            "choices": list(PROVIDER_CHOICES),
            "labels": PROVIDER_LABELS,
            "providers": describe_providers(),
            "jev": get_jev_client().describe(),
            "evaluation_enabled": settings.route_evaluation_enabled,
        }
    )
