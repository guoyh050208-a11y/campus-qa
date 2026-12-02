"""（验收辅助）直接打一条问答，确认「有来源」链路在容器化环境里真的可用。

用法（在仓库根目录，栈已启动时）：
    python deploy/scripts/probe_qa.py --env-file deploy/.env.prod
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def read_env(env_file: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in env_file.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        values[key.strip()] = value.strip()
    return values


def call(url: str, *, body: dict | None = None, token: str | None = None, timeout: int = 300):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(url, data=data, method="POST" if body is not None else "GET")  # noqa: S310
    request.add_header("Content-Type", "application/json")
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
        return json.loads(response.read().decode("utf-8"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="容器化环境问答链路探针")
    parser.add_argument("--env-file", default=str(REPO_ROOT / "deploy" / ".env.prod"))
    parser.add_argument("--question", default="学生申诉的期限是怎么规定的？")
    args = parser.parse_args(argv)

    env = read_env(Path(args.env_file))
    base = f"http://127.0.0.1:{env.get('WEB_PORT', '8080')}"
    login = call(f"{base}/api/v1/auth/login",
                 body={"username": env["BOOTSTRAP_ADMIN_USERNAME"],
                       "password": env["BOOTSTRAP_ADMIN_PASSWORD"]})
    token = login["data"]["token"]["access_token"]
    answer = call(f"{base}/api/v1/qa/ask", body={"question": args.question}, token=token)
    data = answer["data"]
    print("question      :", args.question)
    print("answer_status :", data["answer_status"])
    print("evidence      :", data["evidence_status"])
    print("route source  :", (data.get("route") or {}).get("source"))
    print("citations     :", len(data["citations"]))
    for item in data["citations"][:3]:
        print(f"  - {item['title']} 第 {item['page_number']} 页 [{item['effective_status']}]")
    print("answer excerpt:", (data["answer"] or "")[:160].replace("\n", " "))
    return 0


if __name__ == "__main__":
    sys.exit(main())
