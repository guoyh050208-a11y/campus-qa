"""可插拔路由提供者包（阶段 5.5）。

对外只暴露 `resolve_provider()` 与 `route_with_provider()` 两个入口：

    provider = resolve_provider(settings.agent_route_provider)
    result = route_with_provider(understanding, envelope, provider=...)

LangGraph 只消费 `result.decision`（`RouteDecision`），不感知路由来源。
"""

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
from app.agents.route_providers.hybrid_provider import ChainTrace, HybridProvider
from app.agents.route_providers.jev_provider import JevMapping, JevProvider, map_jev_decision
from app.agents.route_providers.llm_provider import LlmProvider
from app.agents.route_providers.registry import (
    available_provider_names,
    describe_providers,
    resolve_provider,
    route_with_provider,
)
from app.agents.route_providers.rule_provider import RuleProvider

__all__ = [
    "PROVIDER_CHOICES",
    "PROVIDER_HYBRID",
    "PROVIDER_JEV",
    "PROVIDER_LABELS",
    "PROVIDER_LLM",
    "PROVIDER_RULE",
    "ChainTrace",
    "HybridProvider",
    "JevMapping",
    "JevProvider",
    "LlmProvider",
    "RouteProvider",
    "RouteProviderResult",
    "RuleProvider",
    "available_provider_names",
    "describe_providers",
    "map_jev_decision",
    "resolve_provider",
    "route_with_provider",
]
