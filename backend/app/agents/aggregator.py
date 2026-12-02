"""结果整合器：把多个领域智能体的分节内容合并为一份统一回答。

两种模式
--------
1. **单领域（快速路径 / 单智能体）**：智能体按问题需要产出回答，
   整合器只做「规范化」——统一已有小节顺序、保留原文，
   不调用模型，因此不增加延迟与消耗。
2. **跨领域**：多个智能体各自产出了本领域的分节内容，
   整合器用一次模型调用把它们合并为一份统一口径的回答；
   模型不可用时退化为「确定性合并」：按小节拼接各领域内容并标注来源领域，
   绝不编造、绝不丢失已有引用。

证据去重
--------
跨领域时不同智能体可能命中同一分块（例如「课程重修」既出现在教务办法里、
也出现在通知里）。整合器按 `chunk_id` 去重并保留更高分，保证引用编号与
最终展示的证据列表严格一一对应。
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field

from app.agents.domain_agents import AGENT_LABELS, parse_agent_sections
from app.core.config import settings
from app.core.logging import get_logger, log_extra
from app.models.qa import EvidenceStatus
from app.services.llm_client import ChatMessage, LLMClient, LLMError
from app.services.prompts import (
    SECTION_CONCLUSION,
    SECTION_CONDITIONS,
    SECTION_MATERIALS,
    SECTION_RISKS,
    SECTION_STEPS,
    SECTION_TIME_PLACE,
    build_synthesis_messages,
)
from app.services.query_understanding import DOMAIN_LABELS
from app.vector.store import VectorHit

logger = get_logger(__name__)

SECTION_ORDER = (
    SECTION_CONCLUSION,
    SECTION_CONDITIONS,
    SECTION_STEPS,
    SECTION_MATERIALS,
    SECTION_TIME_PLACE,
    SECTION_RISKS,
)

# 结果整合的输出令牌下限。
#
# 这是本阶段最花时间定位的一个缺陷：
# 整合请求会让模型做大量内部推理（实测 20~60 秒），若 max_tokens 偏小
# （2048 及以下），推理会把输出预算耗尽，服务端只返回 finish_reason=length，
# 客户端拿到空内容 → 整条跨领域链路降级为确定性合并。
# 实测对照（同一请求）：
#   max_tokens=2048 → 空响应（35s）
#   max_tokens=4096 → 返回 197 字（59s）
#   max_tokens=8192 → 返回 760 字（28s，完整六小节）
# 因此整合单独使用更大的输出预算，并在调用时显式提高超时。
SYNTHESIS_MIN_TOKENS = 8192
# 整合调用的超时（秒）：必须大于模型推理 + 生成的实际耗时
SYNTHESIS_TIMEOUT_SECONDS = 150

# 仅在完全没有可用回答时使用的兜底文案；正常回答不补空小节。
SECTION_FALLBACKS: dict[str, str] = {
    SECTION_CONCLUSION: "现有资料无法确认该问题。",
    SECTION_CONDITIONS: "资料未明确规定其他条件。",
    SECTION_STEPS: "现有资料未说明办理流程。",
    SECTION_MATERIALS: "现有资料未列出所需材料。",
    SECTION_TIME_PLACE: "现有资料未说明。",
    SECTION_RISKS: "暂无需特别提示的风险，请以学校最新正式通知为准。",
}


@dataclass
class AggregateResult:
    """整合结果。"""

    text: str
    sections: dict[str, str]
    hits: list[VectorHit] = field(default_factory=list)
    mode: str = "single"  # single / synthesis / deterministic
    llm_calls: int = 0
    elapsed_ms: int = 0
    degraded: bool = False
    degraded_reason: str = ""


@dataclass
class DomainAnswer:
    """一个领域智能体的产出。"""

    agent: str
    text: str
    hits: list[VectorHit] = field(default_factory=list)
    evidence_status: str = EvidenceStatus.SUFFICIENT

    @property
    def label(self) -> str:
        return AGENT_LABELS.get(self.agent, self.agent)


# =============================================================================
# 证据合并
# =============================================================================


def merge_hits(groups: list[list[VectorHit]]) -> list[VectorHit]:
    """按 chunk_id 去重合并证据，保留更高分与更完整的元数据。

    与检索层的合并保持一致的做法：**原地补齐空值，不整体替换对象**，
    避免丢掉稀疏命中缺失的字段（如 published_at）。
    """
    best: dict[int, VectorHit] = {}
    for hits in groups:
        for hit in hits:
            if hit.chunk_id <= 0:
                continue
            existing = best.get(hit.chunk_id)
            if existing is None:
                best[hit.chunk_id] = hit
                continue
            existing.score = max(existing.score or 0.0, hit.score or 0.0)
            if hit.dense_similarity is not None:
                existing.dense_similarity = max(
                    existing.dense_similarity or float("-inf"), hit.dense_similarity
                )
            for attr in ("published_at", "effective_status", "title", "content", "department", "category"):
                if not getattr(existing, attr, None) and getattr(hit, attr, None):
                    setattr(existing, attr, getattr(hit, attr))
            if not existing.source_url and hit.source_url:
                existing.source_url = hit.source_url
            if not existing.heading and hit.heading:
                existing.heading = hit.heading
            if not existing.version and hit.version:
                existing.version = hit.version
            channels = {*existing.channel.split("+"), *hit.channel.split("+")}
            existing.channel = "+".join(sorted(item for item in channels if item))
    return sorted(best.values(), key=lambda item: (-float(item.score or 0.0), item.chunk_id))


# =============================================================================
# 确定性合并（模型不可用时的兜底）
# =============================================================================


def deterministic_merge(answers: list[DomainAnswer]) -> str:
    """按小节拼接各领域内容，并标注来源领域。

    这是**保底路径**：只重排与标注，不生成新内容，因此不可能引入无依据的表述。
    """
    per_section: dict[str, list[tuple[str, str]]] = {name: [] for name in SECTION_ORDER}
    for item in answers:
        sections = parse_agent_sections(item.text)
        for name in SECTION_ORDER:
            body = (sections.get(name) or "").strip()
            if not body or body in SECTION_FALLBACKS.values():
                continue
            per_section[name].append((item.label, body))

    lines: list[str] = []
    for name in SECTION_ORDER:
        blocks = per_section[name]
        if not blocks:
            continue
        lines.append(f"### {name}")
        if len(blocks) == 1:
            lines.append(blocks[0][1])
        else:
            for label, body in blocks:
                lines.append(f"**{label}**")
                lines.append(body)
        lines.append("")
    return "\n".join(lines).strip() or f"### {SECTION_CONCLUSION}\n{SECTION_FALLBACKS[SECTION_CONCLUSION]}"


def _renumber_answers(answers: list[DomainAnswer], hits: list[VectorHit]) -> list[DomainAnswer]:
    """把各领域局部 [n] 引用转换为最终证据列表的全局编号。"""
    indexes = {hit.chunk_id: index for index, hit in enumerate(hits, start=1)}
    mapped: list[DomainAnswer] = []
    for item in answers:
        local_hits = item.hits

        def replace(match: re.Match[str], local_hits: list[VectorHit] = local_hits) -> str:
            local = int(match.group(1)) - 1
            if local < 0 or local >= len(local_hits):
                return ""
            global_index = indexes.get(local_hits[local].chunk_id)
            return f"[{global_index}]" if global_index is not None else ""

        mapped.append(
            DomainAnswer(
                agent=item.agent,
                text=re.sub(r"\[(\d+)\]", replace, item.text),
                hits=item.hits,
                evidence_status=item.evidence_status,
            )
        )
    return mapped


def render_sections(sections: dict[str, str]) -> str:
    """只渲染有内容的小节，保留已有小节的稳定顺序。"""
    lines: list[str] = []
    for name in SECTION_ORDER:
        body = (sections.get(name) or "").strip()
        if not body:
            continue
        lines.append(f"### {name}")
        lines.append(body)
        lines.append("")
    return "\n".join(lines).strip() or f"### {SECTION_CONCLUSION}\n{SECTION_FALLBACKS[SECTION_CONCLUSION]}"


def fill_missing_sections(sections: dict[str, str]) -> dict[str, str]:
    """维持六字段接口兼容，但不把无关小节补成可见占位文字。"""
    filled: dict[str, str] = {}
    for name in SECTION_ORDER:
        body = (sections.get(name) or "").strip()
        filled[name] = body
    if not any(filled.values()):
        filled[SECTION_CONCLUSION] = SECTION_FALLBACKS[SECTION_CONCLUSION]
    return filled


# =============================================================================
# 整合器
# =============================================================================


class ResultAggregator:
    """结果整合器。"""

    def __init__(self, client: LLMClient | None = None) -> None:
        self.client = client

    # ------------------------------------------------------------------

    def aggregate(
        self,
        *,
        question: str,
        answers: list[DomainAnswer],
        evidence_status: str,
        risk_level: str,
        domains: list[str],
        use_llm: bool = True,
    ) -> AggregateResult:
        started = time.perf_counter()
        if not answers:
            sections = fill_missing_sections({})
            return AggregateResult(
                text=render_sections(sections),
                sections=sections,
                mode="deterministic",
                elapsed_ms=int((time.perf_counter() - started) * 1000),
                degraded=True,
                degraded_reason="没有可整合的领域答复",
            )

        hits = merge_hits([list(item.hits) for item in answers])

        # 单领域：直接规范化，不调用模型
        if len(answers) == 1:
            sections = fill_missing_sections(parse_agent_sections(answers[0].text))
            return AggregateResult(
                text=render_sections(sections),
                sections=sections,
                hits=hits,
                mode="single",
                elapsed_ms=int((time.perf_counter() - started) * 1000),
            )

        usable = [item for item in answers if item.text.strip()]
        if not usable:
            sections = fill_missing_sections({})
            return AggregateResult(
                text=render_sections(sections),
                sections=sections,
                hits=hits,
                mode="deterministic",
                elapsed_ms=int((time.perf_counter() - started) * 1000),
                degraded=True,
                degraded_reason="各领域均未产出内容",
            )

        # 在引用上限内优先保留每个领域的首条独立证据；最终来源列表与整合提示共用同一顺序。
        by_id = {hit.chunk_id: hit for hit in hits}
        first_hits: list[VectorHit] = []
        seen: set[int] = set()
        for answer in usable:
            for hit in answer.hits:
                if hit.chunk_id in by_id and hit.chunk_id not in seen:
                    first_hits.append(by_id[hit.chunk_id])
                    seen.add(hit.chunk_id)
                    break
        hits = first_hits + [hit for hit in hits if hit.chunk_id not in seen]

        if use_llm and self.client is not None and self.client.is_configured:
            synthesized = self._synthesize(
                question=question,
                answers=usable,
                evidence_status=evidence_status,
                risk_level=risk_level,
                domains=domains,
                hits=hits,
            )
            if synthesized is not None:
                text, llm_calls = synthesized
                sections = fill_missing_sections(parse_agent_sections(text))
                return AggregateResult(
                    text=render_sections(sections),
                    sections=sections,
                    hits=hits,
                    mode="synthesis",
                    llm_calls=llm_calls,
                    elapsed_ms=int((time.perf_counter() - started) * 1000),
                )

        # 模型不可用：确定性合并
        # 局部引用编号在多个智能体中会重复；先以真实合并证据统一重编号。
        text = deterministic_merge(_renumber_answers(usable, hits[: settings.qa_max_citations]))
        sections = fill_missing_sections(parse_agent_sections(text))
        return AggregateResult(
            text=render_sections(sections),
            sections=sections,
            hits=hits,
            mode="deterministic",
            elapsed_ms=int((time.perf_counter() - started) * 1000),
            degraded=use_llm,
            degraded_reason="模型不可用，已按小节合并各领域答复原文" if use_llm else "",
        )

    # ------------------------------------------------------------------

    def _synthesize(
        self,
        *,
        question: str,
        answers: list[DomainAnswer],
        evidence_status: str,
        risk_level: str,
        domains: list[str],
        hits: list[VectorHit],
    ) -> tuple[str, int] | None:
        """调用模型做整合。失败返回 None，由调用方走确定性合并。"""
        from app.services.prompts import hits_to_evidence

        # 把局部编号换成最终展示列表的编号；提示词中的证据顺序必须相同。
        visible_hits = hits[: settings.qa_max_citations]
        answers = _renumber_answers(answers, visible_hits)
        domain_answers: list[tuple[str, str, list]] = []
        for index, item in enumerate(answers):
            domain_answers.append((item.label, item.text, hits_to_evidence(visible_hits) if index == 0 else []))

        domains_label = "、".join(DOMAIN_LABELS.get(item, item) for item in domains) or "多领域"
        messages = build_synthesis_messages(
            question=question,
            domain_answers=domain_answers,
            evidence_status=evidence_status,
            risk_level=risk_level,
            domains_label=domains_label,
        )

        try:
            result = self.client.chat(  # type: ignore[union-attr]
                [ChatMessage(role=role, content=content) for role, content in messages],
                temperature=0.1,
                # 见 SYNTHESIS_MIN_TOKENS 的说明：整合必须给足输出预算，
                # 否则模型的推理开销会把输出额度吃光，返回空内容。
                max_tokens=max(settings.llm_max_tokens, SYNTHESIS_MIN_TOKENS),
                timeout=SYNTHESIS_TIMEOUT_SECONDS,
            )
        except LLMError as exc:
            logger.warning("结果整合调用模型失败，改用确定性合并", extra=log_extra(error=str(exc)))
            return None

        text = (result.content or "").strip()
        if not text:
            logger.warning("结果整合返回空内容，改用确定性合并")
            return None
        return text, 1


__all__ = [
    "SECTION_FALLBACKS",
    "SECTION_ORDER",
    "AggregateResult",
    "DomainAnswer",
    "ResultAggregator",
    "deterministic_merge",
    "fill_missing_sections",
    "merge_hits",
    "render_sections",
]
