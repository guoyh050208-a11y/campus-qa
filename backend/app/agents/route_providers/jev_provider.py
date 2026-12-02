"""Jev 路由提供者：把 Jev 的判定结果映射为 `RouteDecision`。

决策规则（阶段 5.5 第五段，阈值全部来自配置）
------------------------------------------
1. `primary_domain` 置信度不低于 `JEV_PRIMARY_CONFIDENCE` 才允许独立采用；
2. 某领域「需要概率」不低于 `JEV_AGENT_THRESHOLD` 才选择对应智能体；
3. 选出一个智能体 → `complexity=simple`、`is_cross_domain=false`；
4. 选出两个及以上 → `complexity=complex`、`is_cross_domain=true`；
5. 没有任何领域达到阈值 → **不随意选择默认智能体**：
   - `jev` 模式进入关键词规则兜底；
   - `hybrid` 模式由上层交给 DeepSeek（本类通过 `low_confidence=True` 表达）；
6. 主领域与「需要的领域」严重冲突（主领域未达阈值、但别的领域达标）→ 标记低置信度；
7. 高风险 → `risk_level=high`，从而禁止进入无核验快速路径
   （`should_use_fast_path()` 已实现该判断）；
8. Jev 不能决定「证据是否充分/能否回答」——那由 Milvus 检索与答案核验决定，
   本模块不写 `evidence_status`；
9. 最多选择三个现有智能体；
10. 禁止构造不存在的智能体（领域到智能体的映射只走 `agent_for_domain`）。

阈值是**初始经验值**，需要用 `scripts/evaluate_router.py` 的标注集校准。
"""

from __future__ import annotations

import time
from dataclasses import dataclass

from app.agents.domain_agents import AGENT_LABELS, agent_for_domain
from app.agents.route_providers.base import (
    PROVIDER_JEV,
    RouteProviderResult,
)
from app.agents.router import MAX_PLANS, MAX_SUB_QUESTION_CHARS, fallback_plan
from app.agents.state import (
    COMPLEXITY_COMPLEX,
    COMPLEXITY_SIMPLE,
    ROUTE_SOURCE_FALLBACK,
    ROUTE_SOURCE_JEV,
    RouteDecision,
    RoutePlan,
)
from app.core.config import settings
from app.core.logging import get_logger, log_extra
from app.models.qa import RiskLevel
from app.schemas.privacy import RoutingEnvelope
from app.services.jev_client import (
    DOMAIN_UNKNOWN,
    JevCallResult,
    JevClient,
    JevDecision,
    get_jev_client,
)
from app.services.query_understanding import DOMAIN_LABELS, QueryUnderstanding

logger = get_logger(__name__)

# 低置信度原因（面向日志与评测统计，不含模型原始输出）
REASON_DISABLED = "disabled"
REASON_NOT_CONFIGURED = "not_configured"
REASON_ERROR = "error"
REASON_LOW_PRIMARY = "low_primary_confidence"
REASON_NO_AGENT = "no_agent_above_threshold"
REASON_CONFLICT = "domain_conflict"


@dataclass
class JevMapping:
    """Jev 判定 → 路由决策的映射结果。"""

    decision: RouteDecision | None = None
    confidence: float = 0.0
    low_confidence: bool = False
    reason_code: str = ""
    reason_text: str = ""


def map_jev_decision(
    jev: JevDecision,
    understanding: QueryUnderstanding,
    *,
    envelope: RoutingEnvelope,
) -> JevMapping:
    """把 Jev 判定映射为 `RouteDecision`（纯函数，便于单测）。"""
    question = envelope.sanitized_query or understanding.raw_query
    primary = jev.primary_domain
    primary_prob = jev.primary_domain_probability

    # ---- 规则 1：主领域置信度门控 ----
    if primary == DOMAIN_UNKNOWN or (
        primary_prob is not None and primary_prob < settings.jev_primary_confidence
    ):
        return JevMapping(
            low_confidence=True,
            reason_code=REASON_LOW_PRIMARY,
            reason_text=(
                f"Jev 主领域置信度不足（{primary}={primary_prob if primary_prob is not None else '未知'} "
                f"< {settings.jev_primary_confidence}）"
            ),
        )
    if primary_prob is None:
        # 未返回概率时不能当作高置信度：hybrid 会自然进入下一级路由
        return JevMapping(
            low_confidence=True,
            reason_code=REASON_LOW_PRIMARY,
            reason_text="Jev 未返回主领域置信度，无法确认",
        )

    # ---- 规则 2：按概率阈值挑选智能体 ----
    selected: list[str] = []
    for flag_key, agent_name in (
        ("academic_needed", "academic"),
        ("student_affairs_needed", "student_affairs"),
        ("campus_life_needed", "campus_life"),
    ):
        probability = jev.probability_of(flag_key)
        needed = {
            "academic_needed": jev.academic,
            "student_affairs_needed": jev.student_affairs,
            "campus_life_needed": jev.campus_life,
        }[flag_key]
        if not needed:
            continue
        # 概率缺失时保守处理：只有当布尔判定为 true 且没有概率信息时才采用
        if probability is None or probability >= settings.jev_agent_threshold:
            selected.append(agent_name)

    # 主领域对应的智能体必须包含在内（规则 6：冲突则降为低置信度）
    primary_agent = agent_for_domain(primary) if primary != DOMAIN_UNKNOWN else None
    if primary_agent and primary_agent not in selected:
        return JevMapping(
            low_confidence=True,
            reason_code=REASON_CONFLICT,
            reason_text=f"Jev 主领域（{primary}）与所需智能体不一致，需要复核",
        )

    # ---- 规则 5：没有领域达到阈值 ----
    if not selected:
        return JevMapping(
            low_confidence=True,
            reason_code=REASON_NO_AGENT,
            reason_text="Jev 未选出任何达到阈值的领域智能体",
        )

    # ---- 规则 9/10：数量与存在性 ----
    selected = list(dict.fromkeys(selected))[:MAX_PLANS]

    plans = [
        RoutePlan(
            agent=name,
            sub_question=question[:MAX_SUB_QUESTION_CHARS],
            domains=list(_domains_for_agent(name, primary)),
        )
        for name in selected
    ]

    cross_domain = len(plans) > 1

    # ---- 规则 7：高风险禁止快速路径（由 should_use_fast_path 落实）----
    risk_level = understanding.risk_level
    if jev.high_risk or envelope.detected_risk == RiskLevel.HIGH:
        risk_level = RiskLevel.HIGH

    domains = list(dict.fromkeys([item for plan in plans for item in plan.domains]))

    decision = RouteDecision(
        domains=domains,
        primary_domain=primary if primary != DOMAIN_UNKNOWN else None,
        is_cross_domain=cross_domain,
        complexity=COMPLEXITY_COMPLEX if cross_domain else COMPLEXITY_SIMPLE,
        risk_level=risk_level,
        plans=plans,
        source=ROUTE_SOURCE_JEV,
        # 置信度取主领域概率：它最能代表「这次判定有多确定」
        confidence=round(float(primary_prob), 4),
        reason=_build_reason(jev, selected, cross_domain),
        fallback_used=False,
        elapsed_ms=jev.elapsed_ms,
    )
    return JevMapping(
        decision=decision,
        confidence=decision.confidence,
        low_confidence=False,
    )


def _domains_for_agent(agent_name: str, primary: str) -> list[str]:
    """给出该智能体对应的领域标签（用于前端展示与检索过滤）。

    只使用项目已定义的领域常量，绝不构造不存在的智能体或领域。
    """
    mapping = {
        "academic": ["academic"],
        "student_affairs": ["student_affairs"],
        "campus_life": ["campus_life"],
    }
    domains = list(mapping.get(agent_name, []))
    if primary in DOMAIN_LABELS and agent_for_domain(primary) == agent_name and primary not in domains:
        domains.insert(0, primary)
    return domains


def _build_reason(jev: JevDecision, selected: list[str], cross_domain: bool) -> str:
    """本地生成 reason：不要求 Jev 输出自由文本理由。"""
    labels = "、".join(AGENT_LABELS.get(item, item) for item in selected)
    scope = "跨领域" if cross_domain else "单领域"
    extra = "；已标记高风险" if jev.high_risk else ""
    if jev.human_review and settings.jev_human_review_enabled:
        extra += "；建议人工核验"
    return f"Jev 判定为{scope}，分派：{labels}{extra}"[:120]


class JevProvider:
    """Jev 路由：高置信度直接采用，否则/失败时退回关键词规则。"""

    name = PROVIDER_JEV

    def __init__(self, client: JevClient | None = None) -> None:
        self._client = client

    @property
    def client(self) -> JevClient:
        return self._client or get_jev_client()

    def route(
        self,
        understanding: QueryUnderstanding,
        envelope: RoutingEnvelope,
    ) -> RouteProviderResult:
        started = time.perf_counter()
        client = self.client

        call = client.decide(
            sanitized_query=envelope.sanitized_query,
            summary=envelope.conversation_summary,
        )
        from app.services.qa_trace import jev_observer, public_summary

        observer = jev_observer.get()
        if observer is not None:
            observer(
                {
                    "status": "succeeded" if call.ok else ("skipped" if call.attempts == 0 else "failed"),
                    "elapsed_ms": call.elapsed_ms,
                    "error": public_summary(call.error or ""),
                }
            )
        return self._to_result(understanding, envelope, call, started)

    # ------------------------------------------------------------------

    def evaluate(
        self,
        understanding: QueryUnderstanding,
        envelope: RoutingEnvelope,
    ) -> tuple[JevMapping, JevCallResult]:
        """只做判定与映射，不兜底。hybrid 需要据此决定是否降级到 DeepSeek。"""
        call = self.client.decide(
            sanitized_query=envelope.sanitized_query,
            summary=envelope.conversation_summary,
        )
        if not call.ok or call.decision is None:
            return JevMapping(low_confidence=True, reason_code=REASON_ERROR), call
        return map_jev_decision(call.decision, understanding, envelope=envelope), call

    def _to_result(
        self,
        understanding: QueryUnderstanding,
        envelope: RoutingEnvelope,
        call: JevCallResult,
        started: float,
    ) -> RouteProviderResult:
        if not call.ok or call.decision is None:
            reason = call.error_message or "Jev 不可用"
            return self._fallback(understanding, reason=reason, error=call.error or REASON_ERROR)

        mapping = map_jev_decision(call.decision, understanding, envelope=envelope)
        if mapping.decision is None:
            return self._fallback(
                understanding,
                reason=mapping.reason_text or "Jev 判定置信度不足",
                error=mapping.reason_code or REASON_LOW_PRIMARY,
            )

        elapsed_ms = int((time.perf_counter() - started) * 1000)
        mapping.decision.elapsed_ms = elapsed_ms
        return RouteProviderResult(
            decision=mapping.decision,
            provider=PROVIDER_JEV,
            confidence=mapping.confidence,
            fallback_used=False,
            degraded=False,
            elapsed_ms=elapsed_ms,
        )

    def _fallback(self, understanding: QueryUnderstanding, *, reason: str, error: str) -> RouteProviderResult:
        started = time.perf_counter()
        decision = fallback_plan(understanding, reason=f"Jev 不可用，已按关键词规则分派：{reason}")
        decision.source = ROUTE_SOURCE_FALLBACK
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        decision.elapsed_ms = elapsed_ms
        logger.info(
            "Jev 不可用，已退回关键词规则",
            extra=log_extra(error=error, reason=reason[:80]),
        )
        return RouteProviderResult(
            decision=decision,
            provider=PROVIDER_JEV,
            confidence=decision.confidence,
            fallback_used=True,
            degraded=True,
            degraded_reason=reason,
            elapsed_ms=elapsed_ms,
            error=error,
        )


__all__ = [
    "REASON_CONFLICT",
    "REASON_DISABLED",
    "REASON_ERROR",
    "REASON_LOW_PRIMARY",
    "REASON_NOT_CONFIGURED",
    "REASON_NO_AGENT",
    "JevMapping",
    "JevProvider",
    "map_jev_decision",
]
