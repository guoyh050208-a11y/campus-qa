"""执行轨迹测试：事件来自真实状态图节点，外部模型与向量库仅在测试中替身。"""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.agents.errors import AgentExecutionError
from app.agents.orchestrator import AgentRuntime, CampusAgentGraph, RunLimits, build_initial_state
from app.agents.route_providers.jev_provider import JevProvider
from app.services import qa_service as qa_service_module
from app.services import qa_trace, retrieval_service
from app.services.jev_client import JevCallResult
from app.services.qa_service import QaService, build_citations
from app.services.qa_trace import TraceJournal, public_source_url, public_summary
from tests.test_agent_state_and_graph import (
    CROSS_ROUTE,
    SIMPLE_ROUTE,
    FakeEncoder,
    FakeStore,
    ScriptedLLM,
    make_hit,
)

pytestmark = pytest.mark.unit


def _state(question: str) -> dict:
    return build_initial_state(
        question=question,
        user_id=1,
        conversation_id=1,
        qa_record_id=1,
        use_llm_rewrite=False,
    )


def _wire_retrieval(monkeypatch: pytest.MonkeyPatch, store: FakeStore) -> None:
    monkeypatch.setattr(retrieval_service, "get_embedder", lambda: FakeEncoder())
    monkeypatch.setattr(retrieval_service, "MilvusStore", lambda *args, **kwargs: store)
    monkeypatch.setattr(retrieval_service, "_filter_current_chunks", lambda hits, **kwargs: hits)


def test_sequence_is_strictly_increasing_with_parallel_emitters() -> None:
    journal = TraceJournal()
    with ThreadPoolExecutor(max_workers=4) as executor:
        list(executor.map(lambda _: journal.emit("retrieval", "started"), range(40)))
    assert [event["sequence"] for event in journal.events] == list(range(1, 41))
    assert {event["run_id"] for event in journal.events} == {journal.run_id}
    assert all(event["timestamp"] and event["elapsed_ms"] == 0 for event in journal.events)


def test_public_summary_removes_user_contact_and_credentials() -> None:
    summary = public_summary("我的手机号是 13800138000，Bearer abcdefghijklmnop")
    assert "13800138000" not in summary
    assert "abcdefghijklmnop" not in summary
    assert public_source_url("https://alice:secret@example.edu.cn/policy?api_key=secret#part") == (
        "https://example.edu.cn/policy"
    )


def test_single_domain_trace_has_only_real_path_and_cited_source(monkeypatch: pytest.MonkeyPatch) -> None:
    store = FakeStore(hits=[make_hit(1, "academic")])
    _wire_retrieval(monkeypatch, store)
    journal = TraceJournal()
    runtime = AgentRuntime(
        client=ScriptedLLM(route_payload=json.dumps(SIMPLE_ROUTE, ensure_ascii=False)),
        store=store,
        trace=journal,
        route_provider="llm",
    )
    state = CampusAgentGraph(runtime).run(_state("重修怎么报名？"))
    completed = [event for event in journal.events if event["status"] != "started"]
    nodes = [event["node_type"] for event in completed]
    assert "generate" in nodes and "retrieval" in nodes and "verify_answer" in nodes
    assert "aggregate" not in nodes
    assert "student_affairs_agent" not in nodes and "campus_life_agent" not in nodes
    selected = next(event for event in completed if event["node_type"] == "plan_route")
    assert selected["details"]["selected_agents"] == ["academic"]

    retrieval = next(event for event in completed if event["node_type"] == "retrieval")
    source = retrieval["details"]["documents"][0]
    cited = build_citations(state["merged_hits"], state["answer_text"])
    assert source["chunk_id"] in {item.chunk_id for item in cited if item.cited}
    assert source["title"] == cited[0].title
    assert source["source_url"] == cited[0].source_url


def test_cross_domain_trace_only_shows_selected_agents(monkeypatch: pytest.MonkeyPatch) -> None:
    store = FakeStore(hits=[make_hit(1, "academic"), make_hit(2, "student_affairs", score=0.6)])
    _wire_retrieval(monkeypatch, store)
    journal = TraceJournal()
    runtime = AgentRuntime(
        client=ScriptedLLM(route_payload=json.dumps(CROSS_ROUTE, ensure_ascii=False)),
        store=store,
        trace=journal,
        route_provider="llm",
    )
    CampusAgentGraph(runtime).run(_state("重修会影响奖学金吗？"))
    nodes = [event["node_type"] for event in journal.events]
    assert "academic_agent" in nodes and "student_affairs_agent" in nodes
    assert "campus_life_agent" not in nodes
    assert "aggregate" in nodes
    route = next(
        event
        for event in journal.events
        if event["node_type"] == "plan_route" and event["status"] != "started"
    )
    assert route["details"]["selected_agents"] == ["academic", "student_affairs"]


def test_jev_failure_is_attached_to_actual_route_node(monkeypatch: pytest.MonkeyPatch) -> None:
    store = FakeStore(hits=[make_hit(1, "academic")])
    _wire_retrieval(monkeypatch, store)

    class FailedJev:
        def decide(self, **kwargs):  # type: ignore[no-untyped-def]
            return JevCallResult(error="timeout", error_message="调用超时", elapsed_ms=42, attempts=1)

    journal = TraceJournal()
    runtime = AgentRuntime(
        client=ScriptedLLM(),
        store=store,
        trace=journal,
        route_provider=JevProvider(client=FailedJev()),  # type: ignore[arg-type]
    )
    CampusAgentGraph(runtime).run(_state("重修怎么报名？"))
    route = next(
        event
        for event in journal.events
        if event["node_type"] == "plan_route" and event["status"] != "started"
    )
    assert route["details"]["jev"] == {"status": "failed", "elapsed_ms": 42, "error": "timeout"}
    assert all(
        "jev" not in event["details"] for event in journal.events if event["node_type"] != "plan_route"
    )


def test_retrieval_failure_and_skipped_agents_are_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.agents.domain_agents import DomainAgent

    store = FakeStore(hits=[])
    _wire_retrieval(monkeypatch, store)

    def fail_retrieve(*args, **kwargs):  # type: ignore[no-untyped-def]
        raise AgentExecutionError("academic", "测试检索故障")

    monkeypatch.setattr(DomainAgent, "retrieve", fail_retrieve)
    journal = TraceJournal()
    runtime = AgentRuntime(
        client=ScriptedLLM(route_payload=json.dumps(CROSS_ROUTE, ensure_ascii=False)),
        store=store,
        trace=journal,
        route_provider="llm",
        limits=RunLimits(12, 8, 60, 0, 12000, 3),
    )
    state = CampusAgentGraph(runtime).run(_state("重修会影响奖学金吗？"))
    assert state["answer_status"] == "refused"
    assert any(event["node_type"] == "retrieval" and event["status"] == "failed" for event in journal.events)
    assert any(
        event["node_type"] == "academic_agent" and event["status"] == "skipped" for event in journal.events
    )
    assert all(event["node_type"] != "aggregate" for event in journal.events)


def test_replay_is_ordered_and_limited_to_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TABLE qa_records (id INTEGER PRIMARY KEY, user_id INTEGER, run_id TEXT)"
        )
        connection.exec_driver_sql("INSERT INTO qa_records (id, user_id, run_id) VALUES (1, 7, 'run-test')")
        connection.exec_driver_sql(
            "CREATE TABLE qa_trace_events (id INTEGER PRIMARY KEY, qa_record_id INTEGER, run_id TEXT, "
            "sequence INTEGER, node_type TEXT, status TEXT, occurred_at DATETIME, elapsed_ms INTEGER, details JSON)"
        )
    monkeypatch.setattr(qa_trace, "SessionLocal", sessionmaker(bind=engine))
    journal = TraceJournal(
        run_id="run-test", qa_record_id=1, on_event=lambda event: qa_trace.persist_event(1, event)
    )
    journal.emit("understand", "started")
    journal.emit("understand", "succeeded", elapsed_ms=4)
    assert [event["sequence"] for event in qa_trace.trace_for_user("run-test", 7) or []] == [1, 2]
    assert qa_trace.trace_for_user("run-test", 8) is None


def test_stream_sends_actual_graph_events_in_sequence(monkeypatch: pytest.MonkeyPatch) -> None:
    store = FakeStore(hits=[make_hit(1, "academic")])
    _wire_retrieval(monkeypatch, store)
    monkeypatch.setattr(qa_service_module, "persist_without_interrupt", lambda *args: None)
    service = QaService(object(), client=ScriptedLLM())  # type: ignore[arg-type]
    monkeypatch.setattr(
        service,
        "_prepare_orchestration",
        lambda **kwargs: {"run_id": "run-stream", "qa_record_id": 1, "risk_level": "low"},
    )

    def runtime_for_stream(**kwargs):  # type: ignore[no-untyped-def]
        runtime = AgentRuntime(
            client=ScriptedLLM(route_payload=json.dumps(SIMPLE_ROUTE, ensure_ascii=False)),
            store=store,
            trace=kwargs["trace"],
            route_provider="llm",
        )
        return runtime, _state("重修怎么报名？")

    monkeypatch.setattr(service, "_build_graph_runtime", runtime_for_stream)
    monkeypatch.setattr(
        service,
        "_persist_orchestration",
        lambda **kwargs: SimpleNamespace(
            answer_status="answered", citations=[], to_dict=lambda: {"run_id": "run-stream"}
        ),
    )
    events = list(service.stream_orchestrate(user_id=1, question="重修怎么报名？"))
    traces = [event.data for event in events if event.event == "trace"]
    assert [item["sequence"] for item in traces] == list(range(1, len(traces) + 1))
    assert traces[-1]["node_type"] == "answer" and traces[-1]["status"] == "succeeded"
    assert any(item["node_type"] == "retrieval" and item["status"] == "succeeded" for item in traces)
    assert events[-1].event == "final" and events[-1].data["run_id"] == "run-stream"


def test_event_persistence_failure_does_not_interrupt_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_persist(*args, **kwargs):  # type: ignore[no-untyped-def]
        raise OSError("数据库暂时不可写")

    monkeypatch.setattr(qa_trace, "persist_event", fail_persist)
    journal = TraceJournal(on_event=lambda event: qa_trace.persist_without_interrupt(1, event))
    journal.emit("answer", "succeeded")
    assert journal.events[0]["status"] == "succeeded"
