"""实验指标、错误分类与结果导出的正确性。

重点不是「分数好看」，而是：
1. 没有数据的指标必须是 `None`，不能悄悄变成 0；
2. 每条错误都能落到 16 类错误案例中的一类；
3. 导出文件必须如实区分「真实执行(actual)」与「桩/示例(mock/example)」。
"""

from __future__ import annotations

import csv
import json
from pathlib import Path

import pytest

from app.eval import metrics as metrics_module  # noqa: F401  （模块可导入性是导入层的断言对象）
from app.eval.dataset import validate_case
from app.eval.metrics import (
    CaseOutcome,
    ErrorCase,
    coverage,
    fact_present,
    missing,
    normalize,
    score_case,
    summarize_by_type,
    summarize_mode,
)
from app.eval.modes import ModeResult
from app.eval.report import build_document, export_all


def make_case(**overrides):  # type: ignore[no-untyped-def]
    payload = {
        "id": "case-1",
        "question": "重修报名的时间要求是什么？",
        "category": "academic",
        "question_type": "single_fact",
        "gold_answer": "开学后两周内提交，逾期不予受理。",
        "required_facts": ["开学后两周内", "逾期不予受理"],
        "expected_sources": ["课程重修管理办法"],
        "expected_agents": ["academic"],
        "should_answer": True,
        "annotation": {"status": "ai_draft"},
    }
    payload.update(overrides)
    return validate_case(payload)


def make_run(**overrides):  # type: ignore[no-untyped-def]
    payload = {
        "mode": "rag",
        "question_id": "case-1",
        "question": "重修报名的时间要求是什么？",
        "answer": "学生应当在开学后两周内提交重修报名申请，逾期不予受理。",
        "answer_status": "answered",
        "retrieved_sources": ["课程重修管理办法"],
        "total_latency_ms": 1000,
        "retrieval_latency_ms": 200,
        "llm_latency_ms": 700,
        "llm_call_count": 1,
        "retrieval_count": 1,
        "retrieval_performed": True,
    }
    payload.update(overrides)
    return ModeResult(**payload)


class TestTextMatching:
    @pytest.mark.parametrize(
        ("fact", "text"),
        [
            ("开学后两周内", "应当在开学后两周内提交"),
            ("23：00", "宿舍楼 23:00 关门"),
            ("每学分八十元", "重修费用按学分收取，每学分 八十 元。"),
            ("《课程重修申请表》", "提交课程重修申请表一份"),
            ("5个工作日", "公示时间不得少于 5 个工作日"),
        ],
    )
    def test_fact_matches_across_punctuation_and_spacing(self, fact, text):  # type: ignore[no-untyped-def]
        assert fact_present(fact, text)

    def test_fact_absent(self):  # type: ignore[no-untyped-def]
        assert not fact_present("每学分八十元", "重修费用按学分收取")

    def test_normalize_strips_punctuation(self):  # type: ignore[no-untyped-def]
        assert normalize("宿舍楼 23：00 关门；") == "宿舍楼2300关门"

    def test_coverage_is_none_without_required_facts(self):  # type: ignore[no-untyped-def]
        """没有判分要点时必须返回 None，而不是 0（避免把「没数据」写成「0 分」）。"""
        assert coverage([], "任意回答") is None
        assert coverage(["", "  "], "任意回答") is None

    def test_missing_lists_uncovered_facts(self):  # type: ignore[no-untyped-def]
        assert missing(["开学后两周内", "逾期不予受理"], "开学后两周内提交") == ["逾期不予受理"]


class TestErrorTaxonomy:
    def test_taxonomy_has_sixteen_categories(self):  # type: ignore[no-untyped-def]
        assert len(ErrorCase.ALL) == 16
        assert len(set(ErrorCase.ALL)) == 16

    def test_correct_answer_has_no_error_case(self):  # type: ignore[no-untyped-def]
        outcome = score_case(
            make_case(),
            make_run(),
            retrieved_context="第四条 学生应当在每学期开学后两周内提交重修报名申请，逾期不予受理。",
        )
        assert outcome.error_case == ""
        assert outcome.answer_correctness_auto == 1.0
        assert outcome.evidence_support == 1.0
        assert outcome.source_correctness == 1.0
        assert outcome.abstention_correctness == 1.0

    def test_wrong_answer_with_evidence_is_hallucination(self):  # type: ignore[no-untyped-def]
        outcome = score_case(
            make_case(),
            make_run(answer="重修报名没有时间限制。"),
            retrieved_context="学生应当在每学期开学后两周内提交重修报名申请，逾期不予受理。",
        )
        assert outcome.error_case == ErrorCase.LLM_HALLUCINATION
        assert outcome.missing_facts == ["开学后两周内", "逾期不予受理"]

    def test_missing_source_is_retrieval_miss(self):  # type: ignore[no-untyped-def]
        outcome = score_case(
            make_case(),
            make_run(retrieved_sources=[], answer="开学后两周内提交，逾期不予受理。"),
            retrieved_context="",
        )
        assert outcome.error_case == ErrorCase.RETRIEVAL_MISS
        assert outcome.source_correctness == 0.0
        assert outcome.evidence_support == 0.0

    def test_wrong_source_is_wrong_source(self):  # type: ignore[no-untyped-def]
        outcome = score_case(
            make_case(),
            make_run(retrieved_sources=["校园卡使用与补办指南"]),
            retrieved_context="校园卡遗失后应当立即挂失。开学后两周内提交，逾期不予受理。",
        )
        assert outcome.error_case == ErrorCase.WRONG_SOURCE

    def test_missing_evidence_is_insufficient_context(self):  # type: ignore[no-untyped-def]
        outcome = score_case(
            make_case(),
            make_run(answer="开学后两周内提交，逾期不予受理。"),
            retrieved_context="本条资料与重修报名无关。",
        )
        assert outcome.error_case == ErrorCase.INSUFFICIENT_CONTEXT

    def test_should_refuse_but_answered(self):  # type: ignore[no-untyped-def]
        case = make_case(
            id="no-answer-1",
            required_facts=[],
            expected_sources=[],
            should_answer=False,
        )
        outcome = score_case(case, make_run(answer="可以借 30 本。", retrieved_sources=[]))
        assert outcome.abstention_correctness == 0.0
        assert outcome.error_case == ErrorCase.NO_RELEVANT_DOCUMENT

    def test_correct_refusal_is_not_an_error(self):  # type: ignore[no-untyped-def]
        case = make_case(
            id="no-answer-2", required_facts=[], expected_sources=[], should_answer=False
        )
        outcome = score_case(
            case,
            make_run(answer="现有资料无法确认，请以学校最新通知为准。", answer_status="refused"),
        )
        assert outcome.abstention_correctness == 1.0
        assert outcome.error_case == ""

    def test_wrong_agent_route_detected(self):  # type: ignore[no-untyped-def]
        outcome = score_case(
            make_case(),
            make_run(routing_success=False, retrieved_sources=[]),
        )
        assert outcome.error_case == ErrorCase.WRONG_AGENT_ROUTE

    @pytest.mark.parametrize(
        ("error_type", "expected"),
        [
            ("timeout", ErrorCase.LLM_TIMEOUT),
            ("rate_limited", ErrorCase.JEV_RATE_LIMIT),
            ("unauthorized", ErrorCase.JEV_AUTH_ERROR),
            ("forbidden", ErrorCase.JEV_AUTH_ERROR),
            ("circuit_open", ErrorCase.JEV_CIRCUIT_OPEN),
            ("insufficient_balance", ErrorCase.JEV_LOW_CREDIT),
            ("MODEL_ERROR", ErrorCase.MODEL_ERROR),
        ],
    )
    def test_runtime_errors_map_to_categories(self, error_type, expected):  # type: ignore[no-untyped-def]
        outcome = score_case(
            make_case(),
            make_run(answer="", answer_status="failed", error_type=error_type),
        )
        assert outcome.error_case == expected

    def test_failed_run_scores_zero_abstention(self):  # type: ignore[no-untyped-def]
        outcome = score_case(make_case(), make_run(answer="", answer_status="failed"))
        assert outcome.abstention_correctness == 0.0
        assert outcome.error_case == ErrorCase.UNKNOWN_ERROR


class TestNoRetrievalMode:
    """模式 A 不做检索：来源与证据类指标必须「不适用」，不能记 0。"""

    def make_direct_run(self, **overrides):  # type: ignore[no-untyped-def]
        payload = {
            "mode": "direct_llm",
            "retrieved_sources": [],
            "retrieval_count": 0,
            "retrieval_performed": False,
        }
        payload.update(overrides)
        return make_run(**payload)

    def test_evidence_and_source_metrics_are_not_applicable(self):  # type: ignore[no-untyped-def]
        outcome = score_case(make_case(), self.make_direct_run())
        assert outcome.evidence_support is None
        assert outcome.source_correctness is None
        assert outcome.source_recall is None

    def test_wrong_answer_without_retrieval_is_hallucination(self):  # type: ignore[no-untyped-def]
        outcome = score_case(make_case(), self.make_direct_run(answer="重修随时可以报名。"))
        assert outcome.error_case == ErrorCase.LLM_HALLUCINATION

    def test_correct_answer_without_retrieval_has_no_error(self):  # type: ignore[no-untyped-def]
        outcome = score_case(make_case(), self.make_direct_run())
        assert outcome.error_case == ""

    def test_unexpected_refusal_without_retrieval(self):  # type: ignore[no-untyped-def]
        outcome = score_case(
            make_case(), self.make_direct_run(answer="无法确认。", answer_status="refused")
        )
        assert outcome.abstention_correctness == 0.0
        assert outcome.error_case == ErrorCase.INSUFFICIENT_CONTEXT

    def test_invented_answer_for_unanswerable_case(self):  # type: ignore[no-untyped-def]
        case = make_case(id="no-answer-3", required_facts=[], expected_sources=[], should_answer=False)
        outcome = score_case(case, self.make_direct_run(answer="图书馆可以借 30 本。"))
        assert outcome.error_case == ErrorCase.NO_RELEVANT_DOCUMENT

    def test_retrieval_failure_maps_to_retrieval_miss(self):  # type: ignore[no-untyped-def]
        outcome = score_case(
            make_case(),
            make_run(answer="", answer_status="failed", error_type="retrieval_error"),
        )
        assert outcome.error_case == ErrorCase.RETRIEVAL_MISS


class TestSummaries:
    def test_means_ignore_missing_values(self):  # type: ignore[no-untyped-def]
        records = [make_run().to_dict(), make_run().to_dict()]
        outcomes = [
            CaseOutcome("case-1", "rag", answer_correctness_auto=1.0, source_correctness=None),
            CaseOutcome("case-1", "rag", answer_correctness_auto=None, source_correctness=0.5),
        ]
        summary = summarize_mode(records, outcomes)
        assert summary["answer_correctness_auto"] == 1.0
        assert summary["source_correctness"] == 0.5
        # 人工列没有任何标注时必须为空，不能是 0
        assert summary["answer_correctness_human"] is None

    def test_latency_percentiles_and_breakdown(self):  # type: ignore[no-untyped-def]
        records = [
            make_run(total_latency_ms=100, retrieval_latency_ms=10, llm_latency_ms=90).to_dict(),
            make_run(total_latency_ms=300, retrieval_latency_ms=30, llm_latency_ms=270).to_dict(),
        ]
        summary = summarize_mode(records, [])
        assert summary["latency_ms_avg"] == 200.0
        assert summary["latency_ms_p50"] == 100.0
        assert summary["latency_ms_p95"] == 300.0
        assert summary["latency_breakdown_ms"]["retrieval"] == 20.0
        assert summary["latency_breakdown_ms"]["llm"] == 180.0

    def test_cost_is_unavailable_without_interface_usage(self):  # type: ignore[no-untyped-def]
        records = [make_run(jev_call_count=1, jev_cost_usd=None).to_dict()]
        summary = summarize_mode(records, [])
        assert summary["jev_cost_usd_total"] == "unavailable"

    def test_cost_sums_real_reported_values(self):  # type: ignore[no-untyped-def]
        records = [
            make_run(jev_call_count=1, jev_cost_usd=0.000143).to_dict(),
            make_run(jev_call_count=1, jev_cost_usd=0.000157).to_dict(),
        ]
        summary = summarize_mode(records, [])
        assert summary["jev_cost_usd_total"] == pytest.approx(0.0003, abs=1e-9)

    def test_question_type_grouping(self):  # type: ignore[no-untyped-def]
        cases = {
            "case-1": make_case(),
            "case-2": make_case(id="case-2", question_type="no_answer", required_facts=[]),
        }
        outcomes = [
            CaseOutcome("case-1", "rag", answer_correctness_auto=1.0),
            CaseOutcome("case-2", "rag", answer_correctness_auto=0.0, error_case=ErrorCase.RETRIEVAL_MISS),
        ]
        grouped = summarize_by_type(outcomes, cases)
        assert grouped["single_fact"]["count"] == 1
        assert grouped["no_answer"]["error_cases"] == {ErrorCase.RETRIEVAL_MISS: 1}

    def test_error_cases_counter_in_summary(self):  # type: ignore[no-untyped-def]
        records = [make_run().to_dict()]
        outcomes = [CaseOutcome("case-1", "rag", error_case=ErrorCase.RETRIEVAL_MISS)]
        summary = summarize_mode(records, outcomes)
        assert summary["error_cases"] == {ErrorCase.RETRIEVAL_MISS: 1}


def make_document(records, outcomes, *, corpus_origin="actual"):  # type: ignore[no-untyped-def]
    enriched = [dict(record, corpus_origin=corpus_origin, question_type="single_fact") for record in records]
    return build_document(
        runs=enriched,
        outcomes=outcomes,
        dataset_summary={
            "total": len(enriched),
            "by_type": {"single_fact": len(enriched)},
            "by_difficulty": {"easy": len(enriched)},
            "by_annotation": {"ai_draft": len(enriched)},
            "by_corpus_origin": {corpus_origin: len(enriched)},
            "should_answer": len(enriched),
            "should_refuse": 0,
            "human_verified": 0,
        },
        run_config={"modes": ["rag"], "model": "deepseek-flash"},
        notes=["测试用说明"],
    )


class TestReportExport:
    def test_actual_runs_are_declared_usable(self):  # type: ignore[no-untyped-def]
        document = make_document([make_run().to_dict()], [CaseOutcome("case-1", "rag")])
        assert document["honesty"]["all_runs_actual"] is True
        assert "可直接用于论文对比实验" in document["honesty"]["statement"]

    def test_mock_runs_are_flagged_as_unusable(self):  # type: ignore[no-untyped-def]
        record = make_run().to_dict()
        record["data_origin"] = "mock"
        document = make_document([record], [CaseOutcome("case-1", "rag")])
        assert document["honesty"]["all_runs_actual"] is False
        assert "不得" in document["honesty"]["statement"]

    def test_corpus_origin_is_tracked_separately(self):  # type: ignore[no-untyped-def]
        document = make_document(
            [make_run().to_dict()], [CaseOutcome("case-1", "rag")], corpus_origin="example"
        )
        assert document["honesty"]["data_origin_counts"] == {"actual": 1}
        assert document["honesty"]["corpus_origin_counts"] == {"example": 1}
        assert "示例语料" in document["honesty"]["corpus_note"]

    def test_exports_json_csv_markdown(self, tmp_path):  # type: ignore[no-untyped-def]
        outcome = CaseOutcome(
            "case-1",
            "rag",
            answer_correctness_auto=1.0,
            source_correctness=1.0,
            abstention_correctness=1.0,
            missing_facts=[],
        )
        document = make_document([make_run().to_dict()], [outcome])
        files = export_all(document, tmp_path, "unit-test")

        payload = json.loads(Path(files["json"]).read_text(encoding="utf-8"))
        assert payload["schema_version"] == "1.0"
        assert payload["summary_by_mode"]["rag"]["runs"] == 1

        with Path(files["csv"]).open(encoding="utf-8-sig", newline="") as handle:
            rows = list(csv.DictReader(handle))
        assert len(rows) == 1
        assert rows[0]["question_id"] == "case-1"
        assert rows[0]["corpus_origin"] == "actual"
        # 未人工标注的列必须是空值，不能写成 0
        assert rows[0]["answer_correctness_human"] == ""

        markdown = Path(files["markdown"]).read_text(encoding="utf-8")
        assert "对比实验结果摘要" in markdown
        assert "三种模式核心指标" in markdown
        assert "错误案例分布" in markdown
        assert "人工标注" in markdown

    def test_markdown_omits_metrics_without_data(self, tmp_path):  # type: ignore[no-untyped-def]
        document = make_document([make_run().to_dict()], [CaseOutcome("case-1", "rag")])
        files = export_all(document, tmp_path, "unit-test-2")
        markdown = Path(files["markdown"]).read_text(encoding="utf-8")
        # 没有任何 Jev 费用样本时，不该出现费用行
        assert "Jev 费用合计" not in markdown

    def test_document_records_environment_and_notes(self):  # type: ignore[no-untyped-def]
        document = make_document([make_run().to_dict()], [CaseOutcome("case-1", "rag")])
        assert document["environment"]["python"]
        assert document["environment"]["git_commit"]
        assert document["notes"] == ["测试用说明"]
        assert document["summary_by_mode"]["rag"]["runs"] == 1


class TestDatasetSummarizeIntegration:
    def test_summarize_counts_corpus_origin(self):  # type: ignore[no-untyped-def]
        from app.eval.dataset import summarize

        summary = summarize([make_case(corpus_origin="actual"), make_case(id="b", corpus_origin="example")])
        assert summary["by_corpus_origin"] == {"actual": 1, "example": 1}
