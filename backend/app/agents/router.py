"""主控路由（主控智能体）：判断领域、复杂度与执行路径。

三级决策，逐级兜底，任何一级失败都不会让问答中断
----------------------------------------------------

1. **规则路由**（`plan_by_rules`）：复用阶段 4 的关键词投票结果，零成本、可测试；
2. **模型路由**（`plan_by_llm`）：让主控输出**严格结构化**的决策，
   使用 Pydantic `Literal` 约束智能体名称，非法名称直接校验失败；
3. **兜底路由**（`fallback_plan`）：模型输出无法解析或校验失败时，
   退回规则结果；规则也未识别出领域时，使用通用智能体承接并显式标注
   `fallback_used=True`，使前端与管理端能看到「这是兜底结果」。

结构化 Schema
-------------
`RouteDecisionSchema` 是主控唯一允许的输出契约。字段全部为受约束的枚举或长度受限的字符串，
因此模型无法输出自由文本、无法点名不存在的智能体、也无法超量下发子任务。

单领域与跨领域
--------------
- 单领域：只启动对应的一个专业智能体（`complexity=simple`，走快速路径）；
- 跨领域：按领域拆分下发子问题，多个专业智能体并行检索与作答，
  再进入结果整合（`complexity=complex`）。
"""

from __future__ import annotations

import json
import time
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.agents.domain_agents import (
    AGENT_ACADEMIC,
    AGENT_CAMPUS_LIFE,
    AGENT_LABELS,
    AGENT_PROFILES,
    AGENT_STUDENT_AFFAIRS,
    agent_for_domain,
)
from app.agents.errors import RouteFailedError
from app.agents.state import (
    COMPLEXITY_COMPLEX,
    COMPLEXITY_SIMPLE,
    ROUTE_SOURCE_FALLBACK,
    ROUTE_SOURCE_LLM,
    ROUTE_SOURCE_RULE,
    RouteDecision,
    RoutePlan,
)
from app.agents.state import RouteResult as _StateRouteResult
from app.core.config import settings
from app.core.logging import get_logger, log_extra
from app.models.qa import RiskLevel
from app.services.llm_client import ChatMessage, LLMClient, LLMError
from app.services.query_understanding import (
    DOMAIN_ACADEMIC,
    DOMAIN_CAMPUS_LIFE,
    DOMAIN_LABELS,
    DOMAIN_NOTICE,
    DOMAIN_SAFETY,
    DOMAIN_STUDENT_AFFAIRS,
    QueryUnderstanding,
    count_domain_hits,
    is_domain_keyword_match,
)

logger = get_logger(__name__)

AgentName = Literal[
    AGENT_ACADEMIC,
    AGENT_STUDENT_AFFAIRS,
    AGENT_CAMPUS_LIFE,
]
# 路由可选领域：**不含 common**——common 是跨智能体共享的检索分类，
# 不是路由目标（见 query_understanding.ROUTABLE_DOMAINS 的说明）。
DomainName = Literal[
    DOMAIN_ACADEMIC,
    DOMAIN_STUDENT_AFFAIRS,
    DOMAIN_CAMPUS_LIFE,
    DOMAIN_NOTICE,
    DOMAIN_SAFETY,
]

# 单个子问题的长度上限：防止模型把整段问题复制到每个子任务里
MAX_SUB_QUESTION_CHARS = 200
# 一次路由最多下发的智能体数量（同时受 agent_max_concurrency 限制）
MAX_PLANS = 3
# 次要领域（非主领域）至少需要命中多少个关键词，才认为它值得单独分派智能体。
# 取 2 是为了过滤掉「只因出现『材料』『申请』等通用词而命中」的伪跨领域。
_SECONDARY_DOMAIN_MIN_HITS = 2

# 高辨识度领域词：只要出现就说明该领域一定需要单独处理，不受命中数阈值限制。
# 依据是「归属唯一性」——「奖学金 / 报修 / 重修」这类词只会出现在一个部门的业务里，
# 而「材料 / 申请 / 办理」几乎所有办事指南都会写。
_SPECIFIC_DOMAIN_KEYWORDS: dict[str, tuple[str, ...]] = {
    DOMAIN_ACADEMIC: (
        "重修",
        "补考",
        "缓考",
        "成绩复核",
        "学分",
        "绩点",
        "学籍",
        "转专业",
        "毕业",
        "学位",
        "选课",
        "毕业资格",
        "毕业审核",
    ),
    DOMAIN_STUDENT_AFFAIRS: (
        "奖学金",
        "助学金",
        "励志",
        "困难认定",
        "家庭经济困难",
        "勤工助学",
        "评优",
        "评奖",
        "处分",
        "违纪",
        "申诉",
        "辅导员",
        "优秀学生",
        "优秀毕业生",
        "先进班级",
        "十佳大学生",
        "宣传品",
        "网络直播",
        "班级称谓",
        "学生社团",
        "学生档案",
        "军训",
        "学生证管理",
        "集体户口",
    ),
    DOMAIN_CAMPUS_LIFE: (
        "宿舍",
        "寝室",
        "报修",
        "调宿",
        "换宿",
        "门禁",
        "校园卡",
        "食堂",
        "后勤",
        "校园网",
        "校医院",
        "图书馆",
        "借阅",
        "体育场馆",
        "体育器材",
    ),
    DOMAIN_SAFETY: (
        "消防",
        "火灾",
        "灭火",
        "治安",
        "盗窃",
        "诈骗",
        "交通安全",
        "交通秩序",
        "自行车",
        "电动车",
        "信息安全",
        "网络安全",
        "大型活动",
        "安全防范",
        "保卫处",
        "疏散",
    ),
    DOMAIN_NOTICE: ("校历", "放假", "报到", "学生证", "盖章", "缴费", "注册", "证明"),
}


class AgentPlanSchema(BaseModel):
    """主控下发给单个领域智能体的子任务。"""

    model_config = ConfigDict(extra="forbid")

    agent: AgentName = Field(description="承接该子任务的领域智能体")
    sub_question: str = Field(
        min_length=2,
        max_length=MAX_SUB_QUESTION_CHARS,
        description="该智能体需要独立回答的子问题，必须自包含、不得改变原问题意图",
    )
    domains: list[DomainName] = Field(
        default_factory=list,
        max_length=2,
        description="该子任务涉及的领域分类",
    )


class RouteDecisionSchema(BaseModel):
    """主控的唯一输出契约（严格结构化）。"""

    model_config = ConfigDict(extra="forbid")

    domains: list[DomainName] = Field(
        min_length=1, max_length=4, description="问题涉及的校园事务领域，按主要程度排序"
    )
    primary_domain: DomainName = Field(description="最主要的领域")
    is_cross_domain: bool = Field(description="是否跨领域：涉及两个及以上互不包含的领域时为 true")
    complexity: Literal[COMPLEXITY_SIMPLE, COMPLEXITY_COMPLEX] = Field(
        description="simple 表示单领域简单问题，complex 表示需要多智能体协同"
    )
    risk_level: Literal[RiskLevel.LOW, RiskLevel.MEDIUM, RiskLevel.HIGH] = Field(
        default=RiskLevel.LOW, description="风险等级"
    )
    plans: list[AgentPlanSchema] = Field(
        min_length=1, max_length=MAX_PLANS, description="需要启动的领域智能体及其子任务"
    )
    reason: str = Field(
        default="",
        max_length=120,
        description="一句话说明路由依据（面向管理端展示，不写推理过程）",
    )


# 阶段 5.5：`RouteResult` 定义已上移到 `app.agents.state`（避免循环导入）。
# 这里重导出，保证 `from app.agents.router import RouteResult` 继续可用。
RouteResult = _StateRouteResult


# =============================================================================
# 规则路由
# =============================================================================


def primary_only_domains(understanding: QueryUnderstanding) -> list[str]:
    """过滤掉「只有个把泛化词命中」的次要领域，避免把单领域问题判成跨领域。

    背景（实测）：`notice` 领域的关键词里包含「申请」「材料」这类通用词，
    于是「国家励志奖学金的申请条件和所需材料是什么？」会被判成
    `student_affairs + notice` 两个领域，进而启动两个智能体并进入结果整合——
    本来一个智能体就能回答的问题被当成跨领域处理。

    规则：
    1. 保留命中数最多的主领域；
    2. 其余领域在下列任一条件下保留：
       - 命中数达到 `_SECONDARY_DOMAIN_MIN_HITS`；或
       - 命中了一个高辨识度领域词（见 `_SPECIFIC_DOMAIN_KEYWORDS`）；
    3. 若某次要领域与主领域属于**同一个智能体**（如 academic 与 notice），
       一律保留——它们最终会合并成一个子任务，不会增加开销。

    注意：本过滤只作用于**路由**。问题理解结果（`understanding.domains`）原样保留，
    因为它同时被检索层用作类别过滤，改动会影响召回。
    """
    domains = list(understanding.domains)
    if len(domains) <= 1:
        return domains

    text = understanding.normalized_query or understanding.raw_query
    hits = count_domain_hits(text)
    best = max(hits.get(item, 0) for item in domains)

    kept: list[str] = []
    for index, domain in enumerate(domains):
        if index == 0:
            kept.append(domain)
            continue
        if agent_for_domain(domain) in {agent_for_domain(item) for item in kept}:
            kept.append(domain)
            continue

        specific = [
            word
            for word in _SPECIFIC_DOMAIN_KEYWORDS.get(domain, ())
            if is_domain_keyword_match(domain, word, text)
        ]
        if hits.get(domain, 0) >= _SECONDARY_DOMAIN_MIN_HITS or specific:
            kept.append(domain)
            continue

        logger.info(
            "次要领域命中过少且无高辨识度词，已按单领域处理",
            extra=log_extra(domain=domain, hits=hits.get(domain, 0), primary_hits=best),
        )
    return kept


def _plan_for_domain(domain: str, question: str) -> RoutePlan:
    """按领域构造单个子任务（保留给按领域逐条下发的场景使用）。"""
    agent = agent_for_domain(domain)
    return RoutePlan(agent=agent, sub_question=question[:MAX_SUB_QUESTION_CHARS], domains=[domain])


def plan_by_rules(understanding: QueryUnderstanding) -> RouteDecision:
    """基于问题理解结果构造路由决策。

    规则：
    - 命中 1 个领域 → 启动该领域智能体，simple；
    - 命中 ≥2 个**有实质依据**的领域 → 每个领域一个智能体，complex；
    - 未命中领域 → 通用智能体（教务，覆盖通知与办事指南），simple。
    """
    question = understanding.normalized_query or understanding.raw_query
    domains = primary_only_domains(understanding)

    if not domains:
        return RouteDecision(
            domains=[],
            primary_domain=None,
            is_cross_domain=False,
            complexity=COMPLEXITY_SIMPLE,
            risk_level=understanding.risk_level,
            plans=[RoutePlan(agent=AGENT_ACADEMIC, sub_question=question, domains=[])],
            source=ROUTE_SOURCE_RULE,
            confidence=0.3,
            reason="未识别到明确领域，交由通用智能体按全库生效资料检索",
        )

    # 同一智能体覆盖多个领域时（如 academic + notice），合并为一个子任务，避免重复检索
    ordered_agents: list[str] = []
    for domain in domains:
        agent = agent_for_domain(domain)
        if agent not in ordered_agents:
            ordered_agents.append(agent)

    plans = [
        RoutePlan(
            agent=agent,
            sub_question=question[:MAX_SUB_QUESTION_CHARS],
            domains=[item for item in domains if agent_for_domain(item) == agent],
        )
        for agent in ordered_agents[:MAX_PLANS]
    ]

    cross_domain = len(plans) > 1
    return RouteDecision(
        domains=domains,
        primary_domain=domains[0],
        is_cross_domain=cross_domain,
        complexity=COMPLEXITY_COMPLEX if cross_domain else COMPLEXITY_SIMPLE,
        risk_level=understanding.risk_level,
        plans=plans,
        source=ROUTE_SOURCE_RULE,
        confidence=min(0.9, 0.5 + 0.15 * len(understanding.matched_keywords)),
        reason=(
            f"命中领域：{'、'.join(DOMAIN_LABELS.get(item, item) for item in domains)}"
            if cross_domain
            else f"单一领域：{DOMAIN_LABELS.get(domains[0], domains[0])}"
        ),
    )


def fallback_plan(understanding: QueryUnderstanding, *, reason: str) -> RouteDecision:
    """兜底路由：规则结果可用时沿用，否则用通用智能体承接。"""
    decision = plan_by_rules(understanding)
    decision.source = ROUTE_SOURCE_FALLBACK
    decision.fallback_used = True
    decision.confidence = min(decision.confidence, 0.3)
    decision.reason = reason[:120]
    return decision


# =============================================================================
# 模型路由
# =============================================================================

_ROUTER_SYSTEM_PROMPT = """你是高校「面向校园事务的可溯源多智能体问答系统设计与实现」的主控路由模块，负责把学生问题分派给领域智能体。

可用的领域智能体只有三个：
- academic（教务智能体）：课程、选课、重修、考试、成绩、学籍、毕业学位，以及校级通知与办事指南（开具证明、盖章等）；
- student_affairs（学生事务智能体）：奖学金、助学金、困难认定、评优评先、违纪处分、申诉；
- campus_life（校园生活智能体）：宿舍住宿、报修、调宿、校园卡、食堂、网络与后勤服务，
  以及消防、治安、交通、信息安全、自行车、大型群众性活动、安全防范须知等安全类问题。

领域分类取值只能是：academic、student_affairs、campus_life、notice、safety。
注意：
- 安全类问题使用 safety 领域，但仍分派给 campus_life 智能体；
- 学生管理规定等跨部门通用的学生制度不属于任何单一领域，请在上述取值中选择最贴近的一个，
  不要臆造新领域。

判断规则：
1. 问题只涉及一个领域时，is_cross_domain=false、complexity="simple"，只下发一个 plan；
2. 问题同时涉及两个及以上**不同归口部门**的事项时（例如「重修报名会不会影响奖学金评定」
   同时涉及教务处与学生工作处），is_cross_domain=true、complexity="complex"，
   每个领域各下发一个 plan；
3. **办事材料与办理入口同样是一个独立事项**：如果问题既问「怎么做」又问
   「要交什么材料 / 去哪里办 / 什么时候截止」，且材料与时限属于教务通知或办事指南范畴，
   应当同时分派 academic（承载通知与办事指南）；
4. 每个 plan 的 sub_question 必须自包含：只写该智能体需要回答的部分，
   可以补齐主谓，但**不得改变原问题的意图，不得加入原问题没有的条件**；
5. 不要回答问题，不要给出结论，只做分派；
6. risk_level：涉及「我能不能/我是否」等个人资格判定为 high；涉及时限、逾期、申诉复核为 medium；其余为 low；
7. reason 用一句话说明分派依据，不超过 60 字，不要写推理过程。

只输出 JSON，结构如下（不要输出任何其他内容）：
{
  "domains": ["academic"],
  "primary_domain": "academic",
  "is_cross_domain": false,
  "complexity": "simple",
  "risk_level": "low",
  "plans": [{"agent": "academic", "sub_question": "……", "domains": ["academic"]}],
  "reason": "单一领域：教务与学籍"
}"""


def _decode_json_object(content: str) -> dict:
    """从模型输出中提取 JSON 对象。

    兼容 ```json 代码块与前后夹杂说明文字的情况，但仍要求最终是一个 JSON 对象。
    """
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
            raise RouteFailedError("主控未返回 JSON 结构", raw_reason="no_json_object") from None
        try:
            parsed = json.loads(text[start : end + 1])
        except json.JSONDecodeError as exc:
            raise RouteFailedError("主控返回的 JSON 无法解析", raw_reason=exc.msg) from exc

    if not isinstance(parsed, dict):
        raise RouteFailedError("主控返回的 JSON 不是对象", raw_reason=type(parsed).__name__)
    return parsed


def parse_route_payload(content: str) -> RouteDecisionSchema:
    """解析并校验主控输出；任何不合法都抛 RouteFailedError。"""
    payload = _decode_json_object(content)
    try:
        return RouteDecisionSchema.model_validate(payload)
    except ValidationError as exc:
        # 只保留字段级错误摘要，不保留模型原文
        summary = "; ".join(
            f"{'.'.join(str(part) for part in item['loc'])}: {item['msg']}" for item in exc.errors()[:4]
        )
        raise RouteFailedError("主控输出不符合结构化 Schema", raw_reason=summary) from exc


def llm_route(
    understanding: QueryUnderstanding,
    client: LLMClient,
    *,
    timeout: int = 25,
    sanitized_query: str | None = None,
) -> RouteDecision:
    """调用主控模型生成结构化路由决策。失败时抛 RouteFailedError。

    `sanitized_query`（阶段 5.5）：面向外部模型的文本必须使用**脱敏后**的版本。
    不传时退回 `understanding.normalized_query`，保持阶段 5 的原有行为，
    既有调用方与测试无需改动。
    """
    question = sanitized_query or understanding.normalized_query or understanding.raw_query
    domain_hint = "、".join(DOMAIN_LABELS.get(item, item) for item in understanding.domains) or "未识别"

    started = time.perf_counter()
    try:
        result = client.chat(
            [
                ChatMessage(role="system", content=_ROUTER_SYSTEM_PROMPT),
                ChatMessage(
                    role="user",
                    content=(
                        f"学生问题：{question}\n" f"关键词初判领域：{domain_hint}\n" f"请输出路由 JSON。"
                    ),
                ),
            ],
            temperature=0.0,
            max_tokens=600,
            json_object=True,
            timeout=timeout,
        )
    except LLMError as exc:
        raise RouteFailedError(f"主控模型调用失败：{exc}", raw_reason="llm_error") from exc

    elapsed_ms = int((time.perf_counter() - started) * 1000)
    schema = parse_route_payload(result.content)

    plans = [
        RoutePlan(
            agent=item.agent,
            sub_question=item.sub_question.strip()[:MAX_SUB_QUESTION_CHARS],
            domains=list(item.domains),
        )
        for item in schema.plans
    ]

    # 主控可能把同一智能体重复下发：合并，子问题保留第一条
    merged: dict[str, RoutePlan] = {}
    for plan in plans:
        if plan.agent not in merged:
            merged[plan.agent] = plan
    plans = list(merged.values())[:MAX_PLANS]

    # 一致性修正：跨领域必须真的落到多个智能体；单计划时不能标记为跨领域
    cross_domain = bool(schema.is_cross_domain) and len(plans) > 1
    for plan in plans:
        if not plan.domains:
            plan.domains = list(AGENT_PROFILES[plan.agent].domains[:1])

    return RouteDecision(
        domains=list(schema.domains),
        primary_domain=schema.primary_domain,
        is_cross_domain=cross_domain,
        complexity=COMPLEXITY_COMPLEX if cross_domain else COMPLEXITY_SIMPLE,
        risk_level=schema.risk_level,
        plans=plans,
        source=ROUTE_SOURCE_LLM,
        confidence=0.85 if cross_domain else 0.8,
        reason=schema.reason.strip() or "主控模型判定",
        elapsed_ms=elapsed_ms,
    )


# =============================================================================
# 对外入口
# =============================================================================


def route(
    understanding: QueryUnderstanding,
    *,
    client: LLMClient | None = None,
    use_llm: bool = True,
) -> RouteResult:
    """执行路由：规则 → 模型 → 兜底。

    永远返回一个可执行的决策（`plans` 非空），不会因为路由失败让问答中断；
    失败信息通过 `degraded` / `degraded_reason` 与 `fallback_used` 暴露。
    """
    started = time.perf_counter()
    rule_decision = plan_by_rules(understanding)

    if not use_llm or client is None or not client.is_configured:
        rule_decision.elapsed_ms = int((time.perf_counter() - started) * 1000)
        return RouteResult(decision=rule_decision, source=rule_decision.source)

    try:
        decision = llm_route(understanding, client)
    except RouteFailedError as exc:
        logger.warning(
            "主控路由失败，退回规则路由",
            extra=log_extra(reason=str(exc), detail=exc.raw_reason),
        )
        decision = fallback_plan(understanding, reason=f"主控输出不可用，已按关键词规则分派：{exc}")
        decision.elapsed_ms = int((time.perf_counter() - started) * 1000)
        return RouteResult(
            decision=decision,
            fallback_used=True,
            source=ROUTE_SOURCE_FALLBACK,
            degraded=True,
            degraded_reason=str(exc),
        )

    decision.elapsed_ms = int((time.perf_counter() - started) * 1000)

    # 主控漏判跨领域时补全（规则取并集兜底）。
    #
    # 实测问题：主控把「成绩复核期间如果课程需要重修，报名时间和材料怎么安排？」
    # 判成单领域（只分派教务），但该问题同时涉及教务与办事指南，回答只覆盖了一半。
    # 单领域判定的假阴性代价明显高于假阳性（多启动一个智能体只是多一次检索+生成），
    # 因此规则识别到多领域而主控只给一个计划时，按并集补齐缺失的智能体。
    merged = reconcile_cross_domain(decision, rule_decision)
    if merged is not None:
        logger.info(
            "主控漏判跨领域，已按规则补齐智能体",
            extra=log_extra(
                llm_agents=decision.agents,
                rule_agents=rule_decision.agents,
                merged_agents=merged.agents,
                domains=merged.domains,
            ),
        )
        decision = merged

    return RouteResult(decision=decision, source=ROUTE_SOURCE_LLM)


def reconcile_cross_domain(decision: RouteDecision, rule_decision: RouteDecision) -> RouteDecision | None:
    """把主控的单领域决策补全为跨领域决策；无需补全时返回 None。

    仅在下列条件同时满足时补全：
    1. 主控判定为非跨领域；
    2. 规则判定为跨领域（关键词命中多个互斥领域）；
    3. 规则给出的智能体中有主控未分派的。

    补全后的子问题沿用主控结果，缺失的智能体使用规则构造的子问题，
    因此不会改变原有语义，只是把「没答的部分」补上。
    """
    if decision.is_cross_domain or not rule_decision.is_cross_domain:
        return None

    missing = [plan for plan in rule_decision.plans if plan.agent not in decision.agents]
    if not missing:
        return None

    plans = [*decision.plans, *missing][:MAX_PLANS]
    domains = list(dict.fromkeys([*decision.domains, *rule_decision.domains]))
    return RouteDecision(
        domains=domains,
        primary_domain=decision.primary_domain,
        is_cross_domain=len(plans) > 1,
        complexity=COMPLEXITY_COMPLEX if len(plans) > 1 else COMPLEXITY_SIMPLE,
        risk_level=decision.risk_level,
        plans=plans,
        source=decision.source,
        confidence=min(decision.confidence, 0.7),
        reason=f"{decision.reason}；规则补充识别到跨领域，已追加分派：{'、'.join(AGENT_LABELS.get(item.agent, item.agent) for item in missing)}",
        fallback_used=decision.fallback_used,
        elapsed_ms=decision.elapsed_ms,
    )


def should_use_fast_path(decision: RouteDecision, *, enabled: bool | None = None) -> bool:
    """是否走快速路径（不启动多智能体协同）。

    满足全部条件才走快速路径：
    1. 配置允许（AGENT_SIMPLE_PATH_ENABLED）；
    2. 非跨领域；
    3. 只下发了一个专业智能体；
    4. 风险等级不为 high —— 高风险问题需要核验环节更严格地把关。
    """
    allowed = settings.agent_simple_path_enabled if enabled is None else enabled
    if not allowed:
        return False
    if decision.is_cross_domain or len(decision.plans) != 1:
        return False
    return decision.risk_level != RiskLevel.HIGH


def is_clear_single_domain(understanding: QueryUnderstanding, *, enabled: bool | None = None) -> bool:
    """仅对明确、低风险的单部门问题跳过模型改写与外部路由。"""
    decision = plan_by_rules(understanding)
    if not should_use_fast_path(decision, enabled=enabled) or understanding.risk_level != RiskLevel.LOW:
        return False
    if not decision.domains:  # 领域未知时仍让原路由器判断
        return False
    question = understanding.normalized_query or understanding.raw_query
    if any(word in question for word in ("影响", "冲突", "同时", "兼得", "关联", "分别", "各自", "先后")):
        return False
    return any(
        is_domain_keyword_match(domain, word, question)
        for domain in decision.domains
        for word in _SPECIFIC_DOMAIN_KEYWORDS.get(domain, ())
    )
