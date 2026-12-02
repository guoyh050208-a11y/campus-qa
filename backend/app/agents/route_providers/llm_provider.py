"""DeepSeek（OpenAI 兼容）结构化路由提供者。

行为与阶段 5 的 `route(..., use_llm=True)` 一致：
模型路由成功即采用；失败（输出非法 / 超时 / 限流 / 未配置）退回关键词规则，
并把失败原因记录在结果里，让编排层与前端能看到「这是兜底结果」。

隐私约束：调用模型时传入的是 `envelope.sanitized_query`，
绝不把原始问题直接发给外部模型。
"""

from __future__ import annotations

import time

from app.agents.errors import RouteFailedError
from app.agents.route_providers.base import (
    PROVIDER_LLM,
    RouteProviderResult,
)
from app.agents.router import fallback_plan, llm_route, plan_by_rules, reconcile_cross_domain
from app.agents.state import ROUTE_SOURCE_FALLBACK, ROUTE_SOURCE_LLM
from app.core.logging import get_logger, log_extra
from app.schemas.privacy import RoutingEnvelope
from app.services.llm_client import LLMClient, get_llm_client
from app.services.query_understanding import QueryUnderstanding

logger = get_logger(__name__)

# 判定「是否属于降级」的错误分类
_ERROR_TIMEOUT = "timeout"
_ERROR_UNAVAILABLE = "unavailable"
_ERROR_BAD_PAYLOAD = "bad_payload"
_ERROR_NOT_CONFIGURED = "not_configured"


def _classify_error(message: str) -> str:
    """把失败信息归类，便于统计（不保留模型原始输出）。"""
    text = message.lower()
    if "未配置" in message or "not_configured" in text:
        return _ERROR_NOT_CONFIGURED
    if "超时" in message or "timeout" in text or "连接" in message:
        return _ERROR_TIMEOUT
    if "限流" in message or "429" in text or "rate" in text:
        return "rate_limited"
    if "不符合结构化" in message or "json" in text or "schema" in text:
        return _ERROR_BAD_PAYLOAD
    return _ERROR_UNAVAILABLE


class LlmProvider:
    """DeepSeek 结构化路由（失败自动退回规则）。"""

    name = PROVIDER_LLM

    def __init__(self, client: LLMClient | None = None) -> None:
        self._client = client

    @property
    def client(self) -> LLMClient:
        return self._client or get_llm_client()

    def route(
        self,
        understanding: QueryUnderstanding,
        envelope: RoutingEnvelope,
    ) -> RouteProviderResult:
        started = time.perf_counter()
        client = self.client

        if not client.is_configured:
            return self._fallback(
                understanding,
                started,
                reason="未配置 LLM_API_KEY，已按关键词规则分派",
                error=_ERROR_NOT_CONFIGURED,
            )

        try:
            decision = llm_route(understanding, client, sanitized_query=envelope.sanitized_query)
        except RouteFailedError as exc:
            logger.warning("模型路由失败，退回规则路由", extra=log_extra(reason=str(exc)))
            return self._fallback(
                understanding,
                started,
                reason=f"主控输出不可用，已按关键词规则分派：{exc}",
                error=_classify_error(str(exc)),
            )

        # 主控漏判跨领域时用规则补齐（阶段 5 的既有保护）
        rule_decision = plan_by_rules(understanding)
        merged = reconcile_cross_domain(decision, rule_decision)
        if merged is not None:
            logger.info(
                "主控漏判跨领域，已按规则补齐智能体",
                extra=log_extra(llm_agents=decision.agents, merged_agents=merged.agents),
            )
            decision = merged

        decision.source = ROUTE_SOURCE_LLM
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        decision.elapsed_ms = elapsed_ms

        return RouteProviderResult(
            decision=decision,
            provider=PROVIDER_LLM,
            confidence=decision.confidence,
            fallback_used=False,
            degraded=False,
            elapsed_ms=elapsed_ms,
        )

    # ------------------------------------------------------------------

    def _fallback(
        self,
        understanding: QueryUnderstanding,
        started: float,
        *,
        reason: str,
        error: str,
    ) -> RouteProviderResult:
        decision = fallback_plan(understanding, reason=reason)
        decision.source = ROUTE_SOURCE_FALLBACK
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        decision.elapsed_ms = elapsed_ms
        return RouteProviderResult(
            decision=decision,
            provider=PROVIDER_LLM,
            confidence=decision.confidence,
            fallback_used=True,
            degraded=True,
            degraded_reason=reason,
            elapsed_ms=elapsed_ms,
            error=error,
        )


__all__ = ["LlmProvider"]
