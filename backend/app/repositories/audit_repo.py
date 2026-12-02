"""审计日志数据访问层。

审计日志只追加、不修改、不删除（除管理员按保留策略清理），因此不提供 update/delete。
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.qa import AuditLog
from app.repositories.pagination import PageParams, PageResult, paginate


class AuditRepository:
    """审计日志仓储。"""

    def __init__(self, db: Session) -> None:
        self.db = db

    def create(self, log: AuditLog) -> AuditLog:
        """写入一条审计日志。调用方负责 commit，保证与业务操作同一事务。"""
        self.db.add(log)
        self.db.flush()
        return log

    def list_logs(
        self,
        params: PageParams,
        *,
        actor_id: int | None = None,
        action: str | None = None,
        target_type: str | None = None,
    ) -> PageResult[AuditLog]:
        stmt = select(AuditLog)
        if actor_id is not None:
            stmt = stmt.where(AuditLog.actor_id == actor_id)
        if action:
            stmt = stmt.where(AuditLog.action == action)
        if target_type:
            stmt = stmt.where(AuditLog.target_type == target_type)
        stmt = stmt.order_by(AuditLog.id.desc())
        return paginate(self.db, stmt, params)
