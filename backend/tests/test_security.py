"""安全模块单元测试：密码哈希、密码策略、JWT 令牌。

这些测试不访问数据库，属于纯逻辑校验。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import jwt
import pytest

from app.core.config import settings
from app.core.security import (
    TokenError,
    create_access_token,
    create_refresh_token,
    decode_token,
    hash_password,
    hash_token,
    validate_password_strength,
    verify_password,
)


@pytest.mark.unit
class TestPasswordHashing:
    """密码哈希与校验。"""

    def test_hash_is_not_plaintext(self) -> None:
        password = "Passw0rd!234"
        hashed = hash_password(password)
        assert hashed != password
        assert hashed.startswith("$2")  # bcrypt 标识
        assert len(hashed) == 60

    def test_same_password_produces_different_hashes(self) -> None:
        """bcrypt 自带随机盐，相同密码两次哈希结果必须不同。"""
        assert hash_password("Passw0rd!234") != hash_password("Passw0rd!234")

    def test_verify_accepts_correct_password(self) -> None:
        hashed = hash_password("Passw0rd!234")
        assert verify_password("Passw0rd!234", hashed) is True

    def test_verify_rejects_wrong_password(self) -> None:
        hashed = hash_password("Passw0rd!234")
        assert verify_password("passw0rd!234", hashed) is False
        assert verify_password("", hashed) is False

    def test_verify_rejects_malformed_hash(self) -> None:
        """哈希格式非法时必须判定为不匹配，而不是抛异常或误判通过。"""
        assert verify_password("Passw0rd!234", "not-a-bcrypt-hash") is False
        assert verify_password("Passw0rd!234", "") is False

    def test_hash_rejects_overlong_password(self) -> None:
        """bcrypt 只处理前 72 字节，超长必须在入口直接拒绝。"""
        with pytest.raises(ValueError, match="密码过长"):
            hash_password("A1" * 40)


@pytest.mark.unit
class TestPasswordPolicy:
    """密码强度策略。"""

    def test_accepts_reasonable_password(self) -> None:
        assert validate_password_strength("Passw0rd!234") == []

    @pytest.mark.parametrize(
        ("password", "expected_keyword"),
        [
            ("Ab1", "不能少于"),
            ("abcdefgh", "需包含数字"),
            ("12345678", "需包含字母"),
            ("password", "需包含数字"),
            ("password1", "过于简单"),
            ("admin123", "过于简单"),
        ],
    )
    def test_rejects_weak_password(self, password: str, expected_keyword: str) -> None:
        problems = validate_password_strength(password)
        assert problems, f"{password} 应被拒绝"
        assert any(expected_keyword in item for item in problems)

    def test_rejects_too_long_password(self) -> None:
        assert any("不能超过" in item for item in validate_password_strength("A1" + "x" * 100))


@pytest.mark.unit
class TestJwtTokens:
    """JWT 签发与解析。"""

    def test_access_token_roundtrip(self) -> None:
        token, expires_at = create_access_token(
            user_id=42,
            username="stu2023001",
            roles=["student"],
            is_superuser=False,
            session_id=7,
        )
        payload = decode_token(token, expected_type="access")
        assert payload.user_id == 42
        assert payload.username == "stu2023001"
        assert payload.roles == ["student"]
        assert payload.is_superuser is False
        assert payload.session_id == 7
        assert payload.token_type == "access"
        assert payload.jti
        assert expires_at > datetime.now(UTC)

    def test_refresh_token_roundtrip_and_hash(self) -> None:
        token, token_hash, expires_at = create_refresh_token(user_id=1, session_id=3)
        payload = decode_token(token, expected_type="refresh")
        assert payload.token_type == "refresh"
        assert payload.session_id == 3
        # 数据库中保存的是摘要，不是明文
        assert token_hash == hash_token(token)
        assert token_hash != token
        assert len(token_hash) == 64
        assert expires_at > datetime.now(UTC)

    def test_access_token_rejected_as_refresh(self) -> None:
        """令牌类型必须严格匹配，避免用访问令牌换新令牌。"""
        token, _ = create_access_token(user_id=1, username="u", roles=[], is_superuser=False, session_id=1)
        with pytest.raises(TokenError, match="类型不匹配"):
            decode_token(token, expected_type="refresh")

    def test_tampered_token_rejected(self) -> None:
        token, _ = create_access_token(user_id=1, username="u", roles=[], is_superuser=False, session_id=1)
        tampered = token[:-4] + ("aaaa" if not token.endswith("aaaa") else "bbbb")
        with pytest.raises(TokenError, match="无效"):
            decode_token(tampered)

    def test_token_signed_with_other_secret_rejected(self) -> None:
        """用其它密钥签发的令牌必须被拒绝（防止伪造令牌提权）。"""
        forged = jwt.encode(
            {
                "sub": "1",
                "username": "hacker",
                "type": "access",
                "sid": 1,
                "jti": "forged",
                "roles": ["admin"],
                "su": True,
                "iat": int(datetime.now(UTC).timestamp()),
                "exp": int((datetime.now(UTC) + timedelta(hours=1)).timestamp()),
            },
            "attacker-secret",
            algorithm=settings.jwt_algorithm,
        )
        with pytest.raises(TokenError, match="无效"):
            decode_token(forged, expected_type="access")

    def test_expired_token_rejected(self) -> None:
        now = datetime.now(UTC)
        expired = jwt.encode(
            {
                "sub": "1",
                "username": "u",
                "type": "access",
                "sid": 1,
                "jti": "expired",
                "roles": [],
                "su": False,
                "iat": int((now - timedelta(hours=2)).timestamp()),
                "exp": int((now - timedelta(hours=1)).timestamp()),
            },
            settings.secret_key,
            algorithm=settings.jwt_algorithm,
        )
        with pytest.raises(TokenError, match="已过期"):
            decode_token(expired, expected_type="access")

    def test_token_missing_required_claims_rejected(self) -> None:
        """缺少 jti / exp 等必需声明的令牌必须拒绝。"""
        incomplete = jwt.encode(
            {"sub": "1", "type": "access"},
            settings.secret_key,
            algorithm=settings.jwt_algorithm,
        )
        with pytest.raises(TokenError):
            decode_token(incomplete)

    def test_unknown_token_type_rejected(self) -> None:
        weird = jwt.encode(
            {
                "sub": "1",
                "type": "superuser",
                "jti": "x",
                "iat": int(datetime.now(UTC).timestamp()),
                "exp": int((datetime.now(UTC) + timedelta(hours=1)).timestamp()),
            },
            settings.secret_key,
            algorithm=settings.jwt_algorithm,
        )
        with pytest.raises(TokenError, match="类型不合法"):
            decode_token(weird)
