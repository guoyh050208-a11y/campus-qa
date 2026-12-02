#!/usr/bin/env python
"""路由对照评测脚本（阶段 5.5 第八段）。

用途：在同一个标注数据集上比较 rule / llm / jev / hybrid 四种路由模式。

用法
----
    # 只跑规则模式（零外部依赖，任何环境可运行，不产生费用）
    python scripts/evaluate_router.py --provider rule

    # 跑 DeepSeek 模式（需要 LLM_API_KEY，会产生调用）
    python scripts/evaluate_router.py --provider llm

    # 显式开启真实在线评测（否则 jev / hybrid 在缺少 Key 时只跑「不可用」分支）
    python scripts/evaluate_router.py --provider hybrid --allow-online

    # 四种模式全部对比并写出 JSON 报告
    python scripts/evaluate_router.py --provider all --json docs/reports/阶段5.5-路由评测结果.json

安全设计
--------
1. **默认不产生外部费用**：只有 `--allow-online` 才允许真实调用 Jev；
   未开启时 `jev` 分支会按「未启用」运行，`hybrid` 会退化为 llm/rule 链路；
2. `llm` 模式仍受 `LLM_API_KEY` 配置约束：未配置时自动走规则兜底，
   评测会如实记为「兜底」而不是失败；
3. 评测输入统一经过 `sanitize_query()` 脱敏，与正式链路一致；
4. 报告只写指标与耗时，不写问题原文之外的个人信息（数据集本身即虚构测试数据）。

指标
----
主领域准确率 / 智能体集合完全匹配率 / 多标签 Precision·Recall·F1 /
跨领域召回率 / 高风险召回率 / 低置信度率 / 兜底率 /
平均·P50·P95 路由耗时 / DeepSeek 调用次数 / Jev 调用次数 / 各路由来源占比。
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

# 允许以 `python scripts/evaluate_router.py` 直接运行
BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.agents.domain_agents import AGENT_PROFILES  # noqa: E402
from app.agents.route_providers import (  # noqa: E402
    PROVIDER_CHOICES,
    PROVIDER_JEV,
    PROVIDER_LLM,
    PROVIDER_RULE,
    describe_providers,
    resolve_provider,
)
from app.agents.route_providers.hybrid_provider import HybridProvider  # noqa: E402
from app.core.config import settings  # noqa: E402
from app.services.privacy_filter import sanitize_query  # noqa: E402
from app.services.query_understanding import understand_question  # noqa: E402

PROJECT_DIR = BACKEND_DIR.parent
DEFAULT_DATASET = BACKEND_DIR / "tests" / "fixtures" / "router_cases.json"

# 不参与「智能体集合完全匹配」统计的类别（口径说明见 compute_metrics）
EXCLUDED_FROM_EXACT_MATCH = frozenset({"ambiguous", "out_of_scope"})


# =============================================================================
# 数据结构
# =============================================================================


@dataclass
class CaseOutcome:
    """单条用例的路由结果。"""

    case_id: str
    category: str
    question: str
    expected_agents: list[str]
    expected_primary: str
    expected_cross: bool
    expected_risk: str
    predicted_agents: list[str] = field(default_factory=list)
    predicted_primary: str | None = None
    predicted_cross: bool = False
    predicted_risk: str = "low"
    source: str = ""
    provider: str = ""
    confidence: float = 0.0
    fallback_used: bool = False
    degraded: bool = False
    elapsed_ms: int = 0
    # 微秒级耗时：规则路由单条约 0.1ms，整数毫秒精度不够，无法体现模式差异
    elapsed_us: float = 0.0
    error: str = ""
    jev_called: bool = False
    llm_called: bool = False
    redaction_types: list[str] = field(default_factory=list)

    @property
    def primary_hit(self) -> bool:
        if not self.expected_primary or self.expected_primary == "unknown":
            return True  # 无主领域期望时不参与准确率统计
        return self.predicted_primary == self.expected_primary

    @property
    def exact_match(self) -> bool:
        return set(self.predicted_agents) == set(self.expected_agents)

    @property
    def cross_hit(self) -> bool:
        return self.predicted_cross == self.expected_cross


@dataclass
class Metrics:
    """一次评测的汇总指标。"""

    provider: str
    total: int = 0
    primary_accuracy: float = 0.0
    exact_match_rate: float = 0.0
    precision: float = 0.0
    recall: float = 0.0
    f1: float = 0.0
    cross_domain_recall: float = 0.0
    high_risk_recall: float = 0.0
    low_confidence_rate: float = 0.0
    fallback_rate: float = 0.0
    error_rate: float = 0.0
    avg_latency_ms: float = 0.0
    p50_latency_ms: float = 0.0
    p95_latency_ms: float = 0.0
    # 补充：规则路由单条约 0.1ms，整数毫秒会全部显示为 0，
    # 因此额外给出微秒级均值，便于对比不同模式的开销。
    avg_latency_us: float = 0.0
    llm_calls: int = 0
    jev_calls: int = 0
    source_distribution: dict[str, int] = field(default_factory=dict)
    category_accuracy: dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "provider": self.provider,
            "total": self.total,
            "primary_domain_accuracy": round(self.primary_accuracy, 4),
            "agent_set_exact_match": round(self.exact_match_rate, 4),
            "multilabel_precision": round(self.precision, 4),
            "multilabel_recall": round(self.recall, 4),
            "multilabel_f1": round(self.f1, 4),
            "cross_domain_recall": round(self.cross_domain_recall, 4),
            "high_risk_recall": round(self.high_risk_recall, 4),
            "low_confidence_rate": round(self.low_confidence_rate, 4),
            "fallback_rate": round(self.fallback_rate, 4),
            "error_rate": round(self.error_rate, 4),
            "avg_latency_ms": round(self.avg_latency_ms, 1),
            "p50_latency_ms": round(self.p50_latency_ms, 1),
            "p95_latency_ms": round(self.p95_latency_ms, 1),
            "avg_latency_us": round(self.avg_latency_us, 2),
            "deepseek_calls": self.llm_calls,
            "jev_calls": self.jev_calls,
            "source_distribution": dict(sorted(self.source_distribution.items())),
            "category_accuracy": {k: round(v, 4) for k, v in sorted(self.category_accuracy.items())},
        }


# =============================================================================
# 数据加载
# =============================================================================


def load_cases(path: Path) -> list[dict]:
    if not path.exists():
        raise SystemExit(f"数据集不存在：{path}")
    payload = json.loads(path.read_text(encoding="utf-8"))
    cases = payload.get("questions")
    if not isinstance(cases, list) or not cases:
        raise SystemExit(f"数据集格式不正确（缺少 questions）：{path}")
    return cases


# =============================================================================
# 单条评测
# =============================================================================


def evaluate_case(case: dict, provider_name: str, *, allow_online: bool) -> CaseOutcome:
    question = str(case["question"])
    outcome = CaseOutcome(
        case_id=str(case.get("id", "")),
        category=str(case.get("category", "unknown")),
        question=question,
        expected_agents=list(case.get("expected_agents") or []),
        expected_primary=str(case.get("primary_domain") or "unknown"),
        expected_cross=bool(case.get("is_cross_domain", False)),
        expected_risk=str(case.get("risk_level") or "low"),
    )

    understanding = understand_question(question, use_llm_rewrite=False)
    sanitized = sanitize_query(
        question,
        detected_risk=understanding.risk_level,
        available_agents=list(AGENT_PROFILES.keys()),
    )
    outcome.redaction_types = list(sanitized.envelope.redaction_types)

    # jev 在线开关：未显式开启时按「未启用」处理，避免评测意外产生外部费用
    if not allow_online:
        from app.services.jev_client import reset_jev_client

        reset_jev_client()

    instance = resolve_provider(provider_name)
    trace = None
    started = time.perf_counter()
    try:
        if isinstance(instance, HybridProvider):
            result, trace = instance.route_with_trace(understanding, sanitized.envelope)
        else:
            result = instance.route(understanding, sanitized.envelope)
    except Exception as exc:  # pragma: no cover - 防御性
        outcome.error = f"{type(exc).__name__}: {str(exc)[:80]}"
        outcome.elapsed_ms = int((time.perf_counter() - started) * 1000)
        return outcome

    decision = result.decision
    outcome.predicted_agents = list(decision.agents)
    outcome.predicted_primary = decision.primary_domain
    outcome.predicted_cross = bool(decision.is_cross_domain)
    outcome.predicted_risk = decision.risk_level
    outcome.source = decision.source
    outcome.provider = result.provider
    outcome.confidence = float(result.confidence or 0.0)
    outcome.fallback_used = bool(result.fallback_used)
    outcome.degraded = bool(result.degraded)
    # 用端到端墙钟时间而不是提供者自报耗时：后者在纯规则模式下恒为 0，
    # 会让「平均/P50/P95 路由耗时」失去比较意义。
    elapsed_us = (time.perf_counter() - started) * 1_000_000
    outcome.elapsed_us = elapsed_us
    outcome.elapsed_ms = int(elapsed_us // 1000)
    outcome.error = result.error

    # 调用次数：hybrid 用轨迹，其余按 source 推断
    if trace is not None:
        outcome.jev_called = trace.jev_called
        outcome.llm_called = trace.llm_called
    else:
        outcome.jev_called = provider_name == PROVIDER_JEV and decision.source == "jev"
        outcome.llm_called = provider_name == PROVIDER_LLM and decision.source == "llm"
    return outcome


# =============================================================================
# 指标计算
# =============================================================================


def percentile(values: list[float], ratio: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round(ratio * (len(ordered) - 1)))))
    return ordered[index]


def compute_metrics(provider_name: str, outcomes: list[CaseOutcome]) -> Metrics:
    metrics = Metrics(provider=provider_name, total=len(outcomes))
    if not outcomes:
        return metrics

    # 主领域准确率：排除「无期望主领域」的用例
    primary_cases = [item for item in outcomes if item.expected_primary not in ("", "unknown")]
    if primary_cases:
        metrics.primary_accuracy = sum(1 for item in primary_cases if item.primary_hit) / len(primary_cases)

    metrics.exact_match_rate = sum(1 for item in outcomes if item.exact_match) / len(outcomes)

    # 多标签 P/R/F1（按智能体维度累加，再求全局）
    tp = fp = fn = 0
    for item in outcomes:
        expected = set(item.expected_agents)
        predicted = set(item.predicted_agents)
        tp += len(expected & predicted)
        fp += len(predicted - expected)
        fn += len(expected - predicted)
    precision = tp / (tp + fp) if (tp + fp) else 0.0
    recall = tp / (tp + fn) if (tp + fn) else 0.0
    metrics.precision = precision
    metrics.recall = recall
    metrics.f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) else 0.0

    # 跨领域召回率：期望跨领域的用例中被判为跨领域的比例
    cross_cases = [item for item in outcomes if item.expected_cross]
    if cross_cases:
        metrics.cross_domain_recall = sum(1 for item in cross_cases if item.predicted_cross) / len(
            cross_cases
        )

    # 高风险召回率
    risk_cases = [item for item in outcomes if item.expected_risk == "high"]
    if risk_cases:
        metrics.high_risk_recall = sum(1 for item in risk_cases if item.predicted_risk == "high") / len(
            risk_cases
        )

    metrics.low_confidence_rate = sum(
        1 for item in outcomes if item.confidence < low_confidence_threshold()
    ) / len(outcomes)
    metrics.fallback_rate = sum(1 for item in outcomes if item.fallback_used) / len(outcomes)
    metrics.error_rate = sum(1 for item in outcomes if item.error) / len(outcomes)

    latencies = [float(item.elapsed_ms) for item in outcomes]
    metrics.avg_latency_ms = statistics.fmean(latencies) if latencies else 0.0
    metrics.p50_latency_ms = percentile(latencies, 0.50)
    metrics.p95_latency_ms = percentile(latencies, 0.95)
    micros = [float(item.elapsed_us) for item in outcomes]
    metrics.avg_latency_us = statistics.fmean(micros) if micros else 0.0

    metrics.llm_calls = sum(1 for item in outcomes if item.llm_called)
    metrics.jev_calls = sum(1 for item in outcomes if item.jev_called)
    metrics.source_distribution = dict(Counter(item.source for item in outcomes))

    # 分类别完全匹配率
    # 口径说明：`ambiguous`（问题过于笼统）与 `out_of_scope`（与校园事务无关）
    # 两类不参与「智能体集合完全匹配」统计——标注里它们的期望集合为空，
    # 而系统的既定兜底行为是「交给覆盖面最广的通用智能体」而不是拒答，
    # 强行按空集合比较会把正常兜底记成错误，扭曲指标。
    by_category: dict[str, list[bool]] = {}
    for item in outcomes:
        if item.category in EXCLUDED_FROM_EXACT_MATCH:
            continue
        by_category.setdefault(item.category, []).append(item.exact_match)
    metrics.category_accuracy = {
        key: sum(1 for hit in hits if hit) / len(hits) for key, hits in by_category.items()
    }
    scoped = [item for item in outcomes if item.category not in EXCLUDED_FROM_EXACT_MATCH]
    if scoped:
        metrics.exact_match_rate = sum(1 for item in scoped if item.exact_match) / len(scoped)
    return metrics


def low_confidence_threshold() -> float:
    """低置信度阈值：与 Jev 的 ambiguous 下限保持一致（集中配置）。"""
    return float(settings.jev_ambiguous_min)


# =============================================================================
# 输出
# =============================================================================


def print_metrics(metrics: Metrics, outcomes: list[CaseOutcome], *, verbose: bool) -> None:
    print("=" * 78)
    print(f"路由模式：{metrics.provider}    用例数：{metrics.total}")
    print("-" * 78)
    print(f"  主领域准确率        : {metrics.primary_accuracy:.2%}")
    print(f"  智能体集合完全匹配  : {metrics.exact_match_rate:.2%}")
    print(f"  多标签 P / R / F1   : {metrics.precision:.2%} / {metrics.recall:.2%} / {metrics.f1:.2%}")
    print(f"  跨领域召回率        : {metrics.cross_domain_recall:.2%}")
    print(f"  高风险召回率        : {metrics.high_risk_recall:.2%}")
    print(f"  低置信度率(<{low_confidence_threshold():.2f})  : {metrics.low_confidence_rate:.2%}")
    print(f"  兜底率              : {metrics.fallback_rate:.2%}")
    print(f"  错误率              : {metrics.error_rate:.2%}")
    print(
        f"  路由耗时 平均/P50/P95: {metrics.avg_latency_ms:.1f} / "
        f"{metrics.p50_latency_ms:.1f} / {metrics.p95_latency_ms:.1f} ms"
        f"（平均 {metrics.avg_latency_us:.0f} 微秒/条）"
    )
    print(f"  DeepSeek 调用次数   : {metrics.llm_calls}")
    print(f"  Jev 调用次数        : {metrics.jev_calls}")
    print(f"  路由来源分布        : {metrics.source_distribution}")
    if metrics.category_accuracy:
        print("  分类别完全匹配率    :")
        for key, value in sorted(metrics.category_accuracy.items()):
            print(f"      {key:<38} {value:.2%}")

    if verbose:
        print("-" * 78)
        print("  逐条结果：")
        for item in outcomes:
            mark = "OK " if item.exact_match else "ERR"
            print(
                f"    [{mark}] {item.case_id:<10} 期望={item.expected_agents or ['-']} "
                f"实际={item.predicted_agents or ['-']} src={item.source} err={item.error or '-'}"
            )
    print()


# =============================================================================
# 主流程
# =============================================================================


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description="校园事务路由对照评测（阶段 5.5）")
    parser.add_argument(
        "--provider",
        default=PROVIDER_RULE,
        choices=[*PROVIDER_CHOICES, "all"],
        help="要评测的路由模式；all 表示四种全跑",
    )
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET, help="标注数据集路径")
    parser.add_argument("--limit", type=int, default=0, help="只跑前 N 条（0 表示全部）")
    parser.add_argument(
        "--allow-online",
        action="store_true",
        help="显式允许真实调用 Jev（默认关闭，避免评测意外产生外部费用）",
    )
    parser.add_argument("--json", type=Path, default=None, help="把结果写入 JSON 文件")
    parser.add_argument("-v", "--verbose", action="store_true", help="逐条打印结果")

    args = parser.parse_args()

    cases = load_cases(args.dataset)
    if args.limit > 0:
        cases = cases[: args.limit]

    providers = list(PROVIDER_CHOICES) if args.provider == "all" else [args.provider]

    print(f"数据集：{args.dataset}")
    print(f"用例数：{len(cases)}")
    print(f"路由模式：{', '.join(providers)}")
    print(f"真实在线调用：{'允许' if args.allow_online else '禁止（jev 按未启用运行）'}")
    print()
    for item in describe_providers():
        print(
            f"  [{ '激活' if item['active'] else '    ' }] {item['name']:<7} 可用={item['available']}  {item['note']}"
        )
    print()

    report: dict = {
        "dataset": str(args.dataset),
        "total_cases": len(cases),
        "allow_online": args.allow_online,
        "providers": {},
        "cases": {},
    }

    exit_code = 0
    for name in providers:
        outcomes = [evaluate_case(case, name, allow_online=args.allow_online) for case in cases]
        metrics = compute_metrics(name, outcomes)
        print_metrics(metrics, outcomes, verbose=args.verbose)
        report["providers"][name] = metrics.to_dict()
        report["cases"][name] = [
            {
                "id": item.case_id,
                "category": item.category,
                "expected_agents": item.expected_agents,
                "predicted_agents": item.predicted_agents,
                "expected_primary": item.expected_primary,
                "predicted_primary": item.predicted_primary,
                "expected_cross": item.expected_cross,
                "predicted_cross": item.predicted_cross,
                "expected_risk": item.expected_risk,
                "predicted_risk": item.predicted_risk,
                "source": item.source,
                "confidence": round(item.confidence, 4),
                "fallback_used": item.fallback_used,
                "elapsed_ms": item.elapsed_ms,
                "error": item.error,
                "redaction_types": item.redaction_types,
            }
            for item in outcomes
        ]
        # all 模式下，rule 之外的模式若大面积失败应视为异常
        if name != PROVIDER_RULE and metrics.error_rate > 0.5:
            exit_code = 1

    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"报告已写入：{args.json}")

    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
