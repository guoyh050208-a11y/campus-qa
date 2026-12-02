"""管理端控制台接口测试：问答记录、反馈、审计日志、系统参数与运行统计。

覆盖重点：
1. **权限**：学生与匿名一律拒绝；助管只能访问其权限点允许的接口；
2. **真实分页**：返回真实 meta.total，第二页内容不同；
3. **真实数据**：统计与目录接口的数字来自数据表，不是固定值；
4. **安全**：系统参数接口不返回任何密钥内容，问答记录不返回模型隐藏推理；
5. **状态操作**：标记反馈已处理会真正落库并写入审计日志。
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest

from app.models.qa import AuditAction, AuditLog, Feedback, QaRecord

pytestmark = pytest.mark.integration

QA_URL = "/api/v1/admin/qa-records"
FEEDBACK_URL = "/api/v1/admin/feedback"
AUDIT_URL = "/api/v1/admin/audit-logs"
CONFIG_URL = "/api/v1/admin/system/config"
STATS_URL = "/api/v1/admin/stats/overview"
CATALOG_URL = "/api/v1/admin/catalog"


def _make_record(db_session, user_id: int | None, **overrides) -> QaRecord:  # type: ignore[no-untyped-def]
    payload = {
        "user_id": user_id,
        "question": "转专业需要满足哪些条件？",
        "normalized_question": "转专业 条件",
        "category": "academic",
        "risk_level": "low",
        "is_cross_domain": False,
        "route_agents": ["academic"],
        "agent_steps": 3,
        "route_decision": {"source": "llm", "agents": ["academic"]},
        "agent_runs": [
            {"node": "retrieve", "label": "检索", "status": "succeeded", "elapsed_ms": 120, "llm_calls": 0}
        ],
        "answer": "依据《本科学生转专业实施办法》……",
        "answer_status": "answered",
        "evidence_status": "sufficient",
        "verify_passed": True,
        "verify_notes": [],
        "retrieval_ms": 120,
        "generation_ms": 800,
        "total_ms": 950,
        "llm_calls": 2,
        "model_name": "deepseek-flash",
        "created_at": datetime.now(UTC).replace(tzinfo=None),
    }
    payload.update(overrides)
    record = QaRecord(**payload)
    db_session.add(record)
    db_session.commit()
    db_session.refresh(record)
    return record


class TestPermissions:
    """权限边界。"""

    @pytest.mark.parametrize("url", [QA_URL, FEEDBACK_URL, AUDIT_URL, CONFIG_URL, STATS_URL, CATALOG_URL])
    def test_student_rejected(self, api_client, student_auth, url: str) -> None:
        assert api_client.get(url, headers=student_auth).status_code == 403

    @pytest.mark.parametrize("url", [QA_URL, FEEDBACK_URL, AUDIT_URL, CONFIG_URL, STATS_URL, CATALOG_URL])
    def test_anonymous_rejected(self, api_client, url: str) -> None:
        assert api_client.get(url).status_code == 401

    def test_assistant_can_read_but_not_manage_users(self, api_client, assistant_auth) -> None:
        # 助管有 qa:read_all / feedback:read / stats:read / audit:read，但没有 config:read
        assert api_client.get(QA_URL, headers=assistant_auth).status_code == 200
        assert api_client.get(FEEDBACK_URL, headers=assistant_auth).status_code == 200
        assert api_client.get(STATS_URL, headers=assistant_auth).status_code == 200
        assert api_client.get(AUDIT_URL, headers=assistant_auth).status_code == 200
        assert api_client.get(CONFIG_URL, headers=assistant_auth).status_code == 403


class TestQaRecords:
    """问答记录。"""

    def test_pagination_returns_real_meta(self, api_client, admin_auth, db_session, make_user) -> None:
        user = make_user(username=f"qa_{uuid.uuid4().hex[:10]}")
        for index in range(5):
            _make_record(db_session, int(user.id), question=f"第 {index} 个问题：重修怎么办理？")

        resp = api_client.get(QA_URL, params={"page": 1, "page_size": 2}, headers=admin_auth)
        assert resp.status_code == 200
        body = resp.json()["data"]
        assert len(body["items"]) == 2
        assert body["meta"]["total"] >= 5
        assert body["meta"]["pages"] >= 3

        page2 = api_client.get(QA_URL, params={"page": 2, "page_size": 2}, headers=admin_auth)
        ids_page1 = {item["id"] for item in body["items"]}
        ids_page2 = {item["id"] for item in page2.json()["data"]["items"]}
        assert not (ids_page1 & ids_page2)

    def test_keyword_and_category_filter(self, api_client, admin_auth, db_session, make_user) -> None:
        user = make_user(username=f"qa_{uuid.uuid4().hex[:10]}")
        _make_record(db_session, int(user.id), question="宿舍空调坏了怎么报修？", category="campus_life")
        _make_record(
            db_session, int(user.id), question="国家奖学金什么时候评定？", category="student_affairs"
        )

        resp = api_client.get(
            QA_URL,
            params={"keyword": "报修", "category": "campus_life"},
            headers=admin_auth,
        )
        items = resp.json()["data"]["items"]
        assert items
        assert all(item["category"] == "campus_life" for item in items)
        assert all("报修" in item["question"] for item in items)

    def test_answer_status_filter(self, api_client, admin_auth, db_session, make_user) -> None:
        user = make_user(username=f"qa_{uuid.uuid4().hex[:10]}")
        _make_record(db_session, int(user.id), answer_status="refused", evidence_status="insufficient")
        resp = api_client.get(QA_URL, params={"answer_status": "refused"}, headers=admin_auth)
        items = resp.json()["data"]["items"]
        assert items
        assert all(item["answer_status"] == "refused" for item in items)

    def test_invalid_filter_value_rejected(self, api_client, admin_auth) -> None:
        assert (
            api_client.get(QA_URL, params={"category": "not-a-category"}, headers=admin_auth).status_code
            == 400
        )
        assert api_client.get(QA_URL, params={"risk_level": "urgent"}, headers=admin_auth).status_code == 400

    def test_detail_contains_refs_and_runs_but_no_chain_of_thought(
        self, api_client, admin_auth, db_session, make_user
    ) -> None:
        user = make_user(username=f"qa_{uuid.uuid4().hex[:10]}")
        record = _make_record(db_session, int(user.id))

        resp = api_client.get(f"{QA_URL}/{record.id}", headers=admin_auth)
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["answer"]
        assert data["runs"] and data["runs"][0]["node"] == "retrieve"
        assert data["route_decision"]["source"] == "llm"
        # 不返回任何隐藏推理字段
        raw = resp.text
        for forbidden in ("reasoning_content", "chain_of_thought", "思维链"):
            assert forbidden not in raw

    def test_detail_404_for_unknown_record(self, api_client, admin_auth) -> None:
        assert api_client.get(f"{QA_URL}/99999999", headers=admin_auth).status_code == 404

    def test_user_label_resolved(self, api_client, admin_auth, db_session, make_user) -> None:
        user = make_user(username=f"qa_{uuid.uuid4().hex[:10]}")
        record = _make_record(db_session, int(user.id))
        data = api_client.get(f"{QA_URL}/{record.id}", headers=admin_auth).json()["data"]
        assert data["user_label"]  # 姓名或用户名，不能为空


class TestFeedback:
    """用户反馈。"""

    def _make_feedback(self, db_session, record: QaRecord, **overrides) -> Feedback:  # type: ignore[no-untyped-def]
        payload = {
            "qa_record_id": int(record.id),
            "user_id": record.user_id,
            "rating": "dislike",
            "reason_code": "incomplete",
            "comment": "缺少办理时间",
            "handled": False,
        }
        payload.update(overrides)
        item = Feedback(**payload)
        db_session.add(item)
        db_session.commit()
        db_session.refresh(item)
        return item

    def test_list_includes_question_snapshot(self, api_client, admin_auth, db_session, make_user) -> None:
        user = make_user(username=f"qa_{uuid.uuid4().hex[:10]}")
        record = _make_record(db_session, int(user.id), question="勤工助学怎么申请？")
        self._make_feedback(db_session, record)

        resp = api_client.get(FEEDBACK_URL, params={"rating": "dislike"}, headers=admin_auth)
        items = resp.json()["data"]["items"]
        assert items
        assert any(item["question"] == "勤工助学怎么申请？" for item in items)

    def test_summary_is_computed_from_table(self, api_client, admin_auth, db_session, make_user) -> None:
        user = make_user(username=f"qa_{uuid.uuid4().hex[:10]}")
        record = _make_record(db_session, int(user.id))
        self._make_feedback(db_session, record, rating="like", reason_code=None, comment=None)

        data = api_client.get(f"{FEEDBACK_URL}/summary", headers=admin_auth).json()["data"]
        assert data["total"] >= 1
        assert data["like"] + data["dislike"] == data["total"]
        assert data["unhandled"] == data["total"] - data["handled"]

    def test_handle_marks_handled_and_writes_audit(
        self, api_client, admin_auth, db_session, make_user
    ) -> None:
        user = make_user(username=f"qa_{uuid.uuid4().hex[:10]}")
        record = _make_record(db_session, int(user.id))
        feedback = self._make_feedback(db_session, record)

        resp = api_client.patch(
            f"{FEEDBACK_URL}/{feedback.id}",
            json={"handled": True, "note": "已补充材料清单"},
            headers=admin_auth,
        )
        assert resp.status_code == 200
        assert resp.json()["data"]["handled"] is True

        db_session.expire_all()
        stored = db_session.get(Feedback, feedback.id)
        assert stored is not None and stored.handled is True
        assert stored.handled_at is not None

        # 审计日志留痕
        log = (
            db_session.query(AuditLog)
            .filter(AuditLog.action == AuditAction.FEEDBACK_HANDLED)
            .filter(AuditLog.target_id == str(feedback.id))
            .one_or_none()
        )
        assert log is not None
        assert log.detail["note"] == "已补充材料清单"

    def test_invalid_rating_filter_rejected(self, api_client, admin_auth) -> None:
        assert api_client.get(FEEDBACK_URL, params={"rating": "angry"}, headers=admin_auth).status_code == 400

    def test_handle_unknown_feedback_404(self, api_client, admin_auth) -> None:
        resp = api_client.patch(f"{FEEDBACK_URL}/99999999", json={"handled": True}, headers=admin_auth)
        assert resp.status_code == 404


class TestAuditLogs:
    """审计日志。"""

    def test_actions_endpoint_lists_real_actions(self, api_client, admin_auth) -> None:
        data = api_client.get(f"{AUDIT_URL}/actions", headers=admin_auth).json()["data"]
        assert isinstance(data, list)

    def test_pagination_and_action_filter(self, api_client, admin_auth, db_session) -> None:
        db_session.add(
            AuditLog(
                actor_username="tester",
                action=AuditAction.DOCUMENT_UPLOADED,
                target_type="document",
                target_id="1",
                detail={"title": "测试文档"},
                result="success",
                created_at=datetime.now(UTC).replace(tzinfo=None),
            )
        )
        db_session.commit()

        resp = api_client.get(
            AUDIT_URL,
            params={"action": AuditAction.DOCUMENT_UPLOADED, "page": 1, "page_size": 5},
            headers=admin_auth,
        )
        assert resp.status_code == 200
        body = resp.json()["data"]
        assert body["items"]
        assert all(item["action"] == AuditAction.DOCUMENT_UPLOADED for item in body["items"])
        assert body["meta"]["total"] >= 1

    def test_invalid_result_filter_rejected(self, api_client, admin_auth) -> None:
        assert api_client.get(AUDIT_URL, params={"result": "maybe"}, headers=admin_auth).status_code == 400


class TestSystemConfig:
    """系统参数。"""

    def test_returns_groups_and_component_status(self, api_client, admin_auth) -> None:
        data = api_client.get(CONFIG_URL, headers=admin_auth).json()["data"]
        groups = {item["group"] for item in data["groups"]}
        assert {"model", "retrieval", "agent", "privacy", "parsing", "security"} <= groups
        assert data["components"], "应包含依赖组件健康状态"
        assert data["app_version"]

    def test_never_leaks_secret_values(self, api_client, admin_auth) -> None:
        resp = api_client.get(CONFIG_URL, headers=admin_auth)
        raw = resp.text
        secrets = resp.json()["data"]["secrets"]
        assert {item["key"] for item in secrets} == {"LLM_API_KEY", "JEV_API_KEY"}
        assert all(isinstance(item["configured"], bool) for item in secrets)
        # 响应中不得出现密钥字段本身
        assert "api_key" not in raw.lower().replace("llm_api_key", "").replace("jev_api_key", "")

    def test_secret_values_not_present_for_configured_key(self, api_client, admin_auth, monkeypatch) -> None:
        from app.core.config import settings

        monkeypatch.setattr(settings, "llm_api_key", "sk-super-secret-value")
        resp = api_client.get(CONFIG_URL, headers=admin_auth)
        assert "sk-super-secret-value" not in resp.text
        entry = next(item for item in resp.json()["data"]["secrets"] if item["key"] == "LLM_API_KEY")
        assert entry["configured"] is True


class TestStatsOverview:
    """运行统计。"""

    def test_numbers_come_from_tables(self, api_client, admin_auth, db_session, make_user) -> None:
        user = make_user(username=f"qa_{uuid.uuid4().hex[:10]}")
        _make_record(db_session, int(user.id), total_ms=1234, llm_calls=2, retrieval_ms=234)

        data = api_client.get(STATS_URL, headers=admin_auth).json()["data"]
        assert data["qa"]["total"] >= 1
        assert data["qa"]["avg_total_ms"] > 0
        assert data["knowledge"]["documents"] >= 0
        assert data["conversations"]["total"] >= 0
        # 分布列表的结构与真实取值
        assert all({"code", "count"} <= set(item) for item in data["answer_statuses"])
        assert isinstance(data["agents"], list)

    def test_qa_counts_add_up(self, api_client, admin_auth, db_session, make_user) -> None:
        user = make_user(username=f"qa_{uuid.uuid4().hex[:10]}")
        _make_record(db_session, int(user.id), answer_status="answered")
        _make_record(db_session, int(user.id), answer_status="refused")

        qa = api_client.get(STATS_URL, headers=admin_auth).json()["data"]["qa"]
        assert qa["answered"] + qa["refused"] + qa["failed"] == qa["total"]

    def test_verification_counts_cover_all_records(self, api_client, admin_auth) -> None:
        data = api_client.get(STATS_URL, headers=admin_auth).json()["data"]
        verification = data["verification"]
        assert (
            verification["passed"] + verification["failed"] + verification["unchecked"] == data["qa"]["total"]
        )


class TestCatalog:
    """分类与部门目录。"""

    def test_categories_have_labels_and_real_counts(self, api_client, admin_auth) -> None:
        data = api_client.get(CATALOG_URL, headers=admin_auth).json()["data"]
        assert data["categories"], "分类目录不能为空（应包含系统预设的全部分类）"
        codes = {item["code"] for item in data["categories"]}
        assert {"academic", "student_affairs", "campus_life", "notice", "safety", "common"} <= codes
        for item in data["categories"]:
            assert item["label"], f"{item['code']} 缺少中文标签"
            assert item["total"] == item["active"] + item["inactive"]

    def test_departments_are_real_distribution(self, api_client, admin_auth) -> None:
        data = api_client.get(CATALOG_URL, headers=admin_auth).json()["data"]
        assert isinstance(data["departments"], list)
        for item in data["departments"]:
            assert item["total"] > 0, "部门目录只列出真实存在的归口部门"
            assert item["total"] == item["active"] + item["inactive"]

    def test_status_dictionaries_are_real(self, api_client, admin_auth) -> None:
        data = api_client.get(CATALOG_URL, headers=admin_auth).json()["data"]
        codes = {item["code"] for item in data["effective_statuses"]}
        assert codes <= {"draft", "effective", "superseded", "expired", "disabled"}
        index_codes = {item["code"] for item in data["index_statuses"]}
        assert index_codes <= {"pending", "parsing", "chunking", "embedding", "indexed", "failed"}
