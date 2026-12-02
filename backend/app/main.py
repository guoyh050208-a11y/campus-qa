"""FastAPI 应用工厂。

启动顺序：加载配置 -> 初始化日志 -> 建目录 -> 注册中间件 -> 注册路由 -> 注册异常处理。
关闭时释放 Redis / Milvus / 数据库连接池。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app import __version__
from app.core.config import settings
from app.core.database import engine
from app.core.exception_handlers import register_exception_handlers
from app.core.logging import get_logger, log_extra, setup_logging
from app.core.middleware import RateLimitMiddleware, RequestContextMiddleware, SecurityHeadersMiddleware
from app.core.milvus_client import close_milvus
from app.core.redis_client import close_redis

logger = get_logger(__name__)

API_PREFIX = "/api/v1"


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """应用生命周期。"""
    settings.ensure_directories()
    logger.info(
        "应用启动",
        extra=log_extra(
            app=settings.app_name,
            version=__version__,
            env=settings.app_env,
            database=settings.database_url_safe,
            milvus=settings.milvus_uri,
            llm_model=settings.llm_model,
            llm_api_key_configured=bool(settings.llm_api_key),
        ),
    )
    _check_pdf_engines()
    yield
    close_redis()
    close_milvus()
    engine.dispose()
    logger.info("应用关闭")


def _check_pdf_engines() -> None:
    """启动自检：PDF 解析引擎可用性。

    Poppler 是 pypdf 的**冗余回退引擎**，缺失不会让服务启动失败，
    但必须在日志中显式告警——否则一旦遇到 pypdf 无法正确提取的 PDF，
    系统会在缺少回退手段的情况下静默退化。
    """
    from app.services.pdf_extractors import describe_engines

    engines = describe_engines()
    logger.info("PDF 解析引擎自检", extra=log_extra(**engines))
    if not engines["pdftotext"]["available"]:
        logger.warning(
            "未找到 pdftotext（Poppler），PDF 解析回退引擎不可用；"
            "请安装 poppler-utils 或设置 PDFTOTEXT_PATH。"
            "此时若 pypdf 提取质量不合格，相关文档将被拒绝索引而不是以乱码入库。"
        )


def create_app() -> FastAPI:
    """构建 FastAPI 应用实例。"""
    setup_logging()

    app = FastAPI(
        title="面向校园事务的可溯源多智能体问答系统设计与实现 API",
        description=(
            "面向校园事务的可溯源多智能体问答系统设计与实现后端接口。\n\n"
            "**重要声明**：本系统回答仅依据校内已审核公开资料生成，"
            "涉及个人成绩、处分、资助资格与审批结果时，不替代学校作出决定，"
            "请以学校最新正式通知为准。"
        ),
        version=__version__,
        docs_url="/docs",
        redoc_url="/redoc",
        openapi_url="/openapi.json",
        lifespan=lifespan,
    )

    # 中间件顺序（Starlette：**后添加的先执行**，即最后添加的在最外层）：
    #   SecurityHeaders → RequestContext → RateLimit → 路由
    # 这样限流被拒时响应仍会经过 RequestContext，从而带上 X-Request-ID 与访问日志。
    # （此前写成「先 RequestContext 再 RateLimit」，实际顺序相反，
    #   导致 429 响应缺少 request_id——由 tests/test_security_hardening.py 发现。）
    app.add_middleware(RateLimitMiddleware)
    app.add_middleware(RequestContextMiddleware)
    app.add_middleware(SecurityHeadersMiddleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.app_cors_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["*"],
        expose_headers=["X-Request-ID", "X-RateLimit-Remaining"],
    )

    register_exception_handlers(app)

    from app.api.v1.router import api_router
    from app.api.v1.routes.health import router as health_router

    # 健康检查同时挂在根路径与 API 前缀下：
    # - 根路径 /health：供 Nginx、容器与运维探针直接访问（不经过 /api 前缀）；
    # - 前缀路径 /api/v1/health：前端统一使用 VITE_API_BASE_URL=/api/v1，
    #   若只挂根路径，前端的 /api/v1/health 会 404（曾出现「系统状态」页报 Not Found）。
    app.include_router(health_router)
    app.include_router(health_router, prefix=API_PREFIX)
    app.include_router(api_router, prefix=API_PREFIX)

    return app


app = create_app()
