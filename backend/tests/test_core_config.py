"""核心配置与限流器测试（不依赖任何外部服务）。"""

from __future__ import annotations

import pytest

from app.core.config import Settings, settings


@pytest.mark.unit
def test_settings_csv_list_parsing() -> None:
    """列表型配置必须支持 .env 中的英文逗号写法。"""
    cfg = Settings(
        app_cors_origins="http://a.com, http://b.com",  # type: ignore[arg-type]
        upload_allowed_extensions=".pdf,.docx",  # type: ignore[arg-type]
    )
    assert cfg.app_cors_origins == ["http://a.com", "http://b.com"]
    assert cfg.upload_allowed_extensions == [".pdf", ".docx"]


@pytest.mark.unit
def test_settings_json_list_parsing() -> None:
    """同时兼容 JSON 数组写法。"""
    cfg = Settings(app_cors_origins='["http://a.com","http://b.com"]')  # type: ignore[arg-type]
    assert cfg.app_cors_origins == ["http://a.com", "http://b.com"]


@pytest.mark.unit
def test_database_url_masks_password_in_log() -> None:
    """日志用的连接串必须脱敏，真实连接串才含密码。"""
    cfg = Settings(mysql_user="u", mysql_password="p@ss", mysql_host="h", mysql_port=3306, mysql_database="d")
    assert "p@ss" in cfg.database_url
    assert "p@ss" not in cfg.database_url_safe
    assert "***" in cfg.database_url_safe


@pytest.mark.unit
def test_redis_url_with_and_without_password() -> None:
    assert Settings(redis_password="").redis_url.startswith("redis://127.0.0.1")
    assert ":secret@" in Settings(redis_password="secret").redis_url


@pytest.mark.unit
def test_default_model_name_is_deepseek_flash() -> None:
    """模型名必须由环境变量配置，默认 deepseek-flash。"""
    assert settings.llm_model == "deepseek-flash"


@pytest.mark.unit
def test_inactive_documents_disabled_by_default() -> None:
    """过期/停用资料默认不得参与正常回答。"""
    assert settings.retrieval_allow_inactive_docs is False


@pytest.mark.unit
def test_agent_limits_are_bounded() -> None:
    """多智能体必须有限步骤、有限调用、有限超时。"""
    assert 1 <= settings.agent_max_steps <= 50
    assert 1 <= settings.agent_max_llm_calls <= 50
    assert 5 <= settings.agent_timeout_seconds <= 600
    assert settings.agent_max_input_chars > 0


@pytest.mark.unit
def test_resolve_path_is_absolute_and_prefixed() -> None:
    path = settings.resolve_path("storage/uploads")
    assert path.is_absolute()
    assert path.name == "uploads"


@pytest.mark.unit
def test_parse_rate_limit_rule() -> None:
    from app.core.redis_client import RateLimiter

    assert RateLimiter.parse_rule("20/minute") == (20, 60)
    assert RateLimiter.parse_rule("30/hour") == (30, 3600)
    assert RateLimiter.parse_rule("10/second") == (10, 1)
    assert RateLimiter.parse_rule("100/day") == (100, 86400)


@pytest.mark.unit
def test_parse_rate_limit_rule_rejects_invalid() -> None:
    from app.core.redis_client import RateLimiter

    with pytest.raises(ValueError, match="非法限流规则"):
        RateLimiter.parse_rule("abc/minute")
    with pytest.raises(ValueError, match="非法限流规则"):
        RateLimiter.parse_rule("10/fortnight")


@pytest.mark.unit
def test_log_redaction_masks_secrets() -> None:
    """日志脱敏必须覆盖密码、令牌与 API Key。"""
    from app.core.logging import redact

    payload = {
        "username": "student01",
        "password": "PlainText123",
        "nested": {"api_key": "sk-xxxx", "token": "eyJhbGci"},
        "llm_api_key": "sk-secret",
        "items": [{"refresh_token": "abc"}],
    }
    safe = redact(payload)
    assert safe["username"] == "student01"
    assert safe["password"] == "***REDACTED***"
    assert safe["nested"]["api_key"] == "***REDACTED***"
    assert safe["nested"]["token"] == "***REDACTED***"
    assert safe["llm_api_key"] == "***REDACTED***"
    assert safe["items"][0]["refresh_token"] == "***REDACTED***"


@pytest.mark.unit
def test_milvus_check_reports_not_configured_in_phase_1() -> None:
    """阶段 1 未安装 pymilvus 时，健康检查应给出可解释状态而非抛异常。"""
    from app.core.milvus_client import PYMILVUS_AVAILABLE, check_milvus

    ok, detail = check_milvus()
    if not PYMILVUS_AVAILABLE:
        assert ok is False
        assert detail.startswith("not_configured")


@pytest.mark.unit
def test_meta_endpoint_exposes_no_secrets(client) -> None:  # type: ignore[no-untyped-def]
    """系统信息接口不得暴露密钥。"""
    resp = client.get("/api/v1/meta")
    assert resp.status_code == 200
    body = resp.json()
    assert body["code"] == 0
    data = body["data"]
    assert data["llm_model"] == settings.llm_model
    assert data["disclaimer"]
    raw = resp.text
    for forbidden in ("api_key", "secret", "password", "sk-"):
        assert forbidden not in raw.lower()
