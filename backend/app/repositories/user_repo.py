"""用户数据访问层。所有用户相关 SQL 集中于此，禁止在 Service 中拼接查询。"""

from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy import Select, or_, select
from sqlalchemy.orm import Session, selectinload

from app.models.identity import LoginSession, PasswordHistory, Role, User
from app.repositories.pagination import PageParams, PageResult, paginate


class UserRepository:
    """用户仓储。"""

    def __init__(self, db: Session) -> None:
        self.db = db

    # ------------------------------ 查询 ------------------------------

    def get_by_id(self, user_id: int) -> User | None:
        stmt = (
            select(User)
            .where(User.id == user_id)
            .options(selectinload(User.roles).selectinload(Role.permissions))
        )
        return self.db.execute(stmt).scalar_one_or_none()

    def get_by_username(self, username: str) -> User | None:
        stmt = (
            select(User)
            .where(User.username == username)
            .options(selectinload(User.roles).selectinload(Role.permissions))
        )
        return self.db.execute(stmt).scalar_one_or_none()

    def get_by_email(self, email: str) -> User | None:
        stmt = select(User).where(User.email == email)
        return self.db.execute(stmt).scalar_one_or_none()

    def get_by_student_no(self, student_no: str) -> User | None:
        stmt = select(User).where(User.student_no == student_no)
        return self.db.execute(stmt).scalar_one_or_none()

    def exists_username(self, username: str) -> bool:
        stmt = select(User.id).where(User.username == username).limit(1)
        return self.db.execute(stmt).scalar_one_or_none() is not None

    def exists_email(self, email: str) -> bool:
        stmt = select(User.id).where(User.email == email).limit(1)
        return self.db.execute(stmt).scalar_one_or_none() is not None

    def exists_student_no(self, student_no: str) -> bool:
        stmt = select(User.id).where(User.student_no == student_no).limit(1)
        return self.db.execute(stmt).scalar_one_or_none() is not None

    def list_users(
        self,
        params: PageParams,
        *,
        keyword: str | None = None,
        status: str | None = None,
        role_code: str | None = None,
        exclude_superusers: bool = False,
    ) -> PageResult[User]:
        """分页查询用户。

        keyword 同时匹配用户名、姓名、学号；role_code 通过关联表过滤。
        """
        stmt: Select = select(User).options(selectinload(User.roles).selectinload(Role.permissions))

        conditions = []
        if keyword:
            pattern = f"%{keyword.strip()}%"
            conditions.append(
                or_(
                    User.username.like(pattern),
                    User.real_name.like(pattern),
                    User.student_no.like(pattern),
                )
            )
        if status:
            conditions.append(User.status == status)
        if role_code:
            # 使用 EXISTS 子查询，避免 join 引起的重复行
            conditions.append(User.roles.any(Role.code == role_code))
        if exclude_superusers:
            conditions.append(User.is_superuser.is_(False))

        if conditions:
            stmt = stmt.where(*conditions)

        stmt = stmt.order_by(User.id.desc())
        return paginate(self.db, stmt, params)

    def count_by_status(self) -> dict[str, int]:
        """按状态统计用户数，用于管理端概览。"""
        from sqlalchemy import func

        stmt = select(User.status, func.count(User.id)).group_by(User.status)
        rows = self.db.execute(stmt).all()
        return {str(status): int(count) for status, count in rows}

    def count_total(self) -> int:
        from sqlalchemy import func

        return int(self.db.execute(select(func.count(User.id))).scalar_one())

    # ------------------------------ 写入 ------------------------------

    def create(self, user: User) -> User:
        """新增用户。调用方负责 commit。"""
        self.db.add(user)
        self.db.flush()
        return user

    def update(self, user: User, values: dict) -> User:
        """按字段字典更新用户。只允许传入受控字段。"""
        for field, value in values.items():
            setattr(user, field, value)
        self.db.add(user)
        self.db.flush()
        return user

    def delete(self, user: User) -> None:
        self.db.delete(user)
        self.db.flush()

    # ------------------------------ 角色 ------------------------------

    def replace_roles(self, user: User, roles: Sequence[Role]) -> User:
        """整体替换用户角色。"""
        user.roles = list(roles)
        self.db.add(user)
        self.db.flush()
        return user

    # ------------------------------ 会话 ------------------------------

    def create_session(self, session: LoginSession) -> LoginSession:
        self.db.add(session)
        self.db.flush()
        return session

    def get_session_by_hash(self, token_hash: str) -> LoginSession | None:
        stmt = select(LoginSession).where(LoginSession.refresh_token_hash == token_hash)
        return self.db.execute(stmt).scalar_one_or_none()

    def list_active_sessions(self, user_id: int) -> list[LoginSession]:
        stmt = (
            select(LoginSession)
            .where(LoginSession.user_id == user_id, LoginSession.revoked_at.is_(None))
            .order_by(LoginSession.id.desc())
        )
        return list(self.db.execute(stmt).scalars().all())

    def revoke_sessions(self, user_id: int, reason: str, *, except_session_id: int | None = None) -> int:
        """撤销某用户的全部有效会话，返回撤销条数。"""
        from datetime import datetime

        stmt = select(LoginSession).where(LoginSession.user_id == user_id, LoginSession.revoked_at.is_(None))
        if except_session_id is not None:
            stmt = stmt.where(LoginSession.id != except_session_id)

        count = 0
        now = datetime.now()
        for item in self.db.execute(stmt).scalars().all():
            item.revoked_at = now
            item.revoke_reason = reason
            self.db.add(item)
            count += 1
        self.db.flush()
        return count

    # ------------------------------ 历史密码 ------------------------------

    def add_password_history(self, user_id: int, password_hash: str) -> None:
        self.db.add(PasswordHistory(user_id=user_id, password_hash=password_hash))
        self.db.flush()

    def list_recent_password_hashes(self, user_id: int, limit: int = 3) -> list[str]:
        """取最近 N 条历史密码哈希（含当前密码由调用方另行比较）。"""
        stmt = (
            select(PasswordHistory.password_hash)
            .where(PasswordHistory.user_id == user_id)
            .order_by(PasswordHistory.id.desc())
            .limit(limit)
        )
        rows = list(self.db.execute(stmt).scalars().all())
        return rows
