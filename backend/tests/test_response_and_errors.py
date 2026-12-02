"""统一响应结构与全局异常处理测试。"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.exception_handlers import register_exception_handlers
from app.core.response import (
    ApiResponse,
    BizCode,
    BizError,
    NotFoundError,
    PageData,
    PageMeta,
)


@pytest.mark.unit
def test_api_response_success_shape() -> None:
    body = ApiResponse.success({"hello": "world"})
    assert body.code == 0
    assert body.message == "ok"
    assert body.data == {"hello": "world"}


@pytest.mark.unit
def test_api_response_fail_shape() -> None:
    body = ApiResponse.fail(BizCode.FORBIDDEN, "没有操作权限")
    assert body.code == int(BizCode.FORBIDDEN)
    assert body.message == "没有操作权限"
    assert body.data is None


@pytest.mark.unit
def test_page_meta_pagination_math() -> None:
    """分页元信息必须真实反映总数与页数。"""
    assert PageMeta.build(page=1, page_size=10, total=0).pages == 0
    assert PageMeta.build(page=1, page_size=10, total=25).pages == 3
    assert PageMeta.build(page=3, page_size=10, total=25).pages == 3
    meta = PageMeta.build(page=2, page_size=20, total=100)
    assert (meta.page, meta.page_size, meta.total, meta.pages) == (2, 20, 100, 5)


@pytest.mark.unit
def test_page_data_serialization() -> None:
    page = PageData[int](items=[1, 2, 3], meta=PageMeta.build(1, 10, 3))
    dumped = page.model_dump()
    assert dumped["items"] == [1, 2, 3]
    assert dumped["meta"]["total"] == 3


def _build_client() -> TestClient:
    """构造只挂载异常处理器的最小应用，避免依赖数据库。"""
    small_app = FastAPI()
    register_exception_handlers(small_app)

    @small_app.get("/raise-biz")
    def _raise_biz() -> None:
        raise BizError("业务规则不满足", BizCode.CONFLICT, http_status=409)

    @small_app.get("/raise-notfound")
    def _raise_notfound() -> None:
        raise NotFoundError("会话不存在")

    @small_app.get("/raise-unknown")
    def _raise_unknown() -> None:
        raise RuntimeError("内部实现细节不应暴露给前端")

    @small_app.get("/echo")
    def _echo(q: int) -> dict:
        return {"q": q}

    return TestClient(small_app, raise_server_exceptions=False)


@pytest.mark.unit
def test_biz_error_maps_to_unified_response() -> None:
    client = _build_client()
    resp = client.get("/raise-biz")
    assert resp.status_code == 409
    body = resp.json()
    assert body["code"] == int(BizCode.CONFLICT)
    assert body["message"] == "业务规则不满足"
    assert body["data"] is None


@pytest.mark.unit
def test_not_found_error_maps_to_404() -> None:
    client = _build_client()
    resp = client.get("/raise-notfound")
    assert resp.status_code == 404
    assert resp.json()["code"] == int(BizCode.NOT_FOUND)


@pytest.mark.unit
def test_unknown_error_hides_internal_detail() -> None:
    """未处理异常不能把堆栈或内部信息返回给前端。"""
    client = _build_client()
    resp = client.get("/raise-unknown")
    assert resp.status_code == 500
    body = resp.json()
    assert body["code"] == int(BizCode.INTERNAL_ERROR)
    assert "RuntimeError" not in body["message"]
    assert "内部实现细节" not in body["message"]


@pytest.mark.unit
def test_validation_error_returns_400_without_echoing_input() -> None:
    """参数校验失败返回 400 + 统一结构，且不回显原始输入。"""
    client = _build_client()
    resp = client.get("/echo", params={"q": "not-a-number"})
    assert resp.status_code == 400
    body = resp.json()
    assert body["code"] == int(BizCode.PARAM_ERROR)
    assert "not-a-number" not in str(body)


@pytest.mark.unit
def test_http_exception_maps_to_biz_code() -> None:
    from fastapi import HTTPException

    client = _build_client()

    @client.app.get("/raise-http")
    def _raise_http() -> None:  # pragma: no cover - 仅测试用
        raise HTTPException(status_code=403, detail="禁止访问")

    resp = client.get("/raise-http")
    assert resp.status_code == 403
    assert resp.json()["code"] == int(BizCode.FORBIDDEN)
