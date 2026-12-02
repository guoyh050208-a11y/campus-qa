"""学生端补充接口测试：公开资料概览与「我的反馈」。

覆盖：
1. `/meta/knowledge` 是公开接口，只统计**已生效**资料，草稿/停用不计入；
2. 分类列表包含系统预设的全部分类（数量为 0 也列出），便于首页导航稳定；
3. `/qa/my/feedback` 只返回本人反馈，且不返回管理员处理备注；
4. 未登录访问 `/qa/my/feedback` 返回 401。
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest

from app.models.document import Document, EffectiveStatus, IndexStatus
from app.models.qa import Feedback, QaRecord

pytestmark = pytest.mark.integration

KNOWLEDGE_URL = "/api/v1/meta/knowledge"
MY_FEEDBACK_URL = "/api/v1/qa/my/feedback"


def _make_document(db_session, **overrides) -> Document:  # type: ignore[no-untyped-def]
    payload = {
        "title": "测试资料",
        "category": "academic",
        "department": "教务处",
        "current_version": "v1.0",
        "effective_status": EffectiveStatus.EFFECTIVE,
        "index_status": IndexStatus.INDEXED,
        "chunk_count": 3,
    }
    payload.update(overrides)
    document = Document(**payload)
    db_session.add(document)
    db_session.commit()
    db_session.refresh(document)
    return document


class TestKnowledgeOverview:
    """公开资料概览。"""

    def test_is_public(self, api_client) -> None:
        assert api_client.get(KNOWLEDGE_URL).status_code == 200

    def test_counts_only_effective_documents(self, api_client, db_session) -> None:
        before = api_client.get(KNOWLEDGE_URL).json()["data"]["documents"]

        _make_document(db_session, title="生效资料", effective_status=EffectiveStatus.EFFECTIVE)
        _make_document(db_session, title="草稿资料", effective_status=EffectiveStatus.DRAFT)
        _make_document(db_session, title="停用资料", effective_status=EffectiveStatus.DISABLED)

        after = api_client.get(KNOWLEDGE_URL).json()["data"]["documents"]
        # 只有生效资料会让计数 +1
        assert after == before + 1

    def test_categories_cover_all_presets(self, api_client) -> None:
        from app.services.document_service import CATEGORY_CHOICES

        data = api_client.get(KNOWLEDGE_URL).json()["data"]
        codes = [item["code"] for item in data["categories"]]
        assert codes == list(CATEGORY_CHOICES)
        for item in data["categories"]:
            assert item["label"]
            assert item["documents"] >= 0

    def test_returns_real_context(self, api_client, db_session) -> None:
        _make_document(db_session, department="学生工作处", category="student_affairs")
        data = api_client.get(KNOWLEDGE_URL).json()["data"]
        assert "学生工作处" in data["departments"]
        assert data["chunks"] >= 0
        assert "updated_at" in data

    def test_does_not_leak_admin_metrics(self, api_client) -> None:
        """学生端概览不包含检索耗时、模型调用等管理端指标。"""
        raw = api_client.get(KNOWLEDGE_URL).text
        for forbidden in ("avg_total_ms", "llm_calls", "p95", "vector_rows"):
            assert forbidden not in raw


class TestMyFeedback:
    """我的反馈。"""

    def _record(self, db_session, user_id: int, question: str) -> QaRecord:  # type: ignore[no-untyped-def]
        record = QaRecord(
            user_id=user_id,
            question=question,
            category="academic",
            risk_level="low",
            answer_status="answered",
            created_at=datetime.now(UTC).replace(tzinfo=None),
        )
        db_session.add(record)
        db_session.commit()
        db_session.refresh(record)
        return record

    def test_requires_login(self, api_client) -> None:
        assert api_client.get(MY_FEEDBACK_URL).status_code == 401

    def test_returns_only_own_feedback(self, api_client, student_auth, db_session) -> None:
        # 取当前登录用户，确保反馈确实挂在 student_auth 对应的账号上
        me = api_client.get("/api/v1/auth/me", headers=student_auth).json()["data"]
        record = self._record(db_session, int(me["id"]), "我的问题：重修怎么报名？")
        db_session.add(
            Feedback(
                qa_record_id=int(record.id),
                user_id=int(me["id"]),
                rating="dislike",
                reason_code="incomplete",
                comment="缺少办理时间",
                handled=False,
            )
        )
        db_session.commit()

        resp = api_client.get(MY_FEEDBACK_URL, headers=student_auth)
        assert resp.status_code == 200
        body = resp.json()["data"]
        assert body["meta"]["total"] >= 1
        assert any(item["qa_record_id"] == int(record.id) for item in body["items"])
        assert all(item["question"] for item in body["items"])

    def test_other_users_feedback_not_visible(self, api_client, student_auth, db_session, make_user) -> None:
        """别人的反馈不能出现在我的列表里。"""
        other = make_user(username=f"other_{uuid.uuid4().hex[:8]}")
        foreign = self._record(db_session, int(other.id), "别人的问题")
        db_session.add(
            Feedback(
                qa_record_id=int(foreign.id),
                user_id=int(other.id),
                rating="dislike",
                reason_code="other",
                comment="他人反馈",
            )
        )
        db_session.commit()

        body = api_client.get(MY_FEEDBACK_URL, headers=student_auth).json()["data"]
        assert all(item["qa_record_id"] != int(foreign.id) for item in body["items"])
        assert "他人反馈" not in api_client.get(MY_FEEDBACK_URL, headers=student_auth).text

    def test_does_not_expose_admin_note(self, api_client, student_auth, db_session) -> None:
        """学生端不返回管理员处理备注（备注只存在于审计日志与内部流程）。"""
        raw = api_client.get(MY_FEEDBACK_URL, headers=student_auth).text
        for forbidden in ("handled_by", "note", "handled_note"):
            assert forbidden not in raw

    def test_pagination_shape(self, api_client, student_auth) -> None:
        body = api_client.get(
            MY_FEEDBACK_URL, params={"page": 1, "page_size": 5}, headers=student_auth
        ).json()["data"]
        assert set(body["meta"]) == {"page", "page_size", "total", "pages"}

    def test_rejects_bad_page_size(self, api_client, student_auth) -> None:
        """超出上限的分页参数必须被拒绝（全局校验器统一返回 400）。"""
        resp = api_client.get(MY_FEEDBACK_URL, params={"page_size": 999}, headers=student_auth)
        assert resp.status_code in (400, 422)
        assert resp.json()["code"] != 0
