"""专业领域智能体：教务、学生事务、校园生活。

每个智能体由三部分构成：

1. **工具**：`KnowledgeTool`，分类白名单在构造时固定，智能体无法越权检索；
2. **提示词**：领域约束 + 统一的「只依据证据」规则（见 `app.services.prompts`）；
3. **执行**：先检索，再由领域提示词生成该领域的局部分节内容。

协同约定
--------
- 单领域问题：智能体按问题需要产出回答，只保留有依据的相关小节；
- 跨领域问题：每个智能体产出**本领域分节内容**（结论/条件/步骤/材料/时间地点/注意事项），
  由结果整合器合并，避免多个智能体各自输出一份完整回答导致重复与冲突。

隐私约定
--------
智能体从不记录或返回模型隐藏推理内容，只保留最终文本与过程元数据。
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field

from app.agents.errors import AgentExecutionError
from app.agents.state import NODE_ACADEMIC, NODE_CAMPUS_LIFE, NODE_STUDENT_AFFAIRS, RetrievedDocRef
from app.agents.tools import KnowledgeTool, ScopeViolationError
from app.core.config import settings
from app.core.logging import get_logger, log_extra
from app.models.qa import EvidenceStatus
from app.services.llm_client import ChatMessage, LLMClient, LLMError
from app.services.prompts import (
    SECTION_CONCLUSION,
    SECTION_CONDITIONS,
    SECTION_MATERIALS,
    SECTION_RISKS,
    SECTION_STEPS,
    SECTION_TIME_PLACE,
    build_agent_section_messages,
    build_answer_messages,
    hits_to_evidence,
)
from app.services.query_understanding import (
    DOMAIN_ACADEMIC,
    DOMAIN_CAMPUS_LIFE,
    DOMAIN_COMMON,
    DOMAIN_NOTICE,
    DOMAIN_SAFETY,
    DOMAIN_STUDENT_AFFAIRS,
    QueryUnderstanding,
)
from app.services.retrieval_service import RetrievalFilters
from app.vector.store import MilvusStore

logger = get_logger(__name__)

# 智能体名称（对外展示与落库使用，保持英文标识便于程序判断）
AGENT_ACADEMIC = "academic"
AGENT_STUDENT_AFFAIRS = "student_affairs"
AGENT_CAMPUS_LIFE = "campus_life"


@dataclass(frozen=True)
class AgentProfile:
    """智能体的静态定义。"""

    name: str
    label: str
    node: str
    scope: list[str]
    scope_label: str
    domains: list[str]
    status_message: str
    description: str


AGENT_PROFILES: dict[str, AgentProfile] = {
    AGENT_ACADEMIC: AgentProfile(
        name=AGENT_ACADEMIC,
        label="教务智能体",
        node=NODE_ACADEMIC,
        scope=[DOMAIN_ACADEMIC, DOMAIN_NOTICE, DOMAIN_COMMON],
        scope_label="教务与学籍、通知与办事指南、学生通用制度",
        domains=[DOMAIN_ACADEMIC, DOMAIN_NOTICE],
        status_message="正在检索教务资料",
        description=(
            "负责课程、考试、成绩、学籍、毕业学位、校级通知办事指南，" "以及跨领域通用的学生管理制度类问题。"
        ),
    ),
    AGENT_STUDENT_AFFAIRS: AgentProfile(
        name=AGENT_STUDENT_AFFAIRS,
        label="学生事务智能体",
        node=NODE_STUDENT_AFFAIRS,
        scope=[DOMAIN_STUDENT_AFFAIRS, DOMAIN_COMMON],
        scope_label="奖助与评优、学生通用制度",
        domains=[DOMAIN_STUDENT_AFFAIRS],
        status_message="正在检索学生事务资料",
        description=(
            "负责奖学金、助学金、困难认定、评优评先、违纪处分、申诉，" "以及跨领域通用的学生管理制度类问题。"
        ),
    ),
    AGENT_CAMPUS_LIFE: AgentProfile(
        name=AGENT_CAMPUS_LIFE,
        label="校园生活智能体",
        node=NODE_CAMPUS_LIFE,
        scope=[DOMAIN_CAMPUS_LIFE, DOMAIN_SAFETY, DOMAIN_COMMON],
        scope_label="宿舍与后勤、安全与防范、学生通用制度",
        # safety 在路由上归入本智能体（阶段 5.6 不新增智能体）
        domains=[DOMAIN_CAMPUS_LIFE, DOMAIN_SAFETY],
        status_message="正在检索校园生活与安全资料",
        description=(
            "负责宿舍住宿、报修、调宿、校园卡、食堂、网络与后勤服务，"
            "以及消防、治安、交通、信息安全、大型活动等安全防范类问题。"
        ),
    ),
}

AGENT_LABELS: dict[str, str] = {key: item.label for key, item in AGENT_PROFILES.items()}


def agent_for_domain(domain: str) -> str:
    """领域 → 智能体名称。未识别领域时归入教务智能体（通知与办事指南覆盖面最广）。

    说明：`common` 是**共享检索分类**，不属于任何智能体的 `domains`，
    因此传入 `common` 会走兜底分支。路由层不会把 `common` 当作领域下发
    （见 `query_understanding.ROUTABLE_DOMAINS`）。
    """
    for name, profile in AGENT_PROFILES.items():
        if domain in profile.domains:
            return name
    return AGENT_ACADEMIC


def build_tool(agent: str, *, store: MilvusStore | None = None) -> KnowledgeTool:
    """为智能体构造受限检索工具。"""
    profile = AGENT_PROFILES[agent]
    return KnowledgeTool(
        scope=list(profile.scope),
        scope_label=profile.scope_label,
        owner=profile.label,
        store=store,
    )


@dataclass
class AgentOutcome:
    """一次智能体执行的完整结果。"""

    agent: str
    label: str
    node: str
    sub_question: str
    status: str = "succeeded"  # succeeded / degraded / failed
    hits: list = field(default_factory=list)
    documents: list[RetrievedDocRef] = field(default_factory=list)
    evidence_status: str = EvidenceStatus.INSUFFICIENT
    evidence_note: str = ""
    answer: str = ""
    sections: dict[str, str] = field(default_factory=dict)
    retrieval_ms: int = 0
    generation_ms: int = 0
    llm_calls: int = 0
    detail: str = ""


# 分节解析：与阶段 4 的回答解析保持一致的行为，但只用于领域分节输出
_SECTION_HEADINGS = (
    SECTION_CONCLUSION,
    SECTION_CONDITIONS,
    SECTION_STEPS,
    SECTION_MATERIALS,
    SECTION_TIME_PLACE,
    SECTION_RISKS,
)


def parse_agent_sections(text: str) -> dict[str, str]:
    """把领域智能体的输出解析为六个分节。

    容忍标题不带 `###`、全角冒号、标题后换行等差异。
    空白类必须排除换行（用 `[ \\t]` 而不是 `\\s`），否则会跨行贪婪匹配。
    """
    result = {name: "" for name in _SECTION_HEADINGS}
    if not text.strip():
        return result

    heading_only = re.compile(
        r"^[# \t]*(?:" + "|".join(re.escape(item) for item in _SECTION_HEADINGS) + r")[# \t]*$",
        re.MULTILINE,
    )
    inline_heading = re.compile(
        r"^[# \t]*(" + "|".join(re.escape(item) for item in _SECTION_HEADINGS) + r")[ \t]*[:：][ \t]*",
        re.MULTILINE,
    )

    found: list[tuple[int, str, int]] = []
    for match in inline_heading.finditer(text):
        found.append((match.start(), match.group(1), match.end()))
    for match in heading_only.finditer(text):
        heading_text = match.group(0).strip("# \t")
        if heading_text in result and not any(item[0] == match.start() for item in found):
            found.append((match.start(), heading_text, match.end()))

    if not found:
        # 模型未按格式输出：整体作为结论，避免信息丢失
        result[SECTION_CONCLUSION] = text.strip()
        return result

    found.sort(key=lambda item: item[0])
    for index, (_start, heading_text, content_start) in enumerate(found):
        end = found[index + 1][0] if index + 1 < len(found) else len(text)
        body = text[content_start:end].lstrip(" \t:：").strip()
        if heading_text in result:
            result[heading_text] = body
    return result


class DomainAgent:
    """专业领域智能体。"""

    def __init__(
        self,
        agent: str,
        *,
        client: LLMClient,
        store: MilvusStore | None = None,
        tool: KnowledgeTool | None = None,
    ) -> None:
        if agent not in AGENT_PROFILES:
            raise KeyError(f"未知的智能体：{agent}")
        self.profile = AGENT_PROFILES[agent]
        self.agent = agent
        self.client = client
        self.tool = tool or build_tool(agent, store=store)

    # ------------------------------------------------------------------
    # 属性
    # ------------------------------------------------------------------

    @property
    def label(self) -> str:
        return self.profile.label

    @property
    def node(self) -> str:
        return self.profile.node

    @property
    def scope(self) -> list[str]:
        return list(self.profile.scope)

    def describe(self) -> dict:
        return {
            "agent": self.agent,
            "label": self.profile.label,
            "node": self.profile.node,
            "description": self.profile.description,
            "scope": self.scope,
            "scope_label": self.profile.scope_label,
            "status_message": self.profile.status_message,
        }

    # ------------------------------------------------------------------
    # 检索
    # ------------------------------------------------------------------

    def retrieve(
        self,
        question: str,
        *,
        understanding: QueryUnderstanding,
        base_filters: RetrievalFilters | None = None,
        top_k: int | None = None,
    ):
        """在授权分类内检索。返回工具结果（含证据判定与命中列表）。"""
        try:
            return self.tool.search(
                question,
                understanding=understanding,
                base_filters=base_filters,
                top_k=top_k,
            )
        except ScopeViolationError as exc:
            raise AgentExecutionError(self.label, str(exc)) from exc

    # ------------------------------------------------------------------
    # 生成
    # ------------------------------------------------------------------

    def generate(
        self,
        *,
        question: str,
        hits: list,
        evidence_status: str,
        risk_level: str,
        history: list[tuple[str, str]] | None = None,
        cross_domain: bool = False,
        domain_summary: str | None = None,
    ) -> tuple[str, int]:
        """生成回答文本。返回 (文本, 模型调用次数)。

        跨领域时不带完整对话历史：历史里可能有其他领域的结论，
        带入会造成领域间结论相互污染；跨领域的历史理解交给整合环节处理。
        """
        evidence = hits_to_evidence(hits)
        if cross_domain:
            messages = build_agent_section_messages(
                question=question,
                evidence=evidence,
                evidence_status=evidence_status,
                domain_label=self.profile.scope_label,
                domain_summary=domain_summary,
            )
        else:
            messages, _ = build_answer_messages(
                question=question,
                evidence=evidence,
                evidence_status=evidence_status,
                risk_level=risk_level,
                domain_label=self.profile.scope_label,
                history=history,
            )

        started = time.perf_counter()
        try:
            result = self.client.chat([ChatMessage(role=role, content=content) for role, content in messages])
        except LLMError as exc:
            raise AgentExecutionError(self.label, f"生成失败：{exc}") from exc

        elapsed_ms = int((time.perf_counter() - started) * 1000)
        text = (result.content or "").strip()
        if not text:
            raise AgentExecutionError(self.label, "模型返回内容为空")

        logger.info(
            "领域智能体生成完成",
            extra=log_extra(
                agent=self.agent,
                domain=self.profile.scope_label,
                cross_domain=cross_domain,
                evidence=evidence_status,
                elapsed_ms=elapsed_ms,
            ),
        )
        return text, 1


def build_agents(
    names: list[str], *, client: LLMClient, store: MilvusStore | None = None
) -> list[DomainAgent]:
    """按名称批量构造智能体（保持传入顺序，去重）。"""
    result: list[DomainAgent] = []
    seen: set[str] = set()
    for name in names:
        if name in seen or name not in AGENT_PROFILES:
            continue
        seen.add(name)
        result.append(DomainAgent(name, client=client, store=store))
    return result


def all_agents(*, client: LLMClient, store: MilvusStore | None = None) -> list[DomainAgent]:
    """构造全部专业智能体（供自检接口展示授权范围）。"""
    return build_agents(list(AGENT_PROFILES.keys()), client=client, store=store)


def max_evidence_chars() -> int:
    """证据字符预算：智能体提示词不得超过配置上限。"""
    return max(2000, settings.agent_max_input_chars // 2)
