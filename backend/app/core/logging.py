"""结构化日志。

- LOG_FORMAT=json 时输出单行 JSON，便于采集；console 时输出可读文本。
- 每条日志自动带上 request_id / user_id / client_ip，便于串联一次问答全链路。
- 通过 redact 过滤敏感字段，避免把密码、令牌、API Key 写进日志。
"""

from __future__ import annotations

import json
import logging
import logging.handlers
import sys
from datetime import UTC, datetime
from typing import Any

from app.core.config import settings
from app.core.context import get_client_ip, get_request_id, get_user_id

# 需要脱敏的字段名（小写包含匹配）
_SENSITIVE_KEYS = (
    "password",
    "passwd",
    "secret",
    "token",
    "api_key",
    "apikey",
    "authorization",
    "access_token",
    "refresh_token",
    "cookie",
)
_REDACTED = "***REDACTED***"

# LogRecord 的内置属性，其余视为业务附加字段
_RESERVED_ATTRS = {
    "name",
    "msg",
    "args",
    "levelname",
    "levelno",
    "pathname",
    "filename",
    "module",
    "exc_info",
    "exc_text",
    "stack_info",
    "lineno",
    "funcName",
    "created",
    "msecs",
    "relativeCreated",
    "thread",
    "threadName",
    "processName",
    "process",
    "taskName",
    "message",
    "asctime",
}


def redact(value: Any, _depth: int = 0) -> Any:
    """递归脱敏。深度超过 4 层直接截断，避免日志体量失控。"""
    if _depth > 4:
        return "<max-depth>"
    if isinstance(value, dict):
        return {
            key: (
                _REDACTED if any(s in str(key).lower() for s in _SENSITIVE_KEYS) else redact(val, _depth + 1)
            )
            for key, val in value.items()
        }
    if isinstance(value, list | tuple):
        return [redact(item, _depth + 1) for item in value][:50]
    if isinstance(value, str) and len(value) > 2000:
        return value[:2000] + "...<truncated>"
    return value


class JsonFormatter(logging.Formatter):
    """单行 JSON 格式化器。"""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, tz=UTC)
            .astimezone()
            .isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "request_id": get_request_id(),
            "user_id": get_user_id(),
            "client_ip": get_client_ip(),
        }
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)

        for key, value in record.__dict__.items():
            if key not in _RESERVED_ATTRS and not key.startswith("_"):
                payload[key] = value

        return json.dumps(redact(payload), ensure_ascii=False, default=str)


class ConsoleFormatter(logging.Formatter):
    """开发环境可读格式。"""

    def format(self, record: logging.LogRecord) -> str:
        base = (
            f"{datetime.fromtimestamp(record.created).strftime('%H:%M:%S')} "
            f"{record.levelname:<8} [{get_request_id()[:8]}] {record.name}: {record.getMessage()}"
        )
        extras = {
            key: value
            for key, value in record.__dict__.items()
            if key not in _RESERVED_ATTRS and not key.startswith("_")
        }
        if extras:
            base += " | " + json.dumps(redact(extras), ensure_ascii=False, default=str)
        if record.exc_info:
            base += "\n" + self.formatException(record.exc_info)
        return base


_configured = False


def setup_logging(force: bool = False) -> None:
    """初始化根日志器。重复调用安全（幂等）。"""
    global _configured
    if _configured and not force:
        return

    settings.ensure_directories()
    root = logging.getLogger()
    root.setLevel(settings.log_level.upper())
    for handler in list(root.handlers):
        root.removeHandler(handler)

    formatter: logging.Formatter = JsonFormatter() if settings.log_format == "json" else ConsoleFormatter()

    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(formatter)
    root.addHandler(stream_handler)

    # 滚动文件日志：单文件 20MB，保留 5 个备份
    file_handler = logging.handlers.RotatingFileHandler(
        filename=settings.log_path / "app.log",
        maxBytes=20 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    file_handler.setFormatter(JsonFormatter())
    root.addHandler(file_handler)

    # 降低三方库噪声
    for noisy in ("uvicorn.access", "pymysql", "urllib3", "httpx", "asyncio"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    _configured = True


def get_logger(name: str) -> logging.Logger:
    """获取业务日志器。"""
    setup_logging()
    return logging.getLogger(name)


def log_extra(**kwargs: Any) -> dict[str, Any]:
    """构造结构化附加字段，形如 logger.info("msg", extra=log_extra(doc_id=1))。"""
    return {"extra": redact(kwargs)}
