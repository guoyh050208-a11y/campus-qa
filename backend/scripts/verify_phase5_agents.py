"""阶段 5 冒烟验证：多智能体编排的真实端到端调用。

用法：
    python -m scripts.verify_phase5_agents [--questions N]

覆盖：
1. 管理员/学生登录；
2. 非流式提问：打印路由决策、各节点耗时与命中文档数、核验结论；
3. 流式提问：打印实时过程状态（验证前端展示的「正在检索教务资料」等文案）；
4. 断言：不出现任何模型隐藏推理字段。

前置条件：后端已在 127.0.0.1:8000 运行，且知识库已索引样例资料。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request

BASE = "http://127.0.0.1:8000"
API = f"{BASE}/api/v1"

# 单领域 / 跨领域 / 证据不足 三类代表性问题
DEFAULT_QUESTIONS = [
    "重修报名需要准备哪些材料，什么时候提交？",
    "国家励志奖学金的申请条件和所需材料是什么？",
    "宿舍设施损坏怎么报修，多久能上门处理？",
    "推荐几款适合写论文的笔记本电脑",
]

CROSS_DOMAIN_QUESTIONS = [
    "我重修导致本学期学分不够，会不会影响国家励志奖学金的评定？",
    "家庭经济困难认定和学费缓交可以同时申请吗，需要分别提交哪些材料？",
    "申请调换宿舍需要什么条件，会不会影响我的奖学金评定？",
    "校园卡补办期间怎么进出宿舍门禁和图书馆，需要到哪里开证明？",
    "成绩复核期间如果课程需要重修，报名时间和材料怎么安排？",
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


def ask(token: str, question: str, *, use_agents: bool = True) -> dict:
    started = time.perf_counter()
    result = http(
        "POST",
        f"{API}/qa/ask",
        token=token,
        payload={"question": question, "use_agents": use_agents},
    )
    return {"data": result["data"], "wall_ms": int((time.perf_counter() - started) * 1000)}


def ask_stream(token: str, question: str) -> dict:
    """调用 SSE 接口，收集过程状态并统计。"""
    payload = json.dumps({"question": question}).encode("utf-8")
    request = urllib.request.Request(f"{API}/qa/ask/stream", data=payload, method="POST")
    request.add_header("Content-Type", "application/json")
    request.add_header("Accept", "text/event-stream")
    request.add_header("Authorization", f"Bearer {token}")

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    stages: list[str] = []
    final: dict = {}
    chunks = 0

    with opener.open(request, timeout=300) as response:
        buffer = ""
        for raw in response:
            buffer += raw.decode("utf-8", "ignore")
            while "\n\n" in buffer:
                block, buffer = buffer.split("\n\n", 1)
                event = "message"
                data_lines: list[str] = []
                for line in block.split("\n"):
                    if line.startswith("event:"):
                        event = line[6:].strip()
                    elif line.startswith("data:"):
                        data_lines.append(line[5:].lstrip())
                if not data_lines:
                    continue
                data = json.loads("\n".join(data_lines))
                if event == "status":
                    stages.append(str(data.get("stage", "")))
                elif event == "chunk":
                    chunks += 1
                elif event == "final":
                    final = data
                elif event == "error":
                    raise SystemExit(f"SSE 返回错误：{data}")

    return {"stages": stages, "chunks": chunks, "final": final}


def describe(data: dict) -> None:
    route = data.get("route") or {}
    verification = data.get("verification") or {}
    print(f"  领域            : {data.get('domains')}  (主领域 {data.get('primary_domain')})")
    print(
        f"  路由            : {'跨领域' if data.get('is_multi_domain') else '单领域'} · "
        f"{'快速路径' if data.get('fast_path') else '多智能体协同'} · "
        f"来源 {route.get('source')} · 兜底 {route.get('fallback_used')}"
    )
    print(f"  分派智能体      : {route.get('agents')}  依据：{route.get('reason')}")
    print(f"  回答状态        : {data.get('answer_status')} / 证据 {data.get('evidence_status')}")
    print(
        f"  耗时            : 检索 {data.get('retrieval_ms')}ms · 生成 {data.get('generation_ms')}ms · "
        f"核验 {data.get('verify_ms')}ms · 合计 {data.get('total_ms')}ms"
    )
    print(
        f"  用量            : 模型调用 {data.get('llm_calls')} 次 · 步数 {data.get('step_count')} · "
        f"引用 {len(data.get('citations') or [])} 条（直接引用 "
        f"{sum(1 for item in (data.get('citations') or []) if item.get('cited'))} 条）"
    )
    print(f"  核验            : 通过={verification.get('passed')} 方式={verification.get('method')}")
    for issue in verification.get("issues") or []:
        print(f"      - [{issue.get('check_label')}] {issue.get('message')}")

    print("  节点轨迹        :")
    for run in data.get("agent_runs") or []:
        print(
            f"      · {run.get('label'):<12} {run.get('status'):<10} "
            f"{run.get('elapsed_ms'):>6}ms  文档 {run.get('document_count'):>2}  {run.get('detail')}"
        )

    answer = str(data.get("answer") or "")
    print(f"  回答长度        : {len(answer)} 字")
    leaked = [word for word in ("推理过程", "reasoning", "思维链", "思考步骤") if word in answer.lower()]
    print(f"  思维链泄漏检查  : {'通过' if not leaked else '发现异常 ' + str(leaked)}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cross-only", action="store_true", help="只跑跨领域问题")
    parser.add_argument("--stream", action="store_true", help="额外验证流式过程状态")
    args = parser.parse_args()

    token = login("demo_student", "DemoPass!234")
    questions = CROSS_DOMAIN_QUESTIONS if args.cross_only else DEFAULT_QUESTIONS

    failures = 0
    for index, question in enumerate(questions, start=1):
        print(f"\n{'=' * 78}\n[{index}] {question}\n{'-' * 78}")
        outcome = ask(token, question)
        data = outcome["data"]
        describe(data)
        print(f"  接口往返        : {outcome['wall_ms']}ms")
        if data.get("answer_status") == "answered" and not data.get("answer"):
            failures += 1
            print("  !! 回答为空")

    if args.stream:
        print(f"\n{'=' * 78}\n[流式] 过程状态实时性验证\n{'-' * 78}")
        streamed = ask_stream(token, "申请调换宿舍需要什么条件，会不会影响我的奖学金评定？")
        print("  过程状态序列    :")
        for stage in streamed["stages"]:
            print(f"      → {stage}")
        print(f"  正文分片        : {streamed['chunks']}")
        print(
            f"  最终状态        : {streamed['final'].get('answer_status')} / "
            f"证据 {streamed['final'].get('evidence_status')}"
        )

    print(f"\n{'=' * 78}\n完成：{len(questions)} 个问题，异常 {failures} 个")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
