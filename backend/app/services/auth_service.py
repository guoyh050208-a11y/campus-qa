"""认证服务：注册、登录、刷新、退出、修改密码。

安全要点：
1. 登录失败时对外只返回「用户名或密码错误」，不区分用户是否存在，避免账号枚举；
2. 账号被禁用/锁定后，即使持有有效令牌也无法继续访问（每次请求都校验数据库状态）；
3. 刷新令牌轮转：每次刷新都会撤销旧会话并签发新会话；
   若检测到已撤销的刷新令牌被再次使用，则撤销该用户全部会话（疑似令牌泄露）；
4. 修改密码后可选注销其他设备；新密码不得与最近使用的密码相同。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy.orm import Session

from app.core.logging import get_logger, log_extra
from app.core.permissions import DEFAULT_REGISTER_ROLE
from app.core.response import BizCode, BizError, ConflictError, NotFoundError, UnauthorizedError
from app.core.security import (
    TokenError,
    create_access_token,
    create_refresh_token,
    decode_token,
    hash_password,
    hash_token,
    revoke_access_token,
    validate_password_strength,
    verify_password,
)
from app.models.identity import LoginSession, User, UserStatus
from app.models.qa import AuditAction, AuditLog
from app.repositories.audit_repo import AuditRepository
from app.repositories.role_repo import RoleRepository
from app.repositories.user_repo import UserRepository
from app.schemas.auth import LoginRequest, RegisterRequest, TokenResponse
from app.schemas.user import UserProfile

logger = get_logger(__name__)

# 允许复用的历史密码条数
_PASSWORD_HISTORY_LIMIT = 3


@dataclass
class AuthContext:
    """一次认证请求的上下文，用于审计与令牌签发。"""

    ip: str | None = None
    user_agent: str | None = None
    request_id: str | None = None


def _generate_session_id() -> int:
    """生成登录会话主键。

    登录会话 ID 会写进访问/刷新令牌的 sid 声明，必须在签发令牌前确定，
    因此不使用数据库自增，而是取 64 位随机数（碰撞概率可忽略，
    且 login_sessions.id 为主键，重复时插入会直接失败而不会静默出错）。
    """
    return uuid.uuid4().int & ((1 << 62) - 1)


class AuthService:
    """认证服务。事务边界：每个公开方法内部提交。"""

    def __init__(self, db: Session) -> None:
        self.db = db
        self.users = UserRepository(db)
        self.roles = RoleRepository(db)
        self.audits = AuditRepository(db)

    # ============================== 注册 ==============================

    def register(self, payload: RegisterRequest, ctx: AuthContext) -> UserProfile:
        """学生自主注册。角色固定为 student，不接受客户端传入的角色。"""
        if self.users.exists_username(payload.username):
            raise ConflictError("该登录名已被注册")
        if payload.email and self.users.exists_email(str(payload.email)):
            raise ConflictError("该邮箱已被注册")
        if payload.student_no and self.users.exists_student_no(payload.student_no):
            raise ConflictError("该学号已被注册")

        role = self.roles.get_by_code(DEFAULT_REGISTER_ROLE)
        if role is None:
            raise BizError(
                "系统尚未初始化角色数据，请联系管理员",
                BizCode.DEPENDENCY_ERROR,
                http_status=503,
            )

        user = User(
            username=payload.username,
            email=str(payload.email) if payload.email else None,
            password_hash=hash_password(payload.password),
            real_name=payload.real_name,
            student_no=payload.student_no,
            college=payload.college,
            major=payload.major,
            grade=payload.grade,
            status=UserStatus.ACTIVE,
        )
        user.roles = [role]
        self.users.create(user)
        self.users.add_password_history(user.id, user.password_hash)

        self._audit(
            AuditAction.USER_REGISTER,
            actor=user,
            target_type="user",
            target_id=str(user.id),
            detail={"username": user.username, "roles": [role.code]},
            ctx=ctx,
        )
        self.db.commit()
        self.db.refresh(user)
        logger.info("用户注册成功", extra=log_extra(user_id=user.id, username=user.username))
        return UserProfile.model_validate(user)

    # ============================== 登录 ==============================

    def login(self, payload: LoginRequest, ctx: AuthContext) -> tuple[TokenResponse, UserProfile, list[str]]:
        """账号密码登录。返回 (令牌, 用户信息, 权限点)。"""
        user = self.users.get_by_username(payload.username)
        if user is None or not verify_password(payload.password, user.password_hash):
            # 不区分「用户不存在」与「密码错误」，并记录失败审计
            if user is not None:
                self._audit(
                    AuditAction.USER_LOGIN_FAILED,
                    actor=user,
                    target_type="user",
                    target_id=str(user.id),
                    detail={"reason": "bad_credentials"},
                    ctx=ctx,
                    result="failure",
                )
                self.db.commit()
            logger.warning("登录失败", extra=log_extra(username=payload.username, reason="bad_credentials"))
            raise UnauthorizedError("用户名或密码错误")

        if user.status == UserStatus.DISABLED:
            self._audit(
                AuditAction.USER_LOGIN_FAILED,
                actor=user,
                target_type="user",
                target_id=str(user.id),
                detail={"reason": "disabled"},
                ctx=ctx,
                result="failure",
            )
            self.db.commit()
            raise BizError("账号已被禁用，请联系管理员", BizCode.FORBIDDEN, http_status=403)

        if user.status == UserStatus.LOCKED:
            self._audit(
                AuditAction.USER_LOGIN_FAILED,
                actor=user,
                target_type="user",
                target_id=str(user.id),
                detail={"reason": "locked"},
                ctx=ctx,
                result="failure",
            )
            self.db.commit()
            raise BizError("账号已被锁定，请联系管理员", BizCode.FORBIDDEN, http_status=403)

        return self._establish_session(user, ctx, audit_action=AuditAction.USER_LOGIN)

    # ============================== 刷新 ==============================

    def refresh(self, refresh_token: str, ctx: AuthContext) -> tuple[TokenResponse, UserProfile, list[str]]:
        """刷新访问令牌。令牌轮转 + 复用检测。"""
        try:
            payload = decode_token(refresh_token, expected_type="refresh")
        except TokenError as exc:
            raise UnauthorizedError(str(exc)) from exc

        session = self.users.get_session_by_hash(hash_token(refresh_token))
        if session is None:
            raise UnauthorizedError("登录状态无效，请重新登录")

        if session.revoked_at is not None:
            # 已撤销的刷新令牌被再次使用：视为泄露风险，撤销该用户全部会话
            revoked = self.users.revoke_sessions(session.user_id, reason="reuse_detected")
            self._audit(
                AuditAction.USER_REFRESH,
                actor=session.user,
                target_type="login_session",
                target_id=str(session.id),
                detail={"reason": "refresh_token_reuse", "revoked_sessions": revoked},
                ctx=ctx,
                result="failure",
            )
            self.db.commit()
            logger.warning(
                "检测到刷新令牌重复使用，已撤销该用户全部会话",
                extra=log_extra(user_id=session.user_id, session_id=session.id),
            )
            raise UnauthorizedError("登录状态已失效，请重新登录")

        if session.expires_at <= datetime.now():
            raise UnauthorizedError("登录状态已过期，请重新登录")

        user = self.users.get_by_id(session.user_id)
        if user is None:
            raise NotFoundError("用户不存在")
        if not user.is_active:
            raise BizError("账号当前不可用，请联系管理员", BizCode.FORBIDDEN, http_status=403)

        if payload.session_id != session.id:
            raise UnauthorizedError("登录状态无效，请重新登录")

        # 轮转：撤销旧会话，签发新会话
        session.revoked_at = datetime.now()
        session.revoke_reason = "rotated"
        self.db.add(session)
        self.db.flush()

        result = self._establish_session(user, ctx, audit_action=AuditAction.USER_REFRESH)
        logger.info("刷新令牌成功", extra=log_extra(user_id=user.id))
        return result

    # ============================== 退出 ==============================

    def logout(
        self,
        user: User,
        access_jti: str,
        access_expires_at: datetime,
        refresh_token: str | None,
        ctx: AuthContext,
    ) -> None:
        """退出登录：撤销刷新令牌会话，并把当前访问令牌加入黑名单。"""
        revoked = 0
        if refresh_token:
            session = self.users.get_session_by_hash(hash_token(refresh_token))
            # 只允许撤销属于当前登录用户的会话
            if session is not None and session.user_id == user.id and session.revoked_at is None:
                session.revoked_at = datetime.now()
                session.revoke_reason = "logout"
                self.db.add(session)
                self.db.flush()
                revoked = 1

        revoked_access = revoke_access_token(access_jti, access_expires_at)

        self._audit(
            AuditAction.USER_LOGOUT,
            actor=user,
            target_type="user",
            target_id=str(user.id),
            detail={"session_revoked": bool(revoked), "access_token_revoked": revoked_access},
            ctx=ctx,
        )
        self.db.commit()
        logger.info("用户退出登录", extra=log_extra(user_id=user.id))

    # ============================== 修改密码 ==============================

    def change_password(
        self,
        user: User,
        old_password: str,
        new_password: str,
        logout_other_devices: bool,
        current_session_id: int | None,
        ctx: AuthContext,
    ) -> None:
        """修改本人密码。"""
        if not verify_password(old_password, user.password_hash):
            raise UnauthorizedError("当前密码不正确")

        if old_password == new_password:
            raise BizError("新密码不能与当前密码相同", BizCode.PARAM_ERROR, http_status=400)

        problems = validate_password_strength(new_password)
        if problems:
            raise BizError("；".join(problems), BizCode.PARAM_ERROR, http_status=400)

        # 历史密码查重的正确语义：
        # 历史表保存历次「设置过的密码」，最后一条即当前密码。
        # 当前密码已由上面的 old_password 校验覆盖，因此这里跳过最后一条，
        # 只判断新密码是否与「更早用过的密码」相同。
        # 若把当前密码一并纳入比较，任何一次改密都会被自己的当前哈希挡住。
        history_hashes = self.users.list_recent_password_hashes(user.id, _PASSWORD_HISTORY_LIMIT + 1)
        earlier_hashes = history_hashes[1:]
        for history_hash in earlier_hashes:
            if verify_password(new_password, history_hash):
                raise BizError(
                    f"新密码不能与最近 {_PASSWORD_HISTORY_LIMIT} 次使用过的密码相同",
                    BizCode.PARAM_ERROR,
                    http_status=400,
                )

        user.password_hash = hash_password(new_password)
        self.db.add(user)
        # 记录本次设置的密码，供后续改密时查重
        self.users.add_password_history(user.id, user.password_hash)

        revoked = 0
        if logout_other_devices:
            revoked = self.users.revoke_sessions(
                user.id, reason="password_changed", except_session_id=current_session_id
            )

        self._audit(
            AuditAction.USER_PASSWORD_CHANGED,
            actor=user,
            target_type="user",
            target_id=str(user.id),
            detail={"logout_other_devices": logout_other_devices, "revoked_sessions": revoked},
            ctx=ctx,
        )
        self.db.commit()
        logger.info("用户修改密码", extra=log_extra(user_id=user.id, revoked_sessions=revoked))

    # ============================== 内部方法 ==============================

    def _establish_session(
        self, user: User, ctx: AuthContext, *, audit_action: str
    ) -> tuple[TokenResponse, UserProfile, list[str]]:
        """建立登录会话：写入 LoginSession、签发访问与刷新令牌、更新登录信息。

        实现要点：刷新令牌的 JWT 需要携带会话 ID（sid），而会话 ID 由数据库生成。
        为避免「先插入占位行、再回填摘要」这种两步写入（曾导致数据库中的摘要与
        实际令牌不一致，进而触发错误的「刷新令牌复用」判定），这里预先分配一个
        随机主键，使 session_id 在插入前就已确定，一次写入即可完成。
        """
        now = datetime.now()
        session_id = _generate_session_id()

        refresh_token, refresh_hash, refresh_expires = create_refresh_token(
            user_id=user.id, session_id=session_id
        )
        access_token, access_expires = create_access_token(
            user_id=user.id,
            username=user.username,
            roles=user.role_codes,
            is_superuser=user.is_superuser,
            session_id=session_id,
        )

        session = LoginSession(
            id=session_id,
            user_id=user.id,
            refresh_token_hash=refresh_hash,
            issued_at=now,
            expires_at=refresh_expires,
            ip=ctx.ip,
            user_agent=(ctx.user_agent or "")[:255] or None,
        )
        self.users.create_session(session)

        user.last_login_at = now
        user.last_login_ip = ctx.ip

        self.db.add(user)
        self._audit(
            audit_action,
            actor=user,
            target_type="login_session",
            target_id=str(session_id),
            detail={"roles": user.role_codes},
            ctx=ctx,
        )
        self.db.commit()
        self.db.refresh(user)

        token = TokenResponse(
            access_token=access_token,
            refresh_token=refresh_token,
            token_type="Bearer",
            expires_in=int((access_expires - datetime.now(UTC)).total_seconds()),
            expires_at=access_expires,
        )
        permissions = sorted(user.permission_codes)
        return token, UserProfile.model_validate(user), permissions

    def _audit(
        self,
        action: str,
        *,
        actor: User | None,
        target_type: str | None = None,
        target_id: str | None = None,
        detail: dict | None = None,
        ctx: AuthContext | None = None,
        result: str = "success",
    ) -> None:
        self.audits.create(
            AuditLog(
                actor_id=actor.id if actor else None,
                actor_username=actor.username if actor else None,
                action=action,
                target_type=target_type,
                target_id=target_id,
                detail=detail,
                ip=ctx.ip if ctx else None,
                request_id=ctx.request_id if ctx else None,
                result=result,
            )
        )
