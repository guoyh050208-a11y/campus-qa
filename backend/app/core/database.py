"""数据库连接与会话管理（SQLAlchemy 2.0 同步引擎 + PyMySQL）。

阶段 1 只提供引擎、会话工厂与依赖注入；阶段 2 在此之上定义 ORM 模型与 Alembic 迁移。
"""

from __future__ import annotations

from collections.abc import Generator, Iterator
from contextlib import contextmanager

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.core.config import settings


# 全项目统一的声明式基类，阶段 2 的模型继承它
class Base(DeclarativeBase):
    """ORM 声明式基类。"""


def _create_engine() -> Engine:
    kwargs: dict[str, object] = {
        "echo": settings.db_echo,
        "pool_pre_ping": True,  # 断线自动重连，避免 MySQL 8 小时断连问题
        "pool_recycle": settings.db_pool_recycle,
        "future": True,
    }
    if not settings.database_url.startswith("sqlite"):
        kwargs["pool_size"] = settings.db_pool_size
        kwargs["max_overflow"] = settings.db_max_overflow
    return create_engine(settings.database_url, **kwargs)


engine: Engine = _create_engine()

SessionLocal = sessionmaker(
    bind=engine,
    autoflush=False,
    autocommit=False,
    expire_on_commit=False,
    class_=Session,
)


def get_db() -> Generator[Session, None, None]:
    """FastAPI 依赖：每请求一个会话，请求结束自动关闭。

    事务边界由 Service 层显式控制（commit/rollback），此处只保证会话释放。
    """
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


@contextmanager
def session_scope() -> Iterator[Session]:
    """脚本与后台任务使用的事务上下文：异常自动回滚。"""
    db = SessionLocal()
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def check_database() -> tuple[bool, str]:
    """健康检查：返回 (是否可用, 说明)。"""
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        return True, "ok"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"
