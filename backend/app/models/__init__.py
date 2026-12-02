"""SQLAlchemy ORM 模型。

集中导入全部模型，确保：
1. Alembic autogenerate 能发现所有表；
2. 字符串形式的 relationship 能解析到目标类。
"""

from app.core.database import Base
from app.models.base import NAMING_CONVENTION, TimestampMixin
from app.models.document import (
    Document,
    DocumentChunk,
    DocumentVersion,
    EffectiveStatus,
    IndexStatus,
    IndexTask,
    TaskStatus,
)
from app.models.identity import (
    LoginSession,
    PasswordHistory,
    Permission,
    Role,
    User,
    UserStatus,
    role_permissions,
    user_roles,
)
from app.models.qa import (
    AnswerStatus,
    AuditAction,
    AuditLog,
    Conversation,
    EvidenceStatus,
    Feedback,
    FeedbackRating,
    Message,
    MessageRole,
    QaRecord,
    QaRetrievalRef,
    QaTraceEvent,
    RetrievalLog,
    RiskLevel,
    SystemConfig,
)

__all__ = [
    "NAMING_CONVENTION",
    "AnswerStatus",
    "AuditAction",
    "AuditLog",
    "Base",
    "Conversation",
    "Document",
    "DocumentChunk",
    "DocumentVersion",
    "EffectiveStatus",
    "EvidenceStatus",
    "Feedback",
    "FeedbackRating",
    "IndexStatus",
    "IndexTask",
    "LoginSession",
    "Message",
    "MessageRole",
    "PasswordHistory",
    "Permission",
    "QaRecord",
    "QaRetrievalRef",
    "QaTraceEvent",
    "RetrievalLog",
    "RiskLevel",
    "Role",
    "SystemConfig",
    "TaskStatus",
    "TimestampMixin",
    "User",
    "UserStatus",
    "role_permissions",
    "user_roles",
]
