"""智能体工具层：**唯一的**知识访问入口，并在工具层强制分类白名单。

安全设计（对应需求「专业智能体只能访问对应分类的校园知识」）：

1. 领域智能体不直接调用 `retrieve()`，只能通过 `KnowledgeTool.search()`；
2. 工具在**构造过滤表达式**时就写入分类白名单，任何调用方参数都无法覆盖；
3. 白名单为空时直接报错，而不是退化成「检索全部校园知识」——
   配置错误必须显式失败，不能静默扩大权限；
4. `base_filters` 中来自用户的类别条件会被丢弃（用户的类别不属于该智能体），
   其余条件（部门、生效状态、发布时间、文档范围）继续生效。

此外，工具统一记录耗时与命中情况，供节点写 `AgentRunRecord`。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

from app.core.config import settings
from app.core.logging import get_logger, log_extra
from app.models.qa import EvidenceStatus
from app.services.query_understanding import QueryUnderstanding
from app.services.retrieval_service import RetrievalFilters, RetrievalOutcome, retrieve
from app.vector.store import MilvusStore, VectorHit

logger = get_logger(__name__)


class ScopeViolationError(Exception):
    """智能体试图访问授权范围之外的知识分类。"""


@dataclass
class ToolResult:
    """一次工具调用的结果。"""

    hits: list[VectorHit] = field(default_factory=list)
    evidence_status: str = EvidenceStatus.INSUFFICIENT
    evidence_note: str = ""
    elapsed_ms: int = 0
    filter_expr: str = ""
    queries: list[str] = field(default_factory=list)
    outcome: RetrievalOutcome | None = None


@dataclass
class KnowledgeTool:
    """按分类白名单检索校园知识。

    `scope` 由智能体在构造时固定，调用方无法修改。
    """

    scope: list[str]
    scope_label: str
    owner: str
    store: MilvusStore | None = None

    def __post_init__(self) -> None:
        # 去重并保持顺序，避免同一分类重复写入过滤表达式
        self.scope = list(dict.fromkeys(item for item in self.scope if item))
        if not self.scope:
            raise ScopeViolationError(f"{self.owner} 未配置知识分类白名单，拒绝检索（不允许退化为全库检索）")

    # ------------------------------------------------------------------
    # 执行
    # ------------------------------------------------------------------

    def search(
        self,
        query: str,
        *,
        understanding: QueryUnderstanding,
        base_filters: RetrievalFilters | None = None,
        top_k: int | None = None,
        use_llm_rewrite: bool = False,
    ) -> ToolResult:
        """在本智能体的分类白名单内执行混合检索。"""
        started = time.perf_counter()

        # 关键：分类条件只来自 scope，忽略 base_filters.categories
        filters = RetrievalFilters(
            categories=list(self.scope),
            departments=list(base_filters.departments) if base_filters else [],
            effective_statuses=list(base_filters.effective_statuses) if base_filters else [],
            published_from=base_filters.published_from if base_filters else None,
            published_to=base_filters.published_to if base_filters else None,
            document_ids=list(base_filters.document_ids) if base_filters else [],
            include_inactive=base_filters.include_inactive if base_filters else False,
        )

        # 复用一个 QueryUnderstanding，但把检索式限制在本智能体的子问题上，
        # 保证「子问题 → 检索式」仍然受改写结果影响，又不额外消耗一次模型调用。
        scoped = QueryUnderstanding(
            raw_query=understanding.raw_query,
            normalized_query=understanding.normalized_query,
            rewrite_queries=list(dict.fromkeys([query, *understanding.rewrite_queries]))[:3],
            domains=list(understanding.domains),
            primary_domain=understanding.primary_domain,
            risk_level=understanding.risk_level,
            is_multi_domain=understanding.is_multi_domain,
            matched_keywords=list(understanding.matched_keywords),
            rewrite_source=understanding.rewrite_source,
        )

        outcome = retrieve(
            query,
            filters=filters,
            store=self.store,
            understanding=scoped,
            top_k=top_k,
            use_llm_rewrite=use_llm_rewrite,
        )

        elapsed_ms = int((time.perf_counter() - started) * 1000)
        logger.info(
            "智能体检索完成",
            extra=log_extra(
                agent=self.owner,
                scope=self.scope,
                hits=len(outcome.top_hits),
                evidence=outcome.evidence_status,
                elapsed_ms=elapsed_ms,
            ),
        )

        return ToolResult(
            hits=list(outcome.top_hits),
            evidence_status=outcome.evidence_status,
            evidence_note=outcome.evidence_note,
            elapsed_ms=elapsed_ms,
            filter_expr=outcome.filter_expr,
            queries=scoped.rewrite_queries,
            outcome=outcome,
        )

    # ------------------------------------------------------------------
    # 自检
    # ------------------------------------------------------------------

    def describe(self) -> dict:
        """工具的授权范围说明，供管理端与测试断言使用。"""
        return {
            "owner": self.owner,
            "scope": list(self.scope),
            "scope_label": self.scope_label,
            "max_input_chars": settings.agent_max_input_chars,
        }
