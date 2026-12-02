"""规则路由提供者：只用关键词规则，零外部依赖。

行为与阶段 5 的 `plan_by_rules()` 完全一致，因此：
- 不需要 API Key，任何环境下都可用；
- 作为所有其它提供者的最终兜底。
"""

from __future__ import annotations

import time

from app.agents.route_providers.base import (
    PROVIDER_RULE,
    RouteProviderResult,
)
from app.agents.router import plan_by_rules
from app.agents.state import ROUTE_SOURCE_RULE
from app.schemas.privacy import RoutingEnvelope
from app.services.query_understanding import QueryUnderstanding


class RuleProvider:
    """关键词规则路由。"""

    name = PROVIDER_RULE

    def route(
        self,
        understanding: QueryUnderstanding,
        envelope: RoutingEnvelope,
    ) -> RouteProviderResult:
        started = time.perf_counter()
        decision = plan_by_rules(understanding)
        decision.source = ROUTE_SOURCE_RULE
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        decision.elapsed_ms = elapsed_ms

        return RouteProviderResult(
            decision=decision,
            provider=PROVIDER_RULE,
            confidence=decision.confidence,
            fallback_used=False,
            degraded=False,
            elapsed_ms=elapsed_ms,
        )


__all__ = ["RuleProvider"]
