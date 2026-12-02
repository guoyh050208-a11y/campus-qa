"""管理端接口：用户管理、角色与权限查询。

所有接口都要求管理端角色 + 具体权限点，且权限以后端数据库为准，
前端伪造角色或权限字段不会产生任何效果。

依赖组合说明：
- require_admin_role：要求管理端角色（admin/assistant）或超级管理员身份，作为第一道门；
- require_permissions(...)：要求具体权限点，作为第二道门。
读接口只挂权限点，写接口同时挂两道门，避免越权。

写法注意：依赖必须用 `Depends(函数)` 或 `Annotated[T, Depends(函数)]`。
写成 `Depends(类型别名)` 会让 FastAPI 把该别名当作依赖函数直接调用，导致 400。
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Query

from app.api.deps import (
    AuthCtx,
    CurrentUserDep,
    DbSession,
    FullAdminDep,
    require_admin_role,
    require_permissions,
)
from app.core.permissions import ALL_PERMISSION_CODES
from app.core.response import ApiResponse, BizCode, BizError, PageData, PageMeta
from app.models.identity import UserStatus
from app.repositories.pagination import PageParams
from app.schemas.user import (
    AdminCreateUserRequest,
    AdminResetPasswordRequest,
    AdminUpdateUserRolesRequest,
    AdminUpdateUserStatusRequest,
    RoleDetail,
    UserAdminItem,
)
from app.services.user_service import UserService

router = APIRouter(prefix="/admin", tags=["管理端"])


def _page_params(
    page: Annotated[int, Query(ge=1, description="页码，从 1 开始")] = 1,
    page_size: Annotated[int, Query(ge=1, le=100, description="每页条数，最大 100")] = 20,
) -> PageParams:
    return PageParams(page=page, page_size=page_size)


PageParamsDep = Annotated[PageParams, Depends(_page_params)]


# ============================== 角色与权限 ==============================


@router.get(
    "/roles",
    response_model=ApiResponse[list[RoleDetail]],
    summary="角色与权限清单",
    dependencies=[Depends(require_admin_role), Depends(require_permissions("role:read"))],
)
def list_roles(db: DbSession) -> ApiResponse[list[RoleDetail]]:
    roles = UserService(db).list_roles()
    data = [
        RoleDetail(
            id=role.id,
            code=role.code,
            name=role.name,
            description=role.description,
            is_builtin=role.is_builtin,
            permissions=sorted(role.permission_codes),
        )
        for role in roles
    ]
    return ApiResponse.success(data)


@router.get(
    "/permissions",
    response_model=ApiResponse[list[str]],
    summary="全部权限点",
    dependencies=[Depends(require_admin_role), Depends(require_permissions("role:read"))],
)
def list_permissions() -> ApiResponse[list[str]]:
    return ApiResponse.success(sorted(ALL_PERMISSION_CODES))


@router.get(
    "/users/stats",
    response_model=ApiResponse[dict[str, int]],
    summary="用户统计",
    dependencies=[Depends(require_admin_role), Depends(require_permissions("user:read"))],
)
def user_stats(db: DbSession) -> ApiResponse[dict[str, int]]:
    return ApiResponse.success(UserService(db).user_statistics())


# ============================== 用户管理 ==============================


@router.get(
    "/users",
    response_model=ApiResponse[PageData[UserAdminItem]],
    summary="用户列表（分页）",
    description="真实分页：先统计总数，再按页取数。支持关键词、状态与角色过滤。",
    dependencies=[Depends(require_admin_role), Depends(require_permissions("user:read"))],
)
def list_users(
    db: DbSession,
    params: PageParamsDep,
    keyword: Annotated[str | None, Query(max_length=64, description="匹配用户名/姓名/学号")] = None,
    status: Annotated[str | None, Query(description="按状态过滤：active/disabled/locked")] = None,
    role_code: Annotated[str | None, Query(max_length=32, description="按角色编码过滤")] = None,
) -> ApiResponse[PageData[UserAdminItem]]:
    if status is not None and status not in UserStatus.ALL:
        raise BizError("状态取值不合法", BizCode.PARAM_ERROR, http_status=400)

    result = UserService(db).list_users(params, keyword=keyword, status=status, role_code=role_code)
    return ApiResponse.success(
        PageData(
            items=result.items,
            meta=PageMeta.build(page=result.page, page_size=result.page_size, total=result.total),
        )
    )


@router.get(
    "/users/{user_id}",
    response_model=ApiResponse[UserAdminItem],
    summary="用户详情",
    dependencies=[Depends(require_admin_role), Depends(require_permissions("user:read"))],
)
def get_user(user_id: int, db: DbSession) -> ApiResponse[UserAdminItem]:
    return ApiResponse.success(UserService(db).get_user_detail(user_id))


@router.post(
    "/users",
    response_model=ApiResponse[dict],
    summary="创建用户",
    dependencies=[Depends(require_permissions("user:manage"))],
)
def create_user(
    payload: AdminCreateUserRequest,
    db: DbSession,
    current: FullAdminDep,
    ctx: AuthCtx,
) -> ApiResponse[dict]:
    user, password = UserService(db).admin_create_user(payload, current.user, ctx)
    return ApiResponse.success(
        {"user": user.model_dump(mode="json"), "initial_password": password},
        message="用户已创建，请妥善转告初始密码",
    )


@router.patch(
    "/users/{user_id}/status",
    response_model=ApiResponse[UserAdminItem],
    summary="修改用户状态",
    description="启用、禁用或锁定用户。禁用/锁定会立即撤销该用户全部登录会话。",
    dependencies=[Depends(require_permissions("user:manage"))],
)
def update_user_status(
    user_id: int,
    payload: AdminUpdateUserStatusRequest,
    db: DbSession,
    current: FullAdminDep,
    ctx: AuthCtx,
) -> ApiResponse[UserAdminItem]:
    item = UserService(db).update_user_status(user_id, payload.status, payload.reason, current.user, ctx)
    return ApiResponse.success(item, message="用户状态已更新")


@router.patch(
    "/users/{user_id}/roles",
    response_model=ApiResponse[UserAdminItem],
    summary="修改用户角色",
    description=(
        "整体替换用户角色。接口无法授予超级管理员身份，"
        "也不能修改超级管理员的角色；非超级管理员只能授予自己权限范围内的角色。"
    ),
    dependencies=[Depends(require_permissions("role:manage"))],
)
def update_user_roles(
    user_id: int,
    payload: AdminUpdateUserRolesRequest,
    db: DbSession,
    current: FullAdminDep,
    ctx: AuthCtx,
) -> ApiResponse[UserAdminItem]:
    item = UserService(db).update_user_roles(user_id, payload.role_codes, payload.reason, current.user, ctx)
    return ApiResponse.success(item, message="用户角色已更新")


@router.post(
    "/users/{user_id}/reset-password",
    response_model=ApiResponse[dict],
    summary="重置用户密码",
    description="留空则由系统生成随机密码；重置后该用户全部登录会话失效。",
    dependencies=[Depends(require_permissions("user:manage"))],
)
def reset_user_password(
    user_id: int,
    payload: AdminResetPasswordRequest,
    db: DbSession,
    current: FullAdminDep,
    ctx: AuthCtx,
) -> ApiResponse[dict]:
    password = UserService(db).admin_reset_password(user_id, payload.new_password, current.user, ctx)
    return ApiResponse.success(
        {"user_id": user_id, "new_password": password},
        message="密码已重置，请妥善转告用户",
    )


# ============================== 自查接口 ==============================


@router.get(
    "/me/context",
    response_model=ApiResponse[dict],
    summary="当前管理端身份上下文",
    description="用于前端确认当前账号是否具备管理端能力，真实校验仍在各接口上。",
)
def my_admin_context(current: CurrentUserDep) -> ApiResponse[dict]:
    return ApiResponse.success(
        {
            "user_id": current.id,
            "username": current.user.username,
            "roles": current.user.role_codes,
            "is_superuser": current.user.is_superuser,
            "permissions": sorted(current.permissions),
        }
    )
