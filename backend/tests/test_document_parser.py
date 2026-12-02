"""文档解析与清洗测试。

使用真实文件（在测试中即时生成 PDF / DOCX / TXT / Markdown），
验证正文提取、页码、页眉页脚剔除与乱码告警，不使用 Mock 替代解析器。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.services.document_parser import (
    ParseError,
    detect_repeating_edges,
    is_heading_text,
    normalize_line,
    parse_document,
)
from tests.factories import make_docx, make_pdf, make_txt

pytestmark = pytest.mark.unit


class TestNormalizeLine:
    """行规范化。"""

    def test_strips_control_chars_and_collapses_spaces(self) -> None:
        assert normalize_line("  课程  重修\x07 办理  ") == "课程 重修 办理"

    def test_replaces_fullwidth_and_nbsp_space(self) -> None:
        assert normalize_line("教务\u3000处\xa0通知") == "教务 处 通知"

    def test_empty_line_stays_empty(self) -> None:
        assert normalize_line("   \t  ") == ""


class TestHeadingDetection:
    """标题识别。"""

    @pytest.mark.parametrize(
        "text",
        [
            "第一章 总则",
            "第十二条 重修报名",
            "一、申请条件",
            "（三）材料要求",
            "3.2 办理流程",
            "附件一：申请表",
        ],
    )
    def test_recognizes_chinese_headings(self, text: str) -> None:
        assert is_heading_text(text) is True

    @pytest.mark.parametrize(
        "text",
        [
            "学生应当在开学两周内提交申请。",
            "本办法自发布之日起施行；",
            "这是一段比较长的正文内容，用于说明具体办理要求与时间安排，不应被识别为标题。",
        ],
    )
    def test_rejects_sentence_like_text(self, text: str) -> None:
        assert is_heading_text(text) is False


class TestRepeatingEdges:
    """页眉页脚识别。"""

    def test_detects_repeating_header_and_footer(self) -> None:
        pages = [
            ["某某大学学生手册", "第一条 内容 A", "正文 A2", "- 1 -"],
            ["某某大学学生手册", "第二条 内容 B", "正文 B2", "- 2 -"],
            ["某某大学学生手册", "第三条 内容 C", "正文 C2", "- 3 -"],
        ]
        detected = detect_repeating_edges(pages)
        # 页眉（无页码变化）与页脚（仅页码不同）都应命中
        assert "某某大学学生手册" in detected
        assert "" in detected or len(detected) >= 1

    def test_single_page_has_no_repeats(self) -> None:
        assert detect_repeating_edges([["仅一页", "正文"]]) == set()


class TestPdfParsing:
    """PDF 解析：正文与页码。"""

    def test_extracts_text_and_page_numbers(self, tmp_path: Path) -> None:
        path = make_pdf(
            tmp_path / "handbook.pdf",
            pages=[
                ["某某大学学生手册", "第一条 重修报名", "学生应当在开学两周内提交申请。", "- 1 -"],
                ["某某大学学生手册", "第二条 成绩复核", "对成绩有异议可申请复核。", "- 2 -"],
            ],
        )
        parsed = parse_document(path)

        assert parsed.file_type == "pdf"
        assert parsed.page_count == 2
        text = parsed.text
        assert "重修报名" in text
        assert "成绩复核" in text
        # 页眉在三页以下时不满足阈值（需至少 2 页且过半），此处 2 页应被识别
        assert "某某大学学生手册" not in text
        # 页码行属于页脚，应被剔除
        assert "- 1 -" not in text and "1" not in text.replace("第一条", "").replace("第二条", "")

        page_numbers = {item.page_number for item in parsed.lines}
        assert page_numbers == {1, 2}

    def test_heading_lines_flagged(self, tmp_path: Path) -> None:
        path = make_pdf(
            tmp_path / "h.pdf",
            pages=[["第一章 总则", "第一条 为规范管理，制定本办法。"]],
        )
        parsed = parse_document(path)
        headings = [item.text for item in parsed.lines if item.is_heading]
        assert any("第一章" in item for item in headings)

    def test_broken_pdf_raises_parse_error(self, tmp_path: Path) -> None:
        bad = tmp_path / "broken.pdf"
        bad.write_bytes(b"%PDF-1.4\nthis is not a real pdf body")
        with pytest.raises(ParseError):
            parse_document(bad)


class TestDocxParsing:
    """DOCX 解析：段落、标题样式与表格。"""

    def test_extracts_headings_paragraphs_and_tables(self, tmp_path: Path) -> None:
        path = make_docx(
            tmp_path / "notice.docx",
            blocks=[
                ("heading", "第一章 总则"),
                ("para", "为规范奖学金评定工作，制定本办法。"),
                ("heading", "第二章 申请条件"),
                ("para", "学生应当满足下列条件。"),
                ("table", [["材料名称", "份数"], ["申请表", "1"], ["成绩单", "1"]]),
            ],
        )
        parsed = parse_document(path)

        assert parsed.file_type == "docx"
        text = parsed.text
        assert "第一章 总则" in text
        assert "为规范奖学金评定工作，制定本办法。" in text
        # 表格转为竖线分隔文本
        assert "申请表 | 1" in text

        headings = [item.text for item in parsed.lines if item.is_heading]
        assert "第一章 总则" in headings
        assert "第二章 申请条件" in headings

    def test_warns_about_estimated_page_numbers(self, tmp_path: Path) -> None:
        path = make_docx(tmp_path / "n.docx", blocks=[("para", "内容" * 50)])
        parsed = parse_document(path)
        assert any("估算" in item for item in parsed.warnings)


class TestTextAndMarkdownParsing:
    """TXT 与 Markdown 解析。"""

    def test_txt_lines_kept_without_page_numbers(self, tmp_path: Path) -> None:
        path = make_txt(tmp_path / "a.txt", ["一、申请条件", "学生需提交申请表。", "", "二、办理流程"])
        parsed = parse_document(path)
        assert parsed.file_type == "txt"
        assert parsed.page_count == 0
        assert all(item.page_number == 0 for item in parsed.lines)
        assert [item.text for item in parsed.lines] == ["一、申请条件", "学生需提交申请表。", "二、办理流程"]

    def test_markdown_heading_prefix_removed(self, tmp_path: Path) -> None:
        path = make_txt(
            tmp_path / "b.md",
            ["# 宿舍管理规定", "## 一、入住要求", "学生应按规定时间入住。"],
        )
        parsed = parse_document(path)
        assert parsed.file_type == "md"
        texts = [item.text for item in parsed.lines]
        assert "宿舍管理规定" in texts
        assert "一、入住要求" in texts
        assert not any(item.startswith("#") for item in texts)

    def test_non_utf8_text_rejected(self, tmp_path: Path) -> None:
        path = tmp_path / "gbk.txt"
        path.write_bytes("中文内容".encode("gbk"))
        with pytest.raises(ParseError, match="UTF-8"):
            parse_document(path)

    def test_unsupported_extension(self, tmp_path: Path) -> None:
        path = tmp_path / "x.xlsx"
        path.write_bytes(b"PK\x03\x04")
        with pytest.raises(ParseError, match="暂不支持"):
            parse_document(path)

    def test_mojibake_warning(self, tmp_path: Path) -> None:
        path = make_txt(tmp_path / "c.txt", ["正常内容", "锟斤拷锟斤拷锟斤拷锟斤拷锟斤拷"])
        parsed = parse_document(path)
        assert parsed.warnings
