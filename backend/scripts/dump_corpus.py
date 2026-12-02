"""（开发辅助）导出真实语料的分块内容，供人工撰写测试集时核对事实。

只读，不修改任何数据。输出 JSON 供人阅读与检索，不参与运行链路。

用法：
    python -m scripts.dump_corpus --out data/eval/_corpus_dump.json
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select

from app.core.database import SessionLocal
from app.models.document import Document, DocumentChunk


def main() -> int:
    parser = argparse.ArgumentParser(description="导出真实语料分块内容（只读）")
    parser.add_argument("--out", default="data/eval/_corpus_dump.json")
    parser.add_argument("--status", default="effective", help="文档状态过滤，all 表示不过滤")
    args = parser.parse_args()

    with SessionLocal() as db:
        stmt = select(Document).order_by(Document.id)
        if args.status != "all":
            stmt = stmt.where(Document.effective_status == args.status)
        documents = list(db.scalars(stmt))

        payload: list[dict] = []
        for doc in documents:
            chunks = list(
                db.scalars(
                    select(DocumentChunk)
                    .where(DocumentChunk.document_id == doc.id)
                    .order_by(DocumentChunk.chunk_index)
                )
            )
            payload.append(
                {
                    "document_id": doc.id,
                    "title": doc.title,
                    "category": doc.category,
                    "department": doc.department,
                    "effective_status": doc.effective_status,
                    "published_at": str(doc.published_at or ""),
                    "source_url": doc.source_url,
                    "chunk_count": len(chunks),
                    "chunks": [
                        {
                            "chunk_index": item.chunk_index,
                            "heading": item.heading,
                            "page_number": item.page_number,
                            "print_page": getattr(item, "print_page", None),
                            "content": item.content,
                        }
                        for item in chunks
                    ],
                }
            )

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")

    total_chunks = sum(item["chunk_count"] for item in payload)
    print(f"documents={len(payload)} chunks={total_chunks} out={out_path}")
    for item in payload:
        print(f"  #{item['document_id']} {item['title']} [{item['category']}] {item['chunk_count']} chunks")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
