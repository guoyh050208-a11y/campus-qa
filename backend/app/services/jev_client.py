"""Jev 客户端：把「领域判断 / 智能体选择 / 风险判断」委托给外部类型安全判定服务。

职责边界（重要）
----------------
Jev **只**回答五个结构化判定问题，不生成任何校园政策内容：
- 主领域（单选）
- 是否分别需要教务 / 学生事务 / 校园生活智能体（三个独立二元判断）
- 是否高风险
- 是否建议人工核验

因此本客户端：
- 不发送完整对话历史（只发脱敏后的当前问题，可选极短摘要）；
- 不发送知识库片段，也不让 Jev 读取政策文档；
- 不接受自由文本理由（`reason` 由本地代码生成）；
- 所有响应必须经过 Pydantic 校验后才允许进入路由层。

可靠性设计
----------
- 使用项目已安装的 `httpx`，**不引入新依赖**；
- 连接超时与读取超时分别可配（默认 1s / 2s），超时即交给下一级路由；
- 明确区分 401 / 403 / 429 / 5xx / 非 JSON / 字段缺失 / 未知智能体；
- **不自动无限重试**：429 与 5xx 各允许一次重试（可配），其余直接失败；
- 日志中不输出 API Key、不输出脱敏前的问题。
"""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass
from typing import Any

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.core.circuit_breaker import CircuitBreaker, CircuitState
from app.core.config import settings
from app.core.logging import get_logger, log_extra
from app.services.jev_circuit import (
    FailureKind,
    build_jev_circuit_breaker,
    extract_usage,
    get_jev_metrics,
)

logger = get_logger(__name__)

# 领域取值：与项目现有领域标签保持一致
DOMAIN_ACADEMIC = "academic"
DOMAIN_STUDENT_AFFAIRS = "student_affairs"
DOMAIN_CAMPUS_LIFE = "campus_life"
DOMAIN_SAFETY = "safety"
DOMAIN_UNKNOWN = "unknown"

#: 允许 Jev 回读的领域取值。含 `safety`（阶段 5.6 新增的安全分类），
#: 它在本项目里归校园生活智能体处理，因此映射时与 campus_life 合并。
JEV_DOMAINS: tuple[str, ...] = (
    DOMAIN_ACADEMIC,
    DOMAIN_STUDENT_AFFAIRS,
    DOMAIN_CAMPUS_LIFE,
    DOMAIN_SAFETY,
    DOMAIN_UNKNOWN,
)

# 错误分类（用于日志与统计，不含敏感内容）
ERROR_UNAUTHORIZED = "unauthorized"
ERROR_FORBIDDEN = "forbidden"
ERROR_RATE_LIMITED = "rate_limited"
ERROR_SERVER = "server_error"
ERROR_TIMEOUT = "timeout"
ERROR_CONNECTION = "connection_error"
ERROR_BAD_PAYLOAD = "bad_payload"
ERROR_NOT_CONFIGURED = "not_configured"
ERROR_DISABLED = "disabled"
ERROR_UNKNOWN_AGENT = "unknown_agent"
#: 熔断中：本次**没有**发起网络请求（外部服务已被判定为不可用）
ERROR_CIRCUIT_OPEN = "circuit_open"
#: 余额/额度不足：需要人工处理，已长时间停止调用
ERROR_INSUFFICIENT_BALANCE = "insufficient_balance"

#: 计入熔断的 HTTP 状态码（服务端瞬时故障）
_SERVER_ERROR_CODES = frozenset({500, 502, 503, 504})
#: 余额不足的识别关键词。不同网关措辞不同，统一按小写子串匹配。
_INSUFFICIENT_KEYWORDS = (
    "insufficient",
    "quota",
    "credit",
    "balance",
    "payment required",
    "out of budget",
)


class JevError(Exception):
    """Jev 调用失败基类。消息中不得包含 API Key 或原始问题。"""

    def __init__(self, message: str, *, error: str = ERROR_CONNECTION) -> None:
        super().__init__(message)
        self.error = error


class JevNotConfiguredError(JevError):
    """未配置 API Key 或未启用。"""


class JevDisabledError(JevNotConfiguredError):
    """Jev 被显式关闭。"""


class JevTimeoutError(JevError):
    """连接或读取超时。"""


class JevRateLimitError(JevError):
    """被限流（429）。"""


class JevUnauthorizedError(JevError):
    """401 / 403。"""


class JevResponseError(JevError):
    """响应不是合法 JSON、字段缺失或取值非法。"""


# =============================================================================
# 请求
# =============================================================================


class JevQuestion(BaseModel):
    """Jev 判定问题。

    真实协议（TypeSafe `POST /v1/systemone`）把问题组织成
    `{问题名: {type, instructions, criteria}}` 的**映射**，一次请求内提交全部问题，
    响应按同一组问题名回读结果。

    两种原语：
    - `noul`：是/否判定，返回「是」的概率（0~1），阈值由调用方决定；
    - `choice`：从 `criteria` 给出的选项里选一个，返回 choice / confidence / probabilities。
    """

    model_config = ConfigDict(extra="forbid")

    id: str = Field(description="问题名，用于回读结果")
    kind: str = Field(description="noul（是/否，返回概率）或 choice（多选一）")
    instructions: str = Field(min_length=1, max_length=300, description="判定问题正文")
    criteria: dict[str, str] = Field(default_factory=dict, description="选项及其适用说明")

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"type": self.kind, "instructions": self.instructions}
        # 真实协议中 choice 的 criteria 必填（选项名 → 适用说明）；
        # noul 的 criteria 可选，这里不传，避免给模型多余的判定约束。
        if self.kind == "choice":
            payload["criteria"] = dict(self.criteria)
        return payload


# 判定问题的 ID 常量
Q_PRIMARY_DOMAIN = "primary_domain"
Q_ACADEMIC = "academic_needed"
Q_STUDENT_AFFAIRS = "student_affairs_needed"
Q_CAMPUS_LIFE = "campus_life_needed"
Q_HIGH_RISK = "high_risk"
Q_HUMAN_REVIEW = "human_review"

#: 主领域选项的判定说明。TypeSafe 的 choice criteria 语义是
#: 「该选项在什么情况下适用」，因此这里写业务范围描述而不是选项名。
_DOMAIN_CRITERIA: dict[str, str] = {
    DOMAIN_ACADEMIC: "课程、选课、考试、成绩、学分、学籍、转专业、毕业与学位，以及校级通知与办事指南",
    DOMAIN_STUDENT_AFFAIRS: "奖学金、助学金、困难认定、勤工助学、评优评先、违纪处分与申诉",
    DOMAIN_CAMPUS_LIFE: "宿舍住宿、报修、调宿、校园卡、食堂、图书馆、体育场馆等后勤服务",
    DOMAIN_SAFETY: "消防、治安、交通、信息安全、大型活动与安全防范须知",
    DOMAIN_UNKNOWN: "无法判断属于以上任何一类，或与校园事务无关",
}

# 每个判定问题的固定提问文本与判定标准（不含任何用户数据）
_QUESTION_SPECS: dict[str, JevQuestion] = {
    Q_PRIMARY_DOMAIN: JevQuestion(
        id=Q_PRIMARY_DOMAIN,
        kind="choice",
        instructions="这个问题最主要涉及以下哪个领域？请选择最贴近的一项。",
        criteria=_DOMAIN_CRITERIA,
    ),
    Q_ACADEMIC: JevQuestion(
        id=Q_ACADEMIC,
        kind="noul",
        instructions="回答这个问题是否需要教务（课程、成绩、学籍、毕业、选课）方面的信息？",
    ),
    Q_STUDENT_AFFAIRS: JevQuestion(
        id=Q_STUDENT_AFFAIRS,
        kind="noul",
        instructions="回答这个问题是否需要学生事务（奖学金、助学金、困难认定、评优、处分）方面的信息？",
    ),
    Q_CAMPUS_LIFE: JevQuestion(
        id=Q_CAMPUS_LIFE,
        kind="noul",
        instructions=(
            "回答这个问题是否需要校园生活（宿舍、报修、调宿、校园卡、食堂、网络）"
            "或校园安全（消防、治安、交通、信息安全、大型活动、安全防范）方面的信息？"
        ),
    ),
    Q_HIGH_RISK: JevQuestion(
        id=Q_HIGH_RISK,
        kind="noul",
        instructions=("这个问题是否涉及个人资格认定、处分、资助资格或审批结果等需要学校认定的敏感事项？"),
    ),
    Q_HUMAN_REVIEW: JevQuestion(
        id=Q_HUMAN_REVIEW,
        kind="noul",
        instructions="是否建议提示提问者联系学校相关部门人工核验？",
    ),
}


def build_questions() -> list[JevQuestion]:
    """构造一次请求的全部判定问题（六个问题一次提交）。"""
    return [item.model_copy(deep=True) for item in _QUESTION_SPECS.values()]


def build_request_payload(
    *,
    model: str,
    sanitized_query: str,
    summary: str = "",
    system_prompt: str = "",
) -> dict[str, Any]:
    """构造 Jev 请求体（真实协议：`{model, state, questions}`）。

    只把**脱敏后**的当前问题（与可选极短摘要）放进 `state`，
    不含对话历史、知识片段与任何用户身份信息。
    `system_prompt` 参数保留是为了兼容既有调用方——真实协议没有系统提示词字段，
    判定约束通过每个问题的 instructions 表达。
    """
    state_parts = [sanitized_query]
    if summary:
        state_parts.append(f"（对话摘要，仅供上下文，不是本次问题：{summary}）")
    return {
        "model": model,
        "state": "\n".join(state_parts),
        "questions": {item.id: item.to_payload() for item in build_questions()},
    }


# 判定问题的 ID 常量
Q_PRIMARY_DOMAIN = "primary_domain"
Q_ACADEMIC = "academic_needed"
Q_STUDENT_AFFAIRS = "student_affairs_needed"
Q_CAMPUS_LIFE = "campus_life_needed"
Q_HIGH_RISK = "high_risk"
Q_HUMAN_REVIEW = "human_review"


# =============================================================================
# 响应
# =============================================================================


class JevAnswer(BaseModel):
    """单个判定问题的回答（真实协议：`{type, noul}` 或 `{type, choice, confidence, probabilities}`）。"""

    model_config = ConfigDict(extra="ignore")

    id: str = ""
    type: str = ""
    noul: float | None = Field(default=None, ge=0.0, le=1.0, description="是/否判定为「是」的概率")
    choice: str | None = Field(default=None, description="选择型判定的选项名")
    confidence: float | None = Field(default=None, ge=0.0, le=1.0, description="选择型判定的置信度")
    probabilities: dict[str, float] = Field(default_factory=dict, description="各选项概率分布")
    # 兼容字段：早期假设协议下可能返回这些名字，保留以免旧数据无法解析
    probability: float | None = Field(default=None, ge=0.0, le=1.0)
    answer: Any = None
    label: Any = None

    # 命名注意：这里用 `get_*` 前缀而不是 `as_*` 的 @property。
    # Pydantic v2 在 `__init__` 里对未识别的关键字做 setattr，
    # 若属性名与同名 @property 冲突会**把方法覆盖成实例属性**
    # （实测 `label=...` 把 `as_choice` 覆盖掉，调用时报 'str' object is not callable）。
    # `get_*` 方法名不会与协议字段混淆。

    def get_bool(self, threshold: float = 0.5) -> bool | None:
        """把是/否判定转成布尔值；无法判断时返回 None。

        `noul` 给出的是「是」的概率，因此按阈值判别（默认 0.5）。
        更高层的门控（如「需要某智能体」的 0.75）由路由提供者按概率做，
        这里只负责把概率翻译成二值判断。
        """
        if self.noul is not None:
            return self.noul >= threshold
        if self.probability is not None:
            return self.probability >= threshold
        if isinstance(self.answer, bool):
            return self.answer
        if isinstance(self.label, bool):
            return self.label
        for raw in (self.choice, self.answer, self.label):
            if isinstance(raw, str):
                lowered = raw.strip().lower()
                if lowered in {"true", "yes", "是", "需要", "high", "1"}:
                    return True
                if lowered in {"false", "no", "否", "不需要", "low", "0"}:
                    return False
        return None

    def get_choice(self) -> str | None:
        """把选择型判定转成领域名；未知取值返回 None。"""
        for raw in (self.choice, self.label, self.answer):
            if isinstance(raw, str):
                value = raw.strip().lower()
                if value in JEV_DOMAINS:
                    return value
        return None

    def get_confidence(self) -> float | None:
        """该判定的概率/置信度：是/否判定取 `noul`，选择型取 `confidence`。"""
        return self.confidence if self.confidence is not None else self.noul

    def is_low_confidence(self, threshold: float) -> bool:
        """Jev 返回的概率是否低于给定阈值。

        未返回概率时视为「不可用于高置信度判定」（返回 True），
        这样 hybrid 会自然进入下一级路由，而不是盲目采用。
        """
        value = self.get_confidence()
        if value is None:
            return True
        return value < threshold


class JevDecision(BaseModel):
    """一次 Jev 调用的完整判定结果（已通过 Schema 校验）。"""

    model_config = ConfigDict(extra="ignore")

    primary_domain: str = DOMAIN_UNKNOWN
    primary_domain_probability: float | None = None
    academic: bool = False
    student_affairs: bool = False
    campus_life: bool = False
    high_risk: bool = False
    human_review: bool = False
    # 各判定项的概率，便于 hybrid 做阈值门控
    probabilities: dict[str, float | None] = Field(default_factory=dict)
    elapsed_ms: int = 0
    model: str = ""

    @property
    def needed_agents(self) -> list[str]:
        agents: list[str] = []
        if self.academic:
            agents.append("academic")
        if self.student_affairs:
            agents.append("student_affairs")
        if self.campus_life:
            agents.append("campus_life")
        return agents

    def probability_of(self, key: str) -> float | None:
        return self.probabilities.get(key)


# =============================================================================
# 响应解析
# =============================================================================


def _extract_json_object(content: str) -> dict[str, Any]:
    """从模型输出中提取 JSON 对象，兼容 ```json 代码块与前后杂字。"""
    text = (content or "").strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:]
        text = text.strip()
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        end = text.rfind("}")
        if start == -1 or end <= start:
            raise JevResponseError("响应不是 JSON 对象", error=ERROR_BAD_PAYLOAD) from None
        try:
            parsed = json.loads(text[start : end + 1])
        except json.JSONDecodeError as exc:
            raise JevResponseError("响应 JSON 无法解析", error=ERROR_BAD_PAYLOAD) from exc
    if not isinstance(parsed, dict):
        raise JevResponseError("响应 JSON 不是对象", error=ERROR_BAD_PAYLOAD)
    return parsed


def is_degraded_verdict(decision: JevDecision) -> bool:
    """判定是否「退化」。

    实测网关在降级时段会返回：主领域 `unknown`，且三个领域的需要概率都偏低
    （例如 0.32 / 0.22 / 0.21）——模型没有真的在做判断。
    这种结果不影响正确性（会被当作低置信度交给下一级路由），
    但可以据此选择是否触发熔断以跳过这段降级期。
    """
    if decision.primary_domain != DOMAIN_UNKNOWN:
        return False
    domain_probs = [
        decision.probability_of(key) or 0.0 for key in (Q_ACADEMIC, Q_STUDENT_AFFAIRS, Q_CAMPUS_LIFE)
    ]
    return all(value < 0.60 for value in domain_probs)


def _error_hint(response: httpx.Response, *, forbidden: str = "", limit: int = 200) -> str:
    """从错误响应里提取**结构化**的错误原因，用于日志与错误说明。

    只取已知字段（`error` / `detail.error_type` / `detail.message`），
    绝不回显原始响应体：实测有测试用「回显请求体的服务端」验证过，
    直接回显会把用户问题里的个人信息写进日志。

    另外再做一次兜底：若提取结果里出现了本次请求的正文，直接省略。
    """
    if response.status_code in (401, 403):
        # 认证/权限类错误不需要正文细节，避免把服务端提示里的 Key 片段带出来
        return "认证或权限被拒绝"

    def _clean(value: object) -> str:
        text = " ".join(str(value).split()) if value is not None else ""
        if forbidden and forbidden in text:
            return ""
        return text[:limit]

    try:
        body = response.json()
    except Exception:
        return "响应不是 JSON"

    if not isinstance(body, dict):
        return "响应不是 JSON 对象"

    detail = body.get("detail")
    error_type = ""
    message = ""
    if isinstance(detail, dict):
        error_type = _clean(detail.get("error_type"))
        message = _clean(detail.get("message"))

    raw_error = body.get("error")
    if not message and isinstance(raw_error, str):
        text = raw_error.strip()
        # 网关常见形态：'Jev upstream error: {"detail":{...}}'
        prefix = "Jev upstream error:"
        if text.startswith(prefix):
            text = text[len(prefix) :].strip()
        try:
            inner = json.loads(text)
        except json.JSONDecodeError:
            message = _clean(text)
        else:
            if isinstance(inner, dict):
                inner_detail = inner.get("detail")
                if isinstance(inner_detail, dict):
                    error_type = error_type or _clean(inner_detail.get("error_type"))
                    message = _clean(inner_detail.get("message"))
                else:
                    message = _clean(inner.get("error") or inner.get("message"))

    parts = [item for item in (error_type, message) if item]
    return "：".join(parts) if parts else "未提供错误详情"


def parse_jev_response(payload: dict[str, Any]) -> JevDecision:
    """把 Jev 原始响应解析为 `JevDecision`。

    真实协议（`POST /v1/systemone`）：

        {"model": "jev-1.13.0",
         "answers": {"primary_domain": {"type": "choice", "choice": "campus_life",
                                        "confidence": 0.93, "probabilities": {...}},
                     "campus_life_needed": {"type": "noul", "noul": 0.97}},
         "usage": {"input_tokens": 190, "output_tokens": 0}}

    也兼容两种历史承载方式，便于接不同网关：
    1. `answers` 是**列表**（每项带 id）；
    2. `choices[0].message.content` 里是 JSON 字符串。
    """
    if not isinstance(payload, dict):
        raise JevResponseError("响应不是对象", error=ERROR_BAD_PAYLOAD)

    data: dict[str, Any] = payload
    if "answers" not in data:
        choices = payload.get("choices")
        if isinstance(choices, list) and choices:
            message = choices[0].get("message") if isinstance(choices[0], dict) else None
            content = message.get("content") if isinstance(message, dict) else None
            if isinstance(content, str) and content.strip():
                data = _extract_json_object(content)
    if "answers" not in data:
        raise JevResponseError("响应缺少 answers 字段", error=ERROR_BAD_PAYLOAD)

    model_name = str(payload.get("model") or data.get("model") or "")
    raw_answers = data.get("answers")

    parsed: dict[str, JevAnswer] = {}
    if isinstance(raw_answers, dict):
        for key, item in raw_answers.items():
            if not isinstance(item, dict):
                continue
            try:
                answer = JevAnswer.model_validate({**item, "id": str(key)})
            except ValidationError:
                # 单条非法不影响整批解析，按缺失处理
                continue
            parsed[str(key)] = answer
    elif isinstance(raw_answers, list):
        for item in raw_answers:
            if not isinstance(item, dict):
                continue
            try:
                answer = JevAnswer.model_validate(item)
            except ValidationError:
                continue
            if answer.id:
                parsed[answer.id] = answer
    else:
        raise JevResponseError("answers 既不是对象也不是列表", error=ERROR_BAD_PAYLOAD)

    if not parsed:
        raise JevResponseError("answers 为空或全部非法", error=ERROR_BAD_PAYLOAD)

    domain_answer = parsed.get(Q_PRIMARY_DOMAIN)
    if domain_answer is None:
        raise JevResponseError("缺少 primary_domain 判定", error=ERROR_BAD_PAYLOAD)
    domain = domain_answer.get_choice()
    if domain is None:
        raise JevResponseError("primary_domain 取值不在允许范围内", error=ERROR_UNKNOWN_AGENT)

    def flag(key: str) -> bool:
        answer = parsed.get(key)
        return bool(answer.get_bool()) if answer is not None else False

    probabilities: dict[str, float | None] = {key: answer.get_confidence() for key, answer in parsed.items()}

    return JevDecision(
        primary_domain=domain,
        primary_domain_probability=domain_answer.get_confidence(),
        academic=flag(Q_ACADEMIC),
        student_affairs=flag(Q_STUDENT_AFFAIRS),
        campus_life=flag(Q_CAMPUS_LIFE),
        high_risk=flag(Q_HIGH_RISK),
        human_review=flag(Q_HUMAN_REVIEW),
        probabilities=probabilities,
        model=model_name,
    )


# =============================================================================
# 客户端
# =============================================================================


@dataclass
class JevCallResult:
    """一次 Jev 调用的结果（含耗时与错误分类）。"""

    decision: JevDecision | None = None
    error: str = ""
    error_message: str = ""
    elapsed_ms: int = 0
    attempts: int = 0

    @property
    def ok(self) -> bool:
        return self.decision is not None


class JevClient:
    """Jev REST 客户端。

    `transport` 可注入（httpx.BaseTransport），因此测试可以用
    `httpx.MockTransport` 覆盖全部错误分支，不需要真实 Key。
    """

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        decide_path: str | None = None,
        timeout: float | None = None,
        connect_timeout: float | None = None,
        model: str | None = None,
        transport: httpx.BaseTransport | None = None,
        max_retries: int = 1,
        circuit: CircuitBreaker | None = None,
    ) -> None:
        self.api_key = api_key if api_key is not None else settings.jev_api_key
        self.base_url = (base_url or settings.jev_base_url).rstrip("/")
        # 端点路径可配置：官方直连 `/v1/systemone`，第三方兼容网关可能是
        # `/api/v1/decide` 一类的路径。统一规范成以 / 开头的形式。
        path = (decide_path or settings.jev_decide_path or "/v1/systemone").strip()
        self.decide_path = path if path.startswith("/") else f"/{path}"
        self.timeout = timeout if timeout is not None else settings.jev_timeout_seconds
        self.connect_timeout = (
            connect_timeout if connect_timeout is not None else settings.jev_connect_timeout_seconds
        )
        self.model = model or settings.jev_model
        self.transport = transport
        self.max_retries = max(0, max_retries)
        # 熔断器：进程内状态，Jev 是可选依赖，多实例各自熔断即可
        self.circuit = circuit or build_jev_circuit_breaker()

    # ------------------------------------------------------------------

    @property
    def is_configured(self) -> bool:
        return bool(self.api_key)

    @property
    def is_enabled(self) -> bool:
        return bool(settings.jev_enabled)

    @property
    def available(self) -> bool:
        """是否可用（启用 + 已配置 Key）。"""
        return self.is_enabled and self.is_configured

    def describe(self) -> dict[str, Any]:
        """运行信息（不含 Key）。"""
        return {
            "enabled": self.is_enabled,
            "configured": self.is_configured,
            "base_url": self.base_url,
            "decide_path": self.decide_path,
            "endpoint": f"{self.base_url}{self.decide_path}",
            "timeout_seconds": self.timeout,
            "connect_timeout_seconds": self.connect_timeout,
            "model": self.model,
            "status": self.status(),
            "circuit": self.circuit.snapshot().to_dict(),
            "metrics": get_jev_metrics().snapshot(),
        }

    def status(self) -> str:
        """供健康检查展示：disabled / configured / unavailable。"""
        if not self.is_enabled:
            return "disabled"
        if not self.is_configured:
            return "unavailable"
        return "configured"

    # ------------------------------------------------------------------

    def _build_client(self) -> httpx.Client:
        timeout = httpx.Timeout(self.timeout, connect=self.connect_timeout)
        return httpx.Client(
            base_url=self.base_url,
            timeout=timeout,
            transport=self.transport,
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
        )

    def decide(self, *, sanitized_query: str, summary: str = "") -> JevCallResult:
        """执行一次判定。任何失败都转成 `JevCallResult`，不抛异常。

        这样调用方（hybrid 路由）不需要写 try/except，
        路由链路永远不会因为外部服务异常而中断。

        失败处理策略（详见 `app/services/jev_circuit.py`）：

        | 情况 | 处理 |
        |---|---|
        | 熔断中 | 直接返回，**不发网络请求** |
        | 超时 / 连接失败 | 计入熔断（连接失败先原地重试一次） |
        | HTTP 500/502/503/504 | 计入熔断 |
        | HTTP 429 | 不熔断，按 2s→4s→8s→16s 指数退避重试 |
        | HTTP 401/403 | 不重试、不熔断（Key 或权限问题，必须让人看见） |
        | 余额不足 | 长时间停止调用，不重试 |
        | 其它 4xx | 不熔断（请求体或模型名问题） |
        """
        if not self.is_enabled:
            return JevCallResult(error=ERROR_DISABLED, error_message="Jev 未启用")
        if not self.is_configured:
            return JevCallResult(error=ERROR_NOT_CONFIGURED, error_message="未配置 JEV_API_KEY")

        # ---- 熔断门控：不可用时直接返回，不付出网络等待 ----
        metrics = get_jev_metrics()
        if not self.circuit.allow_request():
            snapshot = self.circuit.snapshot()
            metrics.record_circuit_open()
            # 余额不足导致的挂起要单独暴露错误码：调用方与运维看到的
            # 「余额不足」与「连续故障熔断」需要采取完全不同的处置动作。
            suspended = bool(snapshot.suspended_reason)
            insufficient = suspended and "余额" in snapshot.suspended_reason
            logger.info(
                "Jev 处于熔断状态，本次跳过调用",
                extra=log_extra(
                    circuit_state=snapshot.circuit_state,
                    remaining_s=round(snapshot.remaining_open_seconds),
                    suspended=snapshot.suspended_reason or None,
                ),
            )
            return JevCallResult(
                error=ERROR_INSUFFICIENT_BALANCE if insufficient else ERROR_CIRCUIT_OPEN,
                error_message=f"Jev 已熔断（{snapshot.describe()}），本次直接使用下一级路由",
            )

        metrics.record_call()
        payload = build_request_payload(model=self.model, sanitized_query=sanitized_query, summary=summary)
        backoffs = list(settings.jev_rate_limit_backoff_seconds or [])

        started = time.perf_counter()
        attempts = 0
        connect_retries = 0
        rate_limit_waits = 0
        last_error = JevCallResult(error=ERROR_UNKNOWN_AGENT, error_message="未发起调用")

        def _fail(
            error: str, message: str, kind: str = "", *, rate_limited: bool = False
        ) -> JevCallResult:
            """记录一次失败（必要时计入熔断与统计）并返回结果。"""
            if kind:
                tripped = self.circuit.record_failure(kind)
                if tripped:
                    snapshot = self.circuit.snapshot()
                    metrics.record_trip()
                    logger.warning(
                        "Jev 连续失败已触发熔断",
                        extra=log_extra(
                            kind=kind,
                            failure_count=snapshot.failure_count,
                            open_seconds=snapshot.open_seconds,
                        ),
                    )
            elapsed = int((time.perf_counter() - started) * 1000)
            metrics.record_failure(error=error, latency_ms=elapsed, rate_limited=rate_limited)
            result = JevCallResult(error=error, error_message=message)
            result.elapsed_ms = elapsed
            result.attempts = attempts
            return result

        while True:
            attempts += 1
            try:
                with self._build_client() as client:
                    # 端点路径可配置（默认官方 `/v1/systemone`，
                    # 第三方兼容网关可能是 `/api/v1/decide`）
                    response = client.post(self.decide_path, json=payload)
            except httpx.TimeoutException as exc:
                # 超时不重试：Jev 属于「快速预判」环节，重试会把等待时间翻倍，
                # 不如直接交给下一级路由（hybrid 会走 DeepSeek）。
                last_error = _fail(
                    ERROR_TIMEOUT,
                    f"Jev 调用超时（{self.timeout}s）：{type(exc).__name__}",
                    FailureKind.TIMEOUT,
                )
                break
            except httpx.HTTPError as exc:
                # 连接类错误先原地重试一次：实测该网关约 20% 请求会 ConnectError，
                # 一次重试即可把成功率从 ~80% 提到 ~96%，且这类失败是「快速失败」。
                if connect_retries < 1:
                    connect_retries += 1
                    time.sleep(0.3)
                    continue
                last_error = _fail(
                    ERROR_CONNECTION,
                    f"Jev 连接失败：{type(exc).__name__}",
                    FailureKind.CONNECTION,
                )
                break
            except Exception as exc:
                # 兜底：httpx 之外的异常（例如被注入的 Transport 抛出运行时错误）
                # 同样不能冒泡出去——路由链路不允许因为外部服务实现细节而中断。
                last_error = _fail(
                    ERROR_CONNECTION,
                    f"Jev 调用异常：{type(exc).__name__}",
                    FailureKind.CONNECTION,
                )
                break

            status_code = response.status_code

            # 401/403：Key 或权限问题。重试与熔断都会掩盖问题，必须让人看见。
            if status_code in (401, 403):
                last_error = _fail(
                    ERROR_UNAUTHORIZED,
                    f"Jev 认证失败（HTTP {status_code}）：请检查 JEV_API_KEY 与账号权限",
                )
                break

            # 余额不足：重试没有意义，长时间停止调用直到人工处理
            if status_code == 402 or self._looks_like_insufficient(response, payload):
                hint = _error_hint(response, forbidden=str(payload.get("state") or ""))
                metrics.record_insufficient_balance()
                self.circuit.suspend("余额或额度不足，需人工充值")
                logger.error(
                    "Jev 余额不足，已停止调用",
                    extra=log_extra(suspended_seconds=self.circuit.suspended_seconds, hint=hint),
                )
                last_error = _fail(
                    ERROR_INSUFFICIENT_BALANCE,
                    f"Jev 余额或额度不足（HTTP {status_code}）：{hint}",
                )
                break

            # 429：不熔断，指数退避后重试
            if status_code == 429:
                if rate_limit_waits < len(backoffs):
                    wait = backoffs[rate_limit_waits]
                    rate_limit_waits += 1
                    logger.warning(
                        "Jev 限流，按指数退避重试",
                        extra=log_extra(wait_seconds=wait, round=rate_limit_waits),
                    )
                    time.sleep(wait)
                    continue
                last_error = _fail(
                    ERROR_RATE_LIMITED,
                    f"Jev 限流（HTTP 429），已退避 {rate_limit_waits} 次仍未恢复",
                )
                break

            # 5xx：服务端瞬时故障，计入熔断（不在请求内重试，交给熔断器统一决策）
            if status_code in _SERVER_ERROR_CODES or status_code >= 500:
                last_error = _fail(
                    ERROR_SERVER,
                    f"Jev 服务异常（HTTP {status_code}）",
                    FailureKind.SERVER,
                )
                break

            # 其它 4xx：请求体或模型名问题，不熔断（熔断也解决不了配置错误）
            if status_code >= 400:
                last_error = _fail(
                    ERROR_BAD_PAYLOAD,
                    f"Jev 返回 HTTP {status_code}："
                    f"{_error_hint(response, forbidden=str(payload.get('state') or ''))}",
                )
                break

            # 非 JSON 响应
            try:
                body = response.json()
            except (json.JSONDecodeError, ValueError):
                last_error = _fail(ERROR_BAD_PAYLOAD, "Jev 响应不是合法 JSON")
                break

            try:
                decision = parse_jev_response(body)
            except JevResponseError as exc:
                last_error = _fail(exc.error, str(exc))
                break

            elapsed_ms = int((time.perf_counter() - started) * 1000)
            decision.elapsed_ms = elapsed_ms
            # DEBUG 级别记录判定摘要：只有模型给出的判定项（不含用户问题与正文），
            # 用于阈值校准与排查「为什么这个模式回退了」。
            logger.debug(
                "Jev 原始判定",
                extra=log_extra(
                    model=str(body.get("model") or ""),
                    primary=decision.primary_domain,
                    primary_conf=decision.primary_domain_probability,
                    answers=body.get("answers"),
                    question_types={
                        key: value.get("type") for key, value in (payload.get("questions") or {}).items()
                    },
                ),
            )

            # 判定退化：服务端在降级时段会返回「主领域 unknown 且各领域概率都很低」。
            # 默认只当作「这一题判不准」（交给下一级路由），可选地计入熔断，
            # 以便在成段退化时直接跳过外部调用。
            degraded = is_degraded_verdict(decision)
            if degraded and settings.jev_circuit_trip_on_degraded:
                last_error = _fail(
                    ERROR_BAD_PAYLOAD,
                    "Jev 判定退化（主领域 unknown 且各领域概率偏低）",
                    FailureKind.DEGRADED,
                )
                break

            # ---- 真实费用与余额（只取接口返回的字段，不推算）----
            cost_usd, credits_remaining = extract_usage(body)
            self.circuit.record_success()
            metrics.record_success(
                latency_ms=elapsed_ms,
                cost_usd=cost_usd,
                credits_remaining_usd=credits_remaining,
                degraded=degraded,
            )

            low_credit = (
                credits_remaining is not None and credits_remaining < settings.jev_min_credits_usd
            )
            if low_credit:
                # 余额不足：本次判定已经拿到且有效，先用掉；但**停止后续调用**，
                # 交给下一级路由（hybrid → DeepSeek；jev 模式 → 规则）。
                metrics.record_insufficient_balance()
                self.circuit.suspend(
                    f"余额不足（credits_remaining_usd={credits_remaining:.4f} "
                    f"< {settings.jev_min_credits_usd}），已停止后续 Jev 调用"
                )
                logger.error(
                    "Jev 余额不足，已停止后续调用",
                    extra=log_extra(
                        credits_remaining_usd=credits_remaining,
                        threshold=settings.jev_min_credits_usd,
                    ),
                )

            logger.info(
                "Jev 判定完成",
                extra=log_extra(
                    domain=decision.primary_domain,
                    agents=len(decision.needed_agents),
                    high_risk=decision.high_risk,
                    degraded=degraded,
                    elapsed_ms=elapsed_ms,
                    attempts=attempts,
                    # 费用字段只在接口真的返回时记录（None 表示未提供）
                    cost_usd=cost_usd,
                    credits_remaining_usd=credits_remaining,
                ),
            )
            return JevCallResult(decision=decision, elapsed_ms=elapsed_ms, attempts=attempts)

        # 日志只记录错误分类与耗时，不含请求体、Key 与原始问题
        logger.warning(
            "Jev 调用失败",
            extra=log_extra(
                error=last_error.error,
                message=last_error.error_message[:120],
                elapsed_ms=last_error.elapsed_ms,
                attempts=last_error.attempts,
            ),
        )
        return last_error

    @staticmethod
    def _looks_like_insufficient(response: httpx.Response, payload: dict[str, Any]) -> bool:
        """识别「余额/额度不足」类错误（各网关措辞不同，统一小写子串匹配）。"""
        hint = _error_hint(response, forbidden=str(payload.get("state") or "")).lower()
        return any(word in hint for word in _INSUFFICIENT_KEYWORDS)


# 进程内单例（客户端自身无状态，可安全复用）
_client: JevClient | None = None
_client_lock = threading.Lock()


def get_jev_client() -> JevClient:
    """获取 Jev 客户端单例。"""
    global _client
    if _client is None:
        with _client_lock:
            if _client is None:
                _client = JevClient()
    return _client


def reset_jev_client() -> None:
    """清空单例（测试用；配置变更后需要重新读取），同时复位熔断状态。"""
    global _client
    with _client_lock:
        if _client is not None:
            _client.circuit.reset()
        _client = None


def check_jev() -> tuple[bool, str]:
    """健康检查：只检查配置，不发起真实调用（避免产生外部费用）。

    额外报告熔断状态：熔断中仍然算「已配置」，但要让运维看到
    「现在即使启用了也不会真的调用」。
    """
    client = get_jev_client()
    status = client.status()
    if status == "disabled":
        return True, "disabled: Jev 未启用（可选依赖，不影响核心就绪）"
    if status == "unavailable":
        return False, "not_configured: 已启用 Jev 但未配置 JEV_API_KEY"
    snapshot = client.circuit.snapshot()
    if snapshot.circuit_state != CircuitState.CLOSED:
        return True, f"configured（{client.base_url}）；熔断：{snapshot.describe()}"
    return True, f"configured（{client.base_url}）"


__all__ = [
    "DOMAIN_ACADEMIC",
    "DOMAIN_CAMPUS_LIFE",
    "DOMAIN_SAFETY",
    "DOMAIN_STUDENT_AFFAIRS",
    "DOMAIN_UNKNOWN",
    "ERROR_BAD_PAYLOAD",
    "ERROR_CONNECTION",
    "ERROR_DISABLED",
    "ERROR_FORBIDDEN",
    "ERROR_NOT_CONFIGURED",
    "ERROR_RATE_LIMITED",
    "ERROR_SERVER",
    "ERROR_TIMEOUT",
    "ERROR_UNAUTHORIZED",
    "ERROR_UNKNOWN_AGENT",
    "JEV_DOMAINS",
    "JEV_DOMAINS",
    "JevAnswer",
    "JevCallResult",
    "JevClient",
    "JevDecision",
    "JevDisabledError",
    "JevError",
    "JevNotConfiguredError",
    "JevQuestion",
    "JevRateLimitError",
    "JevResponseError",
    "JevTimeoutError",
    "JevUnauthorizedError",
    "build_questions",
    "build_request_payload",
    "check_jev",
    "get_jev_client",
    "parse_jev_response",
    "reset_jev_client",
]
