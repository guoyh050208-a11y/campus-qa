"""提供者注册表：按配置解析并提供统一入口。

放在独立模块是为了避免包 `__init__` 与各提供者模块互相导入造成循环。
"""

from __future__ import annotations

from app.agents.route_providers.base import (
    PROVIDER_CHOICES,
    PROVIDER_HYBRID,
    PROVIDER_JEV,
    PROVIDER_LABELS,
    PROVIDER_LLM,
    PROVIDER_RULE,
    RouteProvider,
    RouteProviderResult,
)
from app.agents.route_providers.hybrid_provider import HybridProvider
from app.agents.route_providers.jev_provider import JevProvider
from app.agents.route_providers.llm_provider import LlmProvider
from app.agents.route_providers.rule_provider import RuleProvider
from app.core.config import settings
from app.core.logging import get_logger, log_extra
from app.schemas.privacy import RoutingEnvelope
from app.services.query_understanding import QueryUnderstanding

logger = get_logger(__name__)


def resolve_provider(name: str | None = None) -> RouteProvider:
    """按名称解析提供者；未知名称回退到 rule（绝不抛异常中断问答）。

    注意：`hybrid` 会构造 JevProvider 与 LlmProvider，
    但 Jev 是否真正参与由 `JevClient.available`（启用 + 有 Key）决定，
    因此**没有 Key 时 hybrid 等价于 llm**，原系统功能不受影响。
    """
    key = (name or settings.agent_route_provider or PROVIDER_HYBRID).strip().lower()
    if key not in PROVIDER_CHOICES:
        logger.warning(
            "未知的路由提供者配置，已回退 rule",
            extra=log_extra(configured=key, choices=list(PROVIDER_CHOICES)),
        )
        key = PROVIDER_RULE

    if key == PROVIDER_RULE:
        return RuleProvider()
    if key == PROVIDER_LLM:
        return LlmProvider()
    if key == PROVIDER_JEV:
        return JevProvider()
    return HybridProvider()


def route_with_provider(
    understanding: QueryUnderstanding,
    envelope: RoutingEnvelope,
    *,
    provider: str | RouteProvider | None = None,
) -> RouteProviderResult:
    """统一入口：执行指定（或配置的）提供者。

    - `provider` 可以是名称字符串或已构造的实例（便于测试注入）；
    - 任何异常都被兜住并降级为规则路由，保证编排链路不中断。
    """
    instance: RouteProvider
    if isinstance(provider, str):
        instance = resolve_provider(provider)
    elif provider is not None:
        instance = provider
    else:
        instance = resolve_provider()

    try:
        return instance.route(understanding, envelope)
    except Exception as exc:  # pragma: no cover - 防御性兜底
        logger.error(
            "路由提供者异常，已回退规则路由",
            extra=log_extra(provider=getattr(instance, "name", "unknown"), error=str(exc)[:200]),
            exc_info=True,
        )
        from app.agents.router import fallback_plan
        from app.agents.state import ROUTE_SOURCE_FALLBACK

        decision = fallback_plan(understanding, reason="路由提供者异常，已按关键词规则分派")
        decision.source = ROUTE_SOURCE_FALLBACK
        return RouteProviderResult(
            decision=decision,
            provider=getattr(instance, "name", PROVIDER_RULE),
            confidence=decision.confidence,
            fallback_used=True,
            degraded=True,
            degraded_reason=f"{type(exc).__name__}: {str(exc)[:120]}",
            error="provider_exception",
        )


def available_provider_names() -> list[str]:
    return list(PROVIDER_CHOICES)


def describe_providers() -> list[dict]:
    """列出四种模式的可用性（供管理端与文档核对）。"""
    from app.services.jev_client import get_jev_client

    jev_status = get_jev_client().status()
    llm_configured = bool(settings.llm_api_key)

    items: list[dict] = []
    for name in PROVIDER_CHOICES:
        if name == PROVIDER_RULE:
            available, note = True, "始终可用（零外部依赖）"
        elif name == PROVIDER_LLM:
            available = llm_configured
            note = "已配置 LLM_API_KEY" if available else "未配置 LLM_API_KEY，会退回规则路由"
        elif name == PROVIDER_JEV:
            available = jev_status == "configured"
            note = {
                "disabled": "JEV_ENABLED=false（可选依赖，默认关闭）",
                "unavailable": "已启用但未配置 JEV_API_KEY",
                "configured": "已启用并配置",
            }.get(jev_status, jev_status)
        else:
            available = True
            note = (
                "Jev 可用 → Jev；否则 → DeepSeek；再失败 → 规则"
                if jev_status == "configured"
                else "Jev 不可用，等价于 llm 模式（DeepSeek，失败退回规则）"
            )
        items.append(
            {
                "name": name,
                "label": PROVIDER_LABELS.get(name, name),
                "available": available,
                "note": note,
                "active": name == settings.agent_route_provider,
            }
        )
    return items


__all__ = [
    "available_provider_names",
    "describe_providers",
    "resolve_provider",
    "route_with_provider",
]
