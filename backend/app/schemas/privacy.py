"""隐私与路由输入封装的数据模型。

设计要点
--------
1. **映射不外泄**：`RoutingEnvelope` 只包含脱敏后的文本与元信息，
   原值到占位符的映射保存在 `app.services.privacy_filter` 的请求级对象里，
   不进入日志、数据库、Redis 或任何外部服务。
2. **不可还原**：占位符编号仅在当前请求内有效（`[PHONE_1]` 在另一个请求里
   可能对应完全不同的号码），因此不能用它做跨请求关联。
3. **显式声明**：`contains_personal_data` 与 `redaction_types` 让下游
   （路由、核验、管理端）能知道「这条问题里出现过个人信息」，
   而不需要看到原值。
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

# ---------------------------------------------------------------------------
# 脱敏类型
# ---------------------------------------------------------------------------

REDACTION_PHONE = "phone"
REDACTION_ID_CARD = "id_card"
REDACTION_STUDENT_ID = "student_id"
REDACTION_EMAIL = "email"
REDACTION_BANK_CARD = "bank_card"
REDACTION_CAMPUS_CARD = "campus_card"
REDACTION_ADDRESS = "address"
REDACTION_PERSON = "person"

REDACTION_TYPES: tuple[str, ...] = (
    REDACTION_PHONE,
    REDACTION_ID_CARD,
    REDACTION_STUDENT_ID,
    REDACTION_EMAIL,
    REDACTION_BANK_CARD,
    REDACTION_CAMPUS_CARD,
    REDACTION_ADDRESS,
    REDACTION_PERSON,
)

REDACTION_LABELS: dict[str, str] = {
    REDACTION_PHONE: "手机号",
    REDACTION_ID_CARD: "身份证号",
    REDACTION_STUDENT_ID: "学号",
    REDACTION_EMAIL: "邮箱",
    REDACTION_BANK_CARD: "银行卡号",
    REDACTION_CAMPUS_CARD: "校园卡号",
    REDACTION_ADDRESS: "详细地址",
    REDACTION_PERSON: "姓名",
}

# 占位符前缀：`[PHONE_1]` 这样的形式
PLACEHOLDER_PREFIX: dict[str, str] = {
    REDACTION_PHONE: "PHONE",
    REDACTION_ID_CARD: "ID_CARD",
    REDACTION_STUDENT_ID: "STUDENT_ID",
    REDACTION_EMAIL: "EMAIL",
    REDACTION_BANK_CARD: "BANK_CARD",
    REDACTION_CAMPUS_CARD: "CAMPUS_CARD",
    REDACTION_ADDRESS: "ADDRESS",
    REDACTION_PERSON: "PERSON",
}


# ---------------------------------------------------------------------------
# 注入风险
# ---------------------------------------------------------------------------

INJECTION_NONE = "none"
INJECTION_SUSPECT = "suspect"

INJECTION_LABELS: dict[str, str] = {
    INJECTION_NONE: "未发现",
    INJECTION_SUSPECT: "疑似提示注入",
}


# ---------------------------------------------------------------------------
# 模型
# ---------------------------------------------------------------------------


class RedactionRecord(BaseModel):
    """一条脱敏记录。

    注意：**只记录类型与次数（或序号），不记录原值**。
    这样即使被误写进日志也不会泄露个人信息。
    """

    model_config = ConfigDict(extra="forbid")

    kind: str = Field(description="脱敏类型，见 REDACTION_TYPES")
    placeholder: str = Field(description="替换后的占位符，例如 [PHONE_1]")
    start: int = Field(default=0, description="原文中的起始位置（用于调试定位，不含原值）")
    length: int = Field(default=0, description="原值长度（用于校验覆盖率，不含原值）")


class RoutingEnvelope(BaseModel):
    """发给路由提供者的统一输入封装。

    这是**唯一**允许传给 Jev 与 DeepSeek 路由的对象：
    - `sanitized_query` 已经过确定性脱敏与清洗；
    - 不含完整对话历史（只允许极短摘要，且同样经过脱敏）；
    - 显式告知可用智能体与风险等级，避免提供者自行编造。
    """

    model_config = ConfigDict(extra="forbid")

    request_id: str = Field(default="", description="请求追踪标识")
    sanitized_query: str = Field(description="脱敏并清洗后的问题文本")
    conversation_summary: str = Field(default="", description="极短的对话摘要（同样已脱敏）；不传完整历史")
    available_agents: list[str] = Field(default_factory=list, description="当前可用的领域智能体名称")
    detected_risk: str = Field(default="low", description="本地风险等级：low/medium/high")
    contains_personal_data: bool = Field(default=False, description="是否检测到个人信息")
    redaction_types: list[str] = Field(default_factory=list, description="命中的脱敏类型")
    injection_risk: str = Field(default=INJECTION_NONE, description="提示注入风险标记")
    truncated: bool = Field(default=False, description="是否因超长被截断")
    original_length: int = Field(default=0, description="原始问题长度（用于统计，不含内容）")

    @property
    def redaction_labels(self) -> list[str]:
        return [REDACTION_LABELS.get(item, item) for item in self.redaction_types]


class SanitizeResult(BaseModel):
    """脱敏结果（内部使用，不直接返回给前端）。"""

    model_config = ConfigDict(extra="forbid", arbitrary_types_allowed=True)

    envelope: RoutingEnvelope
    records: list[RedactionRecord] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)

    @property
    def redacted_count(self) -> int:
        return len(self.records)


__all__ = [
    "INJECTION_LABELS",
    "INJECTION_NONE",
    "INJECTION_SUSPECT",
    "PLACEHOLDER_PREFIX",
    "REDACTION_ADDRESS",
    "REDACTION_BANK_CARD",
    "REDACTION_CAMPUS_CARD",
    "REDACTION_EMAIL",
    "REDACTION_ID_CARD",
    "REDACTION_LABELS",
    "REDACTION_PERSON",
    "REDACTION_PHONE",
    "REDACTION_STUDENT_ID",
    "REDACTION_TYPES",
    "RedactionRecord",
    "RoutingEnvelope",
    "SanitizeResult",
]
