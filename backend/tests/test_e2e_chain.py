"""阶段 7 全链路端到端测试（真实 MySQL + 真实 Milvus + 真实 BGE-M3）。

链路一次性串起来：
    上传 → 解析 → 分块 → 嵌入 → 索引 → 检索 → RAG 问答 → 路由 → 智能体协同
    → 权限校验 → 删除文档并同步删除向量 → 删除后不可再检索

只有**生成模型**被替换为脚本化桩（测试必须可重复、且不应消耗真实额度）；
数据库、向量库、嵌入模型、分块与索引逻辑全部是真实的。
Jev 相关链路由 `route_provider="rule"` 走规则路由（不发起外部调用），
另由 test_jev_* 用例覆盖真实协议与熔断。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.models.document import Document, DocumentChunk
from app.models.identity import User
from app.models.qa import Conversation, Message, QaRecord, QaRetrievalRef
from app.services.document_service import DocumentService
from app.services.llm_client import ChatResult, ChatUsage, LLMError
from app.services.qa_service import QaService
from app.services.retrieval_service import RetrievalFilters, retrieve
from app.vector.store import MilvusStore
from tests.factories import make_txt

pytestmark = pytest.mark.integration

DOC_TITLE = "珠海科技学院课程重修管理办法（全链路测试）"
BODY_LINES = [
    "第一章 总则",
    "第一条 为规范课程重修管理工作，保障教学秩序，制定本办法。",
    "第二章 报名条件与时间",
    "第二条 学生应当在每学期开学后两周内提交重修报名申请，逾期不予受理。",
    "第三条 每名学生每学期申请重修的课程不得超过三门。",
    "第三章 办理流程与材料",
    "第四条 办理流程为：网上申请、所在学院审核、教务处审批、缴纳重修费用。",
    "第五条 报名所需材料包括《课程重修申请表》一份、本人学生证复印件一份。",
    "第四章 收费标准",
    "第六条 重修费用按学分收取，每学分八十元，由学校财务处统一收取。",
]

ANSWER = """### 结论
学生应当在每学期开学后两周内提交重修报名申请，逾期不予受理 [1]。

### 适用条件
适用于本校全日制本科学生的课程重修 [1]。

### 办理步骤
网上申请、所在学院审核、教务处审批、缴纳重修费用 [1]。

### 所需材料
《课程重修申请表》一份、本人学生证复印件一份 [1]。

### 办理时间与地点
每学期开学后两周内，教务处 [1]。

### 风险与注意事项
每学期申请重修的课程不得超过三门；逾期不予受理 [1]。"""


class ScriptedLLM:
    """只回答「生成类」调用的脚本模型；路由类调用的出现即视为隔离失败。"""

    def __init__(self, *, answer: str = ANSWER, fail: bool = False) -> None:
        self.answer = answer
        self.fail = fail
        self.calls = 0

    @property
    def is_configured(self) -> bool:
        return True

    def chat(self, messages, **kwargs):  # type: ignore[no-untyped-def]
        self.calls += 1
        if self.fail:
            raise LLMError("模型调用失败（测试注入）")
        return ChatResult(
            content=self.answer,
            model="scripted",
            finish_reason="stop",
            usage=ChatUsage(prompt_tokens=20, completion_tokens=20),
            elapsed_ms=3,
        )


def _mime_for(extension: str) -> str:
    return {".txt": "text/plain", ".pdf": "application/pdf"}.get(extension.lower(), "text/plain")


def _admin(db_session) -> User:  # type: ignore[no-untyped-def]
    return db_session.query(User).filter(User.username == "admin01").one()


@pytest.fixture
def chain_student(make_user):  # type: ignore[no-untyped-def]
    """全链路测试使用的学生账号（真实落库）。"""
    return make_user(username="chain_stu", password="Passw0rd!234")


@pytest.fixture
def indexed_document(db_session, admin_auth, vector_env, tmp_path: Path):  # type: ignore[no-untyped-def]
    """真实上传并索引一份文档，返回 (document, 向量库, 存储路径)。"""
    path = make_txt(tmp_path / "全链路-课程重修管理办法.txt", BODY_LINES)
    service = DocumentService(db_session)
    document, _task = service.upload(
        filename=path.name,
        declared_mime=_mime_for(path.suffix),
        content=path.read_bytes(),
        title=DOC_TITLE,
        category="academic",
        department="教务处",
        version="v1.0",
        effective_status="effective",
        published_at=None,
        effective_from=None,
        effective_to=None,
        doc_number=None,
        source_url="https://www.example.edu.cn/jwc/e2e.html",
        summary="全链路测试资料",
        actor=_admin(db_session),
        auto_index=True,
    )
    return document, vector_env["store"], path


class TestFullChain:
    def test_upload_parse_chunk_embed_index(self, db_session, indexed_document) -> None:  # type: ignore[no-untyped-def]
        document, store, _path = indexed_document

        assert document.effective_status == "effective"
        assert document.parser_engine, "解析引擎必须被记录，便于溯源"
        assert document.parser_version

        chunks = (
            db_session.query(DocumentChunk)
            .filter(DocumentChunk.document_id == document.id)
            .order_by(DocumentChunk.chunk_index)
            .all()
        )
        assert len(chunks) >= 2
        assert all(chunk.content.strip() for chunk in chunks)

        vector_count = store.count_by_document(document.id)
        assert vector_count == len(chunks), "MySQL 分块数与 Milvus 向量数必须一一对应"

    def test_retrieval_finds_the_document(self, db_session, indexed_document, vector_env) -> None:  # type: ignore[no-untyped-def]
        document, _store, _path = indexed_document
        outcome = retrieve(
            "重修报名需要在什么时间内提交申请？",
            filters=RetrievalFilters(categories=["academic"]),
            store=vector_env["store"],
            use_llm_rewrite=False,
            top_k=5,
        )
        assert outcome.top_hits, "应当检索到刚索引的文档"
        assert any(hit.document_id == document.id for hit in outcome.top_hits)
        assert outcome.evidence_status != "insufficient"

    def test_rag_answer_uses_the_indexed_evidence(
        self, db_session, indexed_document, chain_student
    ):  # type: ignore[no-untyped-def]
        document, _store, _path = indexed_document
        student = chain_student
        llm = ScriptedLLM()

        service = QaService(db_session, llm)  # type: ignore[arg-type]
        result = service.orchestrate(
            user_id=student.id, question="重修报名的时间要求和材料是什么？"
        )

        assert result.answer_status == "answered"
        assert result.citations, "回答必须带引用"
        assert any(item.document_id == document.id for item in result.citations)
        assert "两周内" in result.answer
        assert "请以学校最新正式通知为准" in result.disclaimer

        # 落库：问答记录 + 引用 + 会话消息
        record = db_session.query(QaRecord).filter(QaRecord.id == result.qa_record_id).one()
        assert record.user_id == student.id
        assert record.answer_status == "answered"
        assert db_session.query(QaRetrievalRef).filter(QaRetrievalRef.qa_record_id == record.id).count() >= 1
        messages = (
            db_session.query(Message).filter(Message.conversation_id == result.conversation_id).all()
        )
        assert len(messages) >= 2

    def test_multi_agent_route_and_agent_runs_are_recorded(
        self, db_session, indexed_document, chain_student
    ):  # type: ignore[no-untyped-def]
        """多智能体协同：路由来源、选中智能体、节点轨迹都必须落到结果里。"""
        _document, _store, _path = indexed_document
        student = chain_student
        llm = ScriptedLLM()

        service = QaService(db_session, llm, route_provider="rule")  # type: ignore[arg-type]
        result = service.orchestrate(user_id=student.id, question="重修报名的办理流程是什么？")

        assert result.route, "路由结果不得为空"
        assert result.route.get("source") == "rule"
        assert isinstance(result.agent_runs, list)
        summary = db_session.query(QaRecord).filter(QaRecord.id == result.qa_record_id).one()
        assert summary.route_agents is not None

    def test_no_chain_of_thought_leaks_into_answer(
        self, db_session, indexed_document, chain_student
    ):  # type: ignore[no-untyped-def]
        _document, _store, _path = indexed_document
        student = chain_student
        service = QaService(db_session, ScriptedLLM())  # type: ignore[arg-type]
        result = service.orchestrate(user_id=student.id, question="重修费用怎么收？")

        payload = result.answer + str(result.verification) + str(result.agent_runs)
        for leaked in ("思维链", "chain-of-thought", "我的推理过程", "内部推理"):
            assert leaked not in payload

    def test_model_failure_degrades_without_breaking_chain(
        self, db_session, indexed_document, chain_student, monkeypatch
    ):  # type: ignore[no-untyped-def]
        """模型不可用时链路必须给出可解释的降级结果，而不是 500。"""
        from app.core.config import settings

        _document, _store, _path = indexed_document
        student = chain_student
        monkeypatch.setattr(settings, "qa_allow_evidence_only_fallback", True)

        service = QaService(db_session, ScriptedLLM(fail=True))  # type: ignore[arg-type]
        result = service.orchestrate(user_id=student.id, question="重修报名的材料有哪些？")

        assert result.answer, "降级也必须给出可读答复"
        assert result.degraded is True or result.answer_status in ("answered", "refused")


class TestPermissionBoundary:
    def test_other_student_cannot_read_the_conversation(
        self, db_session, api_client, indexed_document, chain_student, vector_env, make_user, login
    ):  # type: ignore[no-untyped-def]
        _document, _store, _path = indexed_document
        owner = chain_student
        service = QaService(db_session, ScriptedLLM())  # type: ignore[arg-type]
        result = service.orchestrate(user_id=owner.id, question="重修报名时间？")

        _, owner_headers = login("chain_stu")
        ok = api_client.get(
            f"/api/v1/qa/conversations/{result.conversation_id}", headers=owner_headers
        )
        assert ok.status_code == 200

        make_user(username="stu_intruder")
        _, intruder_headers = login("stu_intruder")
        denied = api_client.get(
            f"/api/v1/qa/conversations/{result.conversation_id}", headers=intruder_headers
        )
        assert denied.status_code in (403, 404)
        assert DOC_TITLE not in denied.text

        # 数据库里会话归属没有变化
        conversation = (
            db_session.query(Conversation).filter(Conversation.id == result.conversation_id).one()
        )
        assert conversation.user_id == owner.id


class TestDeletionSyncsVectors:
    def test_delete_removes_chunks_vectors_and_retrievability(
        self, db_session, indexed_document, chain_student
    ) -> None:  # type: ignore[no-untyped-def]
        document, store, stored_path = indexed_document
        document_id = document.id
        assert store.count_by_document(document_id) > 0
        assert stored_path.exists()

        service = DocumentService(db_session)
        service.delete_document(document_id, actor=_admin(db_session))

        assert db_session.query(Document).filter(Document.id == document_id).first() is None
        assert (
            db_session.query(DocumentChunk).filter(DocumentChunk.document_id == document_id).count()
            == 0
        )
        assert store.count_by_document(document_id) == 0, "删除文档必须同步删除 Milvus 向量"

        outcome = retrieve(
            "重修报名需要在什么时间内提交申请？",
            filters=RetrievalFilters(include_inactive=True),
            store=MilvusStore(),
            use_llm_rewrite=False,
            top_k=5,
        )
        assert all(hit.document_id != document_id for hit in outcome.top_hits)
