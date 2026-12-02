"""问答链路集成测试（真实 MySQL + 真实 Milvus + 真实 BGE-M3 + 真实 DeepSeek 调用）。

覆盖：
- 检索链路：问题理解 → 过滤 → 稠密 + BM25 + RRF → 证据判定；
- 生成链路：基于证据的结构化回答、引用关联、会话与消息落库；
- 证据不足时的拒绝推测；
- 超时/限流/熔断等异常处理；
- 流式输出事件序列，且不包含任何隐藏推理内容。

注意：这些测试会真实调用模型接口，因此标记为 slow，且对断言保持宽松
（只验证结构与约束，不验证具体措辞），避免模型输出波动导致测试不稳定。
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from app.models.identity import User
from app.models.qa import AnswerStatus, Conversation, EvidenceStatus, Message, QaRecord
from app.services.document_service import DocumentService
from app.services.llm_client import CircuitBreaker, LLMTimeoutError
from app.services.qa_service import QaService
from app.services.retrieval_service import RetrievalFilters, build_filter_expr, retrieve
from tests.factories import make_docx, make_pdf, make_txt

pytestmark = [pytest.mark.integration, pytest.mark.slow]


# ---------------------------------------------------------------------------
# 测试语料：三份真实校园资料（与问题域一一对应）
# ---------------------------------------------------------------------------


@pytest.fixture
def seeded_knowledge(db_session, admin_auth, vector_env, tmp_path: Path):  # type: ignore[no-untyped-def]
    """索引三份真实校园资料，构成最小的可问答知识库。"""
    actor: User = db_session.query(User).filter(User.username == "admin01").one()
    service = DocumentService(db_session)
    created: dict[str, int] = {}

    documents = [
        {
            "key": "academic",
            "path": make_pdf(
                tmp_path / "课程重修管理办法.pdf",
                pages=[
                    [
                        "珠海科技学院教务处文件",
                        "第一章 总则",
                        "第一条 为规范课程重修管理工作，保障教学秩序，制定本办法。",
                        "第二条 本办法适用于全日制本科学生必修课程的重修。",
                        "1",
                    ],
                    [
                        "珠海科技学院教务处文件",
                        "第二章 报名条件与时间",
                        "第三条 学生应当在每学期开学后两周内提交重修报名申请，逾期不予受理。",
                        "第四条 报名须填写《课程重修申请表》，经所在学院审核后报教务处审批。",
                        "2",
                    ],
                    [
                        "珠海科技学院教务处文件",
                        "第三章 办理流程与材料",
                        "第五条 办理流程：网上申请、学院审核、教务处审批、缴纳重修费用。",
                        "第六条 所需材料包括课程重修申请表与本人学生证复印件，各一份。",
                        "第七条 重修费用按学分收取，每学分 80 元。",
                        "3",
                    ],
                ],
            ),
            "title": "珠海科技学院课程重修管理办法",
            "category": "academic",
            "department": "教务处",
            "published_at": "2026-09-01",
            "source_url": "https://www.zcst.edu.cn/jwc/notice/12.html",
            "doc_number": "校教字〔2026〕12 号",
        },
        {
            "key": "student_affairs",
            "path": make_docx(
                tmp_path / "国家励志奖学金评定办法.docx",
                blocks=[
                    ("heading", "第一章 总则"),
                    ("para", "为规范国家励志奖学金评定工作，制定本办法。"),
                    ("heading", "第二章 申请条件"),
                    ("para", "申请学生应当为家庭经济困难学生，且上一学年平均学分绩点不低于 3.0。"),
                    ("para", "学生应当无违纪处分记录。"),
                    ("heading", "第三章 申请材料与流程"),
                    ("para", "所需材料包括国家励志奖学金申请表、成绩单与家庭经济困难认定证明。"),
                    ("para", "办理流程为学生本人申请、班级评议、学院初审、学生工作处审核公示。"),
                    ("table", [["材料名称", "份数"], ["申请表", "1"], ["成绩单", "1"]]),
                ],
            ),
            "title": "珠海科技学院国家励志奖学金评定办法",
            "category": "student_affairs",
            "department": "学生工作处",
            "published_at": "2026-08-20",
            "source_url": "https://www.zcst.edu.cn/xsc/notice/8.html",
        },
        {
            "key": "campus_life",
            "path": make_txt(
                tmp_path / "学生宿舍报修与调宿指南.txt",
                [
                    "一、报修流程",
                    "宿舍设施损坏后，学生应当通过后勤服务平台的报修入口提交报修单。",
                    "报修时需填写宿舍楼栋、房间号、故障描述与联系电话。",
                    "后勤保障处一般在 24 小时内响应，紧急故障（如漏水、停电）2 小时内上门。",
                    "二、调宿申请",
                    "申请调换宿舍须填写《学生宿舍调整申请表》，经辅导员与后勤保障处审批。",
                    "三、注意事项",
                    "学生不得擅自更换宿舍门锁或改动宿舍内公共设施。",
                ],
            ),
            "title": "珠海科技学院学生宿舍报修与调宿指南",
            "category": "campus_life",
            "department": "后勤保障处",
            "published_at": "2026-07-15",
            "source_url": "https://www.zcst.edu.cn/hqc/guide/3.html",
        },
    ]

    for item in documents:
        path: Path = item["path"]  # type: ignore[assignment]
        document, _ = service.upload(
            filename=path.name,
            declared_mime=_mime_for(path.suffix),
            content=path.read_bytes(),
            title=str(item["title"]),
            category=str(item["category"]),
            department=str(item["department"]),
            version="v2026.09",
            effective_status="effective",
            published_at=__import__("datetime").date.fromisoformat(str(item["published_at"])),
            effective_from=None,
            effective_to=None,
            doc_number=item.get("doc_number"),  # type: ignore[arg-type]
            source_url=str(item["source_url"]),
            summary="测试语料",
            actor=actor,
            auto_index=True,
        )
        created[str(item["key"])] = document.id

    return {"documents": created, "actor": actor, "store": vector_env["store"]}


def _mime_for(extension: str) -> str:
    return {
        ".pdf": "application/pdf",
        ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".txt": "text/plain",
    }.get(extension.lower(), "application/octet-stream")


# ---------------------------------------------------------------------------
# 检索链路
# ---------------------------------------------------------------------------


class TestRetrievalPipeline:
    """问题理解 + 过滤 + 混合检索 + 证据判定。"""

    def test_returns_expected_document_for_academic_question(
        self, db_session, seeded_knowledge, vector_env
    ) -> None:
        outcome = retrieve("重修报名需要什么材料？", use_llm_rewrite=False, store=vector_env["store"])
        assert outcome.top_hits
        assert outcome.evidence_status in (EvidenceStatus.SUFFICIENT, EvidenceStatus.PARTIAL)
        assert any(hit.document_id == seeded_knowledge["documents"]["academic"] for hit in outcome.top_hits)
        # 引用信息完整
        top = outcome.top_hits[0]
        assert top.title
        assert top.page_number >= 1
        assert "effective" in outcome.filter_expr

    def test_department_filter(self, db_session, seeded_knowledge, vector_env) -> None:
        outcome = retrieve(
            "申请需要什么材料",
            filters=RetrievalFilters(departments=["学生工作处"]),
            use_llm_rewrite=False,
            store=vector_env["store"],
        )
        assert outcome.top_hits
        assert all(hit.department == "学生工作处" for hit in outcome.top_hits)

    def test_category_filter(self, db_session, seeded_knowledge, vector_env) -> None:
        outcome = retrieve(
            "报修流程",
            filters=RetrievalFilters(categories=["campus_life"]),
            use_llm_rewrite=False,
            store=vector_env["store"],
        )
        assert outcome.top_hits
        assert all(hit.category == "campus_life" for hit in outcome.top_hits)

    def test_published_date_filter(self, db_session, seeded_knowledge, vector_env) -> None:
        # 只保留 2026-08-01 之后发布的资料
        outcome = retrieve(
            "申请条件",
            filters=RetrievalFilters(published_from="2026-08-01"),
            use_llm_rewrite=False,
            store=vector_env["store"],
        )
        assert all(hit.published_at >= 20260801 for hit in outcome.top_hits)

    def test_effective_status_filter_excludes_disabled(
        self, db_session, seeded_knowledge, vector_env
    ) -> None:
        document_id = seeded_knowledge["documents"]["campus_life"]
        service = DocumentService(db_session)
        service.set_effective_status(document_id, "disabled", seeded_knowledge["actor"], "测试停用")

        outcome = retrieve("宿舍报修", use_llm_rewrite=False, store=vector_env["store"])
        assert all(hit.document_id != document_id for hit in outcome.top_hits)

        # 显式指定生效状态时可以命中
        included = retrieve(
            "宿舍报修",
            filters=RetrievalFilters(effective_statuses=["disabled"]),
            use_llm_rewrite=False,
            store=vector_env["store"],
        )
        assert any(hit.document_id == document_id for hit in included.top_hits)

    def test_filter_expression_contains_all_conditions(self) -> None:
        expr = build_filter_expr(
            categories=["academic"],
            departments=["教务处", "学生工作处"],
            effective_statuses=["effective"],
            published_from="2026-01-01",
            published_to="2026-12-31",
        )
        assert 'category == "academic"' in expr
        assert "department in " in expr
        assert 'effective_status in ["effective"]' in expr
        assert "published_at >= 20260101" in expr
        assert "published_at <= 20261231" in expr

    def test_invalid_date_rejected(self) -> None:
        from app.core.response import BizError

        with pytest.raises(BizError, match="发布时间格式"):
            build_filter_expr(published_from="2026年1月")

    def test_insufficient_evidence_for_unknown_question(
        self, db_session, seeded_knowledge, vector_env
    ) -> None:
        """语料之外的问题必须判定为证据不足并拒答。

        选用与校园事务完全无关的问题：实测其与语料的最高相似度为 0.33~0.38，
        低于 qa_min_evidence_score（0.40）。
        """
        outcome = retrieve(
            "推荐几款适合写论文的笔记本电脑",
            use_llm_rewrite=False,
            store=vector_env["store"],
        )
        assert outcome.evidence_status == EvidenceStatus.INSUFFICIENT
        assert outcome.evidence_note
        assert "相似度" in outcome.evidence_note

    def test_llm_rewrite_produces_queries(self, db_session, seeded_knowledge, vector_env) -> None:
        """真实调用模型做查询改写，只验证结构与回归安全，不验证具体措辞。"""
        outcome = retrieve("挂科了怎么办", use_llm_rewrite=True, store=vector_env["store"])
        understanding = outcome.understanding
        assert understanding.normalized_query
        assert understanding.rewrite_queries
        # 规范化原问题始终在首位，保证改写失准时仍可召回
        assert understanding.rewrite_queries[0] == understanding.normalized_query


# ---------------------------------------------------------------------------
# 生成链路
# ---------------------------------------------------------------------------


class TestAnswerGeneration:
    """基于证据的结构化回答。"""

    def test_answers_with_structured_sections_and_citations(
        self, db_session, seeded_knowledge, vector_env
    ) -> None:
        service = QaService(db_session)
        prepared = service.prepare(
            user_id=seeded_knowledge["actor"].id,
            question="重修报名需要准备哪些材料，什么时候提交？",
            use_llm_rewrite=False,
        )
        assert prepared.can_generate
        assert prepared.citations

        result = service.answer(prepared, user_id=seeded_knowledge["actor"].id)

        assert result.answer_status == AnswerStatus.ANSWERED
        assert result.degraded is False
        assert result.llm_calls == 1
        assert result.answer

        # 结构化小节齐全
        sections = result.sections
        assert sections.conclusion
        assert sections.conditions
        assert sections.steps
        assert sections.materials
        assert sections.time_place
        assert sections.risks

        # 引用来源包含可追溯信息
        assert result.citations
        first = result.citations[0]
        assert first.title
        assert first.published_text
        assert first.source_url
        assert first.excerpt

        # 回答中出现了引用编号
        assert re.search(r"[\[［]\d+[\]］]", result.answer)

        # 不包含任何隐藏推理痕迹
        assert "推理过程" not in result.answer
        assert "reasoning" not in result.answer.lower()

    def test_refuses_when_evidence_insufficient(self, db_session, seeded_knowledge, vector_env) -> None:
        service = QaService(db_session)
        prepared = service.prepare(
            user_id=seeded_knowledge["actor"].id,
            question="推荐几款适合写论文的笔记本电脑",
            use_llm_rewrite=False,
        )
        assert prepared.answer_status == AnswerStatus.REFUSED
        assert prepared.can_generate is False

        result = service.answer(prepared, user_id=seeded_knowledge["actor"].id)
        assert result.answer_status == AnswerStatus.REFUSED
        assert result.llm_calls == 0, "证据不足时不应调用模型"
        assert "无法确认" in result.sections.conclusion
        assert result.citations == [] or all(not item.cited for item in result.citations)

    def test_high_risk_question_gets_boundary_notice(self, db_session, seeded_knowledge, vector_env) -> None:
        service = QaService(db_session)
        prepared = service.prepare(
            user_id=seeded_knowledge["actor"].id,
            question="我能不能申请到国家励志奖学金",
            use_llm_rewrite=False,
        )
        assert prepared.risk_level == "high"
        assert prepared.risk_notice

        result = service.answer(prepared, user_id=seeded_knowledge["actor"].id)
        assert result.risk_notice
        # 高风险问题不得给出资格结论性表述
        assert "以学校正式答复为准" in result.risk_notice or "不构成学校的正式认定" in result.risk_notice

    def test_conversation_and_messages_persisted(self, db_session, seeded_knowledge, vector_env) -> None:
        actor_id = seeded_knowledge["actor"].id
        service = QaService(db_session)
        prepared = service.prepare(user_id=actor_id, question="宿舍报修怎么提交？", use_llm_rewrite=False)
        result = service.answer(prepared, user_id=actor_id)

        conversation = db_session.get(Conversation, result.conversation_id)
        assert conversation is not None
        assert conversation.title
        assert conversation.message_count == 2

        messages = (
            db_session.query(Message)
            .filter(Message.conversation_id == result.conversation_id)
            .order_by(Message.id)
            .all()
        )
        assert len(messages) == 2
        assert messages[0].role == "user"
        assert messages[1].role == "assistant"
        assert messages[1].structured_content is not None
        assert "conclusion" in messages[1].structured_content

        record = db_session.get(QaRecord, result.qa_record_id)
        assert record is not None
        assert record.answer
        assert record.retrieval_ms >= 0
        assert record.total_ms >= 0

    def test_follow_up_question_reuses_conversation(self, db_session, seeded_knowledge, vector_env) -> None:
        actor_id = seeded_knowledge["actor"].id
        service = QaService(db_session)

        first = service.prepare(user_id=actor_id, question="重修怎么报名？", use_llm_rewrite=False)
        service.answer(first, user_id=actor_id)

        second = service.prepare(
            user_id=actor_id,
            question="那需要什么材料？",
            conversation_id=first.conversation_id,
            use_llm_rewrite=False,
        )
        assert second.conversation_id == first.conversation_id
        # 多轮场景下历史会被带入提示词
        assert second.messages
        assert "重修" in str(second.messages)

        result = service.answer(second, user_id=actor_id)
        assert result.conversation_id == first.conversation_id

    def test_citations_saved_and_linked(self, db_session, seeded_knowledge, vector_env) -> None:
        from app.models.qa import QaRetrievalRef

        actor_id = seeded_knowledge["actor"].id
        service = QaService(db_session)
        prepared = service.prepare(user_id=actor_id, question="重修费用是多少？", use_llm_rewrite=False)
        result = service.answer(prepared, user_id=actor_id)

        refs = (
            db_session.query(QaRetrievalRef).filter(QaRetrievalRef.qa_record_id == result.qa_record_id).all()
        )
        assert refs
        assert all(ref.chunk_id for ref in refs)
        assert all(ref.doc_title for ref in refs)


# ---------------------------------------------------------------------------
# 流式输出
# ---------------------------------------------------------------------------


class TestStreaming:
    """SSE 事件序列。"""

    def test_stream_emits_status_chunk_final(self, db_session, seeded_knowledge, vector_env) -> None:
        actor_id = seeded_knowledge["actor"].id
        service = QaService(db_session)
        prepared = service.prepare(
            user_id=actor_id, question="重修报名的时间和流程是什么？", use_llm_rewrite=False
        )

        events = list(service.stream_answer(prepared, user_id=actor_id))
        names = [item.event for item in events]

        assert names[0] == "status"
        assert "chunk" in names
        assert names[-1] == "final"
        assert "error" not in names

        # 正文增量拼接后与最终答案一致
        streamed = "".join(item.data.get("content", "") for item in events if item.event == "chunk")
        final = events[-1].data
        assert streamed.strip() == final["answer"].strip()

        # 结构化结果完整
        assert final["sections"]["conclusion"]
        assert final["citations"]

        # 过程状态不含思维链
        for item in events:
            if item.event == "status":
                message = str(item.data.get("message", ""))
                assert "思考" not in message
                assert "推理" not in message

    def test_stream_refusal_does_not_call_model(self, db_session, seeded_knowledge, vector_env) -> None:
        actor_id = seeded_knowledge["actor"].id
        service = QaService(db_session)
        prepared = service.prepare(
            user_id=actor_id, question="推荐几款适合写论文的笔记本电脑", use_llm_rewrite=False
        )
        events = list(service.stream_answer(prepared, user_id=actor_id))
        final = events[-1].data
        assert final["answer_status"] == AnswerStatus.REFUSED
        assert final["llm_calls"] == 0
        assert "无法确认" in final["sections"]["conclusion"]

    def test_stream_degrades_on_model_failure(
        self, db_session, seeded_knowledge, vector_env, monkeypatch
    ) -> None:  # type: ignore[no-untyped-def]
        """模型超时且允许降级时，应返回资料原文而不是报错。"""

        def failing_stream(*args, **kwargs):  # type: ignore[no-untyped-def]
            raise LLMTimeoutError("模型调用超时（测试注入）")
            yield  # pragma: no cover

        actor_id = seeded_knowledge["actor"].id
        service = QaService(db_session)
        prepared = service.prepare(user_id=actor_id, question="重修怎么报名", use_llm_rewrite=False)

        monkeypatch.setattr(service.client, "chat_stream", failing_stream)
        monkeypatch.setattr("app.services.qa_service.settings.qa_allow_evidence_only_fallback", True)

        events = list(service.stream_answer(prepared, user_id=actor_id))
        final = events[-1].data
        assert final["answer_status"] == AnswerStatus.FAILED
        assert final["degraded"] is True
        assert "资料原文" in final["answer"]
        assert "模型服务当前不可用" in final["answer"]

    def test_stream_error_when_fallback_disabled(
        self, db_session, seeded_knowledge, vector_env, monkeypatch
    ) -> None:  # type: ignore[no-untyped-def]
        def failing_stream(*args, **kwargs):  # type: ignore[no-untyped-def]
            raise LLMTimeoutError("模型调用超时（测试注入）")
            yield  # pragma: no cover

        actor_id = seeded_knowledge["actor"].id
        service = QaService(db_session)
        prepared = service.prepare(user_id=actor_id, question="重修怎么报名", use_llm_rewrite=False)

        monkeypatch.setattr(service.client, "chat_stream", failing_stream)
        monkeypatch.setattr("app.services.qa_service.settings.qa_allow_evidence_only_fallback", False)

        events = list(service.stream_answer(prepared, user_id=actor_id))
        assert events[-1].event == "error"
        assert "模型服务暂时不可用" in str(events[-1].data["message"])

    def test_circuit_open_blocks_call(self, db_session, seeded_knowledge, vector_env, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        actor_id = seeded_knowledge["actor"].id
        service = QaService(db_session)
        prepared = service.prepare(user_id=actor_id, question="重修怎么报名", use_llm_rewrite=False)

        breaker = CircuitBreaker(fail_threshold=1, cooldown_seconds=60)
        breaker.record_failure()
        service.client.circuit = breaker
        monkeypatch.setattr("app.services.qa_service.settings.qa_allow_evidence_only_fallback", True)

        events = list(service.stream_answer(prepared, user_id=actor_id))
        assert events[-1].data["degraded"] is True


# ---------------------------------------------------------------------------
# 会话管理
# ---------------------------------------------------------------------------


class TestConversationManagement:
    """历史会话查询、重命名与删除。"""

    def _make_conversation(self, db_session, actor_id: int, question: str) -> dict:
        service = QaService(db_session)
        prepared = service.prepare(user_id=actor_id, question=question, use_llm_rewrite=False)
        result = service.answer(prepared, user_id=actor_id)
        return {"conversation_id": result.conversation_id, "qa_record_id": result.qa_record_id}

    def test_list_rename_delete(self, db_session, seeded_knowledge, vector_env) -> None:
        from app.repositories.pagination import PageParams

        actor_id = seeded_knowledge["actor"].id
        first = self._make_conversation(db_session, actor_id, "重修怎么报名？")
        second = self._make_conversation(db_session, actor_id, "宿舍报修流程？")

        service = QaService(db_session)
        page = service.list_conversations(actor_id, PageParams(page=1, page_size=10))
        ids = {item.id for item in page.items}
        assert {first["conversation_id"], second["conversation_id"]} <= ids
        assert page.total >= 2

        # 重命名
        renamed = service.rename_conversation(actor_id, first["conversation_id"], "重修咨询")
        assert renamed.title == "重修咨询"

        # 消息历史可读
        messages = service.list_messages(actor_id, first["conversation_id"])
        assert len(messages) == 2
        assert messages[0]["role"] == "user"
        assert messages[1]["structured_content"] is not None

        # 删除后列表与详情都不可见
        service.delete_conversation(actor_id, first["conversation_id"])
        page_after = service.list_conversations(actor_id, PageParams(page=1, page_size=10))
        assert first["conversation_id"] not in {item.id for item in page_after.items}

        from app.core.response import NotFoundError

        with pytest.raises(NotFoundError):
            service.get_conversation(actor_id, first["conversation_id"])

    def test_cannot_access_other_users_conversation(
        self, db_session, seeded_knowledge, vector_env, make_user
    ) -> None:
        actor_id = seeded_knowledge["actor"].id
        created = self._make_conversation(db_session, actor_id, "重修怎么报名？")

        other = make_user(username="otheruser01", password="Passw0rd!234")
        service = QaService(db_session)

        from app.core.response import NotFoundError

        with pytest.raises(NotFoundError):
            service.get_conversation(other.id, created["conversation_id"])
        with pytest.raises(NotFoundError):
            service.list_messages(other.id, created["conversation_id"])

    def test_feedback_recorded(self, db_session, seeded_knowledge, vector_env) -> None:
        actor_id = seeded_knowledge["actor"].id
        created = self._make_conversation(db_session, actor_id, "重修怎么报名？")
        service = QaService(db_session)

        service.record_feedback(actor_id, created["qa_record_id"], "dislike", "incomplete", "缺少时间要求")
        from app.repositories.conversation_repo import FeedbackRepository

        feedback = FeedbackRepository(db_session).get_by_record_and_user(created["qa_record_id"], actor_id)
        assert feedback is not None
        assert feedback.rating == "dislike"
        assert feedback.reason_code == "incomplete"

        # 再次提交应覆盖而不是新增
        service.record_feedback(actor_id, created["qa_record_id"], "like", None, None)
        feedback = FeedbackRepository(db_session).get_by_record_and_user(created["qa_record_id"], actor_id)
        assert feedback is not None
        assert feedback.rating == "like"
