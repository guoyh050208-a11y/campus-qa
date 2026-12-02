"""用户与角色 Schema。"""

from __future__ import annotations

import re
from datetime import datetime

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator

from app.models.identity import UserStatus

# 登录名白名单：仅 ASCII 字母、数字、下划线、短横线。
# 不能用 str.isalnum()：它按 Unicode 判定，「学生001」也会被当作合法而放行。
USERNAME_PATTERN = re.compile(r"[A-Za-z0-9_-]+")


def validate_username_charset(value: str) -> str:
    """校验并规范化登录名。"""
    cleaned = value.strip()
    if not cleaned or not USERNAME_PATTERN.fullmatch(cleaned):
        raise ValueError("登录名只能包含字母、数字、下划线或短横线")
    return cleaned


class RoleBrief(BaseModel):
    """角色简要信息。"""

    model_config = ConfigDict(from_attributes=True)

    id: int
    code: str
    name: str
    description: str = ""


class RoleDetail(RoleBrief):
    """角色详情，含权限点。"""

    is_builtin: bool
    permissions: list[str] = Field(default_factory=list, description="权限编码列表")


class UserProfile(BaseModel):
    """用户个人信息（本人可见）。

    刻意不返回 password_hash、last_login_ip 等敏感字段。
    """

    model_config = ConfigDict(from_attributes=True)

    id: int
    username: str
    email: EmailStr | None = None
    real_name: str | None = None
    student_no: str | None = None
    college: str | None = None
    major: str | None = None
    grade: str | None = None
    status: str = Field(description="账号状态：active/disabled/locked")
    is_superuser: bool = False
    roles: list[RoleBrief] = Field(default_factory=list)
    last_login_at: datetime | None = None
    created_at: datetime


class UserAdminItem(UserProfile):
    """管理端用户列表项。额外暴露最近登录 IP，便于安全排查。"""

    last_login_ip: str | None = None


class UpdateProfileRequest(BaseModel):
    """修改个人资料。用户名、学号、状态、角色均不可自行修改。"""

    email: EmailStr | None = None
    real_name: str | None = Field(default=None, max_length=64)
    college: str | None = Field(default=None, max_length=64)
    major: str | None = Field(default=None, max_length=64)
    grade: str | None = Field(default=None, max_length=16)

    @field_validator("email", "real_name", "college", "major", "grade")
    @classmethod
    def _empty_to_none(cls, value: str | None) -> str | None:
        if isinstance(value, str) and not value.strip():
            return None
        return value.strip() if isinstance(value, str) else value


class AdminCreateUserRequest(BaseModel):
    """管理员创建用户（可指定角色）。"""

    username: str = Field(min_length=4, max_length=32, description="登录名")
    password: str = Field(min_length=8, max_length=64, description="初始密码")
    role_codes: list[str] = Field(
        default_factory=lambda: ["student"], description="角色编码列表，如 ['admin']"
    )
    email: EmailStr | None = None
    real_name: str | None = Field(default=None, max_length=64)
    student_no: str | None = Field(default=None, max_length=32)
    college: str | None = Field(default=None, max_length=64)
    major: str | None = Field(default=None, max_length=64)
    grade: str | None = Field(default=None, max_length=16)

    @field_validator("username")
    @classmethod
    def _validate_username(cls, value: str) -> str:
        return validate_username_charset(value)

    @field_validator("role_codes")
    @classmethod
    def _validate_roles(cls, value: list[str]) -> list[str]:
        cleaned = [item.strip() for item in value if item and item.strip()]
        if not cleaned:
            raise ValueError("至少需要指定一个角色")
        return list(dict.fromkeys(cleaned))


class AdminUpdateUserStatusRequest(BaseModel):
    """管理员修改用户状态。"""

    status: str = Field(description="目标状态：active/disabled/locked")
    reason: str | None = Field(default=None, max_length=255, description="操作原因，写入审计日志")

    @field_validator("status")
    @classmethod
    def _validate_status(cls, value: str) -> str:
        cleaned = value.strip().lower()
        if cleaned not in UserStatus.ALL:
            raise ValueError(f"状态必须是以下之一：{'/'.join(UserStatus.ALL)}")
        return cleaned


class AdminUpdateUserRolesRequest(BaseModel):
    """管理员修改用户角色。

    注意：本接口不能把用户提升为超级管理员，超级管理员只能由初始化脚本设置，
    避免通过接口获得无限制权限（前端也无法伪造）。
    """

    role_codes: list[str] = Field(min_length=1, description="角色编码列表，会整体替换现有角色")
    reason: str | None = Field(default=None, max_length=255, description="操作原因，写入审计日志")

    @field_validator("role_codes")
    @classmethod
    def _validate_roles(cls, value: list[str]) -> list[str]:
        cleaned = [item.strip() for item in value if item and item.strip()]
        if not cleaned:
            raise ValueError("至少需要指定一个角色")
        return list(dict.fromkeys(cleaned))


class AdminResetPasswordRequest(BaseModel):
    """管理员重置用户密码。"""

    new_password: str | None = Field(default=None, max_length=64, description="留空则由系统生成随机密码")
