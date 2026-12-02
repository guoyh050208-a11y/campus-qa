"""把学生手册指定条目切换为「生效中」（阶段 5.6 步骤 6）。

导入时所有文档一律为 `draft`，**必须由人工确认后才能生效**。本脚本是那个
人工确认动作的可复核执行入口：显式列出序号、执行后回读校验，并写入审计日志。

为什么必须重新同步向量库
------------------------
Milvus 的 `effective_status` 是**索引时写入的标量字段**，检索过滤就是按它做的。
只改 MySQL 不改向量库，资料在数据库里是「生效中」，却仍然检索不到
（或停用后仍被检索到）。`DocumentService.set_effective_status` 已经实现了
「复用已有向量、只覆盖标量字段」的同步，因此这里统一走该入口。

用法
----
    # 预览：只显示将要生效的条目，不做任何修改
    python -m scripts.publish_handbook_items --only 1,9,22,45,55 --dry-run

    # 执行
    python -m scripts.publish_handbook_items --only 1,9,22,45,55 \
        --reason "阶段 5.6 试发布：5 份代表性规章，人工确认后生效"
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:  # pragma: no cover
    sys.path.insert(0, str(BACKEND_DIR))

from app.core.config import settings  # noqa: E402
from app.core.database import SessionLocal  # noqa: E402
from app.core.logging import get_logger, setup_logging  # noqa: E402
from app.models.document import Document, EffectiveStatus, IngestAction  # noqa: E402
from app.models.identity import User  # noqa: E402
from app.repositories.user_repo import UserRepository  # noqa: E402
from app.services.document_service import DocumentService  # noqa: E402
from app.services.indexing_service import collect_retrievable_filter  # noqa: E402
from app.vector.store import MilvusStore  # noqa: E402

logger = get_logger(__name__)


def _parse_numbers(raw: str) -> list[int]:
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="把学生手册指定条目切换为生效中")
    parser.add_argument("--only", required=True, help="清单序号，如 1,9,22,45,55")
    parser.add_argument("--reason", default="人工确认后生效（阶段 5.6）", help="写入审计日志的原因")
    parser.add_argument("--dry-run", action="store_true", help="只预览，不修改")
    args = parser.parse_args(argv)

    setup_logging()
    numbers = _parse_numbers(args.only)
    store = MilvusStore()

    with SessionLocal() as db:
        rows = (
            db.query(Document)
            .filter(Document.source_item_no.in_(numbers))
            .filter(Document.parent_sha256.isnot(None))
            .order_by(Document.source_item_no)
            .all()
        )
        found = {int(row.source_item_no) for row in rows}
        missing = [item for item in numbers if item not in found]
        if missing:
            print(f"[错误] 清单中找不到这些序号：{missing}")
            return 2

        print(f"{'序号':>4} {'当前状态':<10} {'索引':<9} {'块':>5} {'向量':>5}  标题")
        for row in rows:
            vectors = store.count_by_document(int(row.id))
            print(
                f"{int(row.source_item_no or 0):>4} {row.effective_status:<10} "
                f"{row.index_status:<9} {int(row.chunk_count or 0):>5} {vectors:>5}  {row.title[:34]}"
            )

        blocked = [row for row in rows if row.ingest_action == IngestAction.ARCHIVE]
        if blocked:
            print(f"[错误] 这些条目是「仅归档」，不能生效：{[int(r.source_item_no) for r in blocked]}")
            return 2

        if args.dry_run:
            print("[预览] 未做任何修改（去掉 --dry-run 才会生效）")
            return 0

        admin: User | None = UserRepository(db).get_by_username(settings.bootstrap_admin_username)
        if admin is None:
            print(f"[错误] 未找到管理员账号 {settings.bootstrap_admin_username}")
            return 2

        service = DocumentService(db)
        for row in rows:
            service.set_effective_status(int(row.id), EffectiveStatus.EFFECTIVE, admin, reason=args.reason)

        db.expire_all()
        print()
        print(f"{'序号':>4} {'状态':<10} {'向量库状态':<12}  标题")
        problems: list[int] = []
        filter_expr = collect_retrievable_filter()
        for number in numbers:
            row = (
                db.query(Document)
                .filter(Document.source_item_no == number)
                .filter(Document.parent_sha256.isnot(None))
                .one()
            )
            # 回读向量库里的 effective_status，确认同步生效
            in_vector = {
                str(item.get("effective_status", ""))
                for item in store.client.query(
                    collection_name=store.collection_name,
                    filter=f"document_id == {int(row.id)}",
                    output_fields=["effective_status"],
                    limit=200,
                )
            }
            ok = row.effective_status == EffectiveStatus.EFFECTIVE and in_vector == {"effective"}
            if not ok:
                problems.append(number)
            print(
                f"{number:>4} {row.effective_status:<10} {','.join(sorted(in_vector)) or '-':<12}  "
                f"{'OK' if ok else '不一致'}  {row.title[:30]}"
            )

        print()
        print(f"[检索过滤表达式] {filter_expr or '(未限制，测试环境)'}")
        if problems:
            print(f"[失败] 状态未同步的条目：{problems}")
            return 1
        print(f"[完成] {len(numbers)} 份已生效，且向量库状态已同步")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
