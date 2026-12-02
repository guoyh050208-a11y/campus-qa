"""多智能体协同的端到端集成测试（真实 MySQL + 真实 Milvus + 真实 BGE-M3 + 真实 DeepSeek）。

覆盖阶段 5 的核心验收点：

- 单领域问题走快速路径：检索 → 生成 → 核验，不启动多智能体协同；
- 跨领域问题走协同路径：主控拆分 → 多领域智能体 → 结果整合 → 核验；
- 证据不足时不调用模型，直接返回固定答复；
- 路由失败（模型返回非法结构）时退回规则路由并标注兜底；
- 每个节点的状态、耗时、检索文档与核验结论都被记录，且**不含任何思维链**；
- 原有 RAG 接口与历史会话功能不被破坏（`prepare` / `answer` 仍可用，
  `qa_records` 旧字段语义不变，会话消息可回读协同轨迹）。

注意：这些用例会真实调用模型接口，因此标记为 slow；断言只验证结构与约束，
不验证具体措辞，避免模型输出波动导致测试不稳定。
"""

from __future__ import annotations

import json

import pytest

from app.agents.domain_agents import AGENT_ACADEMIC, AGENT_LABELS, AGENT_PROFILES
from app.agents.router import RouteFailedError, parse_route_payload
from app.models.identity import User
from app.models.qa import AnswerStatus, EvidenceStatus, Message, QaRecord
from app.services.document_service import DocumentService
from app.services.qa_service import QaService
from tests.factories import make_docx, make_pdf, make_txt

pytestmark = [pytest.mark.integration, pytest.mark.slow]


# ---------------------------------------------------------------------------
# 语料：三个互斥分类，内容可区分
# ---------------------------------------------------------------------------


@pytest.fixture
def agent_corpus(db_session, admin_auth, vector_env, tmp_path):  # type: ignore[no-untyped-def]
    actor: User = db_session.query(User).filter(User.username == "admin01").one()
    service = DocumentService(db_session)
    created: dict[str, int] = {}

    documents = [
        {
            "key": "academic",
            "path": make_pdf(
                tmp_path / "课程重修与成绩复核办法.pdf",
                pages=[
                    [
                        "珠海科技学院教务处文件",
                        "第二章 重修报名",
                        "第三条 学生应当在每学期开学后两周内提交重修报名申请，逾期不予受理。",
                        "第四条 所需材料包括《课程重修申请表》一份与本人学生证复印件一份。",
                        "1",
                    ],
                    [
                        "珠海科技学院教务处文件",
                        "第三章 成绩复核",
                        "第五条 对成绩有异议的学生，应当在成绩公布后五个工作日内向开课学院提出复核申请。",
                        "2",
                    ],
                ],
            ),
            "title": "珠海科技学院课程重修与成绩复核办法",
            "category": "academic",
            "department": "教务处",
            "published_at": "2026-09-01",
            "source_url": "https://www.example.edu.cn/jwc/1.html",
        },
        {
            "key": "student_affairs",
            "path": make_docx(
                tmp_path / "国家励志奖学金评定办法.docx",
                blocks=[
                    ("heading", "第二章 申请条件"),
                    ("para", "申请国家励志奖学金的学生应当为家庭经济困难学生，且上一学年无违纪处分记录。"),
                    ("heading", "第三章 申请材料与流程"),
                    ("para", "所需材料包括国家励志奖学金申请表、成绩单与家庭经济困难认定证明。"),
                    ("para", "办理流程为学生本人申请、班级评议、学院初审、学生工作处审核公示。"),
                ],
            ),
            "title": "珠海科技学院国家励志奖学金评定办法",
            "category": "student_affairs",
            "department": "学生工作处",
            "published_at": "2026-08-20",
            "source_url": "https://www.example.edu.cn/xsc/1.html",
        },
        {
            "key": "campus_life",
            "path": make_txt(
                tmp_path / "学生宿舍报修与调宿指南.txt",
                [
                    "一、报修流程",
                    "宿舍设施损坏后，学生应当通过后勤服务平台的报修入口提交报修单。",
                    "报修时需填写宿舍楼栋、房间号、故障描述与联系电话。",
                    "后勤保障处一般在 24 小时内响应。",
                    "二、调宿申请",
                    "申请调换宿舍须填写《学生宿舍调整申请表》，经辅导员与后勤保障处审批。",
                ],
            ),
            "title": "珠海科技学院学生宿舍报修与调宿指南",
            "category": "campus_life",
            "department": "后勤保障处",
            "published_at": "2026-07-15",
            "source_url": "https://www.example.edu.cn/hqc/1.html",
        },
    ]

    for item in documents:
        path = item["path"]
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
            doc_number=None,
            source_url=str(item["source_url"]),
            summary="阶段 5 集成测试语料",
            actor=actor,
            auto_index=True,
        )
        created[str(item["key"])] = document.id

    return {"documents": created, "actor": actor}


def _mime_for(extension: str) -> str:
    return {
        ".pdf": "application/pdf",
        ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".txt": "text/plain",
    }.get(extension.lower(), "application/octet-stream")


# 单领域问题（每个问题只应启动一个专业智能体）
SINGLE_DOMAIN_QUESTIONS = [
    ("重修报名需要准备哪些材料，什么时候提交？", AGENT_ACADEMIC),
    ("国家励志奖学金的申请条件和所需材料是什么？", "student_affairs"),
    ("宿舍设施损坏怎么报修，多久能上门处理？", "campus_life"),
]

# 语料之外的问题（用于验证拒答路径）。
# 注意：这里的断言不假设该问题「一定」被判为证据不足——
# 最高相似度受语料规模影响（同一问题在不同语料下可能跨越阈值），
# 因此用例先用检索层独立确认前提，前提不成立时报 skip 而不是失败。
OUT_OF_CORPUS_QUESTION = "推荐几款适合写论文的笔记本电脑"


def _require_insufficient_evidence(question: str) -> None:
    """确认语料确实不覆盖该问题；否则跳过用例并说明原因。

    关键：编排链路会先做**模型改写**，改写后的检索式可能比原问题更容易命中语料
    （实测：「推荐几款适合写论文的笔记本电脑」被改写成含「毕业论文」的检索式后，
    会命中《毕业论文（设计）管理规定》，于是前置条件通过、被测行为却被改写改变，
    表现为同一个用例时通时不通）。因此前置条件必须使用与编排链路**一致的检索输入**：
    先做一次问题理解（含改写），再用改写结果检索。

    注意：智能体的分类白名单是「全库检索」的子集，所以「全库不足 ⇒ 该智能体不足」
    这一推理仍然成立，前置条件不会因此被削弱。
    """
    from app.services.query_understanding import understand_question
    from app.services.retrieval_service import retrieve

    understanding = understand_question(question)
    outcome = retrieve(question, understanding=understanding, use_llm_rewrite=False)
    if outcome.evidence_status != EvidenceStatus.INSUFFICIENT:
        top = max(
            (item.dense_similarity or 0.0 for item in outcome.top_hits),
            default=0.0,
        )
        pytest.skip(
            f"当前语料对「{question}」的最高相似度为 {top:.3f}，" "已高于证据阈值，无法用于验证拒答路径"
        )


# 跨领域问题（必须拆分给多个专业智能体并整合）
CROSS_DOMAIN_QUESTIONS = [
    "我重修导致成绩不理想，会不会影响国家励志奖学金的评定？",
    "家庭经济困难认定和学费缓交可以同时申请吗，需要分别提交哪些材料？",
    "申请调换宿舍需要什么条件，会不会影响我的奖学金评定？",
    "校园卡补办期间怎么进出宿舍门禁和图书馆，需要到哪里开证明？",
    "重修成绩会记入成绩单吗，另外宿舍报修要在哪里提交？",
]


# ---------------------------------------------------------------------------
# 单领域
# ---------------------------------------------------------------------------


class TestSingleDomainOrchestration:
    @pytest.mark.parametrize(("question", "expected_agent"), SINGLE_DOMAIN_QUESTIONS)
    def test_single_domain_uses_fast_path(
        self, db_session, agent_corpus, vector_env, question: str, expected_agent: str
    ) -> None:
        actor_id = agent_corpus["actor"].id
        result = QaService(db_session).orchestrate(user_id=actor_id, question=question)

        # 快速路径：不经过结果整合
        assert result.fast_path is True
        assert result.is_cross_domain is False
        assert [item["node"] for item in result.agent_runs if item["node"] == "aggregate"] == []

        # 路由必须包含期望的智能体
        assert result.route["agents"], "路由必须至少下发一个智能体"
        assert result.route["plans"][0]["agent"] in AGENT_PROFILES

        assert result.answer_status == AnswerStatus.ANSWERED
        assert result.answer
        assert result.citations, "有证据时必须给出引用"
        assert any(item.cited for item in result.citations)

    def test_single_domain_answer_has_all_sections(self, db_session, agent_corpus, vector_env) -> None:
        result = QaService(db_session).orchestrate(
            user_id=agent_corpus["actor"].id,
            question="重修报名需要准备哪些材料，什么时候提交？",
        )
        for name in ("conclusion", "conditions", "steps", "materials", "time_place", "risks"):
            assert getattr(result.sections, name), f"小节 {name} 不能为空"

    def test_retrieval_node_records_documents(self, db_session, agent_corpus, vector_env) -> None:
        result = QaService(db_session).orchestrate(
            user_id=agent_corpus["actor"].id, question="宿舍设施损坏怎么报修？"
        )
        retrieval_runs = [item for item in result.agent_runs if item["node"] == "campus_life_agent"]
        assert retrieval_runs, "校园生活问题必须由校园生活智能体检索"
        assert any(item["document_count"] > 0 for item in retrieval_runs)

    def test_verify_node_records_conclusion(self, db_session, agent_corpus, vector_env) -> None:
        result = QaService(db_session).orchestrate(
            user_id=agent_corpus["actor"].id, question="重修报名需要准备哪些材料？"
        )
        assert "passed" in result.verification
        verify_runs = [item for item in result.agent_runs if item["node"] == "verify_answer"]
        assert verify_runs
        assert "核验" in verify_runs[0]["detail"]


# ---------------------------------------------------------------------------
# 跨领域
# ---------------------------------------------------------------------------


class TestCrossDomainOrchestration:
    def test_academic_plus_student_affairs_is_cross_domain(
        self, db_session, agent_corpus, vector_env
    ) -> None:
        result = QaService(db_session).orchestrate(
            user_id=agent_corpus["actor"].id,
            question=CROSS_DOMAIN_QUESTIONS[0],
        )
        assert result.is_cross_domain is True
        assert result.fast_path is False
        nodes = [item["node"] for item in result.agent_runs]
        assert "aggregate" in nodes, "跨领域必须经过结果整合"
        assert len(result.route["plans"]) >= 2, "跨领域必须拆分为多个子任务"

    def test_cross_domain_evidence_is_merged(self, db_session, agent_corpus, vector_env) -> None:
        result = QaService(db_session).orchestrate(
            user_id=agent_corpus["actor"].id, question=CROSS_DOMAIN_QUESTIONS[0]
        )
        chunk_ids = [item.chunk_id for item in result.citations]
        assert len(chunk_ids) == len(set(chunk_ids)), "引用必须按 chunk_id 去重"
        # 至少覆盖两个不同分类，说明确实做了跨领域检索
        categories = {item.category for item in result.citations}
        assert len(categories) >= 2, f"跨领域回答应引用多个分类的资料，实际为 {categories}"

    def test_cross_domain_answer_is_single_structured_text(
        self, db_session, agent_corpus, vector_env
    ) -> None:
        result = QaService(db_session).orchestrate(
            user_id=agent_corpus["actor"].id, question=CROSS_DOMAIN_QUESTIONS[2]
        )
        # 整合后的回答必须仍然是一份六小节文本，而不是多份回答拼接
        assert result.answer.count("### 结论") == 1
        for name in ("conclusion", "conditions", "steps", "materials", "time_place", "risks"):
            assert getattr(result.sections, name)


# ---------------------------------------------------------------------------
# 证据不足与路由失败
# ---------------------------------------------------------------------------


class TestInsufficientEvidenceAndRoutingFailure:
    def test_unknown_topic_is_refused_without_model_call(self, db_session, agent_corpus, vector_env) -> None:
        """语料之外的问题必须拒答，且拒答路径不调用生成模型。

        前置条件（证据确实不足）先由检索层独立验证：
        单条短句与语料的语义相似度受语料规模影响（BGE-M3 对中文约有 0.3 的基线，
        不同语料下同一问题的最高相似度可能落在阈值两侧），
        因此这里不做「某句话一定被拒答」的脆弱假设，而是先确认前提再断言行为。
        """
        from app.services.retrieval_service import retrieve  # noqa: F401  （保持导入说明依赖关系）

        _require_insufficient_evidence(OUT_OF_CORPUS_QUESTION)

        result = QaService(db_session).orchestrate(
            user_id=agent_corpus["actor"].id,
            question=OUT_OF_CORPUS_QUESTION,
        )
        assert result.answer_status == AnswerStatus.REFUSED
        assert result.evidence_status == EvidenceStatus.INSUFFICIENT
        assert "无法确认" in result.sections.conclusion
        # 拒答路径不应调用**生成**模型。
        # 注意：快速路径会先检索再决定是否生成，因此仍然存在 generate 节点，
        # 但它必须被标记为 skipped 且 llm_calls 为 0。
        generate_runs = [item for item in result.agent_runs if item["node"] == "generate"]
        assert generate_runs, "快速路径应记录生成环节（可能是跳过状态）"
        assert all(item["status"] == "skipped" for item in generate_runs)
        assert all(int(item["llm_calls"] or 0) == 0 for item in generate_runs)
        # 识别环节（查询改写与主控路由）各最多一次调用，其余不应发生
        assert result.llm_calls <= 2, "证据不足时只允许改写与路由两次识别类调用"
        # 固定答复同样要有核验结论，且不含任何引用编号
        assert "passed" in result.verification
        assert all(not item.cited for item in result.citations)

    def test_route_fallback_keeps_question_answerable(
        self, db_session, agent_corpus, vector_env, monkeypatch
    ) -> None:  # type: ignore[no-untyped-def]
        """路由提供者异常时退回规则路由，问答仍然完成，并显式标注兜底。

        阶段 5.5 起 `_node_route` 走「可插拔路由提供者」，不再直接调用
        `router.llm_route`。因此这里改为注入一个必然抛异常的路由提供者，
        验证的是**真实的降级路径**（registry 捕获异常 → fallback_plan）。
        """
        from app.agents.route_providers import registry as registry_module

        class _BrokenProvider:
            name = "broken"

            def route(self, understanding, envelope):  # type: ignore[no-untyped-def]
                raise RuntimeError("路由提供者注入故障（测试）")

        monkeypatch.setattr(registry_module, "resolve_provider", lambda name=None: _BrokenProvider())

        result = QaService(db_session).orchestrate(
            user_id=agent_corpus["actor"].id, question="重修报名需要准备哪些材料？"
        )

        assert result.route["fallback_used"] is True
        assert result.route["source"] == "fallback"
        assert result.route["agents"], "兜底路由也必须给出可执行的智能体"
        assert result.answer

    def test_invalid_agent_name_in_route_payload_is_rejected(self) -> None:
        """模型点名不存在的智能体时必须被 Schema 拒绝，而不是被静默执行。"""
        payload = json.dumps(
            {
                "domains": ["academic"],
                "primary_domain": "academic",
                "is_cross_domain": False,
                "complexity": "simple",
                "risk_level": "low",
                "plans": [{"agent": "finance_agent", "sub_question": "学费", "domains": ["academic"]}],
                "reason": "测试",
            },
            ensure_ascii=False,
        )
        with pytest.raises(RouteFailedError):
            parse_route_payload(payload)


# ---------------------------------------------------------------------------
# 节点记录、落库与接口兼容
# ---------------------------------------------------------------------------


class TestObservabilityAndPersistence:
    def test_every_node_records_status_elapsed_and_documents(
        self, db_session, agent_corpus, vector_env
    ) -> None:
        result = QaService(db_session).orchestrate(
            user_id=agent_corpus["actor"].id, question=CROSS_DOMAIN_QUESTIONS[0]
        )
        assert result.agent_runs, "必须记录节点轨迹"
        for run in result.agent_runs:
            assert run["status"] in {"succeeded", "degraded", "skipped", "failed"}
            assert isinstance(run["elapsed_ms"], int) and run["elapsed_ms"] >= 0
            assert isinstance(run["document_count"], int)
            assert run["label"], "节点必须有中文名，供前端展示"
        nodes = {item["node"] for item in result.agent_runs}
        assert {"understand", "plan_route", "aggregate", "verify_answer", "finalize"} <= nodes

    def test_no_chain_of_thought_anywhere(self, db_session, agent_corpus, vector_env) -> None:
        result = QaService(db_session).orchestrate(
            user_id=agent_corpus["actor"].id, question=CROSS_DOMAIN_QUESTIONS[0]
        )
        blob = json.dumps(result.to_dict(), ensure_ascii=False)
        for forbidden in ("推理过程", "思考步骤", "思维链", "reasoning_content", "chain_of_thought"):
            assert forbidden not in blob
        assert "analyze" not in result.answer.lower()

    def test_record_persists_routing_and_verification(self, db_session, agent_corpus, vector_env) -> None:
        result = QaService(db_session).orchestrate(
            user_id=agent_corpus["actor"].id, question=CROSS_DOMAIN_QUESTIONS[0]
        )
        record = db_session.get(QaRecord, result.qa_record_id)
        assert record is not None
        assert record.route_decision is not None
        assert record.route_agents
        assert record.agent_runs
        assert record.agent_steps > 0
        assert record.verify_passed is not None
        assert record.verify_ms >= 0
        assert record.total_ms >= 0
        assert record.evidence_status in EvidenceStatus.ALL

    def test_history_messages_expose_agent_trace(self, db_session, agent_corpus, vector_env) -> None:
        """历史会话必须能回放协同轨迹，且旧结构字段仍然存在（向后兼容）。"""
        actor_id = agent_corpus["actor"].id
        result = QaService(db_session).orchestrate(user_id=actor_id, question=CROSS_DOMAIN_QUESTIONS[0])
        messages = QaService(db_session).list_messages(actor_id, result.conversation_id)
        assert len(messages) == 2
        assistant = messages[1]
        # 阶段 4 就有的字段（历史会话功能依赖）
        assert assistant["role"] == "assistant"
        assert assistant["structured_content"]
        assert assistant["qa_record_id"] == result.qa_record_id
        assert assistant["evidence_status"]
        # 阶段 5 新增字段
        assert assistant["route"] is not None
        assert assistant["agent_runs"]
        assert isinstance(assistant["verify_passed"], bool)
        assert assistant["retrieval_logs"]

    def test_retrieval_logs_written_per_agent(self, db_session, agent_corpus, vector_env) -> None:
        from app.repositories.conversation_repo import RetrievalLogRepository

        result = QaService(db_session).orchestrate(
            user_id=agent_corpus["actor"].id, question=CROSS_DOMAIN_QUESTIONS[0]
        )
        logs = RetrievalLogRepository(db_session).list_by_qa_record(result.qa_record_id)
        assert logs, "必须写入检索日志"
        assert {log.agent_name for log in logs} == set(result.route["agents"])

    def test_multi_turn_conversation_still_works(self, db_session, agent_corpus, vector_env) -> None:
        """平滑升级要求：续接历史会话的多轮问答必须照常工作。"""
        actor_id = agent_corpus["actor"].id
        service = QaService(db_session)
        first = service.orchestrate(user_id=actor_id, question="重修怎么报名？")
        second = service.orchestrate(
            user_id=actor_id, question="那需要准备什么材料？", conversation_id=first.conversation_id
        )
        assert second.conversation_id == first.conversation_id
        messages = service.list_messages(actor_id, first.conversation_id)
        assert len(messages) == 4

    def test_legacy_prepare_answer_path_still_available(self, db_session, agent_corpus, vector_env) -> None:
        """阶段 4 的 prepare + answer 路径保留，便于回归对比与内部调用。"""
        actor_id = agent_corpus["actor"].id
        service = QaService(db_session)
        prepared = service.prepare(
            user_id=actor_id, question="重修报名需要准备哪些材料？", use_llm_rewrite=False
        )
        assert prepared.can_generate
        result = service.answer(prepared, user_id=actor_id)
        assert result.answer_status == AnswerStatus.ANSWERED
        assert result.citations

    def test_conversation_message_count_consistent(self, db_session, agent_corpus, vector_env) -> None:
        actor_id = agent_corpus["actor"].id
        result = QaService(db_session).orchestrate(user_id=actor_id, question="重修怎么报名？")
        count = db_session.query(Message).filter(Message.conversation_id == result.conversation_id).count()
        assert count == 2
        assert result.message_id is not None


# ---------------------------------------------------------------------------
# 流式过程状态
# ---------------------------------------------------------------------------


class TestStreamingStatus:
    def test_stream_emits_live_status_then_final(self, db_session, agent_corpus, vector_env) -> None:
        actor_id = agent_corpus["actor"].id
        events = list(
            QaService(db_session).stream_orchestrate(user_id=actor_id, question=CROSS_DOMAIN_QUESTIONS[0])
        )
        names = [item.event for item in events]
        assert names[0] == "status"
        assert "chunk" in names
        assert names[-1] == "final"
        assert "error" not in names

        # 过程状态必须体现真实节点，例如「正在检索…资料」
        stages = [str(item.data.get("stage", "")) for item in events if item.event == "status"]
        assert any("检索" in item for item in stages)
        assert any("整合" in item or "生成" in item for item in stages)

        # 过程状态不含思维链
        for item in events:
            if item.event == "status":
                message = json.dumps(item.data, ensure_ascii=False)
                for forbidden in ("推理", "思考", "思维链"):
                    assert forbidden not in message

        # 正文增量拼接后与最终答案一致
        streamed = "".join(item.data.get("content", "") for item in events if item.event == "chunk")
        final = events[-1].data
        assert streamed.strip() == str(final["answer"]).strip()
        assert final["route"]
        assert final["agent_runs"]

    def test_stream_refusal_does_not_call_model(self, db_session, agent_corpus, vector_env) -> None:
        """流式路径的拒答行为与非流式一致（含固定答复的分片下发）。"""
        _require_insufficient_evidence(OUT_OF_CORPUS_QUESTION)

        events = list(
            QaService(db_session).stream_orchestrate(
                user_id=agent_corpus["actor"].id,
                question=OUT_OF_CORPUS_QUESTION,
            )
        )
        final = events[-1].data
        assert final["answer_status"] == AnswerStatus.REFUSED
        assert "无法确认" in final["sections"]["conclusion"]
        # 固定答复同样按分片下发，保证前端渲染路径一致
        streamed = "".join(item.data.get("content", "") for item in events if item.event == "chunk")
        assert streamed.strip() == str(final["answer"]).strip()


# ---------------------------------------------------------------------------
# 智能体授权范围自检
# ---------------------------------------------------------------------------


class TestAgentAuthorisationSurface:
    def test_each_agent_exposes_its_scope(self) -> None:
        for name, profile in AGENT_PROFILES.items():
            assert profile.scope, f"{name} 必须有非空分类白名单"
            assert profile.label in AGENT_LABELS.values()

    def test_scopes_cover_all_categories(self) -> None:
        """除共享分类 common 外，每个知识分类只能归属一个智能体。"""
        counter: dict[str, int] = {}
        for profile in AGENT_PROFILES.values():
            for item in profile.scope:
                counter[item] = counter.get(item, 0) + 1
        assert set(counter) == {
            "academic",
            "notice",
            "student_affairs",
            "campus_life",
            "safety",
            "common",
        }
        assert {key for key, value in counter.items() if value > 1} == {"common"}
