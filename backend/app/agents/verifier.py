"""答案核验智能体：证据覆盖、条件遗漏、无依据断言。

设计思路：**规则可解释，模型做补充**
------------------------------------
在线核验先用三项确定性规则检查，规则能够给出「问题出在哪一条证据上」，
并提供证据编号，便于前端定位与阶段 9 的人工复核：

============  ==========================================================
检查项         判定方法
============  ==========================================================
证据覆盖       回答是否给出引用编号；有证据却完全没有引用 → 问题
条件遗漏       问题询问资格且证据含条件条款，但回答未交代适用条件 → 问题
无依据断言     回答中的日期、金额、文号、部门名是否能在证据中找到 → 问题
============  ==========================================================

规则全部通过、且模型可用时，再追加一次**定向的模型核验**，
只针对「无依据断言」这一项做语义层面的补充判断（规则无法覆盖
「换了一种说法编造事实」的情况）。模型输出被强制为极简 JSON，
解析失败只会被忽略，不会影响规则结论。

隐私：核验结论只包含「问题描述 + 证据编号」，不包含模型的推理过程。
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field

from app.agents.state import (
    CHECK_CONDITION,
    CHECK_COVERAGE,
    CHECK_FRESHNESS,
    CHECK_UNSUPPORTED,
    SEVERITY_ERROR,
    VerificationReport,
)
from app.core.logging import get_logger, log_extra
from app.models.qa import EvidenceStatus
from app.services.llm_client import ChatMessage, LLMClient, LLMError
from app.services.prompts import (
    SECTION_CONCLUSION,
    SECTION_CONDITIONS,
    EvidenceItem,
    build_verification_messages,
    format_published_at,
)

logger = get_logger(__name__)

# 「明确说明无法确认」的表述：出现即视为已如实告知，不判为证据覆盖问题
_NO_EVIDENCE_PHRASES = (
    "无法确认",
    "无法依据现有资料",
    "现有资料未",
    "资料未说明",
    "资料未提及",
    "资料未列出",
    "未检索到",
    "没有找到",
    "暂未收录",
    "未明确规定",
)

# 引用标记：[1] / ［1］
_CITATION_PATTERN = re.compile(r"[\[［](\d{1,2})[\]］]")

# 日期：2026年9月1日 / 2026年9月 / 2026-09-01 / 2026/09/01
_DATE_PATTERN = re.compile(
    # 月份/日期必须是「完整的数字」：先匹配 1[0-2] 再匹配 0?[1-9]，
    # 否则 "10 月" 会被前半段吃掉 "1" 并整体错位（曾导致日期比对全部失效）。
    r"(?P<year>20\d{2})\s*(?:年|[-/.])\s*(?P<month>1[0-2]|0?[1-9])"
    r"(?:\s*(?:月|[-/.])\s*(?P<day>3[01]|[12]\d|0?[1-9])\s*日?)?"
)
# 只出现年份的表述：2020 年 / 2020年度 —— 用于识别「照抄已失效文件」的旧年份表述
_YEAR_ONLY_PATTERN = re.compile(r"(?P<year>20\d{2})\s*(?:年|年度)")
# 金额：80 元 / 80元 / 1,200 元 / 5000.00 元
_AMOUNT_PATTERN = re.compile(r"(?<![\d.])(\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)\s*(?:元|万元|元/学分|元每人)")
# 文号：校教字〔2026〕12 号 / 〔2026〕12号
_DOC_NUMBER_PATTERN = re.compile(
    r"[\u4e00-\u9fffA-Za-z]{1,8}[字发]\s*[〔\[【]\s*20\d{2}\s*[〕\]】]\s*\d{1,4}\s*号"
)
# 材料名：《…表》《…证明》等带书名号的文档
_MATERIAL_PATTERN = re.compile(r"《([^》]{2,30})》")
# 部门：…处 / …部 / …办公室 / …中心（无歧义后缀）
_DEPARTMENT_PATTERN = re.compile(r"([\u4e00-\u9fff]{2,12}(?:处|部|办公室|中心))")
# 部门后缀白名单：出现在词尾才认为是部门名
_DEPARTMENT_SUFFIXES = ("处", "部", "办公室", "中心")
# 出现在词首说明这是被切碎的句子片段（表格列拼接、跨行截断），不是部门名
_DEPARTMENT_BAD_PREFIX = ("校期间", "期间", "并按", "办理", "该", "由", "到", "在", "为", "是")
# 学院 / 研究院 / 研究生院：后缀过于普通，必须带「到/向/由…」等提示词才认为是部门
_COLLEGE_PATTERN = re.compile(r"[到向由经找]\s*([\u4e00-\u9fff]{2,10}(?:学院|研究生院|研究院))")
# 无歧义后缀匹配时可能吞掉前置的介词或动词，统一剥离
_VERB_PREFIX_PATTERN = re.compile(r"^(?:请|可|应|需|要|到|向|由|经|在|找|是|为|与|和|去|从)+")


def _is_plausible_department(name: str) -> bool:
    """判断候选词是否像一个真实部门名。

    正则不可避免会从「表格列拼接」或「跨行截断」的文本里切出
    「校期间无违纪处」「办理部」这类片段（实测出现过）。
    这里用后缀位置 + 词首特征做最后一道过滤：宁可漏报，也不误报。
    """
    if not (2 <= len(name) <= 8):
        return False
    if not name.endswith(_DEPARTMENT_SUFFIXES):
        return False
    return not name.startswith(_DEPARTMENT_BAD_PREFIX)


# 证据中表示「有申请条件」的条款特征。
# 只保留真正表达条件/资格/限制的词：「要求」太宽泛（「按学分收取」也会命中），
# 会造成大量误报，因此改用更具体的表述。
_CONDITION_MARKERS = (
    "应当",
    "须",
    "必须",
    "不得",
    "条件",
    "资格",
    "符合",
    "限于",
    "仅限",
    "前提",
    "申请资格",
    "不予受理",
    "不符合",
)

# 自适应回答允许省略不相关小节；只有问题确实询问资格/适用范围时，
# 才要求回答交代证据中的条件，避免把时间、材料类简答误判为遗漏。
_CONDITION_QUESTION = re.compile(
    r"条件|资格|要求|限制|适用|谁能|哪些人|什么人|能否|可否|是否.*(?:申请|报名|办理)|可以.*(?:申请|报名|办理)"
)

# 部门词白名单：这些是通用词，不作为「编造部门」判定对象
_DEPARTMENT_STOPWORDS = frozenset(
    {
        "学生处",
        "教务处",
        "后勤处",
        "学校",
        "学院",
        "本校",
        "该校",
        "我处",
        "各部",
        "部门",
    }
)


@dataclass
class VerifyInput:
    """核验输入。"""

    question: str
    answer: str
    evidence: list[EvidenceItem] = field(default_factory=list)
    evidence_status: str = EvidenceStatus.SUFFICIENT
    sections: dict[str, str] = field(default_factory=dict)
    sub_answers: dict[str, str] = field(default_factory=dict)


# =============================================================================
# 工具函数
# =============================================================================


def _evidence_corpus(evidence: list[EvidenceItem]) -> str:
    """把证据拼成用于词面比对的语料。

    同时纳入标题、部门、章节名与正文：这些都属于「有依据」的范围。
    """
    parts: list[str] = []
    for item in evidence:
        parts.extend(
            [item.title, item.department, item.heading, item.content, format_published_at(item.published_at)]
        )
    return "\n".join(part for part in parts if part)


def _normalize_digits(text: str) -> str:
    """去掉数字中的千分位与空白，便于金额比对。"""
    return re.sub(r"[\s,，]", "", text)


def extract_citation_indexes(answer: str, max_index: int) -> set[int]:
    """提取回答中实际出现的引用编号（超出范围的忽略）。"""
    found: set[int] = set()
    for match in _CITATION_PATTERN.finditer(answer):
        value = int(match.group(1))
        if 1 <= value <= max_index:
            found.add(value)
    return found


def states_no_evidence(text: str) -> bool:
    """回答是否已明确说明「无法确认」。"""
    return any(phrase in text for phrase in _NO_EVIDENCE_PHRASES)


def _extract_dates(text: str) -> list[tuple[str, int, int, int]]:
    """抽取日期，返回 [(原文, 年, 月, 日)]；月或日缺失记为 0。"""
    result: list[tuple[str, int, int, int]] = []
    for match in _DATE_PATTERN.finditer(text):
        result.append(
            (
                match.group(0).strip(),
                int(match.group("year")),
                int(match.group("month")),
                int(match.group("day")) if match.group("day") else 0,
            )
        )
    return result


def _extract_years(text: str) -> set[int]:
    """抽取文本中出现的全部年份（含仅写年份的表述）。"""
    years = {int(match.group("year")) for match in _DATE_PATTERN.finditer(text)}
    years |= {int(match.group("year")) for match in _YEAR_ONLY_PATTERN.finditer(text)}
    return years


def _extract_departments(text: str) -> list[str]:
    """抽取回答中提到的办理部门。

    分两步：
    1. 无歧义后缀（处 / 部 / 办公室 / 中心）直接从「动词 + 部门」中切出部门名；
    2. 学院 / 研究生院 / 研究院 这类后缀容易与普通名词混淆，要求前面带「到/向/由…」提示词。

    标注数据里存在**表格**（例如「该证明 | 由学生工作处 | 用印」三列相邻），
    拼接后会产生「该证明由学生工作处」这类跨列匹配。这类片段无法可靠拆分，
    统一由 `_is_plausible_department()` 过滤掉。
    """
    found: list[str] = []
    for match in _DEPARTMENT_PATTERN.finditer(text):
        name = _VERB_PREFIX_PATTERN.sub("", match.group(1))
        if _is_plausible_department(name):
            found.append(name)
    for match in _COLLEGE_PATTERN.finditer(text):
        name = match.group(1)
        if 3 <= len(name) <= 8:
            found.append(name)
    return _longest_match_first(found)


def _longest_match_first(matches: list[str]) -> list[str]:
    """正则可能在同一位置产生重叠匹配（如「请到教务处」→「请到教」「教务处」）。

    做法：按长度降序保留「不被已有结果包含」的匹配，再按原文出现顺序返回。
    """
    ordered = sorted(dict.fromkeys(matches), key=len, reverse=True)
    kept: list[str] = []
    for item in ordered:
        if any(item in existing for existing in kept):
            continue
        kept.append(item)
    kept.sort(key=matches.index)
    return kept


def _format_date(year: int, month: int, day: int) -> str:
    if day:
        return f"{year} 年 {month} 月 {day} 日"
    return f"{year} 年 {month} 月"


# =============================================================================
# 四项检查
# =============================================================================


def check_evidence_coverage(payload: VerifyInput, report: VerificationReport) -> None:
    """证据覆盖：有证据时回答必须标注来源；无证据时必须如实说明。"""
    if not payload.evidence:
        if not states_no_evidence(payload.answer):
            report.add(
                CHECK_COVERAGE,
                "本次未检索到任何知识片段，但回答没有说明「现有资料无法确认」",
                severity=SEVERITY_ERROR,
            )
        return

    cited = extract_citation_indexes(payload.answer, len(payload.evidence))
    report.cited_count = len(cited)
    report.citation_count = len(payload.evidence)

    if not cited:
        report.add(
            CHECK_COVERAGE,
            f"回答未标注任何来源编号，但本次提供了 {len(payload.evidence)} 条知识片段",
            severity=SEVERITY_ERROR,
            evidence_indexes=list(range(1, len(payload.evidence) + 1)),
        )
        return

    # 结论小节完全没有引用时提示（其余小节允许合并引用）
    conclusion = payload.sections.get(SECTION_CONCLUSION, "")
    if conclusion and not extract_citation_indexes(conclusion, len(payload.evidence)):
        report.add(
            CHECK_COVERAGE,
            "「结论」小节没有标注来源编号，建议补充引用以便学生核对",
            evidence_indexes=sorted(cited),
        )


def check_freshness(payload: VerifyInput, report: VerificationReport) -> None:
    """旧版独立诊断工具；当前在线问答不执行发布日期比较。

    学生手册条目的发布日期统一录为 2026-09-01，这一字段不能代表
    各条政策的真实生效先后。保留函数供历史报告复核，不纳入 verify()。
    """
    if not payload.evidence:
        return

    newest = max((item.published_at or 0) for item in payload.evidence)
    report.newest_published_at = newest
    if not newest:
        report.add(CHECK_FRESHNESS, "本次引用的资料缺少发布日期，无法判断时效性")
        return

    cited = extract_citation_indexes(payload.answer, len(payload.evidence))
    cited_items = [item for item in payload.evidence if item.index in cited] or payload.evidence

    # 按分类找最新资料：回答引用的分类里有更新资料却未引用 → 提示
    by_category: dict[str, int] = {}
    for item in payload.evidence:
        category = item.category or "未分类"
        by_category[category] = max(by_category.get(category, 0), item.published_at or 0)

    for category, latest in by_category.items():
        if not latest:
            continue
        used = [item for item in cited_items if (item.category or "未分类") == category]
        if used and max((item.published_at or 0) for item in used) < latest:
            report.add(
                CHECK_FRESHNESS,
                f"{category} 类别中还有更新的资料（{format_published_at(latest)}）未被引用，"
                f"回答可能基于较早版本",
                evidence_indexes=[item.index for item in used],
            )

    # 回答中写出的年份比引用资料的最早年份还旧时提示（可能是照抄已失效文件）
    answer_years = _extract_years(payload.answer)
    evidence_years = {int(str(item.published_at)[:4]) for item in cited_items if item.published_at}
    if answer_years and evidence_years and min(answer_years) < min(evidence_years):
        report.add(
            CHECK_FRESHNESS,
            f"回答中出现了早于引用资料发布年份的时间（{min(answer_years)} 年），请确认是否为历史表述",
            evidence_indexes=[item.index for item in cited_items],
        )


def check_condition_omission(payload: VerifyInput, report: VerificationReport) -> None:
    """条件遗漏：仅当问题询问资格时，检查有条件证据的回答。"""
    if not payload.evidence:
        return

    corpus = _evidence_corpus(payload.evidence)
    has_conditions = any(marker in corpus for marker in _CONDITION_MARKERS)
    conditions_text = (payload.sections.get(SECTION_CONDITIONS) or "").strip()

    if not _CONDITION_QUESTION.search(payload.question) and not conditions_text:
        return

    if has_conditions and not conditions_text:
        report.add(
            CHECK_CONDITION,
            "资料中包含申请条件或资格条款，但回答的「适用条件」小节为空",
            severity=SEVERITY_ERROR,
            evidence_indexes=[item.index for item in payload.evidence],
        )
        return

    if has_conditions and states_no_evidence(conditions_text):
        report.add(
            CHECK_CONDITION,
            "资料中写明了适用条件，但回答的「适用条件」小节声明无法确认，请人工复核",
            evidence_indexes=[item.index for item in payload.evidence],
        )


def check_unsupported_claims(payload: VerifyInput, report: VerificationReport) -> None:
    """无依据断言：回答中的具体事实细节必须能追溯到证据。

    比对五类高风险细节：日期、金额、文号、材料名称、部门。
    只做「回答里有、证据里完全没有」的正向判定，不对表述差异判错。
    """
    if not payload.evidence:
        return

    answer = payload.answer
    cited = extract_citation_indexes(answer, len(payload.evidence))
    # 逐项比对时使用「回答实际引用的片段」作为语料；
    # 跨领域整合时，学生事务部分提到的部门不会出现在教务片段里，
    # 用全局语料比对会产生误报（实测出现过），因此这里统一收窄到被引用的片段。
    cited_items = [item for item in payload.evidence if item.index in cited] or payload.evidence
    cited_corpus = _evidence_corpus(cited_items)
    cited_corpus_norm = _normalize_digits(cited_corpus)
    cited_indexes = [item.index for item in cited_items]
    all_indexes = [item.index for item in payload.evidence]

    # ---- 日期 ----
    # 只用「完整日期」比对，不退回「仅年份」：
    # 年份在语料里几乎必然出现（发布年份、文号年份），退回年份会让编造的日期全部漏检。
    missing_dates: list[str] = []
    for raw, year, month, day in _extract_dates(answer):
        candidates = {
            f"{year}年{month}月",
            f"{year}-{month:02d}",
            f"{year}/{month}",
            f"{year}.{month:02d}",
        }
        if day:
            candidates |= {
                f"{year}年{month}月{day}日",
                f"{year}年{month}月{day}",
                f"{year}{month:02d}{day:02d}",
                f"{year}-{month:02d}-{day:02d}",
            }
        # 证据里若以半角数字写日期（如 2026.10.15），抽取文本时不存在年月日汉字，
        # 因此同时检查「年月」级与「年月日」级的规范化数字串。
        if not any(_normalize_digits(item) in cited_corpus_norm for item in candidates):
            missing_dates.append(raw)
    if missing_dates:
        report.add(
            CHECK_UNSUPPORTED,
            "回答中的日期在引用片段中找不到对应依据：" + "、".join(list(dict.fromkeys(missing_dates))[:3]),
            severity=SEVERITY_ERROR,
            evidence_indexes=cited_indexes,
        )

    # ---- 金额 ----
    missing_amounts = [
        match.group(0).strip()
        for match in _AMOUNT_PATTERN.finditer(answer)
        if _normalize_digits(match.group(0)) not in cited_corpus_norm
    ]
    if missing_amounts:
        report.add(
            CHECK_UNSUPPORTED,
            "回答中的金额标准在引用片段中找不到对应依据："
            + "、".join(list(dict.fromkeys(missing_amounts))[:3]),
            severity=SEVERITY_ERROR,
            evidence_indexes=cited_indexes,
        )

    # ---- 文号 ----
    missing_doc_numbers = [
        match.group(0).strip()
        for match in _DOC_NUMBER_PATTERN.finditer(answer)
        if match.group(0).strip() not in cited_corpus
    ]
    if missing_doc_numbers:
        report.add(
            CHECK_UNSUPPORTED,
            "回答中引用的文件编号在引用片段中找不到对应依据：" + "、".join(missing_doc_numbers[:2]),
            severity=SEVERITY_ERROR,
            evidence_indexes=cited_indexes,
        )

    # ---- 材料名称 ----
    # 文档排版差异：「《课程重修申请表》」与「课程重修申请表」是同一份材料，
    # 因此比对时统一去掉书名号；只有名称本身也对不上才算无依据。
    corpus_without_quotes = re.sub(r"[《》]", "", cited_corpus)
    missing_materials = [
        f"《{match.group(1)}》"
        for match in _MATERIAL_PATTERN.finditer(answer)
        if match.group(1) not in corpus_without_quotes
    ]
    if missing_materials:
        report.add(
            CHECK_UNSUPPORTED,
            "回答中提到的材料名称在引用片段中找不到对应依据："
            + "、".join(list(dict.fromkeys(missing_materials))[:3]),
            severity=SEVERITY_ERROR,
            evidence_indexes=cited_indexes,
        )

    # ---- 部门名称 ----
    missing_departments = [
        item
        for item in _extract_departments(answer)
        if item not in cited_corpus and item not in _DEPARTMENT_STOPWORDS
    ]
    if missing_departments:
        report.add(
            CHECK_UNSUPPORTED,
            "疑似部门名称未在已引用片段中找到完全一致的文字（可能是简称或误识别，请人工核对）："
            + "、".join(list(dict.fromkeys(missing_departments))[:3]),
            evidence_indexes=cited_indexes,
        )

    # 完全没有引用的回答：即便细节都能对上，也标记为无依据表述
    if not cited and not states_no_evidence(answer):
        report.add(
            CHECK_UNSUPPORTED,
            "回答中的事实性内容没有关联到任何知识片段编号",
            severity=SEVERITY_ERROR,
            evidence_indexes=all_indexes,
        )


# =============================================================================
# 模型补充核验
# =============================================================================

_MAX_LLM_ISSUES = 3
_MAX_ISSUE_CHARS = 120


def llm_verify_unsupported(
    payload: VerifyInput,
    report: VerificationReport,
    client: LLMClient,
    *,
    timeout: int = 30,
) -> bool:
    """模型补充核验「无依据断言」。返回是否成功执行。

    失败（未配置 Key、超时、返回非法 JSON）时静默返回 False，
    规则结论保持不变——核验环节不允许因为模型问题而失败。
    """
    if not client.is_configured or not payload.evidence:
        return False

    rule_issues = [item.message for item in report.issues if item.check == CHECK_UNSUPPORTED]
    messages = build_verification_messages(
        question=payload.question,
        answer=payload.answer,
        evidence=payload.evidence,
        rule_issues=rule_issues,
    )

    try:
        result = client.chat(
            [ChatMessage(role=role, content=content) for role, content in messages],
            temperature=0.0,
            max_tokens=500,
            json_object=True,
            timeout=timeout,
        )
    except LLMError as exc:
        logger.warning("模型补充核验失败，保留规则结论", extra=log_extra(error=str(exc)))
        return False

    try:
        parsed = json.loads(result.content)
    except (json.JSONDecodeError, TypeError):
        logger.warning("模型补充核验结果不是合法 JSON，已忽略")
        return False

    issues = parsed.get("issues") if isinstance(parsed, dict) else None
    if not isinstance(issues, list):
        return False

    added = 0
    for item in issues[:_MAX_LLM_ISSUES]:
        if not isinstance(item, dict):
            continue
        claim = str(item.get("claim") or "").strip()[:_MAX_ISSUE_CHARS]
        reason = str(item.get("reason") or "").strip()[:_MAX_ISSUE_CHARS]
        if not claim:
            continue
        message = f"回答中的表述可能缺少依据：{claim}" + (f"（{reason}）" if reason else "")
        if any(existing.message == message for existing in report.issues):
            continue
        report.add(CHECK_UNSUPPORTED, message, evidence_indexes=[])
        added += 1

    return added >= 0


# =============================================================================
# 对外入口
# =============================================================================


def verify(
    payload: VerifyInput,
    *,
    client: LLMClient | None = None,
    use_llm: bool = True,
) -> VerificationReport:
    """执行答案核验。规则优先，模型补充。"""
    started = time.perf_counter()
    report = VerificationReport()

    check_evidence_coverage(payload, report)
    check_condition_omission(payload, report)
    check_unsupported_claims(payload, report)

    if use_llm and client is not None and llm_verify_unsupported(payload, report, client):
        report.method = "rule+llm"

    # 证据不足时「没有引用」是预期行为，不应据此判定核验失败
    if payload.evidence_status == EvidenceStatus.INSUFFICIENT and states_no_evidence(payload.answer):
        report.issues = [
            item
            for item in report.issues
            if not (item.check == CHECK_COVERAGE and item.severity == SEVERITY_ERROR)
            and not (item.check == CHECK_UNSUPPORTED and "没有关联到任何知识片段" in item.message)
        ]

    report.passed = not report.has_error
    report.elapsed_ms = int((time.perf_counter() - started) * 1000)
    if not report.passed:
        report.note = "核验发现问题，回答中标注了需要人工确认的部分"
    elif report.issues:
        report.note = "核验通过，但存在需要留意的提示项"

    logger.info(
        "答案核验完成",
        extra=log_extra(
            passed=report.passed,
            issues=len(report.issues),
            checks=sorted({item.check for item in report.issues}),
            cited=report.cited_count,
            method=report.method,
            elapsed_ms=report.elapsed_ms,
        ),
    )
    return report


__all__ = [
    "VerifyInput",
    "check_condition_omission",
    "check_evidence_coverage",
    "check_freshness",
    "check_unsupported_claims",
    "extract_citation_indexes",
    "llm_verify_unsupported",
    "states_no_evidence",
    "verify",
]

# 供外部复用的常量
MAX_ISSUE_CHARS = _MAX_ISSUE_CHARS
ROUTING_CHECK_ORDER = (CHECK_COVERAGE, CHECK_CONDITION, CHECK_UNSUPPORTED)
