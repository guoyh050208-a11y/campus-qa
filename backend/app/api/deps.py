"""FastAPI 依赖注入：数据库会话、当前用户、权限校验。

权限校验原则：
- 令牌中携带的角色与权限点只用于前端展示，**后端一律以数据库为准**；
- 每次请求都校验用户状态，账号被禁用/锁定后立即失效；
- 所有管理端接口都必须显式声明所需权限点。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from app.core.context import get_request_id, set_user_id
from app.core.database import get_db
from app.core.logging import get_logger, log_extra
from app.core.response import BizCode, BizError, ForbiddenError, UnauthorizedError
from app.core.security import TokenError, TokenPayload, decode_token, is_access_token_revoked
from app.models.identity import User, UserStatus
from app.repositories.user_repo import UserRepository
from app.services.auth_service import AuthContext

logger = get_logger(__name__)

# auto_error=False：未携带令牌时由我们返回统一响应，而不是框架的 403
_bearer = HTTPBearer(auto_error=False, description="Bearer 访问令牌")

DbSession = Annotated[Session, Depends(get_db)]
BearerCredentials = Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)]


@dataclass
class CurrentUser:
    """当前登录用户及其令牌上下文。"""

    user: User
    payload: TokenPayload
    session_id: int | None

    @property
    def id(self) -> int:
        return self.user.id

    @property
    def permissions(self) -> set[str]:
        """数据库中的真实权限集合；超级管理员视为拥有全部权限。"""
        if self.user.is_superuser:
            from app.core.permissions import ALL_PERMISSION_CODES

            return set(ALL_PERMISSION_CODES)
        return self.user.permission_codes

    def has_permission(self, code: str) -> bool:
        return self.user.is_superuser or code in self.user.permission_codes


def get_auth_context(request: Request) -> AuthContext:
    """构造审计上下文：来源 IP、UA、请求追踪标识。"""
    from app.core.middleware import _client_ip

    ip = _client_ip(request)
    return AuthContext(
        ip=ip,
        user_agent=request.headers.get("user-agent"),
        request_id=get_request_id(),
    )


AuthCtx = Annotated[AuthContext, Depends(get_auth_context)]


def get_current_user(
    db: DbSession,
    credentials: BearerCredentials,
) -> CurrentUser:
    """解析访问令牌并加载当前用户。"""
    if credentials is None or not credentials.credentials:
        raise UnauthorizedError("请先登录")

    try:
        payload = decode_token(credentials.credentials, expected_type="access")
    except TokenError as exc:
        raise UnauthorizedError(str(exc)) from exc

    # 退出登录后的访问令牌立即失效
    if is_access_token_revoked(payload.jti):
        raise UnauthorizedError("登录状态已失效，请重新登录")

    user = UserRepository(db).get_by_id(payload.user_id)
    if user is None:
        raise UnauthorizedError("用户不存在或已被删除")

    if user.status == UserStatus.DISABLED:
        raise BizError("账号已被禁用，请联系管理员", BizCode.FORBIDDEN, http_status=403)
    if user.status == UserStatus.LOCKED:
        raise BizError("账号已被锁定，请联系管理员", BizCode.FORBIDDEN, http_status=403)

    # 说明：不比较令牌签发时间与 user.updated_at。
    # 修改资料同样会更新 updated_at，用它做失效判断会误伤正常用户；
    # 改密后的强制下线由「撤销刷新令牌会话 + 访问令牌加入黑名单」共同保证。

    set_user_id(user.id)
    return CurrentUser(user=user, payload=payload, session_id=payload.session_id)


CurrentUserDep = Annotated[CurrentUser, Depends(get_current_user)]
"""当前登录用户依赖。

重要：这里调用 Depends() 生成一个真正的依赖标记对象，而不是把 Depends 本身
放进 Annotated 元数据。后者在**函数体内部使用**时 FastAPI 仍能识别，
但一旦当作别名用在显式标注的参数上（如 `_: AdminUserDep`），
FastAPI 会把它当成普通查询参数，导致接口莫名返回 400 参数校验失败。
统一使用 `Annotated[T, Depends(...)]` 可以同时满足两种用法。
"""


def require_permissions(*required: str):
    """构造权限校验依赖。

    用法：
        @router.get("/users", dependencies=[Depends(require_permissions("user:read"))])
    或直接注入当前用户：
        def handler(current: Annotated[CurrentUser, Depends(require_permissions("user:read"))])
    """

    def _checker(current: CurrentUserDep) -> CurrentUser:
        if not required:
            return current
        missing = [code for code in required if not current.has_permission(code)]
        if missing:
            logger.warning(
                "权限不足",
                extra=log_extra(
                    user_id=current.id,
                    required=list(required),
                    missing=missing,
                ),
            )
            raise ForbiddenError(f"没有操作权限：{', '.join(missing)}")
        return current

    return _checker


def require_admin_role(current: CurrentUserDep) -> CurrentUser:
    """要求拥有管理端角色（admin 或 assistant）或超级管理员身份。"""
    from app.core.permissions import ADMIN_ROLE_CODES

    if current.user.is_superuser:
        return current
    if not set(current.user.role_codes) & set(ADMIN_ROLE_CODES):
        raise ForbiddenError("该接口仅对管理端开放")
    return current


# 供需要「管理端当前用户」的处理函数显式注入使用。
# 必须写成 Annotated[..., Depends(函数)] 的形式：FastAPI 会读取 Depends 标记
# 并调用其中的函数，而不能写成 Depends(某个类型别名)，否则会把别名当成依赖函数直接调用。
FullAdminDep = Annotated[CurrentUser, Depends(require_admin_role)]
