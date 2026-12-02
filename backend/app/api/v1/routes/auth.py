"""认证接口：注册、登录、刷新令牌、退出登录、当前用户信息。"""

from __future__ import annotations

from fastapi import APIRouter, Body

from app.api.deps import AuthCtx, CurrentUserDep, DbSession
from app.core.response import ApiResponse
from app.schemas.auth import (
    LoginRequest,
    LoginResult,
    LogoutRequest,
    RefreshRequest,
    RegisterRequest,
    TokenResponse,
)
from app.schemas.user import UserProfile
from app.services.auth_service import AuthService
from app.services.user_service import UserService

router = APIRouter(prefix="/auth", tags=["认证"])


def _service(db: DbSession) -> AuthService:
    return AuthService(db)


@router.post(
    "/register",
    response_model=ApiResponse[UserProfile],
    summary="学生注册",
    description="学生自主注册。角色固定为 student，不接受客户端指定角色。",
)
def register(
    payload: RegisterRequest,
    db: DbSession,
    ctx: AuthCtx,
) -> ApiResponse[UserProfile]:
    profile = _service(db).register(payload, ctx)
    return ApiResponse.success(profile, message="注册成功，请登录")


@router.post(
    "/login",
    response_model=ApiResponse[LoginResult],
    summary="登录",
    description="使用登录名与密码登录，返回访问令牌、刷新令牌与权限点。",
)
def login(
    payload: LoginRequest,
    db: DbSession,
    ctx: AuthCtx,
) -> ApiResponse[LoginResult]:
    token, profile, permissions = _service(db).login(payload, ctx)
    return ApiResponse.success(LoginResult(token=token, user=profile, permissions=permissions))


@router.post(
    "/refresh",
    response_model=ApiResponse[LoginResult],
    summary="刷新访问令牌",
    description="使用刷新令牌换取新的访问令牌；旧刷新令牌立即失效（令牌轮转）。",
)
def refresh(
    payload: RefreshRequest,
    db: DbSession,
    ctx: AuthCtx,
) -> ApiResponse[LoginResult]:
    token, profile, permissions = _service(db).refresh(payload.refresh_token, ctx)
    return ApiResponse.success(LoginResult(token=token, user=profile, permissions=permissions))


@router.post(
    "/logout",
    response_model=ApiResponse[dict],
    summary="退出登录",
    description="撤销当前刷新令牌会话，并把当前访问令牌加入黑名单，实现即时失效。",
)
def logout(
    db: DbSession,
    current: CurrentUserDep,
    ctx: AuthCtx,
    payload: LogoutRequest = Body(default=LogoutRequest()),
) -> ApiResponse[dict]:
    _service(db).logout(
        user=current.user,
        access_jti=current.payload.jti,
        access_expires_at=current.payload.expires_at,
        refresh_token=payload.refresh_token,
        ctx=ctx,
    )
    return ApiResponse.success({"logged_out": True}, message="已退出登录")


@router.get(
    "/me",
    response_model=ApiResponse[UserProfile],
    summary="获取当前登录用户",
    description="返回当前登录用户的资料，用于前端刷新页面后恢复登录态。",
)
def read_current_user(
    db: DbSession,
    current: CurrentUserDep,
) -> ApiResponse[UserProfile]:
    profile = UserService(db).get_profile(current.id)
    return ApiResponse.success(profile)


@router.get(
    "/me/permissions",
    response_model=ApiResponse[dict],
    summary="获取当前用户权限点",
    description="返回权限点列表，前端据此决定是否展示管理端入口；真实校验始终在后端。",
)
def read_current_permissions(current: CurrentUserDep) -> ApiResponse[dict]:
    permissions = sorted(current.permissions)
    return ApiResponse.success(
        {
            "permissions": permissions,
            "roles": current.user.role_codes,
            "is_superuser": current.user.is_superuser,
            "is_admin": current.user.is_superuser
            or bool(set(current.user.role_codes) & {"admin", "assistant"}),
        }
    )


@router.post(
    "/refresh-token",
    response_model=ApiResponse[TokenResponse],
    summary="仅刷新访问令牌",
    description="内部使用：只需要新访问令牌时调用，不返回用户信息。",
    include_in_schema=False,
)
def refresh_token_only(
    payload: RefreshRequest,
    db: DbSession,
    ctx: AuthCtx,
) -> ApiResponse[TokenResponse]:
    token, _, _ = _service(db).refresh(payload.refresh_token, ctx)
    return ApiResponse.success(token)
