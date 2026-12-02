"""对比实验三种模式的隔离性与测试集校验。

隔离性是论文结论成立的前提：如果模式 A 偷偷检索、模式 B 偷偷走 Jev，
三种模式的对比就不再是「架构差异」。这里用注入探针把违规路径变成炸弹，
一旦被访问立刻失败，而不是靠人工阅读代码。
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import pytest

from app.eval import dataset as dataset_module
from app.eval import modes as modes_module
from app.eval.dataset import DatasetError, load_dataset, summarize, validate_case
from app.eval.modes import (
    ALL_MODES,
    MODE_DIRECT_LLM,
    MODE_MULTI_AGENT,
    MODE_RAG,
    ModelParams,
    run_case,
    run_direct_llm,
    run_rag,
)
from app.services.llm_client import ChatResult, ChatUsage, LLMError
from app.services.qa_trace import TraceJournal

DATASET_PATH = Path(__file__).resolve().parents[1] / "data" / "eval" / "campus_qa_testset.jsonl"


class RecordingLLM:
    """记录调用参数的假模型（测试用桩，不参与论文实验）。"""

    def __init__(self, answer: str = "测试回答", *, fail: bool = False) -> None:
        self.answer = answer
        self.fail = fail
        self.calls: list[dict] = []

    @property
    def is_configured(self) -> bool:
        return True

    def chat(self, messages, **kwargs):  # type: ignore[no-untyped-def]
        self.calls.append({"messages": list(messages), "kwargs": dict(kwargs)})
        if self.fail:
            raise LLMError("模型调用失败（测试注入）")
        return ChatResult(
            content=self.answer,
            model="fake",
            finish_reason="stop",
            usage=ChatUsage(prompt_tokens=10, completion_tokens=10),
            elapsed_ms=1,
        )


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
        "difficulty": "easy",
        "annotation": {"status": "ai_draft"},
        "corpus_origin": "example",
    }
    payload.update(overrides)
    return validate_case(payload)


def _bomb(*args, **kwargs):  # type: ignore[no-untyped-def]
    raise AssertionError("该路径在本模式下不允许被访问")


def _hit(content: str, *, title: str = "课程重修管理办法", score: float = 0.9):  # type: ignore[no-untyped-def]
    from app.vector.store import VectorHit

    return VectorHit(
        chunk_id=1,
        document_id=16,
        score=score,
        rank=1,
        content=content,
        title=title,
        page_number=1,
        dense_similarity=score,
    )


def _outcome(hits, *, evidence_status: str = "sufficient"):  # type: ignore[no-untyped-def]
    from app.services.retrieval_service import RetrievalOutcome

    return RetrievalOutcome(
        understanding=None,  # type: ignore[arg-type]
        filter_expr="",
        top_hits=list(hits),
        fused_hits=list(hits),
        evidence_status=evidence_status,
        elapsed_ms=7,
    )


# ---------------------------------------------------------------------------
# 模式 A 隔离：禁止检索、禁止向量库、禁止 Jev、禁止编排器
# ---------------------------------------------------------------------------


class TestDirectLlmIsolation:
    def test_mode_a_never_retrieves(self, monkeypatch):  # type: ignore[no-untyped-def]
        monkeypatch.setattr(modes_module, "retrieve", _bomb)
        monkeypatch.setattr(modes_module, "hits_to_evidence", _bomb)
        monkeypatch.setattr(modes_module, "build_answer_messages", _bomb)

        llm = RecordingLLM(answer="每学期开学后两周内提交重修报名申请。")
        result = run_direct_llm(make_case(), client=llm)  # type: ignore[arg-type]

        assert result.answer_status == "answered"
        assert result.retrieved_sources == []
        assert result.retrieved_chunks == []
        assert result.retrieval_count == 0
        assert result.retrieved_context == ""
        assert result.retrieval_latency_ms == 0
        assert result.jev_call_count == 0
        assert result.agent_call_count == 0
        assert result.llm_call_count == 1

    def test_mode_a_prompt_contains_no_evidence_block(self):  # type: ignore[no-untyped-def]
        llm = RecordingLLM()
        run_direct_llm(make_case(), client=llm)  # type: ignore[arg-type]
        payload = json.dumps([item.content for item in llm.calls[0]["messages"]], ensure_ascii=False)
        assert "片段" not in payload
        assert "课程重修管理办法" not in payload

    def test_mode_a_failure_is_recorded_not_raised(self):  # type: ignore[no-untyped-def]
        llm = RecordingLLM(fail=True)
        result = run_direct_llm(make_case(), client=llm)  # type: ignore[arg-type]
        assert result.answer_status == "failed"
        assert result.error_type == "MODEL_ERROR"
        assert result.answer == ""


# ---------------------------------------------------------------------------
# 模式 B 隔离：禁止 Jev、禁止 LangGraph 编排器、禁止路由提供者
# ---------------------------------------------------------------------------


class TestRagIsolation:
    def test_mode_b_never_touches_jev_or_orchestrator(self, monkeypatch):  # type: ignore[no-untyped-def]
        from app.agents.route_providers import registry as registry_module
        from app.services import jev_client as jev_module
        from app.services import qa_service as qa_module

        monkeypatch.setattr(registry_module, "resolve_provider", _bomb)
        monkeypatch.setattr(registry_module, "route_with_provider", _bomb)
        monkeypatch.setattr(jev_module, "get_jev_client", _bomb, raising=False)
        monkeypatch.setattr(qa_module, "QaService", _bomb)

        monkeypatch.setattr(
            modes_module,
            "retrieve",
            lambda *a, **k: _outcome(
                [_hit("第四条 学生应当在每学期开学后两周内提交重修报名申请，逾期不予受理。")]
            ),
        )

        llm = RecordingLLM(answer="开学后两周内提交，逾期不予受理。")
        result = run_rag(make_case(), client=llm)  # type: ignore[arg-type]

        assert result.answer_status == "answered"
        assert result.retrieval_count == 1
        assert result.jev_call_count == 0
        assert result.agent_call_count == 0
        assert result.selected_agents == []
        assert result.route_source == ""
        assert result.retrieved_sources == ["课程重修管理办法"]
        assert "两周内" in result.retrieved_context

    def test_mode_b_refuses_when_evidence_insufficient(self, monkeypatch):  # type: ignore[no-untyped-def]
        monkeypatch.setattr(
            modes_module, "retrieve", lambda *a, **k: _outcome([], evidence_status="insufficient")
        )
        llm = RecordingLLM(answer="不应该被调用")
        result = run_rag(make_case(), client=llm)  # type: ignore[arg-type]

        assert result.answer_status == "refused"
        assert result.llm_call_count == 0
        assert llm.calls == []
        assert result.answer


# ---------------------------------------------------------------------------
# 三模式共用同一组模型参数
# ---------------------------------------------------------------------------


class TestSharedModelParams:
    def test_all_modes_use_identical_sampling_params(self, monkeypatch):  # type: ignore[no-untyped-def]
        monkeypatch.setattr(
            modes_module,
            "retrieve",
            lambda *a, **k: _outcome([_hit("第四条 学生应当在每学期开学后两周内提交重修报名申请。")]),
        )
        params = ModelParams(temperature=0.2, max_tokens=2048, timeout=90)

        direct = RecordingLLM()
        run_direct_llm(make_case(), client=direct, params=params)  # type: ignore[arg-type]
        rag = RecordingLLM()
        run_rag(make_case(), client=rag, params=params)  # type: ignore[arg-type]

        for recorder in (direct, rag):
            kwargs = recorder.calls[0]["kwargs"]
            assert kwargs["temperature"] == 0.2
            assert kwargs["max_tokens"] == 2048
            assert kwargs["timeout"] == 90


class TestOptionalTraceDisplay:
    def test_mode_a_only_displays_actual_llm_call(self):  # type: ignore[no-untyped-def]
        trace = TraceJournal()
        result = run_direct_llm(make_case(), client=RecordingLLM(), trace=trace)  # type: ignore[arg-type]
        assert result.llm_call_count == 1 and result.retrieval_count == 0
        assert [(event["node_type"], event["status"]) for event in trace.events] == [
            ("direct_llm", "started"),
            ("direct_llm", "succeeded"),
        ]

    def test_mode_b_displays_retrieval_then_llm_without_agents(self, monkeypatch):  # type: ignore[no-untyped-def]
        monkeypatch.setattr(
            modes_module,
            "retrieve",
            lambda *a, **k: _outcome([_hit("第四条 学生应当在开学后两周内提交申请。")]),
        )
        trace = TraceJournal()
        result = run_rag(make_case(), client=RecordingLLM(), trace=trace)  # type: ignore[arg-type]
        assert result.retrieval_count == 1 and result.llm_call_count == 1
        assert [event["node_type"] for event in trace.events] == ["retrieval", "retrieval", "rag", "rag"]
        assert {item["chunk_id"] for item in trace.events[1]["details"]["documents"]} == {1}
        assert all("agent" not in event["node_type"] for event in trace.events)

    def test_mode_b_refusal_marks_generation_skipped(self, monkeypatch):  # type: ignore[no-untyped-def]
        monkeypatch.setattr(
            modes_module, "retrieve", lambda *a, **k: _outcome([], evidence_status="insufficient")
        )
        trace = TraceJournal()
        result = run_rag(make_case(), client=RecordingLLM(), trace=trace)  # type: ignore[arg-type]
        assert result.llm_call_count == 0
        assert trace.events[-1]["node_type"] == "rag" and trace.events[-1]["status"] == "skipped"


# ---------------------------------------------------------------------------
# 统一入口
# ---------------------------------------------------------------------------


class TestRunCaseDispatch:
    def test_unknown_mode_rejected(self):  # type: ignore[no-untyped-def]
        with pytest.raises(ValueError, match="未知的实验模式"):
            run_case(make_case(), mode="unknown", client=RecordingLLM())  # type: ignore[arg-type]

    def test_multi_agent_requires_db_and_user(self):  # type: ignore[no-untyped-def]
        with pytest.raises(ValueError, match="模式 C 需要 db 与 user_id"):
            run_case(make_case(), mode=MODE_MULTI_AGENT, client=RecordingLLM())  # type: ignore[arg-type]

    def test_modes_tuple_is_stable(self):  # type: ignore[no-untyped-def]
        assert ALL_MODES == (MODE_DIRECT_LLM, MODE_RAG, MODE_MULTI_AGENT)


# ---------------------------------------------------------------------------
# 测试集
# ---------------------------------------------------------------------------


class TestDatasetFile:
    def test_dataset_loads_and_covers_all_types(self):  # type: ignore[no-untyped-def]
        cases = load_dataset(DATASET_PATH)
        assert len(cases) >= 60

        summary = summarize(cases)
        # 覆盖需求要求的八类题型
        assert set(summary["by_type"]) == set(dataset_module.QUESTION_TYPES)
        # 65 份手册生效后，原先 3 道“资料未生效”题已改为可回答题。
        assert summary["should_refuse"] >= 6
        assert summary["should_answer"] >= 50

    def test_dataset_declares_annotation_and_corpus_origin(self):  # type: ignore[no-untyped-def]
        cases = load_dataset(DATASET_PATH)
        for case in cases:
            assert case.annotation_status in dataset_module.ANNOTATION_STATUS
            assert case.corpus_origin in dataset_module.DATA_ORIGINS
            # 应回答的题目必须有可判分的要点，否则自动评分形同虚设
            if case.should_answer:
                assert case.required_facts, case.id
            # 拒答题不得给出 gold_answer 之外的臆造来源
            if not case.should_answer:
                assert case.expected_sources == [], case.id
            assert case.notes, f"{case.id} 缺少依据说明，人工复核无从下手"

    def test_annotation_is_honestly_marked_ai_draft(self):  # type: ignore[no-untyped-def]
        """未人工复核前不得标为 human_verified。"""
        cases = load_dataset(DATASET_PATH)
        assert all(case.annotation_status == "ai_draft" for case in cases)
        assert all(not case.is_human_verified for case in cases)

    def test_dataset_no_longer_uses_disabled_example_corpus(self):  # type: ignore[no-untyped-def]
        cases = load_dataset(DATASET_PATH)
        assert len(cases) == 60
        assert {case.corpus_origin for case in cases} == {"actual"}
        disabled_titles = {
            "课程重修管理办法",
            "课程考核成绩复核办法",
            "国家励志奖学金评定办法",
            "家庭经济困难学生认定办法",
            "学生宿舍报修与调宿管理办法",
            "校园卡使用与补办指南",
            "学生证明开具与盖章办事指南",
        }
        assert all(not disabled_titles.intersection(case.expected_sources) for case in cases)

    def test_no_annotation_date_in_the_future(self):  # type: ignore[no-untyped-def]
        """标注日期不得晚于当天：未来日期意味着标注并未真正发生（阶段 8 审计项）。"""
        today = datetime.now().strftime("%Y-%m-%d")
        cases = load_dataset(DATASET_PATH)
        future = [case.id for case in cases if str(case.annotation.get("annotated_at") or "") > today]
        assert future == [], f"以下题目的标注日期在未来：{future}"

    def test_human_review_marked_pending_until_verified(self):  # type: ignore[no-untyped-def]
        """未人工复核前必须显式标注 pending，避免被当成已确认的 Ground Truth。"""
        cases = load_dataset(DATASET_PATH)
        for case in cases:
            status = case.annotation.get("human_review")
            if case.is_human_verified:
                assert status == "done", case.id
            else:
                assert status == "pending", case.id


class TestDatasetValidation:
    def test_rejects_unknown_question_type(self):  # type: ignore[no-untyped-def]
        with pytest.raises(DatasetError, match="question_type"):
            validate_case({"id": "x", "question": "q", "question_type": "made_up"})

    def test_rejects_missing_gold_for_answerable_case(self):  # type: ignore[no-untyped-def]
        with pytest.raises(DatasetError, match="gold_answer"):
            validate_case({"id": "x", "question": "q", "should_answer": True})

    def test_rejects_unknown_corpus_origin(self):  # type: ignore[no-untyped-def]
        with pytest.raises(DatasetError, match="corpus_origin"):
            validate_case({"id": "x", "question": "q", "required_facts": ["x"], "corpus_origin": "真实"})

    def test_rejects_duplicate_ids(self, tmp_path):  # type: ignore[no-untyped-def]
        path = tmp_path / "dup.jsonl"
        line = json.dumps({"id": "a", "question": "q1", "required_facts": ["x"]}, ensure_ascii=False)
        path.write_text(f"{line}\n{line}\n", encoding="utf-8")
        with pytest.raises(DatasetError, match="重复"):
            load_dataset(path)

    def test_supports_comments_and_blank_lines(self, tmp_path):  # type: ignore[no-untyped-def]
        path = tmp_path / "with-comments.jsonl"
        body = json.dumps({"id": "a", "question": "q1", "required_facts": ["x"]}, ensure_ascii=False)
        path.write_text(f"# 注释\n\n{body}\n", encoding="utf-8")
        cases = load_dataset(path)
        assert [case.id for case in cases] == ["a"]

    def test_missing_file_raises(self, tmp_path):  # type: ignore[no-untyped-def]
        with pytest.raises(DatasetError, match="不存在"):
            load_dataset(tmp_path / "nope.jsonl")
