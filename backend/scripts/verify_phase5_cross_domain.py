"""阶段 5 验收脚本：跨领域问题的路由与最终回答验证。

用法（后端需已启动并索引样例知识库）：
    python -m scripts.verify_phase5_cross_domain

产出：
- 控制台逐题打印：路由决策、分派的智能体、各节点耗时与命中资料数、
  核验结论、引用来源、最终回答全文；
- `docs/reports/阶段5-跨领域路由与回答验证.json`：结构化结果，便于写入阶段文档。

与前端的差异：本脚本直接调用非流式接口 `/qa/ask`，因此可以完整拿到
路由决策、节点轨迹与核验结论，而不只是流式增量。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

BASE = "http://127.0.0.1:8000"
API = f"{BASE}/api/v1"
PROJECT_DIR = Path(__file__).resolve().parents[2]
REPORT_PATH = PROJECT_DIR / "docs" / "reports" / "阶段5-跨领域问题验证结果.json"

# 五个跨领域问题：每个都同时涉及两个及以上不同归口部门的事项
CROSS_DOMAIN_QUESTIONS = [
    "我重修导致成绩不理想，会不会影响国家励志奖学金的评定？",
    "家庭经济困难认定和学费缓交可以同时申请吗，需要分别提交哪些材料？",
    "申请调换宿舍需要什么条件，会不会影响我的奖学金评定？",
    "校园卡补办期间怎么进出宿舍门禁和图书馆，需要到哪里开证明？",
    "重修成绩会记入成绩单吗，另外宿舍报修要在哪里提交？",
]

# 对照组：单领域问题，用于证明「简单问题不会启动全部智能体」
SINGLE_DOMAIN_QUESTIONS = [
    "重修报名需要准备哪些材料，什么时候提交？",
    "宿舍设施损坏怎么报修，多久能上门处理？",
]


def http(method: str, url: str, *, token: str | None = None, payload: dict | None = None) -> dict:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = urllib.request.Request(url, data=data, method=method)
    request.add_header("Content-Type", "application/json")
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=300) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "ignore")
        raise SystemExit(f"HTTP {exc.code} {url}\n{body[:800]}") from exc


def login(username: str, password: str) -> str:
    result = http("POST", f"{API}/auth/login", payload={"username": username, "password": password})
    return str(result["data"]["token"]["access_token"])


def ask(token: str, question: str) -> dict:
    started = time.perf_counter()
    data = http("POST", f"{API}/qa/ask", token=token, payload={"question": question})["data"]
    data["wall_ms"] = int((time.perf_counter() - started) * 1000)
    return data


def render(data: dict) -> str:
    route = data.get("route") or {}
    verification = data.get("verification") or {}
    lines: list[str] = []

    lines.append(f"  领域          : {data.get('domains')}（主领域 {data.get('primary_domain')}）")
    lines.append(
        f"  路由          : {'跨领域协同' if data.get('is_multi_domain') else '单领域快速路径'}"
        f" · 复杂度 {route.get('complexity')} · 判定来源 {route.get('source')}"
        f" · 兜底 {route.get('fallback_used')}"
    )
    lines.append(f"  路由依据      : {route.get('reason')}")
    lines.append(f"  分派智能体    : {route.get('agents')}")
    for plan in route.get("plans") or []:
        lines.append(f"      · {plan.get('agent'):<16} 子问题：{plan.get('sub_question')}")
    lines.append(
        f"  结果          : {data.get('answer_status')} / 证据 {data.get('evidence_status')}"
        f" · 引用 {len(data.get('citations') or [])} 条"
        f"（直接引用 {sum(1 for item in (data.get('citations') or []) if item.get('cited'))} 条）"
    )
    lines.append(
        f"  耗时          : 检索 {data.get('retrieval_ms')}ms · 生成 {data.get('generation_ms')}ms"
        f" · 核验 {data.get('verify_ms')}ms · 合计 {data.get('total_ms')}ms"
        f"（接口往返 {data.get('wall_ms')}ms）"
    )
    lines.append(f"  用量          : 步数 {data.get('step_count')} · 模型调用 {data.get('llm_calls')} 次")
    lines.append(
        f"  核验          : 通过={verification.get('passed')} 方式={verification.get('method')}"
        f" · 引用 {verification.get('cited_count')}/{verification.get('citation_count')}"
    )
    for issue in verification.get("issues") or []:
        lines.append(f"      ! [{issue.get('check_label')}] {issue.get('message')}")

    lines.append("  节点轨迹      :")
    for run in data.get("agent_runs") or []:
        lines.append(
            f"      · {run.get('label')!s:<14} {run.get('status')!s:<10}"
            f" {int(run.get('elapsed_ms') or 0):>6}ms  文档 {int(run.get('document_count') or 0):>2}"
            f"  {run.get('detail')}"
        )

    if data.get("citations"):
        lines.append("  引用来源      :")
        for item in data["citations"]:
            # 用 ASCII 标记：Windows 控制台默认 GBK，无法输出 ✓ 等符号
            mark = "[已引用]" if item.get("cited") else "[备选]"
            lines.append(
                f"      [{item.get('index')}]{mark} 《{item.get('title')}》"
                f" {item.get('department')} · {item.get('heading')}"
                f" · 第 {item.get('page_number')} 页 · {item.get('published_text')}"
            )

    lines.append("  -- 最终回答 --")
    for line in str(data.get("answer") or "").splitlines():
        lines.append(f"  {line}")

    # 思维链泄漏检查
    blob = json.dumps(data, ensure_ascii=False)
    leaked = [
        word
        for word in ("推理过程", "思考步骤", "思维链", "reasoning_content", "chain_of_thought")
        if word in blob
    ]
    lines.append(f"  思维链泄漏检查: {'通过' if not leaked else '发现异常 ' + str(leaked)}")
    return "\n".join(lines)


def main() -> int:
    # Windows 控制台默认 GBK：把标准输出切到 UTF-8，避免中文与符号写入失败
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser()
    parser.add_argument("--username", default="demo_student")
    parser.add_argument("--password", default="DemoPass!234")
    parser.add_argument("--no-report", action="store_true", help="不写 JSON 报告")
    args = parser.parse_args()

    token = login(args.username, args.password)
    report: dict = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "account": args.username,
        "cross_domain": [],
        "single_domain": [],
    }

    print("=" * 90)
    print("一、跨领域问题：路由与最终回答验证")
    print("=" * 90)
    for index, question in enumerate(CROSS_DOMAIN_QUESTIONS, start=1):
        print(f"\n[{index}/{len(CROSS_DOMAIN_QUESTIONS)}] 问题：{question}")
        print("-" * 90)
        data = ask(token, question)
        print(render(data))
        report["cross_domain"].append({"question": question, "result": data})

    print("\n" + "=" * 90)
    print("二、对照：单领域问题不应启动全部智能体")
    print("=" * 90)
    for index, question in enumerate(SINGLE_DOMAIN_QUESTIONS, start=1):
        print(f"\n[{index}/{len(SINGLE_DOMAIN_QUESTIONS)}] 问题：{question}")
        print("-" * 90)
        data = ask(token, question)
        print(render(data))
        report["single_domain"].append({"question": question, "result": data})

    # ---- 汇总 ----
    print("\n" + "=" * 90)
    print("三、汇总")
    print("=" * 90)
    rows = []
    for item in report["cross_domain"]:
        data = item["result"]
        route = data.get("route") or {}
        rows.append(
            (
                item["question"],
                "跨领域" if data.get("is_multi_domain") else "单领域",
                ",".join(route.get("agents") or []),
                len(data.get("agent_runs") or []),
                len(data.get("citations") or []),
                (data.get("verification") or {}).get("passed"),
                data.get("total_ms"),
            )
        )
    header = ("问题", "类型", "分派智能体", "节点数", "引用", "核验通过", "总耗时ms")
    widths = [46, 8, 34, 6, 5, 8, 9]
    print("  " + "".join(str(h).ljust(w) for h, w in zip(header, widths, strict=False)))
    for row in rows:
        print("  " + "".join(str(cell).ljust(w) for cell, w in zip(row, widths, strict=False)))

    all_results = [*report["cross_domain"], *report["single_domain"]]
    single_ok = all(not item["result"].get("is_multi_domain") for item in report["single_domain"])
    cross_ok = all(item["result"].get("is_multi_domain") for item in report["cross_domain"])
    answered = sum(1 for item in all_results if item["result"].get("answer_status") == "answered")
    degraded = [item["question"] for item in all_results if item["result"].get("degraded")]
    verify_failed = [
        item["question"]
        for item in all_results
        if (item["result"].get("verification") or {}).get("passed") is False
    ]
    leaked = [
        item["question"]
        for item in all_results
        if any(
            word in json.dumps(item["result"], ensure_ascii=False)
            for word in ("推理过程", "思考步骤", "思维链", "reasoning_content")
        )
    ]

    print(
        f"\n  跨领域判定全部正确      : {cross_ok}"
        f"\n  单领域未启动多智能体    : {single_ok}"
        f"\n  成功作答                : {answered}/{len(all_results)}"
        f"\n  降级（模型不可用或预算）: {len(degraded)}"
        f"\n  核验未通过              : {len(verify_failed)}"
        f"\n  思维链泄漏              : {len(leaked)}"
    )
    if degraded:
        print("  降级问题：")
        for question in degraded:
            print(f"    - {question}")
    if verify_failed:
        print("  核验未通过的问题：")
        for question in verify_failed:
            print(f"    - {question}")

    if not args.no_report:
        REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
        REPORT_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n  报告已写入：{REPORT_PATH}")

    return 0 if (cross_ok and single_ok and not leaked) else 1


if __name__ == "__main__":
    sys.exit(main())
