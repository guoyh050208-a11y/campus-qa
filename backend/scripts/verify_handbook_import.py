"""学生手册导入核验（阶段 5.6 步骤 5）。

对已导入的子文档逐项核验，输出一份可复核的 JSON 报告：

1. **中文质量**：分块正文中不得出现替换字符、私用区字符，常用字覆盖率必须达标；
2. **标题**：清单标题必须原样出现在该文档的分块正文中；
3. **页码**：`document_chunks.print_page` 必须落在清单区间内，
   且 `pdf_page == print_page + 8`（本书固定偏移）；
4. **分块**：分块数 > 0、无空块、每块保留章节标题、`vector_count == chunk_count`；
5. **分类**：与清单一致；
6. **检索**：
   - 打开 `include_inactive=True` 时，按领域提问应能命中对应子文档并给出印刷页；
   - **默认检索（仅生效资料）必须查不到这些草稿**——这是「未经确认不得生效」的验证。

用法
----
    python -m scripts.verify_handbook_import --only 1,9,22,45,55 \
        --report ../docs/reports/阶段5.6-学生手册导入核验.json
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:  # pragma: no cover
    sys.path.insert(0, str(BACKEND_DIR))

from app.core.database import SessionLocal  # noqa: E402
from app.core.logging import get_logger, setup_logging  # noqa: E402
from app.models.document import Document, DocumentChunk  # noqa: E402
from app.services.retrieval_service import RetrievalFilters, retrieve  # noqa: E402
from app.services.text_quality import assess_text_quality  # noqa: E402
from app.vector.store import MilvusStore  # noqa: E402
from scripts.doc_paths import report_path as _report_path  # noqa: E402
from scripts.handbook_manifest import (  # noqa: E402
    DEFAULT_MANIFEST_PATH,
    HandbookManifest,
    ManifestItem,
    load_manifest,
)

logger = get_logger(__name__)

PROJECT_ROOT = BACKEND_DIR.parent
# 报告默认路径：仓库里写 docs/reports/，容器里退到可写的 storage/reports/
# （容器内 PROJECT_ROOT 是 `/`，非 root 用户建不了 /docs/reports）
DEFAULT_REPORT = _report_path("阶段5.6-学生手册导入核验.json")

#: 每个领域至少准备 1 个检索问题（用于确认「能按领域命中对应子文档」）
RETRIEVAL_QUESTIONS: dict[str, str] = {
    "common": "学生转专业需要满足什么条件？",
    "academic": "本科学生转专业实施办法规定哪些申请条件？",
    "student_affairs": "本科生国家奖学金的申请条件和奖励标准是什么？",
    "campus_life": "学生宿舍管理规定对住宿和晚归是怎么要求的？",
    "safety": "消防安全管理规定对宿舍用电和消防通道有什么要求？",
}


@dataclass
class ItemCheck:
    """单个子文档的核验结论。"""

    no: int
    title: str
    expected_category: str
    document_id: int | None = None
    status: str = "pending"
    checks: dict[str, bool] = field(default_factory=dict)
    details: dict[str, object] = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return bool(self.checks) and all(self.checks.values()) and not self.problems


def _check_document(
    db,
    item: ManifestItem,
    store: MilvusStore,  # type: ignore[no-untyped-def]
) -> ItemCheck:
    check = ItemCheck(no=item.no, title=item.title, expected_category=item.category)

    document = (
        db.query(Document)
        .filter(Document.source_item_no == item.no)
        .filter(Document.parent_sha256.isnot(None))
        .order_by(Document.id.desc())
        .first()
    )
    if document is None:
        check.status = "missing"
        check.problems.append("未找到该序号的子文档记录")
        return check

    check.document_id = int(document.id)
    chunks = (
        db.query(DocumentChunk)
        .filter(DocumentChunk.document_id == document.id)
        .order_by(DocumentChunk.chunk_index)
        .all()
    )
    body = "\n".join(chunk.content for chunk in chunks)

    # ---- 1. 中文质量 ----
    quality = assess_text_quality(body)
    check.checks["chinese_no_replacement"] = "\ufffd" not in body
    check.checks["chinese_no_pua"] = not any(0xE000 <= ord(char) <= 0xF8FF for char in body[:20000])
    check.checks["chinese_coverage"] = quality.common_hanzi_coverage >= 0.98
    check.details["common_hanzi_coverage"] = round(quality.common_hanzi_coverage, 4)
    check.details["quality_grade"] = document.text_quality_grade

    # ---- 2. 标题 ----
    import re

    squeezed = re.sub(r"\s+", "", body)
    check.checks["title_present"] = re.sub(r"\s+", "", item.title) in squeezed

    # ---- 3. 页码 ----
    pages = [chunk.print_page for chunk in chunks if chunk.print_page]
    pdf_pages = [chunk.pdf_page for chunk in chunks if chunk.pdf_page]
    check.checks["print_page_in_range"] = bool(pages) and all(
        item.print_page_start <= page <= item.print_page_end for page in pages
    )
    check.checks["pdf_page_offset_matches"] = bool(pdf_pages) and all(
        pdf == print_page + 8 for print_page, pdf in zip(pages, pdf_pages, strict=False)
    )
    check.checks["page_number_equals_print_page"] = all(
        chunk.page_number == chunk.print_page for chunk in chunks
    )
    check.details["print_page_range"] = [min(pages), max(pages)] if pages else []
    check.details["expected_print_range"] = [item.print_page_start, item.print_page_end]

    # ---- 4. 分块 ----
    check.checks["has_chunks"] = len(chunks) > 0
    check.checks["no_empty_chunk"] = all(chunk.content.strip() for chunk in chunks)
    check.checks["chunks_have_heading"] = all(chunk.heading for chunk in chunks)
    check.checks["chunk_count_matches_document"] = len(chunks) == int(document.chunk_count or 0)
    vectors = store.count_by_document(int(document.id))
    check.checks["vector_count_equals_chunk_count"] = vectors == len(chunks)
    check.details["chunk_count"] = len(chunks)
    check.details["vector_count"] = vectors

    # ---- 5. 分类与状态 ----
    # 生效状态按**清单意图**断言：清单写 draft 的必须还是草稿，
    # 清单写 effective 的（人工确认后发布）必须已生效且向量库同步。
    check.checks["category_matches"] = document.category == item.category
    check.checks["effective_status_matches_manifest"] = document.effective_status == item.effective_status
    check.details["category"] = document.category
    check.details["effective_status"] = document.effective_status
    check.details["expected_effective_status"] = item.effective_status
    check.details["index_status"] = document.index_status
    check.details["doc_number"] = document.doc_number
    check.details["page_count"] = document.page_count
    check.details["expected_page_count"] = item.page_count

    check.checks["page_count_matches"] = int(document.page_count or 0) == item.page_count

    # ---- 6. 生效状态必须与向量库一致，否则检索过滤会与实际状态不符 ----
    vector_status = {
        str(row.get("effective_status", ""))
        for row in store.client.query(
            collection_name=store.collection_name,
            filter=f"document_id == {int(document.id)}",
            output_fields=["effective_status"],
            limit=200,
        )
    }
    check.checks["vector_effective_status_synced"] = vector_status == {document.effective_status}
    check.details["vector_effective_status"] = sorted(vector_status)

    for name, passed in check.checks.items():
        if not passed:
            check.problems.append(f"检查未通过：{name}")
    check.status = "ok" if check.ok else "problems"
    return check


def _verify_retrieval(manifest: HandbookManifest) -> dict:
    """检索验证（阶段 5.6 步骤 6）。

    对每个领域的代表性问题检查三件事：

    1. **已发布条目**（清单写 `effective`）必须能被默认检索命中，且返回原书印刷页；
    2. **未发布草稿**绝不能出现在默认检索结果里；
    3. 显式 `include_inactive=True` 时，草稿也应能命中（证明它们只是被状态过滤掉，
       而不是数据有问题）。
    """
    problems: list[str] = []
    items = manifest.indexable_items

    with SessionLocal() as db:
        rows = (
            db.query(Document)
            .filter(Document.source_item_no.in_([item.no for item in items]))
            .filter(Document.parent_sha256.isnot(None))
            .all()
        )
    by_number = {int(row.source_item_no or 0): row for row in rows}
    id_to_number = {int(row.id): no for no, row in by_number.items()}
    published_ids = {
        int(row.id) for no, row in by_number.items() if manifest.by_no()[no].effective_status == "effective"
    }
    draft_ids = {int(row.id) for row in rows} - published_ids
    if not rows:
        return {"problems": ["没有已导入的子文档，跳过检索验证"], "per_domain": {}}

    per_domain: dict[str, dict] = {}
    for category, question in RETRIEVAL_QUESTIONS.items():
        default_outcome = retrieve(question, filters=RetrievalFilters(), use_llm_rewrite=False)
        published_hits: list[dict] = []
        for hit in default_outcome.top_hits:
            if hit.document_id not in published_ids:
                continue
            item = manifest.by_no()[id_to_number[hit.document_id]]
            published_hits.append(
                {
                    "document_id": hit.document_id,
                    "item_no": item.no,
                    "title": hit.title,
                    "page_number": hit.page_number,
                    "similarity": round(float(hit.dense_similarity or 0.0), 4),
                    "expected_print_range": [item.print_page_start, item.print_page_end],
                    "page_in_range": item.print_page_start <= int(hit.page_number) <= item.print_page_end,
                }
            )
        leaked = [hit.document_id for hit in default_outcome.top_hits if hit.document_id in draft_ids]

        with_inactive = retrieve(
            question,
            filters=RetrievalFilters(include_inactive=True),
            use_llm_rewrite=False,
        )
        draft_hits = [
            {
                "document_id": hit.document_id,
                "title": hit.title,
                "page_number": hit.page_number,
                "similarity": round(float(hit.dense_similarity or 0.0), 4),
            }
            for hit in with_inactive.top_hits
            if hit.document_id in draft_ids
        ]

        page_ok = all(hit["page_in_range"] for hit in published_hits)
        per_domain[category] = {
            "question": question,
            "published_hits": published_hits,
            "published_page_in_range": page_ok,
            "draft_leaked_into_default_retrieval": bool(leaked),
            "draft_hits_when_including_inactive": draft_hits,
            "evidence_status": default_outcome.evidence_status,
        }
        if not published_hits:
            problems.append(f"{category}：「{question}」未能命中任何已发布的手册条目")
        elif not page_ok:
            problems.append(f"{category}：命中的原书页码超出清单区间")
        if leaked:
            problems.append(f"{category}：草稿资料出现在默认检索结果中（document_id={leaked}）")

    return {
        "published_document_ids": sorted(published_ids),
        "draft_document_ids": sorted(draft_ids),
        "draft_excluded": not any(
            item["draft_leaked_into_default_retrieval"] for item in per_domain.values()
        ),
        "per_domain": per_domain,
        "problems": problems,
    }


def _build_summary(manifest: HandbookManifest) -> dict:
    """汇总导入结果：数量、分类分布、缺失元数据与归档项。

    直接查数据库，用于回答「实际导入多少、哪些还需人工确认」。
    """
    from sqlalchemy import func

    summary: dict = {
        "manifest_items": len(manifest.items),
        "manifest_indexable": len(manifest.indexable_items),
        "manifest_archived": len(manifest.archived_items),
    }
    with SessionLocal() as db:
        parent = (
            db.query(Document)
            .filter(Document.content_hash == manifest.source_sha256)
            .filter(Document.parent_document_id.is_(None))
            .one_or_none()
        )
        summary["parent_document_id"] = int(parent.id) if parent else None

        children = (
            db.query(Document)
            .filter(Document.parent_sha256 == manifest.source_sha256)
            .filter(Document.source_item_no.isnot(None))
            .all()
        )
        summary["child_documents"] = len(children)

        by_category: dict[str, int] = {}
        by_status: dict[str, int] = {}
        by_ingest: dict[str, int] = {}
        for row in children:
            by_category[row.category] = by_category.get(row.category, 0) + 1
            by_status[row.effective_status] = by_status.get(row.effective_status, 0) + 1
            by_ingest[row.ingest_action] = by_ingest.get(row.ingest_action, 0) + 1
        summary["by_category"] = by_category
        summary["by_effective_status"] = by_status
        summary["by_ingest_action"] = by_ingest

        filtered = db.query(Document).filter(Document.parent_sha256 == manifest.source_sha256)
        summary["total_chunks"] = int(
            filtered.with_entities(func.coalesce(func.sum(Document.chunk_count), 0)).scalar() or 0
        )
        summary["indexed_documents"] = filtered.filter(Document.index_status == "indexed").count()
        summary["failed_documents"] = filtered.filter(Document.index_status == "failed").count()

        summary["missing_doc_number"] = sorted(
            int(row.source_item_no) for row in children if not row.doc_number
        )
        # 归口部门与发布日期一律留待人工确认（工具不猜测）
        summary["missing_department"] = sorted(
            int(row.source_item_no) for row in children if not row.department
        )
        summary["missing_published_at"] = sorted(
            int(row.source_item_no) for row in children if row.published_at is None
        )
        summary["archived_items"] = sorted(
            int(row.source_item_no) for row in children if row.ingest_action == "archive"
        )
        summary["doc_numbers"] = {
            int(row.source_item_no): row.doc_number
            for row in children
            if row.doc_number and row.ingest_action == "index"
        }
    summary["needs_human_review"] = list(manifest.needs_human_review)
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="核验学生手册导入结果")
    parser.add_argument("--manifest", type=Path, default=BACKEND_DIR / DEFAULT_MANIFEST_PATH)
    parser.add_argument("--only", default="", help="只核验这些序号，如 1,9,22,45,55")
    parser.add_argument("--report", type=Path, default=DEFAULT_REPORT)
    args = parser.parse_args(argv)

    setup_logging()
    manifest = load_manifest(args.manifest)
    numbers = [int(part) for part in args.only.replace(" ", "").split(",") if part] or [
        item.no for item in manifest.indexable_items
    ]
    items = manifest.select(numbers, only_indexable=False)

    store = MilvusStore()
    checks: list[ItemCheck] = []
    with SessionLocal() as db:
        for item in items:
            checks.append(_check_document(db, item, store))

    retrieval = _verify_retrieval(manifest)
    summary = _build_summary(manifest)

    report = {
        "generated_at": datetime.now(UTC).isoformat(),
        "source_title": manifest.source_title,
        "verified": len(checks),
        "ok": sum(1 for item in checks if item.ok),
        "problems": sum(1 for item in checks if not item.ok),
        "summary": summary,
        "items": [asdict(item) | {"ok": item.ok} for item in checks],
        "retrieval": retrieval,
    }

    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")

    print(f"[核验] 共 {report['verified']} 项：通过 {report['ok']}，问题 {report['problems']}")
    print(
        f"[汇总] 子文档 {summary['child_documents']} / 已索引 {summary['indexed_documents']} "
        f"/ 索引失败 {summary['failed_documents']} / 分块 {summary['total_chunks']}"
    )
    for item in checks:
        if not item.ok:
            print(f"  #{item.no} {item.title[:30]}")
            for problem in item.problems:
                print(f"     - {problem}")
    for problem in retrieval.get("problems", []):
        print(f"  [检索] {problem}")
    print(f"[报告] 已写出：{args.report}")
    return 0 if report["problems"] == 0 and not retrieval.get("problems") else 1


if __name__ == "__main__":
    raise SystemExit(main())
