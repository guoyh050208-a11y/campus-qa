"""问题理解测试：规范化、口语化映射、领域识别、风险判断与改写。

全部为确定性规则测试，不依赖模型与外部服务。
"""

from __future__ import annotations

import pytest

from app.models.qa import RiskLevel
from app.services.query_understanding import (
    DOMAIN_ACADEMIC,
    DOMAIN_CAMPUS_LIFE,
    DOMAIN_NOTICE,
    DOMAIN_STUDENT_AFFAIRS,
    detect_domains,
    detect_risk_level,
    normalize_question,
    rule_rewrite,
    understand_question,
)

pytestmark = pytest.mark.unit


class TestNormalizeQuestion:
    """问题规范化。"""

    def test_strips_whitespace_and_full_width(self) -> None:
        assert normalize_question("  重修  报名  怎么办理？  ") == "重修 报名 怎么办理?"

    def test_converts_full_width_punctuation(self) -> None:
        # NFKC 会把全角问号转成半角
        result = normalize_question("成绩可以复核吗？")
        assert "?" in result

    def test_removes_zero_width_chars(self) -> None:
        assert normalize_question("重\u200b修\u200c申请") == "重修申请"

    def test_collapses_repeated_punctuation(self) -> None:
        assert normalize_question("怎么办？？？") == "怎么办?"

    def test_strips_wrapping_quotes(self) -> None:
        assert normalize_question("“重修怎么办”") == "重修怎么办"

    @pytest.mark.parametrize(
        ("raw", "expected_keyword"),
        [
            ("我挂科了怎么办", "课程成绩不及格"),
            ("怎么申请国奖", "国家奖学金"),
            ("保研需要什么条件", "推荐免试攻读研究生"),
            ("一卡通丢了怎么补", "校园卡"),
            ("贫困生认定流程", "家庭经济困难学生"),
        ],
    )
    def test_maps_colloquial_expressions(self, raw: str, expected_keyword: str) -> None:
        normalized = normalize_question(raw)
        assert expected_keyword in normalized
        # 口语词本身不应残留
        assert "挂科" not in normalized
        assert "国奖" not in normalized or expected_keyword in normalized

    def test_empty_input(self) -> None:
        assert normalize_question("") == ""
        assert normalize_question("   ") == ""


class TestDomainDetection:
    """领域识别。"""

    @pytest.mark.parametrize(
        ("question", "expected_domain"),
        [
            ("重修报名需要什么材料", DOMAIN_ACADEMIC),
            ("国家励志奖学金的申请条件", DOMAIN_STUDENT_AFFAIRS),
            ("宿舍报修怎么提交", DOMAIN_CAMPUS_LIFE),
            ("在校证明怎么开具", DOMAIN_NOTICE),
        ],
    )
    def test_single_domain(self, question: str, expected_domain: str) -> None:
        domains, matched = detect_domains(question)
        assert domains
        assert domains[0] == expected_domain
        assert matched

    def test_cross_domain_detected(self) -> None:
        """跨领域问题（教务 + 奖助）应识别出多个领域。"""
        domains, _ = detect_domains("我重修了一门课，还能申请奖学金吗")
        assert DOMAIN_ACADEMIC in domains
        assert DOMAIN_STUDENT_AFFAIRS in domains
        assert len(domains) >= 2

    @pytest.mark.parametrize(
        ("question", "unwanted_domain"),
        [
            ("优秀毕业生评选", DOMAIN_ACADEMIC),
            ("学生证管理规定", DOMAIN_NOTICE),
            ("校内网络直播行为", DOMAIN_CAMPUS_LIFE),
        ],
    )
    def test_short_keyword_inside_policy_title_does_not_create_false_domain(
        self, question: str, unwanted_domain: str
    ) -> None:
        domains, _ = detect_domains(question)
        assert DOMAIN_STUDENT_AFFAIRS in domains
        assert unwanted_domain not in domains

    def test_unknown_domain_returns_empty(self) -> None:
        domains, matched = detect_domains("今天天气怎么样")
        assert domains == []
        assert matched == []


class TestRiskLevel:
    """风险等级判断。"""

    @pytest.mark.parametrize(
        "question",
        [
            "我能不能拿到国家励志奖学金",
            "我的成绩能不能申请复核",
            "我会不会被记处分",
            "我有没有资格申请助学金",
        ],
    )
    def test_high_risk(self, question: str) -> None:
        assert detect_risk_level(question) == RiskLevel.HIGH

    @pytest.mark.parametrize(
        "question",
        ["报名截止时间是什么时候", "错过了能不能补办", "成绩复核的申诉流程"],
    )
    def test_medium_risk(self, question: str) -> None:
        assert detect_risk_level(question) == RiskLevel.MEDIUM

    def test_low_risk(self) -> None:
        assert detect_risk_level("宿舍报修怎么提交") == RiskLevel.LOW


class TestRuleRewrite:
    """规则改写。"""

    def test_always_keeps_normalized_question_first(self) -> None:
        queries = rule_rewrite("重修报名需要哪些材料", [DOMAIN_ACADEMIC])
        assert queries[0] == "重修报名需要哪些材料"

    def test_generates_keyword_query(self) -> None:
        queries = rule_rewrite("重修报名需要哪些材料", [DOMAIN_ACADEMIC])
        assert len(queries) >= 2
        # 关键词式检索式应包含核心词
        assert "重修" in "".join(queries[1:])

    def test_limits_to_three_queries(self) -> None:
        queries = rule_rewrite("宿舍报修流程与所需材料以及办理时间地点", [DOMAIN_CAMPUS_LIFE])
        assert len(queries) <= 3

    def test_adds_hint_when_domain_unknown(self) -> None:
        queries = rule_rewrite("这个怎么弄", [])
        assert len(queries) >= 2


class TestUnderstandQuestion:
    """完整理解流程（关闭模型改写，保证确定性）。"""

    def test_end_to_end_rules_only(self) -> None:
        result = understand_question("我挂科了，重修报名需要什么材料？", use_llm_rewrite=False)

        # 口语化的「挂科」被替换为规范表述（位于句中，因此用包含判断）
        assert "课程成绩不及格" in result.normalized_query
        assert "挂科" not in result.normalized_query
        assert result.primary_domain == DOMAIN_ACADEMIC
        assert result.risk_level in (RiskLevel.LOW, RiskLevel.MEDIUM)
        assert result.rewrite_queries
        assert result.rewrite_source == "rule"
        assert result.domain_label

    def test_cross_domain_sets_flag_and_clears_filter(self) -> None:
        result = understand_question("重修课程还能申请奖学金吗", use_llm_rewrite=False)
        assert result.is_multi_domain is True
        # 跨领域时不限制类别，避免漏召回
        assert result.domain_filter == []

    def test_single_domain_filter_used(self) -> None:
        result = understand_question("宿舍报修怎么提交", use_llm_rewrite=False)
        assert result.domain_filter == [DOMAIN_CAMPUS_LIFE]

    def test_high_risk_flag(self) -> None:
        result = understand_question("我能不能申请到国家奖学金", use_llm_rewrite=False)
        assert result.risk_level == RiskLevel.HIGH
