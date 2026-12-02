"""答案核验测试：在线三项检查、旧版时效性独立诊断。

纯单元测试：证据项直接构造，不访问数据库与向量库；
模型补充核验通过假客户端注入，验证「模型失败不影响规则结论」。
"""

from __future__ import annotations

import json

import pytest

from app.agents.state import (
    CHECK_CONDITION,
    CHECK_COVERAGE,
    CHECK_FRESHNESS,
    CHECK_UNSUPPORTED,
    SEVERITY_ERROR,
)
from app.agents.verifier import (
    VerifyInput,
    check_condition_omission,
    check_evidence_coverage,
    check_freshness,
    check_unsupported_claims,
    extract_citation_indexes,
    states_no_evidence,
    verify,
)
from app.models.qa import EvidenceStatus
from app.services.llm_client import ChatResult, ChatUsage, LLMTimeoutError
from app.services.prompts import (
    SECTION_CONCLUSION,
    SECTION_CONDITIONS,
    SECTION_MATERIALS,
    SECTION_STEPS,
    SECTION_TIME_PLACE,
    EvidenceItem,
)

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# 构造工具
# ---------------------------------------------------------------------------


def make_evidence(
    index: int,
    *,
    title: str = "珠海科技学院课程重修管理办法",
    department: str = "教务处",
    category: str = "academic",
    published_at: int = 20260901,
    heading: str = "第二章 报名条件与时间",
    content: str = "第三条 学生应当在每学期开学后两周内提交重修报名申请，逾期不予受理。",
) -> EvidenceItem:
    return EvidenceItem(
        index=index,
        chunk_id=1000 + index,
        document_id=100 + index,
        title=title,
        department=department,
        category=category,
        page_number=index,
        heading=heading,
        version="v2026.09",
        source_url="https://www.example.edu.cn/notice/1.html",
        published_at=published_at,
        effective_status="effective",
        content=content,
        score=0.7,
        dense_similarity=0.74,
    )


def make_payload(
    answer: str,
    evidence: list[EvidenceItem],
    *,
    question: str = "重修报名需要准备哪些材料？",
    sections: dict[str, str] | None = None,
    evidence_status: str = EvidenceStatus.SUFFICIENT,
) -> VerifyInput:
    return VerifyInput(
        question=question,
        answer=answer,
        evidence=evidence,
        evidence_status=evidence_status,
        sections=sections or {},
    )


class FakeLLM:
    """假核验模型。"""

    def __init__(self, reply: str | None = None, *, error: Exception | None = None) -> None:
        self.reply = reply
        self.error = error
        self.calls = 0

    @property
    def is_configured(self) -> bool:
        return True

    def chat(self, messages, **kwargs):  # type: ignore[no-untyped-def]
        self.calls += 1
        if self.error is not None:
            raise self.error
        return ChatResult(
            content=self.reply or '{"issues": []}',
            model="fake",
            finish_reason="stop",
            usage=ChatUsage(),
            elapsed_ms=1,
        )


# ---------------------------------------------------------------------------
# 引用编号解析
# ---------------------------------------------------------------------------


class TestCitationParsing:
    def test_halfwidth_and_fullwidth_brackets(self) -> None:
        assert extract_citation_indexes("结论 [1]，条件 [2]，全角［3］", 5) == {1, 2, 3}

    def test_out_of_range_indexes_ignored(self) -> None:
        assert extract_citation_indexes("参见 [9]", 3) == set()

    def test_no_evidence_phrases_detected(self) -> None:
        assert states_no_evidence("现有资料无法确认该问题。") is True
        assert states_no_evidence("资料未说明办理流程。") is True
        assert states_no_evidence("应当在两周内提交。") is False


# ---------------------------------------------------------------------------
# 一、证据覆盖
# ---------------------------------------------------------------------------


class TestEvidenceCoverage:
    def test_missing_citations_is_an_error(self) -> None:
        report = verify(
            make_payload("重修应当在每学期开学后两周内报名。", [make_evidence(1)]),
            use_llm=False,
        )
        issues = [item for item in report.issues if item.check == CHECK_COVERAGE]
        assert issues and issues[0].severity == SEVERITY_ERROR
        assert report.passed is False

    def test_cited_answer_passes_coverage(self) -> None:
        report = verify(
            make_payload(
                "重修应当在每学期开学后两周内报名 [1]。",
                [make_evidence(1)],
                sections={SECTION_CONCLUSION: "重修报名时间为开学后两周内 [1]。"},
            ),
            use_llm=False,
        )
        assert not [item for item in report.issues if item.check == CHECK_COVERAGE]
        assert report.cited_count == 1

    def test_conclusion_without_citation_gets_warning(self) -> None:
        report = verify(
            make_payload(
                "重修应当在开学后两周内报名 [1]。",
                [make_evidence(1)],
                sections={SECTION_CONCLUSION: "重修报名有明确时间要求。"},
            ),
            use_llm=False,
        )
        issues = [item for item in report.issues if item.check == CHECK_COVERAGE]
        assert len(issues) == 1
        assert "结论" in issues[0].message
        assert issues[0].severity != SEVERITY_ERROR, "仅结论缺引用不应判定为核验失败"

    def test_no_evidence_but_states_unable_to_confirm_is_fine(self) -> None:
        report = verify(
            make_payload(
                "现有资料无法确认该问题。",
                [],
                evidence_status=EvidenceStatus.INSUFFICIENT,
            ),
            use_llm=False,
        )
        assert report.passed is True

    def test_no_evidence_without_disclaimer_is_an_error(self) -> None:
        report = verify(
            make_payload("重修报名在开学后两周内。", [], evidence_status=EvidenceStatus.INSUFFICIENT),
            use_llm=False,
        )
        issues = [item for item in report.issues if item.check == CHECK_COVERAGE]
        assert issues and issues[0].severity == SEVERITY_ERROR


# ---------------------------------------------------------------------------
# 二、时效性旧版诊断（不参与在线 verify）
# ---------------------------------------------------------------------------


class TestFreshness:
    def test_older_citation_when_newer_exists_is_flagged(self) -> None:
        old = make_evidence(1, published_at=20240901, content="旧版要求三十日内提交。")
        new = make_evidence(2, published_at=20260901, content="新版要求两周内提交。")
        from app.agents.state import VerificationReport

        report = VerificationReport()
        check_freshness(make_payload("应当在三十日内提交 [1]。", [old, new]), report)
        issues = [item for item in report.issues if item.check == CHECK_FRESHNESS]
        assert issues
        assert "更新的资料" in issues[0].message
        assert report.newest_published_at == 20260901

    def test_citing_newest_is_not_flagged(self) -> None:
        old = make_evidence(1, published_at=20240901)
        new = make_evidence(2, published_at=20260901)
        from app.agents.state import VerificationReport

        report = VerificationReport()
        check_freshness(make_payload("应当在两周内提交 [2]。", [old, new]), report)
        assert not [item for item in report.issues if item.check == CHECK_FRESHNESS]

    def test_missing_publish_date_is_reported(self) -> None:
        from app.agents.state import VerificationReport

        report = VerificationReport()
        check_freshness(make_payload("应当在两周内提交 [1]。", [make_evidence(1, published_at=0)]), report)
        assert [item for item in report.issues if item.check == CHECK_FRESHNESS]

    def test_answer_year_older_than_evidence_is_flagged(self) -> None:
        from app.agents.state import VerificationReport

        report = VerificationReport()
        check_freshness(
            make_payload("根据 2020 年的规定，应当在两周内提交 [1]。", [make_evidence(1)]), report
        )
        assert [item for item in report.issues if item.check == CHECK_FRESHNESS]

    def test_online_verification_does_not_run_publish_date_check(self) -> None:
        old = make_evidence(1, published_at=20240901, content="旧版要求三十日内提交。")
        new = make_evidence(2, published_at=20260901, content="新版要求两周内提交。")
        report = verify(
            make_payload("根据 2020 年的规定，应当在三十日内提交 [1]。", [old, new]), use_llm=False
        )
        assert not [item for item in report.issues if item.check == CHECK_FRESHNESS]
        assert report.newest_published_at == 0


# ---------------------------------------------------------------------------
# 三、条件遗漏
# ---------------------------------------------------------------------------


class TestConditionOmission:
    def test_empty_conditions_section_with_conditional_evidence_is_an_error(self) -> None:
        evidence = [make_evidence(1, content="申请学生应当为家庭经济困难学生，且无违纪处分记录。")]
        report = verify(
            make_payload(
                "符合条件的可以申请 [1]。",
                evidence,
                question="哪些学生符合申请条件？",
                sections={SECTION_CONCLUSION: "可以申请 [1]。", SECTION_CONDITIONS: ""},
            ),
            use_llm=False,
        )
        issues = [item for item in report.issues if item.check == CHECK_CONDITION]
        assert issues and issues[0].severity == SEVERITY_ERROR
        assert report.passed is False

    def test_conditions_present_passes(self) -> None:
        evidence = [make_evidence(1, content="申请学生应当为家庭经济困难学生。")]
        report = verify(
            make_payload(
                "家庭经济困难学生可以申请 [1]。",
                evidence,
                sections={
                    SECTION_CONCLUSION: "可以申请 [1]。",
                    SECTION_CONDITIONS: "应当为家庭经济困难学生 [1]。",
                },
            ),
            use_llm=False,
        )
        assert not [item for item in report.issues if item.check == CHECK_CONDITION]

    def test_declared_unable_to_confirm_gets_manual_review_note(self) -> None:
        evidence = [make_evidence(1, content="申请学生应当符合本办法规定的条件。")]
        report = verify(
            make_payload(
                "现有资料无法确认适用条件 [1]。",
                evidence,
                sections={
                    SECTION_CONCLUSION: "无法确认 [1]。",
                    SECTION_CONDITIONS: "现有资料无法确认适用条件。",
                },
            ),
            use_llm=False,
        )
        issues = [item for item in report.issues if item.check == CHECK_CONDITION]
        assert issues and "人工复核" in issues[0].message
        assert issues[0].severity != SEVERITY_ERROR

    def test_no_conditional_markers_skips_check(self) -> None:
        """整条证据（含标题、章节名）都不含条件/资格条款时，不应报「条件遗漏」。"""
        evidence = [
            make_evidence(
                1,
                heading="第三章 收费标准",
                content="重修费用按学分收取，每学分 80 元，由财务处统一扣款。",
            )
        ]
        report = verify(
            make_payload("费用按学分收取 [1]。", evidence, sections={SECTION_CONDITIONS: ""}),
            use_llm=False,
        )
        assert not [item for item in report.issues if item.check == CHECK_CONDITION]

    def test_condition_marker_in_evidence_triggers_check(self) -> None:
        """反面用例：语料含「应当/不予受理」等条款而回答未写适用条件时，必须报出。"""
        evidence = [make_evidence(1, content="学生应当提交申请，逾期不予受理。")]
        report = verify(
            make_payload(
                "提交申请即可 [1]。",
                evidence,
                question="重修申请有哪些限制条件？",
                sections={SECTION_CONDITIONS: ""},
            ),
            use_llm=False,
        )
        assert [item for item in report.issues if item.check == CHECK_CONDITION]

    def test_materials_question_does_not_require_conditions_section(self) -> None:
        evidence = [make_evidence(1, content="学生应当提交申请表，逾期不予受理。")]
        report = verify(
            make_payload(
                "需要提交申请表 [1]。", evidence, sections={SECTION_CONCLUSION: "需要提交申请表 [1]。"}
            ),
            use_llm=False,
        )
        assert not [item for item in report.issues if item.check == CHECK_CONDITION]


# ---------------------------------------------------------------------------
# 四、无依据断言
# ---------------------------------------------------------------------------


class TestUnsupportedClaims:
    def test_fabricated_date_is_detected(self) -> None:
        report = verify(
            make_payload("报名截止时间为 2026 年 10 月 15 日 [1]。", [make_evidence(1)]),
            use_llm=False,
        )
        issues = [item for item in report.issues if item.check == CHECK_UNSUPPORTED]
        assert any("日期" in item.message for item in issues)

    def test_date_present_in_evidence_is_accepted(self) -> None:
        evidence = [
            make_evidence(
                1,
                content="第三条 学生应当在 2026 年 9 月 20 日前提交重修报名申请，逾期不予受理。",
            )
        ]
        report = verify(make_payload("应当在 2026 年 9 月 20 日前提交 [1]。", evidence), use_llm=False)
        assert not [
            item for item in report.issues if item.check == CHECK_UNSUPPORTED and "日期" in item.message
        ]

    def test_fabricated_amount_is_detected(self) -> None:
        report = verify(
            make_payload(
                "重修费用为每学分 150 元 [1]。",
                [make_evidence(1, content="重修费用按学分收取，每学分 80 元。")],
            ),
            use_llm=False,
        )
        issues = [item for item in report.issues if item.check == CHECK_UNSUPPORTED]
        assert any("金额" in item.message for item in issues)

    def test_matching_amount_is_accepted(self) -> None:
        report = verify(
            make_payload(
                "重修费用为每学分 80 元 [1]。",
                [make_evidence(1, content="重修费用按学分收取，每学分 80 元。")],
            ),
            use_llm=False,
        )
        assert not [
            item for item in report.issues if item.check == CHECK_UNSUPPORTED and "金额" in item.message
        ]

    def test_fabricated_doc_number_is_detected(self) -> None:
        report = verify(
            make_payload("依据《校教字〔2026〕99 号》执行 [1]。", [make_evidence(1)]),
            use_llm=False,
        )
        issues = [item for item in report.issues if item.check == CHECK_UNSUPPORTED]
        assert any("文件编号" in item.message for item in issues)

    def test_fabricated_material_is_detected(self) -> None:
        report = verify(
            make_payload(
                "需要提交《课程重修申请表》与《体检报告》[1]。",
                [make_evidence(1, content="需要提交课程重修申请表一份。")],
            ),
            use_llm=False,
        )
        issues = [item for item in report.issues if item.check == CHECK_UNSUPPORTED]
        messages = " ".join(item.message for item in issues)
        assert "材料名称" in messages
        assert "体检报告" in messages

    def test_material_present_in_evidence_is_accepted(self) -> None:
        report = verify(
            make_payload(
                "需要提交《课程重修申请表》[1]。",
                [make_evidence(1, content="所需材料包括《课程重修申请表》与本人学生证复印件。")],
            ),
            use_llm=False,
        )
        assert not [
            item for item in report.issues if item.check == CHECK_UNSUPPORTED and "材料名称" in item.message
        ]

    def test_fabricated_department_is_detected(self) -> None:
        report = verify(
            make_payload("请到国际合作交流处办理 [1]。", [make_evidence(1)]),
            use_llm=False,
        )
        issues = [item for item in report.issues if item.check == CHECK_UNSUPPORTED]
        assert any("部门" in item.message for item in issues)
        assert any("国际合作交流处" in item.message for item in issues)

    def test_known_department_is_accepted(self) -> None:
        report = verify(make_payload("请到教务处办理 [1]。", [make_evidence(1)]), use_llm=False)
        assert not [
            item for item in report.issues if item.check == CHECK_UNSUPPORTED and "部门" in item.message
        ]

    def test_individually_callable_checks(self) -> None:
        """四项检查各自可独立调用（便于定位问题来源）。"""
        from app.agents.state import VerificationReport

        payload = make_payload("应当在 2026 年 10 月 15 日前提交。", [make_evidence(1)])
        report = VerificationReport()
        check_evidence_coverage(payload, report)
        check_freshness(payload, report)
        check_condition_omission(payload, report)
        check_unsupported_claims(payload, report)
        assert {item.check for item in report.issues} >= {CHECK_COVERAGE, CHECK_UNSUPPORTED}


# ---------------------------------------------------------------------------
# 模型补充核验
# ---------------------------------------------------------------------------


class TestLLMAugmentedVerification:
    def test_llm_issue_is_added(self) -> None:
        reply = json.dumps(
            {"issues": [{"claim": "每学分 200 元", "reason": "片段中只写了 80 元"}]},
            ensure_ascii=False,
        )
        report = verify(
            make_payload(
                "重修费用为每学分 80 元 [1]。",
                [make_evidence(1, content="重修费用按学分收取，每学分 80 元。")],
            ),
            client=FakeLLM(reply),
            use_llm=True,
        )
        assert report.method == "rule+llm"
        assert any("每学分 200 元" in item.message for item in report.issues)

    def test_llm_invalid_json_is_ignored(self) -> None:
        report = verify(
            make_payload("重修费用为每学分 80 元 [1]。", [make_evidence(1)]),
            client=FakeLLM("抱歉，我无法完成"),
            use_llm=True,
        )
        assert report.method == "rule"

    def test_llm_error_keeps_rule_conclusion(self) -> None:
        report = verify(
            make_payload("重修费用为每学分 80 元 [1]。", [make_evidence(1)]),
            client=FakeLLM(error=LLMTimeoutError("超时（测试注入）")),
            use_llm=True,
        )
        assert report.method == "rule"

    def test_llm_not_called_when_no_evidence(self) -> None:
        client = FakeLLM()
        verify(make_payload("无法确认。", []), client=client, use_llm=True)
        assert client.calls == 0, "没有证据时不应调用核验模型"

    def test_llm_issues_are_capped(self) -> None:
        reply = json.dumps(
            {"issues": [{"claim": f"断言 {index}", "reason": "无依据"} for index in range(10)]},
            ensure_ascii=False,
        )
        report = verify(
            make_payload("重修费用为每学分 80 元 [1]。", [make_evidence(1)]),
            client=FakeLLM(reply),
            use_llm=True,
        )
        llm_issues = [item for item in report.issues if "断言" in item.message]
        assert len(llm_issues) <= 3


# ---------------------------------------------------------------------------
# 综合
# ---------------------------------------------------------------------------


class TestVerificationReport:
    def test_report_serialization_has_no_chain_of_thought(self) -> None:
        report = verify(make_payload("重修应当在 30 日内报名。", [make_evidence(1)]), use_llm=False)
        payload = json.dumps(report.to_dict(), ensure_ascii=False)
        for forbidden in ("推理过程", "思考步骤", "reasoning", "思维链"):
            assert forbidden not in payload

    def test_online_checks_can_coexist_without_freshness(self) -> None:
        evidence = [
            make_evidence(1, published_at=20240901, content="费用每学分 80 元，应当在开学后两周内申请。"),
            make_evidence(2, published_at=20260901, content="申请学生应当是二年级以上学生。"),
        ]
        report = verify(
            make_payload(
                "根据 2020 年的规定，费用为每学分 150 元，截止 2026 年 10 月 15 日。",
                evidence,
                question="申请重修有哪些条件，费用是多少？",
                sections={SECTION_CONCLUSION: "费用 150 元。", SECTION_CONDITIONS: ""},
            ),
            use_llm=False,
        )
        checks = {item.check for item in report.issues}
        assert CHECK_COVERAGE in checks
        assert CHECK_FRESHNESS not in checks
        assert CHECK_CONDITION in checks
        assert CHECK_UNSUPPORTED in checks
        assert report.passed is False
        assert report.note


# 保持导入被使用（这些常量在断言消息里被引用）
_ = (SECTION_STEPS, SECTION_MATERIALS, SECTION_TIME_PLACE)
