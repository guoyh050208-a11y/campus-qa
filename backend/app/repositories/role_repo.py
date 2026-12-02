"""角色与权限数据访问层。"""

from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.models.identity import Permission, Role


class RoleRepository:
    """角色仓储。"""

    def __init__(self, db: Session) -> None:
        self.db = db

    def get_by_id(self, role_id: int) -> Role | None:
        return self.db.get(Role, role_id)

    def get_by_code(self, code: str) -> Role | None:
        stmt = select(Role).where(Role.code == code)
        return self.db.execute(stmt).scalar_one_or_none()

    def get_by_codes(self, codes: Sequence[str]) -> list[Role]:
        """按编码批量查询角色，用于注册/授权时校验。"""
        if not codes:
            return []
        stmt = select(Role).where(Role.code.in_(list(codes)))
        return list(self.db.execute(stmt).scalars().all())

    def list_all(self) -> list[Role]:
        stmt = select(Role).options(selectinload(Role.permissions)).order_by(Role.id.asc())
        return list(self.db.execute(stmt).scalars().all())

    def list_permissions(self) -> list[Permission]:
        stmt = select(Permission).order_by(Permission.module.asc(), Permission.id.asc())
        return list(self.db.execute(stmt).scalars().all())

    def get_permission_by_code(self, code: str) -> Permission | None:
        stmt = select(Permission).where(Permission.code == code)
        return self.db.execute(stmt).scalar_one_or_none()

    def create_role(self, role: Role) -> Role:
        self.db.add(role)
        self.db.flush()
        return role

    def create_permission(self, permission: Permission) -> Permission:
        self.db.add(permission)
        self.db.flush()
        return permission

    def set_role_permissions(self, role: Role, permissions: Sequence[Permission]) -> Role:
        role.permissions = list(permissions)
        self.db.add(role)
        self.db.flush()
        return role
