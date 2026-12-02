"""查询 PyPI 是否提供指定包的 cp313 预编译 wheel（绕过系统代理）。

用途：本机无 Rust 工具链，若 tokenizers 等包没有 cp313 wheel 就必须换方案。
"""

from __future__ import annotations

import json
import re
import sys
import urllib.request

# 关闭代理探测
urllib.request.getproxies = lambda: {}  # type: ignore[assignment]

PACKAGES = ["tokenizers", "transformers", "FlagEmbedding", "sentence-transformers", "onnxruntime", "torch"]
PY_TAG = "cp313"


def fetch_json(url: str) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": "probe/1.0"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def main() -> int:
    for name in PACKAGES:
        try:
            data = fetch_json(f"https://pypi.org/pypi/{name}/json")
        except Exception as exc:  # noqa: BLE001
            print(f"{name}: 查询失败 {type(exc).__name__}: {exc}")
            continue

        version = data["info"]["version"]
        files = data["releases"].get(version, [])
        win_cp313 = [
            f["filename"]
            for f in files
            if PY_TAG in f["filename"] and ("win_amd64" in f["filename"] or f["filename"].endswith(".tar.gz"))
        ]
        any_win = [f["filename"] for f in files if "win_amd64" in f["filename"]]
        print(f"{name} {version}:")
        print(f"   cp313/win 或 sdist: {win_cp313 if win_cp313 else '（无）'}")
        print(f"   win_amd64 共 {len(any_win)} 个，示例: {any_win[:2]}")

        # 进一步列出最近 5 个版本中是否存在 cp313 win wheel
        versions = [v for v in data["releases"] if re.match(r"^\d", v)]
        versions.sort(key=lambda s: [int(x) for x in re.findall(r"\d+", s)[:3]], reverse=True)
        hits = []
        for v in versions[:40]:
            for f in data["releases"][v]:
                if PY_TAG in f["filename"] and "win_amd64" in f["filename"]:
                    hits.append(v)
                    break
            if len(hits) >= 3:
                break
        print(f"   含 cp313 win wheel 的可用版本（近 40 个）: {hits if hits else '（无）'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
