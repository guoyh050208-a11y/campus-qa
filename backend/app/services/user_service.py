"""用户服务：个人资料、密码、以及管理端的用户与角色管理。

安全规则（防止越权与权限提升）：
1. 本人只能修改个人资料，不能修改角色、状态、用户名与学号；
2. 管理端不能修改自己的状态或角色，避免管理员误锁自己；
3. 管理端无法授予或剥夺「超级管理员」身份：超级管理员只能由初始化脚本设置；
4. 不能禁用/降级最后一个可用的管理员账号，避免系统失去管理能力；
5. 所有管理端写操作都写入审计日志。
"""

from __future__ import annotations

from sqlalchemy.orm import Session

from app.core.logging import get_logger, log_extra
from app.core.permissions import ADMIN_ROLE_CODES
from app.core.response import BizCode, BizError, ConflictError, ForbiddenError, NotFoundError
from app.core.security import generate_random_password, hash_password, validate_password_strength
from app.models.identity import Role, User, UserStatus
from app.models.qa import AuditAction, AuditLog
from app.repositories.audit_repo import AuditRepository
from app.repositories.pagination import PageParams, PageResult
from app.repositories.role_repo import RoleRepository
from app.repositories.user_repo import UserRepository
from app.schemas.user import (
    AdminCreateUserRequest,
    UpdateProfileRequest,
    UserAdminItem,
    UserProfile,
)
from app.services.auth_service import AuthContext

logger = get_logger(__name__)


class UserService:
    """用户服务。"""

    def __init__(self, db: Session) -> None:
        self.db = db
        self.users = UserRepository(db)
        self.roles = RoleRepository(db)
        self.audits = AuditRepository(db)

    # ============================== 个人资料 ==============================

    def get_profile(self, user_id: int) -> UserProfile:
        user = self._require_user(user_id)
        return UserProfile.model_validate(user)

    def update_profile(self, user_id: int, payload: UpdateProfileRequest, ctx: AuthContext) -> UserProfile:
        """修改本人资料。仅允许姓名、学院、专业、年级、邮箱。"""
        user = self._require_user(user_id)

        if payload.email and str(payload.email) != user.email and self.users.exists_email(str(payload.email)):
            raise ConflictError("该邮箱已被其他账号使用")

        changed: dict[str, object] = {}
        for field in ("real_name", "college", "major", "grade"):
            new_value = getattr(payload, field)
            if new_value != getattr(user, field):
                changed[field] = new_value
        if payload.email is not None and str(payload.email) != user.email:
            changed["email"] = str(payload.email)

        if not changed:
            return UserProfile.model_validate(user)

        self.users.update(user, changed)
        self._audit(
            AuditAction.USER_PROFILE_UPDATED,
            actor=user,
            target="user",
            target_id=str(user.id),
            detail={"fields": sorted(changed.keys())},
            ctx=ctx,
        )
        self.db.commit()
        self.db.refresh(user)
        logger.info("用户更新资料", extra=log_extra(user_id=user.id, fields=sorted(changed.keys())))
        return UserProfile.model_validate(user)

    # ============================== 管理端：查询 ==============================

    def list_users(
        self,
        params: PageParams,
        *,
        keyword: str | None = None,
        status: str | None = None,
        role_code: str | None = None,
    ) -> PageResult[UserAdminItem]:
        result = self.users.list_users(params, keyword=keyword, status=status, role_code=role_code)
        return PageResult(
            items=[UserAdminItem.model_validate(item) for item in result.items],
            total=result.total,
            page=result.page,
            page_size=result.page_size,
        )

    def get_user_detail(self, user_id: int) -> UserAdminItem:
        user = self._require_user(user_id)
        return UserAdminItem.model_validate(user)

    def list_roles(self) -> list[Role]:
        return self.roles.list_all()

    def user_statistics(self) -> dict[str, int]:
        """管理端用户概览：总数与各状态数量。"""
        by_status = self.users.count_by_status()
        stats = {
            "total": self.users.count_total(),
            "active": by_status.get(UserStatus.ACTIVE, 0),
            "disabled": by_status.get(UserStatus.DISABLED, 0),
            "locked": by_status.get(UserStatus.LOCKED, 0),
        }
        return stats

    # ============================== 管理端：写入 ==============================

    def admin_create_user(
        self, payload: AdminCreateUserRequest, actor: User, ctx: AuthContext
    ) -> tuple[UserAdminItem, str]:
        """管理员创建用户。返回 (用户信息, 使用的初始密码)。"""
        if self.users.exists_username(payload.username):
            raise ConflictError("该登录名已存在")
        if payload.email and self.users.exists_email(str(payload.email)):
            raise ConflictError("该邮箱已被注册")
        if payload.student_no and self.users.exists_student_no(payload.student_no):
            raise ConflictError("该学号已存在")

        roles = self._resolve_roles(payload.role_codes)

        password = payload.password or generate_random_password()
        problems = validate_password_strength(password)
        if problems:
            raise BizError("；".join(problems), BizCode.PARAM_ERROR, http_status=400)

        user = User(
            username=payload.username,
            email=str(payload.email) if payload.email else None,
            password_hash=hash_password(password),
            real_name=payload.real_name,
            student_no=payload.student_no,
            college=payload.college,
            major=payload.major,
            grade=payload.grade,
            status=UserStatus.ACTIVE,
        )
        user.roles = roles
        self.users.create(user)
        self.users.add_password_history(user.id, user.password_hash)

        self._audit(
            AuditAction.ADMIN_USER_CREATED,
            actor=actor,
            target="user",
            target_id=str(user.id),
            detail={"username": user.username, "roles": [item.code for item in roles]},
            ctx=ctx,
        )
        self.db.commit()
        self.db.refresh(user)
        logger.info(
            "管理员创建用户",
            extra=log_extra(actor_id=actor.id, user_id=user.id, roles=[item.code for item in roles]),
        )
        return UserAdminItem.model_validate(user), password

    def update_user_status(
        self,
        user_id: int,
        new_status: str,
        reason: str | None,
        actor: User,
        ctx: AuthContext,
    ) -> UserAdminItem:
        """启用/禁用/锁定用户。"""
        target = self._require_user(user_id)

        if target.id == actor.id:
            raise ForbiddenError("不能修改自己的账号状态")
        if target.is_superuser and not actor.is_superuser:
            raise ForbiddenError("无权操作超级管理员账号")
        if new_status not in UserStatus.ALL:
            raise BizError("状态取值不合法", BizCode.PARAM_ERROR, http_status=400)

        if target.status == new_status:
            return UserAdminItem.model_validate(target)

        # 禁用或锁定时，保证系统仍存在可用的管理员
        if new_status in (UserStatus.DISABLED, UserStatus.LOCKED) and self._is_admin_user(target):
            self._ensure_not_last_admin(target, action="禁用或锁定")

        old_status = target.status
        self.users.update(target, {"status": new_status})

        revoked = 0
        if new_status != UserStatus.ACTIVE:
            # 状态变更立即生效：撤销该用户所有登录会话
            revoked = self.users.revoke_sessions(target.id, reason="admin")

        self._audit(
            AuditAction.ADMIN_USER_STATUS_UPDATED,
            actor=actor,
            target="user",
            target_id=str(target.id),
            detail={
                "from": old_status,
                "to": new_status,
                "reason": reason,
                "revoked_sessions": revoked,
            },
            ctx=ctx,
        )
        self.db.commit()
        self.db.refresh(target)
        logger.info(
            "管理员修改用户状态",
            extra=log_extra(actor_id=actor.id, user_id=target.id, new_status=new_status, revoked=revoked),
        )
        return UserAdminItem.model_validate(target)

    def update_user_roles(
        self, user_id: int, role_codes: list[str], reason: str | None, actor: User, ctx: AuthContext
    ) -> UserAdminItem:
        """整体替换用户角色。"""
        target = self._require_user(user_id)

        if target.id == actor.id:
            raise ForbiddenError("不能修改自己的角色，请由其他管理员操作")
        if target.is_superuser:
            raise ForbiddenError("超级管理员的角色不可通过接口修改")
        if not actor.is_superuser:
            # 非超级管理员只能授予自己拥有的管理类权限范围内的角色
            actor_codes = set(actor.permission_codes)
            for code in role_codes:
                role = self.roles.get_by_code(code)
                if role is None:
                    raise BizError(f"角色不存在：{code}", BizCode.PARAM_ERROR, http_status=400)
                if not role.permission_codes.issubset(actor_codes):
                    raise ForbiddenError(f"无权授予角色：{code}")

        new_roles = self._resolve_roles(role_codes)
        old_codes = sorted(target.role_codes)
        new_codes = sorted(item.code for item in new_roles)

        # 如果被移除全部管理角色，需要保证系统仍有管理员
        was_admin = any(code in ADMIN_ROLE_CODES for code in old_codes)
        will_be_admin = any(code in ADMIN_ROLE_CODES for code in new_codes)
        if was_admin and not will_be_admin:
            self._ensure_not_last_admin(target, action="移除管理角色")

        self.users.replace_roles(target, new_roles)
        self._audit(
            AuditAction.ADMIN_USER_ROLES_UPDATED,
            actor=actor,
            target="user",
            target_id=str(target.id),
            detail={"from": old_codes, "to": new_codes, "reason": reason},
            ctx=ctx,
        )
        self.db.commit()
        self.db.refresh(target)
        logger.info(
            "管理员修改用户角色",
            extra=log_extra(actor_id=actor.id, user_id=target.id, roles=new_codes),
        )
        return UserAdminItem.model_validate(target)

    def admin_reset_password(
        self, user_id: int, new_password: str | None, actor: User, ctx: AuthContext
    ) -> str:
        """管理员重置用户密码。返回实际设置的密码（由管理员转告用户）。"""
        target = self._require_user(user_id)

        if target.is_superuser and not actor.is_superuser:
            raise ForbiddenError("无权重置超级管理员的密码")

        password = new_password or generate_random_password()
        problems = validate_password_strength(password)
        if problems:
            raise BizError("；".join(problems), BizCode.PARAM_ERROR, http_status=400)

        target.password_hash = hash_password(password)
        self.db.add(target)
        self.users.add_password_history(target.id, target.password_hash)
        # 重置后强制下线，用户必须用新密码重新登录
        revoked = self.users.revoke_sessions(target.id, reason="admin")

        self._audit(
            AuditAction.ADMIN_USER_STATUS_UPDATED,
            actor=actor,
            target="user",
            target_id=str(target.id),
            detail={"action": "reset_password", "revoked_sessions": revoked},
            ctx=ctx,
        )
        self.db.commit()
        logger.info("管理员重置用户密码", extra=log_extra(actor_id=actor.id, user_id=target.id))
        return password

    # ============================== 内部方法 ==============================

    def _require_user(self, user_id: int) -> User:
        user = self.users.get_by_id(user_id)
        if user is None:
            raise NotFoundError("用户不存在")
        return user

    def _resolve_roles(self, role_codes: list[str]) -> list[Role]:
        roles = self.roles.get_by_codes(role_codes)
        found = {item.code for item in roles}
        missing = [code for code in role_codes if code not in found]
        if missing:
            raise BizError(f"角色不存在：{', '.join(missing)}", BizCode.PARAM_ERROR, http_status=400)
        return roles

    @staticmethod
    def _is_admin_user(user: User) -> bool:
        return user.is_superuser or any(code in ADMIN_ROLE_CODES for code in user.role_codes)

    def _ensure_not_last_admin(self, target: User, action: str) -> None:
        """校验系统中至少还剩下一个可用的管理员账号。"""
        remaining = self._count_other_active_admins(target.id)
        if remaining <= 0:
            raise BizError(
                f"系统必须保留至少一个可用的管理员账号，无法{action}该用户",
                BizCode.CONFLICT,
                http_status=409,
            )

    def _count_other_active_admins(self, exclude_user_id: int) -> int:
        """统计除指定用户外，「可用的管理员」数量。

        可用 = 状态为 active，且（超级管理员 或 拥有 admin/assistant 角色）。
        用 EXISTS 子查询判断角色，避免联表产生的重复计数。
        """
        from sqlalchemy import exists, func, or_, select

        has_admin_role = exists().where(User.roles.any(Role.code.in_(list(ADMIN_ROLE_CODES))))
        stmt = select(func.count(User.id)).where(
            User.id != exclude_user_id,
            User.status == UserStatus.ACTIVE,
            or_(User.is_superuser.is_(True), has_admin_role),
        )
        return int(self.db.execute(stmt).scalar_one())

    def _audit(
        self,
        action: str,
        *,
        actor: User | None,
        target: str | None = None,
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
                target_type=target,
                target_id=target_id,
                detail=detail,
                ip=ctx.ip if ctx else None,
                request_id=ctx.request_id if ctx else None,
                result=result,
            )
        )
