"""管理端控制台查询：问答记录、用户反馈、审计日志与运行统计。

分层约定：本模块只写 SQL 与聚合，不做业务判断，也不组装 HTTP 响应。

统计口径全部来自**真实数据表**（qa_records / feedbacks / audit_logs /
retrieval_logs / documents），不使用任何示例数字或估算值。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import Select, case, func, or_, select
from sqlalchemy.orm import Session

from app.models.document import Document, DocumentChunk
from app.models.identity import User
from app.models.qa import (
    AnswerStatus,
    AuditLog,
    Conversation,
    Feedback,
    FeedbackRating,
    QaRecord,
    QaRetrievalRef,
    RetrievalLog,
)
from app.repositories.pagination import PageParams, PageResult, paginate


def _date_range(stmt: Select, column, date_from: datetime | None, date_to: datetime | None) -> Select:
    """按时间区间过滤（含边界）。"""
    if date_from is not None:
        stmt = stmt.where(column >= date_from)
    if date_to is not None:
        stmt = stmt.where(column <= date_to)
    return stmt


class QaRecordRepository:
    """问答记录查询。"""

    def __init__(self, db: Session) -> None:
        self.db = db

    def list_records(
        self,
        params: PageParams,
        *,
        keyword: str | None = None,
        category: str | None = None,
        risk_level: str | None = None,
        answer_status: str | None = None,
        evidence_status: str | None = None,
        user_id: int | None = None,
        is_cross_domain: bool | None = None,
        has_feedback: bool | None = None,
        date_from: datetime | None = None,
        date_to: datetime | None = None,
    ) -> PageResult[QaRecord]:
        stmt: Select = select(QaRecord).order_by(QaRecord.id.desc())
        if keyword:
            like = f"%{keyword.strip()}%"
            stmt = stmt.where(or_(QaRecord.question.like(like), QaRecord.normalized_question.like(like)))
        if category:
            stmt = stmt.where(QaRecord.category == category)
        if risk_level:
            stmt = stmt.where(QaRecord.risk_level == risk_level)
        if answer_status:
            stmt = stmt.where(QaRecord.answer_status == answer_status)
        if evidence_status:
            stmt = stmt.where(QaRecord.evidence_status == evidence_status)
        if user_id is not None:
            stmt = stmt.where(QaRecord.user_id == user_id)
        if is_cross_domain is not None:
            stmt = stmt.where(QaRecord.is_cross_domain.is_(is_cross_domain))
        if has_feedback is not None:
            exists = select(Feedback.id).where(Feedback.qa_record_id == QaRecord.id).exists()
            stmt = stmt.where(exists if has_feedback else ~exists)
        stmt = _date_range(stmt, QaRecord.created_at, date_from, date_to)
        return paginate(self.db, stmt, params)

    def get_record(self, record_id: int) -> QaRecord | None:
        return self.db.get(QaRecord, record_id)

    def list_refs(self, record_id: int) -> list[QaRetrievalRef]:
        stmt = (
            select(QaRetrievalRef)
            .where(QaRetrievalRef.qa_record_id == record_id)
            .order_by(QaRetrievalRef.rank.asc())
        )
        return list(self.db.execute(stmt).scalars().all())

    def list_feedbacks(self, record_id: int) -> list[Feedback]:
        stmt = select(Feedback).where(Feedback.qa_record_id == record_id).order_by(Feedback.id.desc())
        return list(self.db.execute(stmt).scalars().all())

    def list_retrieval_logs(self, record_id: int) -> list[RetrievalLog]:
        stmt = (
            select(RetrievalLog).where(RetrievalLog.qa_record_id == record_id).order_by(RetrievalLog.id.asc())
        )
        return list(self.db.execute(stmt).scalars().all())

    def usernames(self, user_ids: list[int]) -> dict[int, str]:
        """批量取用户名，避免逐条查询。"""
        ids = [item for item in user_ids if item]
        if not ids:
            return {}
        stmt = select(User.id, User.username, User.real_name).where(User.id.in_(ids))
        return {int(row.id): (row.real_name or row.username) for row in self.db.execute(stmt).all()}


class FeedbackRepository:
    """用户反馈查询。"""

    def __init__(self, db: Session) -> None:
        self.db = db

    def list_feedbacks(
        self,
        params: PageParams,
        *,
        rating: str | None = None,
        handled: bool | None = None,
        reason_code: str | None = None,
        keyword: str | None = None,
        date_from: datetime | None = None,
        date_to: datetime | None = None,
    ) -> PageResult[Feedback]:
        stmt: Select = select(Feedback).order_by(Feedback.id.desc())
        if rating:
            stmt = stmt.where(Feedback.rating == rating)
        if handled is not None:
            stmt = stmt.where(Feedback.handled.is_(handled))
        if reason_code:
            stmt = stmt.where(Feedback.reason_code == reason_code)
        if keyword:
            stmt = stmt.where(Feedback.comment.like(f"%{keyword.strip()}%"))
        stmt = _date_range(stmt, Feedback.created_at, date_from, date_to)
        return paginate(self.db, stmt, params)

    def get(self, feedback_id: int) -> Feedback | None:
        return self.db.get(Feedback, feedback_id)

    def questions_for(self, record_ids: list[int]) -> dict[int, str]:
        ids = [item for item in record_ids if item]
        if not ids:
            return {}
        stmt = select(QaRecord.id, QaRecord.question, QaRecord.category).where(QaRecord.id.in_(ids))
        return {int(row.id): row.question for row in self.db.execute(stmt).all()}

    def categories_for(self, record_ids: list[int]) -> dict[int, str]:
        ids = [item for item in record_ids if item]
        if not ids:
            return {}
        stmt = select(QaRecord.id, QaRecord.category).where(QaRecord.id.in_(ids))
        return {int(row.id): (row.category or "") for row in self.db.execute(stmt).all()}


class AuditRepository:
    """审计日志查询。"""

    def __init__(self, db: Session) -> None:
        self.db = db

    def list_logs(
        self,
        params: PageParams,
        *,
        action: str | None = None,
        actor: str | None = None,
        result: str | None = None,
        keyword: str | None = None,
        date_from: datetime | None = None,
        date_to: datetime | None = None,
    ) -> PageResult[AuditLog]:
        stmt: Select = select(AuditLog).order_by(AuditLog.id.desc())
        if action:
            stmt = stmt.where(AuditLog.action == action)
        if actor:
            stmt = stmt.where(AuditLog.actor_username.like(f"%{actor.strip()}%"))
        if result:
            stmt = stmt.where(AuditLog.result == result)
        if keyword:
            like = f"%{keyword.strip()}%"
            stmt = stmt.where(
                or_(AuditLog.action.like(like), AuditLog.target_id.like(like), AuditLog.ip.like(like))
            )
        stmt = _date_range(stmt, AuditLog.created_at, date_from, date_to)
        return paginate(self.db, stmt, params)

    def actions(self) -> list[str]:
        stmt = select(AuditLog.action).distinct().order_by(AuditLog.action.asc())
        return [str(item) for item in self.db.execute(stmt).scalars().all()]


class StatsRepository:
    """运行统计（全部来自真实表）。"""

    def __init__(self, db: Session) -> None:
        self.db = db

    # ---------------- 知识库 ----------------

    def knowledge(self) -> dict:
        total = int(self.db.query(func.count(Document.id)).scalar() or 0)
        effective = int(
            self.db.query(func.count(Document.id)).filter(Document.effective_status == "effective").scalar()
            or 0
        )
        indexed = int(
            self.db.query(func.count(Document.id)).filter(Document.index_status == "indexed").scalar() or 0
        )
        failed = int(
            self.db.query(func.count(Document.id)).filter(Document.index_status == "failed").scalar() or 0
        )
        chunks = int(self.db.query(func.count(DocumentChunk.id)).scalar() or 0)
        return {
            "documents": total,
            "effective_documents": effective,
            "indexed_documents": indexed,
            "failed_documents": failed,
            "chunks": chunks,
        }

    # ---------------- 问答 ----------------

    def qa_overview(self) -> dict:
        now = datetime.now(UTC).replace(tzinfo=None)
        day_ago = now - timedelta(days=1)
        week_ago = now - timedelta(days=7)

        def _count(*conditions) -> int:  # type: ignore[no-untyped-def]
            stmt = self.db.query(func.count(QaRecord.id))
            for condition in conditions:
                stmt = stmt.filter(condition)
            return int(stmt.scalar() or 0)

        total = _count()
        answered = _count(QaRecord.answer_status == AnswerStatus.ANSWERED)
        refused = _count(QaRecord.answer_status == AnswerStatus.REFUSED)
        failed = _count(QaRecord.answer_status == AnswerStatus.FAILED)

        aggregates = self.db.query(
            func.avg(QaRecord.total_ms),
            func.avg(QaRecord.retrieval_ms),
            func.avg(QaRecord.generation_ms),
            func.avg(QaRecord.verify_ms),
            func.sum(QaRecord.llm_calls),
            func.max(QaRecord.total_ms),
        ).one()
        avg_total, avg_retrieval, avg_generation, avg_verify, llm_calls, max_total = aggregates

        return {
            "total": total,
            "answered": answered,
            "refused": refused,
            "failed": failed,
            "last_24h": _count(QaRecord.created_at >= day_ago),
            "last_7d": _count(QaRecord.created_at >= week_ago),
            "cross_domain": _count(QaRecord.is_cross_domain.is_(True)),
            "avg_total_ms": round(float(avg_total or 0), 1),
            "avg_retrieval_ms": round(float(avg_retrieval or 0), 1),
            "avg_generation_ms": round(float(avg_generation or 0), 1),
            "avg_verify_ms": round(float(avg_verify or 0), 1),
            "max_total_ms": int(max_total or 0),
            "llm_calls": int(llm_calls or 0),
            "p95_total_ms": self._percentile_total_ms(0.95),
        }

    def _percentile_total_ms(self, ratio: float) -> int:
        """总耗时百分位（用 LIMIT/OFFSET 取，避免全量加载）。"""
        total = int(self.db.query(func.count(QaRecord.id)).scalar() or 0)
        if total == 0:
            return 0
        offset = max(0, min(total - 1, int(total * ratio) - 1))
        value = (
            self.db.query(QaRecord.total_ms)
            .order_by(QaRecord.total_ms.asc())
            .offset(offset)
            .limit(1)
            .scalar()
        )
        return int(value or 0)

    def answer_status_distribution(self) -> list[dict]:
        stmt = (
            self.db.query(QaRecord.answer_status, func.count(QaRecord.id))
            .group_by(QaRecord.answer_status)
            .order_by(func.count(QaRecord.id).desc())
        )
        return [{"code": str(code or ""), "count": int(count)} for code, count in stmt.all()]

    def evidence_distribution(self) -> list[dict]:
        stmt = (
            self.db.query(QaRecord.evidence_status, func.count(QaRecord.id))
            .group_by(QaRecord.evidence_status)
            .order_by(func.count(QaRecord.id).desc())
        )
        return [{"code": str(code or "unknown"), "count": int(count)} for code, count in stmt.all()]

    def category_distribution(self) -> list[dict]:
        stmt = (
            self.db.query(QaRecord.category, func.count(QaRecord.id))
            .group_by(QaRecord.category)
            .order_by(func.count(QaRecord.id).desc())
        )
        return [{"code": str(code or "unknown"), "count": int(count)} for code, count in stmt.all()]

    def risk_distribution(self) -> list[dict]:
        stmt = (
            self.db.query(QaRecord.risk_level, func.count(QaRecord.id))
            .group_by(QaRecord.risk_level)
            .order_by(func.count(QaRecord.id).desc())
        )
        return [{"code": str(code or "low"), "count": int(count)} for code, count in stmt.all()]

    def agent_usage(self) -> list[dict]:
        """智能体使用情况：从 route_agents（JSON 数组）展开统计。

        MySQL 的 JSON 展开写法在不同版本上差异较大，这里用 Python 侧聚合，
        数据量受 LIMIT 控制，避免引入数据库方言依赖。
        """
        rows = (
            self.db.query(QaRecord.route_agents, QaRecord.total_ms, QaRecord.agent_steps)
            .filter(QaRecord.route_agents.isnot(None))
            .order_by(QaRecord.id.desc())
            .limit(5000)
            .all()
        )
        bucket: dict[str, dict] = {}
        for agents, total_ms, steps in rows:
            for agent in agents or []:
                item = bucket.setdefault(
                    str(agent), {"agent": str(agent), "runs": 0, "total_ms": 0, "steps": 0}
                )
                item["runs"] += 1
                item["total_ms"] += int(total_ms or 0)
                item["steps"] += int(steps or 0)
        result = [
            {
                "agent": item["agent"],
                "runs": item["runs"],
                "avg_total_ms": round(item["total_ms"] / item["runs"], 1) if item["runs"] else 0,
                "avg_steps": round(item["steps"] / item["runs"], 2) if item["runs"] else 0,
            }
            for item in bucket.values()
        ]
        return sorted(result, key=lambda item: item["runs"], reverse=True)

    def route_source_distribution(self) -> list[dict]:
        """路由来源分布：从 route_decision JSON 的 source 字段统计。"""
        rows = (
            self.db.query(QaRecord.route_decision)
            .filter(QaRecord.route_decision.isnot(None))
            .order_by(QaRecord.id.desc())
            .limit(5000)
            .all()
        )
        bucket: dict[str, int] = {}
        for (decision,) in rows:
            source = str((decision or {}).get("source") or "unknown")
            bucket[source] = bucket.get(source, 0) + 1
        return [
            {"code": key, "count": value}
            for key, value in sorted(bucket.items(), key=lambda item: item[1], reverse=True)
        ]

    def verification(self) -> dict:
        passed = int(
            self.db.query(func.count(QaRecord.id)).filter(QaRecord.verify_passed.is_(True)).scalar() or 0
        )
        failed = int(
            self.db.query(func.count(QaRecord.id)).filter(QaRecord.verify_passed.is_(False)).scalar() or 0
        )
        unchecked = int(
            self.db.query(func.count(QaRecord.id)).filter(QaRecord.verify_passed.is_(None)).scalar() or 0
        )
        return {"passed": passed, "failed": failed, "unchecked": unchecked}

    # ---------------- 反馈 ----------------

    def feedback_overview(self) -> dict:
        def _count(*conditions) -> int:  # type: ignore[no-untyped-def]
            stmt = self.db.query(func.count(Feedback.id))
            for condition in conditions:
                stmt = stmt.filter(condition)
            return int(stmt.scalar() or 0)

        total = _count()
        like = _count(Feedback.rating == FeedbackRating.LIKE)
        dislike = _count(Feedback.rating == FeedbackRating.DISLIKE)
        handled = _count(Feedback.handled.is_(True))
        reason_stmt = (
            self.db.query(Feedback.reason_code, func.count(Feedback.id))
            .filter(Feedback.reason_code.isnot(None))
            .group_by(Feedback.reason_code)
            .order_by(func.count(Feedback.id).desc())
        )
        return {
            "total": total,
            "like": like,
            "dislike": dislike,
            "handled": handled,
            "unhandled": total - handled,
            "satisfaction_rate": round(like / total, 4) if total else 0.0,
            "by_reason": [{"code": str(code), "count": int(count)} for code, count in reason_stmt.all()],
        }

    # ---------------- 检索 ----------------

    def retrieval_overview(self) -> dict:
        aggregates = self.db.query(
            func.count(RetrievalLog.id),
            func.avg(RetrievalLog.dense_top_k),
            func.avg(RetrievalLog.sparse_top_k),
            func.avg(RetrievalLog.fused_count),
            func.avg(RetrievalLog.final_count),
            func.avg(RetrievalLog.elapsed_ms),
            func.max(RetrievalLog.elapsed_ms),
        ).one()
        count, dense, sparse, fused, final, elapsed, max_elapsed = aggregates
        rerank = int(
            self.db.query(func.count(RetrievalLog.id)).filter(RetrievalLog.rerank_used.is_(True)).scalar()
            or 0
        )
        by_agent_stmt = (
            self.db.query(RetrievalLog.agent_name, func.count(RetrievalLog.id))
            .group_by(RetrievalLog.agent_name)
            .order_by(func.count(RetrievalLog.id).desc())
        )
        return {
            "queries": int(count or 0),
            "avg_dense_top_k": round(float(dense or 0), 1),
            "avg_sparse_top_k": round(float(sparse or 0), 1),
            "avg_fused_count": round(float(fused or 0), 1),
            "avg_final_count": round(float(final or 0), 1),
            "avg_elapsed_ms": round(float(elapsed or 0), 1),
            "max_elapsed_ms": int(max_elapsed or 0),
            "rerank_used": rerank,
            "by_agent": [
                {"agent": str(agent or "unknown"), "count": int(value)}
                for agent, value in by_agent_stmt.all()
            ],
        }

    # ---------------- 会话 ----------------

    def conversation_overview(self) -> dict:
        total = int(self.db.query(func.count(Conversation.id)).scalar() or 0)
        deleted = int(
            self.db.query(func.count(Conversation.id)).filter(Conversation.is_deleted.is_(True)).scalar() or 0
        )
        return {"total": total, "active": total - deleted, "deleted": deleted}

    # ---------------- 目录（分类 / 部门） ----------------

    def catalog(self) -> dict:
        """分类与部门的真实分布，供「分类与部门管理」页面展示。

        分类以**系统预设的完整清单**为基准（没有文档的分类显示 0），
        这样管理员能看到全部可用分类，而不是只看到「碰巧有文档」的那几个；
        数据里若出现预设之外的分类取值，也会一并列出（不隐藏异常数据）。
        """
        from app.services.document_service import CATEGORY_CHOICES

        status_case = case(
            (Document.effective_status == "effective", "effective"),
            else_="inactive",
        )
        category_stmt = (
            self.db.query(Document.category, func.count(Document.id), status_case)
            .group_by(Document.category, status_case)
            .order_by(func.count(Document.id).desc())
        )
        categories: dict[str, dict] = {
            code: {"code": code, "total": 0, "active": 0, "inactive": 0} for code in CATEGORY_CHOICES
        }
        for code, count, status in category_stmt.all():
            key = str(code or "unknown")
            item = categories.setdefault(key, {"code": key, "total": 0, "active": 0, "inactive": 0})
            item["total"] += int(count)
            item["active" if status == "effective" else "inactive"] += int(count)

        department_stmt = (
            self.db.query(Document.department, func.count(Document.id), status_case)
            .group_by(Document.department, status_case)
            .order_by(func.count(Document.id).desc())
        )
        departments: dict[str, dict] = {}
        for name, count, status in department_stmt.all():
            key = str(name or "未标注")
            item = departments.setdefault(key, {"name": key, "total": 0, "active": 0, "inactive": 0})
            item["total"] += int(count)
            item["active" if status == "effective" else "inactive"] += int(count)

        effective_stmt = (
            self.db.query(Document.effective_status, func.count(Document.id))
            .group_by(Document.effective_status)
            .order_by(func.count(Document.id).desc())
        )
        index_stmt = (
            self.db.query(Document.index_status, func.count(Document.id))
            .group_by(Document.index_status)
            .order_by(func.count(Document.id).desc())
        )
        return {
            "categories": sorted(categories.values(), key=lambda item: item["total"], reverse=True),
            "departments": sorted(departments.values(), key=lambda item: item["total"], reverse=True),
            "effective_statuses": [
                {"code": str(code or ""), "count": int(count)} for code, count in effective_stmt.all()
            ],
            "index_statuses": [
                {"code": str(code or ""), "count": int(count)} for code, count in index_stmt.all()
            ],
        }

    def recent_questions(self, limit: int = 8) -> list[dict]:
        """最近提问摘要，供管理端首页展示真实活动。"""
        rows = (
            self.db.query(
                QaRecord.id, QaRecord.question, QaRecord.category, QaRecord.answer_status, QaRecord.created_at
            )
            .order_by(QaRecord.id.desc())
            .limit(limit)
            .all()
        )
        return [
            {
                "id": int(row.id),
                "question": row.question,
                "category": row.category or "",
                "answer_status": row.answer_status,
                "created_at": row.created_at.isoformat() if row.created_at else None,
            }
            for row in rows
        ]


__all__ = [
    "AuditRepository",
    "FeedbackRepository",
    "QaRecordRepository",
    "StatsRepository",
]
