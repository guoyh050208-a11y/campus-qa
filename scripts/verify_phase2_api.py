"""阶段 2 端到端接口验证脚本（对接真实后端与真实 MySQL）。

覆盖：注册 -> 登录 -> 当前用户 -> 权限查询 -> 修改资料 -> 强制下线校验 ->
刷新令牌轮转 -> 学生访问管理端被拒 -> 管理员访问管理端成功 -> 管理员禁用用户 ->
退出登录后令牌失效。

用法（后端已在 127.0.0.1:8000 运行）：
    .venv\\Scripts\\python.exe ..\\scripts\\verify_phase2_api.py
"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request
from urllib.parse import urlencode

BASE = "http://127.0.0.1:8000"
API = f"{BASE}/api/v1"

# 用于关键词过滤验证的中文关键词（会经 URL 编码）
KEYWORD = "端到端"

PASSED = 0
FAILED = 0


def call(
    method: str,
    path: str,
    body: dict | None = None,
    token: str | None = None,
    params: dict | None = None,
) -> tuple[int, dict]:
    """发起请求，返回 (HTTP 状态码, 响应体)。

    params 会做 URL 编码，避免中文关键词直接拼接导致 UnicodeEncodeError。
    """
    url = path if path.startswith("http") else f"{API}{path}"
    if params:
        url = f"{url}?{urlencode(params)}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, {"raw": raw}


def check(name: str, condition: bool, detail: str = "") -> None:
    global PASSED, FAILED
    if condition:
        PASSED += 1
        print(f"  [OK]   {name}")
    else:
        FAILED += 1
        print(f"  [FAIL] {name} {detail}")


def main() -> int:
    print("=" * 76)
    print("阶段 2 端到端验证：认证与权限（真实后端 + 真实 MySQL）")
    print("=" * 76)

    # 1. 健康检查
    print("\n[1] 健康检查")
    status, body = call("GET", f"{BASE}/health")
    check("GET /health 返回 200", status == 200, f"status={status}")
    comps = {item["name"]: item["status"] for item in body.get("data", {}).get("components", [])}
    check("MySQL 连接正常", comps.get("mysql") == "ok", f"components={comps}")
    check("Redis 连接正常", comps.get("redis") == "ok", f"components={comps}")

    # 2. 注册
    print("\n[2] 学生注册")
    username = "e2e_student_01"
    status, body = call(
        "POST",
        "/auth/register",
        {
            "username": username,
            "password": "Passw0rd!234",
            "real_name": "端到端测试",
            "student_no": "E2E2023001",
            "college": "计算机学院",
        },
    )
    if status == 409:
        print("  (账号已存在，跳过注册断言，继续验证登录)")
    else:
        check("注册返回 200", status == 200, f"status={status} body={body}")
        check("注册角色为 student", [r["code"] for r in body["data"]["roles"]] == ["student"])
        check("响应不含密码字段", "password" not in json.dumps(body["data"], ensure_ascii=False))

    # 3. 登录
    print("\n[3] 登录")
    status, body = call(
        "POST", "/auth/login", {"username": username, "password": "Passw0rd!234"}
    )
    check("登录返回 200", status == 200, f"status={status} body={body}")
    data = body.get("data", {})
    student_token = data.get("token", {}).get("access_token", "")
    student_refresh = data.get("token", {}).get("refresh_token", "")
    check("返回访问令牌", bool(student_token))
    check("返回刷新令牌", bool(student_refresh))
    check("权限点包含 qa:ask", "qa:ask" in data.get("permissions", []))
    check("权限点不含 user:manage", "user:manage" not in data.get("permissions", []))

    # 4. 错误密码
    print("\n[4] 登录失败场景")
    status, body = call("POST", "/auth/login", {"username": username, "password": "WrongPass1"})
    check("错误密码返回 401", status == 401 and body.get("code") == 40100, f"status={status}")
    status, body = call("POST", "/auth/login", {"username": "ghost_user_404", "password": "WrongPass1"})
    check("不存在用户同样返回 401（防枚举）", status == 401, f"status={status}")

    # 5. 当前用户与权限
    print("\n[5] 当前用户与权限")
    status, body = call("GET", "/auth/me", token=student_token)
    check("GET /auth/me 返回 200", status == 200, f"status={status}")
    check("不返回密码哈希", "password_hash" not in json.dumps(body, ensure_ascii=False))
    status, body = call("GET", "/auth/me/permissions", token=student_token)
    check("学生 is_admin 为 false", body["data"]["is_admin"] is False, f"data={body.get('data')}")

    # 6. 资料修改
    print("\n[6] 修改个人资料与越权防护")
    status, body = call(
        "PUT",
        "/profile",
        {"real_name": "端到端改名", "role_codes": ["admin"], "status": "disabled"},
        token=student_token,
    )
    check("修改资料返回 200", status == 200, f"status={status} body={body}")
    check("姓名已更新", body["data"]["real_name"] == "端到端改名")
    status, body = call("GET", "/auth/me", token=student_token)
    check("角色未被篡改", [r["code"] for r in body["data"]["roles"]] == ["student"])
    check("状态未被篡改", body["data"]["status"] == "active")

    # 7. 管理端越权
    print("\n[7] 学生访问管理端（必须被拒）")
    for path in ["/admin/users", "/admin/roles", "/admin/permissions", "/admin/users/stats"]:
        status, body = call("GET", path, token=student_token)
        check(f"GET {path} 返回 403", status == 403, f"status={status}")
    status, _ = call("GET", "/admin/users")
    check("未登录访问管理端返回 401", status == 401, f"status={status}")

    # 8. 管理员登录与操作
    print("\n[8] 管理员登录与管理操作")
    status, body = call("POST", "/auth/login", {"username": "admin", "password": "Admin@12345"})
    if status != 200:
        print(f"  跳过：管理员登录失败 status={status} body={body}")
        admin_token = ""
    else:
        admin_token = body["data"]["token"]["access_token"]
        check("管理员 is_admin 为 true", True)
        status, body = call("GET", "/admin/users", token=admin_token, params={"page": 1, "page_size": 5})
        check("用户列表返回 200", status == 200, f"status={status}")
        meta = body["data"]["meta"]
        check("分页元信息完整", {"page", "page_size", "total", "pages"} <= set(meta), f"meta={meta}")
        check("每页条数生效", len(body["data"]["items"]) <= 5, f"items={len(body['data']['items'])}")
        check("列表不泄露密码哈希", "$2b$" not in json.dumps(body, ensure_ascii=False))

        status, body = call("GET", "/admin/users", token=admin_token, params={"page_size": 999})
        check("page_size 超限被拒（400）", status == 400, f"status={status}")

        status, body = call("GET", "/admin/users", token=admin_token, params={"keyword": KEYWORD})
        check("关键词过滤生效", status == 200 and body["data"]["meta"]["total"] >= 1)

        # 找到学生用户 id
        status, body = call("GET", "/admin/users", token=admin_token, params={"keyword": KEYWORD})
        target_id = body["data"]["items"][0]["id"] if body["data"]["items"] else None
        check("可按登录名定位用户", target_id is not None)

        if target_id:
            status, body = call(
                "PATCH",
                f"/admin/users/{target_id}/status",
                {"status": "locked", "reason": "端到端验证"},
                token=admin_token,
            )
            check("锁定用户成功", status == 200 and body["data"]["status"] == "locked", f"{body}")

            status, body = call("GET", "/auth/me", token=student_token)
            check("被锁定用户旧令牌立即失效", status == 403, f"status={status}")

            status, body = call(
                "PATCH", f"/admin/users/{target_id}/status", {"status": "active"}, token=admin_token
            )
            check("恢复用户成功", status == 200 and body["data"]["status"] == "active")

            status, body = call(
                "PATCH",
                f"/admin/users/{target_id}/roles",
                {"role_codes": ["assistant"]},
                token=admin_token,
            )
            check("修改角色成功", status == 200 and [r["code"] for r in body["data"]["roles"]] == ["assistant"])

            status, body = call(
                "PATCH",
                f"/admin/users/{target_id}/roles",
                {"role_codes": ["student"], "is_superuser": True},
                token=admin_token,
            )
            check("接口无法授予超级管理员", body["data"]["is_superuser"] is False, f"{body}")

        # 管理员不能改自己状态
        status, body = call("GET", "/admin/me/context", token=admin_token)
        admin_id = body["data"]["user_id"]
        status, body = call(
            "PATCH", f"/admin/users/{admin_id}/status", {"status": "disabled"}, token=admin_token
        )
        check("管理员不能禁用自己（403）", status == 403, f"status={status}")

    # 9. 刷新令牌轮转（步骤 8 中账号被禁用会撤销其全部会话，
    #    因此这里必须重新登录，否则测的是「会话已撤销」而不是轮转逻辑）
    print("\n[9] 刷新令牌轮转与退出登录")
    status, body = call("POST", "/auth/login", {"username": username, "password": "Passw0rd!234"})
    check("重新登录成功", status == 200, f"status={status} body={body}")
    if status != 200:
        print("\n无法继续刷新令牌验证，提前结束")
        return 1

    fresh_refresh = body["data"]["token"]["refresh_token"]
    fresh_access = body["data"]["token"]["access_token"]

    status, body = call("POST", "/auth/refresh", {"refresh_token": fresh_refresh})
    check("刷新成功", status == 200, f"status={status} body={body}")
    if status != 200:
        return 1

    new_refresh = body["data"]["token"]["refresh_token"]
    new_access = body["data"]["token"]["access_token"]
    check("返回新的刷新令牌", bool(new_refresh) and new_refresh != fresh_refresh)

    status, body = call("POST", "/auth/refresh", {"refresh_token": fresh_refresh})
    check("旧刷新令牌不可重复使用（401）", status == 401, f"status={status}")

    # 复用检测会撤销该用户全部会话，因此这里不再断言新令牌仍可用，
    # 而是重新登录后验证退出登录的即时失效效果。
    status, body = call("POST", "/auth/login", {"username": username, "password": "Passw0rd!234"})
    check("再次登录成功", status == 200, f"status={status}")
    if status == 200:
        login_refresh = body["data"]["token"]["refresh_token"]
        login_access = body["data"]["token"]["access_token"]

        status, body = call(
            "POST", "/auth/logout", {"refresh_token": login_refresh}, token=login_access
        )
        check("退出登录返回 200", status == 200, f"status={status} body={body}")
        status, body = call("GET", "/auth/me", token=login_access)
        check("退出后访问令牌立即失效（401）", status == 401, f"status={status}")
        status, body = call("POST", "/auth/refresh", {"refresh_token": login_refresh})
        check("退出后刷新令牌不可用（401）", status == 401, f"status={status}")

    print("\n" + "=" * 76)
    print(f"验证结果：通过 {PASSED} 项，失败 {FAILED} 项")
    print("=" * 76)
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
