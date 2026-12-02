"""学生手册拆分清单校验测试（阶段 5.6 步骤 3/4）。

核心要求：清单必须**可复核**——标题、页码、分类、处理方式都要能对着
原 PDF 自带的目录逐项验证，而不是靠人工抄写。

本文件使用仓库内真实的学生手册 PDF（存在时）验证清单，另外用合成数据
验证差异检测本身是否有效（避免「永远返回一致」的假校验）。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts.build_handbook_manifest import ARCHIVE_NUMBERS, category_map
from scripts.handbook_manifest import (
    DEFAULT_MANIFEST_PATH,
    PAGE_OFFSET,
    SOURCE_FILE_NAME,
    HandbookManifest,
    ManifestItem,
    compare_with_toc,
    extract_toc_items,
    load_manifest,
    save_manifest,
)

pytestmark = pytest.mark.unit

BACKEND_DIR = Path(__file__).resolve().parents[1]
PROJECT_ROOT = BACKEND_DIR.parent
HANDBOOK_PDF = PROJECT_ROOT / "docs" / SOURCE_FILE_NAME
MANIFEST_PATH = BACKEND_DIR / DEFAULT_MANIFEST_PATH

requires_pdf = pytest.mark.skipif(not HANDBOOK_PDF.is_file(), reason="学生手册原件不在仓库中")
requires_manifest = pytest.mark.skipif(not MANIFEST_PATH.is_file(), reason="清单文件不存在")


@pytest.fixture(scope="module")
def manifest() -> HandbookManifest:
    if not MANIFEST_PATH.is_file():
        pytest.skip(f"清单文件不存在：{MANIFEST_PATH}")
    return load_manifest(MANIFEST_PATH)


class TestManifestFile:
    """清单文件自身结构。"""

    @requires_manifest
    def test_has_67_items_with_65_indexable(self, manifest: HandbookManifest) -> None:
        assert len(manifest.items) == 67
        assert len(manifest.indexable_items) == 65
        assert len(manifest.archived_items) == 2

    @requires_manifest
    def test_last_two_items_are_archive_only(self, manifest: HandbookManifest) -> None:
        archived = {item.no for item in manifest.archived_items}
        assert archived == set(ARCHIVE_NUMBERS) == {66, 67}

    @requires_manifest
    def test_source_metadata(self, manifest: HandbookManifest) -> None:
        assert manifest.source_title == "学生手册（2026年版）"
        assert manifest.handbook_edition == "2026"
        assert manifest.source_pdf_pages == 352
        assert manifest.page_offset == PAGE_OFFSET == 8
        assert len(manifest.source_sha256) == 64

    @requires_manifest
    def test_categories_match_the_planning_document(self, manifest: HandbookManifest) -> None:
        expected = category_map()
        for item in manifest.items:
            if not item.is_indexable:
                continue
            assert item.category == expected[item.no], f"#{item.no} 分类与规划文档不一致"
        from collections import Counter

        counter = Counter(item.category for item in manifest.indexable_items)
        assert counter == {
            "academic": 20,
            "student_affairs": 24,
            "campus_life": 7,
            "safety": 13,
            "common": 1,
        }

    @requires_manifest
    def test_page_ranges_are_contiguous_closed_intervals(self, manifest: HandbookManifest) -> None:
        for index, item in enumerate(manifest.items[:-1]):
            assert item.print_page_end + 1 == manifest.items[index + 1].print_page_start
        for item in manifest.items:
            assert item.print_page_start <= item.print_page_end
            assert item.pdf_page_count == item.page_count

    @requires_manifest
    def test_pdf_page_equals_print_page_plus_offset(self, manifest: HandbookManifest) -> None:
        for item in manifest.items:
            assert item.pdf_page_start == item.print_page_start + PAGE_OFFSET
            assert item.pdf_page_end == item.print_page_end + PAGE_OFFSET

    @requires_manifest
    def test_pages_stay_inside_the_pdf(self, manifest: HandbookManifest) -> None:
        assert manifest.items[0].pdf_page_start == 10
        assert manifest.items[-1].pdf_page_end == manifest.source_pdf_pages == 352

    @requires_manifest
    def test_effective_status_is_draft_or_published_only(self, manifest: HandbookManifest) -> None:
        """未经人工确认不得生效。

        导入默认全部 `draft`；只有清单里显式标记为 `effective` 的条目
        （阶段 5.6 试发布的 5 份）才允许生效。
        """
        statuses = {item.effective_status for item in manifest.items}
        assert statuses <= {"draft", "effective"}
        published = {item.no for item in manifest.items if item.effective_status == "effective"}
        assert published == {1, 9, 22, 45, 55}
        # 归档项不会生效
        for item in manifest.archived_items:
            assert item.effective_status == "draft"

    @requires_manifest
    def test_human_review_list_is_present(self, manifest: HandbookManifest) -> None:
        assert len(manifest.needs_human_review) >= 3
        joined = " ".join(manifest.needs_human_review)
        assert "发布日期" in joined
        assert "生效状态" in joined

    def test_safe_file_stem_is_filesystem_safe(self) -> None:
        item = ManifestItem(
            no=5,
            title="珠海科技学院学生学籍注册信息变更管理办法（修订）",
            print_page_start=44,
            print_page_end=47,
            pdf_page_start=52,
            pdf_page_end=55,
            category="academic",
        )
        stem = item.safe_file_stem
        assert stem.startswith("05_")
        assert not any(char in stem for char in '\\/:*?"<>|')
        assert " " not in stem

    def test_round_trip_save_and_load(self, tmp_path: Path) -> None:
        original = HandbookManifest(
            source_title="测试合集",
            handbook_edition="2026",
            source_file="t.pdf",
            source_sha256="a" * 64,
            source_pdf_pages=10,
            page_offset=8,
            items=[
                ManifestItem(
                    no=1,
                    title="测试规章",
                    print_page_start=1,
                    print_page_end=2,
                    pdf_page_start=9,
                    pdf_page_end=10,
                    category="common",
                )
            ],
        )
        path = tmp_path / "m.json"
        save_manifest(original, path)
        loaded = load_manifest(path)
        assert loaded.items[0].title == "测试规章"
        assert loaded.items[0].pdf_page_end == 10
        assert json.loads(path.read_text(encoding="utf-8"))["items"][0]["no"] == 1

    def test_select_and_skip(self, tmp_path: Path) -> None:
        items = [
            ManifestItem(
                no=no,
                title=f"规章{no}",
                print_page_start=no,
                print_page_end=no,
                pdf_page_start=no + 8,
                pdf_page_end=no + 8,
                category="common",
                action="archive" if no == 3 else "index",
            )
            for no in (1, 2, 3)
        ]
        manifest = HandbookManifest("t", "2026", "t.pdf", "b" * 64, 10, 8, items)
        assert [item.no for item in manifest.select()] == [1, 2]
        assert [item.no for item in manifest.select(None, only_indexable=False)] == [1, 2, 3]
        assert [item.no for item in manifest.select([3], only_indexable=False)] == [3]


@requires_pdf
@requires_manifest
class TestManifestAgainstRealPdf:
    """清单与原 PDF 目录的逐项一致性（**本阶段最重要的可复核断言**）。"""

    def test_toc_has_67_entries(self) -> None:
        toc = extract_toc_items(HANDBOOK_PDF)
        assert len(toc) == 67
        assert toc[0].title == "珠海科技学院学生管理规定"
        assert toc[0].print_page == 2
        assert toc[-1].title == "国家部委等上级文件目录"
        assert toc[-1].print_page == 344

    def test_manifest_matches_toc_exactly(self, manifest: HandbookManifest) -> None:
        diff = compare_with_toc(manifest, HANDBOOK_PDF)
        assert diff.ok, "清单与原 PDF 目录存在差异：\n" + "\n".join(diff.describe())

    def test_source_sha256_matches_file(self, manifest: HandbookManifest) -> None:
        from scripts.handbook_manifest import file_sha256

        assert file_sha256(HANDBOOK_PDF) == manifest.source_sha256

    def test_first_page_of_each_item_starts_with_its_title(self, manifest: HandbookManifest) -> None:
        """抽查：每一条的起始物理页都应包含该条目标题（忽略折行与空格）。"""
        import re

        from pypdf import PdfReader

        reader = PdfReader(str(HANDBOOK_PDF))
        for item in manifest.items:
            text = reader.pages[item.pdf_page_start - 1].extract_text() or ""
            squeezed = re.sub(r"\s+", "", text)
            assert (
                re.sub(r"\s+", "", item.title) in squeezed
            ), f"#{item.no} 标题未出现在物理页 {item.pdf_page_start}"


class TestDiffDetection:
    """差异检测必须真的能发现不一致（防止「假校验」）。"""

    def _manifest(self) -> HandbookManifest:
        return HandbookManifest(
            source_title="测试",
            handbook_edition="2026",
            source_file="t.pdf",
            source_sha256="c" * 64,
            source_pdf_pages=10,
            page_offset=8,
            items=[
                ManifestItem(1, "甲规章", 1, 2, 9, 10, "common"),
                ManifestItem(2, "乙规章", 3, 3, 11, 11, "academic"),
            ],
        )

    @requires_pdf
    def test_detects_title_mismatch(self, manifest: HandbookManifest) -> None:
        broken = load_manifest(MANIFEST_PATH)
        broken.items[0] = ManifestItem(
            no=1,
            title="被篡改的标题",
            print_page_start=broken.items[0].print_page_start,
            print_page_end=broken.items[0].print_page_end,
            pdf_page_start=broken.items[0].pdf_page_start,
            pdf_page_end=broken.items[0].pdf_page_end,
            category=broken.items[0].category,
        )
        diff = compare_with_toc(broken, HANDBOOK_PDF)
        assert not diff.ok
        assert any("标题不一致" in line for line in diff.describe())

    @requires_pdf
    def test_detects_page_mismatch(self, manifest: HandbookManifest) -> None:
        broken = load_manifest(MANIFEST_PATH)
        first = broken.items[0]
        broken.items[0] = ManifestItem(
            no=1,
            title=first.title,
            print_page_start=first.print_page_start + 1,
            print_page_end=first.print_page_end,
            pdf_page_start=first.pdf_page_start + 1,
            pdf_page_end=first.pdf_page_end,
            category=first.category,
        )
        diff = compare_with_toc(broken, HANDBOOK_PDF)
        assert not diff.ok
        assert any("起始印刷页不一致" in line for line in diff.describe())

    @requires_pdf
    def test_detects_missing_item(self, manifest: HandbookManifest) -> None:
        broken = load_manifest(MANIFEST_PATH)
        broken.items = broken.items[:-1]
        diff = compare_with_toc(broken, HANDBOOK_PDF)
        assert not diff.ok
        assert 67 in diff.missing_in_manifest

    @requires_pdf
    def test_detects_non_contiguous_range(self, manifest: HandbookManifest) -> None:
        broken = load_manifest(MANIFEST_PATH)
        first = broken.items[0]
        broken.items[0] = ManifestItem(
            no=1,
            title=first.title,
            print_page_start=first.print_page_start,
            print_page_end=first.print_page_end - 1,
            pdf_page_start=first.pdf_page_start,
            pdf_page_end=first.pdf_page_end - 1,
            category=first.category,
        )
        diff = compare_with_toc(broken, HANDBOOK_PDF)
        assert not diff.ok
        assert any("闭区间页尾不一致" in line for line in diff.describe())
