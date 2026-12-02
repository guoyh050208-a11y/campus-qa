#!/bin/sh
# =============================================================================
# 容器启动入口：等待依赖就绪 → 执行数据库迁移 → 启动应用
#
# 为什么迁移放在入口脚本而不是单独的初始化容器：
#   生产环境多个 worker 共享同一镜像，迁移必须在**应用开始服务之前**完成且只执行一次。
#   入口脚本用 alembic 自身的版本表 + MySQL GET_LOCK 保证多副本同时启动也安全。
#   迁移失败时脚本以非 0 退出，容器进入 restart 循环——`docker compose ps` 能直接看出
#   「进程起来了但迁移没成功」，而不是带病对外提供服务。
#
# 环境变量：
#   SKIP_MIGRATIONS=1    跳过迁移（仅排障用，默认不设置）
#   WAIT_TIMEOUT_SECONDS 等待依赖的最长秒数（默认 180）
# =============================================================================
set -eu

WAIT_TIMEOUT="${WAIT_TIMEOUT_SECONDS:-180}"
SKIP_MIGRATIONS="${SKIP_MIGRATIONS:-0}"

MYSQL_HOST="${MYSQL_HOST:-mysql}"
MYSQL_PORT="${MYSQL_PORT:-3306}"
REDIS_HOST="${REDIS_HOST:-redis}"
REDIS_PORT="${REDIS_PORT:-6379}"

log() { echo "[entrypoint] $*"; }

wait_tcp() {
  host="$1"; port="$2"; name="$3"; waited=0
  log "等待 ${name} (${host}:${port}) ..."
  while ! python -c "
import socket, sys
s = socket.socket()
s.settimeout(2)
try:
    s.connect(('${host}', ${port}))
except OSError:
    sys.exit(1)
finally:
    s.close()
" 2>/dev/null; do
    waited=$((waited + 2))
    if [ "${waited}" -ge "${WAIT_TIMEOUT}" ]; then
      log "错误：等待 ${name} 超过 ${WAIT_TIMEOUT}s，退出"
      exit 1
    fi
    sleep 2
  done
  log "${name} 已可连接（等待 ${waited}s）"
}

# MySQL 与 Redis 是应用启动的硬依赖；Milvus 的就绪由 /health 判定，
# 这里不阻塞启动，避免 Milvus 慢启动把 API 容器卡死。
wait_tcp "${MYSQL_HOST}" "${MYSQL_PORT}" "MySQL"
wait_tcp "${REDIS_HOST}" "${REDIS_PORT}" "Redis"

if [ "${SKIP_MIGRATIONS}" = "1" ]; then
  log "SKIP_MIGRATIONS=1，跳过数据库迁移"
else
  log "执行数据库迁移：alembic upgrade head"
  if ! alembic upgrade head; then
    log "错误：数据库迁移失败，容器退出（不会带病提供服务）"
    exit 1
  fi
  log "迁移完成"
fi

# 确保运行时目录存在（卷挂载后可能是空目录）
python -c "
from app.core.config import settings
settings.ensure_directories()
print('[entrypoint] 运行时目录已就绪:', settings.upload_path, settings.log_path)
"

log "启动应用：$*"
exec "$@"
