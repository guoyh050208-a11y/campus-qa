"""问答执行轨迹：只记录实际执行产生的公开事件，不记录提示词或思维链。"""

from __future__ import annotations

import re
import threading
from collections.abc import Callable
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

from sqlalchemy import select

from app.core.config import settings
from app.core.database import SessionLocal
from app.core.logging import get_logger, log_extra
from app.models.qa import QaRecord, QaTraceEvent
from app.services.privacy_filter import sanitize_query

logger = get_logger(__name__)

TRACE_STATUSES = {"started", "succeeded", "skipped", "failed", "degraded"}
_SECRET_PATTERN = re.compile(r"(?i)(?:bearer\s+\S+|sk-[A-Za-z0-9_-]{12,})")
jev_observer: ContextVar[Callable[[dict[str, Any]], None] | None] = ContextVar(
    "qa_trace_jev_observer", default=None
)


def public_summary(value: object, *, limit: int = 160) -> str:
    """对面向前端的短摘要做脱敏；绝不输出原始提示词或凭据。"""
    text = " ".join(str(value or "").split())
    for secret in (settings.llm_api_key, settings.jev_api_key, settings.secret_key):
        if secret and secret not in {"CHANGE_ME_TO_A_RANDOM_SECRET"}:
            text = text.replace(secret, "[已隐藏]")
    text = _SECRET_PATTERN.sub("[已隐藏]", text)
    return sanitize_query(text).envelope.sanitized_query[:limit]


def public_source_url(value: object) -> str:
    """只公开来源地址，不公开 URL 中可能携带凭据的账号、查询参数与片段。"""
    try:
        parsed = urlsplit(str(value or ""))
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            return ""
        return public_summary(urlunsplit((parsed.scheme, parsed.hostname, parsed.path, "", "")), limit=240)
    except ValueError:
        return ""


class TraceJournal:
    """单次问答的线程安全事件序号与发送钩子。"""

    def __init__(
        self,
        *,
        run_id: str | None = None,
        qa_record_id: int | None = None,
        on_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.run_id = run_id or str(uuid4())
        self.qa_record_id = qa_record_id
        self.on_event = on_event
        self.events: list[dict[str, Any]] = []
        self._lock = threading.Lock()

    def emit(
        self,
        node_type: str,
        status: str,
        *,
        elapsed_ms: int = 0,
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if status not in TRACE_STATUSES:
            raise ValueError(f"未知轨迹状态：{status}")
        with self._lock:
            event = {
                "run_id": self.run_id,
                "sequence": len(self.events) + 1,
                "node_type": node_type,
                "status": status,
                "timestamp": datetime.now(UTC).isoformat(),
                "elapsed_ms": max(0, int(elapsed_ms)),
                "details": details or {},
            }
            self.events.append(event)
            # 与序号分配同锁，确保多节点并发时持久化和 SSE 顺序一致。
            if self.on_event is not None:
                self.on_event(event)
            return event


def persist_event(qa_record_id: int, event: dict[str, Any]) -> None:
    """每条事件独立提交；流式连接断开后仍可按 run_id 回放。"""
    with SessionLocal() as db:
        db.add(
            QaTraceEvent(
                qa_record_id=qa_record_id,
                run_id=event["run_id"],
                sequence=event["sequence"],
                node_type=event["node_type"],
                status=event["status"],
                occurred_at=datetime.fromisoformat(event["timestamp"]).replace(tzinfo=None),
                elapsed_ms=event["elapsed_ms"],
                details=event["details"],
            )
        )
        db.commit()


def trace_for_user(run_id: str, user_id: int) -> list[dict[str, Any]] | None:
    """仅轨迹所属用户可回放；不存在或越权统一返回 None。"""
    with SessionLocal() as db:
        record = db.execute(
            select(QaRecord.id).where(QaRecord.run_id == run_id, QaRecord.user_id == user_id)
        ).scalar_one_or_none()
        if record is None:
            return None
        events = db.execute(
            select(QaTraceEvent)
            .where(QaTraceEvent.qa_record_id == record, QaTraceEvent.run_id == run_id)
            .order_by(QaTraceEvent.sequence)
        ).scalars()
        return [
            {
                "run_id": item.run_id,
                "sequence": item.sequence,
                "node_type": item.node_type,
                "status": item.status,
                "timestamp": item.occurred_at.replace(tzinfo=UTC).isoformat(),
                "elapsed_ms": item.elapsed_ms,
                "details": item.details,
            }
            for item in events
        ]


def persist_without_interrupt(qa_record_id: int, event: dict[str, Any]) -> None:
    """轨迹存储故障不改变原问答执行路径；记录可定位的服务端告警。"""
    try:
        persist_event(qa_record_id, event)
    except Exception as exc:
        logger.error(
            "问答轨迹事件未能持久化",
            extra=log_extra(run_id=event["run_id"], sequence=event["sequence"], error=type(exc).__name__),
            exc_info=True,
        )
