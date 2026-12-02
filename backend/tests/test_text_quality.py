"""文本质量评估测试（阶段 5.6 步骤 1）。

覆盖重点：
1. **常用字覆盖率判据的判别力**——特别是它必须能识别「汉字占比看起来正常、
   实际是编码错配乱码」的情况（原实现的失效场景）；
2. **编解码往返自证**对正确文本零误报；
3. 各类硬性指标的阻断行为，以及「质量不合格必须阻止索引」的契约；
4. 短文本、纯英文文档不被误伤。
"""

from __future__ import annotations

import pytest

from app.services.text_quality import (
    DEFAULT_MAX_CONTROL_RATIO,
    MOJIBAKE_MARKERS,
    assess_text_quality,
    common_hanzi_coverage,
    common_hanzi_set,
    detect_mojibake_markers,
    han_chars,
    invalid_hanzi_set,
    is_cjk,
)

pytestmark = pytest.mark.unit


# 一段正常的简体中文政策文本（覆盖大量 GB2312 一级字）
NORMAL_CHINESE = (
    "第一条 为规范学生管理，维护学校正常的教育教学秩序和生活秩序，"
    "保障学生合法权益，依据《普通高等学校学生管理规定》及有关法律法规，"
    "结合学校实际情况，制定本规定。第二条 本规定适用于具有本校学籍的"
    "全日制本科学生的管理。第三条 学生应当遵守宪法和法律，遵守学校管理制度，"
    "努力学习，完成规定学业，遵守学术规范与学术道德。"
)


def _utf8_bytes_read_as_gbk(text: str) -> str:
    """把正确 UTF-8 字节按 GBK 解码——最常见的编码错配之一。"""
    return text.encode("utf-8").decode("gbk", errors="replace")


def _gbk_bytes_read_as_latin1(text: str) -> str:
    """把 GBK 字节按 Latin-1 解码——另一种常见编码错配。"""
    return text.encode("gbk", errors="replace").decode("latin-1")


class TestCommonHanziSet:
    """GB2312 一级字库参照集合。"""

    def test_size_matches_national_standard(self) -> None:
        # GB2312 一级汉字共 3755 个
        assert len(common_hanzi_set()) == 3755

    def test_all_entries_are_cjk(self) -> None:
        assert all(is_cjk(char) for char in common_hanzi_set())

    def test_covers_common_policy_characters(self) -> None:
        for char in "学生管理规定奖助学金宿舍消防考试成绩":
            assert char in common_hanzi_set()

    def test_level_two_set_is_disjoint_and_rare(self) -> None:
        level_two = invalid_hanzi_set()
        assert level_two
        assert not (level_two & common_hanzi_set())
        # 二级字属于罕用字，常见政策用字不得落入二级集合
        assert "锟" in level_two

    def test_helpers(self) -> None:
        assert han_chars("学abc生") == ["学", "生"]
        assert is_cjk("学") is True
        assert is_cjk("A") is False


class TestCoverageMetric:
    """覆盖率指标本身。"""

    def test_normal_chinese_has_high_coverage(self) -> None:
        assert common_hanzi_coverage(NORMAL_CHINESE) >= 0.99

    def test_no_han_returns_zero(self) -> None:
        assert common_hanzi_coverage("hello world") == 0.0

    def test_mojibake_has_low_coverage(self) -> None:
        assert common_hanzi_coverage(_utf8_bytes_read_as_gbk(NORMAL_CHINESE)) < 0.90
        assert common_hanzi_coverage(_gbk_bytes_read_as_latin1(NORMAL_CHINESE)) == 0.0


class TestMojibakeDetection:
    """乱码识别：本阶段的核心回归点。"""

    def test_han_ratio_alone_cannot_detect_this_mojibake(self) -> None:
        """回归守护：原实现失效的原因。

        utf8→gbk 错配后「汉字占比」仍然很高，因此任何只依赖汉字比例的
        判据都会漏判——这正是必须改用常用字覆盖率的原因。
        """
        broken = _utf8_bytes_read_as_gbk(NORMAL_CHINESE)
        han_ratio = len(han_chars(broken)) / len(broken)
        assert han_ratio > 0.5, "错配文本的汉字占比依然偏高，朴素判据必然失效"
        assert common_hanzi_coverage(broken) < 0.90, "常用字覆盖率应能识别该乱码"

    def test_detects_utf8_read_as_gbk(self) -> None:
        report = assess_text_quality(_utf8_bytes_read_as_gbk(NORMAL_CHINESE))
        assert report.passed is False
        assert report.grade in ("suspect", "unusable")
        assert any("覆盖率" in item or "编码错配" in item for item in report.issues)

    def test_detects_gbk_read_as_latin1_via_roundtrip(self) -> None:
        report = assess_text_quality(_gbk_bytes_read_as_latin1(NORMAL_CHINESE))
        assert report.passed is False
        assert report.roundtrip_codec is not None
        assert report.roundtrip_coverage >= 0.90
        assert any("编码错配" in item for item in report.issues)

    def test_detects_utf8_read_as_cp1252(self) -> None:
        broken = NORMAL_CHINESE.encode("utf-8").decode("cp1252", errors="replace")
        report = assess_text_quality(broken)
        assert report.passed is False

    def test_no_false_positive_on_correct_text(self) -> None:
        """往返自证对正确中文不得误报。"""
        assert assess_text_quality(NORMAL_CHINESE).roundtrip_codec is None
        assert assess_text_quality(NORMAL_CHINESE).passed is True

    def test_marker_strings_reported_as_warning(self) -> None:
        text = NORMAL_CHINESE + "锟斤拷" * 3
        report = assess_text_quality(text)
        assert report.marker_hits >= 3
        assert any("乱码标记串" in item for item in report.warnings)

    def test_marker_list_is_exposed(self) -> None:
        assert "锟斤拷" in MOJIBAKE_MARKERS
        assert detect_mojibake_markers("锟斤拷锟斤拷") >= 2


class TestHardFailures:
    """各类硬性指标必须阻断。"""

    def test_replacement_characters_block(self) -> None:
        text = NORMAL_CHINESE + "\ufffd" * 20
        report = assess_text_quality(text)
        assert report.passed is False
        assert any("U+FFFD" in item for item in report.issues)

    def test_private_use_area_blocks(self) -> None:
        text = NORMAL_CHINESE + "".join(chr(0xE000 + i) for i in range(50))
        report = assess_text_quality(text)
        assert report.passed is False
        assert any("私用区" in item for item in report.issues)

    def test_foreign_letters_block(self) -> None:
        text = NORMAL_CHINESE + "ѧ" * 40
        report = assess_text_quality(text)
        assert report.passed is False
        assert any("非中文语系字母" in item for item in report.issues)

    def test_control_characters_block(self) -> None:
        text = NORMAL_CHINESE + "\x07" * 10
        report = assess_text_quality(text)
        assert report.passed is False
        assert any("控制字符" in item for item in report.issues)
        assert DEFAULT_MAX_CONTROL_RATIO == 0.0

    def test_empty_text_blocks(self) -> None:
        report = assess_text_quality("")
        assert report.passed is False
        assert any("未提取到任何有效文本" in item for item in report.issues)

    def test_whitespace_only_blocks(self) -> None:
        report = assess_text_quality("   \n\t  ")
        assert report.passed is False


class TestNoFalsePositives:
    """不得误伤的正常输入。"""

    def test_short_chinese_text_passes_without_coverage_gate(self) -> None:
        report = assess_text_quality("正常内容")
        assert report.passed is True
        assert report.chinese_check_applied is False

    def test_short_text_with_marker_only_warns(self) -> None:
        """短文本不启用覆盖率闸门，但仍要给出乱码告警。"""
        report = assess_text_quality("正常内容锟斤拷锟斤拷锟斤拷")
        assert report.passed is True
        assert report.warnings

    def test_long_english_document_passes(self) -> None:
        report = assess_text_quality("Article 1. Students shall comply with the campus regulations. " * 50)
        assert report.passed is True
        assert report.chinese_check_applied is False

    def test_mixed_chinese_and_english_passes(self) -> None:
        text = NORMAL_CHINESE + "\nGPA requirement: 3.0\nDeadline: 2026-09-01\n" * 5
        assert assess_text_quality(text).passed is True

    def test_gate_can_be_forced_for_chinese(self) -> None:
        report = assess_text_quality("正常内容", expect_chinese=True)
        # 强制检查时，4 个常用字覆盖率应为 1.0
        assert report.chinese_check_applied is True
        assert report.passed is True


class TestTitleHitRate:
    """标题命中率（仅告警，不阻断）。"""

    def test_all_titles_found(self) -> None:
        report = assess_text_quality(
            NORMAL_CHINESE,
            expected_titles=["学生管理", "学术规范"],
        )
        assert report.title_hit_rate == 1.0

    def test_missing_title_warns_but_passes(self) -> None:
        report = assess_text_quality(NORMAL_CHINESE, expected_titles=["不存在的标题"])
        assert report.title_hit_rate == 0.0
        assert report.passed is True
        assert any("标题命中率" in item for item in report.warnings)


class TestSymbolGlyphs:
    """符号字体的私用区字形（复选框/项目符号）不应被误判为乱码。

    实测来源：《珠海科技学院学生档案管理办法》的
    「办理业务类型 □查档 □领取 □归档 □建档」与「☑新生入学体检表」，
    提取出来是 U+F0A3 / U+F052 这类私用区码位。
    """

    def test_maps_checkbox_glyphs(self) -> None:
        from app.services.text_quality import replace_symbol_glyphs

        text = "办理业务类型 \uf0a3查档 \uf0a3领取 \uf052新生入学体检表"
        converted, count = replace_symbol_glyphs(text)
        assert count == 3
        assert converted == "办理业务类型 □查档 □领取 ☑新生入学体检表"

    def test_no_mapping_returns_original(self) -> None:
        from app.services.text_quality import replace_symbol_glyphs

        assert replace_symbol_glyphs("正常内容") == ("正常内容", 0)

    def test_checkbox_glyphs_do_not_block(self) -> None:
        """实测 19 个复选框字形占 8k 字符的 0.23%，按原判据会被误判阻断。"""
        text = NORMAL_CHINESE + "\uf0a3查档 \uf0a3领取 \uf052体检表" * 5
        report = assess_text_quality(text)
        assert report.passed is True
        assert report.pua_ratio == 0.0
        assert any("符号字体字形" in item for item in report.warnings)

    def test_unmapped_pua_still_blocks(self) -> None:
        """未映射的私用区字符仍按原判据阻断——闸门没有被放宽。"""
        text = NORMAL_CHINESE + "\ue123" * 50
        report = assess_text_quality(text)
        assert report.passed is False
        assert any("私用区" in item for item in report.issues)

    def test_issue_message_names_the_code_point(self) -> None:
        report = assess_text_quality(NORMAL_CHINESE + "\ue123" * 50)
        assert "U+E123" in " ".join(report.issues)

    def test_normalize_line_converts_symbols(self) -> None:
        from app.services.document_parser import normalize_line

        assert normalize_line("  \uf0a3查档  ") == "□查档"
        assert normalize_line("办理业务类型\uf052建档") == "办理业务类型☑建档"


class TestReportShape:
    """报告结构与评分。"""

    def test_grade_ok_when_passed(self) -> None:
        report = assess_text_quality(NORMAL_CHINESE)
        assert report.grade == "ok"
        assert report.score >= 0.99

    def test_grade_unusable_for_severe_mojibake(self) -> None:
        report = assess_text_quality(_gbk_bytes_read_as_latin1(NORMAL_CHINESE))
        assert report.grade == "unusable"
        assert report.score <= 0.1

    def test_score_is_bounded(self) -> None:
        for text in (NORMAL_CHINESE, "", _utf8_bytes_read_as_gbk(NORMAL_CHINESE)):
            assert 0.0 <= assess_text_quality(text).score <= 1.0

    def test_to_dict_is_serializable(self) -> None:
        import json

        payload = assess_text_quality(NORMAL_CHINESE).to_dict()
        assert json.loads(json.dumps(payload, ensure_ascii=False))["grade"] == "ok"

    def test_summary_contains_key_metrics(self) -> None:
        summary = assess_text_quality(NORMAL_CHINESE).summary()
        assert "grade=" in summary and "coverage=" in summary

    def test_thresholds_are_configurable(self) -> None:
        """覆盖率闸门必须真正受阈值控制。

        构造一段只违反「覆盖率」这一项的文本：全部由 GB2312 二级罕用字组成
        （无替换字符、无私用区、无非中文语系字母），因此放松下限后应当通过。
        """
        rare = "".join(sorted(invalid_hanzi_set())[:300])
        strict = assess_text_quality(rare)
        assert strict.passed is False
        assert strict.common_hanzi_coverage == 0.0
        assert len(strict.issues) == 1 and "覆盖率" in strict.issues[0]

        relaxed = assess_text_quality(rare, min_common_hanzi_coverage=0.0)
        assert relaxed.passed is True
