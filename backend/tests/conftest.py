"""pytest 全局夹具。

阶段 2 起，认证与权限相关测试**使用真实 MySQL 数据库**，不使用内存数据库或 Mock：
- 复用与开发库同一套 Alembic 迁移建表；
- 每个测试函数在一个外层事务中执行，结束后回滚，保证互不污染；
- 测试库独立命名为 campus_qa_test，不影响开发库数据。

前置条件：`docker compose up -d mysql` 已启动，且测试库可访问。
"""

from __future__ import annotations

import os
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

# 保证可以 import app.*
BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

# ---------------------------------------------------------------------------
# 测试环境配置：必须在导入 app 之前设置（Settings 在导入时实例化）
# ---------------------------------------------------------------------------
TEST_DATABASE = os.environ.get("TEST_MYSQL_DATABASE", "campus_qa_test")
os.environ.setdefault("APP_ENV", "testing")
os.environ.setdefault("LOG_FORMAT", "console")
os.environ.setdefault("LOG_LEVEL", "WARNING")
os.environ.setdefault("RATE_LIMIT_ENABLED", "false")
os.environ.setdefault("SECRET_KEY", "testing-secret-key-not-for-production")
os.environ["MYSQL_DATABASE"] = TEST_DATABASE
# Milvus flush 的硬性截止时间：一次索引会触发「写入后 flush + 删除后 flush」两次等待，
# 默认 8 秒在负载高时会让单个集成测试突破 30 秒上限（实测）。
# 这里收到 3 秒：正常 flush 在 1~4 秒内完成，3 秒足以覆盖，异常时快速放弃。
os.environ.setdefault("MILVUS_FLUSH_TIMEOUT_SECONDS", "3")


# ---------------------------------------------------------------------------
# 应用与客户端
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def app_instance():  # type: ignore[no-untyped-def]
    """构建 FastAPI 应用实例（会话级，避免重复初始化日志）。"""
    from app.main import create_app

    return create_app()


@pytest.fixture(scope="session")
def client(app_instance) -> Iterator[object]:  # type: ignore[no-untyped-def]
    """同步测试客户端（未接管数据库依赖，用于不需落库的接口）。"""
    from fastapi.testclient import TestClient

    with TestClient(app_instance, raise_server_exceptions=False) as test_client:
        yield test_client


# ---------------------------------------------------------------------------
# 真实数据库
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def db_engine():  # type: ignore[no-untyped-def]
    """测试库引擎，并保证表结构已按最新迁移创建。"""
    from sqlalchemy import create_engine, text

    from alembic import command
    from alembic.config import Config
    from app.core.config import settings

    # 用管理连接确保测试库存在（迁移需要一个已存在的库）
    admin_url = (
        f"mysql+pymysql://root:{settings.mysql_root_password}"
        f"@{settings.mysql_host}:{settings.mysql_port}/?charset=utf8mb4"
    )
    admin_engine = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    with admin_engine.connect() as conn:
        conn.execute(
            text(
                f"CREATE DATABASE IF NOT EXISTS `{TEST_DATABASE}` "
                "CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
            )
        )
        conn.execute(text(f"GRANT ALL PRIVILEGES ON `{TEST_DATABASE}`.* TO '{settings.mysql_user}'@'%'"))
        conn.execute(text("FLUSH PRIVILEGES"))
    admin_engine.dispose()

    # 执行迁移建表
    alembic_cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    alembic_cfg.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    command.upgrade(alembic_cfg, "head")

    engine = create_engine(settings.database_url, pool_pre_ping=True, future=True)
    yield engine
    engine.dispose()


@pytest.fixture(scope="session")
def seeded_roles(db_engine):  # type: ignore[no-untyped-def]
    """写入权限点与内置角色（会话级一次即可）。"""
    from app.core.database import SessionLocal
    from app.scripts.bootstrap import bootstrap_permissions, bootstrap_roles

    with SessionLocal() as db:
        permissions = bootstrap_permissions(db)
        roles = bootstrap_roles(db, permissions)
        db.commit()
        return {code: role.id for code, role in roles.items()}


@pytest.fixture
def db_session(db_engine, seeded_roles) -> Iterator[object]:  # type: ignore[no-untyped-def]
    """每个测试一个外层事务，结束后整体回滚。

    依赖 seeded_roles 是有意为之：角色与权限必须在事务开始**之前**提交，
    否则 REPEATABLE READ 快照看不到它们（权限相关断言会拿不到数据）。

    Service 内部调用 commit() 只会提交到「外层事务」这个中间层；
    测试结束时的 rollback() 会把所有写入（含唯一约束占用、自增主键）全部撤销，
    因此测试之间互不影响，且被测代码走的仍是真实的 MySQL 事务与约束。
    """
    from sqlalchemy.orm import Session

    connection = db_engine.connect()
    transaction = connection.begin()
    session = Session(bind=connection, autoflush=False, expire_on_commit=False)
    try:
        yield session
    finally:
        session.close()
        transaction.rollback()
        connection.close()


@pytest.fixture
def api_client(db_session) -> Iterator[object]:  # type: ignore[no-untyped-def]
    """把应用的 get_db 依赖替换为测试事务会话的客户端。

    仍然访问真实 MySQL，只是让被测请求与测试用例共用一个可回滚的事务。
    """
    from fastapi.testclient import TestClient

    from app.core.database import get_db
    from app.main import create_app

    app = create_app()
    app.dependency_overrides[get_db] = lambda: db_session

    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client

    app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# 认证辅助
# ---------------------------------------------------------------------------


@pytest.fixture
def make_user(db_session):  # type: ignore[no-untyped-def]
    """创建用户的工厂夹具。默认密码 Passw0rd!234。"""
    from app.core.security import hash_password
    from app.models.identity import PasswordHistory, Role, User, UserStatus

    def _make(
        *,
        username: str,
        password: str = "Passw0rd!234",
        role_codes: tuple[str, ...] = ("student",),
        status: str = UserStatus.ACTIVE,
        is_superuser: bool = False,
        email: str | None = None,
        student_no: str | None = None,
        real_name: str | None = None,
        seed_password_history: bool = True,
    ) -> User:
        roles = db_session.query(Role).filter(Role.code.in_(list(role_codes))).all() if role_codes else []
        user = User(
            username=username,
            email=email or f"{username}@example.edu.cn",
            password_hash=hash_password(password),
            real_name=real_name or username,
            student_no=student_no,
            status=status,
            is_superuser=is_superuser,
        )
        user.roles = roles
        db_session.add(user)
        db_session.flush()

        # 与真实注册/管理员建号流程保持一致：初始密码写入历史表。
        # 历史表最后一条即「当前密码」，改密时的查重会跳过它。
        if seed_password_history:
            db_session.add(PasswordHistory(user_id=user.id, password_hash=user.password_hash))
            db_session.flush()
        return user

    return _make


@pytest.fixture
def login(api_client):  # type: ignore[no-untyped-def]
    """登录辅助：返回 (响应体 data, 认证头)。"""

    def _login(username: str, password: str = "Passw0rd!234") -> tuple[dict, dict[str, str]]:
        resp = api_client.post("/api/v1/auth/login", json={"username": username, "password": password})
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        headers = {"Authorization": f"Bearer {data['token']['access_token']}"}
        return data, headers

    return _login


@pytest.fixture
def student_auth(make_user, login) -> dict[str, str]:  # type: ignore[no-untyped-def]
    """已登录的学生账号认证头。"""
    make_user(username="stu2023001", password="Passw0rd!234")
    _, headers = login("stu2023001", "Passw0rd!234")
    return headers


@pytest.fixture
def admin_auth(make_user, login) -> dict[str, str]:  # type: ignore[no-untyped-def]
    """已登录的管理员账号认证头（admin 角色 + 超级管理员）。"""
    make_user(
        username="admin01",
        password="Passw0rd!234",
        role_codes=("admin",),
        is_superuser=True,
    )
    _, headers = login("admin01", "Passw0rd!234")
    return headers


@pytest.fixture
def assistant_auth(make_user, login) -> dict[str, str]:  # type: ignore[no-untyped-def]
    """已登录的知识库助管账号认证头（无用户管理权限）。"""
    make_user(username="assist01", password="Passw0rd!234", role_codes=("assistant",))
    _, headers = login("assist01", "Passw0rd!234")
    return headers


# ---------------------------------------------------------------------------
# Milvus 向量库夹具（阶段 3 起使用）
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def milvus_collection_name() -> str:
    """测试专用集合名，避免污染开发集合 campus_knowledge。"""
    return "campus_knowledge_test"


@pytest.fixture(scope="session")
def milvus_ready() -> bool:
    """检查 Milvus 是否可用；不可用时相关测试会被跳过而不是失败。"""
    from app.vector.store import MilvusStore

    return MilvusStore().ping()


@pytest.fixture
def vector_env(tmp_path_factory, milvus_collection_name, milvus_ready, monkeypatch):  # type: ignore[no-untyped-def]
    """把向量集合与上传目录切到测试环境。

    - 集合：独立的 campus_knowledge_test，测试结束后删除；
    - 上传目录：pytest 临时目录，测试结束后自动清理；
    - 模型设备：显式使用 CPU，避免测试期间占用显存。
    """
    if not milvus_ready:
        pytest.skip("Milvus 不可用，跳过向量相关测试")

    from app.core.config import settings
    from app.vector.store import MilvusStore

    upload_dir = tmp_path_factory.mktemp("uploads")
    monkeypatch.setattr(settings, "milvus_collection", milvus_collection_name)
    monkeypatch.setattr(settings, "upload_dir", str(upload_dir / "uploads"))
    monkeypatch.setattr(settings, "upload_tmp_dir", str(upload_dir / "tmp"))
    monkeypatch.setattr(settings, "embedding_device", "cpu")

    settings.ensure_directories()

    store = MilvusStore(collection_name=milvus_collection_name)
    if store.has_collection():
        store.client.drop_collection(milvus_collection_name)

    yield {"store": store, "collection": milvus_collection_name, "upload_dir": upload_dir}

    try:
        if store.has_collection():
            store.client.drop_collection(milvus_collection_name)
    except Exception:
        pass
