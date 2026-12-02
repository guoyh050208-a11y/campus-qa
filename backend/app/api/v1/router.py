"""API v1 路由汇总。"""

from __future__ import annotations

from fastapi import APIRouter

from app.api.v1.routes import (
    admin,
    admin_console,
    admin_documents,
    admin_route_eval,
    auth,
    meta,
    profile,
    qa,
)

api_router = APIRouter()
api_router.include_router(auth.router)
api_router.include_router(profile.router)
api_router.include_router(qa.router)
api_router.include_router(admin.router)
api_router.include_router(admin_console.router)
api_router.include_router(admin_documents.router)
api_router.include_router(admin_route_eval.router)
api_router.include_router(meta.router)
