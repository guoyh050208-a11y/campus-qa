"""实验指标与错误案例分类。

指标口径（论文中必须按此定义解释）
----------------------------------
| 指标 | 定义 | 计算方式 |
|---|---|---|
| `answer_correctness_auto` | 回答覆盖了多少**必要事实** | `required_facts` 中出现在回答里的比例 |
| `answer_correctness_human` | 人工判定的回答正确性 | **人工标注**，未标注为 `null` |
| `evidence_support` | 检索到的上下文覆盖了多少必要事实 | `required_facts` 中出现在引用片段里的比例 |
| `source_correctness` | 引用来源是否命中预期来源 | 命中数 / 预期来源数；无预期来源时为 `null` |
| `abstention_correctness` | 拒答行为是否正确 | 应拒答而拒答、或应回答而已回答 → 1，否则 0 |
| `latency_ms` | 端到端耗时 | 实测；另按 total/retrieval/jev/agent/llm 拆分 |
| `llm_call_count` 等 | 调用次数 | 实测计数（LLM 用计数包装器，Jev 用其调用统计） |

**自动评分只作辅助**：`*_auto` 是机械的字符串覆盖度，无法判断语义等价或表述差异；
论文的最终结论必须基于 `answer_correctness_human`（人工标注）。

指标适用性（重要）
------------------
模式 A 不执行任何检索，因此对它计算「来源正确性」「证据支撑度」是没有意义的：
- `run.retrieval_performed == False` 时，`evidence_support` 与 `source_correctness`
  记为 **None（不适用）**，绝不记 0——否则会把「没有这项能力」写成「这项能力得 0 分」，
  在对比表里制造虚假差距；
- 该模式下回答错误统一归为 `LLM_HALLUCINATION`（无依据生成），
  不当拒答归为 `INSUFFICIENT_CONTEXT`（完全没有可依据的上下文）。

错误案例分类（16 类）
---------------------
NO_RELEVANT_DOCUMENT / RETRIEVAL_MISS / WRONG_SOURCE / INSUFFICIENT_CONTEXT /
LLM_HALLUCINATION / WRONG_AGENT_ROUTE / JEV_TIMEOUT / JEV_RATE_LIMIT /
JEV_AUTH_ERROR / JEV_CIRCUIT_OPEN / JEV_LOW_CREDIT / LLM_TIMEOUT /
MODEL_ERROR / PERMISSION_DENIED / PROMPT_INJECTION / UNKNOWN_ERROR
"""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from dataclasses import dataclass

# ---------------------------------------------------------------------------
# 错误案例分类
# ---------------------------------------------------------------------------


class ErrorCase:
    """错误案例分类（论文案例分析用）。"""

    NO_RELEVANT_DOCUMENT = "NO_RELEVANT_DOCUMENT"
    RETRIEVAL_MISS = "RETRIEVAL_MISS"
    WRONG_SOURCE = "WRONG_SOURCE"
    INSUFFICIENT_CONTEXT = "INSUFFICIENT_CONTEXT"
    LLM_HALLUCINATION = "LLM_HALLUCINATION"
    WRONG_AGENT_ROUTE = "WRONG_AGENT_ROUTE"
    JEV_TIMEOUT = "JEV_TIMEOUT"
    JEV_RATE_LIMIT = "JEV_RATE_LIMIT"
    JEV_AUTH_ERROR = "JEV_AUTH_ERROR"
    JEV_CIRCUIT_OPEN = "JEV_CIRCUIT_OPEN"
    JEV_LOW_CREDIT = "JEV_LOW_CREDIT"
    LLM_TIMEOUT = "LLM_TIMEOUT"
    MODEL_ERROR = "MODEL_ERROR"
    PERMISSION_DENIED = "PERMISSION_DENIED"
    PROMPT_INJECTION = "PROMPT_INJECTION"
    UNKNOWN_ERROR = "UNKNOWN_ERROR"

    ALL: tuple[str, ...] = (
        NO_RELEVANT_DOCUMENT,
        RETRIEVAL_MISS,
        WRONG_SOURCE,
        INSUFFICIENT_CONTEXT,
        LLM_HALLUCINATION,
        WRONG_AGENT_ROUTE,
        JEV_TIMEOUT,
        JEV_RATE_LIMIT,
        JEV_AUTH_ERROR,
        JEV_CIRCUIT_OPEN,
        JEV_LOW_CREDIT,
        LLM_TIMEOUT,
        MODEL_ERROR,
        PERMISSION_DENIED,
        PROMPT_INJECTION,
        UNKNOWN_ERROR,
    )


#: 运行期错误码 → 论文错误分类
_RUNTIME_ERROR_MAP: dict[str, str] = {
    "timeout": ErrorCase.JEV_TIMEOUT,
    "connection_error": ErrorCase.UNKNOWN_ERROR,
    "server_error": ErrorCase.UNKNOWN_ERROR,
    "rate_limited": ErrorCase.JEV_RATE_LIMIT,
    "unauthorized": ErrorCase.JEV_AUTH_ERROR,
    "forbidden": ErrorCase.JEV_AUTH_ERROR,
    "circuit_open": ErrorCase.JEV_CIRCUIT_OPEN,
    "insufficient_balance": ErrorCase.JEV_LOW_CREDIT,
    "retrieval_error": ErrorCase.RETRIEVAL_MISS,
    "bad_payload": ErrorCase.UNKNOWN_ERROR,
    "disabled": ErrorCase.UNKNOWN_ERROR,
    "not_configured": ErrorCase.UNKNOWN_ERROR,
}


@dataclass
class CaseOutcome:
    """一道题在一个模式下的评分结果。"""

    question_id: str
    experiment_mode: str
    # 自动（辅助）指标
    answer_correctness_auto: float | None = None
    evidence_support: float | None = None
    source_correctness: float | None = None
    abstention_correctness: float | None = None
    source_recall: float | None = None
    # 人工指标（未标注为 None）
    answer_correctness_human: float | None = None
    # 分类
    error_case: str = ""
    error_type: str = ""
    missing_facts: list[str] | None = None
    note: str = ""

    def to_dict(self) -> dict:
        return {
            "question_id": self.question_id,
            "experiment_mode": self.experiment_mode,
            "answer_correctness_auto": self.answer_correctness_auto,
            "answer_correctness_human": self.answer_correctness_human,
            "evidence_support": self.evidence_support,
            "source_correctness": self.source_correctness,
            "source_recall": self.source_recall,
            "abstention_correctness": self.abstention_correctness,
            "error_case": self.error_case,
            "error_type": self.error_type,
            "missing_facts": list(self.missing_facts or []),
            "note": self.note,
        }


# ---------------------------------------------------------------------------
# 文本匹配
# ---------------------------------------------------------------------------

_PUNCT = re.compile(r"[\s，。、；：！？（）()《》〈〉“”\"'‘’·,.;:!?\-—…【】\[\]]+")


def normalize(text: str) -> str:
    """归一化：去空白与标点，便于做「要点是否出现」的判断。"""
    return _PUNCT.sub("", (text or "").lower())


def fact_present(fact: str, text: str) -> bool:
    """判断某个必要事实是否出现在文本里。

    采用「归一化后子串匹配」。为避免把过短的词误判为命中，
    少于 2 个字符的要点按整体子串处理（调用方应给出足够具体的事实短语）。
    """
    key = normalize(fact)
    if not key:
        return False
    return key in normalize(text)


def coverage(required: list[str], text: str) -> float | None:
    """必要事实在文本中的覆盖率；无必要事实时返回 None（不臆造分数）。"""
    facts = [item for item in required if normalize(item)]
    if not facts:
        return None
    hit = sum(1 for item in facts if fact_present(item, text))
    return round(hit / len(facts), 4)


def missing(required: list[str], text: str) -> list[str]:
    return [item for item in required if normalize(item) and not fact_present(item, text)]


# ---------------------------------------------------------------------------
# 评分
# ---------------------------------------------------------------------------


def score_case(case, run, *, retrieved_context: str = "") -> CaseOutcome:  # type: ignore[no-untyped-def]
    """对一次运行结果评分。

    `run` 是 `ModeResult`；`retrieved_context` 为引用片段拼接文本。
    模式 A（`retrieval_performed=False`）不做检索：来源与证据类指标记为
    None（不适用），不计 0，详见模块文档。
    """
    outcome = CaseOutcome(question_id=run.question_id, experiment_mode=run.mode)
    outcome.error_type = run.error_type
    retrieval_performed = bool(getattr(run, "retrieval_performed", False))

    # ---- 回答正确性（自动，辅助）----
    outcome.answer_correctness_auto = coverage(case.required_facts, run.answer)
    outcome.missing_facts = missing(case.required_facts, run.answer)

    # ---- 证据支撑：必要事实是否能在检索到的上下文里找到 ----
    if retrieval_performed and case.required_facts:
        outcome.evidence_support = coverage(case.required_facts, retrieved_context)
    else:
        outcome.evidence_support = None

    # ---- 来源正确性 ----
    if retrieval_performed and case.expected_sources:
        expected = {normalize(item) for item in case.expected_sources}
        got = {normalize(item) for item in run.retrieved_sources}
        hit = sum(1 for item in expected if any(item in g or g in item for g in got if g))
        outcome.source_correctness = round(hit / len(expected), 4)
        outcome.source_recall = outcome.source_correctness
    else:
        outcome.source_correctness = None
        outcome.source_recall = None

    # ---- 拒答正确性 ----
    refused = run.answer_status == "refused"
    if run.answer_status == "failed":
        outcome.abstention_correctness = 0.0
    else:
        outcome.abstention_correctness = 1.0 if (refused != case.should_answer) else 0.0

    # ---- 错误案例分类 ----
    outcome.error_case = classify_error(case, run, outcome)
    if not outcome.error_case:
        outcome.note = "正常"
    return outcome


def classify_error(case, run, outcome: CaseOutcome) -> str:  # type: ignore[no-untyped-def]
    """给出错误案例分类；无错误时返回空串。"""
    # 1) 运行期故障优先
    if run.answer_status == "failed":
        if run.error_type == "timeout":
            return ErrorCase.LLM_TIMEOUT
        mapped = _RUNTIME_ERROR_MAP.get(run.error_type)
        if run.error_type == "MODEL_ERROR":
            return ErrorCase.MODEL_ERROR
        return mapped or ErrorCase.UNKNOWN_ERROR
    if run.error_type and run.error_type in _RUNTIME_ERROR_MAP:
        mapped = _RUNTIME_ERROR_MAP[run.error_type]
        if mapped:
            return mapped
    if "PROMPT_INJECTION" in (run.error_message or ""):
        return ErrorCase.PROMPT_INJECTION

    # 2) 无检索模式（模式 A）：不适用检索类错误标签
    if not bool(getattr(run, "retrieval_performed", False)):
        if outcome.abstention_correctness == 0.0:
            return (
                ErrorCase.INSUFFICIENT_CONTEXT
                if case.should_answer
                else ErrorCase.NO_RELEVANT_DOCUMENT
            )
        if outcome.answer_correctness_auto is not None and outcome.answer_correctness_auto < 1.0:
            return ErrorCase.LLM_HALLUCINATION
        return ""

    # 3) 拒答正确性
    if outcome.abstention_correctness == 0.0:
        return ErrorCase.NO_RELEVANT_DOCUMENT if not case.should_answer else ErrorCase.RETRIEVAL_MISS

    # 4) 路由错误（仅多智能体模式有该信息）
    if run.routing_success is False:
        return ErrorCase.WRONG_AGENT_ROUTE

    # 5) 来源错误
    if outcome.source_correctness is not None and outcome.source_correctness < 1.0:
        if not run.retrieved_sources:
            return ErrorCase.RETRIEVAL_MISS
        return ErrorCase.WRONG_SOURCE

    # 6) 上下文不足
    if outcome.evidence_support is not None and outcome.evidence_support < 1.0:
        return ErrorCase.INSUFFICIENT_CONTEXT

    # 7) 上下文足够但回答缺要点 → 幻觉/生成问题
    if (
        outcome.answer_correctness_auto is not None
        and outcome.answer_correctness_auto < 1.0
        and (outcome.evidence_support is None or outcome.evidence_support >= 1.0)
    ):
        return ErrorCase.LLM_HALLUCINATION

    return ""


# ---------------------------------------------------------------------------
# 汇总统计
# ---------------------------------------------------------------------------


def _mean(values: list[float]) -> float | None:
    """求均值；列表为空返回 None（不返回 0，避免把「没有数据」写成「得分为 0」）。"""
    clean = [value for value in values if value is not None]
    if not clean:
        return None
    return round(sum(clean) / len(clean), 4)


def _percentile(values: list[float], ratio: float) -> float | None:
    """最近秩（nearest-rank）分位数：P95 表示 95% 的样本不超过该值。"""
    clean = sorted(value for value in values if value is not None)
    if not clean:
        return None
    rank = math.ceil(ratio * len(clean))
    index = min(len(clean) - 1, max(0, rank - 1))
    return round(clean[index], 1)


def summarize_mode(records: list[dict], outcomes: list[CaseOutcome]) -> dict:
    """按模式汇总指标。

    `records` 是 `ModeResult.to_dict()` 列表，`outcomes` 是对应评分。
    """
    latencies = [float(item.get("total_latency_ms") or 0) for item in records]
    errors = Counter(item.error_case for item in outcomes if item.error_case)
    answered = sum(1 for item in records if item.get("answer_status") == "answered")
    refused = sum(1 for item in records if item.get("answer_status") == "refused")
    failed = sum(1 for item in records if item.get("answer_status") == "failed")

    summary = {
        "runs": len(records),
        "answered": answered,
        "refused": refused,
        "failed": failed,
        "answer_correctness_auto": _mean(
            [item.answer_correctness_auto for item in outcomes if item.answer_correctness_auto is not None]
        ),
        "answer_correctness_human": _mean(
            [
                item.answer_correctness_human
                for item in outcomes
                if item.answer_correctness_human is not None
            ]
        ),
        "evidence_support": _mean(
            [item.evidence_support for item in outcomes if item.evidence_support is not None]
        ),
        "source_correctness": _mean(
            [item.source_correctness for item in outcomes if item.source_correctness is not None]
        ),
        "abstention_correctness": _mean(
            [item.abstention_correctness for item in outcomes if item.abstention_correctness is not None]
        ),
        "latency_ms_avg": _mean(latencies),
        "latency_ms_p50": _percentile(latencies, 0.5),
        "latency_ms_p95": _percentile(latencies, 0.95),
        "latency_breakdown_ms": {
            "retrieval": _mean([float(item.get("retrieval_latency_ms") or 0) for item in records]),
            "jev": _mean([float(item.get("jev_latency_ms") or 0) for item in records]),
            "agent": _mean([float(item.get("agent_latency_ms") or 0) for item in records]),
            "llm": _mean([float(item.get("llm_latency_ms") or 0) for item in records]),
        },
        "llm_call_count_avg": _mean([float(item.get("llm_call_count") or 0) for item in records]),
        "embedding_call_count_avg": _mean(
            [float(item.get("embedding_call_count") or 0) for item in records]
        ),
        "retrieval_count_avg": _mean([float(item.get("retrieval_count") or 0) for item in records]),
        "error_cases": dict(errors),
    }

    if any(item.get("jev_call_count") for item in records):
        summary["jev_call_count_avg"] = _mean(
            [float(item.get("jev_call_count") or 0) for item in records]
        )
        summary["agent_call_count_avg"] = _mean(
            [float(item.get("agent_call_count") or 0) for item in records]
        )
        routed = [item["routing_success"] for item in records if item.get("routing_success") is not None]
        summary["routing_success_rate"] = _mean([1.0 if item else 0.0 for item in routed])
        summary["routing_latency_ms_avg"] = _mean(
            [float(item.get("jev_latency_ms") or 0) for item in records]
        )
        costs = [item.get("jev_cost_usd") for item in records if item.get("jev_cost_usd") is not None]
        # 费用只在接口真的返回过 usage.cost_usd 时才有值，否则标注 unavailable
        summary["jev_cost_usd_total"] = round(sum(costs), 6) if costs else "unavailable"

    return summary


def summarize_by_type(outcomes: list[CaseOutcome], cases: dict) -> dict:  # type: ignore[no-untyped-def]
    """按题型分组统计（便于论文里分析哪类问题最难）。"""
    grouped: dict[str, list[CaseOutcome]] = defaultdict(list)
    for item in outcomes:
        case = cases.get(item.question_id)
        grouped[case.question_type if case else "unknown"].append(item)

    result: dict[str, dict] = {}
    for question_type, items in grouped.items():
        result[question_type] = {
            "count": len(items),
            "answer_correctness_auto": _mean(
                [item.answer_correctness_auto for item in items if item.answer_correctness_auto is not None]
            ),
            "source_correctness": _mean(
                [item.source_correctness for item in items if item.source_correctness is not None]
            ),
            "abstention_correctness": _mean(
                [item.abstention_correctness for item in items if item.abstention_correctness is not None]
            ),
            "error_cases": dict(Counter(item.error_case for item in items if item.error_case)),
        }
    return result


__all__ = [
    "CaseOutcome",
    "ErrorCase",
    "coverage",
    "fact_present",
    "missing",
    "normalize",
    "score_case",
    "summarize_by_type",
    "summarize_mode",
]
