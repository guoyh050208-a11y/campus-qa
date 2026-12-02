"""对话与问答记录的数据访问层。"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import Select, desc, func, select, update
from sqlalchemy.orm import Session

from app.models.qa import Conversation, Feedback, Message, QaRecord, QaRetrievalRef, RetrievalLog
from app.repositories.pagination import PageParams, PageResult, paginate


class ConversationRepository:
    """对话会话仓储。"""

    def __init__(self, db: Session) -> None:
        self.db = db

    def get_by_id(self, conversation_id: int, *, user_id: int | None = None) -> Conversation | None:
        stmt = select(Conversation).where(
            Conversation.id == conversation_id, Conversation.is_deleted.is_(False)
        )
        if user_id is not None:
            stmt = stmt.where(Conversation.user_id == user_id)
        return self.db.execute(stmt).scalar_one_or_none()

    def list_by_user(
        self,
        user_id: int,
        params: PageParams,
        *,
        keyword: str | None = None,
    ) -> PageResult[Conversation]:
        stmt: Select = select(Conversation).where(
            Conversation.user_id == user_id, Conversation.is_deleted.is_(False)
        )
        if keyword:
            stmt = stmt.where(Conversation.title.like(f"%{keyword.strip()}%"))
        stmt = stmt.order_by(desc(Conversation.updated_at), desc(Conversation.id))
        return paginate(self.db, stmt, params)

    def create(self, conversation: Conversation) -> Conversation:
        self.db.add(conversation)
        self.db.flush()
        return conversation

    def rename(self, conversation: Conversation, title: str) -> Conversation:
        conversation.title = title[:128]
        self.db.add(conversation)
        self.db.flush()
        return conversation

    def soft_delete(self, conversation: Conversation) -> None:
        """软删除：保留问答记录以便审计与评测，界面不再展示。"""
        conversation.is_deleted = True
        self.db.add(conversation)
        self.db.flush()

    def touch(self, conversation: Conversation, *, message_delta: int = 2) -> Conversation:
        """更新会话的最近消息时间与消息计数。"""
        conversation.message_count = int(conversation.message_count or 0) + message_delta
        conversation.last_message_at = datetime.now()
        self.db.add(conversation)
        self.db.flush()
        return conversation

    def count_by_user(self, user_id: int) -> int:
        stmt = select(func.count(Conversation.id)).where(
            Conversation.user_id == user_id, Conversation.is_deleted.is_(False)
        )
        return int(self.db.execute(stmt).scalar_one())


class MessageRepository:
    """消息仓储。"""

    def __init__(self, db: Session) -> None:
        self.db = db

    def create(self, message: Message) -> Message:
        self.db.add(message)
        self.db.flush()
        return message

    def list_by_conversation(self, conversation_id: int, *, limit: int = 200) -> list[Message]:
        stmt = (
            select(Message)
            .where(Message.conversation_id == conversation_id)
            .order_by(Message.id.asc())
            .limit(limit)
        )
        return list(self.db.execute(stmt).scalars().all())

    def recent_pairs(self, conversation_id: int, *, turns: int = 3) -> list[tuple[str, str]]:
        """取最近若干轮的 (role, content)，用于多轮对话上下文。"""
        stmt = (
            select(Message.role, Message.content)
            .where(Message.conversation_id == conversation_id)
            .order_by(Message.id.desc())
            .limit(turns * 2)
        )
        rows = list(self.db.execute(stmt).all())
        return [(str(role), str(content)) for role, content in reversed(rows)]

    def count_by_conversation(self, conversation_id: int) -> int:
        stmt = select(func.count(Message.id)).where(Message.conversation_id == conversation_id)
        return int(self.db.execute(stmt).scalar_one())


class QaRecordRepository:
    """问答记录仓储。"""

    def __init__(self, db: Session) -> None:
        self.db = db

    def create(self, record: QaRecord) -> QaRecord:
        self.db.add(record)
        self.db.flush()
        return record

    def update(self, record: QaRecord, values: dict) -> QaRecord:
        for field, value in values.items():
            setattr(record, field, value)
        self.db.add(record)
        self.db.flush()
        return record

    def get_by_id(self, record_id: int) -> QaRecord | None:
        return self.db.get(QaRecord, record_id)

    def list_by_conversation(self, conversation_id: int) -> list[QaRecord]:
        stmt = select(QaRecord).where(QaRecord.conversation_id == conversation_id).order_by(QaRecord.id.asc())
        return list(self.db.execute(stmt).scalars().all())


class RetrievalLogRepository:
    """检索日志仓储（用于阶段 9 的召回质量评测）。"""

    def __init__(self, db: Session) -> None:
        self.db = db

    def create(self, log: RetrievalLog) -> RetrievalLog:
        self.db.add(log)
        self.db.flush()
        return log

    def list_by_qa_record(self, qa_record_id: int) -> list[RetrievalLog]:
        stmt = select(RetrievalLog).where(RetrievalLog.qa_record_id == qa_record_id)
        return list(self.db.execute(stmt).scalars().all())


class CitationRepository:
    """引用片段仓储。"""

    def __init__(self, db: Session) -> None:
        self.db = db

    def replace_for_record(self, qa_record_id: int, refs: list[QaRetrievalRef]) -> int:
        self.db.execute(QaRetrievalRef.__table__.delete().where(QaRetrievalRef.qa_record_id == qa_record_id))
        for ref in refs:
            self.db.add(ref)
        self.db.flush()
        return len(refs)

    def list_by_record(self, qa_record_id: int) -> list[QaRetrievalRef]:
        stmt = (
            select(QaRetrievalRef)
            .where(QaRetrievalRef.qa_record_id == qa_record_id)
            .order_by(QaRetrievalRef.rank.asc())
        )
        return list(self.db.execute(stmt).scalars().all())


class FeedbackRepository:
    """反馈仓储。"""

    def __init__(self, db: Session) -> None:
        self.db = db

    def get_by_record_and_user(self, qa_record_id: int, user_id: int) -> Feedback | None:
        stmt = select(Feedback).where(Feedback.qa_record_id == qa_record_id, Feedback.user_id == user_id)
        return self.db.execute(stmt).scalar_one_or_none()

    def upsert(self, feedback: Feedback) -> Feedback:
        self.db.add(feedback)
        self.db.flush()
        return feedback

    def clear_handled(self, qa_record_id: int) -> None:
        self.db.execute(update(Feedback).where(Feedback.qa_record_id == qa_record_id).values(handled=False))
