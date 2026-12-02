"""全局异常处理：把业务异常、校验错误与未知异常统一转换为 ApiResponse。

原则：
- 对外只返回可展示的说明，绝不返回堆栈与 SQL。
- 对内记录完整异常（含 traceback）与 request_id，便于定位。
"""

from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import SQLAlchemyError
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.core.config import settings
from app.core.logging import get_logger, log_extra
from app.core.response import ApiResponse, BizCode, BizError

logger = get_logger(__name__)


def _json(status_code: int, body: ApiResponse[None]) -> JSONResponse:
    return JSONResponse(status_code=status_code, content=body.model_dump(mode="json"))


def register_exception_handlers(app: FastAPI) -> None:
    """注册全部异常处理器。"""

    @app.exception_handler(BizError)
    async def _biz_error_handler(request: Request, exc: BizError) -> JSONResponse:
        logger.warning(
            "业务异常",
            extra=log_extra(
                path=request.url.path,
                method=request.method,
                code=exc.code,
                detail=exc.detail,
            ),
        )
        return _json(exc.http_status, ApiResponse.fail(exc.code, exc.message))

    @app.exception_handler(RequestValidationError)
    async def _validation_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
        # 只保留字段路径与原因，不回显原始输入，避免把用户输入写进日志
        errors = [
            {"field": ".".join(str(loc) for loc in item.get("loc", [])), "reason": item.get("msg", "")}
            for item in exc.errors()
        ]
        logger.info(
            "参数校验失败",
            extra=log_extra(path=request.url.path, errors=errors),
        )
        return _json(
            400,
            ApiResponse.fail(
                BizCode.PARAM_ERROR,
                "请求参数校验失败",
                data={"errors": errors} if settings.app_debug else None,
            ),
        )

    @app.exception_handler(StarletteHTTPException)
    async def _http_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        code_map = {
            401: BizCode.UNAUTHORIZED,
            403: BizCode.FORBIDDEN,
            404: BizCode.NOT_FOUND,
            405: BizCode.PARAM_ERROR,
            429: BizCode.RATE_LIMITED,
        }
        biz_code = code_map.get(exc.status_code, BizCode.INTERNAL_ERROR)
        message = str(exc.detail) if exc.detail else "请求处理失败"
        return _json(exc.status_code, ApiResponse.fail(biz_code, message))

    @app.exception_handler(SQLAlchemyError)
    async def _db_handler(request: Request, exc: SQLAlchemyError) -> JSONResponse:
        logger.error(
            "数据库异常",
            extra=log_extra(path=request.url.path, error_type=type(exc).__name__),
            exc_info=True,
        )
        return _json(
            503,
            ApiResponse.fail(BizCode.DEPENDENCY_ERROR, "数据服务暂时不可用，请稍后重试"),
        )

    @app.exception_handler(Exception)
    async def _unknown_handler(request: Request, exc: Exception) -> JSONResponse:
        logger.error(
            "未处理异常",
            extra=log_extra(path=request.url.path, error_type=type(exc).__name__),
            exc_info=True,
        )
        return _json(
            500,
            ApiResponse.fail(BizCode.INTERNAL_ERROR, "服务器内部错误，请稍后重试"),
        )
