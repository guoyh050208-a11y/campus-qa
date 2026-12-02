"""个人资料接口：查看、修改资料与修改密码。"""

from __future__ import annotations

from fastapi import APIRouter

from app.api.deps import AuthCtx, CurrentUserDep, DbSession
from app.core.response import ApiResponse
from app.schemas.auth import ChangePasswordRequest
from app.schemas.user import UpdateProfileRequest, UserProfile
from app.services.auth_service import AuthService
from app.services.user_service import UserService

router = APIRouter(prefix="/profile", tags=["个人中心"])


@router.get(
    "",
    response_model=ApiResponse[UserProfile],
    summary="查看个人资料",
)
def read_profile(db: DbSession, current: CurrentUserDep) -> ApiResponse[UserProfile]:
    return ApiResponse.success(UserService(db).get_profile(current.id))


@router.put(
    "",
    response_model=ApiResponse[UserProfile],
    summary="修改个人资料",
    description="仅允许修改姓名、学院、专业、年级与邮箱；用户名、学号、角色与状态不可自行修改。",
)
def update_profile(
    payload: UpdateProfileRequest,
    db: DbSession,
    current: CurrentUserDep,
    ctx: AuthCtx,
) -> ApiResponse[UserProfile]:
    profile = UserService(db).update_profile(current.id, payload, ctx)
    return ApiResponse.success(profile, message="资料已更新")


@router.post(
    "/password",
    response_model=ApiResponse[dict],
    summary="修改密码",
    description="校验当前密码与新密码强度，禁止复用最近三次使用过的密码。",
)
def change_password(
    payload: ChangePasswordRequest,
    db: DbSession,
    current: CurrentUserDep,
    ctx: AuthCtx,
) -> ApiResponse[dict]:
    AuthService(db).change_password(
        user=current.user,
        old_password=payload.old_password,
        new_password=payload.new_password,
        logout_other_devices=payload.logout_other_devices,
        current_session_id=current.session_id,
        ctx=ctx,
    )
    return ApiResponse.success({"changed": True}, message="密码已修改")
