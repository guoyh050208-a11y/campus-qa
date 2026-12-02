"""安全工具：密码哈希、密码策略、JWT 令牌、令牌撤销。

设计要点：
- 密码使用 bcrypt（自带盐、可调代价），只在数据库中保存哈希；
- 访问令牌为无状态 JWT，携带最小必要声明；刷新令牌为有状态会话（数据库存摘要）；
- 退出登录时把访问令牌的 jti 写入 Redis 黑名单，实现「即时失效」；
  Redis 不可用时降级为「仅撤销刷新令牌」，最多在访问令牌有效期内仍可用，
  这是可用性与严格性的取舍，已在文档中说明。
"""

from __future__ import annotations

import hashlib
import re
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import jwt
from passlib.context import CryptContext
from redis.exceptions import RedisError

from app.core.config import settings
from app.core.logging import get_logger
from app.core.redis_client import get_redis, key

logger = get_logger(__name__)

TokenType = Literal["access", "refresh"]

# bcrypt 单次最多处理 72 字节，超出部分会被静默截断，因此先做长度约束
_BCRYPT_MAX_BYTES = 72

_pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto", bcrypt__rounds=12)

# 访问令牌黑名单在 Redis 中的前缀
_REVOKE_PREFIX = "revoked_jti"


# =============================================================================
# 密码
# =============================================================================


def hash_password(password: str) -> str:
    """生成密码哈希。"""
    if len(password.encode("utf-8")) > _BCRYPT_MAX_BYTES:
        raise ValueError("密码过长（UTF-8 编码后不得超过 72 字节）")
    return _pwd_context.hash(password)


def verify_password(password: str, password_hash: str) -> bool:
    """校验密码。任何异常都返回 False，避免把哈希格式错误当作校验通过。"""
    try:
        return _pwd_context.verify(password, password_hash)
    except Exception:
        logger.warning("密码校验异常，判定为不匹配")
        return False


def generate_random_password(length: int = 16) -> str:
    """生成随机密码，用于管理员创建账号后的初始密码。"""
    alphabet = "abcdefghijkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789@#$%"
    return "".join(secrets.choice(alphabet) for _ in range(length))


# 密码策略：至少 8 位，且包含字母与数字；拒绝常见弱口令
_PASSWORD_MIN_LENGTH = 8
_PASSWORD_MAX_LENGTH = 64
_WEAK_PASSWORDS = {
    "12345678",
    "123456789",
    "password",
    "password1",
    "qwerty123",
    "abc12345",
    "admin123",
    "11111111",
    "88888888",
    "a1234567",
}


def validate_password_strength(password: str) -> list[str]:
    """校验密码强度，返回不满足项列表（为空表示通过）。

    刻意不强制特殊字符，避免学生用户设置困难；核心是长度与弱口令拦截。
    """
    problems: list[str] = []
    if len(password) < _PASSWORD_MIN_LENGTH:
        problems.append(f"密码长度不能少于 {_PASSWORD_MIN_LENGTH} 位")
    if len(password) > _PASSWORD_MAX_LENGTH:
        problems.append(f"密码长度不能超过 {_PASSWORD_MAX_LENGTH} 位")
    if len(password.encode("utf-8")) > _BCRYPT_MAX_BYTES:
        problems.append("密码过长，请控制在 72 字节以内")
    if not re.search(r"[A-Za-z]", password):
        problems.append("密码需包含字母")
    if not re.search(r"\d", password):
        problems.append("密码需包含数字")
    if password.lower() in _WEAK_PASSWORDS:
        problems.append("密码过于简单，请更换更复杂的密码")
    return problems


# =============================================================================
# JWT
# =============================================================================


@dataclass(frozen=True)
class TokenPayload:
    """解析后的令牌声明。"""

    user_id: int
    username: str
    token_type: TokenType
    session_id: int | None
    jti: str
    roles: list[str]
    is_superuser: bool
    expires_at: datetime
    issued_at: datetime


def _encode(payload: dict[str, Any]) -> str:
    return jwt.encode(payload, settings.secret_key, algorithm=settings.jwt_algorithm)


def create_access_token(
    *,
    user_id: int,
    username: str,
    roles: list[str],
    is_superuser: bool,
    session_id: int,
    expires_minutes: int | None = None,
) -> tuple[str, datetime]:
    """签发访问令牌。返回 (令牌, 过期时间)。"""
    minutes = expires_minutes or settings.access_token_expire_minutes
    now = datetime.now(UTC)
    expires_at = now + timedelta(minutes=minutes)
    jti = uuid.uuid4().hex

    token = _encode(
        {
            "sub": str(user_id),
            "username": username,
            "type": "access",
            "sid": session_id,
            "jti": jti,
            "roles": roles,
            "su": is_superuser,
            "iat": int(now.timestamp()),
            "exp": int(expires_at.timestamp()),
        }
    )
    return token, expires_at


def create_refresh_token(
    *,
    user_id: int,
    session_id: int,
    expires_days: int | None = None,
) -> tuple[str, str, datetime]:
    """签发刷新令牌。

    返回 (明文令牌, SHA-256 摘要, 过期时间)。数据库只保存摘要。
    """
    days = expires_days or settings.refresh_token_expire_days
    now = datetime.now(UTC)
    expires_at = now + timedelta(days=days)
    jti = uuid.uuid4().hex

    token = _encode(
        {
            "sub": str(user_id),
            "type": "refresh",
            "sid": session_id,
            "jti": jti,
            "iat": int(now.timestamp()),
            "exp": int(expires_at.timestamp()),
        }
    )
    # 令牌摘要同时绑定 jwt 串与随机串，任一处变化都会导致校验失败
    return token, hash_token(token), expires_at


def hash_token(token: str) -> str:
    """计算令牌摘要，用于数据库存储与比对。"""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class TokenError(Exception):
    """令牌无效、过期或类型不匹配。"""


def decode_token(token: str, expected_type: TokenType | None = None) -> TokenPayload:
    """解析并校验令牌。失败时抛出 TokenError。"""
    try:
        payload = jwt.decode(
            token,
            settings.secret_key,
            algorithms=[settings.jwt_algorithm],
            options={"require": ["exp", "iat", "sub", "jti"]},
        )
    except jwt.ExpiredSignatureError as exc:
        raise TokenError("登录状态已过期，请重新登录") from exc
    except jwt.InvalidTokenError as exc:
        raise TokenError("登录凭证无效") from exc

    token_type = payload.get("type")
    if token_type not in ("access", "refresh"):
        raise TokenError("登录凭证类型不合法")
    if expected_type is not None and token_type != expected_type:
        raise TokenError("登录凭证类型不匹配")

    return TokenPayload(
        user_id=int(payload["sub"]),
        username=str(payload.get("username", "")),
        token_type=token_type,
        session_id=payload.get("sid"),
        jti=str(payload["jti"]),
        roles=list(payload.get("roles", [])),
        is_superuser=bool(payload.get("su", False)),
        expires_at=datetime.fromtimestamp(payload["exp"], tz=UTC),
        issued_at=datetime.fromtimestamp(payload["iat"], tz=UTC),
    )


# =============================================================================
# 令牌撤销（访问令牌即时失效）
# =============================================================================


def revoke_access_token(jti: str, expires_at: datetime) -> bool:
    """把访问令牌加入黑名单，TTL 与令牌剩余有效期一致。"""
    ttl = int((expires_at - datetime.now(UTC)).total_seconds())
    if ttl <= 0:
        return True  # 已过期，无需拉黑
    try:
        get_redis().setex(key(_REVOKE_PREFIX, jti), ttl, "1")
        return True
    except RedisError as exc:
        logger.warning(f"访问令牌黑名单写入失败（Redis 不可用）：{type(exc).__name__}")
        return False


def is_access_token_revoked(jti: str) -> bool:
    """检查访问令牌是否已被撤销。

    Redis 不可用时返回 False（降级放行），并在日志中告警：
    此时依靠刷新令牌撤销 + 访问令牌短有效期兜底。
    """
    try:
        return bool(get_redis().exists(key(_REVOKE_PREFIX, jti)))
    except RedisError as exc:
        logger.warning(f"访问令牌黑名单查询失败（Redis 不可用）：{type(exc).__name__}")
        return False
