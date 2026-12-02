"""统一路由提供者接口。

设计目标
--------
1. **可插拔**：四种路由方式（rule / llm / jev / hybrid）实现同一个协议，
   由配置 `AGENT_ROUTE_PROVIDER` 选择；
2. **统一出口**：所有提供者最终返回项目既有的 `RouteDecision`，
   LangGraph 完全不感知路由来源；
3. **统一结果**：复用既有 `RouteResult` 作为结果载体（它已经有
   `decision` / `fallback_used` / `source` / `degraded` / `degraded_reason` 五个字段，
   本阶段只补 `provider` 与 `confidence`），不重复造一套模型；
4. **默认安全**：任何提供者都必须返回可执行的决策（`plans` 非空），
   不允许因为外部依赖失败让问答中断。

与阶段 5 的关系
---------------
阶段 5 的 `router.py` 里已经有 `plan_by_rules()` / `llm_route()` / `fallback_plan()`，
它们是本模块四个实现的**内部构件**，不做重复实现：
`RuleProvider` → `plan_by_rules`，`LlmProvider` → `llm_route` + `fallback_plan`，
`HybridProvider` → `JevProvider` 与 `LlmProvider` 的组合。
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from app.agents.state import ROUTE_SOURCE_RULE, RouteDecision, RouteResult
from app.schemas.privacy import RoutingEnvelope
from app.services.query_understanding import QueryUnderstanding

# ---------------------------------------------------------------------------
# 提供者名称
# ---------------------------------------------------------------------------

PROVIDER_RULE = "rule"
PROVIDER_LLM = "llm"
PROVIDER_JEV = "jev"
PROVIDER_HYBRID = "hybrid"

PROVIDER_CHOICES: tuple[str, ...] = (
    PROVIDER_RULE,
    PROVIDER_LLM,
    PROVIDER_JEV,
    PROVIDER_HYBRID,
)

PROVIDER_LABELS: dict[str, str] = {
    PROVIDER_RULE: "关键词规则",
    PROVIDER_LLM: "DeepSeek 结构化路由",
    PROVIDER_JEV: "Jev 语义路由",
    PROVIDER_HYBRID: "混合路由（Jev → DeepSeek → 规则）",
}


# ---------------------------------------------------------------------------
# 结果模型
# ---------------------------------------------------------------------------


class RouteProviderResult:
    """统一的提供者输出。

    为什么是一个独立的 dataclass 而不是继承 `RouteResult`：
    后者是 `@dataclass`，子类新增带默认值的字段会因「基类已有默认值」的
    字段顺序规则报 TypeError（实测踩到）。这里显式组合，字段与
    `RouteResult` 保持同名同义，并提供 `to_route_result()` 做无损转换。

    字段说明
    --------
    provider        实际产出结果的提供者（可能与请求的模式不同，例如 hybrid 由 jev 产出）
    confidence      该结果的置信度（0~1）；规则路由通常较低，模型路由较高
    fallback_used   是否走了兜底路径（外部提供者失败后降级）
    degraded        是否处于降级状态（失败、超时、限流、输出非法等）
    degraded_reason 降级原因摘要（面向日志与管理端，不含模型原始输出）
    elapsed_ms      该提供者内部耗时（不含上游编排的其它环节）
    error           简短错误分类（如 timeout / unauthorized / rate_limited / bad_payload）
    """

    __slots__ = (
        "confidence",
        "decision",
        "degraded",
        "degraded_reason",
        "elapsed_ms",
        "error",
        "fallback_used",
        "provider",
    )

    def __init__(
        self,
        *,
        decision: RouteDecision,
        provider: str = ROUTE_SOURCE_RULE,
        confidence: float = 0.0,
        fallback_used: bool = False,
        degraded: bool = False,
        degraded_reason: str = "",
        elapsed_ms: int = 0,
        error: str = "",
    ) -> None:
        self.decision = decision
        self.provider = provider
        self.confidence = confidence
        self.fallback_used = fallback_used
        self.degraded = degraded
        self.degraded_reason = degraded_reason
        self.elapsed_ms = elapsed_ms
        self.error = error

    # ------------------------------------------------------------------

    @property
    def source(self) -> str:
        """与 `RouteResult.source` 对齐：取决策自身的来源。"""
        return self.decision.source

    @property
    def source_label(self) -> str:
        return PROVIDER_LABELS.get(self.provider, self.provider)

    def to_route_result(self) -> RouteResult:
        """转换为阶段 5 的 `RouteResult`（供只关心 decision 的旧调用方使用）。"""
        return RouteResult(
            decision=self.decision,
            fallback_used=self.fallback_used,
            source=self.decision.source,
            degraded=self.degraded,
            degraded_reason=self.degraded_reason,
        )

    def to_dict(self) -> dict:
        payload = self.decision.to_dict()
        payload.update(
            {
                "provider": self.provider,
                "provider_label": self.source_label,
                "confidence": round(self.confidence, 4),
                "fallback_used": self.fallback_used,
                "degraded": self.degraded,
                "degraded_reason": self.degraded_reason,
                "elapsed_ms": self.elapsed_ms,
                "error": self.error,
            }
        )
        return payload

    def __repr__(self) -> str:  # pragma: no cover - 调试友好
        return (
            f"<RouteProviderResult provider={self.provider} agents={self.decision.agents} "
            f"confidence={self.confidence:.2f} fallback={self.fallback_used}>"
        )


# ---------------------------------------------------------------------------
# 协议
# ---------------------------------------------------------------------------


@runtime_checkable
class RouteProvider(Protocol):
    """路由提供者协议。

    实现必须满足：
    - 只读输入（`understanding` 与 `envelope`），不修改调用方状态；
    - 永远返回 `RouteProviderResult`，且 `decision.plans` 非空；
    - 不得抛出未捕获异常（外部依赖失败要转成兜底结果）；
    - **不得直接使用 `understanding.raw_query`**：面向外部服务的文本必须取
      `envelope.sanitized_query`，这是隐私边界。
    """

    name: str

    def route(
        self,
        understanding: QueryUnderstanding,
        envelope: RoutingEnvelope,
    ) -> RouteProviderResult:
        """产出路由决策。"""
        ...


__all__ = [
    "PROVIDER_CHOICES",
    "PROVIDER_HYBRID",
    "PROVIDER_JEV",
    "PROVIDER_LABELS",
    "PROVIDER_LLM",
    "PROVIDER_RULE",
    "RouteDecision",
    "RouteProvider",
    "RouteProviderResult",
    "RoutingEnvelope",
]
