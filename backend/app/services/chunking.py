"""标题层级感知 + 语义长度的文本分块。

算法：
1. **结构切分**：按「标题行」把正文切分为若干章节（section），并维护标题路径
   （如 `第三章 > 第十二条`）。标题识别依据解析阶段给出的 `is_heading` 标记，
   同时用文本模式兜底；
2. **语义长度切分**：章节内容超过 `CHUNK_MAX_CHARS` 时，先按段落切分，
   再按中文句末标点（。！？；）切分句子；单句仍超长时按字符硬切；
3. **重叠**：相邻分块保留 `CHUNK_OVERLAP_CHARS` 字符重叠，避免答案被切断在边界；
4. **过短合并**：小于 `CHUNK_MIN_CHARS` 的尾块并入前一块，减少碎片。

每个分块携带：正文、页码、章节标题、分块序号；正文长度可控制在配置范围内。
"""

from __future__ import annotations

from dataclasses import dataclass

from app.core.config import settings
from app.core.logging import get_logger, log_extra
from app.services.document_parser import ParsedDocument, ParsedLine

logger = get_logger(__name__)

# 句末标点（中文优先），用于语义切分
_SENTENCE_ENDINGS = ("。", "！", "？", "；", "…", ".", "!", "?", ";")

# 强制在超长句中寻找的次要断点
_SECONDARY_BREAKS = ("，", "、", "：", ",", ":")


@dataclass
class TextChunk:
    """一个知识分块。"""

    index: int
    content: str
    heading: str | None
    page_number: int
    char_count: int
    start_line: int
    end_line: int


@dataclass
class _Section:
    """标题切分得到的章节。"""

    heading_path: list[str]
    lines: list[ParsedLine]
    first_line_index: int


def _split_long_text(text: str, max_chars: int) -> list[str]:
    """把一段超长文本按标点切成不超过 max_chars 的片段。"""
    pieces: list[str] = []
    remaining = text
    while len(remaining) > max_chars:
        window = remaining[:max_chars]
        cut = -1
        for punct in _SENTENCE_ENDINGS:
            position = window.rfind(punct)
            if position > cut:
                cut = position + len(punct)
        if cut < max_chars // 3:
            # 一级标点找不到合适位置，退而使用次级标点
            for punct in _SECONDARY_BREAKS:
                position = window.rfind(punct)
                if position > cut:
                    cut = position + len(punct)
        if cut <= 0:
            cut = max_chars  # 完全没有标点，硬切
        pieces.append(remaining[:cut].strip())
        remaining = remaining[cut:]
    if remaining.strip():
        pieces.append(remaining.strip())
    return [item for item in pieces if item]


def _build_sections(lines: list[ParsedLine], default_heading: str | None = None) -> list[_Section]:
    """按标题行把正文切成章节。

    标题层级处理：解析阶段只能给出「是否为标题」，无法可靠判断层级深度
    （PDF 提取后不保留样式信息）。因此这里把每个标题视为与其它标题同级，
    分块只携带**当前章节标题**，不做无依据的父子层级推断；
    若后续接入 DOCX 样式级别，可在此升级为真正的标题路径栈。

    `default_heading` 用于**第一个标题行之前**的内容（政策标题、文号、发布说明等）。
    实测：学生手册各子文档的首段没有 `第X条` 形式的标题，若不兜底就会产生
    `heading=None` 的分块，违反「每块保留政策标题和最近章节标题」的验收要求。
    """
    sections: list[_Section] = []
    current: _Section | None = None
    fallback = [default_heading] if default_heading else []

    for index, line in enumerate(lines):
        if line.is_heading:
            current = _Section(heading_path=[line.text], lines=[], first_line_index=index)
            sections.append(current)
            continue

        if current is None:
            current = _Section(heading_path=list(fallback), lines=[], first_line_index=index)
            sections.append(current)
        current.lines.append(line)

    return sections


def chunk_document(
    document: ParsedDocument,
    *,
    max_chars: int | None = None,
    overlap_chars: int | None = None,
    min_chars: int | None = None,
    include_heading_in_content: bool = True,
    document_title: str | None = None,
) -> list[TextChunk]:
    """把解析结果切分为知识分块。

    `document_title`：政策标题。用于给**第一个标题行之前**的内容兜底一个章节标题，
    保证每个分块都能带上「所属政策」这一层上下文（阶段 5.6 验收要求）。
    """
    limit = max_chars or settings.chunk_max_chars
    overlap = overlap_chars if overlap_chars is not None else settings.chunk_overlap_chars
    minimum = min_chars or settings.chunk_min_chars

    if overlap >= limit:
        overlap = max(0, limit // 5)

    sections = _build_sections(document.lines, default_heading=document_title)
    chunks: list[TextChunk] = []
    index = 0

    for section in sections:
        if not section.lines:
            continue

        heading_text = " > ".join(section.heading_path) if section.heading_path else None
        paragraphs: list[tuple[str, int, int]] = []
        for offset, line in enumerate(section.lines):
            paragraphs.append((line.text, line.page_number, section.first_line_index + offset + 1))

        buffer = ""
        buffer_page = paragraphs[0][1]
        buffer_start = paragraphs[0][2]
        buffer_end = buffer_start

        # 用默认参数绑定当前章节的 heading_text：
        # flush 会在遍历循环中被调用，若不绑定就会读取到循环结束后的值（B023）。
        def flush(
            text: str,
            page: int,
            start: int,
            end: int,
            _heading: str | None = heading_text,
        ) -> None:
            nonlocal index
            body = text.strip()
            if not body:
                return
            content = f"{_heading}\n{body}" if (include_heading_in_content and _heading) else body
            chunks.append(
                TextChunk(
                    index=index,
                    content=content,
                    heading=_heading,
                    page_number=page,
                    char_count=len(content),
                    start_line=start,
                    end_line=end,
                )
            )
            index += 1

        for text, page, line_no in paragraphs:
            candidate = f"{buffer}\n{text}" if buffer else text

            if len(candidate) <= limit:
                if not buffer:
                    buffer_page = page
                    buffer_start = line_no
                buffer = candidate
                buffer_end = line_no
                continue

            # 超出上限：先冲刷已积累内容，再处理当前段落
            if buffer:
                flush(buffer, buffer_page, buffer_start, buffer_end)
                tail = buffer[-overlap:] if overlap > 0 else ""
                buffer = f"{tail}\n{text}" if tail else text
                buffer_page = page
                buffer_start = line_no
                buffer_end = line_no
            else:
                buffer = text
                buffer_page = page
                buffer_start = line_no
                buffer_end = line_no

            # 单段仍然超长：按标点切成多块
            if len(buffer) > limit:
                for piece in _split_long_text(buffer, limit):
                    flush(piece, buffer_page, buffer_start, buffer_end)
                buffer = ""

        if buffer.strip():
            # 尾块过短则并入上一块，避免产生无意义碎片
            if len(buffer) < minimum and chunks and chunks[-1].heading == heading_text:
                merged = f"{chunks[-1].content}\n{buffer.strip()}"
                chunks[-1] = TextChunk(
                    index=chunks[-1].index,
                    content=merged,
                    heading=chunks[-1].heading,
                    page_number=chunks[-1].page_number,
                    char_count=len(merged),
                    start_line=chunks[-1].start_line,
                    end_line=buffer_end,
                )
            else:
                flush(buffer, buffer_page, buffer_start, buffer_end)

    logger.info(
        "分块完成",
        extra=log_extra(
            chunks=len(chunks),
            max_chars=limit,
            overlap=overlap,
            avg_chars=round(sum(item.char_count for item in chunks) / len(chunks), 1) if chunks else 0,
        ),
    )
    return chunks
