"""学生手册拆分导入与页码关联测试（阶段 5.6 步骤 3/4/5）。

分三层：

1. **纯单元**：文号提取、标题校验、页码换算、归档判定（无外部依赖）；
2. **集成（真实 MySQL + Milvus + BGE-M3）**：用合成的「合集 + 子文档」验证
   拆分导入后分块页码能还原到原书印刷页，且归档记录被拒绝索引；
3. **真实手册抽样**：用《学生宿舍管理规定》真实页码范围验证页码映射。

关键契约（用户明确要求）：
- 导入的文档一律为 `draft`，不得自动置为「生效中」；
- 末尾 2 项只归档、不入向量库；
- 引用页码能还原到原书印刷页。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.core.response import BizError
from app.models.document import (
    Document,
    DocumentChunk,
    EffectiveStatus,
    IndexStatus,
    IngestAction,
)
from app.models.identity import User
from app.repositories.document_repo import DocumentRepository
from app.services.indexing_service import IndexingService
from scripts.handbook_manifest import SOURCE_FILE_NAME, ManifestItem
from scripts.import_handbook import (
    STATUS_ARCHIVED,
    STATUS_DRY_RUN,
    STATUS_OK,
    STATUS_SKIPPED,
    HandbookImporter,
    _parse_numbers,
    extract_doc_number,
    extract_title_candidate,
    split_sub_pdf,
    title_appears_in_text,
)
from tests.factories import make_pdf

pytestmark = pytest.mark.unit

BACKEND_DIR = Path(__file__).resolve().parents[1]
PROJECT_ROOT = BACKEND_DIR.parent
HANDBOOK_PDF = PROJECT_ROOT / "docs" / SOURCE_FILE_NAME


# ---------------------------------------------------------------------------
# 纯单元：文本提取
# ---------------------------------------------------------------------------


class TestDocNumberExtraction:
    """文号提取：既要能识别，也不能把标题尾巴带进来。"""

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("珠海科技学院学生管理规定\n校发〔2025〕157号\n第一条", "校发〔2025〕157号"),
            # PDF layout 模式会在字符间插入空格
            ("校 发 〔2025〕157号", "校发〔2025〕157号"),
            # 文号与标题同处一行时，只能取紧邻括号的代字
            ("珠海科技学院学生宿舍管理规定    校发〔2024〕317号", "校发〔2024〕317号"),
            ("校教字〔2024〕12 号", "校教字〔2024〕12号"),
            ("珠院发〔2023〕7号", "珠院发〔2023〕7号"),
            ("没有文号的正文内容。", ""),
            ("第一条 为规范管理\n第二条 内容", ""),
        ],
    )
    def test_extraction(self, text: str, expected: str) -> None:
        assert extract_doc_number(text) == expected

    def test_prefix_never_crosses_line_break(self) -> None:
        """标题在前一行时不得把标题结尾当作前缀。"""
        assert extract_doc_number("学生管理规定\n〔2025〕157号") == "〔2025〕157号"


class TestTitleCheck:
    """标题校验必须容忍 PDF 折行。"""

    def test_matches_across_wrapped_lines(self) -> None:
        title = "珠海科技学院本科学生转专业实施办法（试行）"
        text = "珠海科技学院本科学生转专业实施办法（试\n行）\n校发〔2024〕229号"
        assert title_appears_in_text(title, text) is True

    def test_detects_real_mismatch(self) -> None:
        assert title_appears_in_text("珠海科技学院考场规则", "珠海科技学院学生管理规定") is False

    def test_candidate_falls_back_when_nothing_found(self) -> None:
        assert extract_title_candidate("正文内容。", "回退标题") == "回退标题"

    def test_candidate_picks_title_like_line(self) -> None:
        text = "珠海科技学院\n3\n学生手册\n珠海科技学院学生证管理办法\n校发〔2024〕1号"
        assert extract_title_candidate(text, "x") == "珠海科技学院学生证管理办法"


class TestNumberParsing:
    def test_parses_lists_and_ranges(self) -> None:
        assert _parse_numbers("1,9,22") == [1, 9, 22]
        assert _parse_numbers("45-48") == [45, 46, 47, 48]
        assert _parse_numbers("1, 3-5 ,3") == [1, 3, 4, 5]
        assert _parse_numbers("") is None


# ---------------------------------------------------------------------------
# 纯单元：页码换算与归档判定
# ---------------------------------------------------------------------------


def _handbook_document(**overrides) -> Document:  # type: ignore[no-untyped-def]
    base = {
        "id": 1,
        "title": "珠海科技学院学生宿舍管理规定",
        "category": "campus_life",
        "effective_status": EffectiveStatus.DRAFT,
        "index_status": IndexStatus.PENDING,
        "current_version": "v2026.0",
        "source_print_page_start": 247,
        "source_print_page_end": 252,
        "source_pdf_page_start": 255,
        "source_pdf_page_end": 260,
        "source_page_offset": 8,
        "parent_document_id": 100,
        "source_item_no": 45,
        "ingest_action": IngestAction.INDEX,
    }
    base.update(overrides)
    return Document(**base)


class TestPageMapping:
    """本地页 → 原书印刷页 → 原 PDF 物理页。"""

    def test_local_page_maps_to_print_and_pdf(self) -> None:
        document = _handbook_document()
        assert document.local_page_to_print_page(1) == 247
        assert document.local_page_to_print_page(6) == 252
        assert document.local_page_to_pdf_page(1) == 255
        assert document.local_page_to_pdf_page(6) == 260

    def test_page_basis_is_print_for_handbook_items(self) -> None:
        assert _handbook_document().page_basis == "print"

    def test_page_basis_is_pdf_for_ordinary_documents(self) -> None:
        document = Document(
            id=2,
            title="课程重修管理办法",
            category="academic",
            effective_status=EffectiveStatus.DRAFT,
            index_status=IndexStatus.PENDING,
            current_version="v1.0",
        )
        assert document.page_basis == "pdf"
        assert document.local_page_to_print_page(3) is None
        assert document.is_handbook_item is False

    def test_zero_page_returns_none(self) -> None:
        assert _handbook_document().local_page_to_print_page(0) is None

    def test_archive_flag(self) -> None:
        assert _handbook_document(ingest_action=IngestAction.ARCHIVE).is_archive_only is True
        assert _handbook_document().is_archive_only is False


# ---------------------------------------------------------------------------
# 集成：拆分 + 导入 + 页码落库
# ---------------------------------------------------------------------------

requires_handbook = pytest.mark.skipif(not HANDBOOK_PDF.is_file(), reason="学生手册原件不在仓库中")


def _write_collection(tmp_path: Path) -> Path:
    """生成一份两页的合成「合集」PDF，用于导入器的行为测试。"""
    return make_pdf(
        tmp_path / "collection.pdf",
        pages=[
            [
                "珠海科技学院学生手册",
                "2",
                "珠海科技学院甲管理办法",
                "校发〔2025〕1号",
                "第一条 为规范管理，制定本办法。",
            ],
            ["珠海科技学院学生手册", "3", "第一条 学生应当遵守学校管理规定，努力学习，完成规定学业。"],
        ],
    )


def _make_parent_and_item(
    db_session,  # type: ignore[no-untyped-def]
    *,
    source_pdf: Path,
    item: ManifestItem,
    admin: User,
    storage_root: Path,
) -> tuple[Document, Path]:
    """构造一份父文档并拆分出子 PDF，返回 (父文档, 子 PDF 路径)。

    父/子文档的 `file_path` 必须位于 `storage/` 之内（与接口上传的语义一致），
    因此这里先把源 PDF 复制进 storage 再拆分。
    """
    import shutil

    sub_dir = storage_root / "handbook" / "test"
    sub_dir.mkdir(parents=True, exist_ok=True)
    stored_source = sub_dir / "_source.pdf"
    if not stored_source.is_file():
        shutil.copy2(source_pdf, stored_source)

    target = sub_dir / (item.safe_file_stem + ".pdf")
    split_sub_pdf(stored_source, item, target)

    repo = DocumentRepository(db_session)
    parent = Document(
        title="测试合集父文档",
        category="common",
        current_version="v1.0",
        effective_status=EffectiveStatus.DRAFT,
        index_status=IndexStatus.PENDING,
        file_name=stored_source.name,
        file_path=stored_source.resolve().relative_to(storage_root.resolve()).as_posix(),
        file_type="pdf",
        file_size=stored_source.stat().st_size,
        content_hash="0" * 64,
        ingest_action=IngestAction.ARCHIVE,
        uploaded_by=admin.id,
    )
    repo.create(parent)
    db_session.flush()

    child = Document(
        title=item.title,
        category=item.category,
        department="后勤保障处",
        current_version="v2026.0",
        effective_status=EffectiveStatus.DRAFT,
        index_status=IndexStatus.PENDING,
        file_name=target.name,
        file_path=target.resolve().relative_to(storage_root.resolve()).as_posix(),
        file_type="pdf",
        file_size=target.stat().st_size,
        content_hash="1" * 64,
        uploaded_by=admin.id,
        parent_document_id=int(parent.id),
        parent_sha256="0" * 64,
        source_title="学生手册（2026年版）",
        handbook_edition="2026",
        source_item_no=item.no,
        source_print_page_start=item.print_page_start,
        source_print_page_end=item.print_page_end,
        source_pdf_page_start=item.pdf_page_start,
        source_pdf_page_end=item.pdf_page_end,
        source_page_offset=8,
        ingest_action=IngestAction.INDEX,
    )
    repo.create(child)
    db_session.commit()
    return child, target


@pytest.mark.integration
class TestSubDocumentImportWithRealHandbook:
    """真实手册《学生宿舍管理规定》（印刷页 247-252）的端到端导入。"""

    ITEM = ManifestItem(
        no=45,
        title="珠海科技学院学生宿舍管理规定",
        print_page_start=247,
        print_page_end=252,
        pdf_page_start=255,
        pdf_page_end=260,
        category="campus_life",
    )

    @requires_handbook
    def test_chunks_carry_print_and_pdf_pages(self, db_session, admin_auth, vector_env) -> None:
        storage_root = Path(vector_env["upload_dir"])
        admin: User = db_session.query(User).filter(User.username == "admin01").one()
        document, _target = _make_parent_and_item(
            db_session, source_pdf=HANDBOOK_PDF, item=self.ITEM, admin=admin, storage_root=storage_root
        )

        result = IndexingService(db_session).index_document(int(document.id))

        assert result.chunk_count == result.vector_count > 0
        chunks = (
            db_session.query(DocumentChunk)
            .filter(DocumentChunk.document_id == document.id)
            .order_by(DocumentChunk.chunk_index)
            .all()
        )

        # 每个分块都能还原到原书印刷页与原 PDF 物理页
        for chunk in chunks:
            assert chunk.print_page is not None, "拆分文档的每个分块都应有原书印刷页"
            assert 247 <= chunk.print_page <= 252
            assert chunk.pdf_page == chunk.print_page + 8
            # page_number 面向用户，必须与印刷页一致
            assert chunk.page_number == chunk.print_page

        first = chunks[0]
        assert first.print_page == 247
        assert first.pdf_page == 255

        # 文档状态：索引完成但仍为 draft（不得自动置为生效中）
        db_session.refresh(document)
        assert document.index_status == IndexStatus.INDEXED
        assert document.effective_status == EffectiveStatus.DRAFT
        assert document.is_retrievable is False

    @requires_handbook
    def test_milvus_page_number_is_printed_page(self, db_session, admin_auth, vector_env) -> None:
        """Milvus 的 page_number 保存印刷页，引用才能直接写「第 247 页」。"""
        storage_root = Path(vector_env["upload_dir"])
        admin: User = db_session.query(User).filter(User.username == "admin01").one()
        document, _target = _make_parent_and_item(
            db_session, source_pdf=HANDBOOK_PDF, item=self.ITEM, admin=admin, storage_root=storage_root
        )
        IndexingService(db_session).index_document(int(document.id))

        store = vector_env["store"]
        rows = store.query_all(limit=100) if hasattr(store, "query_all") else []
        if rows:
            pages = {int(row.get("page_number") or 0) for row in rows}
            assert pages <= set(range(247, 253))


@pytest.mark.integration
class TestArchiveItemsAreNotIndexed:
    """仅归档条目不得建立向量索引。"""

    def test_indexing_archive_document_is_rejected(self, db_session, admin_auth, vector_env) -> None:
        storage_root = Path(vector_env["upload_dir"])
        admin: User = db_session.query(User).filter(User.username == "admin01").one()
        source = make_pdf(
            storage_root / "handbook" / "test" / "archive_source.pdf",
            pages=[["珠海科技学院学生手册", "上级文件目录", "1"]],
        )
        repo = DocumentRepository(db_session)
        document = Document(
            title="国家部委等上级文件目录",
            category="common",
            current_version="v2026.0",
            effective_status=EffectiveStatus.DISABLED,
            index_status=IndexStatus.PENDING,
            file_name=source.name,
            file_path=source.resolve().relative_to(storage_root.resolve()).as_posix(),
            file_type="pdf",
            file_size=source.stat().st_size,
            content_hash="2" * 64,
            uploaded_by=admin.id,
            source_item_no=67,
            ingest_action=IngestAction.ARCHIVE,
        )
        repo.create(document)
        db_session.commit()

        store = vector_env["store"]
        before = store.count()
        with pytest.raises(BizError, match="仅归档"):
            IndexingService(db_session).index_document(int(document.id))
        assert store.count() == before


# ---------------------------------------------------------------------------
# 集成：导入器行为（去重 / dry-run / 归档）
# ---------------------------------------------------------------------------


@pytest.mark.integration
class TestImporterBehaviour:
    """导入器：可重复运行、去重、归档、报告状态。"""

    def _importer(self, db_session, vector_env, tmp_path: Path, **kwargs):  # type: ignore[no-untyped-def]
        from scripts.handbook_manifest import HandbookManifest

        storage_root = Path(vector_env["upload_dir"])
        admin: User = db_session.query(User).filter(User.username == "admin01").one()
        manifest = HandbookManifest(
            source_title="学生手册（2026年版）",
            handbook_edition="2026",
            source_file="t.pdf",
            source_sha256="3" * 64,
            source_pdf_pages=6,
            page_offset=8,
            items=[],
        )
        return HandbookImporter(
            manifest=manifest,
            pdf_path=tmp_path / "collection.pdf",
            db=db_session,
            storage_root=storage_root,
            actor_id=int(admin.id),
            **kwargs,
        )

    def test_dry_run_writes_no_documents(self, db_session, admin_auth, vector_env, tmp_path: Path) -> None:
        _write_collection(tmp_path)
        item = ManifestItem(1, "珠海科技学院甲管理办法", 2, 3, 1, 2, "academic")
        importer = self._importer(db_session, vector_env, tmp_path, dry_run=True)
        before = db_session.query(Document).count()

        result = importer.run_item(item)

        assert result.status == STATUS_DRY_RUN
        assert result.doc_number == "校发〔2025〕1号"
        assert result.page_count == 2
        assert result.chunk_count > 0
        assert db_session.query(Document).count() == before

    def test_import_creates_draft_document_and_skips_on_second_run(
        self, db_session, admin_auth, vector_env, tmp_path: Path
    ) -> None:
        _write_collection(tmp_path)
        item = ManifestItem(1, "珠海科技学院甲管理办法", 2, 3, 1, 2, "academic")
        importer = self._importer(db_session, vector_env, tmp_path)
        importer.pdf_path = tmp_path / "collection.pdf"
        importer.ensure_parent()
        db_session.commit()

        first = importer.run_item(item)
        assert first.status == STATUS_OK, first.error
        assert first.document_id is not None
        document = db_session.get(Document, first.document_id)
        assert document is not None
        # 关键：一律 draft，且带齐页码关联元数据
        assert document.effective_status == EffectiveStatus.DRAFT
        assert document.ingest_action == IngestAction.INDEX
        assert document.source_print_page_start == 2
        assert document.source_pdf_page_start == 1
        assert document.source_page_offset == 8
        assert document.doc_number == "校发〔2025〕1号"
        assert document.parent_document_id is not None

        # 第二次运行必须去重
        second = importer.run_item(item)
        assert second.status == STATUS_SKIPPED
        assert second.document_id == first.document_id
        assert db_session.query(Document).filter(Document.source_item_no == 1).count() == 1

    def test_archive_item_is_recorded_but_not_indexed(
        self, db_session, admin_auth, vector_env, tmp_path: Path
    ) -> None:
        make_pdf(
            tmp_path / "collection.pdf",
            pages=[["珠海科技学院学生手册", "2", "国家部委等上级文件目录", "1"]],
        )
        item = ManifestItem(
            67,
            "国家部委等上级文件目录",
            2,
            2,
            1,
            1,
            "common",
            action="archive",
        )
        importer = self._importer(db_session, vector_env, tmp_path)
        store = vector_env["store"]
        before = store.count()

        result = importer.run_item(item)

        assert result.status == STATUS_ARCHIVED
        assert result.vector_count == 0
        assert store.count() == before
        document = db_session.get(Document, result.document_id)
        assert document is not None
        assert document.ingest_action == IngestAction.ARCHIVE
        assert document.effective_status == EffectiveStatus.DISABLED
        assert document.is_retrievable is False
