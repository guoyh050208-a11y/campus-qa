"""导入样例校园知识库（开发与端到端验证用）。

用法（在 backend/ 目录下）：
    .venv\\Scripts\\python.exe -m app.scripts.seed_samples
    .venv\\Scripts\\python.exe -m app.scripts.seed_samples --reset   # 先清空知识库

说明：样例资料为公开规章制度体裁的示例文本，正式使用时请在管理端上传学校真实文件。
"""

from __future__ import annotations

import argparse
import sys
from datetime import date
from pathlib import Path

from app.core.config import settings
from app.core.database import SessionLocal, engine
from app.core.logging import get_logger, setup_logging
from app.data.sample_documents import write_sample_documents
from app.models.identity import User
from app.repositories.document_repo import DocumentRepository
from app.repositories.pagination import PageParams
from app.repositories.user_repo import UserRepository
from app.services.document_service import DocumentService
from app.vector.store import MilvusStore

logger = get_logger(__name__)

# 样例资料落盘目录（位于 uploads 同级，不参与检索）
SAMPLES_DIR = settings.upload_path.parent / "samples"


def _resolve_actor(db) -> User:  # type: ignore[no-untyped-def]
    """找到用于记录上传人的管理员账号。"""
    repo = UserRepository(db)
    admin = repo.get_by_username(settings.bootstrap_admin_username)
    if admin is None:
        raise SystemExit(
            f"未找到管理员账号 {settings.bootstrap_admin_username}，"
            f"请先执行：python -m app.scripts.bootstrap"
        )
    return admin


def _all_documents(db) -> list:  # type: ignore[no-untyped-def]
    """取出全部文档（样例数量有限，一次取完即可）。"""
    result = DocumentRepository(db).list_documents(PageParams(page=1, page_size=100))
    return list(result.items)


def reset_knowledge_base(db, actor: User) -> int:  # type: ignore[no-untyped-def]
    """清空知识库（向量 + 文档记录），便于重复执行本脚本。"""
    service = DocumentService(db)
    removed = 0
    for document in _all_documents(db):
        try:
            service.delete_document(document.id, actor, "样例数据重置")
            removed += 1
        except Exception as exc:
            print(f"  [warn] 删除文档 {document.id} 失败：{exc}")
    return removed


def replace_existing(db, actor: User, titles: set[str]) -> int:
    """删除同名旧文档，保证脚本可重复执行。"""
    service = DocumentService(db)
    replaced = 0
    for document in _all_documents(db):
        if document.title in titles:
            service.delete_document(document.id, actor, "样例数据重新导入")
            print(f"  [替换] 已移除旧版本：{document.title}")
            replaced += 1
    return replaced


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="导入样例校园知识库")
    parser.add_argument("--reset", action="store_true", help="导入前清空现有知识库")
    parser.add_argument("--no-index", action="store_true", help="只入库不建立向量索引")
    args = parser.parse_args(argv)

    setup_logging()
    print(f"数据库：{settings.database_url_safe}")
    print(f"Milvus：{settings.milvus_uri} / 集合 {settings.milvus_collection}")

    documents = write_sample_documents(SAMPLES_DIR)
    print(f"样例资料目录：{SAMPLES_DIR}（{len(documents)} 份）")

    with SessionLocal() as db:
        actor = _resolve_actor(db)

        if args.reset:
            removed = reset_knowledge_base(db, actor)
            print(f"已清空知识库：{removed} 份文档及其向量")
        else:
            replaced = replace_existing(db, actor, {str(item["title"]) for item in documents})
            if replaced:
                print(f"已移除 {replaced} 份同名旧文档")

        created = 0
        for item in documents:
            path = Path(str(item["path"]))
            service = DocumentService(db)
            document, result = service.upload(
                filename=path.name,
                declared_mime="text/plain",
                content=path.read_bytes(),
                title=str(item["title"]),
                category=str(item["category"]),
                department=str(item["department"]),
                version="v2026.09",
                effective_status="effective",
                published_at=date.fromisoformat(str(item["published_at"])),
                effective_from=None,
                effective_to=None,
                doc_number=item.get("doc_number"),  # type: ignore[arg-type]
                source_url=str(item["source_url"]),
                summary=f"{item['department']}发布的{item['title']}",
                actor=actor,
                auto_index=not args.no_index,
            )
            created += 1
            chunks = result.chunk_count if result else 0
            print(f"  [入库] {document.title}（{chunks} 个分块）")

        stats = DocumentRepository(db).knowledge_statistics()
        print(
            f"完成：新增 {created} 份文档；知识库现有 文档 {stats['documents']} / "
            f"生效 {stats['effective_documents']} / 分块 {stats['chunks']}"
        )

    store = MilvusStore()
    print(f"Milvus 有效向量数：{store.count()}")

    engine.dispose()
    return 0


if __name__ == "__main__":
    sys.exit(main())
