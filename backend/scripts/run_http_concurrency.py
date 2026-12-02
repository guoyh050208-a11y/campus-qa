"""Small real HTTP concurrency probe. Keeps rate limiting enabled and logs failures."""

from __future__ import annotations

import argparse
import json
import math
import threading
import time
import urllib.error
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from app.core.config import settings
from scripts.collect_runtime_evidence import now, write_json


def request(base, route, data=None, token=None, timeout=180):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    req = urllib.request.Request(
        base + route, data=json.dumps(data).encode() if data is not None else None, headers=headers
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, dict(r.headers), json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            body = json.loads(body)
        except json.JSONDecodeError:
            body = {"raw_error_body": body[:1000]}
        return exc.code, dict(exc.headers), body


def pct(values, p):
    return sorted(values)[max(0, math.ceil(len(values) * p) - 1)] if values else None


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--evidence-dir", required=True)
    p.add_argument("--base-url", default="http://127.0.0.1:8000")
    args = p.parse_args()
    out = Path(args.evidence_dir).resolve()
    if (out / "concurrency-requests.jsonl").exists():
        raise SystemExit("Refusing to overwrite raw concurrency log")
    # Use the already provisioned administrator account through the real login endpoint.
    code, _, body = request(
        args.base_url,
        "/api/v1/auth/login",
        {"username": settings.bootstrap_admin_username, "password": settings.bootstrap_admin_password},
    )
    if code != 200 or body.get("code") != 0:
        write_json(
            out / "concurrency-login-failure.json", {"captured_at": now(), "http_status": code, "body": body}
        )
        raise SystemExit("Configured login credentials rejected; no concurrency data invented")
    token = body["data"]["token"]["access_token"]
    # Actual single-request warmup includes API-process model loading, separately reported.
    t = time.perf_counter()
    code, headers, body = request(
        args.base_url, "/api/v1/qa/ask", {"question": "课程考核成绩有异议时如何申请复核？"}, token
    )
    write_json(
        out / "concurrency-warmup.json",
        {
            "captured_at": now(),
            "elapsed_ms": round((time.perf_counter() - t) * 1000, 2),
            "http_status": code,
            "request_id": headers.get("X-Request-ID") or body.get("request_id"),
            "body": body,
        },
    )
    if code != 200 or body.get("code") != 0:
        raise SystemExit("Real HTTP warmup failed; inspect recorded response")
    questions = [
        "学生证丢失后如何申请补办？",
        "国家励志奖学金的申请条件是什么？",
        "课程考核成绩有异议时如何申请复核？",
        "宿舍内使用电器需要遵守哪些规定？",
    ]
    write_json(
        out / "concurrency-plan.json",
        {
            "started_at": now(),
            "levels": [1, 2, 4],
            "waves_per_level": 2,
            "planned_measured_requests": 14,
            "warmup_requests": 1,
            "endpoint": "POST /api/v1/qa/ask",
            "rate_limit_enabled": settings.rate_limit_enabled,
            "rate_limit_ask": settings.rate_limit_ask,
            "request_timeout_seconds": 180,
            "sampling": "Round-robin four public campus questions; two barrier-synchronized waves at each level.",
            "limit": "A small local concurrency smoke test, not a sustained capacity/SLA test. P95 uses nearest rank and is unstable at this sample size.",
            "http_scope": "Authentication, middleware, service pipeline, persistence and response transfer included. No client retries; provider internal retries remain enabled.",
        },
    )
    records = []
    summaries = []
    with (out / "concurrency-requests.jsonl").open("x", encoding="utf-8") as raw:
        sequence = 0
        for level in [1, 2, 4]:
            begin = time.perf_counter()
            for wave in range(2):
                barrier = threading.Barrier(level)

                def one(slot, sequence=sequence, barrier=barrier, level=level, wave=wave):
                    question = questions[(sequence + slot) % len(questions)]
                    barrier.wait()
                    stamp = now()
                    started = time.perf_counter()
                    try:
                        status, headers, body = request(
                            args.base_url, "/api/v1/qa/ask", {"question": question}, token
                        )
                        data = body.get("data") or {}
                        return {
                            "started_at": stamp,
                            "finished_at": now(),
                            "concurrency": level,
                            "wave": wave + 1,
                            "slot": slot,
                            "question": question,
                            "http_status": status,
                            "business_code": body.get("code"),
                            "request_id": headers.get("X-Request-ID") or body.get("request_id"),
                            "client_elapsed_ms": round((time.perf_counter() - started) * 1000, 2),
                            "success": status == 200 and body.get("code") == 0,
                            "answer_status": data.get("answer_status"),
                            "response": body,
                        }
                    except Exception as exc:
                        return {
                            "started_at": stamp,
                            "finished_at": now(),
                            "concurrency": level,
                            "wave": wave + 1,
                            "slot": slot,
                            "question": question,
                            "http_status": None,
                            "business_code": None,
                            "success": False,
                            "client_elapsed_ms": round((time.perf_counter() - started) * 1000, 2),
                            "error_type": type(exc).__name__,
                        }

                with ThreadPoolExecutor(max_workers=level) as pool:
                    rows = list(pool.map(one, range(level)))
                for row in rows:
                    raw.write(json.dumps(row, ensure_ascii=False) + "\n")
                    raw.flush()
                    records.append(row)
                    print(
                        f"concurrency={level} wave={wave+1} slot={row['slot']} status={row['http_status']} {row['client_elapsed_ms']}ms",
                        flush=True,
                    )
                sequence += level
            elapsed = time.perf_counter() - begin
            rows = [r for r in records if r["concurrency"] == level]
            values = [r["client_elapsed_ms"] for r in rows]
            summaries.append(
                {
                    "concurrency": level,
                    "requests": len(rows),
                    "successes": sum(r["success"] for r in rows),
                    "http_status_counts": dict(Counter(str(r["http_status"]) for r in rows)),
                    "elapsed_seconds": round(elapsed, 3),
                    "throughput_rps": round(len(rows) / elapsed, 4),
                    "latency_avg_ms": round(sum(values) / len(values), 2),
                    "latency_p50_ms": pct(values, 0.5),
                    "latency_p95_ms": pct(values, 0.95),
                    "latency_max_ms": max(values),
                }
            )
    write_json(
        out / "concurrency-summary.json",
        {"completed_at": now(), "total_measured_requests": len(records), "levels": summaries},
    )
    print("HTTP concurrency probe completed", flush=True)


if __name__ == "__main__":
    main()
