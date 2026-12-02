"""数据库命名约定与公共模型基类。

统一约束与索引命名，确保 Alembic 生成的迁移在 MySQL 上可重复执行、可回滚
（MySQL 不允许无名约束，缺少命名约定会导致 autogenerate 与降级删除失效）。
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base

# MySQL 中 DATETIME 的默认值统一使用 CURRENT_TIMESTAMP。
# 注意不要用 func.now()：它在 MySQL 方言下渲染为 now()，与数据库反射回来的
# CURRENT_TIMESTAMP 不一致，会导致 alembic autogenerate 每次都产生虚假的
# modify_default 差异。
NOW_DEFAULT = text("CURRENT_TIMESTAMP")

# MySQL 约束命名约定：%(constraint_name)s 支持在迁移中按名删除约束
# 直接作用于 Base 已绑定的 MetaData，后续所有模型自动继承
NAMING_CONVENTION = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_N_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}
Base.metadata.naming_convention = NAMING_CONVENTION


class TimestampMixin:
    """创建时间 / 更新时间。使用数据库时间，避免应用与数据库时钟不一致。"""

    created_at: Mapped[datetime] = mapped_column(
        DateTime,
        server_default=NOW_DEFAULT,
        nullable=False,
        comment="创建时间",
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        server_default=NOW_DEFAULT,
        onupdate=NOW_DEFAULT,
        nullable=False,
        comment="更新时间",
    )
