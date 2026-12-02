"""Real MySQL/Milvus coverage for staged policy replacement."""

from __future__ import annotations

from contextlib import contextmanager

import pytest

from app.core.response import BizError, ConflictError
from app.models.document import Document, EffectiveStatus, IndexStatus
from app.models.identity import User
from app.services import retrieval_service
from app.services.document_service import DocumentService
from app.services.retrieval_service import RetrievalFilters, retrieve
from tests.factories import make_txt

pytestmark = pytest.mark.integration


def _admin(db_session) -> User:  # type: ignore[no-untyped-def]
    return db_session.query(User).filter(User.username == "admin01").one()


def _active_policy(db_session, tmp_path):  # type: ignore[no-untyped-def]
    old_file = make_txt(
        tmp_path / "old-policy.txt",
        ["第一条 校园电动车应在指定区域停放，不得堵塞消防通道。"],
    )
    document, result = DocumentService(db_session).upload(
        filename=old_file.name,
        declared_mime="text/plain",
        content=old_file.read_bytes(),
        title="校园交通政策",
        category="safety",
        department="保卫处",
        version="v1",
        effective_status=EffectiveStatus.EFFECTIVE,
        published_at=None,
        effective_from=None,
        effective_to=None,
        doc_number=None,
        source_url=None,
        summary=None,
        actor=_admin(db_session),
    )
    assert result is not None
    return document


def test_revision_is_staged_then_published_without_losing_old_policy(
    db_session, admin_auth, vector_env, tmp_path, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    # 测试事务在真实 MySQL 中尚未提交，检索一致性闸门须复用同一会话。
    @contextmanager
    def test_session():
        yield db_session

    monkeypatch.setattr(retrieval_service, "SessionLocal", test_session)
    old = _active_policy(db_session, tmp_path)
    new_file = make_txt(
        tmp_path / "new-policy.txt",
        ["第一条 校园电动车须在指定区域停放，自行车须在划线车位停放。"],
    )
    service = DocumentService(db_session)
    candidate, result = service.upload_revision(
        old.id,
        filename=new_file.name,
        declared_mime="text/plain",
        content=new_file.read_bytes(),
        version="v2",
        changelog="增加自行车停放条款",
        published_at=None,
        actor=_admin(db_session),
    )
    assert result is not None and result.vector_count > 0
    assert candidate.supersedes_document_id == old.id
    assert candidate.effective_status == EffectiveStatus.DRAFT
    assert old.effective_status == EffectiveStatus.EFFECTIVE

    before = retrieve(
        "校园电动车自行车在哪里停放",
        filters=RetrievalFilters(categories=["safety"]),
        use_llm_rewrite=False,
        store=vector_env["store"],
    )
    assert any(hit.document_id == old.id for hit in before.top_hits)
    assert all(hit.document_id != candidate.id for hit in before.top_hits)

    with pytest.raises(ConflictError, match="发布新版"):
        service.set_effective_status(candidate.id, EffectiveStatus.EFFECTIVE, _admin(db_session))

    published, old_id, warning = service.publish_revision(candidate.id, _admin(db_session))
    assert warning is None
    assert old_id == old.id
    assert published.effective_status == EffectiveStatus.EFFECTIVE
    assert db_session.get(Document, old.id).effective_status == EffectiveStatus.SUPERSEDED

    after = retrieve(
        "校园电动车自行车在哪里停放",
        filters=RetrievalFilters(categories=["safety"]),
        use_llm_rewrite=False,
        store=vector_env["store"],
    )
    assert any(hit.document_id == candidate.id for hit in after.top_hits)
    assert all(hit.document_id != old.id for hit in after.top_hits)


def test_failed_revision_keeps_old_effective(db_session, admin_auth, vector_env, tmp_path) -> None:  # type: ignore[no-untyped-def]
    old = _active_policy(db_session, tmp_path)
    empty_file = make_txt(tmp_path / "empty-policy.txt", ["  "])
    service = DocumentService(db_session)
    with pytest.raises(BizError):
        service.upload_revision(
            old.id,
            filename=empty_file.name,
            declared_mime="text/plain",
            content=empty_file.read_bytes(),
            version="v2",
            changelog="测试无效新版",
            published_at=None,
            actor=_admin(db_session),
        )
    old = db_session.get(Document, old.id)
    assert old.effective_status == EffectiveStatus.EFFECTIVE
    assert old.index_status == IndexStatus.INDEXED


def test_publish_vector_failure_does_not_switch_database_status(
    db_session, admin_auth, vector_env, tmp_path, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    old = _active_policy(db_session, tmp_path)
    new_file = make_txt(tmp_path / "revised-policy.txt", ["第一条 自行车统一停放在划线区域。"])
    service = DocumentService(db_session)
    candidate, result = service.upload_revision(
        old.id,
        filename=new_file.name,
        declared_mime="text/plain",
        content=new_file.read_bytes(),
        version="v2",
        changelog="调整停车区域",
        published_at=None,
        actor=_admin(db_session),
    )
    assert result is not None

    # Service 在失败时调用 rollback；用 SAVEPOINT 保住测试夹具的外层隔离事务。
    savepoint = db_session.begin_nested()
    monkeypatch.setattr(db_session, "rollback", savepoint.rollback)

    def unavailable(_document):
        raise RuntimeError("Milvus unavailable")

    monkeypatch.setattr(service, "_sync_status_to_vectors", unavailable)
    with pytest.raises(RuntimeError, match="Milvus unavailable"):
        service.publish_revision(candidate.id, _admin(db_session))
    db_session.refresh(old)
    db_session.refresh(candidate)
    assert old.effective_status == EffectiveStatus.EFFECTIVE
    assert candidate.effective_status == EffectiveStatus.DRAFT


def test_admin_http_revision_workflow(api_client, admin_auth, vector_env, tmp_path) -> None:  # type: ignore[no-untyped-def]
    old_file = make_txt(
        tmp_path / "policy-original.txt",
        ["第一条 校园自行车应停放在指定区域。"],
    )
    response = api_client.post(
        "/api/v1/admin/documents/upload",
        headers=admin_auth,
        files={"file": (old_file.name, old_file.read_bytes(), "text/plain")},
        data={"title": "自行车停放规定", "category": "safety", "effective_status": "draft"},
    )
    assert response.status_code == 200, response.text
    old_id = response.json()["data"]["document"]["id"]
    response = api_client.patch(
        f"/api/v1/admin/documents/{old_id}/status",
        headers=admin_auth,
        json={"effective_status": "effective", "reason": "已核验原版"},
    )
    assert response.status_code == 200, response.text

    new_file = make_txt(
        tmp_path / "policy-new.txt",
        ["第一条 校园自行车必须停放在划线车位内。"],
    )
    response = api_client.post(
        f"/api/v1/admin/documents/{old_id}/revisions/upload",
        headers=admin_auth,
        files={"file": (new_file.name, new_file.read_bytes(), "text/plain")},
        data={"version": "v2", "changelog": "明确划线车位要求"},
    )
    assert response.status_code == 200, response.text
    candidate_id = response.json()["data"]["document"]["id"]
    assert response.json()["data"]["document"]["effective_status"] == "draft"
    response = api_client.post(
        f"/api/v1/admin/documents/{candidate_id}/publish",
        headers=admin_auth,
        json={"reason": "已核验新版"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["data"]["superseded_document_id"] == old_id
    assert response.json()["data"]["document"]["effective_status"] == "effective"
    response = api_client.get(f"/api/v1/admin/documents/{old_id}", headers=admin_auth)
    assert response.status_code == 200, response.text
    assert response.json()["data"]["effective_status"] == "superseded"
