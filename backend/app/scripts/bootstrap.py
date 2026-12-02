"""系统初始化脚本：写入权限点、内置角色与初始管理员账号。

设计为**幂等**：可重复执行，已存在的数据会被更新为最新定义，不会重复插入。

用法（在 backend/ 目录下）：
    .venv\\Scripts\\python.exe -m app.scripts.bootstrap
    .venv\\Scripts\\python.exe -m app.scripts.bootstrap --no-admin   # 只初始化权限与角色
"""

from __future__ import annotations

import argparse
import sys

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import SessionLocal, engine
from app.core.logging import setup_logging
from app.core.permissions import PERMISSIONS, ROLES
from app.core.security import hash_password
from app.models.identity import Permission, Role, User, UserStatus
from app.repositories.role_repo import RoleRepository
from app.repositories.user_repo import UserRepository


def bootstrap_permissions(db: Session) -> dict[str, Permission]:
    """写入或更新权限点。"""
    repo = RoleRepository(db)
    result: dict[str, Permission] = {}

    for definition in PERMISSIONS:
        existing = repo.get_permission_by_code(definition.code)
        if existing is None:
            existing = Permission(
                code=definition.code,
                name=definition.name,
                module=definition.module,
                description=definition.description,
            )
            repo.create_permission(existing)
            print(f"  [新增] 权限 {definition.code}")
        else:
            # 名称与说明以代码定义为准，保持同步
            changed = False
            if existing.name != definition.name:
                existing.name = definition.name
                changed = True
            if existing.module != definition.module:
                existing.module = definition.module
                changed = True
            if existing.description != definition.description:
                existing.description = definition.description
                changed = True
            if changed:
                db.add(existing)
                print(f"  [更新] 权限 {definition.code}")
        result[definition.code] = existing

    db.flush()
    return result


def bootstrap_roles(db: Session, permissions: dict[str, Permission]) -> dict[str, Role]:
    """写入或更新内置角色，并同步角色-权限映射。"""
    repo = RoleRepository(db)
    result: dict[str, Role] = {}

    for definition in ROLES:
        role = repo.get_by_code(definition.code)
        if role is None:
            role = Role(
                code=definition.code,
                name=definition.name,
                description=definition.description,
                is_builtin=True,
            )
            repo.create_role(role)
            print(f"  [新增] 角色 {definition.code} - {definition.name}")
        else:
            role.name = definition.name
            role.description = definition.description
            role.is_builtin = True
            db.add(role)

        target_permissions = [permissions[code] for code in definition.permissions if code in permissions]
        current_codes = role.permission_codes
        target_codes = {item.code for item in target_permissions}
        if current_codes != target_codes:
            repo.set_role_permissions(role, target_permissions)
            print(f"  [更新] 角色 {definition.code} 权限：" f"{len(current_codes)} -> {len(target_codes)} 项")
        result[definition.code] = role

    db.flush()
    return result


def bootstrap_admin(db: Session, roles: dict[str, Role]) -> None:
    """创建或修复初始管理员账号。

    管理员同时具备 admin 角色与超级管理员标记：
    - admin 角色保证能通过管理端角色校验；
    - 超级管理员标记保证拥有全部权限点。
    """
    repo = UserRepository(db)
    username = settings.bootstrap_admin_username

    user = repo.get_by_username(username)
    admin_role = roles.get("admin")

    if user is None:
        if admin_role is None:
            raise RuntimeError("未找到 admin 角色，无法创建管理员")
        user = User(
            username=username,
            email=settings.bootstrap_admin_email or None,
            password_hash=hash_password(settings.bootstrap_admin_password),
            real_name="系统管理员",
            status=UserStatus.ACTIVE,
            is_superuser=True,
        )
        user.roles = [admin_role]
        repo.create(user)
        repo.add_password_history(user.id, user.password_hash)
        print(f"  [新增] 管理员账号 {username}（密码取自 BOOTSTRAP_ADMIN_PASSWORD）")
        return

    # 已存在则只补齐权限相关属性，不覆盖密码（避免把线上密码改回默认值）
    changed = False
    if not user.is_superuser:
        user.is_superuser = True
        changed = True
    if admin_role is not None and "admin" not in user.role_codes:
        user.roles = [*user.roles, admin_role]
        changed = True
    if user.status != UserStatus.ACTIVE:
        user.status = UserStatus.ACTIVE
        changed = True
    if changed:
        db.add(user)
        print(f"  [更新] 管理员账号 {username} 的权限属性已修复")
    else:
        print(f"  [跳过] 管理员账号 {username} 已存在且配置正确（不修改密码）")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="初始化权限、角色与管理员账号")
    parser.add_argument("--no-admin", action="store_true", help="只初始化权限与角色")
    args = parser.parse_args(argv)

    setup_logging()
    print(f"连接数据库：{settings.database_url_safe}")

    with SessionLocal() as db:
        # 生产环境禁止使用默认弱口令创建管理员
        if not args.no_admin and settings.is_production:
            weak = ("Admin@12345", "CHANGE_ME", "")
            if settings.bootstrap_admin_password in weak:
                print("错误：生产环境必须修改 BOOTSTRAP_ADMIN_PASSWORD 后才能初始化管理员")
                return 2

        if not args.no_admin:
            existing_admin = db.execute(
                select(User).where(User.username == settings.bootstrap_admin_username)
            ).scalar_one_or_none()
            if existing_admin is None and settings.bootstrap_admin_password in ("", "Admin@12345"):
                print("警告：正在使用默认管理员密码，请在首次登录后立即修改")

        print("1. 初始化权限点")
        permissions = bootstrap_permissions(db)
        print(f"   共 {len(permissions)} 项权限")

        print("2. 初始化内置角色")
        roles = bootstrap_roles(db, permissions)
        print(f"   共 {len(roles)} 个角色")

        if not args.no_admin:
            print("3. 初始化管理员账号")
            bootstrap_admin(db, roles)
        else:
            print("3. 跳过管理员账号初始化（--no-admin）")

        db.commit()

    engine.dispose()
    print("初始化完成。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
