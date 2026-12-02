"""认证相关 Schema。"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator

from app.core.security import validate_password_strength
from app.schemas.user import UserProfile, validate_username_charset


class LoginRequest(BaseModel):
    """登录请求。用户名支持学号/工号或登录名。"""

    username: str = Field(min_length=2, max_length=64, description="登录名（学号或工号）")
    password: str = Field(min_length=1, max_length=64, description="密码")

    @field_validator("username")
    @classmethod
    def _strip_username(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("登录名不能为空")
        return cleaned


class RegisterRequest(BaseModel):
    """学生自主注册。注册一律授予 student 角色，不允许选择角色。"""

    username: str = Field(min_length=4, max_length=32, description="登录名（建议使用学号）")
    password: str = Field(min_length=8, max_length=64, description="密码")
    email: EmailStr | None = Field(default=None, description="邮箱，可选")
    real_name: str | None = Field(default=None, max_length=64, description="姓名，可选")
    student_no: str | None = Field(default=None, max_length=32, description="学号，可选")
    college: str | None = Field(default=None, max_length=64, description="学院，可选")
    major: str | None = Field(default=None, max_length=64, description="专业，可选")
    grade: str | None = Field(default=None, max_length=16, description="年级，可选")

    @field_validator("username")
    @classmethod
    def _validate_username(cls, value: str) -> str:
        """登录名只允许 ASCII 字母、数字、下划线、短横线，避免注入与歧义字符。"""
        return validate_username_charset(value)

    @field_validator("password")
    @classmethod
    def _validate_password(cls, value: str) -> str:
        problems = validate_password_strength(value)
        if problems:
            raise ValueError("；".join(problems))
        return value

    @field_validator("real_name", "student_no", "college", "major", "grade", "email")
    @classmethod
    def _empty_to_none(cls, value: str | None) -> str | None:
        if isinstance(value, str) and not value.strip():
            return None
        return value.strip() if isinstance(value, str) else value


class TokenResponse(BaseModel):
    """登录/刷新返回的令牌信息。"""

    access_token: str = Field(description="访问令牌")
    refresh_token: str = Field(description="刷新令牌，仅返回一次")
    token_type: str = Field(default="Bearer", description="令牌类型")
    expires_in: int = Field(description="访问令牌有效期（秒）")
    expires_at: datetime = Field(description="访问令牌过期时间")


class RefreshRequest(BaseModel):
    """刷新令牌请求。"""

    refresh_token: str = Field(min_length=16, description="登录时下发的刷新令牌")


class LogoutRequest(BaseModel):
    """退出登录请求。携带刷新令牌以便服务端撤销对应会话。"""

    refresh_token: str | None = Field(default=None, description="刷新令牌，可选")


class ChangePasswordRequest(BaseModel):
    """修改密码。"""

    old_password: str = Field(min_length=1, max_length=64, description="当前密码")
    new_password: str = Field(min_length=8, max_length=64, description="新密码")
    logout_other_devices: bool = Field(default=True, description="是否同时注销其他设备的登录状态")

    @field_validator("new_password")
    @classmethod
    def _validate_new_password(cls, value: str) -> str:
        problems = validate_password_strength(value)
        if problems:
            raise ValueError("；".join(problems))
        return value


class LoginResult(BaseModel):
    """登录成功的完整结果：令牌 + 用户信息。"""

    model_config = ConfigDict(from_attributes=True)

    token: TokenResponse
    user: UserProfile
    permissions: list[str] = Field(default_factory=list, description="该用户拥有的权限点")
