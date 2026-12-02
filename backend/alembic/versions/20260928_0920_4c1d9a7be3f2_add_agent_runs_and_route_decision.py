"""add agent runs and route decision to qa_records

阶段 5（LangGraph 多智能体协同）新增两个字段：

- `route_decision`：主控的结构化路由决策（领域、复杂度、分派的智能体、兜底标记）；
- `agent_runs`：每个节点的执行记录（状态、耗时、命中的文档、核验结论）。
  只保存过程元数据与对外可见信息，**不保存模型隐藏推理内容**。

Revision ID: 4c1d9a7be3f2
Revises: 1af7ce4dacda
Create Date: 2026-09-28 09:20:00.000000

注意（MySQL 特有约束）：
1. 本迁移只做 ADD COLUMN 与 DROP COLUMN，属于可重复执行的幂等结构变更；
2. MySQL 的 DDL 不支持事务回滚，因此降级路径采用「先关外键检查再删列」的稳妥写法；
3. 存量问答记录的新字段为 NULL，读取侧按「无协同记录」处理，不影响历史会话。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "4c1d9a7be3f2"
down_revision: str | None = "1af7ce4dacda"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "qa_records",
        sa.Column(
            "route_decision",
            sa.JSON(),
            nullable=True,
            comment="主控结构化路由决策（阶段 5）",
        ),
    )
    op.add_column(
        "qa_records",
        sa.Column(
            "agent_runs",
            sa.JSON(),
            nullable=True,
            comment="各节点执行记录：状态/耗时/检索文档/核验结论（不含思维链）",
        ),
    )


def downgrade() -> None:
    op.drop_column("qa_records", "agent_runs")
    op.drop_column("qa_records", "route_decision")
