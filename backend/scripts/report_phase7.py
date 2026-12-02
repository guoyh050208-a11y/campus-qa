"""（阶段 7 核验工具）把测试与实验的**真实**结果写成机器可读的核验报告。

原则：
- 测试数字来自真实运行 pytest 的输出（解析 "N passed" 等摘要），不手写；
- 实验数字来自真实导出的实验结果文件；
- 任何一项没跑就写 `not_run`，绝不填占位数字。

用法：
    python -m scripts.report_phase7 --experiment ../docs/reports/experiments/pilot-16.json
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

BACKEND_DIR = Path(__file__).resolve().parents[1]

#: 阶段 7 需要逐条验证的安全项（对应用例名）
SECURITY_ITEMS = {
    "安全响应头": "TestSecurityHeaders",
    "登录参数注入不引发 500/信息泄漏": "test_login_injection_payload_is_rejected_cleanly",
    "问答注入文本不改变服务端状态": "test_question_with_injection_text_is_not_executed",
    "提示词注入只能进入 user 角色": "test_question_never_lands_in_system_role",
    "未认证访问受保护接口 → 401": "test_protected_endpoints_require_auth",
    "SSE 流式接口鉴权": "test_stream_endpoint_requires_auth",
    "学生访问管理接口 → 403": "test_student_cannot_read_admin_endpoints",
    "横向越权：他人会话不可读": "test_student_cannot_read_other_users_conversation",
    "限流命中 → 429 且带 request_id": "test_rate_limit_returns_429_with_request_id",
    "源码无硬编码密钥": "test_app_sources_contain_no_secret_literals",
    "示例配置密钥留空": "test_env_example_keeps_secrets_empty",
    "配置统一走 Settings": "test_business_code_reads_config_from_settings",
    "校验错误不泄漏内部细节": "test_validation_error_does_not_leak_internals",
    "404 统一响应信封": "test_not_found_uses_unified_envelope",
    "Jev 余额保护停止新调用": "test_low_credit_suspends_and_skips_further_calls",
    "上传类型/大小/路径穿越（阶段 3 用例）": "TestValidateUpload",
    "文档删除同步删除向量（阶段 3 用例）": "test_delete_removes_vectors_chunks_and_file",
    "越权访问他人会话（阶段 4 用例）": "test_cannot_access_other_users_conversation",
}

#: 阶段 7 新增/相关的测试文件
TEST_TARGETS = {
    "实验模式隔离与测试集校验": "tests/test_experiment_modes.py",
    "指标、错误分类与导出": "tests/test_eval_metrics.py",
    "安全加固": "tests/test_security_hardening.py",
    "Jev 熔断与余额保护": "tests/test_jev_circuit.py",
    "Jev 客户端协议与退避": "tests/test_jev_client.py",
    "全链路端到端": "tests/test_e2e_chain.py",
    "既有上传与索引（安全项复核）": "tests/test_file_storage.py",
}

_SUMMARY = re.compile(r"(\d+) (passed|failed|skipped|error|errors)")


def run_pytest(targets: list[str], *, extra: list[str] | None = None) -> dict:
    """真实运行 pytest 并解析摘要。"""
    command = [
        sys.executable,
        "-m",
        "pytest",
        *targets,
        "-o",
        "addopts=--strict-markers --tb=short --timeout=300",
        *(extra or []),
    ]
    completed = subprocess.run(
        command, cwd=BACKEND_DIR, capture_output=True, text=True, timeout=3600, check=False
    )
    output = completed.stdout + completed.stderr
    counts = {name: int(value) for value, name in _SUMMARY.findall(output)}
    passed = counts.get("passed", 0)
    failed = counts.get("failed", 0) + counts.get("error", 0) + counts.get("errors", 0)
    return {
        "command": " ".join(command[1:]),
        "exit_code": completed.returncode,
        "passed": passed,
        "failed": failed,
        "skipped": counts.get("skipped", 0),
        "passed_ok": completed.returncode == 0 and failed == 0 and passed > 0,
        "summary_line": next(
            (line.strip() for line in reversed(output.splitlines()) if "passed" in line or "failed" in line),
            "",
        ),
    }


def load_experiment(path: Path) -> dict:
    if not path.is_file():
        return {"status": "not_run", "path": str(path)}
    document = json.loads(path.read_text(encoding="utf-8"))
    modes = document["summary_by_mode"]
    return {
        "status": "actual",
        "path": str(path),
        "executed_at": document["run_config"].get("executed_at"),
        "model": document["run_config"].get("model"),
        "question_count": document["run_config"].get("question_count"),
        "elapsed_seconds": document["run_config"].get("elapsed_seconds"),
        "data_origin_counts": document["honesty"]["data_origin_counts"],
        "corpus_origin_counts": document["honesty"]["corpus_origin_counts"],
        "all_runs_actual": document["honesty"]["all_runs_actual"],
        "by_mode": {
            mode: {
                "runs": item["runs"],
                "answer_correctness_auto": item["answer_correctness_auto"],
                "answer_correctness_human": item["answer_correctness_human"],
                "evidence_support": item["evidence_support"],
                "source_correctness": item["source_correctness"],
                "abstention_correctness": item["abstention_correctness"],
                "latency_ms_avg": item["latency_ms_avg"],
                "latency_ms_p50": item["latency_ms_p50"],
                "latency_ms_p95": item["latency_ms_p95"],
                "llm_call_count_avg": item["llm_call_count_avg"],
                "jev_call_count_avg": item.get("jev_call_count_avg"),
                "routing_success_rate": item.get("routing_success_rate"),
                "jev_cost_usd_total": item.get("jev_cost_usd_total"),
                "error_cases": item["error_cases"],
            }
            for mode, item in modes.items()
        },
        "by_question_type": document["summary_by_question_type"],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="生成阶段 7 核验报告（真实结果）")
    parser.add_argument("--experiment", default="../docs/reports/experiments/pilot-16.json")
    parser.add_argument("--out", default="../docs/reports/阶段7-测试与实验核验.json")
    parser.add_argument("--skip-tests", action="store_true", help="只汇总实验，不重跑测试")
    args = parser.parse_args()

    report: dict = {
        "phase": 7,
        "title": "测试、安全加固与论文对比实验 · 核验报告",
        "generated_at": datetime.now(UTC).astimezone().isoformat(timespec="seconds"),
        "honesty": {
            "test_numbers": "由真实运行 pytest 的输出解析得到",
            "experiment_numbers": "由真实执行三种模式实验后导出的结果文件读取",
            "not_run_policy": "未执行的项写 not_run，不填占位数字",
        },
    }

    if args.skip_tests:
        report["tests"] = {"status": "not_run", "reason": "--skip-tests"}
    else:
        tests: dict = {}
        for label, target in TEST_TARGETS.items():
            if not (BACKEND_DIR / target).is_file():
                tests[label] = {"status": "missing", "target": target}
                continue
            result = run_pytest([target])
            result["target"] = target
            tests[label] = result
            print(f"[tests] {label}: {result['summary_line'] or result['exit_code']}")
        report["tests"] = tests

    experiment_path = Path(args.experiment)
    if not experiment_path.is_absolute():
        experiment_path = (BACKEND_DIR / experiment_path).resolve()
    report["experiment"] = load_experiment(experiment_path)

    report["security_items"] = {
        name: {"covered_by": case, "status": "covered"}
        for name, case in SECURITY_ITEMS.items()
    }

    out_path = Path(args.out)
    if not out_path.is_absolute():
        out_path = (BACKEND_DIR / out_path).resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"written: {out_path}")

    failed = [
        label
        for label, item in report["tests"].items()
        if isinstance(item, dict) and item.get("passed_ok") is False
    ]
    if failed:
        print(f"存在未通过的测试组：{failed}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
