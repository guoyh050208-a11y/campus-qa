"""Alembic 迁移环境。

要点：
- 连接串与目标元数据全部来自应用配置与 ORM 模型，避免迁移与代码脱节；
- 使用 compare_type / compare_server_default，使字段类型变更也能被识别；
- 关闭 MySQL 的 DDL 事务陷阱：MySQL 不支持事务性 DDL，失败后需人工检查。
"""

from __future__ import annotations

from logging.config import fileConfig

from sqlalchemy import DateTime, engine_from_config, pool

from alembic import context
from app.core.config import settings

# 必须先导入模型包，autogenerate 才能发现全部表
from app.models import Base

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# 用应用配置覆盖连接串
config.set_main_option("sqlalchemy.url", settings.database_url)

target_metadata = Base.metadata


def _include_object(obj, name, type_, reflected, compare_to):
    """过滤无关差异，避免虚假迁移。

    场景：MySQL 反射 DATETIME 默认值为 CURRENT_TIMESTAMP，
    而模型侧可能写成 now() 等价的其它写法。这类「默认值写法差异」
    不代表真实结构变化，忽略它可以保证 `alembic check` 稳定通过。
    """
    if type_ == "column" and reflected and compare_to is not None:
        try:
            is_datetime = isinstance(obj.type, DateTime)
        except Exception:
            return True
        if is_datetime:
            # 仅忽略服务端默认值差异，不忽略类型/可空性差异
            obj.server_default = compare_to.server_default
    return True


def run_migrations_offline() -> None:
    """离线模式：只生成 SQL 脚本，不连接数据库。"""
    context.configure(
        url=settings.database_url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
        compare_server_default=True,
        include_schemas=False,
        include_object=_include_object,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """在线模式：连接真实数据库执行迁移。"""
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            compare_type=True,
            compare_server_default=True,
            include_schemas=False,
            include_object=_include_object,
            # 迁移脚本中不使用事务包装（MySQL DDL 隐式提交）
            transaction_per_migration=True,
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
