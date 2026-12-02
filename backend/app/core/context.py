"""请求上下文：基于 contextvars 传递 request_id / user_id，供日志串联使用。"""

from __future__ import annotations

from contextvars import ContextVar

_request_id: ContextVar[str] = ContextVar("request_id", default="-")
_user_id: ContextVar[str] = ContextVar("user_id", default="-")
_client_ip: ContextVar[str] = ContextVar("client_ip", default="-")


def set_request_id(value: str) -> None:
    _request_id.set(value)


def get_request_id() -> str:
    return _request_id.get()


def set_user_id(value: str | int | None) -> None:
    _user_id.set(str(value) if value is not None else "-")


def get_user_id() -> str:
    return _user_id.get()


def set_client_ip(value: str | None) -> None:
    _client_ip.set(value or "-")


def get_client_ip() -> str:
    return _client_ip.get()
