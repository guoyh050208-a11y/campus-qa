"""add handbook parent/child metadata and print/pdf page linkage

阶段 5.6 步骤 3（父子文档、原书印刷页与 PDF 物理页关联）新增字段。

`documents` 新增
-----------------
- `parent_document_id`：指向父记录（整本《学生手册（2026年版）》）；
- `parent_sha256`：父文件 SHA-256，用于校验「子文档来自哪一版父文件」；
- `source_title` / `handbook_edition`：来源合集标题与版次（如 `学生手册（2026年版）` / `2026`）；
- `source_item_no`：在拆分清单中的序号（1~67），便于导入结果对账；
- `source_print_page_start` / `source_print_page_end`：原书**印刷页码**闭区间；
- `source_pdf_page_start` / `source_pdf_page_end`：原 PDF **物理页码**闭区间；
- `source_page_offset`：子文档本地页 → 原书印刷页的固定偏移
  （本书实测 `PDF 物理页 = 印刷页 + 8`，因此 `offset = 8`）；
- `ingest_action`：`index`（入向量库）或 `archive`（仅归档，默认不参与问答）。

`document_chunks` 新增
----------------------
- `print_page`：该分块对应的原书印刷页；
- `pdf_page`：该分块对应的原 PDF 物理页。

页码语义（重要）
----------------
`document_chunks.page_number` 与 Milvus 的 `page_number` 保存的是**面向用户的页码**：

- 普通文档：PDF 物理页（与阶段 3 行为一致，未改变）；
- 学生手册拆分文档：**原书印刷页**，这样引用可以直接写成「第 247 页」；
- 原 PDF 物理页同时保存在 `pdf_page` 中，可回到 352 页的原件。

设计取舍：没有改动 Milvus Collection 的字段（那需要重建集合与全量重索引）。
引用所需的页码已经写入 Milvus 的 `page_number`，而完整的「印刷页 ↔ 物理页」
映射保存在 MySQL 侧，两者通过 `document_id` 关联。

Revision ID: 3a6c9e14d8f7
Revises: 7d3f1c8a5b62
Create Date: 2026-09-21 23:40:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "3a6c9e14d8f7"
down_revision: str | None = "7d3f1c8a5b62"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # ---- documents：父子关系与来源合集元数据 ----
    op.add_column(
        "documents",
        sa.Column(
            "parent_document_id",
            sa.BigInteger(),
            nullable=True,
            comment="父文档 ID（学生手册整本记录）",
        ),
    )
    op.add_column(
        "documents",
        sa.Column("parent_sha256", sa.String(length=64), nullable=True, comment="父文件 SHA-256"),
    )
    op.add_column(
        "documents",
        sa.Column(
            "source_title", sa.String(length=255), nullable=True, comment="来源合集标题，如学生手册（2026年版）"
        ),
    )
    op.add_column(
        "documents",
        sa.Column("handbook_edition", sa.String(length=16), nullable=True, comment="来源合集版次"),
    )
    op.add_column(
        "documents",
        sa.Column("source_item_no", sa.Integer(), nullable=True, comment="在拆分清单中的序号"),
    )
    op.add_column(
        "documents",
        sa.Column("source_print_page_start", sa.Integer(), nullable=True, comment="原书印刷页起"),
    )
    op.add_column(
        "documents",
        sa.Column("source_print_page_end", sa.Integer(), nullable=True, comment="原书印刷页止"),
    )
    op.add_column(
        "documents",
        sa.Column("source_pdf_page_start", sa.Integer(), nullable=True, comment="原 PDF 物理页起"),
    )
    op.add_column(
        "documents",
        sa.Column("source_pdf_page_end", sa.Integer(), nullable=True, comment="原 PDF 物理页止"),
    )
    op.add_column(
        "documents",
        sa.Column(
            "source_page_offset",
            sa.Integer(),
            nullable=True,
            comment="子文档本地页换算为原书印刷页的偏移",
        ),
    )
    op.add_column(
        "documents",
        sa.Column(
            "ingest_action",
            sa.String(length=16),
            nullable=False,
            server_default="index",
            comment="处理方式：index 入向量库 / archive 仅归档",
        ),
    )
    op.create_foreign_key(
        "fk_documents_parent_document_id",
        "documents",
        "documents",
        ["parent_document_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index("ix_documents_parent_document_id", "documents", ["parent_document_id"])

    # ---- document_chunks：分块级页码关联 ----
    op.add_column(
        "document_chunks",
        sa.Column("print_page", sa.Integer(), nullable=True, comment="原书印刷页"),
    )
    op.add_column(
        "document_chunks",
        sa.Column("pdf_page", sa.Integer(), nullable=True, comment="原 PDF 物理页"),
    )


def downgrade() -> None:
    op.drop_column("document_chunks", "pdf_page")
    op.drop_column("document_chunks", "print_page")

    op.drop_index("ix_documents_parent_document_id", table_name="documents")
    op.drop_constraint("fk_documents_parent_document_id", "documents", type_="foreignkey")
    op.drop_column("documents", "ingest_action")
    op.drop_column("documents", "source_page_offset")
    op.drop_column("documents", "source_pdf_page_end")
    op.drop_column("documents", "source_pdf_page_start")
    op.drop_column("documents", "source_print_page_end")
    op.drop_column("documents", "source_print_page_start")
    op.drop_column("documents", "source_item_no")
    op.drop_column("documents", "handbook_edition")
    op.drop_column("documents", "source_title")
    op.drop_column("documents", "parent_sha256")
    op.drop_column("documents", "parent_document_id")
