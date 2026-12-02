"""校园文档解析：PDF / DOCX / TXT / Markdown → 结构化文本。

输出结构（供分块使用）：
- `ParsedLine`：带页码与章节语义的行；
- `ParsedDocument`：全文行、警告信息与统计，并携带**解析引擎**与**文本质量报告**。

清洗能力：
1. 行尾空白、制表符、不可见字符规范化；
2. 连续空行折叠；
3. **重复页眉页脚识别**：把每页首尾若干行作为候选，统计跨页出现频次，
   对出现频次 ≥ 页数一半（且至少 2 页）的候选行判定为页眉/页脚并剔除；
4. 乱码检测：见下。

文本质量闸门（阶段 5.6）
------------------------
原有的 `_check_mojibake` 只检查替换字符 U+FFFD 与私用区字符比例，
对最常见的「编码错配」型乱码既不敏感、也不阻断。现在统一交由
`app.services.text_quality` 评估，并遵循两条硬约束：

- **质量不合格必须阻止索引**：抛出 `TextQualityError`（`ParseError` 子类），
  由 `IndexingService` 记录失败原因，绝不静默写入 Milvus；
- **PDF 走多引擎择优**：`pypdf` 质量不达标时回退 Poppler `pdftotext`，
  见 `app.services.pdf_extractors`。

页码来源：
- PDF：真实页码（按页提取，页序与物理页一致）；
- DOCX / TXT / Markdown：无物理分页，统一记 0（检索结果中不展示页码）。
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from app.core.config import settings
from app.core.logging import get_logger, log_extra
from app.services.pdf_extractors import (
    PdfEngineError,
    PdfQualityError,
    extract_pdf,
)
from app.services.text_quality import (
    TextQualityReport,
    assess_text_quality,
    describe_quality_failure,
    replace_symbol_glyphs,
)

logger = get_logger(__name__)

# 每页参与页眉页脚判定的行数
_EDGE_LINES = 3

# 用于比对页眉页脚时的归一化：去掉页码、纯数字、日期等变化部分
_PAGE_NUMBER_PATTERN = re.compile(
    r"(第\s*\d+\s*页|\d+\s*/\s*\d+|Page\s*\d+|\-\s*\d+\s*\-|共\s*\d+\s*页)",
    re.IGNORECASE,
)
_DIGIT_ONLY = re.compile(r"^\d{1,4}$")
_DATE_LIKE = re.compile(r"\d{4}\s*[-年/]\s*\d{1,2}\s*[-月/]\s*\d{1,2}\s*日?")

# 非法控制字符（保留 \t \n）
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

# 标题识别
_HEADING_NUMBERED = re.compile(
    r"^\s*(第[一二三四五六七八九十百零〇\d]+[章节部分条]|"
    r"[一二三四五六七八九十]+[、.．]|"
    r"[（(][一二三四五六七八九十\d]+[）)]|"
    r"\d+[、.．]\d*[、.．]?\s*|"
    r"[附附]\s*[录件]\s*[一二三四五六七八九十\d]*[:：、.．]?)"
)
_DOCX_HEADING_STYLE = re.compile(r"^(Heading|标题)\s*(\d+)", re.IGNORECASE)


@dataclass
class ParsedLine:
    """解析后的一行文本。"""

    text: str
    page_number: int = 0
    heading: str | None = None
    is_heading: bool = False


@dataclass
class ParsedDocument:
    """解析结果。"""

    lines: list[ParsedLine] = field(default_factory=list)
    page_count: int = 0
    file_type: str = ""
    warnings: list[str] = field(default_factory=list)
    # 解析引擎与质量报告：随索引任务落库，便于复现与审计
    parser_engine: str = ""
    parser_version: str = ""
    quality: TextQualityReport | None = None
    # 解析器附带的额外元数据（如原书页码偏移），供父子文档拆分复用
    metadata: dict = field(default_factory=dict)

    @property
    def char_count(self) -> int:
        return sum(len(item.text) for item in self.lines)

    @property
    def text(self) -> str:
        """拼回纯文本，用于统计与调试。"""
        return "\n".join(item.text for item in self.lines)

    @property
    def quality_score(self) -> float:
        return self.quality.score if self.quality else 1.0

    @property
    def quality_grade(self) -> str:
        return self.quality.grade if self.quality else "ok"

    def add_warning(self, message: str) -> None:
        if message not in self.warnings:
            self.warnings.append(message)


class ParseError(Exception):
    """文档解析失败。"""


class TextQualityError(ParseError):
    """文本提取质量不合格——**必须阻止索引**，不得静默写入向量库。

    作为 `ParseError` 的子类，可直接复用索引服务的失败处理链路。
    """

    def __init__(self, message: str, report: TextQualityReport | None = None) -> None:
        super().__init__(message)
        self.report = report


# =============================================================================
# 文本清洗
# =============================================================================


def normalize_line(text: str) -> str:
    """规范化单行：转换符号字形、去控制字符、统一空白、去首尾空白。"""
    # 符号字体的私用区字形（复选框/项目符号）先转成可读符号，
    # 再进入索引，否则检索与引用里会出现不可读字符
    converted, _ = replace_symbol_glyphs(text)
    cleaned = _CONTROL_CHARS.sub("", converted)
    cleaned = cleaned.replace("\u3000", " ").replace("\xa0", " ")
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    return cleaned.strip()


def is_page_number_line(text: str) -> bool:
    """判断一行是否为「纯页码」行。

    覆盖常见排版：`1`、`- 1 -`、`第 1 页`、`1 / 10`、`共 10 页`、`Page 1`。
    这类行剥离页码后归一化键为空，若不单独处理会被误当作正文保留。
    """
    stripped = text.strip()
    if not stripped:
        return True
    if _DIGIT_ONLY.fullmatch(stripped):
        return True
    remainder = _PAGE_NUMBER_PATTERN.sub("", stripped)
    remainder = re.sub(r"[\s\-—_·.、|/\\]+", "", remainder)
    return remainder == ""


def _footer_key(text: str) -> str:
    """生成页眉页脚比对键：剥离页码、日期等每页变化的部分。"""
    key = _PAGE_NUMBER_PATTERN.sub("", text)
    key = _DATE_LIKE.sub("", key)
    key = _DIGIT_ONLY.sub("", key)
    key = re.sub(r"[\s\-—_·.、]+", "", key)
    return key


def detect_repeating_edges(pages: list[list[str]], edge_lines: int = _EDGE_LINES) -> set[str]:
    """识别跨页重复的页眉页脚。

    返回需要剔除的**归一化键**集合。判定规则：
    - 同一候选在至少 2 页出现，且出现次数 ≥ 页数的一半；
    - 仅长度 ≥ 2 的键进入集合，用于匹配重复页眉（如校名、文件名）；
    - 纯页码行不依赖本集合，由 `clean_pages` 单独剔除。
    """
    if len(pages) < 2:
        return set()

    counter: Counter[str] = Counter()
    for lines in pages:
        candidates = {_footer_key(item) for item in lines[:edge_lines] if _footer_key(item)}
        candidates |= {_footer_key(item) for item in lines[-edge_lines:] if _footer_key(item)}
        for key in candidates:
            counter[key] += 1

    threshold = max(2, len(pages) // 2)
    detected = {key for key, count in counter.items() if count >= threshold and len(key) >= 2}

    if detected:
        logger.debug("检测到重复页眉页脚", extra=log_extra(count=len(detected)))
    return detected


def clean_pages(pages: list[list[str]], *, edge_lines: int = _EDGE_LINES) -> list[list[str]]:
    """对分页文本执行清洗：去页眉页脚、去纯页码行、去空行。"""
    normalized_pages = [[normalize_line(item) for item in page] for page in pages]
    repeating = detect_repeating_edges(normalized_pages, edge_lines=edge_lines)

    cleaned: list[list[str]] = []
    for lines in normalized_pages:
        kept: list[str] = []
        total = len(lines)
        for index, text in enumerate(lines):
            if not text:
                continue
            is_edge = index < edge_lines or index >= total - edge_lines
            if not is_edge:
                kept.append(text)
                continue
            # 边缘区域：剔除重复页眉页脚与纯页码行
            if is_page_number_line(text) or _footer_key(text) in repeating:
                continue
            kept.append(text)
        cleaned.append(kept)
    return cleaned


def _worst_report(attempts) -> TextQualityReport | None:
    """从引擎尝试中挑出最具代表性（分数最低）的质量报告，用于失败说明。"""
    reports = [item.quality for item in attempts if item.quality is not None]
    if not reports:
        return None
    return min(reports, key=lambda item: item.score)


def _apply_quality_gate(
    result: ParsedDocument,
    *,
    expected_titles: list[str] | None = None,
) -> None:
    """评估最终文本质量：写入解析结果，不合格时抛 `TextQualityError`。

    **这是「不允许把乱码静默写入 Milvus」的执行点**——只要质量不合格，
    索引流程就会失败并把原因写进文档与索引任务记录。
    """
    if not settings.pdf_text_quality_enabled:
        result.add_warning("文本质量闸门已关闭（PDF_TEXT_QUALITY_ENABLED=false），存在乱码入库风险")
        return

    # 完全空白的文本不属于「乱码」，保留既有的「未提取到内容」处理路径：
    # 索引服务会以更明确的提示拒绝（可能是扫描件或空文件），错误信息更贴合原因。
    if not result.text.strip():
        return

    report = assess_text_quality(
        result.text,
        expected_titles=expected_titles,
        min_common_hanzi_coverage=settings.pdf_min_common_hanzi_coverage,
        warn_common_hanzi_coverage=settings.pdf_warn_common_hanzi_coverage,
        max_replacement_ratio=settings.pdf_max_replacement_ratio,
        max_pua_ratio=settings.pdf_max_pua_ratio,
        max_foreign_letter_ratio=settings.pdf_max_foreign_letter_ratio,
        min_cjk_chars=settings.pdf_min_cjk_chars_for_check,
        min_cjk_ratio=settings.pdf_min_cjk_ratio_for_check,
    )
    result.quality = report

    for item in report.warnings:
        result.add_warning(item)

    if not report.passed:
        logger.error(
            "文本质量不合格，阻止索引",
            extra=log_extra(file_type=result.file_type, quality=report.summary()),
        )
        raise TextQualityError(f"{describe_quality_failure(report)}", report)


# =============================================================================
# 标题识别
# =============================================================================


def is_heading_text(text: str) -> bool:
    """按文本模式判断是否为标题行。"""
    if not text or len(text) > 60:
        return False
    # 结尾不应是句号等句子终止符
    if text.endswith(("。", "；", "，", ".", ";", ",")):
        return False
    return bool(_HEADING_NUMBERED.match(text))


def docx_heading_level(style_name: str | None) -> int | None:
    """从 DOCX 段落样式名解析标题级别。"""
    if not style_name:
        return None
    matched = _DOCX_HEADING_STYLE.match(style_name.strip())
    if matched:
        try:
            return int(matched.group(2))
        except (IndexError, ValueError):
            return 1
    return None


# =============================================================================
# 各格式解析
# =============================================================================


def parse_pdf(path: Path) -> ParsedDocument:
    """解析 PDF：多引擎择优提取 → 质量闸门 → 保留真实页码。

    提取阶段（含引擎择优与质量阻断）委托给 `app.services.pdf_extractors`，
    本函数只负责把页文本转成带页码与标题标记的行，并复用既有的页眉页脚清洗。
    """
    result = ParsedDocument(file_type="pdf")

    try:
        extraction = extract_pdf(path)
    except PdfQualityError as exc:
        # 质量不合格：转为 ParseError 子类，索引流程会记录失败原因并中止
        raise TextQualityError(str(exc), _worst_report(exc.attempts)) from exc
    except PdfEngineError as exc:
        raise ParseError(str(exc)) from exc
    except Exception as exc:
        raise ParseError(f"PDF 解析失败：{type(exc).__name__}: {exc}") from exc

    result.parser_engine = extraction.engine
    result.parser_version = extraction.engine_version
    result.quality = extraction.quality
    result.page_count = extraction.page_count
    for item in extraction.warnings:
        result.add_warning(item)

    raw_pages = [page.splitlines() or [] for page in extraction.pages]
    cleaned_pages = clean_pages(raw_pages)

    for page_index, lines in enumerate(cleaned_pages, start=1):
        for text in lines:
            result.lines.append(
                ParsedLine(
                    text=text,
                    page_number=page_index,
                    is_heading=is_heading_text(text),
                )
            )

    if not result.lines:
        result.add_warning("未提取到任何文本，可能是扫描版 PDF（需 OCR，当前版本不支持）")

    return result


def parse_docx(path: Path) -> ParsedDocument:
    """解析 DOCX，按文档顺序遍历段落与表格，保留标题层级。"""
    from docx import Document as DocxDocument
    from docx.oxml.ns import qn
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    result = ParsedDocument(file_type="docx")
    try:
        document = DocxDocument(str(path))
        body = document.element.body

        raw_blocks: list[tuple[str, int | None]] = []
        for child in body.iterchildren():
            if child.tag == qn("w:p"):
                paragraph = Paragraph(child, document)
                text = normalize_line(paragraph.text)
                if not text:
                    continue
                style_name = paragraph.style.name if paragraph.style is not None else ""
                raw_blocks.append((text, docx_heading_level(style_name)))
            elif child.tag == qn("w:tbl"):
                table = Table(child, document)
                for row in table.rows:
                    cells = [normalize_line(cell.text) for cell in row.cells]
                    # 去掉整行为空的表格行
                    if any(cells):
                        raw_blocks.append((" | ".join(cells), None))

        # DOCX 无物理页码：按内容长度估算页码，便于引用时给出大致位置
        estimated_page = 1
        chars_on_page = 0
        chars_per_page = 1800

        for text, level in raw_blocks:
            if level is None and is_heading_text(text):
                level = 1
            result.lines.append(
                ParsedLine(
                    text=text,
                    page_number=estimated_page,
                    is_heading=level is not None,
                    heading=text if level is not None else None,
                )
            )
            chars_on_page += len(text)
            if chars_on_page >= chars_per_page:
                estimated_page += 1
                chars_on_page = 0

        result.page_count = estimated_page if result.lines else 0
        if result.lines:
            result.add_warning("DOCX 无物理分页，页码为按内容长度估算值，仅供定位参考")
    except ParseError:
        raise
    except Exception as exc:
        raise ParseError(f"DOCX 解析失败：{type(exc).__name__}: {exc}") from exc

    if not result.lines:
        result.add_warning("文档内容为空")

    result.parser_engine = "python-docx"
    try:
        import importlib.metadata

        result.parser_version = importlib.metadata.version("python-docx")
    except Exception:  # pragma: no cover - 依赖元数据缺失
        result.parser_version = "unknown"

    _apply_quality_gate(result)
    return result


def parse_plain_text(path: Path) -> ParsedDocument:
    """解析 TXT / Markdown。"""
    result = ParsedDocument(file_type=path.suffix.lstrip(".").lower() or "txt")
    try:
        raw = path.read_bytes()
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ParseError("文本文件不是 UTF-8 编码，请转码后重新上传") from exc
    except Exception as exc:
        raise ParseError(f"文本读取失败：{type(exc).__name__}: {exc}") from exc

    is_markdown = result.file_type in ("md", "markdown")
    lines: list[str] = []
    for raw_line in text.splitlines():
        if is_markdown:
            # Markdown 标题去掉 # 前缀但保留层级语义
            stripped = raw_line.lstrip()
            if stripped.startswith("#"):
                content = normalize_line(stripped.lstrip("#").strip())
                if content:
                    lines.append(f"{content}")
                continue
        lines.append(normalize_line(raw_line))

    result.lines = [
        ParsedLine(text=item, page_number=0, is_heading=is_heading_text(item)) for item in lines if item
    ]
    result.page_count = 0
    if not result.lines:
        result.add_warning("文件内容为空")

    result.parser_engine = "builtin-text"
    result.parser_version = "1"
    _apply_quality_gate(result)
    return result


_PARSERS = {
    ".pdf": parse_pdf,
    ".docx": parse_docx,
    ".txt": parse_plain_text,
    ".md": parse_plain_text,
    ".markdown": parse_plain_text,
    ".html": parse_plain_text,
    ".htm": parse_plain_text,
}


def parse_document(path: Path) -> ParsedDocument:
    """按扩展名选择解析器。"""
    extension = path.suffix.lower()
    parser = _PARSERS.get(extension)
    if parser is None:
        raise ParseError(f"暂不支持解析 {extension} 格式")

    logger.info("开始解析文档", extra=log_extra(path=path.name, extension=extension))
    result = parser(path)
    logger.info(
        "文档解析完成",
        extra=log_extra(
            path=path.name,
            engine=result.parser_engine,
            engine_version=result.parser_version,
            lines=len(result.lines),
            pages=result.page_count,
            chars=result.char_count,
            quality_grade=result.quality_grade,
            quality_score=round(result.quality_score, 4),
            warnings=len(result.warnings),
        ),
    )
    return result
