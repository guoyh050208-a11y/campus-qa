"""Link staged policy documents to the active policy they replace.

Revision ID: 5f81c2d9a04e
Revises: a21f6c9e7b04
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "5f81c2d9a04e"
down_revision: str | None = "a21f6c9e7b04"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "documents",
        sa.Column(
            "supersedes_document_id",
            sa.BigInteger(),
            nullable=True,
            comment="本文件拟替代的上一版文档",
        ),
    )
    op.create_foreign_key(
        "fk_documents_supersedes_document_id_documents",
        "documents",
        "documents",
        ["supersedes_document_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_unique_constraint(
        "uq_documents_supersedes_document_id", "documents", ["supersedes_document_id"]
    )


def downgrade() -> None:
    op.drop_constraint("uq_documents_supersedes_document_id", "documents", type_="unique")
    op.drop_constraint("fk_documents_supersedes_document_id_documents", "documents", type_="foreignkey")
    op.drop_column("documents", "supersedes_document_id")
