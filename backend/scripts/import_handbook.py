"""学生手册批量拆分与导入工具（阶段 5.6 步骤 4）。

它做什么
--------
读取版本化清单（`data/handbook/handbook_2026_manifest.json`），把整本
《学生手册（2026年版）》按**独立规章**拆分并导入知识库：

1. 校验父 PDF 的 SHA-256，避免拿错版本；
2. 按清单页码范围拆出子 PDF（`storage/handbook/<edition>/NN_标题.pdf`）；
3. 用项目既有的解析链路（pypdf 主引擎 + Poppler 回退 + 文本质量闸门）
   提取分页文本；质量不合格的条目**直接判失败**，不会以乱码入库；
4. 自动提取文号，并把「自动识别的标题」与清单标题比对，不一致时给出告警
   （清单标题来自原 PDF 目录，是权威值，不会被自动结果覆盖）；
5. 按现有 800 字 / 120 字重叠规则分块；
6. 先写 MySQL 文档与分块，再写 BGE-M3 向量与 Milvus；
7. **全部文档一律 `draft`**，不会自动置为「生效中」；
8. 输出逐项报告（成功 / 跳过 / 失败、分块数、向量数、页码映射、质量分）。

可重复运行
----------
- 以 `(父文档, 清单序号)` 去重：已导入且未指定 `--force` 的条目判为 `skipped`；
- 父文档按 SHA-256 去重，重复运行不会产生第二份父记录；
- 子 PDF 已存在且内容一致时不再重写；
- 单条失败不影响其余条目，失败项可用 `--retry-failed` 或 `--only` 单独重跑。

安全边界
--------
- **不修改、不移动原始学生手册 PDF**；父文档记录指向 `storage/` 下的只读副本；
- 末尾 2 项只建归档记录（`ingest_action=archive`、`effective_status=disabled`），
  `IndexingService` 会拒绝为归档记录建立向量索引。

用法
----
    # 试运行 5 份（不写库、不写向量）
    python -m scripts.import_handbook --only 1,9,22,45,55 --dry-run

    # 正式导入 5 份
    python -m scripts.import_handbook --only 1,9,22,45,55

    # 导入全部 65 份可问答条目
    python -m scripts.import_handbook

    # 依据上次报告重试失败项
    python -m scripts.import_handbook --retry-failed
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:  # pragma: no cover - 直接运行时需要
    sys.path.insert(0, str(BACKEND_DIR))

from app.core.config import settings  # noqa: E402
from app.core.database import SessionLocal  # noqa: E402
from app.core.logging import get_logger, log_extra, setup_logging  # noqa: E402
from app.models.document import (  # noqa: E402
    Document,
    DocumentVersion,
    EffectiveStatus,
    IndexStatus,
    IngestAction,
)
from app.models.identity import User  # noqa: E402
from app.repositories.document_repo import DocumentRepository  # noqa: E402
from app.repositories.user_repo import UserRepository  # noqa: E402
from app.services.chunking import chunk_document  # noqa: E402
from app.services.document_parser import ParseError, parse_document  # noqa: E402
from app.services.indexing_service import IndexingService  # noqa: E402
from scripts.handbook_manifest import (  # noqa: E402
    DEFAULT_MANIFEST_PATH,
    SOURCE_FILE_NAME,
    HandbookManifest,
    ManifestItem,
    file_sha256,
    load_manifest,
)

logger = get_logger(__name__)

PROJECT_ROOT = BACKEND_DIR.parent


def _default_output_dir() -> tuple[Path, Path]:
    """默认输出目录：仓库里用 `docs/`，容器里回退到可写的 storage/。

    详见 `scripts/doc_paths.py`：容器内 PROJECT_ROOT 是 `/`，非 root 用户
    无法创建 `/docs/reports`，第一版会在这里抛 PermissionError（阶段 8 实测）。
    """
    from scripts.doc_paths import docs_dir, report_path

    return docs_dir(), report_path("阶段5.6-学生手册导入结果.json")


DOCS_DIR, DEFAULT_REPORT = _default_output_dir()
DEFAULT_PDF = DOCS_DIR / SOURCE_FILE_NAME

#: 文号主体：`〔2025〕157号`（也兼容 []、() 与半角括号）。
#: 前缀单独处理，见 `extract_doc_number`——PDF layout 模式会在字符间插入空格
#: （实测「校 发 〔2025〕157号」），也可能把文号排在同一行的标题之后，
#: 直接用贪婪正则会把标题尾巴一起吃进前缀。
_DOC_NUMBER_BODY = re.compile(r"[〔\[（(]\s*(\d{4})\s*[〕\]）)]\s*(\d{1,4})\s*号")
#: 已知的校内发文机关代字。命中时只取该代字，避免把前面紧邻的标题文字带进来。
_KNOWN_PREFIXES: tuple[str, ...] = (
    "校发",
    "校教",
    "校学",
    "校办",
    "校人",
    "校科",
    "校后",
    "校团",
    "校党",
    "校工",
    "校字",
    "校图",
    "校体",
    "校安",
    "校财",
    "校宣",
    "校审",
    "校纪",
    "校规",
)
#: 前缀最多取几个汉字
_MAX_PREFIX_CHARS = 4

# 结果状态
STATUS_OK = "ok"
STATUS_SKIPPED = "skipped"
STATUS_FAILED = "failed"
STATUS_ARCHIVED = "archived"
STATUS_DRY_RUN = "dry_run"


def _squeeze(text: str) -> str:
    """去掉所有空白，用于跨行文本比对。"""
    return re.sub(r"\s+", "", text)


# ---------------------------------------------------------------------------
# 结果结构
# ---------------------------------------------------------------------------


@dataclass
class ItemResult:
    """单个清单条目的处理结果。"""

    no: int
    title: str
    category: str
    action: str
    status: str
    print_pages: str = ""
    pdf_pages: str = ""
    sub_pdf: str = ""
    file_sha256: str = ""
    doc_number: str = ""
    parser_engine: str = ""
    quality_grade: str = ""
    quality_score: float = 0.0
    quality_coverage: float = 0.0
    page_count: int = 0
    chunk_count: int = 0
    vector_count: int = 0
    document_id: int | None = None
    title_from_text: str = ""
    warnings: list[str] = field(default_factory=list)
    error: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class ImportReport:
    """整批导入报告。"""

    generated_at: str
    source_file: str
    source_sha256: str
    source_pdf_pages: int
    page_offset: int
    source_title: str
    handbook_edition: str
    parent_document_id: int | None
    dry_run: bool
    selected: int
    counts: dict[str, int] = field(default_factory=dict)
    totals: dict[str, int] = field(default_factory=dict)
    items: list[ItemResult] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "generated_at": self.generated_at,
            "source_file": self.source_file,
            "source_sha256": self.source_sha256,
            "source_pdf_pages": self.source_pdf_pages,
            "page_offset": self.page_offset,
            "source_title": self.source_title,
            "handbook_edition": self.handbook_edition,
            "parent_document_id": self.parent_document_id,
            "dry_run": self.dry_run,
            "selected": self.selected,
            "counts": self.counts,
            "totals": self.totals,
            "items": [item.to_dict() for item in self.items],
        }


# ---------------------------------------------------------------------------
# 文本辅助
# ---------------------------------------------------------------------------


def extract_doc_number(text: str) -> str:
    """从页文本中提取文号；识别不到返回空串（不猜测）。

    前缀只在**同一行**、且紧邻括号的若干个汉字里取（最多 4 个），
    命中已知发文代字时只保留代字，避免把标题尾巴误当作文号前缀。
    """
    body = _DOC_NUMBER_BODY.search(text)
    if body is None:
        return ""

    line_start = text.rfind("\n", 0, body.start()) + 1
    same_line = text[line_start : body.start()]
    tail = _squeeze(same_line)[-_MAX_PREFIX_CHARS:]

    prefix = tail
    for known in _KNOWN_PREFIXES:
        if tail.endswith(known):
            prefix = known
            break
    # 前缀不应是完整的标题片段：过长或本身就是句末标点时丢弃
    if len(prefix) > _MAX_PREFIX_CHARS:
        prefix = ""

    return f"{prefix}〔{body.group(1)}〕{body.group(2)}号"


def extract_title_candidate(text: str, fallback: str) -> str:
    """从首页文本中找出最可能是标题的一行，用于与清单标题比对。

    判据：以「珠海科技学院」或「关于」开头、长度 6~60、且不以句末标点结尾的行；
    命中多行时取**最长**的一行（页眉只有「珠海科技学院」四个字，
    真正的标题更长，取最长可以自然跳过页眉）。
    取不到时回退到清单标题（这样对比结果不会被噪声干扰）。

    注意：PDF 提取出的标题可能因排版**折行**而被截断
    （实测「珠海科技学院本科学生转专业实施办法（试行）」被切成两行），
    因此本函数只用于展示，判定是否一致请用 `title_appears_in_text`。
    """
    candidates: list[str] = []
    for raw in text.splitlines()[:40]:
        line = _squeeze(raw)
        if not 6 <= len(line) <= 60:
            continue
        if line.endswith(("。", "；", "，", "、", "：", ":")):
            continue
        if line.startswith(("珠海科技学院", "关于")):
            candidates.append(line)
    if not candidates:
        return fallback
    return max(candidates, key=len)


def title_appears_in_text(title: str, text: str) -> bool:
    """清单标题是否原样出现在正文中（忽略空白与折行）。

    这是比「逐行比对」更可靠的校验：标题折行时逐行比对会误报不一致。
    """
    return _squeeze(title) in _squeeze(text)


def split_sub_pdf(source: Path, item: ManifestItem, target: Path) -> Path:
    """按清单页码范围拆分出子 PDF（页码为 1 基闭区间）。"""
    from pypdf import PdfReader, PdfWriter

    reader = PdfReader(str(source))
    writer = PdfWriter()
    for page_number in range(item.pdf_page_start, item.pdf_page_end + 1):
        writer.add_page(reader.pages[page_number - 1])

    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".pdf.part")
    with tmp.open("wb") as handle:
        writer.write(handle)
    tmp.replace(target)
    return target


# ---------------------------------------------------------------------------
# 导入器
# ---------------------------------------------------------------------------


class HandbookImporter:
    """按清单导入学生手册子文档。"""

    def __init__(
        self,
        *,
        manifest: HandbookManifest,
        pdf_path: Path,
        db,  # type: ignore[no-untyped-def]
        storage_root: Path,
        actor_id: int | None,
        dry_run: bool = False,
        force: bool = False,
        rewrite_sub_pdf: bool = True,
    ) -> None:
        self.manifest = manifest
        self.pdf_path = pdf_path
        self.db = db
        self.documents = DocumentRepository(db)
        self.storage_root = storage_root
        self.actor_id = actor_id
        self.dry_run = dry_run
        self.force = force
        self.rewrite_sub_pdf = rewrite_sub_pdf
        self.sub_dir = storage_root / "handbook" / manifest.handbook_edition
        self.parent_document_id: int | None = None
        self.warnings: list[str] = []

    # ---------------- 目录与父文档 ----------------

    def relative_path(self, path: Path) -> str:
        """转换为相对于 `storage/` 的路径（与 Document.file_path 语义一致）。"""
        return path.resolve().relative_to(self.storage_root.resolve()).as_posix()

    def ensure_parent(self) -> Document:
        """创建或复用父文档（整本手册）。父记录不参与检索。"""
        existing = (
            self.db.query(Document)
            .filter(Document.content_hash == self.manifest.source_sha256)
            .filter(Document.parent_document_id.is_(None))
            .one_or_none()
        )
        if existing is not None:
            self.parent_document_id = int(existing.id)
            logger.info("复用已有父文档", extra=log_extra(document_id=existing.id))
            return existing

        # 原始 PDF 不移动、不修改；这里只在 storage 下放一份只读副本，
        # 让父文档记录自洽、可审计。
        copy_path = self.sub_dir / "source" / self.pdf_path.name
        if self.rewrite_sub_pdf or not copy_path.is_file():
            copy_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(self.pdf_path, copy_path)

        parent = Document(
            title=self.manifest.source_title,
            category="common",
            department=None,
            current_version=f"v{self.manifest.handbook_edition}.0",
            effective_status=EffectiveStatus.DRAFT,
            published_at=None,
            doc_number=None,
            source_url=None,
            summary=(
                f"{self.manifest.source_title}（整本，{self.manifest.source_pdf_pages} 页）；"
                "作为拆分清单的父文档保存，不直接参与问答检索。"
            ),
            file_name=self.pdf_path.name,
            file_path=self.relative_path(copy_path),
            file_type="pdf",
            file_size=copy_path.stat().st_size,
            content_hash=self.manifest.source_sha256,
            page_count=self.manifest.source_pdf_pages,
            chunk_count=0,
            index_status=IndexStatus.PENDING,
            uploader=None,
            uploaded_by=self.actor_id,
            source_title=self.manifest.source_title,
            handbook_edition=self.manifest.handbook_edition,
            ingest_action=IngestAction.ARCHIVE,
            parser_engine="pypdf",
        )
        if not self.dry_run:
            self.documents.create(parent)
            self.db.flush()
        self.parent_document_id = int(parent.id) if parent.id else None
        logger.info(
            "已创建父文档",
            extra=log_extra(document_id=self.parent_document_id, sha256=self.manifest.source_sha256[:16]),
        )
        return parent

    # ---------------- 单条处理 ----------------

    def find_existing(self, item: ManifestItem) -> Document | None:
        """按 (父文档, 清单序号) 去重。

        父文档 ID 未知时（例如父记录被清理过）退回按「父文件 SHA-256 + 序号」匹配，
        避免去重静默失效导致重复导入同一份规章。
        """
        query = self.db.query(Document).filter(Document.source_item_no == item.no)
        if self.parent_document_id is not None:
            query = query.filter(Document.parent_document_id == self.parent_document_id)
        elif self.manifest.source_sha256:
            query = query.filter(Document.parent_sha256 == self.manifest.source_sha256)
        else:
            return None
        return query.one_or_none()

    def run_item(self, item: ManifestItem) -> ItemResult:
        result = ItemResult(
            no=item.no,
            title=item.title,
            category=item.category,
            action=item.action,
            status=STATUS_FAILED,
            print_pages=f"{item.print_page_start}-{item.print_page_end}",
            pdf_pages=f"{item.pdf_page_start}-{item.pdf_page_end}",
        )

        existing = self.find_existing(item)
        if existing is not None and not self.force:
            result.status = STATUS_SKIPPED
            result.document_id = int(existing.id)
            result.chunk_count = int(existing.chunk_count or 0)
            result.warnings.append("已存在同序号的子文档，跳过（如需覆盖请加 --force）")
            return result

        try:
            target = self.sub_dir / (
                item.safe_file_stem + (".archive.pdf" if not item.is_indexable else ".pdf")
            )
            # 注意：即使 --dry-run 也会真实拆分并落盘子 PDF。
            # 这正是「试导入」的价值——拆分页码、解析质量、分块结果都要被真实验证，
            # dry-run 只是不写数据库、不写向量库。
            if self.rewrite_sub_pdf or not target.is_file():
                split_sub_pdf(self.pdf_path, item, target)
            result.sub_pdf = self.relative_path(target)
            result.file_sha256 = file_sha256(target)
            result.page_count = item.pdf_page_count

            # ---- 解析（含质量闸门：不合格直接失败，不会以乱码入库）----
            parsed = parse_document(target)
            result.parser_engine = parsed.parser_engine
            result.quality_grade = parsed.quality_grade
            result.quality_score = round(parsed.quality_score, 4)
            result.quality_coverage = (
                round(parsed.quality.coverage if hasattr(parsed.quality, "coverage") else 0.0, 4)
                if parsed.quality
                else 0.0
            )
            if parsed.quality is not None:
                result.quality_coverage = round(parsed.quality.common_hanzi_coverage, 4)
            result.warnings.extend(parsed.warnings)

            first_page_text = "\n".join(line.text for line in parsed.lines if line.page_number == 1)
            result.doc_number = extract_doc_number(first_page_text)
            result.title_from_text = extract_title_candidate(first_page_text, item.title)
            if not title_appears_in_text(item.title, first_page_text):
                result.warnings.append(
                    "清单标题未在首页正文中原样出现，请人工核对页码区间是否对齐"
                    f"（清单「{item.title}」/ 首页识别「{result.title_from_text}」）"
                )

            # 分块：传入政策标题，保证首个章节（标题行之前的内容）也有标题
            chunks = chunk_document(parsed, document_title=item.title)
            result.chunk_count = len(chunks)

            if not item.is_indexable:
                result.status = STATUS_ARCHIVED
                if not self.dry_run:
                    document = self._upsert_document(item, target, result, parsed, existing=existing)
                    result.document_id = int(document.id)
                return result

            if self.dry_run:
                result.status = STATUS_DRY_RUN
                result.vector_count = len(chunks)
                return result

            document = self._upsert_document(item, target, result, parsed, existing=existing)
            result.document_id = int(document.id)
            self.db.commit()

            index_result = IndexingService(self.db).index_document(int(document.id), task_type="index")
            result.chunk_count = index_result.chunk_count
            result.vector_count = index_result.vector_count
            result.status = STATUS_OK
            if existing is not None:
                result.warnings.append("已按 --force 重新导入并重建索引（复用原记录，未新建文档）")
            return result
        except ParseError as exc:
            result.status = STATUS_FAILED
            result.error = f"解析/质量闸门拒绝：{exc}"
        except Exception as exc:  # 单条失败不得中断整批
            result.status = STATUS_FAILED
            result.error = f"{type(exc).__name__}: {exc}"
            logger.error("条目导入失败", extra=log_extra(no=item.no, error=result.error))
            self.db.rollback()
        return result

    def _upsert_document(
        self,
        item: ManifestItem,
        target: Path,
        result: ItemResult,
        parsed,  # type: ignore[no-untyped-def]
        *,
        existing: Document | None = None,
    ) -> Document:
        """写入或更新子文档记录（保持 draft）。

        `existing` 非空表示 --force 重跑：**复用原记录**并更新元数据，
        避免重复导入产生第二份同名文档（那会让引用溯源出现两条来源）。
        """
        is_archive = not item.is_indexable
        values = {
            "title": item.title,
            "category": item.category,
            "department": item.department,
            "current_version": f"v{self.manifest.handbook_edition}.0",
            # 一律 draft：未经人工确认不得置为「生效中」
            "effective_status": EffectiveStatus.DISABLED if is_archive else EffectiveStatus.DRAFT,
            "published_at": None,  # 需人工确认，工具不猜测
            "doc_number": result.doc_number or None,
            "source_url": None,
            "summary": (
                f"《{self.manifest.source_title}》第 {item.print_page_start}-{item.print_page_end} 页"
                f"（原 PDF 物理页 {item.pdf_page_start}-{item.pdf_page_end}）"
                + ("；仅归档，不参与问答" if is_archive else "")
            ),
            "file_name": target.name,
            "file_path": self.relative_path(target),
            "file_type": "pdf",
            "file_size": target.stat().st_size,
            "content_hash": result.file_sha256,
            "page_count": parsed.page_count,
            "char_count": parsed.char_count,
            "uploaded_by": self.actor_id,
            "parent_document_id": self.parent_document_id,
            "parent_sha256": self.manifest.source_sha256,
            "source_title": self.manifest.source_title,
            "handbook_edition": self.manifest.handbook_edition,
            "source_item_no": item.no,
            "source_print_page_start": item.print_page_start,
            "source_print_page_end": item.print_page_end,
            "source_pdf_page_start": item.pdf_page_start,
            "source_pdf_page_end": item.pdf_page_end,
            "source_page_offset": self.manifest.page_offset,
            "ingest_action": IngestAction.ARCHIVE if is_archive else IngestAction.INDEX,
            "parser_engine": parsed.parser_engine,
            "parser_version": parsed.parser_version,
            "text_quality_score": round(parsed.quality_score, 4),
            "text_quality_grade": parsed.quality_grade,
        }

        if existing is not None:
            self.documents.update(existing, values)
            self.db.flush()
            return existing

        document = Document(
            **values,
            chunk_count=0,
            index_status=IndexStatus.PENDING,
        )
        self.documents.create(document)
        self.documents.create_version(
            DocumentVersion(
                document_id=document.id,
                version=document.current_version,
                file_name=target.name,
                file_path=document.file_path,
                file_size=document.file_size,
                content_hash=document.content_hash,
                changelog=f"由{self.manifest.source_title}批量拆分导入（清单序号 {item.no}）",
                effective_status=document.effective_status,
                is_current=True,
                created_by=self.actor_id,
            )
        )
        self.db.flush()
        return document


# ---------------------------------------------------------------------------
# 命令行
# ---------------------------------------------------------------------------


def _parse_numbers(raw: str | None) -> list[int] | None:
    if not raw:
        return None
    numbers: list[int] = []
    for part in re.split(r"[,\s]+", raw.strip()):
        if not part:
            continue
        if "-" in part:
            start, _, end = part.partition("-")
            numbers.extend(range(int(start), int(end) + 1))
        else:
            numbers.append(int(part))
    return sorted(set(numbers))


def _load_failed_numbers(report_path: Path) -> list[int]:
    if not report_path.is_file():
        raise SystemExit(f"报告文件不存在：{report_path}")
    payload = json.loads(report_path.read_text(encoding="utf-8"))
    return sorted(int(item["no"]) for item in payload.get("items", []) if item.get("status") == STATUS_FAILED)


def _print_table(results: list[ItemResult]) -> None:
    print()
    print(f"{'序号':>4} {'状态':<9} {'分类':<16} {'印刷页':<11} {'块':>4} {'向量':>4} {'质量':<7} 标题")
    for item in results:
        print(
            f"{item.no:>4} {item.status:<9} {item.category:<16} {item.print_pages:<11} "
            f"{item.chunk_count:>4} {item.vector_count:>4} {item.quality_grade:<7} {item.title[:34]}"
        )
        if item.error:
            print(f"      错误：{item.error[:150]}")
        for warning in item.warnings:
            print(f"      告警：{warning[:150]}")


def _build_report(
    *,
    manifest: HandbookManifest,
    pdf_path: Path,
    parent_id: int | None,
    results: list[ItemResult],
    dry_run: bool,
) -> ImportReport:
    counts: dict[str, int] = {}
    for item in results:
        counts[item.status] = counts.get(item.status, 0) + 1
    return ImportReport(
        generated_at=datetime.now(UTC).isoformat(),
        source_file=str(pdf_path),
        source_sha256=manifest.source_sha256,
        source_pdf_pages=manifest.source_pdf_pages,
        page_offset=manifest.page_offset,
        source_title=manifest.source_title,
        handbook_edition=manifest.handbook_edition,
        parent_document_id=parent_id,
        dry_run=dry_run,
        selected=len(results),
        counts=counts,
        totals={
            "chunks": sum(item.chunk_count for item in results if item.status == STATUS_OK),
            "vectors": sum(item.vector_count for item in results if item.status == STATUS_OK),
            "documents_created": sum(1 for item in results if item.document_id),
        },
        items=results,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="学生手册批量拆分与导入")
    parser.add_argument("--manifest", type=Path, default=BACKEND_DIR / DEFAULT_MANIFEST_PATH)
    parser.add_argument("--pdf", type=Path, default=DEFAULT_PDF)
    parser.add_argument("--only", default="", help="只处理这些序号，如 1,9,22 或 45-51")
    parser.add_argument("--skip", default="", help="跳过这些序号")
    parser.add_argument("--limit", type=int, default=0, help="最多处理多少条（试导入用）")
    parser.add_argument("--include-archived", action="store_true", help="同时处理仅归档条目")
    parser.add_argument("--dry-run", action="store_true", help="只拆分与解析，不写库、不写向量")
    parser.add_argument("--force", action="store_true", help="已存在的子文档重新导入（覆盖）")
    parser.add_argument("--keep-sub-pdf", action="store_true", help="子 PDF 已存在时不再重写（加快重复运行）")
    parser.add_argument("--retry-failed", action="store_true", help="读取上次报告，只重试失败条目")
    parser.add_argument("--report", type=Path, default=DEFAULT_REPORT, help="报告输出路径")
    parser.add_argument(
        "--compare-engines", action="store_true", help="解析时强制同时跑 pypdf 与 Poppler 对比"
    )
    args = parser.parse_args(argv)

    setup_logging()
    if not args.pdf.is_file():
        raise SystemExit(f"原学生手册 PDF 不存在：{args.pdf}")
    if not args.manifest.is_file():
        raise SystemExit(
            f"清单不存在：{args.manifest}；请先执行 python -m scripts.build_handbook_manifest --write"
        )

    if args.compare_engines:
        settings.pdf_always_compare_engines = True

    manifest = load_manifest(args.manifest)
    actual_sha = file_sha256(args.pdf)
    if manifest.source_sha256 and actual_sha != manifest.source_sha256:
        raise SystemExit(
            "父 PDF 校验失败：SHA-256 与清单不一致，说明拿到的不是清单对应的版本。\n"
            f"  清单: {manifest.source_sha256}\n  实际: {actual_sha}\n"
            "请确认文件版本，或重新生成清单（python -m scripts.build_handbook_manifest --write）"
        )

    numbers = _parse_numbers(args.only)
    if args.retry_failed:
        numbers = _load_failed_numbers(args.report)
        if not numbers:
            print(f"[INFO] 上次报告中没有失败条目：{args.report}")
            return 0
        print(f"[INFO] 将重试失败条目：{numbers}")

    selected = manifest.select(numbers, only_indexable=not args.include_archived)
    skipped_numbers = _parse_numbers(args.skip)
    if skipped_numbers:
        selected = [item for item in selected if item.no not in skipped_numbers]
    if args.limit:
        selected = selected[: args.limit]

    print(f"[信息] 来源：{manifest.source_title}（{manifest.source_pdf_pages} 页）")
    print(f"[信息] 父文件 SHA-256 校验通过：{actual_sha[:16]}…")
    print(f"[信息] 本次处理 {len(selected)} 项（清单共 {len(manifest.items)} 项）")
    if args.dry_run:
        print("[信息] DRY-RUN：仍会拆分并落盘子 PDF，但不写数据库、不写向量库")

    with SessionLocal() as db:
        admin: User | None = UserRepository(db).get_by_username(settings.bootstrap_admin_username)
        importer = HandbookImporter(
            manifest=manifest,
            pdf_path=args.pdf,
            db=db,
            storage_root=settings.upload_path.parent,
            actor_id=int(admin.id) if admin else None,
            dry_run=args.dry_run,
            force=args.force,
            rewrite_sub_pdf=not args.keep_sub_pdf,
        )
        if not args.dry_run:
            importer.ensure_parent()
            db.commit()
        else:
            importer.parent_document_id = None

        results: list[ItemResult] = []
        for item in selected:
            outcome = importer.run_item(item)
            results.append(outcome)
            if not args.dry_run:
                db.commit()

        report = _build_report(
            manifest=manifest,
            pdf_path=args.pdf,
            parent_id=importer.parent_document_id,
            results=results,
            dry_run=args.dry_run,
        )

    _print_table(results)
    print()
    print("[汇总]", json.dumps(report.counts, ensure_ascii=False))
    print("[总量]", json.dumps(report.totals, ensure_ascii=False))
    if report.parent_document_id:
        print(f"[父文档] document_id = {report.parent_document_id}")

    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(
        json.dumps(report.to_dict(), ensure_ascii=False, indent=1) + "\n", encoding="utf-8"
    )
    print(f"[报告] 已写出：{args.report}")

    failed = [item.no for item in results if item.status == STATUS_FAILED]
    if failed:
        print(f"[失败] 共 {len(failed)} 项：{failed}；可用 --only {','.join(map(str, failed))} 重试")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
