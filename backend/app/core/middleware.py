"""HTTP 中间件：请求上下文注入、访问日志、统一限流。"""

from __future__ import annotations

import time
import uuid
from ipaddress import ip_address, ip_network

from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from app.core.config import settings
from app.core.context import set_client_ip, set_request_id, set_user_id
from app.core.logging import get_logger, log_extra
from app.core.redis_client import rate_limiter
from app.core.response import ApiResponse, BizCode

logger = get_logger(__name__)

# 无需记录访问日志与限流的路径
_EXEMPT_PATHS = {"/health", "/health/live", "/health/ready", "/docs", "/redoc", "/openapi.json"}

# 按路径前缀套用的限流规则（阶段 2 之后逐步生效）
_RATE_LIMIT_RULES: tuple[tuple[str, str], ...] = (
    ("/api/v1/auth/login", "login"),
    ("/api/v1/qa/ask", "ask"),
    ("/api/v1/admin/documents", "upload"),
)


def _client_ip(request: Request) -> str:
    """只在直连方属于受信任代理时接受其覆写的转发地址。"""
    peer = request.client.host if request.client else "-"
    forwarded = request.headers.get("x-forwarded-for")
    if not forwarded:
        return peer
    try:
        trusted = any(
            ip_address(peer) in ip_network(cidr, strict=False) for cidr in settings.trusted_proxy_cidrs
        )
        candidate = forwarded.split(",")[0].strip()
        if trusted:
            return str(ip_address(candidate))
    except ValueError:
        pass
    return peer


class RequestContextMiddleware(BaseHTTPMiddleware):
    """为每个请求生成 request_id，写入日志上下文与响应头。"""

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        request_id = request.headers.get("x-request-id") or uuid.uuid4().hex
        set_request_id(request_id)
        set_user_id(None)  # 认证中间件/依赖会在之后覆盖
        set_client_ip(_client_ip(request))

        started = time.perf_counter()
        response = await call_next(request)
        elapsed_ms = round((time.perf_counter() - started) * 1000, 2)

        response.headers["X-Request-ID"] = request_id
        if request.url.path not in _EXEMPT_PATHS:
            logger.info(
                "http_request",
                extra=log_extra(
                    method=request.method,
                    path=request.url.path,
                    status=response.status_code,
                    elapsed_ms=elapsed_ms,
                ),
            )
        return response


class RateLimitMiddleware(BaseHTTPMiddleware):
    """按「客户端 IP + 规则名」做固定窗口限流。

    仅对 _RATE_LIMIT_RULES 命中的路径生效，其余路径放行，避免影响静态资源与健康检查。
    """

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        if not settings.rate_limit_enabled or request.url.path in _EXEMPT_PATHS:
            return await call_next(request)

        rule_name: str | None = None
        for prefix, name in _RATE_LIMIT_RULES:
            if request.url.path.startswith(prefix):
                rule_name = name
                break
        if rule_name is None:
            return await call_next(request)

        rule = {
            "login": settings.rate_limit_login,
            "ask": settings.rate_limit_ask,
            "upload": settings.rate_limit_upload,
        }[rule_name]

        identity = f"{rule_name}:{_client_ip(request)}"
        allowed, remaining = rate_limiter.hit(identity, rule)
        if not allowed:
            logger.warning("触发限流", extra=log_extra(path=request.url.path, rule=rule))
            body = ApiResponse.fail(BizCode.RATE_LIMITED, "请求过于频繁，请稍后再试")
            return JSONResponse(
                status_code=429,
                content=body.model_dump(mode="json"),
                headers={"Retry-After": "60"},
            )

        response = await call_next(request)
        response.headers["X-RateLimit-Remaining"] = str(remaining)
        return response


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """为所有响应补上安全响应头（阶段 7 安全加固）。

    说明：
    - `X-Content-Type-Options: nosniff`：禁止浏览器猜测响应类型，避免上传的
      文本被当作脚本执行；
    - `X-Frame-Options: DENY` 与 CSP 的 `frame-ancestors 'none'`：禁止被任何
      页面内嵌，防点击劫持；
    - `Cache-Control: no-store`：接口响应含问答内容与个人信息，不允许中间层缓存；
    - **没有设置全量 `default-src` CSP**：`/docs`（Swagger UI）依赖 CDN 脚本，
      全量 CSP 会让接口文档页白屏。这里只收紧 `frame-ancestors`/`object-src`/
      `base-uri`，脚本来源控制在 Nginx 层按需配置（已在该层写死静态资源来源）。
    - HSTS 仅在请求本身是 HTTPS 时下发，避免本地 HTTP 调试被浏览器强制升级。
    """

    _CSP = "frame-ancestors 'none'; object-src 'none'; base-uri 'self'"

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        response = await call_next(request)
        headers = response.headers
        headers.setdefault("X-Content-Type-Options", "nosniff")
        headers.setdefault("X-Frame-Options", "DENY")
        headers.setdefault("Referrer-Policy", "no-referrer")
        headers.setdefault("Permissions-Policy", "geolocation=(), microphone=(), camera=()")
        headers.setdefault("Content-Security-Policy", self._CSP)
        headers.setdefault("Cache-Control", "no-store")
        if request.url.scheme == "https":
            headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        return response
