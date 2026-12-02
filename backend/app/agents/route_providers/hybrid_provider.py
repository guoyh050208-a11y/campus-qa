"""混合路由提供者：Jev → DeepSeek → 关键词规则。

执行顺序（阶段 5.5 明确要求）
----------------------------
```
Jev 高置信度            → 直接采用 Jev 结果（**不再调用 DeepSeek**）
Jev 低置信度 / 失败     → DeepSeek 结构化路由
DeepSeek 失败           → 关键词规则兜底
Jev 未启用 / 无 Key     → 自动等价于 llm 模式（不影响原有问答功能）
```

两条硬约束
----------
1. **省调用**：Jev 高置信度时必须跳过 DeepSeek，这是引入 Jev 的主要收益；
2. **不中断**：任何一级失败都必须产出可执行的 `RouteDecision`。

可观测性
--------
结果里记录 `provider`（实际产出者）与 `attempts`（各环节是否被调用），
供评测脚本统计「DeepSeek 调用次数」「Jev 调用次数」「兜底率」等指标。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

from app.agents.route_providers.base import (
    PROVIDER_HYBRID,
    PROVIDER_JEV,
    PROVIDER_LLM,
    PROVIDER_RULE,
    RouteProviderResult,
)
from app.agents.route_providers.jev_provider import JevProvider
from app.agents.route_providers.llm_provider import LlmProvider
from app.agents.route_providers.rule_provider import RuleProvider
from app.core.logging import get_logger, log_extra
from app.schemas.privacy import RoutingEnvelope
from app.services.query_understanding import QueryUnderstanding

logger = get_logger(__name__)


@dataclass
class ChainTrace:
    """一次混合路由的调用轨迹（供评测统计，不含模型输出）。"""

    jev_called: bool = False
    jev_ok: bool = False
    llm_called: bool = False
    llm_ok: bool = False
    fallback_used: bool = False
    produced_by: str = PROVIDER_RULE
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "jev_called": self.jev_called,
            "jev_ok": self.jev_ok,
            "llm_called": self.llm_called,
            "llm_ok": self.llm_ok,
            "fallback_used": self.fallback_used,
            "produced_by": self.produced_by,
            "errors": self.errors,
        }


class HybridProvider:
    """混合路由：优先 Jev，其次 DeepSeek，最后规则。"""

    name = PROVIDER_HYBRID

    def __init__(
        self,
        *,
        jev: JevProvider | None = None,
        llm: LlmProvider | None = None,
        rule: RuleProvider | None = None,
    ) -> None:
        self.jev = jev or JevProvider()
        self.llm = llm or LlmProvider()
        self.rule = rule or RuleProvider()

    # ------------------------------------------------------------------

    def route(
        self,
        understanding: QueryUnderstanding,
        envelope: RoutingEnvelope,
    ) -> RouteProviderResult:
        result, _trace = self.route_with_trace(understanding, envelope)
        return result

    def route_with_trace(
        self,
        understanding: QueryUnderstanding,
        envelope: RoutingEnvelope,
    ) -> tuple[RouteProviderResult, ChainTrace]:
        """执行混合链路并返回调用轨迹。"""
        started = time.perf_counter()
        trace = ChainTrace()

        # ---- 第 1 级：Jev ----
        if self.jev.client.available:
            trace.jev_called = True
            result = self.jev.route(understanding, envelope)
            if result.decision.source == "jev":
                trace.jev_ok = True
                trace.produced_by = PROVIDER_JEV
                return self._finalize(result, trace, started, provider=PROVIDER_JEV), trace
            trace.errors.append(result.degraded_reason or "jev_low_confidence")
            logger.info(
                "Jev 未给出高置信度结果，转入 DeepSeek 路由",
                extra=log_extra(reason=(result.degraded_reason or "")[:80]),
            )
        else:
            trace.errors.append("jev_not_available")
            logger.info(
                "Jev 未启用或未配置，hybrid 等价于 llm 模式",
                extra=log_extra(status=self.jev.client.status()),
            )

        # ---- 第 2 级：DeepSeek ----
        trace.llm_called = True
        llm_result = self.llm.route(understanding, envelope)
        if not llm_result.degraded:
            trace.llm_ok = True
            trace.produced_by = PROVIDER_LLM
            return self._finalize(llm_result, trace, started, provider=PROVIDER_LLM), trace

        trace.errors.append(llm_result.degraded_reason or "llm_failed")

        # ---- 第 3 级：规则兜底 ----
        rule_result = self.rule.route(understanding, envelope)
        trace.fallback_used = True
        trace.produced_by = PROVIDER_RULE
        return self._finalize(rule_result, trace, started, provider=PROVIDER_RULE), trace

    # ------------------------------------------------------------------

    def _finalize(
        self,
        result: RouteProviderResult,
        trace: ChainTrace,
        started: float,
        *,
        provider: str,
    ) -> RouteProviderResult:
        """统一收尾：provider 标为 hybrid、补上端到端耗时与降级标记。

        走到第 3 级（规则兜底）时，语义与阶段 5 的「模型失败退回规则」一致：
        决策来源标为 `fallback`，让前端与管理端能看出「这是兜底结果」，
        而不是一次正常的规则路由。
        """
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        result.provider = PROVIDER_HYBRID
        result.elapsed_ms = elapsed_ms
        result.degraded = bool(trace.fallback_used)

        if trace.fallback_used:
            from app.agents.state import ROUTE_SOURCE_FALLBACK

            result.decision.source = ROUTE_SOURCE_FALLBACK
            result.decision.fallback_used = True
            result.fallback_used = True
            result.degraded_reason = result.degraded_reason or "Jev 与 DeepSeek 均不可用，已按关键词规则分派"
        return result


__all__ = ["ChainTrace", "HybridProvider"]
