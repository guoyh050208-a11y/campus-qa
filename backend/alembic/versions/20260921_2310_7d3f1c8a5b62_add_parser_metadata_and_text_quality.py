"""add parser metadata and text quality to documents

阶段 5.6 步骤 1（PDF 中文解析与文本质量闸门）新增四个字段，用于记录
**实际使用的解析引擎**与**文本质量评估结论**：

- `parser_engine`：实际产出正文的解析引擎（pypdf / pdftotext / python-docx / builtin-text）；
- `parser_version`：引擎版本号，便于复现同一份资料的解析结果；
- `text_quality_score`：文本质量综合评分（0~1，取各维度归一化后的最小值）；
- `text_quality_grade`：质量等级（ok / suspect / unusable）。

设计说明：

1. 解析引擎与质量结论属于**审计元数据**，因此落在 `documents` 上，
   管理端可以据此判断某份资料是否可信、是否需要重新解析；
2. 质量不合格时索引会失败并把原因写入 `index_error`，本迁移不改变该行为；
3. 只做 ADD COLUMN，属于可重复执行的幂等结构变更；存量记录为 NULL，
   读取侧按「未记录」处理，不影响既有资料与历史问答。

Revision ID: 7d3f1c8a5b62
Revises: 4c1d9a7be3f2
Create Date: 2026-09-21 23:10:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "7d3f1c8a5b62"
down_revision: str | None = "4c1d9a7be3f2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "documents",
        sa.Column(
            "parser_engine",
            sa.String(length=32),
            nullable=True,
            comment="实际解析引擎：pypdf/pdftotext/python-docx/builtin-text",
        ),
    )
    op.add_column(
        "documents",
        sa.Column(
            "parser_version",
            sa.String(length=32),
            nullable=True,
            comment="解析引擎版本号，便于复现解析结果",
        ),
    )
    op.add_column(
        "documents",
        sa.Column(
            "text_quality_score",
            sa.Float(),
            nullable=True,
            comment="文本质量综合评分 0~1（阶段 5.6）",
        ),
    )
    op.add_column(
        "documents",
        sa.Column(
            "text_quality_grade",
            sa.String(length=16),
            nullable=True,
            comment="文本质量等级：ok/suspect/unusable",
        ),
    )


def downgrade() -> None:
    op.drop_column("documents", "text_quality_grade")
    op.drop_column("documents", "text_quality_score")
    op.drop_column("documents", "parser_version")
    op.drop_column("documents", "parser_engine")
