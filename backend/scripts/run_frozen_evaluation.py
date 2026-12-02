"""Real paired A/B/C evaluation against the immutable evidence dataset.

Streams raw outcomes to disk after every case. Human labels stay empty.
"""

from __future__ import annotations

import argparse
import json
import random
import time
from collections import Counter
from pathlib import Path

from app.core.config import settings
from app.core.database import SessionLocal
from app.eval import metrics, report
from app.eval.dataset import load_dataset, summarize
from app.eval.modes import ALL_MODES, ModelParams, run_case
from app.repositories.user_repo import UserRepository
from app.services.llm_client import LLMClient
from app.vector.embedding import get_embedder
from scripts.collect_runtime_evidence import corpus, digest, now, sha, write_csv, write_json


class ObservedClient:
    def __init__(self):
        self.client = LLMClient()
        self.responses = []

    def __getattr__(self, name):
        return getattr(self.client, name)

    def chat(self, messages, **kwargs):
        result = self.client.chat(messages, **kwargs)
        self.responses.append(
            {
                "model": result.model,
                "finish_reason": result.finish_reason,
                "elapsed_ms": result.elapsed_ms,
                "prompt_tokens": result.usage.prompt_tokens,
                "completion_tokens": result.usage.completion_tokens,
            }
        )
        return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence-dir", required=True)
    parser.add_argument("--limit", type=int, default=0)
    args = parser.parse_args()
    out = Path(args.evidence_dir).resolve()
    dataset = out / "campus_qa_testset.jsonl"
    cases = load_dataset(dataset)
    if args.limit:
        cases = cases[: args.limit]
    audit = json.loads((out / "dataset-audit.json").read_text(encoding="utf-8"))
    freeze = json.loads((out / "consistency-check.json").read_text(encoding="utf-8"))
    if sha(dataset) != audit["qa_dataset_sha256"] or digest(corpus()) != freeze["snapshot_sha256"]:
        raise SystemExit("Frozen dataset/corpus drifted before evaluation")
    with SessionLocal() as db:
        user = UserRepository(db).get_by_username("demo_student")
        if not user or not user.is_active:
            raise SystemExit("Existing demo_student account unavailable")
        user_id = int(user.id)
    client = ObservedClient()
    get_embedder().encode_one("实验前固定预热，不计入逐题延迟")
    tasks = []
    rng = random.Random(20261101)
    for case in cases:
        modes = list(ALL_MODES)
        rng.shuffle(modes)
        tasks.extend((case, mode) for mode in modes)
    plan = {
        "started_at": now(),
        "dataset_sha256": sha(dataset),
        "knowledge_snapshot_sha256": freeze["snapshot_sha256"],
        "seed": 20261101,
        "planned_requests": len(tasks),
        "cases": len(cases),
        "temperature": settings.llm_temperature,
        "max_tokens": settings.llm_max_tokens,
        "llm_alias": settings.llm_model,
        "reasoning_effort": settings.llm_reasoning_effort,
        "order": [{"id": c.id, "mode": m} for c, m in tasks],
        "timing_scope": "In-process real service pipeline; excludes HTTP, excludes one explicit embedding warmup. Request queue time is measured separately by HTTP concurrency script.",
        "abort_rule": "Stop after six consecutive failed outcomes; preserve all partial data.",
        "sampling_note": "One stochastic run per mode per question. Not a pristine independent holdout. No human review completed.",
    }
    write_json(out / "evaluation-plan.json", plan)
    if (out / "evaluation-raw.jsonl").exists():
        raise SystemExit("Refusing to overwrite prior raw evaluation")
    runs, outcomes, reviews = [], [], []
    started = time.perf_counter()
    failures = 0
    with (out / "evaluation-raw.jsonl").open("x", encoding="utf-8") as raw:
        for index, (case, mode) in enumerate(tasks, 1):
            client.responses = []
            stamp = now()
            if mode == "multi_agent":
                with SessionLocal() as db:
                    result = run_case(
                        case, mode=mode, client=client, db=db, user_id=user_id, params=ModelParams()
                    )
            else:
                result = run_case(case, mode=mode, client=client, params=ModelParams())
            record = result.to_dict()
            record.update(
                {
                    "question_type": case.question_type,
                    "category": case.category,
                    "difficulty": case.difficulty,
                    "should_answer": case.should_answer,
                    "corpus_origin": case.corpus_origin,
                    "annotation_status": case.annotation_status,
                    "gold_answer": case.gold_answer,
                    "required_facts": case.required_facts,
                    "expected_sources": case.expected_sources,
                    "expected_agents": case.expected_agents,
                    "started_at": stamp,
                    "finished_at": now(),
                    "observed_llm_responses": client.responses,
                    "retrieved_context": result.retrieved_context,
                    "retrieved_chunks": result.retrieved_chunks,
                    "retrieval_count_reliable": mode != "multi_agent",
                }
            )
            score = metrics.score_case(case, result, retrieved_context=result.retrieved_context)
            raw.write(json.dumps({"record": record, "score": score.to_dict()}, ensure_ascii=False) + "\n")
            raw.flush()
            runs.append(record)
            outcomes.append(score)
            reviews.append(
                {
                    "id": case.id,
                    "mode": mode,
                    "question": case.question,
                    "gold_answer": case.gold_answer,
                    "required_facts": case.required_facts,
                    "expected_sources": case.expected_sources,
                    "answer": result.answer,
                    "retrieved_context": result.retrieved_context,
                    "reviewer_1": "",
                    "correct_1": "",
                    "unsupported_claims_1": "",
                    "reviewed_at_1": "",
                    "reviewer_2": "",
                    "correct_2": "",
                    "unsupported_claims_2": "",
                    "reviewed_at_2": "",
                    "adjudicator": "",
                    "final_correct": "",
                    "has_hallucination": "",
                    "notes": "",
                }
            )
            print(
                f"[{index}/{len(tasks)}] {case.id} {mode} {result.answer_status} {result.total_latency_ms}ms auto_fact_coverage={score.answer_correctness_auto}",
                flush=True,
            )
            failures = failures + 1 if result.answer_status == "failed" else 0
            if failures >= 6:
                print("Stopping: six consecutive failures", flush=True)
                break
    document = report.build_document(
        runs=runs,
        outcomes=outcomes,
        dataset_summary=summarize(cases),
        run_config={
            **plan,
            "completed_at": now(),
            "completed_requests": len(runs),
            "elapsed_seconds": round(time.perf_counter() - started, 2),
            "modes": list(ALL_MODES),
            "question_count": len(cases),
            "model": settings.llm_model,
            "top_k": settings.retrieval_final_top_k,
            "route_provider": settings.agent_route_provider,
            "jev_enabled": settings.jev_enabled,
        },
        notes=[
            "AUTO FACT COVERAGE IS NOT HUMAN ANSWER ACCURACY. Error label LLM_HALLUCINATION is heuristic and is not a measured hallucination rate.",
            "No separate human-verified dev/holdout test set exists. No formal accuracy lift or hallucination reduction can be concluded.",
            "Mode C retrieval_count counts nodes named retrieve and misses retrieval inside domain-agent nodes; do not use that field.",
            "Mode order randomized within each question, seed 20261101; same frozen corpus/dataset and model settings.",
            "Mode C source/evidence metrics use displayed citation excerpts; Mode B uses its retrieved context. These evidence coverage scores have different context scope.",
            "Frozen corpus fingerprints checked before and after evaluation.",
        ],
    )
    document["honesty"]["statement"] = (
        "真实运行记录；自动事实覆盖率、来源和延迟可复算。人工准确率和幻觉率未测，不得将自动错误分类当作人工幻觉标注。"
    )
    report.export_all(document, out, "evaluation")
    write_csv(out / "answer-review.csv", reviews)
    write_json(
        out / "evaluation-completion.json",
        {
            "completed_at": now(),
            "completed": len(runs) == len(tasks),
            "planned": len(tasks),
            "actual": len(runs),
            "mode_counts": dict(Counter(r["experiment_mode"] for r in runs)),
            "corpus_unchanged": digest(corpus()) == freeze["snapshot_sha256"],
        },
    )
    print("Evaluation exported", flush=True)


if __name__ == "__main__":
    main()
