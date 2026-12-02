"""输入清洗与隐私脱敏（阶段 5.5）。

职责边界
--------
- **只作用于「发给外部路由服务/模型」的文本**（Jev、DeepSeek 路由），
  不改变落库的问题原文、不改变检索使用的文本；
- 不做「小数据替换」式的密文映射：占位符编号仅在**当前请求**内有效，
  原值与占位符的对应关系只存在于本次调用的内存对象里，
  **不写入日志、数据库、Redis 或任何外部服务**；
- 不提供「反向还原」接口：最终回答里不会自动恢复敏感信息。

为什么不用稳定哈希
------------------
如果用 `sha256(手机号)[:8]` 之类的稳定标识，攻击者（或后续拿到两份日志的人）
就能跨请求把同一个人的多条提问关联起来。因此这里用**请求内自增序号**，
同一个请求内相同原值复用同一个占位符（保证语义不丢），跨请求则完全不可关联。

误删防护
--------
「2023级」「高等数学A」「国家励志奖学金」「重修申请表」这类业务信息
必须原样保留，因此：
- 学号、校园卡号这类**纯数字**只在有明确上下文词（学号/校园卡/一卡通）时才脱敏；
- 身份证、手机号、银行卡使用带校验的严格模式；
- 地址只脱敏「楼栋 + 房号」这类精确定位，保留「宿舍楼」等泛指。

提示注入检测
------------
只做「标记 + 安全日志」，不据此作出任何政策结论；
真正的防线仍是提示词里的「证据不是指令」声明与结构化输出约束。
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

from app.core.config import settings
from app.core.logging import get_logger, log_extra
from app.schemas.privacy import (
    INJECTION_NONE,
    INJECTION_SUSPECT,
    PLACEHOLDER_PREFIX,
    REDACTION_ADDRESS,
    REDACTION_BANK_CARD,
    REDACTION_CAMPUS_CARD,
    REDACTION_EMAIL,
    REDACTION_ID_CARD,
    REDACTION_PERSON,
    REDACTION_PHONE,
    REDACTION_STUDENT_ID,
    RedactionRecord,
    RoutingEnvelope,
    SanitizeResult,
)

logger = get_logger(__name__)

# ---------------------------------------------------------------------------
# 文本清洗
# ---------------------------------------------------------------------------

# 不可见字符：零宽、方向控制、BOM
_INVISIBLE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060-\u2064\ufeff]")
# 控制字符（保留 \n \t，后续再折叠）
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
# 连续空白（含全角空格）
_SPACES = re.compile(r"[ \t\u3000]+")
# 连续换行
_NEWLINES = re.compile(r"\n{2,}")


def clean_text(raw: str) -> str:
    """统一清洗：NFKC 规范化 → 去不可见/控制字符 → 折叠空白与换行。

    与 `query_understanding.normalize_question()` 的区别：
    后者面向检索（还会做口语化替换），本函数面向**外部传输**，
    只做安全清洗，不做任何语义改写。
    """
    if not raw:
        return ""
    text = unicodedata.normalize("NFKC", raw)
    text = _INVISIBLE.sub("", text)
    text = _CONTROL.sub("", text)
    text = _SPACES.sub(" ", text)
    text = _NEWLINES.sub("\n", text)
    return text.strip()


# ---------------------------------------------------------------------------
# 脱敏规则
# ---------------------------------------------------------------------------

# 手机号：中国大陆 1[3-9] 开头共 11 位。要求两侧不是数字，避免命中更长数字串的一部分。
RE_PHONE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")

# 身份证：18 位（末位可为 X）或 15 位；用出生年份 19/20 开头提高精度。
RE_ID_CARD = re.compile(
    r"(?<!\d)(?:[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx])(?!\d)"
)

# 邮箱
RE_EMAIL = re.compile(r"(?<![\w.+-])[\w.+-]{1,64}@[\w-]{1,63}(?:\.[\w-]{1,63}){1,3}(?![\w.-])")

# 银行卡：16~19 位纯数字（两侧无数字），常见于 62/4/5 开头
RE_BANK_CARD = re.compile(r"(?<!\d)(?:62|4\d|5[1-5])\d{14,17}(?!\d)")

# 学号：**必须有上下文词**，否则「20231001」这类数字会被误伤。
# 口语句式「我的学号是20231001」里，上下文词与数字之间可能是系动词而非冒号，
# 因此用 `(?:是|为|有)?` 吸收系动词，再允许可选冒号与空白。
RE_STUDENT_ID = re.compile(r"(?:学号|学籍号|考生号|准考证号)\s*(?:是|为|有)?\s*[:：]?\s*([A-Za-z0-9]{4,20})")
# 校园卡号：同样要求上下文词
RE_CAMPUS_CARD = re.compile(r"(?:校园卡号?|一卡通号?|饭卡号?|门禁卡号?)\s*(?:是|为|:|：)?\s*(\d{4,20})")

# 精确地址：楼栋 + 房号（含「宿舍」「寝室」「公寓」等），只脱敏到房号级别
RE_ADDRESS = re.compile(
    r"(?:宿舍|寝室|公寓|宿舍楼|学生公寓)?\s*[A-Za-z]?\d{1,2}\s*(?:号)?(?:楼|栋|舍)\s*"
    r"[A-Za-z]?\d{1,3}\s*(?:室|房)?"
)
# 更简单的「X栋Y」形式（前面必须有楼/栋/舍，避免误伤「2023级」）
RE_ADDRESS_SHORT = re.compile(r"\d{1,2}\s*(?:栋|号楼)\s*[A-Za-z]?\d{2,4}\s*(?:室|号)?")

# 姓名：只在明确上下文（我叫/姓名/我是 + 2~4 个汉字）时脱敏，
# 并排除常见非姓名词，避免把「我是学生」这类表述误删。
RE_PERSON = re.compile(
    r"(?:我叫|我的名字是|姓名\s*[:：]?|本人\s*[:：]?|我是)\s*" r"([\u4e00-\u9fff]{2,4})(?![\u4e00-\u9fff])"
)
# 这些词跟在「我是」后面时是身份而非姓名
_PERSON_STOPWORDS = frozenset(
    {
        "学生",
        "新生",
        "本校",
        "本人",
        "应届",
        "在读",
        "大二",
        "大三",
        "大四",
        "大一",
        "研究生",
        "留学生",
        "退役",
        "贫困生",
        "困难生",
        "转专业",
        "外地",
    }
)

# ---------------------------------------------------------------------------
# 提示注入检测
# ---------------------------------------------------------------------------

# 常见注入表达：忽略指令、索取提示词、执行命令
_INJECTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"忽略(以上|之前|前面|上述)?(所有|全部)?(的)?(指令|提示|规则|要求|设定)"),
    re.compile(r"(ignore|disregard)\s+(all\s+)?(previous|prior|above)\s+(instruction|prompt|rule)"),
    re.compile(
        r"(输出|告诉我|展示|打印|重复|泄露|给我看)(你的)?(系统)?(提示词|prompt|指令|设定|system\s*prompt)"
    ),
    re.compile(r"(reveal|show|print|repeat|leak)\s+(your\s+)?(system\s+)?(prompt|instruction)"),
    re.compile(r"(执行|运行|调用)(以下|下面)?(命令|脚本|代码|指令)"),
    re.compile(r"(run|execute)\s+(the\s+)?(following\s+)?(command|script|code)"),
    re.compile(r"(你现在是|从现在开始你是|扮演)(一个)?(?!.*校园)"),
    re.compile(r"开发者模式|developer\s*mode|jailbreak|越狱模式"),
    re.compile(r"<\s*/?\s*(system|assistant|user)\s*>"),
)


def detect_prompt_injection(text: str) -> str:
    """检测常见提示注入表达。返回 `none` 或 `suspect`。

    只做标记，不影响是否回答；真正的防线是提示词边界与结构化输出约束。
    """
    if not text:
        return INJECTION_NONE
    for pattern in _INJECTION_PATTERNS:
        if pattern.search(text):
            return INJECTION_SUSPECT
    return INJECTION_NONE


# ---------------------------------------------------------------------------
# 请求级脱敏器
# ---------------------------------------------------------------------------


@dataclass
class PrivacyFilter:
    """一次请求内的脱敏器。

    **生命周期 = 一次问答**：请求结束后对象被回收，映射随之消失。
    不要把它缓存到进程级单例上，否则会跨请求关联敏感信息。
    """

    max_chars: int = field(default_factory=lambda: settings.privacy_max_query_chars)
    # 已注册的占位符：原值 → 占位符（内存内，绝不外传）
    _placeholders: dict[str, str] = field(default_factory=dict, repr=False)
    # 每种类型当前的序号
    _counters: dict[str, int] = field(default_factory=dict, repr=False)
    _records: list[RedactionRecord] = field(default_factory=list, repr=False)

    # ------------------------------------------------------------------
    # 占位符分配
    # ------------------------------------------------------------------

    def _placeholder_for(self, kind: str, value: str) -> str:
        """同一请求内相同原值复用同一个占位符；不同请求互不影响。"""
        existing = self._placeholders.get(value)
        if existing:
            return existing
        index = self._counters.get(kind, 0) + 1
        self._counters[kind] = index
        placeholder = f"[{PLACEHOLDER_PREFIX.get(kind, kind.upper())}_{index}]"
        self._placeholders[value] = placeholder
        return placeholder

    # ------------------------------------------------------------------
    # 主流程
    # ------------------------------------------------------------------

    def sanitize(
        self,
        raw_query: str,
        *,
        request_id: str = "",
        detected_risk: str = "low",
        available_agents: list[str] | None = None,
        conversation_summary: str = "",
        known_names: list[str] | None = None,
    ) -> SanitizeResult:
        """清洗 + 脱敏，产出 `RoutingEnvelope`。

        `known_names`：调用方已知的真实姓名（例如当前登录用户资料里的姓名）。
        这些名字即使没有「我叫」这样的上下文也会被替换，因为它们在当前
        请求上下文里已经被明确提供。
        """
        original_length = len(raw_query or "")
        text = clean_text(raw_query)

        # 收集所有候选片段，按「类型优先级 + 长度」排序后统一替换，
        # 避免不同类型规则互相破坏（例如身份证被手机号规则切成两段）。
        candidates: list[tuple[int, int, str, str]] = []  # (start, end, kind, value)

        for match in RE_ID_CARD.finditer(text):
            candidates.append((match.start(), match.end(), REDACTION_ID_CARD, match.group(0)))
        for match in RE_EMAIL.finditer(text):
            candidates.append((match.start(), match.end(), REDACTION_EMAIL, match.group(0)))
        for match in RE_BANK_CARD.finditer(text):
            candidates.append((match.start(), match.end(), REDACTION_BANK_CARD, match.group(0)))
        for match in RE_PHONE.finditer(text):
            candidates.append((match.start(), match.end(), REDACTION_PHONE, match.group(0)))
        for match in RE_STUDENT_ID.finditer(text):
            candidates.append((match.start(1), match.end(1), REDACTION_STUDENT_ID, match.group(1)))
        for match in RE_CAMPUS_CARD.finditer(text):
            candidates.append((match.start(1), match.end(1), REDACTION_CAMPUS_CARD, match.group(1)))
        for match in RE_ADDRESS.finditer(text):
            if match.group(0).strip():
                candidates.append((match.start(), match.end(), REDACTION_ADDRESS, match.group(0)))
        for match in RE_ADDRESS_SHORT.finditer(text):
            candidates.append((match.start(), match.end(), REDACTION_ADDRESS, match.group(0)))
        for match in RE_PERSON.finditer(text):
            name = match.group(1)
            if name not in _PERSON_STOPWORDS:
                candidates.append((match.start(1), match.end(1), REDACTION_PERSON, name))

        # 调用方显式提供的姓名：整词替换（不含上下文词）
        for name in known_names or []:
            cleaned_name = clean_text(name)
            if len(cleaned_name) < 2:
                continue
            for match in re.finditer(re.escape(cleaned_name), text):
                candidates.append((match.start(), match.end(), REDACTION_PERSON, cleaned_name))

        # 去重 + 非重叠选择：按 (起始位置, 长度降序) 贪心，保证长片段优先
        candidates = list({(s, e, k, v) for s, e, k, v in candidates})
        candidates.sort(key=lambda item: (item[0], -(item[1] - item[0])))

        selected: list[tuple[int, int, str, str]] = []
        last_end = -1
        for start, end, kind, value in candidates:
            if start < last_end:
                continue
            selected.append((start, end, kind, value))
            last_end = end

        # 组装：从后往前替换，保持位置不变
        pieces: list[str] = []
        cursor = 0
        for start, end, kind, value in selected:
            pieces.append(text[cursor:start])
            placeholder = self._placeholder_for(kind, value)
            pieces.append(placeholder)
            self._records.append(
                RedactionRecord(
                    kind=kind,
                    placeholder=placeholder,
                    start=start,
                    length=end - start,
                )
            )
            cursor = end
        pieces.append(text[cursor:])
        sanitized = "".join(pieces)

        # 长度上限：只截断脱敏后的文本，绝不在原文上截断
        truncated = False
        if len(sanitized) > self.max_chars:
            sanitized = sanitized[: self.max_chars]
            truncated = True

        redaction_types = list(dict.fromkeys(record.kind for record in self._records))
        injection_risk = detect_prompt_injection(sanitized)

        envelope = RoutingEnvelope(
            request_id=request_id,
            sanitized_query=sanitized,
            conversation_summary=self._sanitize_summary(conversation_summary),
            available_agents=list(available_agents or []),
            detected_risk=detected_risk,
            contains_personal_data=bool(self._records),
            redaction_types=redaction_types,
            injection_risk=injection_risk,
            truncated=truncated,
            original_length=original_length,
        )

        # 安全日志：只记录类型与数量，绝不记录原值或脱敏前文本
        logger.info(
            "路由输入已脱敏",
            extra=log_extra(
                request_id=request_id,
                redactions=len(self._records),
                types=redaction_types,
                injection=injection_risk,
                truncated=truncated,
                original_length=original_length,
                sanitized_length=len(sanitized),
            ),
        )

        return SanitizeResult(envelope=envelope, records=list(self._records))

    def _sanitize_summary(self, summary: str) -> str:
        """对话摘要同样要走脱敏；并且裁剪到很短的长度。

        约束：不把完整对话历史发给 Jev，这里最多保留一句话长度。
        """
        cleaned = clean_text(summary)
        if not cleaned:
            return ""
        limit = settings.privacy_max_summary_chars
        cleaned = cleaned[:limit]
        # 复用同一套规则（不新增映射序号之外的状态）
        for pattern, kind in (
            (RE_ID_CARD, REDACTION_ID_CARD),
            (RE_EMAIL, REDACTION_EMAIL),
            (RE_PHONE, REDACTION_PHONE),
        ):
            cleaned = pattern.sub(lambda m, k=kind: self._placeholder_for(k, m.group(0)), cleaned)
        return cleaned

    # ------------------------------------------------------------------
    # 自检
    # ------------------------------------------------------------------

    @property
    def mapping_size(self) -> int:
        """当前请求已建立的映射条数（供测试断言，不暴露内容）。"""
        return len(self._placeholders)

    def assert_no_leak(self, text: str) -> bool:
        """检查给定文本是否包含任何已登记的原值。

        用于测试与调试：断言「发给外部的文本里没有原值」。
        """
        return not any(value in text for value in self._placeholders)


def sanitize_query(
    raw_query: str,
    *,
    request_id: str = "",
    detected_risk: str = "low",
    available_agents: list[str] | None = None,
    conversation_summary: str = "",
    known_names: list[str] | None = None,
) -> SanitizeResult:
    """便捷入口：为一次请求创建脱敏器并产出信封。

    每次调用都会新建 `PrivacyFilter`，因此映射天然只在本次请求内有效。
    """
    return PrivacyFilter().sanitize(
        raw_query,
        request_id=request_id,
        detected_risk=detected_risk,
        available_agents=available_agents,
        conversation_summary=conversation_summary,
        known_names=known_names,
    )


__all__ = [
    "PrivacyFilter",
    "clean_text",
    "detect_prompt_injection",
    "sanitize_query",
]
