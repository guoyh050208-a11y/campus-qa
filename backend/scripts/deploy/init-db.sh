#!/usr/bin/env sh
# =============================================================================
# 数据库初始化：迁移 + 权限/角色初始化 + 初始管理员
#
# 用法（在仓库根目录，Windows 用 scripts/deploy_init.ps1 封装）：
#   docker compose -f deploy/docker-compose.prod.yml --env-file deploy/.env.prod \
#     exec -T api sh /app/scripts/deploy/init-db.sh
#
# 幂等性（阶段 8 要求）：
#   - `alembic upgrade head` 可重复执行，已到最新版本时为空操作；
#   - 权限/角色初始化按 code 覆盖更新，不会重复插入；
#   - 管理员账号已存在时**只补齐权限属性，绝不覆盖密码**。
# =============================================================================
set -eu

log() { echo "[init-db] $*"; }

log "1/3 数据库迁移（alembic upgrade head）"
alembic upgrade head
log "    当前版本：$(alembic current 2>/dev/null | tail -1)"

log "2/3 初始化权限点与内置角色，并创建初始管理员"
# 生产环境下若 BOOTSTRAP_ADMIN_PASSWORD 仍是默认弱口令，脚本会以退出码 2 拒绝执行
python -m app.scripts.bootstrap

log "3/3 校验：库内表数量与管理员账号"
python - <<'PY'
from sqlalchemy import func, select

from app.core.config import settings
from app.core.database import SessionLocal
from app.models.identity import Role, User

with SessionLocal() as db:
    users = db.scalar(select(func.count()).select_from(User))
    roles = db.scalar(select(func.count()).select_from(Role))
    admin = db.scalar(select(User).where(User.username == settings.bootstrap_admin_username))
    print(f"    用户数={users} 角色数={roles} 管理员={settings.bootstrap_admin_username} 存在={admin is not None}")
    if admin is None:
        raise SystemExit("错误：管理员账号未创建")
print("[init-db] 完成")
PY
