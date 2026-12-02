"""统一响应结构与业务异常定义。

约定：
- 成功：{"code": 0, "message": "ok", "data": {...}, "request_id": "..."}
- 失败：{"code": <非0业务码>, "message": "<可展示给用户的说明>", "data": null, "request_id": "..."}
HTTP 状态码与业务码解耦：参数错误返回 HTTP 400 + code 40000，权限不足返回 HTTP 403 + code 40300。
"""

from __future__ import annotations

from enum import IntEnum
from typing import Generic, TypeVar

from pydantic import BaseModel, Field

T = TypeVar("T")


class BizCode(IntEnum):
    """业务状态码。0 表示成功，其余按 HTTP 语义分段。"""

    OK = 0

    PARAM_ERROR = 40000
    UNAUTHORIZED = 40100
    TOKEN_EXPIRED = 40101
    INVALID_CREDENTIALS = 40102
    FORBIDDEN = 40300
    NOT_FOUND = 40400
    CONFLICT = 40900
    RATE_LIMITED = 42900

    INTERNAL_ERROR = 50000
    DEPENDENCY_ERROR = 50300
    TIMEOUT = 50400

    # 业务域错误
    DOCUMENT_ERROR = 51000
    UNSUPPORTED_FILE_TYPE = 51001
    FILE_TOO_LARGE = 51002
    PARSE_ERROR = 51003
    INDEX_ERROR = 52000
    RETRIEVAL_ERROR = 53000
    LLM_ERROR = 54000
    LLM_CIRCUIT_OPEN = 54001
    AGENT_ERROR = 55000
    AGENT_LIMIT_EXCEEDED = 55001
    INSUFFICIENT_EVIDENCE = 56000


class ApiResponse(BaseModel, Generic[T]):
    """统一响应体。"""

    code: int = Field(default=int(BizCode.OK), description="业务状态码，0 表示成功")
    message: str = Field(default="ok", description="可直接展示的提示信息")
    data: T | None = Field(default=None, description="业务数据")
    request_id: str | None = Field(default=None, description="请求追踪标识")

    @classmethod
    def success(cls, data: T | None = None, message: str = "ok") -> ApiResponse[T]:
        from app.core.context import get_request_id

        return cls(code=int(BizCode.OK), message=message, data=data, request_id=get_request_id())

    @classmethod
    def fail(
        cls,
        code: BizCode | int,
        message: str,
        data: T | None = None,
    ) -> ApiResponse[T]:
        from app.core.context import get_request_id

        return cls(code=int(code), message=message, data=data, request_id=get_request_id())


class PageMeta(BaseModel):
    """分页元信息。所有分页接口必须返回真实分页数据。"""

    page: int = Field(description="当前页码，从 1 开始")
    page_size: int = Field(description="每页条数")
    total: int = Field(description="符合条件的总条数")
    pages: int = Field(description="总页数")

    @classmethod
    def build(cls, page: int, page_size: int, total: int) -> PageMeta:
        pages = (total + page_size - 1) // page_size if page_size > 0 else 0
        return cls(page=page, page_size=page_size, total=total, pages=pages)


class PageData(BaseModel, Generic[T]):
    """分页响应数据。"""

    items: list[T] = Field(default_factory=list)
    meta: PageMeta


class BizError(Exception):
    """业务异常。由全局异常处理器转换为统一响应。"""

    def __init__(
        self,
        message: str,
        code: BizCode | int = BizCode.INTERNAL_ERROR,
        http_status: int = 400,
        detail: object | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = int(code)
        self.http_status = http_status
        self.detail = detail


class NotFoundError(BizError):
    def __init__(self, message: str = "资源不存在") -> None:
        super().__init__(message, BizCode.NOT_FOUND, http_status=404)


class UnauthorizedError(BizError):
    def __init__(self, message: str = "未认证或登录已过期") -> None:
        super().__init__(message, BizCode.UNAUTHORIZED, http_status=401)


class ForbiddenError(BizError):
    def __init__(self, message: str = "没有操作权限") -> None:
        super().__init__(message, BizCode.FORBIDDEN, http_status=403)


class ConflictError(BizError):
    def __init__(self, message: str = "资源冲突") -> None:
        super().__init__(message, BizCode.CONFLICT, http_status=409)


class ParamError(BizError):
    def __init__(self, message: str = "请求参数不合法") -> None:
        super().__init__(message, BizCode.PARAM_ERROR, http_status=400)


class DependencyError(BizError):
    """外部依赖不可用（数据库、Redis、Milvus、模型服务）。"""

    def __init__(self, message: str = "依赖服务不可用") -> None:
        super().__init__(message, BizCode.DEPENDENCY_ERROR, http_status=503)
