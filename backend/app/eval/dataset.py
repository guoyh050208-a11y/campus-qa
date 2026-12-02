"""校园问答测试集：Schema、加载与校验。

数据格式（JSONL，UTF-8，一行一题）
----------------------------------

    {
      "id": "qa-001",
      "category": "academic",
      "question_type": "single_fact",
      "question": "课程重修报名的时间要求是什么？",
      "gold_answer": "每学期开学后两周内提交重修报名申请，逾期不予受理。",
      "required_facts": ["开学后两周内", "逾期不予受理"],
      "expected_sources": ["课程重修管理办法"],
      "expected_agents": ["academic"],
      "should_answer": true,
      "difficulty": "easy",
      "annotation": {"status": "ai_draft", "annotator": "ai-draft", "annotated_at": "..."},
      "notes": ""
    }

字段说明
--------
`should_answer=false` 表示**应当拒答**（语料中没有依据），用于评测拒答正确性。
`required_facts` 是判分的必要条件：自动评分按这些要点是否出现在回答里计算覆盖率，
人工评分也以它们为核对清单（避免「看着差不多就给分」）。
`expected_sources` 为**预期的正确来源文档标题**，用于来源正确性与 Recall 计算。

`corpus_origin` 标记**该题所依据语料的来源**（与「本次运行是否为真实执行」是两个概念）：
- `actual`：依据学校真实发布文件（本项目为学生手册 2026 版 PDF 中抽取的正式文件）；
- `example`：依据开发阶段录入的示例语料（占位域名、非真实发布文件）；
- `mock`：依据桩数据或故障注入构造。
导出结果中的 `data_origin` 描述**运行本身**（真实调用模型与检索即 `actual`），
两者必须分开统计，避免把示例语料的成绩当成学校真实规则的验证结果。

`annotation.status`：
- `ai_draft`：由 AI 依据真实语料起草，**必须人工复核后才能作为最终 Ground Truth**；
- `human_verified`：已人工确认；
- `pending`：仅提问、尚无标准答案。

分类（`question_type`）覆盖需求要求的八类：
`single_fact` / `multi_fact` / `cross_document` / `ambiguous` /
`no_answer` / `permission` / `hallucination_prone` / `routing`。
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path

#: 允许的题型
QUESTION_TYPES: tuple[str, ...] = (
    "single_fact",
    "multi_fact",
    "cross_document",
    "ambiguous",
    "no_answer",
    "permission",
    "hallucination_prone",
    "routing",
)

#: 允许的标注状态
ANNOTATION_STATUS: tuple[str, ...] = ("ai_draft", "human_verified", "pending")

#: 数据来源标记：真实执行 / 桩与故障注入 / 示例
DATA_ORIGINS: tuple[str, ...] = ("actual", "mock", "example")

DIFFICULTIES: tuple[str, ...] = ("easy", "medium", "hard")

# 仅路由器真实可执行的智能体；common/safety 是资料分类，不是智能体。
AGENT_NAMES: tuple[str, ...] = ("academic", "student_affairs", "campus_life")


@dataclass
class TestCase:
    """一道测试题及其标注。"""

    id: str
    question: str
    category: str = "unknown"
    question_type: str = "single_fact"
    gold_answer: str = ""
    required_facts: list[str] = field(default_factory=list)
    expected_sources: list[str] = field(default_factory=list)
    expected_agents: list[str] = field(default_factory=list)
    should_answer: bool = True
    difficulty: str = "medium"
    annotation: dict = field(default_factory=dict)
    notes: str = ""
    #: 该题所依据语料的来源标记（actual / example / mock），与运行来源无关
    corpus_origin: str = "actual"

    @property
    def annotation_status(self) -> str:
        return str(self.annotation.get("status") or "pending")

    @property
    def is_human_verified(self) -> bool:
        return self.annotation_status == "human_verified"

    def to_dict(self) -> dict:
        return asdict(self)


class DatasetError(Exception):
    """测试集格式错误。"""


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise DatasetError(message)


def validate_case(raw: dict, *, line_no: int = 0) -> TestCase:
    """校验并构造单条测试用例；不合法直接抛错（不静默跳过）。"""
    where = f"第 {line_no} 行" if line_no else "记录"
    _require(isinstance(raw, dict), f"{where}：必须是 JSON 对象")
    for key in ("id", "question"):
        _require(isinstance(raw.get(key), str) and raw[key].strip(), f"{where}：缺少 {key}")

    question_type = str(raw.get("question_type") or "single_fact")
    _require(
        question_type in QUESTION_TYPES,
        f"{where}（{raw['id']}）：question_type 必须是 {QUESTION_TYPES} 之一",
    )

    should_answer = raw.get("should_answer", True)
    _require(isinstance(should_answer, bool), f"{where}（{raw['id']}）：should_answer 必须是布尔值")

    gold = str(raw.get("gold_answer") or "")
    facts = raw.get("required_facts") or []
    _require(isinstance(facts, list), f"{where}（{raw['id']}）：required_facts 必须是数组")

    annotation = raw.get("annotation") or {}
    _require(isinstance(annotation, dict), f"{where}（{raw['id']}）：annotation 必须是对象")
    status = str(annotation.get("status") or "pending")
    _require(
        status in ANNOTATION_STATUS,
        f"{where}（{raw['id']}）：annotation.status 必须是 {ANNOTATION_STATUS} 之一",
    )

    # 应当回答的题目必须有标准答案与必要条件，否则无法判分
    if should_answer:
        _require(
            bool(gold.strip()) or bool(facts),
            f"{where}（{raw['id']}）：should_answer=true 时必须给出 gold_answer 或 required_facts",
        )
    expected_sources = raw.get("expected_sources") or []
    _require(isinstance(expected_sources, list), f"{where}（{raw['id']}）：expected_sources 必须是数组")
    expected_agents = raw.get("expected_agents") or []
    _require(
        isinstance(expected_agents, list)
        and all(isinstance(item, str) and item in AGENT_NAMES for item in expected_agents),
        f"{where}（{raw['id']}）：expected_agents 只能填写实际智能体 {AGENT_NAMES}",
    )

    difficulty = str(raw.get("difficulty") or "medium")
    _require(difficulty in DIFFICULTIES, f"{where}（{raw['id']}）：difficulty 必须是 {DIFFICULTIES} 之一")

    origin = str(raw.get("corpus_origin") or "actual")
    _require(origin in DATA_ORIGINS, f"{where}（{raw['id']}）：corpus_origin 必须是 {DATA_ORIGINS} 之一")

    return TestCase(
        id=str(raw["id"]).strip(),
        question=str(raw["question"]).strip(),
        category=str(raw.get("category") or "unknown"),
        question_type=question_type,
        gold_answer=gold,
        required_facts=[str(item) for item in facts],
        expected_sources=[str(item) for item in expected_sources],
        expected_agents=list(expected_agents),
        should_answer=should_answer,
        difficulty=difficulty,
        annotation=dict(annotation),
        notes=str(raw.get("notes") or ""),
        corpus_origin=origin,
    )


def load_dataset(path: Path) -> list[TestCase]:
    """加载 JSONL 测试集。

    支持 `.jsonl`（一行一题）与 `.json`（数组）。空行与以 `#` 开头的注释行忽略。
    """
    if not path.is_file():
        raise DatasetError(f"测试集不存在：{path}")

    text = path.read_text(encoding="utf-8")
    cases: list[TestCase] = []

    if path.suffix.lower() == ".json":
        payload = json.loads(text)
        if not isinstance(payload, list):
            raise DatasetError("JSON 测试集必须是数组")
        for index, raw in enumerate(payload, start=1):
            cases.append(validate_case(raw, line_no=index))
    else:
        for line_no, line in enumerate(text.splitlines(), start=1):
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            try:
                raw = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise DatasetError(f"第 {line_no} 行不是合法 JSON：{exc.msg}") from exc
            cases.append(validate_case(raw, line_no=line_no))

    if not cases:
        raise DatasetError(f"测试集为空：{path}")

    duplicated = [item for item, count in Counter(case.id for case in cases).items() if count > 1]
    if duplicated:
        raise DatasetError(f"存在重复的题目 id：{sorted(duplicated)}")
    return cases


def summarize(cases: list[TestCase]) -> dict:
    """测试集概况：题型、难度、分类、标注状态分布。"""
    from collections import Counter as _Counter

    return {
        "total": len(cases),
        "by_type": dict(_Counter(case.question_type for case in cases)),
        "by_difficulty": dict(_Counter(case.difficulty for case in cases)),
        "by_category": dict(_Counter(case.category for case in cases)),
        "by_annotation": dict(_Counter(case.annotation_status for case in cases)),
        "by_corpus_origin": dict(_Counter(case.corpus_origin for case in cases)),
        "should_answer": sum(1 for case in cases if case.should_answer),
        "should_refuse": sum(1 for case in cases if not case.should_answer),
        "human_verified": sum(1 for case in cases if case.is_human_verified),
    }


__all__ = [
    "ANNOTATION_STATUS",
    "DATA_ORIGINS",
    "DIFFICULTIES",
    "QUESTION_TYPES",
    "DatasetError",
    "TestCase",
    "load_dataset",
    "summarize",
    "validate_case",
]
