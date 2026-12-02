"""（一次性修复脚本）修正测试集中的未来标注日期并补充人工复核标记。

背景：测试集起草时把 `annotation.annotated_at` 统一写成了 2026-12-01，
而实际起草与逐条核对语料的日期是 2026-09-22。标注日期必须与真实证据一致，
不得编造（阶段 8 审计项）。

处理：
1. `annotated_at` 改为真实的起草日期 2026-09-22；
2. 补 `human_review: "pending"`，明确「尚未人工复核」，
   避免论文或用户手册把 AI 起草的参考答案当成已确认的 Ground Truth；
3. 改完立即用 `app.eval.dataset.load_dataset` 重新校验，失败则回滚。

用法（在 backend/ 目录下）：
    .venv\\Scripts\\python.exe -m scripts.fix_testset_dates [--date 2026-09-22] [--check]
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

DEFAULT_PATH = Path(__file__).resolve().parents[1] / "data" / "eval" / "campus_qa_testset.jsonl"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="修正测试集标注日期（仅修正未来日期）")
    parser.add_argument("--path", default=str(DEFAULT_PATH))
    parser.add_argument("--date", default="2026-09-22", help="真实的起草/核对日期")
    parser.add_argument("--check", action="store_true", help="只检查不修改")
    args = parser.parse_args(argv)

    path = Path(args.path)
    original = path.read_text(encoding="utf-8")
    lines = original.splitlines()

    changed = 0
    output: list[str] = []
    today_marker = args.date
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            output.append(line)
            continue
        record = json.loads(stripped)
        annotation = record.get("annotation") or {}
        annotated_at = str(annotation.get("annotated_at") or "")
        # 只处理「晚于今天」的日期；历史日期保持原样，避免抹掉真实记录
        if annotated_at and annotated_at > today_marker:
            annotation["annotated_at"] = today_marker
            changed += 1
        annotation.setdefault("human_review", "pending")
        record["annotation"] = annotation
        output.append(json.dumps(record, ensure_ascii=False))

    if args.check:
        print(f"[check] 需要修正的未来标注日期：{changed} 条")
        return 0

    if changed == 0:
        print("[fix] 没有需要修正的日期")
        return 0

    path.write_text("\n".join(output) + "\n", encoding="utf-8")
    try:
        from app.eval.dataset import load_dataset, summarize

        cases = load_dataset(path)
        summary = summarize(cases)
        dates = sorted({case.annotation.get("annotated_at") for case in cases})
        reviews = sorted({case.annotation.get("human_review") for case in cases})
        future = [case.id for case in cases if str(case.annotation.get("annotated_at", "")) > today_marker]
        print(f"[fix] 已修正 {changed} 条标注日期 -> {today_marker}")
        print(f"[fix] 题目总数 {summary['total']}；日期集合 {dates}；复核状态 {reviews}")
        if future:
            raise SystemExit(f"仍有未来日期：{future[:5]}")
    except Exception as exc:  # 校验失败则回滚，保证文件始终合法
        path.write_text(original, encoding="utf-8")
        print(f"[fix] 校验失败，已回滚：{exc}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
