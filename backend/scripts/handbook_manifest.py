"""《学生手册（2026年版）》拆分清单：加载、校验与生成（阶段 5.6）。

为什么需要单独的清单模块
------------------------
学生手册是 67 份独立规章的汇编。入库必须做到**可复核**：

1. 页码、标题、分类、处理方式全部来自一份版本化清单，而不是散落在代码里；
2. 清单必须能用**原 PDF 自带的目录**逐项校验（标题与起始印刷页必须完全一致）；
3. 清单还要能与《学生手册知识库拆分与智能体规划》文档的表格对照，
   一旦两者不一致，**以原 PDF 为准**，并把差异显式报告出来。

页码约定
--------
- `print_page_*`：书本目录标注的**印刷页码**（闭区间）；
- `pdf_page_*`：原始 352 页 PDF 中的**物理页码**（闭区间）；
- 本书实测固定换算：`PDF 物理页 = 印刷页 + PAGE_OFFSET`（`PAGE_OFFSET = 8`）。

处理方式
--------
- `index`：拆分为子文档并入向量库（65 项）；
- `archive`：仅归档父文档中的页码范围，不拆分、不向量化（末尾 2 项：
  《高校思想政治工作质量提升工程实施纲要》与国家部委等上级文件目录）。
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from app.core.logging import get_logger, log_extra

logger = get_logger(__name__)

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

SOURCE_TITLE = "学生手册（2026年版）"
HANDBOOK_EDITION = "2026"
SOURCE_FILE_NAME = "学生手册（2026年版）(4)(1).pdf"
#: PDF 物理页 = 印刷页 + 本偏移（实测：PDF 第 9 页为印刷页 1，第 10 页为印刷页 2）
PAGE_OFFSET = 8
#: 目录所在的 PDF 物理页（1 基，含首尾）
TOC_PDF_PAGES: tuple[int, ...] = (5, 6, 7, 8)
#: 目录中会出现、但不是独立条目的行
TOC_SECTION_HEADINGS = ("第一部分 学校文件", "第二部分 安全防范须知")
#: 默认清单文件位置（相对 backend/）
DEFAULT_MANIFEST_PATH = Path("data") / "handbook" / "handbook_2026_manifest.json"

CATEGORY_ARCHIVE = "archive"


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ManifestItem:
    """清单中的一份独立规章。"""

    no: int
    title: str
    print_page_start: int
    print_page_end: int
    pdf_page_start: int
    pdf_page_end: int
    category: str
    action: str = "index"
    department: str | None = None
    doc_number: str | None = None
    effective_status: str = "draft"
    note: str = ""

    @property
    def page_count(self) -> int:
        """闭区间页数。"""
        return self.print_page_end - self.print_page_start + 1

    @property
    def pdf_page_count(self) -> int:
        return self.pdf_page_end - self.pdf_page_start + 1

    @property
    def is_indexable(self) -> bool:
        return self.action == "index"

    @property
    def safe_file_stem(self) -> str:
        """子 PDF 文件名（不含扩展名）：序号 + 清理后的标题。

        清理规则：去掉文件系统非法字符与空白，保留中文与括号，长度上限 80。
        """
        cleaned = re.sub(r'[\\/:*?"<>|\s]+', "", self.title)
        return f"{self.no:02d}_{cleaned[:80]}"

    def to_dict(self) -> dict:
        return {
            "no": self.no,
            "title": self.title,
            "print_page_start": self.print_page_start,
            "print_page_end": self.print_page_end,
            "pdf_page_start": self.pdf_page_start,
            "pdf_page_end": self.pdf_page_end,
            "category": self.category,
            "action": self.action,
            "department": self.department,
            "doc_number": self.doc_number,
            "effective_status": self.effective_status,
            "note": self.note,
        }


@dataclass
class HandbookManifest:
    """整份清单及其可复核元数据。"""

    source_title: str
    handbook_edition: str
    source_file: str
    source_sha256: str
    source_pdf_pages: int
    page_offset: int
    items: list[ManifestItem] = field(default_factory=list)
    #: 需要人工确认的字段（工具不猜测发布日期与归口部门）
    needs_human_review: list[str] = field(default_factory=list)
    reference: str = ""

    @property
    def indexable_items(self) -> list[ManifestItem]:
        return [item for item in self.items if item.is_indexable]

    @property
    def archived_items(self) -> list[ManifestItem]:
        return [item for item in self.items if not item.is_indexable]

    def by_no(self) -> dict[int, ManifestItem]:
        return {item.no: item for item in self.items}

    def select(self, numbers: list[int] | None = None, *, only_indexable: bool = True) -> list[ManifestItem]:
        """按序号选取条目；未指定时返回全部（默认排除仅归档项）。"""
        items = self.items
        if numbers:
            wanted = set(numbers)
            items = [item for item in items if item.no in wanted]
        elif only_indexable:
            items = self.indexable_items
        return list(items)

    def to_dict(self) -> dict:
        return {
            "source_title": self.source_title,
            "handbook_edition": self.handbook_edition,
            "source_file": self.source_file,
            "source_sha256": self.source_sha256,
            "source_pdf_pages": self.source_pdf_pages,
            "page_offset": self.page_offset,
            "reference": self.reference,
            "needs_human_review": list(self.needs_human_review),
            "items": [item.to_dict() for item in self.items],
        }


@dataclass
class ManifestDiff:
    """清单与原 PDF 目录的逐项差异。"""

    missing_in_pdf: list[int] = field(default_factory=list)
    missing_in_manifest: list[int] = field(default_factory=list)
    title_mismatch: list[tuple[int, str, str]] = field(default_factory=list)
    page_mismatch: list[tuple[int, int, int]] = field(default_factory=list)
    range_mismatch: list[tuple[int, int, int]] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not (
            self.missing_in_pdf
            or self.missing_in_manifest
            or self.title_mismatch
            or self.page_mismatch
            or self.range_mismatch
        )

    def describe(self) -> list[str]:
        lines: list[str] = []
        for no in self.missing_in_pdf:
            lines.append(f"#{no} 清单中有、原 PDF 目录中没有")
        for no in self.missing_in_manifest:
            lines.append(f"#{no} 原 PDF 目录中有、清单中缺失")
        for no, expected, actual in self.title_mismatch:
            lines.append(f"#{no} 标题不一致：清单「{expected}」/ PDF「{actual}」")
        for no, expected, actual in self.page_mismatch:
            lines.append(f"#{no} 起始印刷页不一致：清单 {expected} / PDF {actual}")
        for no, expected, actual in self.range_mismatch:
            lines.append(f"#{no} 闭区间页尾不一致：清单 {expected} / PDF 推算 {actual}")
        return lines


# ---------------------------------------------------------------------------
# 载入与保存
# ---------------------------------------------------------------------------


def file_sha256(path: Path) -> str:
    """计算文件 SHA-256（分块读取，避免大文件占内存）。"""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def load_manifest(path: Path) -> HandbookManifest:
    """从 JSON 载入清单。"""
    payload = json.loads(path.read_text(encoding="utf-8"))
    items = [
        ManifestItem(
            no=int(raw["no"]),
            title=str(raw["title"]),
            print_page_start=int(raw["print_page_start"]),
            print_page_end=int(raw["print_page_end"]),
            pdf_page_start=int(raw["pdf_page_start"]),
            pdf_page_end=int(raw["pdf_page_end"]),
            category=str(raw["category"]),
            action=str(raw.get("action", "index")),
            department=raw.get("department"),
            doc_number=raw.get("doc_number"),
            effective_status=str(raw.get("effective_status", "draft")),
            note=str(raw.get("note", "")),
        )
        for raw in payload.get("items", [])
    ]
    return HandbookManifest(
        source_title=str(payload.get("source_title", SOURCE_TITLE)),
        handbook_edition=str(payload.get("handbook_edition", HANDBOOK_EDITION)),
        source_file=str(payload.get("source_file", SOURCE_FILE_NAME)),
        source_sha256=str(payload.get("source_sha256", "")),
        source_pdf_pages=int(payload.get("source_pdf_pages", 0)),
        page_offset=int(payload.get("page_offset", PAGE_OFFSET)),
        items=items,
        needs_human_review=list(payload.get("needs_human_review", [])),
        reference=str(payload.get("reference", "")),
    )


def save_manifest(manifest: HandbookManifest, path: Path) -> None:
    """写出清单 JSON（UTF-8、缩进 1，便于人工 diff 复核）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(manifest.to_dict(), ensure_ascii=False, indent=1) + "\n",
        encoding="utf-8",
    )


# ---------------------------------------------------------------------------
# 从原 PDF 目录生成 / 校验
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TocItem:
    """目录中的一行条目。"""

    title: str
    print_page: int


def extract_toc_items(pdf_path: Path, *, toc_pages: tuple[int, ...] = TOC_PDF_PAGES) -> list[TocItem]:
    """从原 PDF 的目录页提取「标题 + 印刷页码」。

    目录行可能跨页折行，因此把以机构名或文种名开头的行视为新条目的开始，
    其余行并入上一条目。
    """
    from pypdf import PdfReader

    reader = PdfReader(str(pdf_path))
    lines: list[str] = []
    for page_number in toc_pages:
        if page_number > len(reader.pages):
            continue
        text = reader.pages[page_number - 1].extract_text() or ""
        for raw in text.splitlines():
            cleaned = raw.strip()
            if cleaned and not cleaned.startswith("目"):
                lines.append(cleaned)

    merged: list[str] = []
    for line in lines:
        if line in TOC_SECTION_HEADINGS or (line.startswith("第") and "部分" in line[:6]):
            continue
        if re.match(r"^(珠海科技学院|高校|国家|关于)", line):
            merged.append(line)
        elif merged:
            merged[-1] += line

    items: list[TocItem] = []
    for line in merged:
        matched = re.match(r"^(.*?)[.．\u2026\u00b7\s]+(\d{1,3})$", line)
        if not matched:
            logger.warning("目录行无法解析出页码，已跳过", extra=log_extra(line=line[:60]))
            continue
        items.append(TocItem(title=matched.group(1).strip(), print_page=int(matched.group(2))))
    return items


def compare_with_toc(manifest: HandbookManifest, pdf_path: Path) -> ManifestDiff:
    """逐项比对清单与**原 PDF 目录**（标题、起始印刷页、闭区间页尾）。"""
    toc = extract_toc_items(pdf_path)
    diff = ManifestDiff()

    if len(toc) != len(manifest.items):
        logger.warning(
            "目录条目数与清单条目数不一致",
            extra=log_extra(toc=len(toc), manifest=len(manifest.items)),
        )

    by_no = manifest.by_no()
    for index, entry in enumerate(toc, start=1):
        item = by_no.get(index)
        if item is None:
            diff.missing_in_manifest.append(index)
            continue
        if item.title != entry.title:
            diff.title_mismatch.append((index, item.title, entry.title))
        if item.print_page_start != entry.print_page:
            diff.page_mismatch.append((index, item.print_page_start, entry.print_page))

    for no in by_no:
        if no > len(toc):
            diff.missing_in_pdf.append(no)

    for index, item in enumerate(manifest.items):
        if index + 1 < len(manifest.items):
            expected_end = manifest.items[index + 1].print_page_start - 1
        else:
            expected_end = item.print_page_end
        if item.print_page_end != expected_end:
            diff.range_mismatch.append((item.no, item.print_page_end, expected_end))

    return diff


def build_manifest_from_toc(
    pdf_path: Path,
    *,
    categories: dict[int, str],
    archive_numbers: set[int],
    departments: dict[int, str] | None = None,
    reference: str = "",
) -> HandbookManifest:
    """按原 PDF 目录生成清单；分类与归档项由调用方给定。

    页码闭区间的页尾按「下一条目起始页 - 1」推算，最后一项沿用目录页码。
    """
    toc = extract_toc_items(pdf_path)
    from pypdf import PdfReader

    total_pages = len(PdfReader(str(pdf_path)).pages)
    departments = departments or {}

    items: list[ManifestItem] = []
    for index, entry in enumerate(toc):
        if index + 1 < len(toc):
            print_end = toc[index + 1].print_page - 1
        else:
            print_end = total_pages - PAGE_OFFSET
        no = index + 1
        action = "archive" if no in archive_numbers else "index"
        items.append(
            ManifestItem(
                no=no,
                title=entry.title,
                print_page_start=entry.print_page,
                print_page_end=print_end,
                pdf_page_start=entry.print_page + PAGE_OFFSET,
                pdf_page_end=print_end + PAGE_OFFSET,
                category=categories.get(no, CATEGORY_ARCHIVE if action == "archive" else "common"),
                action=action,
                department=departments.get(no),
                note="仅归档，不向量化" if action == "archive" else "",
            )
        )

    return HandbookManifest(
        source_title=SOURCE_TITLE,
        handbook_edition=HANDBOOK_EDITION,
        source_file=pdf_path.name,
        source_sha256=file_sha256(pdf_path),
        source_pdf_pages=total_pages,
        page_offset=PAGE_OFFSET,
        items=items,
        needs_human_review=[
            "发布日期（published_at）：原 PDF 未统一标注，需按文号或学校发文核实",
            "归口部门（department）：目录未标注，建议按业务归口补齐后再由管理端确认",
            "生效状态（effective_status）：导入一律为 draft，需人工确认后逐个改为 effective",
            "序号 66《高校思想政治工作质量提升工程实施纲要》为上级文件，是否参与问答需人工决定",
            "序号 67《国家部委等上级文件目录》仅为目录，不向量化",
        ],
        reference=reference,
    )


__all__ = [
    "CATEGORY_ARCHIVE",
    "DEFAULT_MANIFEST_PATH",
    "HANDBOOK_EDITION",
    "PAGE_OFFSET",
    "SOURCE_FILE_NAME",
    "SOURCE_TITLE",
    "TOC_PDF_PAGES",
    "HandbookManifest",
    "ManifestDiff",
    "ManifestItem",
    "TocItem",
    "build_manifest_from_toc",
    "compare_with_toc",
    "extract_toc_items",
    "file_sha256",
    "load_manifest",
    "save_manifest",
]
