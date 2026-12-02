"""跨库一致性、代理地址和实验参数的无外部依赖回归测试。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from starlette.requests import Request

from app.core import middleware
from app.eval.dataset import DatasetError, validate_case
from app.eval.modes import ModelParams, _ExperimentClient
from app.models.document import EffectiveStatus, IndexStatus
from app.services import retrieval_service
from app.services.document_service import DocumentService
from app.services.indexing_service import IndexingService
from app.vector.store import VectorHit


def _request(peer: str, forwarded: str) -> Request:
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/v1/qa/ask",
            "headers": [(b"x-forwarded-for", forwarded.encode())],
            "client": (peer, 12345),
            "server": ("localhost", 8000),
            "scheme": "http",
        }
    )


@pytest.mark.unit
def test_untrusted_forwarded_header_cannot_spoof_rate_limit_identity(monkeypatch) -> None:
    monkeypatch.setattr(middleware.settings, "trusted_proxy_cidrs", ["127.0.0.1/32"])
    assert middleware._client_ip(_request("203.0.113.7", "198.51.100.1")) == "203.0.113.7"
    assert middleware._client_ip(_request("127.0.0.1", "198.51.100.1")) == "198.51.100.1"
    assert middleware._client_ip(_request("127.0.0.1", "not-an-ip")) == "127.0.0.1"


@pytest.mark.unit
def test_retrieval_rejects_old_or_inactive_vectors(monkeypatch) -> None:
    hits = [VectorHit(chunk_id=i, document_id=i, score=1.0, rank=i) for i in range(1, 5)]
    rows = [
        (
            SimpleNamespace(id=i, document_id=i, version="v1", page_number=2, heading="第一章"),
            SimpleNamespace(
                id=i,
                index_status=IndexStatus.INDEXED if i != 2 else IndexStatus.FAILED,
                effective_status=EffectiveStatus.EFFECTIVE if i != 3 else EffectiveStatus.DRAFT,
                current_version="v1" if i != 4 else "v2",
                title="当前资料",
                department=None,
                category="academic",
                published_at=None,
                source_url=None,
            ),
        )
        for i in range(1, 5)
    ]

    class FakeSession:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def execute(self, _stmt):
            return SimpleNamespace(all=lambda: rows)

    monkeypatch.setattr(retrieval_service, "SessionLocal", FakeSession)
    safe = retrieval_service._filter_current_chunks(hits, include_inactive=False)
    assert [item.chunk_id for item in safe] == [1]
    assert safe[0].title == "当前资料"
    assert safe[0].page_number == 2


@pytest.mark.unit
def test_experiment_client_enforces_same_model_overrides() -> None:
    class Recorder:
        def chat(self, _messages, **kwargs):
            return kwargs

    client = _ExperimentClient(Recorder(), ModelParams(temperature=0.1, max_tokens=512, timeout=17))  # type: ignore[arg-type]
    assert client.chat([], temperature=0.8, max_tokens=10, timeout=99) == {
        "temperature": 0.1,
        "max_tokens": 512,
        "timeout": 17,
    }


@pytest.mark.unit
def test_dataset_rejects_category_as_expected_agent() -> None:
    with pytest.raises(DatasetError, match="expected_agents"):
        validate_case(
            {
                "id": "bad-agent",
                "question": "消防安全怎么处理？",
                "gold_answer": "依据学校规定处理。",
                "expected_agents": ["safety"],
            }
        )


@pytest.mark.unit
def test_metadata_status_change_syncs_vectors_before_commit(monkeypatch) -> None:
    calls: list[str] = []
    document = SimpleNamespace(id=7, effective_status="draft", index_status=IndexStatus.INDEXED)

    class FakeDb:
        def commit(self):
            calls.append("commit")

        def rollback(self):
            calls.append("rollback")

        def refresh(self, _item):
            pass

    service = object.__new__(DocumentService)
    service.db = FakeDb()
    service.documents = SimpleNamespace(update=lambda item, values: item.__dict__.update(values))
    monkeypatch.setattr(service, "get_document", lambda _id: document)
    monkeypatch.setattr(service, "_audit", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(service, "_sync_status_to_vectors", lambda _doc: calls.append("sync"))
    service.update_metadata(
        7,
        values={"effective_status": "effective"},
        version=None,
        changelog=None,
        regenerate_version=False,
        actor=SimpleNamespace(id=1),
    )
    assert calls == ["sync", "commit"]


@pytest.mark.unit
def test_metadata_sync_failure_rolls_back(monkeypatch) -> None:
    calls: list[str] = []
    document = SimpleNamespace(id=7, effective_status="effective", index_status=IndexStatus.INDEXED)
    service = object.__new__(DocumentService)
    service.db = SimpleNamespace(
        commit=lambda: calls.append("commit"),
        rollback=lambda: calls.append("rollback"),
    )
    service.documents = SimpleNamespace(update=lambda item, values: item.__dict__.update(values))
    monkeypatch.setattr(service, "get_document", lambda _id: document)

    def fail(_doc):
        raise RuntimeError("Milvus unavailable")

    monkeypatch.setattr(service, "_sync_status_to_vectors", fail)
    with pytest.raises(RuntimeError, match="Milvus unavailable"):
        service.update_metadata(
            7,
            values={"effective_status": "disabled"},
            version=None,
            changelog=None,
            regenerate_version=False,
            actor=SimpleNamespace(id=1),
        )
    assert calls == ["rollback"]


@pytest.mark.unit
def test_failed_reindex_attempts_vector_cleanup(monkeypatch) -> None:
    calls: list[object] = []
    document = SimpleNamespace(id=7)
    task = SimpleNamespace()
    service = object.__new__(IndexingService)
    service.store = SimpleNamespace(delete_by_document=lambda doc_id: calls.append(doc_id))
    service.documents = SimpleNamespace(update=lambda item, values: item.__dict__.update(values))
    service.db = SimpleNamespace(
        add=lambda _item: None,
        rollback=lambda: calls.append("rollback"),
        commit=lambda: calls.append("commit"),
    )
    monkeypatch.setattr(service, "_update_task", lambda *_args, **_kwargs: None)
    service._mark_failed(document, task, "embedding failed")
    assert calls == ["rollback", 7, "commit"]
    assert document.index_status == IndexStatus.FAILED
