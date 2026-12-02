"""实验结果导出：JSON + CSV + Markdown 摘要。

诚实性约定（写在每个导出文件里）
--------------------------------
1. 每条记录都带 `data_origin`：
   - `actual`：真实调用真实模型/真实检索得到的运行结果；
   - `mock`：使用桩、故障注入或替换客户端得到的运行结果；
   - `example`：示例/演示数据，仅用于验证流程。
2. 导出文件头部写入 `honesty` 段，声明本文档的数据来源与标注状态；
   `mock` 与 `example` 文件**不得**在论文中作为真实实验结果引用。
3. 人工评分列（`answer_correctness_human`）未标注时为**空**，
   而不是 0；自动评分列（`*_auto`）是机械字符串覆盖率，仅作辅助。
"""

from __future__ import annotations

import csv
import json
import platform
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

from app.eval.metrics import CaseOutcome, summarize_mode

#: CSV 列顺序（一行 = 一道题在一个模式下的一次运行）
CSV_FIELDS: tuple[str, ...] = (
    "data_origin",
    "corpus_origin",
    "annotation_status",
    "experiment_mode",
    "question_id",
    "question_type",
    "category",
    "difficulty",
    "should_answer",
    "answer_status",
    "answer_correctness_auto",
    "answer_correctness_human",
    "evidence_support",
    "source_correctness",
    "abstention_correctness",
    "routing_success",
    "error_case",
    "error_type",
    "total_latency_ms",
    "retrieval_latency_ms",
    "jev_latency_ms",
    "agent_latency_ms",
    "llm_latency_ms",
    "llm_call_count",
    "embedding_call_count",
    "retrieval_count",
    "jev_call_count",
    "agent_call_count",
    "jev_cost_usd",
    "retrieved_sources",
    "missing_facts",
    "question",
    "answer",
    "note",
)

#: 论文里必看的指标（Markdown 摘要按此顺序输出）
HIGHLIGHT_METRICS: tuple[tuple[str, str], ...] = (
    ("answer_correctness_auto", "回答正确性（自动，辅助）"),
    ("answer_correctness_human", "回答正确性（人工，未标注为空）"),
    ("evidence_support", "证据支撑度"),
    ("source_correctness", "来源正确性"),
    ("abstention_correctness", "拒答正确性"),
)


def _git_commit() -> str:
    """当前提交号；取不到就写 unknown（不编造）。"""
    try:
        root = Path(__file__).resolve().parents[2]
        out = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        commit = out.stdout.strip()
        dirty = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        ).stdout.strip()
        if commit:
            return f"{commit}{'-dirty' if dirty else ''}"
    except Exception:  # pragma: no cover - git 不可用不影响导出
        pass
    return "unknown"


def environment_info() -> dict:
    """记录可复现信息：解释器、平台、提交号。"""
    return {
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "git_commit": _git_commit(),
        "generated_at": datetime.now(UTC).astimezone().isoformat(timespec="seconds"),
    }


def build_document(
    *,
    runs: list[dict],
    outcomes: list[CaseOutcome],
    dataset_summary: dict,
    run_config: dict,
    notes: list[str] | None = None,
) -> dict:
    """组装完整导出文档（含明细、分模式汇总、分题型汇总、诚实性声明）。"""
    from collections import Counter, defaultdict

    by_mode: dict[str, list[dict]] = defaultdict(list)
    by_mode_outcomes: dict[str, list[CaseOutcome]] = defaultdict(list)
    outcome_index = {(item.question_id, item.experiment_mode): item for item in outcomes}
    for record in runs:
        mode = str(record.get("experiment_mode") or "unknown")
        by_mode[mode].append(record)
        outcome = outcome_index.get((str(record.get("question_id")), mode))
        if outcome is not None:
            by_mode_outcomes[mode].append(outcome)

    origins = Counter(str(item.get("data_origin") or "actual") for item in runs)
    corpus_origins = Counter(str(item.get("corpus_origin") or "actual") for item in runs)
    # 只有全部为 actual 时才敢在文件里写「真实实验」
    all_actual = set(origins) <= {"actual"}

    document = {
        "schema_version": "1.0",
        "environment": environment_info(),
        "run_config": run_config,
        "dataset": dataset_summary,
        "honesty": {
            "data_origin_counts": dict(origins),
            "corpus_origin_counts": dict(corpus_origins),
            "all_runs_actual": all_actual,
            "statement": (
                "本次导出的全部运行结果均为真实执行（data_origin=actual），可直接用于论文对比实验。"
                if all_actual
                else (
                    "本次导出包含 mock/example 数据，"
                    "**不得**在论文中作为真实实验结果引用；"
                    "真实实验需在真实模型与真实语料下重新运行。"
                )
            ),
            "corpus_note": (
                "`corpus_origin=actual` 的题目依据学校真实发布文件（学生手册 2026 版抽取的正式文件）；"
                "`corpus_origin=example` 的题目依据开发阶段录入的示例语料（占位域名、非真实发布文件），"
                "两组必须分开汇报，示例组结果不代表学校真实规则的解答质量。"
            ),
            "annotation_note": (
                "`answer_correctness_human` 为人工标注列，未标注时为空；"
                "`*_auto` 为机械字符串覆盖率，仅作辅助，最终结论以人工标注为准。"
            ),
            "abstention_note": (
                "拒答正确性按线上链路的 `answer_status` 判定；"
                "对于语料外问题，系统可能以「现有资料无法确认」作答而状态仍是 answered，"
                "此时自动口径记为「应拒答却作答」，人工复核应结合回答内容判定。"
            ),
            "cost_note": (
                "`jev_cost_usd` 仅在路由接口真实返回 usage 时有值，"
                "未返回时为空，不做任何按 token 估算。"
            ),
        },
        "summary_by_mode": {
            mode: summarize_mode(by_mode[mode], by_mode_outcomes[mode]) for mode in sorted(by_mode)
        },
        "summary_by_question_type": _summary_by_type(runs, outcomes),
        "records": list(runs),
        "scores": [item.to_dict() for item in outcomes],
        "notes": list(notes or []),
    }
    return document


def _summary_by_type(runs: list[dict], outcomes: list[CaseOutcome]) -> dict:
    """按题型汇总（不依赖 dataset 对象，便于从导出文件直接复算）。"""
    from collections import defaultdict

    index = {str(item.get("question_id")): item for item in runs}
    grouped: dict[str, list[CaseOutcome]] = defaultdict(list)
    for item in outcomes:
        record = index.get(item.question_id) or {}
        grouped[str(record.get("question_type") or "unknown")].append(item)

    def mean(values: list[float | None]) -> float | None:
        clean = [value for value in values if value is not None]
        return round(sum(clean) / len(clean), 4) if clean else None

    return {
        question_type: {
            "count": len(items),
            "answer_correctness_auto": mean([item.answer_correctness_auto for item in items]),
            "answer_correctness_human": mean([item.answer_correctness_human for item in items]),
            "source_correctness": mean([item.source_correctness for item in items]),
            "abstention_correctness": mean([item.abstention_correctness for item in items]),
            "error_case_counts": _count_errors(items),
        }
        for question_type, items in sorted(grouped.items())
    }


def _count_errors(items: list[CaseOutcome]) -> dict:
    counts: dict[str, int] = {}
    for item in items:
        if item.error_case:
            counts[item.error_case] = counts.get(item.error_case, 0) + 1
    return counts


def write_json(document: dict, path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def write_csv(document: dict, path: Path) -> Path:
    """写明细 CSV；`utf-8-sig` 便于 Excel 直接打开。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    scores = {(item["question_id"], item["experiment_mode"]): item for item in document["scores"]}

    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(CSV_FIELDS), extrasaction="ignore")
        writer.writeheader()
        for record in document["records"]:
            key = (str(record.get("question_id")), str(record.get("experiment_mode")))
            score = scores.get(key) or {}
            writer.writerow(
                {
                    "data_origin": record.get("data_origin"),
                    "corpus_origin": record.get("corpus_origin"),
                    "annotation_status": record.get("annotation_status"),
                    "experiment_mode": record.get("experiment_mode"),
                    "question_id": record.get("question_id"),
                    "question_type": record.get("question_type"),
                    "category": record.get("category"),
                    "difficulty": record.get("difficulty"),
                    "should_answer": record.get("should_answer"),
                    "answer_status": record.get("answer_status"),
                    "answer_correctness_auto": score.get("answer_correctness_auto"),
                    "answer_correctness_human": score.get("answer_correctness_human"),
                    "evidence_support": score.get("evidence_support"),
                    "source_correctness": score.get("source_correctness"),
                    "abstention_correctness": score.get("abstention_correctness"),
                    "routing_success": record.get("routing_success"),
                    "error_case": score.get("error_case"),
                    "error_type": record.get("error_type"),
                    "total_latency_ms": record.get("total_latency_ms"),
                    "retrieval_latency_ms": record.get("retrieval_latency_ms"),
                    "jev_latency_ms": record.get("jev_latency_ms"),
                    "agent_latency_ms": record.get("agent_latency_ms"),
                    "llm_latency_ms": record.get("llm_latency_ms"),
                    "llm_call_count": record.get("llm_call_count"),
                    "embedding_call_count": record.get("embedding_call_count"),
                    "retrieval_count": record.get("retrieval_count"),
                    "jev_call_count": record.get("jev_call_count"),
                    "agent_call_count": record.get("agent_call_count"),
                    "jev_cost_usd": record.get("jev_cost_usd"),
                    "retrieved_sources": " | ".join(record.get("retrieved_sources") or []),
                    "missing_facts": " | ".join(score.get("missing_facts") or []),
                    "question": record.get("question"),
                    "answer": record.get("answer"),
                    "note": score.get("note"),
                }
            )
    return path


def _fmt(value: object) -> str:
    if value is None:
        return "—"
    if isinstance(value, float):
        return f"{value:.4f}".rstrip("0").rstrip(".")
    return str(value)


def write_markdown(document: dict, path: Path) -> Path:
    """写 Markdown 摘要（论文表格可直接引用）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    env = document["environment"]
    honesty = document["honesty"]
    modes = document["summary_by_mode"]

    lines: list[str] = []
    lines.append("# 对比实验结果摘要（自动生成）")
    lines.append("")
    lines.append(f"- 生成时间：{env['generated_at']}")
    lines.append(f"- 代码提交：`{env['git_commit']}`")
    lines.append(f"- Python：{env['python']} ｜ 平台：{env['platform']}")
    lines.append(f"- 数据来源统计（运行）：{honesty['data_origin_counts']}")
    lines.append(f"- 语料来源统计（题目）：{honesty['corpus_origin_counts']}")
    lines.append("")
    lines.append(f"> {honesty['statement']}")
    lines.append("")
    lines.append(f"> {honesty['corpus_note']}")
    lines.append("")
    lines.append(f"> {honesty['annotation_note']}")
    lines.append("")
    lines.append(f"> {honesty['abstention_note']}")
    lines.append("")
    lines.append(f"> {honesty['cost_note']}")
    lines.append("")

    lines.append("## 一、测试集概况")
    lines.append("")
    dataset = document["dataset"]
    lines.append(f"- 题目总数：{dataset.get('total')}")
    lines.append(f"- 应回答 / 应拒答：{dataset.get('should_answer')} / {dataset.get('should_refuse')}")
    lines.append(f"- 已人工确认标注：{dataset.get('human_verified')}")
    lines.append(f"- 题型分布：{dataset.get('by_type')}")
    lines.append(f"- 难度分布：{dataset.get('by_difficulty')}")
    lines.append(f"- 标注状态：{dataset.get('by_annotation')}")
    lines.append(f"- 语料来源：{dataset.get('by_corpus_origin')}")
    lines.append("")

    lines.append("## 二、三种模式核心指标")
    lines.append("")
    header = "| 指标 | " + " | ".join(modes.keys()) + " |"
    lines.append(header)
    lines.append("|" + "---|" * (len(modes) + 1))
    for key, label in HIGHLIGHT_METRICS:
        row = [label] + [_fmt(modes[mode].get(key)) for mode in modes]
        lines.append("| " + " | ".join(row) + " |")
    lines.append("")
    lines.append("| 运行规模 | " + " | ".join(modes.keys()) + " |")
    lines.append("|" + "---|" * (len(modes) + 1))
    for key, label in (
        ("runs", "运行次数"),
        ("answered", "正常回答"),
        ("refused", "拒答"),
        ("failed", "执行失败"),
    ):
        lines.append("| " + " | ".join([label] + [_fmt(modes[mode].get(key)) for mode in modes]) + " |")
    lines.append("")

    lines.append("## 三、效率指标")
    lines.append("")
    lines.append("| 指标 | " + " | ".join(modes.keys()) + " |")
    lines.append("|" + "---|" * (len(modes) + 1))
    for key, label in (
        ("latency_ms_avg", "端到端耗时均值(ms)"),
        ("latency_ms_p50", "P50(ms)"),
        ("latency_ms_p95", "P95(ms)"),
        ("llm_call_count_avg", "LLM 调用次数均值"),
        ("embedding_call_count_avg", "Embedding 调用次数均值"),
        ("retrieval_count_avg", "检索次数均值"),
        ("jev_call_count_avg", "Jev 调用次数均值"),
        ("agent_call_count_avg", "智能体节点数均值"),
        ("routing_success_rate", "路由命中率"),
        ("jev_cost_usd_total", "Jev 费用合计(USD，接口返回为准)"),
    ):
        values = [_fmt(modes[mode].get(key)) for mode in modes]
        if all(value == "—" for value in values):
            continue
        lines.append("| " + " | ".join([label, *values]) + " |")
    lines.append("")

    lines.append("### 耗时拆分（均值，毫秒）")
    lines.append("")
    lines.append("| 阶段 | " + " | ".join(modes.keys()) + " |")
    lines.append("|" + "---|" * (len(modes) + 1))
    for key, label in (
        ("retrieval", "检索"),
        ("jev", "Jev 路由"),
        ("agent", "智能体"),
        ("llm", "大模型生成"),
    ):
        row = [label]
        for mode in modes:
            row.append(_fmt((modes[mode].get("latency_breakdown_ms") or {}).get(key)))
        lines.append("| " + " | ".join(row) + " |")
    lines.append("")

    lines.append("## 四、分题型指标")
    lines.append("")
    by_type = document["summary_by_question_type"]
    lines.append("| 题型 | 题数 | 回答正确性(自动) | 来源正确性 | 拒答正确性 | 错误案例 |")
    lines.append("|---|---|---|---|---|---|")
    for question_type, item in by_type.items():
        lines.append(
            "| " + " | ".join(
                [
                    question_type,
                    _fmt(item.get("count")),
                    _fmt(item.get("answer_correctness_auto")),
                    _fmt(item.get("source_correctness")),
                    _fmt(item.get("abstention_correctness")),
                    str(item.get("error_case_counts") or {}),
                ]
            ) + " |"
        )
    lines.append("")

    lines.append("## 五、错误案例分布")
    lines.append("")
    lines.append("| 模式 | 错误案例统计 |")
    lines.append("|---|---|")
    for mode in modes:
        lines.append(f"| {mode} | {modes[mode].get('error_cases') or '无'} |")
    lines.append("")

    if document.get("notes"):
        lines.append("## 六、实验说明")
        lines.append("")
        for note in document["notes"]:
            lines.append(f"- {note}")
        lines.append("")

    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def export_all(document: dict, output_dir: Path, stem: str) -> dict[str, str]:
    """一次导出 JSON / CSV / Markdown 三份文件。"""
    output_dir.mkdir(parents=True, exist_ok=True)
    return {
        "json": str(write_json(document, output_dir / f"{stem}.json")),
        "csv": str(write_csv(document, output_dir / f"{stem}.csv")),
        "markdown": str(write_markdown(document, output_dir / f"{stem}.md")),
    }


__all__ = [
    "CSV_FIELDS",
    "HIGHLIGHT_METRICS",
    "build_document",
    "environment_info",
    "export_all",
    "write_csv",
    "write_json",
    "write_markdown",
]
