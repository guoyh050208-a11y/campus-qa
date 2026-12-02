"""健康检查与系统信息接口。

- GET /health        完整依赖检查（数据库、Redis、Milvus）
- GET /health/live   存活探针，不触碰任何外部依赖
- GET /health/ready  就绪探针，检查数据库、Redis、Milvus 与向量模型配置
- GET /api/v1/meta   系统基础信息，供前端展示与联调自检
"""

from __future__ import annotations

import time

from fastapi import APIRouter, Response

from app import __version__
from app.core.config import settings
from app.core.database import check_database
from app.core.milvus_client import check_milvus
from app.core.redis_client import check_redis
from app.core.response import ApiResponse, BizCode
from app.schemas.health import ComponentHealth, HealthReport

router = APIRouter(tags=["系统"])


def _check(name: str, checker) -> ComponentHealth:  # type: ignore[no-untyped-def]
    started = time.perf_counter()
    ok, detail = checker()
    elapsed = round((time.perf_counter() - started) * 1000, 2)
    if ok:
        status = "ok"
    elif detail.startswith("not_configured"):
        status = "skipped"
    else:
        status = "failed"
    return ComponentHealth(name=name, status=status, detail=detail, latency_ms=elapsed)


def _collect(components: list[ComponentHealth], include_milvus: bool = True) -> HealthReport:
    checks: list[ComponentHealth] = [
        _check("mysql", check_database),
        _check("redis", check_redis),
    ]
    if include_milvus:
        checks.append(_check("milvus", check_milvus))
        checks.append(_check("embedding", _check_embedding))

    # failed_components 只统计**核心依赖**：Jev 是可选依赖，未启用/未配置
    # 都不应让系统整体变成 degraded。
    failed = [item.name for item in checks if item.status == "failed"]
    overall = "ok"
    if failed:
        overall = "degraded" if len(failed) < len(checks) else "unhealthy"

    # Jev 状态附加展示：disabled / configured / unavailable
    if include_milvus:
        checks.append(_check("jev", _check_jev))
        checks.append(_check("poppler", _check_poppler))

    return HealthReport(
        status=overall,
        app=settings.app_name,
        version=__version__,
        env=settings.app_env,
        failed_components=failed,
        components=checks,
    )


def _check_jev() -> tuple[bool, str]:
    """Jev 是**可选依赖**：只检查配置，不发起真实调用（避免外部费用）。

    状态语义：
    - disabled     未启用 → ok
    - unavailable  已启用但未配置 Key → 以 not_configured 前缀表示（健康检查显示为 skipped）
    - configured   已启用并配置
    """
    from app.services.jev_client import check_jev

    return check_jev()


def _check_poppler() -> tuple[bool, str]:
    """Poppler 状态：PDF 解析的**冗余引擎**，缺失不影响主流程（pypdf 仍可用）。

    但它是「pypdf 提取失败/乱码时拯救整份资料」的唯一回退手段，
    因此必须显式暴露出来，避免在缺少 Poppler 的环境里静默退化。
    """
    try:
        from app.services.pdf_extractors import poppler_available, poppler_version

        if not poppler_available():
            return True, "not_configured：未找到 pdftotext，PDF 回退引擎不可用（主引擎 pypdf 仍可用）"
        return True, f"available {poppler_version()}"
    except Exception as exc:  # pragma: no cover - 环境异常
        return False, f"{type(exc).__name__}: {exc}"


def _check_embedding() -> tuple[bool, str]:
    """BGE-M3 向量化可用性检查：只检查模型目录与运行信息，不触发模型加载。"""
    try:
        from app.vector.embedding import get_embedder

        return get_embedder().check()
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


@router.get("/health", response_model=ApiResponse[HealthReport], summary="完整健康检查")
def health() -> ApiResponse[HealthReport]:
    return ApiResponse.success(_collect([]))


@router.get("/health/live", response_model=ApiResponse[dict], summary="存活探针")
def health_live() -> ApiResponse[dict]:
    return ApiResponse.success({"alive": True, "version": __version__})


@router.get("/health/ready", response_model=ApiResponse[HealthReport], summary="就绪探针")
def health_ready(response: Response) -> ApiResponse[HealthReport]:
    report = _collect([])
    if report.failed_components:
        response.status_code = 503
        return ApiResponse.fail(BizCode.DEPENDENCY_ERROR, "核心依赖未就绪", report)
    return ApiResponse.success(report)
