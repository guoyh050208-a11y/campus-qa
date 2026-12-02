"""健康检查接口测试。

这些测试不依赖 MySQL / Redis 是否运行：
完整健康接口始终返回结构化报告；就绪探针在核心依赖失败时返回 503。
"""

from __future__ import annotations

import pytest


@pytest.mark.unit
def test_health_live_always_ok(client) -> None:  # type: ignore[no-untyped-def]
    """存活探针不触碰任何外部依赖，必须恒为 200。"""
    resp = client.get("/health/live")
    assert resp.status_code == 200
    body = resp.json()
    assert body["code"] == 0
    assert body["data"]["alive"] is True
    assert body["request_id"]


@pytest.mark.unit
def test_health_full_returns_structured_report(client) -> None:  # type: ignore[no-untyped-def]
    """完整健康检查必须返回可解析的结构，且包含 mysql 与 redis 两个组件。"""
    resp = client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["code"] == 0

    report = body["data"]
    assert report["status"] in {"ok", "degraded", "unhealthy"}
    names = {item["name"] for item in report["components"]}
    assert {"mysql", "redis", "milvus"} <= names
    for item in report["components"]:
        assert item["status"] in {"ok", "failed", "skipped"}
        assert isinstance(item["latency_ms"], int | float)


@pytest.mark.unit
def test_health_ready_checks_core_dependencies(client) -> None:  # type: ignore[no-untyped-def]
    """就绪探针覆盖真实问答所需的本地依赖。"""
    resp = client.get("/health/ready")
    assert resp.status_code in {200, 503}
    report = resp.json()["data"]
    names = {item["name"] for item in report["components"]}
    assert {"mysql", "redis", "milvus", "embedding"} <= names
    assert resp.status_code == (503 if report["failed_components"] else 200)


@pytest.mark.unit
def test_health_ready_returns_503_when_milvus_fails(client, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from app.api.v1.routes import health as health_module
    from app.schemas.health import ComponentHealth, HealthReport

    monkeypatch.setattr(
        health_module,
        "_collect",
        lambda _items: HealthReport(
            status="degraded",
            app="CampusAffairsQA",
            version="test",
            env="testing",
            failed_components=["milvus"],
            components=[ComponentHealth(name="milvus", status="failed", detail="unavailable")],
        ),
    )
    resp = client.get("/health/ready")
    assert resp.status_code == 503
    assert resp.json()["code"] == 50300
    assert resp.json()["data"]["failed_components"] == ["milvus"]


@pytest.mark.unit
def test_request_id_header_present(client) -> None:  # type: ignore[no-untyped-def]
    """每个响应都必须带 X-Request-ID，便于全链路排查。"""
    resp = client.get("/health/live")
    assert resp.headers.get("X-Request-ID")

    # 客户端可传入 request_id 并原样返回
    resp2 = client.get("/health/live", headers={"X-Request-ID": "trace-abc-123"})
    assert resp2.headers["X-Request-ID"] == "trace-abc-123"
    assert resp2.json()["request_id"] == "trace-abc-123"
