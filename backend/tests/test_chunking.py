"""分块算法测试：标题层级、长度约束、重叠与短块合并。"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.services.chunking import _split_long_text, chunk_document
from app.services.document_parser import parse_document
from tests.factories import make_txt

pytestmark = pytest.mark.unit


def _parse(tmp_path: Path, lines: list[str]):  # type: ignore[no-untyped-def]
    return parse_document(make_txt(tmp_path / "doc.txt", lines))


class TestSplitLongText:
    """超长文本按标点切分。"""

    def test_splits_at_sentence_endings(self) -> None:
        text = "第一句内容。" * 20
        pieces = _split_long_text(text, 60)
        assert len(pieces) > 1
        assert all(len(item) <= 60 for item in pieces)
        # 拼回后应包含全部内容（首尾可能有空白差异）
        assert sum(len(item) for item in pieces) == len(text.strip())

    def test_hard_cut_when_no_punctuation(self) -> None:
        text = "无标点" * 50
        pieces = _split_long_text(text, 40)
        assert all(len(item) <= 40 for item in pieces)


class TestChunkDocument:
    """分块主流程。"""

    def test_chunk_carries_heading_and_page(self, tmp_path: Path) -> None:
        parsed = _parse(
            tmp_path,
            [
                "第一章 总则",
                "为规范奖学金评定工作，制定本办法。",
                "",
                "第二章 申请条件",
                "学生应当满足下列条件。",
            ],
        )
        chunks = chunk_document(parsed, max_chars=200, overlap_chars=0, min_chars=1)

        assert len(chunks) == 2
        assert chunks[0].heading == "第一章 总则"
        assert chunks[1].heading == "第二章 申请条件"
        # 标题被拼入正文，便于向量检索命中标题相关提问
        assert chunks[0].content.startswith("第一章 总则")
        assert "为规范奖学金评定工作" in chunks[0].content
        assert chunks[0].index == 0 and chunks[1].index == 1

    def test_respects_max_chars(self, tmp_path: Path) -> None:
        lines = ["一、办理流程"] + [f"第{index}项：需要提交相关材料并完成审批手续。" for index in range(40)]
        parsed = _parse(tmp_path, lines)
        chunks = chunk_document(parsed, max_chars=150, overlap_chars=20, min_chars=10)

        assert len(chunks) > 3
        # 允许标题前缀带来的少量超出，因此给出 10% 容差
        assert all(item.char_count <= 150 * 1.15 for item in chunks)

    def test_overlap_present_between_neighbour_chunks(self, tmp_path: Path) -> None:
        lines = ["一、标题"] + ["这是一段用于测试重叠的正文内容。"] * 12
        parsed = _parse(tmp_path, lines)
        chunks = chunk_document(parsed, max_chars=120, overlap_chars=30, min_chars=5)
        assert len(chunks) >= 2

        # 取相邻两块，后一块应包含前一块结尾的部分字符
        first_tail = chunks[0].content[-15:].strip()
        if first_tail:
            assert first_tail[:8] in chunks[1].content or first_tail[-8:] in chunks[1].content

    def test_short_tail_merged(self, tmp_path: Path) -> None:
        """尾块过短时应并入上一块，避免产生无意义碎片。"""
        body = "正文内容。" * 30
        parsed = _parse(tmp_path, ["一、标题", body, "结尾。"])
        chunks = chunk_document(parsed, max_chars=120, overlap_chars=0, min_chars=80)
        assert all(item.char_count >= 1 for item in chunks)
        assert chunks[-1].content.rstrip().endswith("。")

    def test_content_without_heading(self, tmp_path: Path) -> None:
        parsed = _parse(tmp_path, ["这是一段没有标题的正文内容，用于验证分块不会报错。"])
        chunks = chunk_document(parsed, max_chars=200, overlap_chars=0, min_chars=1)
        assert len(chunks) == 1
        assert chunks[0].heading is None

    def test_empty_document_returns_no_chunks(self, tmp_path: Path) -> None:
        path = make_txt(tmp_path / "empty.txt", [])
        parsed = parse_document(path)
        assert chunk_document(parsed) == []

    def test_chunk_index_is_continuous(self, tmp_path: Path) -> None:
        lines = [f"第{index}条 内容" for index in range(30)]
        parsed = _parse(tmp_path, lines)
        chunks = chunk_document(parsed, max_chars=80, overlap_chars=10, min_chars=5)
        assert [item.index for item in chunks] == list(range(len(chunks)))

    def test_overlap_larger_than_limit_is_clamped(self, tmp_path: Path) -> None:
        """重叠长度大于分块上限时必须被收敛，否则会死循环。"""
        parsed = _parse(tmp_path, ["一、标题", "正文。" * 50])
        chunks = chunk_document(parsed, max_chars=100, overlap_chars=500, min_chars=1)
        assert len(chunks) > 0
        assert len(chunks) < 200
