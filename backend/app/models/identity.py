"""身份与权限模型：用户、角色、权限、登录会话、密码历史。"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import (
    BigInteger,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Table,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import NOW_DEFAULT, Base, TimestampMixin

if TYPE_CHECKING:
    pass


class UserStatus:
    """用户状态。禁用用户即使持有有效令牌也不能继续访问。"""

    ACTIVE = "active"
    DISABLED = "disabled"
    LOCKED = "locked"

    ALL = (ACTIVE, DISABLED, LOCKED)


# ------------------------------ 关联表 ------------------------------
# 关联表用 Core 的 Table + Column 声明（mapped_column 仅用于 ORM 类属性）

user_roles = Table(
    "user_roles",
    Base.metadata,
    Column(
        "user_id",
        BigInteger,
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
        comment="用户 ID",
    ),
    Column(
        "role_id",
        Integer,
        ForeignKey("roles.id", ondelete="CASCADE"),
        primary_key=True,
        comment="角色 ID",
    ),
    Column("granted_at", DateTime, server_default=NOW_DEFAULT, nullable=False, comment="授权时间"),
    comment="用户-角色关联表",
)

role_permissions = Table(
    "role_permissions",
    Base.metadata,
    Column(
        "role_id",
        Integer,
        ForeignKey("roles.id", ondelete="CASCADE"),
        primary_key=True,
        comment="角色 ID",
    ),
    Column(
        "permission_id",
        Integer,
        ForeignKey("permissions.id", ondelete="CASCADE"),
        primary_key=True,
        comment="权限 ID",
    ),
    comment="角色-权限关联表",
)


# ------------------------------ 权限 ------------------------------


class Permission(Base, TimestampMixin):
    """权限点。由系统预置，管理端不提供自由新增，避免权限体系失控。"""

    __tablename__ = "permissions"
    __table_args__ = ({"comment": "权限表"},)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    code: Mapped[str] = mapped_column(
        String(64), unique=True, nullable=False, comment="权限编码，如 user:read"
    )
    name: Mapped[str] = mapped_column(String(64), nullable=False, comment="权限名称")
    module: Mapped[str] = mapped_column(String(32), nullable=False, comment="所属模块")
    description: Mapped[str] = mapped_column(String(255), default="", nullable=False, comment="说明")

    roles: Mapped[list[Role]] = relationship(
        secondary=role_permissions, back_populates="permissions", lazy="selectin"
    )

    def __repr__(self) -> str:
        return f"<Permission {self.code}>"


# ------------------------------ 角色 ------------------------------


class Role(Base, TimestampMixin):
    """角色。内置角色不可删除，避免把系统改到无人可管理的状态。"""

    __tablename__ = "roles"
    __table_args__ = ({"comment": "角色表"},)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    code: Mapped[str] = mapped_column(
        String(32), unique=True, nullable=False, comment="角色编码：student/admin/assistant"
    )
    name: Mapped[str] = mapped_column(String(32), nullable=False, comment="角色名称")
    description: Mapped[str] = mapped_column(String(255), default="", nullable=False, comment="说明")
    is_builtin: Mapped[bool] = mapped_column(
        default=False, nullable=False, comment="内置角色，不允许删除"
    )

    permissions: Mapped[list[Permission]] = relationship(
        secondary=role_permissions, back_populates="roles", lazy="selectin"
    )
    users: Mapped[list[User]] = relationship(
        secondary=user_roles, back_populates="roles", lazy="noload"
    )

    @property
    def permission_codes(self) -> set[str]:
        return {item.code for item in self.permissions}

    def __repr__(self) -> str:
        return f"<Role {self.code}>"


# ------------------------------ 用户 ------------------------------


class User(Base, TimestampMixin):
    """用户。学生与管理员共用一张表，通过角色区分。"""

    __tablename__ = "users"
    __table_args__ = (
        Index("ix_users_status", "status"),
        {"comment": "用户表"},
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(
        String(64), unique=True, nullable=False, comment="登录名（学号或工号）"
    )
    email: Mapped[str | None] = mapped_column(
        String(128), unique=True, nullable=True, comment="邮箱，可为空"
    )
    # bcrypt 哈希固定 60 字符；预留 255 以便未来更换更长的算法
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False, comment="密码哈希")

    # 学生业务字段：仅保存必要信息，不采集身份证号等敏感数据
    real_name: Mapped[str | None] = mapped_column(String(64), nullable=True, comment="姓名")
    student_no: Mapped[str | None] = mapped_column(
        String(32), unique=True, nullable=True, comment="学号/工号"
    )
    college: Mapped[str | None] = mapped_column(String(64), nullable=True, comment="学院")
    major: Mapped[str | None] = mapped_column(String(64), nullable=True, comment="专业")
    grade: Mapped[str | None] = mapped_column(String(16), nullable=True, comment="年级")

    status: Mapped[str] = mapped_column(
        String(16), default=UserStatus.ACTIVE, nullable=False, comment="状态：active/disabled/locked"
    )
    is_superuser: Mapped[bool] = mapped_column(
        default=False, nullable=False, comment="超级管理员，拥有全部权限"
    )
    last_login_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, comment="最近登录时间"
    )
    last_login_ip: Mapped[str | None] = mapped_column(String(64), nullable=True, comment="最近登录 IP")

    roles: Mapped[list[Role]] = relationship(
        secondary=user_roles, back_populates="users", lazy="selectin"
    )

    @property
    def role_codes(self) -> list[str]:
        return [role.code for role in self.roles]

    @property
    def permission_codes(self) -> set[str]:
        """汇总该用户全部角色的权限点。"""
        codes: set[str] = set()
        for role in self.roles:
            codes |= role.permission_codes
        return codes

    @property
    def is_active(self) -> bool:
        return self.status == UserStatus.ACTIVE

    def has_permission(self, code: str) -> bool:
        return self.is_superuser or code in self.permission_codes

    def __repr__(self) -> str:
        return f"<User {self.id} {self.username}>"


class LoginSession(Base, TimestampMixin):
    """登录会话 = 一个刷新令牌的载体。

    刷新令牌只保存 SHA-256 摘要，数据库泄露时无法直接复用。
    """

    __tablename__ = "login_sessions"
    __table_args__ = (
        Index("ix_login_sessions_user_id_revoked_at", "user_id", "revoked_at"),
        {"comment": "登录会话表"},
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, comment="用户 ID"
    )
    refresh_token_hash: Mapped[str] = mapped_column(
        String(64), unique=True, nullable=False, comment="刷新令牌 SHA-256 摘要"
    )
    issued_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=NOW_DEFAULT, nullable=False, comment="签发时间"
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, comment="刷新令牌过期时间")
    revoked_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, comment="撤销时间，非空即已失效"
    )
    revoke_reason: Mapped[str | None] = mapped_column(
        String(32), nullable=True, comment="撤销原因：logout/rotated/password_changed/admin"
    )
    ip: Mapped[str | None] = mapped_column(String(64), nullable=True, comment="登录 IP")
    user_agent: Mapped[str | None] = mapped_column(String(255), nullable=True, comment="客户端标识")

    user: Mapped[User] = relationship(lazy="joined")

    def __repr__(self) -> str:
        return f"<LoginSession {self.id} user={self.user_id}>"


class PasswordHistory(Base, TimestampMixin):
    """历史密码摘要。修改密码时拒绝复用最近 N 次使用过的密码。"""

    __tablename__ = "password_histories"
    __table_args__ = ({"comment": "历史密码表"},)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, comment="用户 ID"
    )
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False, comment="历史密码哈希")
