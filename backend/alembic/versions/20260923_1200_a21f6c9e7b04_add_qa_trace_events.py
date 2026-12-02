"""Add durable public QA execution trace events.

Revision ID: a21f6c9e7b04
Revises: 3a6c9e14d8f7
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "a21f6c9e7b04"
down_revision: str | None = "3a6c9e14d8f7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("qa_records", sa.Column("run_id", sa.String(36), nullable=True))
    op.create_unique_constraint("uq_qa_records_run_id", "qa_records", ["run_id"])
    op.create_table(
        "qa_trace_events",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("qa_record_id", sa.BigInteger(), nullable=False),
        sa.Column("run_id", sa.String(36), nullable=False),
        sa.Column("sequence", sa.Integer(), nullable=False),
        sa.Column("node_type", sa.String(48), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("occurred_at", sa.DateTime(), nullable=False),
        sa.Column("elapsed_ms", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("details", sa.JSON(), nullable=False),
        sa.ForeignKeyConstraint(["qa_record_id"], ["qa_records.id"], ondelete="CASCADE"),
        sa.UniqueConstraint("run_id", "sequence", name="uq_qa_trace_run_sequence"),
    )
    op.create_index("ix_qa_trace_record", "qa_trace_events", ["qa_record_id"])


def downgrade() -> None:
    op.drop_index("ix_qa_trace_record", table_name="qa_trace_events")
    op.drop_table("qa_trace_events")
    op.drop_constraint("uq_qa_records_run_id", "qa_records", type_="unique")
    op.drop_column("qa_records", "run_id")
