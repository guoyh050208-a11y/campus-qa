"""三个智能体的路由、答案与原书页码验证（阶段 5.6 步骤 6 / 阶段 6 前置）。

对每个领域准备代表性问题，走**真实问答链路**（真实路由 + 真实模型 + 真实向量检索），
逐条断言：

1. **路由**：分派到的智能体符合预期（教务 / 学生事务 / 校园生活）；
2. **答案**：`answer_status` 为已回答，且结论不是「无法确认」；
3. **页码**：引用里出现预期文档，且 `page_number` 落在该文档的**原书印刷页区间**内
   （学生手册拆分文档的引用页码就是印刷页）；
4. **草稿隔离**：引用中不得出现任何未发布的草稿文档。

另有一条**反向用例**：只被草稿覆盖的话题（图书馆借阅，清单 #50 仍为 draft）
必须**不能**引用手册草稿——这是「未经确认不生效」的端到端验证。

用法
----
    python -m scripts.verify_agent_answers --report ../docs/reports/阶段6-三智能体问答验证.json
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:  # pragma: no cover
    sys.path.insert(0, str(BACKEND_DIR))

from app.agents.domain_agents import (  # noqa: E402
    AGENT_ACADEMIC,
    AGENT_CAMPUS_LIFE,
    AGENT_STUDENT_AFFAIRS,
)
from app.core.config import settings  # noqa: E402
from app.core.database import SessionLocal  # noqa: E402
from app.core.logging import get_logger, setup_logging  # noqa: E402
from app.models.document import Document  # noqa: E402
from app.models.identity import User  # noqa: E402
from app.models.qa import AnswerStatus  # noqa: E402
from app.repositories.user_repo import UserRepository  # noqa: E402
from app.services.qa_service import QaService  # noqa: E402
from scripts.doc_paths import report_path as _report_path  # noqa: E402
from scripts.handbook_manifest import (  # noqa: E402
    DEFAULT_MANIFEST_PATH,
    HandbookManifest,
    load_manifest,
)

logger = get_logger(__name__)

PROJECT_ROOT = BACKEND_DIR.parent
DEFAULT_REPORT = _report_path("阶段6-三智能体问答验证.json")

#: 每个用例：问题 / 期望智能体 / 期望命中的清单序号
CASES: tuple[dict, ...] = (
    {
        "id": "academic-transfer",
        "question": "本科学生申请转专业需要满足哪些条件？",
        "agent": AGENT_ACADEMIC,
        "expect_items": (9,),
        "category": "academic",
    },
    {
        "id": "student-affairs-scholarship",
        "question": "本科生国家奖学金的申请条件和奖励标准是什么？",
        "agent": AGENT_STUDENT_AFFAIRS,
        "expect_items": (22,),
        "category": "student_affairs",
    },
    {
        "id": "campus-life-dormitory",
        "question": "学生宿舍管理规定对住宿安排和晚归是怎么要求的？",
        "agent": AGENT_CAMPUS_LIFE,
        "expect_items": (45,),
        "category": "campus_life",
    },
    {
        "id": "campus-life-fire-safety",
        "question": "学校消防安全管理规定对宿舍用电和消防通道有什么要求？",
        "agent": AGENT_CAMPUS_LIFE,
        "expect_items": (55,),
        "category": "safety",
    },
    {
        "id": "common-student-rules",
        "question": "学校学生管理规定对学生的基本义务是怎么规定的？",
        # #1《学生管理规定》属 common 分类，三个智能体都能检索它，
        # 因此这里不断言具体由哪个智能体承接，只断言「分派到了已知智能体」。
        "agent": None,
        "accept_agents": (AGENT_ACADEMIC, AGENT_STUDENT_AFFAIRS, AGENT_CAMPUS_LIFE),
        "expect_items": (1,),
        "category": "common",
    },
)

#: 反向用例：只被草稿覆盖的话题
DRAFT_ONLY_CASE = {
    "id": "draft-only-library",
    "question": "图书馆读者及图书借阅管理办法规定的借阅期限和超期处理是什么？",
    "forbidden_items": (50,),
}


@dataclass
class CaseResult:
    case_id: str
    question: str
    expected_agent: str
    status: str = "failed"
    checks: dict[str, bool] = field(default_factory=dict)
    actual_agents: list[str] = field(default_factory=list)
    route_source: str = ""
    answer_status: str = ""
    evidence_status: str = ""
    verify_passed: bool | None = None
    citations: list[dict] = field(default_factory=list)
    matched_items: list[int] = field(default_factory=list)
    conclusion_head: str = ""
    problems: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return bool(self.checks) and all(self.checks.values()) and not self.problems


def _document_index(db) -> dict[int, Document]:  # type: ignore[no-untyped-def]
    """清单序号 → 文档。"""
    return {
        int(row.source_item_no): row
        for row in db.query(Document).filter(Document.source_item_no.isnot(None)).all()
    }


def _citation_dict(hit) -> dict:  # type: ignore[no-untyped-def]
    return {
        "document_id": hit.document_id,
        "title": getattr(hit, "title", ""),
        "page_number": getattr(hit, "page_number", 0),
        "cited": bool(getattr(hit, "cited", False)),
    }


def run_case(
    case: dict,
    *,
    qa: QaService,
    user_id: int,
    by_number: dict[int, Document],
    manifest: HandbookManifest,
    draft_ids: set[int],
) -> CaseResult:
    result = CaseResult(case_id=case["id"], question=case["question"], expected_agent=case["agent"])
    outcome = qa.orchestrate(user_id=user_id, question=case["question"])

    result.actual_agents = list(outcome.route.get("agents", [])) if outcome.route else []
    result.route_source = str(outcome.route.get("source", "")) if outcome.route else ""
    result.answer_status = outcome.answer_status
    result.evidence_status = outcome.evidence_status
    result.verify_passed = bool(outcome.verification.get("passed"))
    result.citations = [_citation_dict(item) for item in outcome.citations]
    result.conclusion_head = (outcome.sections.conclusion or "")[:120].replace("\n", " ")

    # 1. 路由
    accepted = case.get("accept_agents") or ((case["agent"],) if case.get("agent") else ())
    if accepted:
        result.checks["agent_matched"] = any(agent in result.actual_agents for agent in accepted)
    else:
        # 未指定期望智能体时，至少要求分派到了已知智能体
        from app.agents.domain_agents import AGENT_PROFILES

        result.checks["agent_matched"] = bool(result.actual_agents) and all(
            agent in AGENT_PROFILES for agent in result.actual_agents
        )
    # 2. 答案
    result.checks["answered"] = outcome.answer_status == AnswerStatus.ANSWERED
    result.checks["has_conclusion"] = bool((outcome.sections.conclusion or "").strip())

    expected_ids = {int(by_number[no].id) for no in case["expect_items"] if no in by_number}
    cited_ids = {item["document_id"] for item in result.citations}
    result.matched_items = sorted(
        no for no in case["expect_items"] if no in by_number and int(by_number[no].id) in cited_ids
    )
    # 3. 命中了预期文档
    result.checks["expected_document_cited"] = bool(expected_ids & cited_ids)

    # 4. 引用页码落在原书印刷页区间内
    page_ok = True
    for item in result.citations:
        if item["document_id"] not in expected_ids:
            continue
        document = next(row for row in by_number.values() if int(row.id) == item["document_id"])
        start = document.source_print_page_start or 0
        end = document.source_print_page_end or 0
        if not (start <= int(item["page_number"]) <= end):
            page_ok = False
    result.checks["page_in_print_range"] = page_ok

    # 5. 草稿隔离
    result.checks["no_draft_cited"] = not (cited_ids & draft_ids)

    for name, passed in result.checks.items():
        if not passed:
            result.problems.append(f"检查未通过：{name}")
    result.status = "ok" if result.ok else "problems"
    return result


def run_draft_only_case(*, qa: QaService, user_id: int, by_number: dict[int, Document]) -> CaseResult:
    """反向用例：草稿覆盖的话题不得被引用。"""
    case = DRAFT_ONLY_CASE
    result = CaseResult(case_id=case["id"], question=case["question"], expected_agent="-")
    outcome = qa.orchestrate(user_id=user_id, question=case["question"])

    result.actual_agents = list(outcome.route.get("agents", [])) if outcome.route else []
    result.route_source = str(outcome.route.get("source", "")) if outcome.route else ""
    result.answer_status = outcome.answer_status
    result.evidence_status = outcome.evidence_status
    result.verify_passed = bool(outcome.verification.get("passed"))
    result.citations = [_citation_dict(item) for item in outcome.citations]
    result.conclusion_head = (outcome.sections.conclusion or "")[:120].replace("\n", " ")

    forbidden_ids = {int(by_number[no].id) for no in case["forbidden_items"] if no in by_number}
    cited_ids = {item["document_id"] for item in result.citations}
    result.checks["draft_not_cited"] = not (cited_ids & forbidden_ids)
    result.checks["has_answer_or_refusal"] = bool((outcome.sections.conclusion or "").strip())
    for name, passed in result.checks.items():
        if not passed:
            result.problems.append(f"检查未通过：{name}")
    result.status = "ok" if result.ok else "problems"
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="三智能体问答与原书页码验证")
    parser.add_argument("--manifest", type=Path, default=BACKEND_DIR / DEFAULT_MANIFEST_PATH)
    parser.add_argument("--report", type=Path, default=DEFAULT_REPORT)
    parser.add_argument("--username", default="demo_student", help="提问用的学生账号")
    args = parser.parse_args(argv)

    setup_logging()
    manifest = load_manifest(args.manifest)

    with SessionLocal() as db:
        user: User | None = UserRepository(db).get_by_username(args.username)
        if user is None:
            print(f"[错误] 找不到账号 {args.username}")
            return 2
        by_number = _document_index(db)
        draft_ids = {int(row.id) for row in by_number.values() if row.effective_status != "effective"}
        qa = QaService(db)
        results = [
            run_case(
                case,
                qa=qa,
                user_id=int(user.id),
                by_number=by_number,
                manifest=manifest,
                draft_ids=draft_ids,
            )
            for case in CASES
        ]
        results.append(run_draft_only_case(qa=qa, user_id=int(user.id), by_number=by_number))

    report = {
        "generated_at": datetime.now(UTC).isoformat(),
        "model": settings.llm_model,
        "route_provider": settings.agent_route_provider,
        "cases": len(results),
        "ok": sum(1 for item in results if item.ok),
        "problems": sum(1 for item in results if not item.ok),
        "results": [asdict(item) | {"ok": item.ok} for item in results],
    }

    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")

    for item in results:
        flag = "OK  " if item.ok else "FAIL"
        print(
            f"[{flag}] {item.case_id}: agents={item.actual_agents} answer={item.answer_status} "
            f"cited_items={item.matched_items}"
        )
        if not item.ok:
            for problem in item.problems:
                print(f"        - {problem}")
            print(f"        结论：{item.conclusion_head[:100]}")
    print(f"[汇总] {report['ok']}/{report['cases']} 通过；报告：{args.report}")
    return 0 if report["problems"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
