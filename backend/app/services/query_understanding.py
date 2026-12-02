"""问题理解：规范化、口语化映射、意图识别、风险判断与查询改写。

设计原则：
1. **规则优先，模型增强**：先用确定性规则做规范化与领域/风险判定（快、零成本、可测试），
   再用模型做查询改写（可选）。模型不可用或超时不影响主流程，会退回规则改写结果。
2. **不臆造政策**：改写只做同义扩展与关键词补全，不引入任何新的政策事实。
3. **风险识别**：涉及个人成绩、处分、资助资格、审批结果的提问标记为 high 风险，
   由提示词要求模型不替代学校作出决定。
"""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass, field

from app.core.logging import get_logger, log_extra
from app.models.qa import RiskLevel
from app.services.llm_client import ChatMessage, LLMClient, LLMError

logger = get_logger(__name__)

# 业务领域（与 documents.category 及领域智能体对应）
DOMAIN_ACADEMIC = "academic"
DOMAIN_STUDENT_AFFAIRS = "student_affairs"
DOMAIN_CAMPUS_LIFE = "campus_life"
DOMAIN_NOTICE = "notice"
# 阶段 5.6 新增两个**知识分类**：
# - safety：信息安全、治安、交通、消防、大型活动与安全防范须知，
#   在路由上归入校园生活智能体（不新增智能体），因此它是可路由领域；
# - common：跨教务/学生事务/校园生活通用的学生制度，
#   **只是检索分类，不是路由目标**——三个智能体都能检索它，
#   路由与 Jev 判定都不会产出该领域。
DOMAIN_SAFETY = "safety"
DOMAIN_COMMON = "common"

DOMAIN_LABELS = {
    DOMAIN_ACADEMIC: "教务与学籍",
    DOMAIN_STUDENT_AFFAIRS: "奖助与评优",
    DOMAIN_CAMPUS_LIFE: "宿舍与后勤",
    DOMAIN_NOTICE: "通知与办事指南",
    DOMAIN_SAFETY: "安全与防范",
    DOMAIN_COMMON: "学生通用制度",
}

#: 知识库分类全集（与 `document_service.CATEGORY_CHOICES` 一致）
ALL_CATEGORIES: tuple[str, ...] = (
    DOMAIN_ACADEMIC,
    DOMAIN_STUDENT_AFFAIRS,
    DOMAIN_CAMPUS_LIFE,
    DOMAIN_NOTICE,
    DOMAIN_SAFETY,
    DOMAIN_COMMON,
)

#: 可以作为**路由目标**的领域。`common` 不在其中：它是共享检索分类。
ROUTABLE_DOMAINS: tuple[str, ...] = (
    DOMAIN_ACADEMIC,
    DOMAIN_STUDENT_AFFAIRS,
    DOMAIN_CAMPUS_LIFE,
    DOMAIN_NOTICE,
    DOMAIN_SAFETY,
)

#: 跨智能体共享的检索分类（当前只有 common）
SHARED_DOMAINS: tuple[str, ...] = (DOMAIN_COMMON,)

# 各领域的识别关键词（命中即投票）
_DOMAIN_KEYWORDS: dict[str, tuple[str, ...]] = {
    DOMAIN_ACADEMIC: (
        "课程",
        "选课",
        "重修",
        "补考",
        "缓考",
        "考试",
        "成绩",
        "学分",
        "绩点",
        "学籍",
        "转专业",
        "休学",
        "复学",
        "退学",
        "毕业",
        "学位",
        "论文",
        "答辩",
        "培养方案",
        "教务处",
        "教学计划",
        "考试安排",
        "成绩复核",
        "免修",
        "辅修",
        "双学位",
    ),
    DOMAIN_STUDENT_AFFAIRS: (
        "奖学金",
        "助学金",
        "励志",
        "国家奖学金",
        "评优",
        "评奖",
        "困难认定",
        "家庭经济",
        "资助",
        "贷款",
        "勤工助学",
        "补助",
        "处分",
        "违纪",
        "申诉",
        "请假",
        "考勤",
        "学生工作处",
        "辅导员",
        "综合素质",
        "德育",
        "评先",
        "贫困",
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
        "户口",
    ),
    DOMAIN_CAMPUS_LIFE: (
        "宿舍",
        "寝室",
        "住宿",
        "调宿",
        "换宿",
        "报修",
        "水电",
        "门禁",
        "晚归",
        "校园卡",
        "食堂",
        "后勤",
        "网络",
        "校园网",
        "快递",
        "医疗",
        "校医院",
        "体育馆",
        "图书馆座位",
        "图书馆",
        "借阅",
        "体育场馆",
        "体育器材",
        "停车",
        "物业",
        "热水",
        "空调",
    ),
    DOMAIN_NOTICE: (
        "通知",
        "公告",
        "校历",
        "放假",
        "开学",
        "报到",
        "证明",
        "盖章",
        "学生证",
        "办事指南",
        "流程",
        "材料",
        "办理",
        "申请入口",
        "系统入口",
        "学费",
        "缴费",
        "注册",
        "党组织",
    ),
    # 安全与防范（归入校园生活智能体）。
    # 关键词要求「归属唯一」：只在与安全保卫直接相关的表述上命中，
    # 避免把「图书馆座位预约」这类普通后勤问题误判为安全领域。
    DOMAIN_SAFETY: (
        "消防",
        "火灾",
        "起火",
        "灭火",
        "火警",
        "疏散",
        "逃生",
        "用电安全",
        "违章电器",
        "治安",
        "盗窃",
        "被盗",
        "诈骗",
        "被骗",
        "打架",
        "斗殴",
        "传销",
        "毒品",
        "校园秩序",
        "交通安全",
        "交通秩序",
        "交通事故",
        "电动车",
        "自行车",
        "骑行",
        "违停",
        "信息安全",
        "网络安全",
        "账号安全",
        "个人信息保护",
        "大型活动",
        "大型群众性活动",
        "安全防范",
        "安全须知",
        "保卫处",
        "报警",
        "应急演练",
        "实验室安全",
        "人身安全",
    ),
}

# 高风险信号：涉及个人资格判定或责任边界
_HIGH_RISK_KEYWORDS: tuple[str, ...] = (
    "我能不能",
    "我能否",
    "我是否",
    "我合格吗",
    "我会不会",
    "能不能拿到",
    "能否获得",
    "我的成绩",
    "我的处分",
    "我的资格",
    "我的申请",
    "能不能毕业",
    "会不会被",
    "是否会被",
    "能不能评上",
    "有没有资格",
    "够不够条件",
    "能过吗",
    "稳吗",
)

# 中风险信号：涉及具体个人情形或时限
_MEDIUM_RISK_KEYWORDS: tuple[str, ...] = (
    "截止",
    "最后期限",
    "逾期",
    "过期",
    "能不能补",
    "补救",
    "申诉",
    "复核",
    "特例",
    "例外",
)

# 口语化表达 → 规范表述（只做同义替换，不引入新事实）
_COLLOQUIAL_MAP: dict[str, str] = {
    "挂科": "课程成绩不及格",
    "挂了": "课程成绩不及格",
    "重修课": "课程重修",
    "刷绩点": "提高平均学分绩点",
    "抢课": "选课",
    "水课": "通识选修课",
    "翘课": "旷课",
    "逃课": "旷课",
    "保研": "推荐免试攻读研究生",
    "推免": "推荐免试攻读研究生",
    "国奖": "国家奖学金",
    "国励": "国家励志奖学金",
    "助学金申请": "国家助学金申请",
    "贫困生": "家庭经济困难学生",
    "困难生": "家庭经济困难学生",
    "建档立卡": "家庭经济困难认定",
    "宿舍楼": "学生宿舍",
    "查寝": "宿舍检查",
    "外卖": "校外餐饮配送",
    "刷卡": "校园卡使用",
    "补卡": "校园卡补办",
    "一卡通": "校园卡",
    "跑操": "早锻炼",
    "体测": "体质健康测试",
    "结业证": "结业证书",
    "学位证": "学位证书",
    "毕业证": "毕业证书",
    "转本": "专升本",
    "考研": "硕士研究生招生考试",
    "实习证明": "实习鉴定表",
    "报到证": "就业报到证",
    "档案": "学生档案",
}

# 出现在问题中的时间/程度修饰，规范化时保留但折叠空白
_MULTISPACE = re.compile(r"\s+")
_PUNCT_REPEAT = re.compile(r"([，。！？；、,.!?;])\1+")

# 疑问尾巴：规则改写时去除，得到陈述性核心，用于构造关键词检索式。
# 注意按长度从长到短匹配，避免「需要哪些材料」被「有哪些」提前截断。
_QUESTION_TAILS = (
    "需要哪些材料",
    "需要什么材料",
    "要哪些材料",
    "需要准备什么",
    "需要什么手续",
    "怎么办理",
    "如何办理",
    "是什么",
    "怎么办",
    "有哪些",
    "什么时候",
    "在哪里办",
    "多久",
    "多少钱",
    "吗",
    "呢",
)


@dataclass
class QueryUnderstanding:
    """问题理解结果。"""

    raw_query: str
    normalized_query: str
    rewrite_queries: list[str] = field(default_factory=list)
    domains: list[str] = field(default_factory=list)
    primary_domain: str | None = None
    risk_level: str = RiskLevel.LOW
    is_multi_domain: bool = False
    matched_keywords: list[str] = field(default_factory=list)
    rewrite_source: str = "rule"  # rule / llm

    @property
    def domain_label(self) -> str:
        if not self.primary_domain:
            return "综合"
        return DOMAIN_LABELS.get(self.primary_domain, self.primary_domain)

    @property
    def domain_filter(self) -> list[str]:
        """建议用于元数据过滤的类别列表；跨领域时不限制类别。"""
        if self.is_multi_domain or not self.domains:
            return []
        return list(self.domains)


# =============================================================================
# 规范化
# =============================================================================


def normalize_question(raw: str) -> str:
    """问题规范化：全角转半角、去零宽字符、折叠空白、统一标点、口语化替换。"""
    if not raw:
        return ""

    # 全角转半角（NFKC 会把全角字母数字与标点转成半角）
    text = unicodedata.normalize("NFKC", raw)

    # 去除零宽字符与不可见控制字符
    text = "".join(ch for ch in text if unicodedata.category(ch)[0] != "C" or ch in "\n\t")

    # 折叠空白与重复标点
    text = _MULTISPACE.sub(" ", text)
    text = _PUNCT_REPEAT.sub(r"\1", text).strip()

    # 去掉包裹的引号
    if len(text) >= 2 and text[0] in "“”\"'「『" and text[-1] in "“”\"'」』":
        text = text[1:-1].strip()

    # 口语化表达替换
    for colloquial, formal in _COLLOQUIAL_MAP.items():
        if colloquial in text:
            text = text.replace(colloquial, formal)

    return text.strip()


# =============================================================================
# 领域与风险识别
# =============================================================================


def is_domain_keyword_match(domain: str, word: str, text: str) -> bool:
    """识别领域词，排除手册标题中已知的短词遮蔽歧义。"""
    if word not in text:
        return False
    shadowed = {
        (DOMAIN_ACADEMIC, "毕业"): "优秀毕业生",
        (DOMAIN_NOTICE, "学生证"): "学生证管理",
        (DOMAIN_CAMPUS_LIFE, "网络"): "网络直播",
    }
    shadow = shadowed.get((domain, word))
    return shadow is None or shadow not in text


def count_domain_hits(text: str) -> dict[str, int]:
    """统计每个领域的关键词命中数（未命中的领域不出现在结果中）。

    与 `detect_domains` 共用同一套词表，供路由层判断
    「某个次要领域的命中是否有实质依据」——避免只因出现「材料」这类
    通用词就把单领域问题升级为跨领域协同。
    """
    result: dict[str, int] = {}
    for domain, keywords in _DOMAIN_KEYWORDS.items():
        hits = sum(1 for word in keywords if is_domain_keyword_match(domain, word, text))
        if hits:
            result[domain] = hits
    return result


def detect_domains(text: str) -> tuple[list[str], list[str]]:
    """按关键词投票识别领域。返回 (按命中数排序的领域列表, 命中的关键词)。"""
    scores = count_domain_hits(text)
    matched: list[str] = []

    for domain, keywords in _DOMAIN_KEYWORDS.items():
        matched.extend(word for word in keywords if is_domain_keyword_match(domain, word, text))

    ordered = sorted(scores.items(), key=lambda item: (-item[1], item[0]))
    return [domain for domain, _ in ordered], matched


def detect_risk_level(text: str) -> str:
    """判断风险等级。"""
    if any(word in text for word in _HIGH_RISK_KEYWORDS):
        return RiskLevel.HIGH
    if any(word in text for word in _MEDIUM_RISK_KEYWORDS):
        return RiskLevel.MEDIUM
    return RiskLevel.LOW


# =============================================================================
# 规则改写
# =============================================================================


def rule_rewrite(normalized: str, domains: list[str]) -> list[str]:
    """基于规则的检索式构造。

    产出 1-2 条检索式：
    1. 原规范化问题（保留完整语义，交给稠密检索）；
    2. 抽取式关键词串（去掉疑问词，补上领域词，提升 BM25 召回）。
    """
    queries = [normalized]

    # 去掉疑问尾巴，保留陈述性核心（按长度降序匹配，避免短尾巴提前截断长尾巴）
    core = normalized
    for tail in sorted(_QUESTION_TAILS, key=len, reverse=True):
        if core.endswith(tail):
            core = core[: -len(tail)]
            break
    core = core.strip("，。！？；、,.!?; ")

    # 提取名词性片段（连续的中文/字母数字串），用于 BM25
    tokens = re.findall(r"[\u4e00-\u9fff]{2,}|[A-Za-z0-9]{2,}", core)
    if tokens:
        keyword_query = " ".join(dict.fromkeys(tokens))
        if keyword_query and keyword_query != normalized:
            queries.append(keyword_query)

    # 领域提示：仅在未识别到领域时补一个通用检索式
    if not domains and len(queries) == 1:
        queries.append(f"{normalized} 办理流程 所需材料")

    return queries[:3]


# =============================================================================
# 模型改写
# =============================================================================

_REWRITE_SYSTEM_PROMPT = """你是校园事务问答系统的检索查询改写助手。

任务：把学生的问题改写成 1-3 条更适合知识库检索的查询语句。

严格要求：
1. 只做同义扩展、术语规范化与关键词补全，**不得引入任何新的政策事实、日期、部门或条件**；
2. 不得回答问题，不得给出结论，只输出检索用的查询语句；
3. 保留原问题中的全部限制条件（学期、年级、专业、时间等）；
4. 输出必须是 JSON：{"queries": ["查询1", "查询2"]}，不要输出任何其他内容。"""


def llm_rewrite(
    normalized: str,
    domains: list[str],
    client: LLMClient,
    *,
    timeout: int = 20,
) -> list[str] | None:
    """用模型做查询改写。失败或结果不合法时返回 None，由调用方退回规则改写。"""
    domain_hint = "、".join(DOMAIN_LABELS.get(item, item) for item in domains) or "未识别"
    user_prompt = (
        f"学生问题：{normalized}\n"
        f"初步识别的领域：{domain_hint}\n"
        f'请输出 JSON，形如 {{"queries": [...]}}'
    )

    try:
        result = client.chat(
            [
                ChatMessage(role="system", content=_REWRITE_SYSTEM_PROMPT),
                ChatMessage(role="user", content=user_prompt),
            ],
            temperature=0.0,
            max_tokens=300,
            json_object=True,
            timeout=timeout,
        )
    except LLMError as exc:
        logger.warning("查询改写调用失败，退回规则改写", extra=log_extra(error=str(exc)))
        return None

    try:
        payload = json.loads(result.content)
        queries = payload.get("queries") if isinstance(payload, dict) else None
        if not isinstance(queries, list):
            return None
        cleaned = [str(item).strip() for item in queries if str(item).strip()]
        return cleaned[:3] or None
    except (json.JSONDecodeError, AttributeError, TypeError) as exc:
        logger.warning("查询改写结果无法解析，退回规则改写", extra=log_extra(error=str(exc)))
        return None


# =============================================================================
# 对外入口
# =============================================================================


def understand_question(
    raw_query: str,
    *,
    client: LLMClient | None = None,
    use_llm_rewrite: bool = True,
) -> QueryUnderstanding:
    """完整的问题理解流程：规范化 → 领域/风险识别 → 查询改写。"""
    normalized = normalize_question(raw_query)
    domains, matched = detect_domains(normalized)
    risk = detect_risk_level(normalized)

    result = QueryUnderstanding(
        raw_query=raw_query,
        normalized_query=normalized,
        domains=domains,
        primary_domain=domains[0] if domains else None,
        risk_level=risk,
        is_multi_domain=len(domains) > 1,
        matched_keywords=sorted(set(matched)),
    )

    rewrite_source = "rule"
    queries = rule_rewrite(normalized, domains)
    if use_llm_rewrite and client is not None and client.is_configured:
        llm_queries = llm_rewrite(normalized, domains, client)
        if llm_queries:
            # 始终把规范化原问题放在首位，保证改写失准时仍能召回
            queries = list(dict.fromkeys([normalized, *llm_queries]))[:3]
            rewrite_source = "llm"

    result.rewrite_queries = queries
    result.rewrite_source = rewrite_source

    logger.info(
        "问题理解完成",
        extra=log_extra(
            normalized_len=len(normalized),
            domains=domains,
            risk=risk,
            queries=len(queries),
            rewrite_source=rewrite_source,
        ),
    )
    return result
