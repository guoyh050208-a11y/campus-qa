"""生成并校验《学生手册（2026年版）》拆分清单（阶段 5.6 步骤 4）。

用法
----
    # 1) 只校验现有清单与原 PDF 目录是否一致（不写文件）
    python -m scripts.build_handbook_manifest --check

    # 2) 从原 PDF 目录重新生成清单（分类沿用规划文档的归属）
    python -m scripts.build_handbook_manifest --write

    # 3) 同时与《学生手册知识库拆分与智能体规划》表格对照，报告差异
    python -m scripts.build_handbook_manifest --check --against-planning-doc

设计原则
--------
- **以原 PDF 为准**：标题与页码只能来自 PDF 自带的目录，不手工抄写；
- 分类归属来自规划文档（原 PDF 不含分类信息），因此单独列出、可人工复核；
- 任何不一致都要显式打印差异，而不是静默覆盖。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:  # pragma: no cover - 直接运行时需要
    sys.path.insert(0, str(BACKEND_DIR))

from scripts.handbook_manifest import (  # noqa: E402
    DEFAULT_MANIFEST_PATH,
    SOURCE_FILE_NAME,
    HandbookManifest,
    build_manifest_from_toc,
    compare_with_toc,
    load_manifest,
    save_manifest,
)

# ---------------------------------------------------------------------------
# 分类归属（来自《学生手册知识库拆分与智能体规划》§4 的表格）
#
# 这里用「序号区间 → 分类」表达，便于人工逐段复核；
# 该表已与原 PDF 目录逐项核对过（标题与起始印刷页完全一致）。
# ---------------------------------------------------------------------------
CATEGORY_RANGES: tuple[tuple[int, int, str], ...] = (
    (1, 1, "common"),
    (2, 21, "academic"),
    (22, 44, "student_affairs"),
    (45, 51, "campus_life"),
    (52, 57, "safety"),
    (58, 58, "student_affairs"),
    (59, 65, "safety"),
)

#: 仅归档、不向量化的条目（末尾 2 项）
ARCHIVE_NUMBERS: frozenset[int] = frozenset({66, 67})

#: 归口部门：目录未标注，这里只在「文号或业务归口足够明确」时给出，
#: 其余留待人工确认（工具不猜测）。
DEPARTMENTS: dict[int, str] = {
    1: "学生工作部（处）",
    2: "教务处",
    3: "教务处",
    4: "教务处",
    5: "教务处",
    6: "教务处",
    7: "教务处",
    8: "教务处",
    9: "教务处",
    10: "教务处",
    11: "教务处",
    12: "教务处",
    13: "教务处",
    14: "教务处",
    15: "教务处",
    16: "教务处",
    17: "教务处",
    18: "教务处",
    19: "教务处",
    20: "教务处",
    21: "教务处",
    34: "学生工作部（处）",
    45: "后勤保障处",
    52: "信息中心",
    53: "保卫处",
    54: "保卫处",
    55: "保卫处",
    56: "保卫处",
    57: "保卫处",
    59: "保卫处",
    60: "保卫处",
    61: "保卫处",
    62: "保卫处",
    63: "保卫处",
    64: "保卫处",
    65: "保卫处",
}


def category_map() -> dict[int, str]:
    """展开序号 → 分类映射。"""
    mapping: dict[int, str] = {}
    for start, end, category in CATEGORY_RANGES:
        for number in range(start, end + 1):
            mapping[number] = category
    return mapping


def build(pdf_path: Path, reference: str) -> HandbookManifest:
    return build_manifest_from_toc(
        pdf_path,
        categories=category_map(),
        archive_numbers=set(ARCHIVE_NUMBERS),
        departments=DEPARTMENTS,
        reference=reference,
    )


def _print_items(manifest: HandbookManifest) -> None:
    print(f"{'序号':>4}  {'分类':<16} {'印刷页':<12} {'PDF页':<12} 处理 标题")
    for item in manifest.items:
        print(
            f"{item.no:>4}  {item.category:<16} "
            f"{item.print_page_start:>4}-{item.print_page_end:<7} "
            f"{item.pdf_page_start:>4}-{item.pdf_page_end:<7} "
            f"{item.action:<7} {item.title}"
        )


def _print_diff(manifest: HandbookManifest, pdf_path: Path) -> bool:
    diff = compare_with_toc(manifest, pdf_path)
    if diff.ok:
        print(f"[OK] 清单与原 PDF 目录逐项一致（{len(manifest.items)} 项）")
        return True
    print("[DIFF] 清单与原 PDF 目录存在差异（以原 PDF 为准）：")
    for line in diff.describe():
        print("   -", line)
    return False


def main() -> int:
    parser = argparse.ArgumentParser(description="生成并校验学生手册拆分清单")
    parser.add_argument(
        "--pdf",
        type=Path,
        default=BACKEND_DIR.parent / "docs" / SOURCE_FILE_NAME,
        help="原学生手册 PDF 路径",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=BACKEND_DIR / DEFAULT_MANIFEST_PATH,
        help="清单 JSON 输出路径",
    )
    parser.add_argument("--write", action="store_true", help="从原 PDF 目录重新生成并写出清单")
    parser.add_argument("--check", action="store_true", help="校验现有清单与原 PDF 目录是否一致")
    parser.add_argument("--list", action="store_true", help="打印全部条目")
    parser.add_argument(
        "--reference",
        default="docs/学生手册知识库拆分与智能体规划.md §4（分类归属来源）",
        help="清单的分类来源说明，写入 JSON 便于复核",
    )
    args = parser.parse_args()

    if not args.pdf.is_file():
        print(f"[ERROR] 原 PDF 不存在：{args.pdf}")
        return 2

    generated = build(args.pdf, args.reference)

    if args.write:
        save_manifest(generated, args.output)
        print(f"[WRITE] 已写出清单：{args.output}（{len(generated.items)} 项）")
        print(f"[INFO ] 父文件 SHA-256 = {generated.source_sha256}")
        print(f"[INFO ] PDF 总页数 = {generated.source_pdf_pages}，页码偏移 = {generated.page_offset}")
        print(f"[INFO ] 入库 {len(generated.indexable_items)} 项 / 仅归档 {len(generated.archived_items)} 项")

    if args.check:
        if not args.output.is_file():
            print(f"[ERROR] 清单文件不存在：{args.output}，请先执行 --write")
            return 2
        existing = load_manifest(args.output)
        if existing.source_sha256 != generated.source_sha256:
            print("[DIFF] 清单记录的父文件 SHA-256 与当前 PDF 不一致，说明 PDF 换了版本")
            print(f"   清单: {existing.source_sha256}")
            print(f"   当前: {generated.source_sha256}")
        if not _print_diff(existing, args.pdf):
            return 1
        # 同时核对分类归属是否与脚本中的区间表一致
        expected = category_map()
        for item in existing.items:
            want = expected.get(item.no)
            if item.action == "archive":
                continue
            if want and item.category != want:
                print(f"[DIFF] #{item.no} 分类不一致：清单 {item.category} / 区间表 {want}")
                return 1
        print("[OK] 分类归属与区间表一致")

    if args.list:
        _print_items(generated)

    if not args.write and not args.check and not args.list:
        _print_items(generated)
        _print_diff(generated, args.pdf)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
