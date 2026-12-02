"""论文对比实验运行入口（真实执行，不做任何模拟）。

三种模式严格隔离，定义见 `app/eval/modes.py`：
    A direct_llm   问题 → LLM → 回答（无检索、无 Jev、无智能体）
    B rag          问题 → 检索 → 上下文 → LLM → 回答
    C multi_agent  问题 → Jev 路由 → 智能体 → 检索/工具 → LLM → 回答（完整系统）

诚实性约定
----------
1. 本脚本**只做真实调用**：真实大模型、真实 Milvus 检索、真实 Jev 路由。
   任何一处不可用时脚本直接报错退出，不会用桩数据冒充结果。
2. 所有导出记录的 `data_origin` 均为 `actual`（真实执行）。
3. 题目自身带 `corpus_origin`：`actual` = 依据学校真实发布文件，
   `example` = 依据开发阶段录入的示例语料。两组必须分开汇报。
4. `--dry-run` 只打印将要执行的任务清单，不调用任何模型，也不产生结果文件。

用法示例
--------
    # 小规模真实实验（先跑通链路）
    python -m scripts.run_experiment --mode all --limit 5 --tag pilot

    # 只跑真实语料题目、三种模式全量
    python -m scripts.run_experiment --corpus-origin actual --mode all --tag full-actual

    # 查看任务清单而不执行
    python -m scripts.run_experiment --dry-run
"""

from __future__ import annotations

import argparse
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.config import settings
from app.core.database import SessionLocal
from app.core.logging import get_logger
from app.eval import dataset as dataset_module
from app.eval import metrics, report
from app.eval.modes import ALL_MODES, MODE_LABELS, MODE_MULTI_AGENT, ModelParams, run_case
from app.repositories.user_repo import UserRepository
from app.services.llm_client import LLMClient

logger = get_logger(__name__)

DEFAULT_DATASET = Path(__file__).resolve().parents[1] / "data" / "eval" / "campus_qa_testset.jsonl"
DEFAULT_OUT_DIR = Path(__file__).resolve().parents[2] / "docs" / "reports" / "experiments"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="校园问答系统对比实验（真实执行）")
    parser.add_argument("--dataset", default=str(DEFAULT_DATASET), help="测试集 JSONL 路径")
    parser.add_argument("--out-dir", default=str(DEFAULT_OUT_DIR), help="导出目录")
    parser.add_argument("--tag", default="", help="导出文件名前缀，默认按时间戳生成")
    parser.add_argument(
        "--mode",
        default="all",
        choices=("all", *ALL_MODES),
        help="实验模式；all 表示三种模式全跑",
    )
    parser.add_argument("--limit", type=int, default=0, help="每个模式最多跑几道题（0 表示不限）")
    parser.add_argument("--ids", default="", help="只跑指定题目 id，逗号分隔")
    parser.add_argument("--corpus-origin", default="", help="只跑指定语料来源：actual / example")
    parser.add_argument("--question-type", default="", help="只跑指定题型")
    parser.add_argument("--top-k", type=int, default=0, help="检索条数覆盖（0 表示用系统默认）")
    parser.add_argument("--route-provider", default="", help="模式 C 的路由来源覆盖：rule/llm/jev/hybrid")
    parser.add_argument("--user", default="demo_student", help="模式 C 使用的提问账号")
    parser.add_argument("--sleep", type=float, default=1.0, help="每次模型调用之间的间隔秒数")
    parser.add_argument(
        "--timeout", type=int, default=settings.llm_timeout_seconds, help="单次大模型调用超时秒数"
    )
    parser.add_argument(
        "--temperature", type=float, default=settings.llm_temperature, help="三种模式共用的温度"
    )
    parser.add_argument(
        "--max-tokens", type=int, default=settings.llm_max_tokens, help="三种模式共用的 max_tokens"
    )
    parser.add_argument("--dry-run", action="store_true", help="只打印任务清单，不调用任何模型")
    return parser


def select_cases(
    cases: list,  # type: ignore[type-arg]
    *,
    ids: str,
    corpus_origin: str,
    question_type: str,
    limit: int,
) -> list:  # type: ignore[type-arg]
    chosen = list(cases)
    if ids.strip():
        wanted = {item.strip() for item in ids.split(",") if item.strip()}
        unknown = wanted - {case.id for case in chosen}
        if unknown:
            raise SystemExit(f"测试集中不存在这些题目 id：{sorted(unknown)}")
        chosen = [case for case in chosen if case.id in wanted]
    if corpus_origin.strip():
        chosen = [case for case in chosen if case.corpus_origin == corpus_origin.strip()]
    if question_type.strip():
        chosen = [case for case in chosen if case.question_type == question_type.strip()]
    if limit > 0:
        chosen = chosen[:limit]
    if not chosen:
        raise SystemExit("筛选后没有题目，请检查 --ids / --corpus-origin / --question-type")
    return chosen


def resolve_user_id(username: str) -> int:
    with SessionLocal() as db:
        user = UserRepository(db).get_by_username(username)
        if user is None:
            raise SystemExit(f"账号不存在：{username}（模式 C 需要真实学生账号）")
        if not user.is_active:
            raise SystemExit(f"账号已停用：{username}")
        return int(user.id)


def main() -> int:
    args = build_parser().parse_args()

    dataset_path = Path(args.dataset)
    if not dataset_path.is_absolute():
        dataset_path = Path(__file__).resolve().parents[1] / dataset_path
    cases = dataset_module.load_dataset(dataset_path)
    selected = select_cases(
        cases,
        ids=args.ids,
        corpus_origin=args.corpus_origin,
        question_type=args.question_type,
        limit=args.limit,
    )
    modes = list(ALL_MODES) if args.mode == "all" else [args.mode]
    params = ModelParams(temperature=args.temperature, max_tokens=args.max_tokens, timeout=args.timeout)

    print("=" * 78)
    print("面向校园事务的可溯源多智能体问答系统设计与实现 · 对比实验（真实执行）")
    print("=" * 78)
    print(f"测试集：{dataset_path}")
    print(f"题目数：{len(selected)} / {len(cases)}")
    print(f"模式：{', '.join(f'{mode}（{MODE_LABELS[mode]}）' for mode in modes)}")
    print(
        f"模型参数：temperature={params.temperature} max_tokens={params.max_tokens} timeout={params.timeout}s"
    )
    print(f"语料来源分布：{dict(dataset_module.summarize(selected)['by_corpus_origin'])}")
    print(f"题型分布：{dataset_module.summarize(selected)['by_type']}")

    if args.dry_run:
        print("-" * 78)
        print("[dry-run] 以下为将要执行的任务清单，未调用任何模型、未产生结果文件：")
        for mode in modes:
            for case in selected:
                print(
                    f"  {mode:<12} {case.id:<8} [{case.question_type}/{case.corpus_origin}] {case.question}"
                )
        print(f"[dry-run] 合计 {len(modes) * len(selected)} 次运行。")
        return 0

    if not settings.llm_api_key:
        raise SystemExit("未配置 LLM_API_KEY，无法进行真实实验；本脚本不会用桩数据替代。")

    client = LLMClient()
    if not client.is_configured:
        raise SystemExit("大模型客户端未就绪（请检查 LLM_BASE_URL / LLM_API_KEY / LLM_MODEL）")

    user_id = resolve_user_id(args.user) if MODE_MULTI_AGENT in modes else None
    if user_id is not None:
        print(f"模式 C 提问账号：{args.user}（user_id={user_id}）")

    started_at = time.perf_counter()
    records: list[dict] = []
    outcomes: list[metrics.CaseOutcome] = []

    for mode in modes:
        print("-" * 78)
        print(f"[{mode}] {MODE_LABELS[mode]}")
        for index, case in enumerate(selected, start=1):
            if mode == MODE_MULTI_AGENT:
                # 模式 C 会真实写库（会话、问答记录），每次运行独立会话并在结束后关闭
                with SessionLocal() as db:
                    result = run_case(
                        case,
                        mode=mode,
                        client=client,
                        db=db,
                        user_id=user_id,
                        params=params,
                        top_k=args.top_k or None,
                        route_provider=args.route_provider or None,
                    )
            else:
                result = run_case(
                    case,
                    mode=mode,
                    client=client,
                    params=params,
                    top_k=args.top_k or None,
                )
            record = result.to_dict()
            # 题目侧元信息（用于分组统计与人工复核）
            record.update(
                {
                    "question_type": case.question_type,
                    "category": case.category,
                    "difficulty": case.difficulty,
                    "should_answer": case.should_answer,
                    "corpus_origin": case.corpus_origin,
                    "annotation_status": case.annotation_status,
                    "gold_answer": case.gold_answer,
                    "required_facts": list(case.required_facts),
                    "expected_sources": list(case.expected_sources),
                    "expected_agents": list(case.expected_agents),
                }
            )
            records.append(record)

            outcome = metrics.score_case(case, result, retrieved_context=result.retrieved_context)
            outcomes.append(outcome)

            print(
                f"  [{index:>3}/{len(selected)}] {case.id:<8} {result.answer_status:<9}"
                f" auto={_fmt(outcome.answer_correctness_auto):<6}"
                f" src={_fmt(outcome.source_correctness):<6}"
                f" {result.total_latency_ms:>6}ms"
                f" {('ERR:' + outcome.error_case) if outcome.error_case else ''}"
            )
            if args.sleep > 0 and index < len(selected):
                time.sleep(args.sleep)

    elapsed = time.perf_counter() - started_at
    stamp = args.tag or datetime.now().strftime("%Y%m%d-%H%M%S")
    document = report.build_document(
        runs=records,
        outcomes=outcomes,
        dataset_summary=dataset_module.summarize(selected),
        run_config={
            "dataset": str(dataset_path),
            "modes": modes,
            "question_count": len(selected),
            "model": settings.llm_model,
            "llm_base_url": settings.llm_base_url,
            "temperature": params.temperature,
            "max_tokens": params.max_tokens,
            "timeout_seconds": params.timeout,
            "top_k": args.top_k or settings.retrieval_final_top_k,
            "route_provider": args.route_provider or settings.agent_route_provider,
            "jev_enabled": bool(settings.jev_enabled),
            "subject_user": args.user if user_id is not None else None,
            "elapsed_seconds": round(elapsed, 1),
            "executed_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        },
        notes=[
            "三种模式共用同一 LLM 客户端与同一组采样参数，差异只来自系统架构。",
            "模式 C 复用线上编排链路（QaService.orchestrate），不是为实验另写的简化链路。",
            "自动指标为机械字符串覆盖率，仅作辅助；论文结论须基于人工标注列。",
            "`jev_cost_usd` 仅在路由接口返回 usage 时有值，未按 token 估算。",
            "mode A / B / C 的隔离由 tests/test_experiment_modes.py 的注入探针断言保证。",
        ],
    )
    files = report.export_all(document, Path(args.out_dir), stamp)

    print("=" * 78)
    print(f"完成：{len(records)} 次运行，用时 {elapsed:.1f}s")
    for mode in modes:
        summary = document["summary_by_mode"][mode]
        print(
            f"  {mode:<12} 正确性(自动)={_fmt(summary['answer_correctness_auto'])}"
            f" 来源={_fmt(summary['source_correctness'])}"
            f" 拒答={_fmt(summary['abstention_correctness'])}"
            f" 平均耗时={_fmt(summary['latency_ms_avg'])}ms"
            f" 错误={summary['error_cases'] or '无'}"
        )
    print("导出文件：")
    for kind, path in files.items():
        print(f"  {kind:<9} {path}")
    return 0


def _fmt(value: object) -> str:
    if value is None:
        return "—"
    if isinstance(value, float):
        return f"{value:.3f}".rstrip("0").rstrip(".")
    return str(value)


if __name__ == "__main__":
    raise SystemExit(main())
