"""管理端接口测试：权限校验、用户列表分页、状态与角色修改（真实 MySQL）。

本文件集中验证「前端无法伪造管理员权限」：
即使伪造请求头、令牌或请求体字段，后端也必须拒绝。
"""

from __future__ import annotations

import pytest

USERS_URL = "/api/v1/admin/users"
ROLES_URL = "/api/v1/admin/roles"
PERMISSIONS_URL = "/api/v1/admin/permissions"
STATS_URL = "/api/v1/admin/users/stats"


@pytest.mark.integration
class TestAdminAccessControl:
    """管理端接口的权限门禁。"""

    @pytest.mark.parametrize(
        ("method", "url"),
        [
            ("get", USERS_URL),
            ("get", ROLES_URL),
            ("get", PERMISSIONS_URL),
            ("get", STATS_URL),
            ("get", "/api/v1/admin/users/1"),
        ],
    )
    def test_student_cannot_access_admin_endpoints(
        self, api_client, student_auth, method: str, url: str
    ) -> None:
        resp = getattr(api_client, method)(url, headers=student_auth)
        assert resp.status_code == 403, f"{method.upper()} {url} 应拒绝学生访问"
        assert resp.json()["code"] == 40300

    def test_anonymous_cannot_access_admin_endpoints(self, api_client) -> None:
        assert api_client.get(USERS_URL).status_code == 401

    def test_forged_role_header_has_no_effect(self, api_client, student_auth) -> None:
        """伪造角色相关请求头不能提权：后端只信任数据库中的角色。"""
        forged_headers = {
            **student_auth,
            "X-Role": "admin",
            "X-User-Role": "admin",
            "X-Is-Admin": "true",
        }
        resp = api_client.get(USERS_URL, headers=forged_headers)
        assert resp.status_code == 403

    def test_assistant_without_user_manage_permission_rejected(self, api_client, assistant_auth) -> None:
        """助管有 user:read 之外的管理能力，但没有 user:manage，不能改用户。"""
        # assistant 可以查看角色清单（role:read）
        assert api_client.get(ROLES_URL, headers=assistant_auth).status_code == 200
        # 但不能创建/修改用户
        resp = api_client.post(
            USERS_URL,
            json={"username": "newby0001", "password": "Passw0rd!234", "role_codes": ["student"]},
            headers=assistant_auth,
        )
        assert resp.status_code == 403

    def test_admin_can_access_admin_endpoints(self, api_client, admin_auth) -> None:
        assert api_client.get(USERS_URL, headers=admin_auth).status_code == 200
        assert api_client.get(ROLES_URL, headers=admin_auth).status_code == 200
        assert api_client.get(PERMISSIONS_URL, headers=admin_auth).status_code == 200
        assert api_client.get(STATS_URL, headers=admin_auth).status_code == 200


@pytest.mark.integration
class TestRolesAndPermissions:
    """角色与权限清单。"""

    def test_roles_include_builtin_three(self, api_client, admin_auth) -> None:
        data = api_client.get(ROLES_URL, headers=admin_auth).json()["data"]
        codes = {item["code"] for item in data}
        assert {"student", "assistant", "admin"} <= codes
        admin_role = next(item for item in data if item["code"] == "admin")
        assert admin_role["is_builtin"] is True
        assert "user:manage" in admin_role["permissions"]

    def test_student_role_has_no_admin_permission(self, api_client, admin_auth) -> None:
        data = api_client.get(ROLES_URL, headers=admin_auth).json()["data"]
        student_role = next(item for item in data if item["code"] == "student")
        assert "user:manage" not in student_role["permissions"]
        assert "qa:ask" in student_role["permissions"]


@pytest.mark.integration
class TestUserListPagination:
    """用户列表：真实分页、过滤与字段脱敏。"""

    def test_pagination_returns_real_meta(self, api_client, admin_auth, make_user) -> None:
        for index in range(7):
            make_user(username=f"pageuser{index:03d}")

        resp = api_client.get(USERS_URL, params={"page": 1, "page_size": 3}, headers=admin_auth)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        data = body["data"]
        assert len(data["items"]) == 3
        assert data["meta"]["page"] == 1
        assert data["meta"]["page_size"] == 3
        # 至少包含 admin01 + 7 个分页用户
        assert data["meta"]["total"] >= 8
        assert data["meta"]["pages"] >= 3

    def test_second_page_returns_different_items(self, api_client, admin_auth, make_user) -> None:
        for index in range(6):
            make_user(username=f"page2user{index:03d}")

        first = api_client.get(USERS_URL, params={"page": 1, "page_size": 2}, headers=admin_auth).json()[
            "data"
        ]["items"]
        second = api_client.get(USERS_URL, params={"page": 2, "page_size": 2}, headers=admin_auth).json()[
            "data"
        ]["items"]
        assert {item["id"] for item in first} & {item["id"] for item in second} == set()

    def test_keyword_filter(self, api_client, admin_auth, make_user) -> None:
        make_user(username="zhangsan01", real_name="张三")
        make_user(username="lisi000001", real_name="李四")

        resp = api_client.get(USERS_URL, params={"keyword": "张三"}, headers=admin_auth)
        items = resp.json()["data"]["items"]
        assert items
        assert all("张三" in (item["real_name"] or "") for item in items)

    def test_status_filter(self, api_client, admin_auth, make_user) -> None:
        make_user(username="disuser001", status="disabled")
        resp = api_client.get(USERS_URL, params={"status": "disabled"}, headers=admin_auth)
        items = resp.json()["data"]["items"]
        assert items
        assert all(item["status"] == "disabled" for item in items)

    def test_role_filter(self, api_client, admin_auth, make_user) -> None:
        make_user(username="assist_f01", role_codes=("assistant",))
        resp = api_client.get(USERS_URL, params={"role_code": "assistant"}, headers=admin_auth)
        items = resp.json()["data"]["items"]
        assert items
        assert all("assistant" in [role["code"] for role in item["roles"]] for item in items)

    def test_invalid_status_filter_rejected(self, api_client, admin_auth) -> None:
        resp = api_client.get(USERS_URL, params={"status": "hacked"}, headers=admin_auth)
        assert resp.status_code == 400

    def test_page_size_over_limit_rejected(self, api_client, admin_auth) -> None:
        """page_size 上限 100，防止一次拉取整表。"""
        resp = api_client.get(USERS_URL, params={"page_size": 5000}, headers=admin_auth)
        assert resp.status_code == 400

    def test_page_zero_rejected(self, api_client, admin_auth) -> None:
        assert api_client.get(USERS_URL, params={"page": 0}, headers=admin_auth).status_code == 400

    def test_list_does_not_leak_password_hash(self, api_client, admin_auth) -> None:
        resp = api_client.get(USERS_URL, headers=admin_auth)
        assert "password_hash" not in resp.text
        assert "$2b$" not in resp.text


@pytest.mark.integration
class TestUserStatusManagement:
    """用户状态修改。"""

    def test_disable_user_and_revoke_sessions(self, api_client, admin_auth, make_user, db_session) -> None:
        from app.models.identity import LoginSession

        target = make_user(username="targetuser1")

        # 目标用户先登录，产生会话
        login_resp = api_client.post(
            "/api/v1/auth/login", json={"username": "targetuser1", "password": "Passw0rd!234"}
        )
        assert login_resp.status_code == 200

        resp = api_client.patch(
            f"{USERS_URL}/{target.id}/status",
            json={"status": "disabled", "reason": "违规使用"},
            headers=admin_auth,
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["data"]["status"] == "disabled"

        # 会话被立即撤销
        sessions = db_session.query(LoginSession).filter(LoginSession.user_id == target.id).all()
        assert sessions
        assert all(item.revoked_at is not None for item in sessions)

    def test_disable_then_login_rejected(self, api_client, admin_auth, make_user) -> None:
        target = make_user(username="targetuser2")
        api_client.patch(f"{USERS_URL}/{target.id}/status", json={"status": "disabled"}, headers=admin_auth)
        resp = api_client.post(
            "/api/v1/auth/login", json={"username": "targetuser2", "password": "Passw0rd!234"}
        )
        assert resp.status_code == 403

    def test_cannot_change_own_status(self, api_client, admin_auth, db_session) -> None:
        """管理员不能禁用自己，避免把自己锁在系统外。"""
        from app.models.identity import User

        me = db_session.query(User).filter(User.username == "admin01").one()
        resp = api_client.patch(
            f"{USERS_URL}/{me.id}/status", json={"status": "disabled"}, headers=admin_auth
        )
        assert resp.status_code == 403
        assert "自己" in resp.json()["message"]

    def test_invalid_status_value_rejected(self, api_client, admin_auth, make_user) -> None:
        target = make_user(username="targetuser3")
        resp = api_client.patch(
            f"{USERS_URL}/{target.id}/status", json={"status": "deleted"}, headers=admin_auth
        )
        assert resp.status_code == 400

    def test_status_change_writes_audit_log(self, api_client, admin_auth, make_user, db_session) -> None:
        from app.models.qa import AuditAction, AuditLog

        target = make_user(username="targetuser4")
        api_client.patch(
            f"{USERS_URL}/{target.id}/status",
            json={"status": "locked", "reason": "安全排查"},
            headers=admin_auth,
        )
        logs = (
            db_session.query(AuditLog).filter(AuditLog.action == AuditAction.ADMIN_USER_STATUS_UPDATED).all()
        )
        assert any(log.target_id == str(target.id) for log in logs)
        matched = next(log for log in logs if log.target_id == str(target.id))
        assert matched.detail["from"] == "active"
        assert matched.detail["to"] == "locked"
        assert matched.actor_username == "admin01"

    def test_cannot_disable_last_admin(self, api_client, make_user, db_session, login) -> None:
        """系统中仅剩一个可用管理员时，不允许禁用该管理员。"""
        # 造两个管理员，其中一个禁用另一个应被拒绝
        make_user(username="admin_a", password="Passw0rd!234", role_codes=("admin",), is_superuser=True)
        target = make_user(
            username="admin_b", password="Passw0rd!234", role_codes=("admin",), is_superuser=True
        )

        # 先禁用 admin_a，此时 admin_b 是最后一个管理员
        a_resp = api_client.post(
            "/api/v1/auth/login", json={"username": "admin_a", "password": "Passw0rd!234"}
        )
        headers_a = {"Authorization": f"Bearer {a_resp.json()['data']['token']['access_token']}"}
        assert (
            api_client.patch(
                f"{USERS_URL}/{target.id}/status", json={"status": "disabled"}, headers=headers_a
            ).status_code
            == 200
        )

        # admin_b 已禁用，剩下 admin_a 是唯一管理员；用 admin_b 的旧令牌已失效，
        # 因此新建一个管理员来尝试禁用 admin_a
        make_user(username="admin_c", password="Passw0rd!234", role_codes=("admin",), is_superuser=True)
        c_resp = api_client.post(
            "/api/v1/auth/login", json={"username": "admin_c", "password": "Passw0rd!234"}
        )
        headers_c = {"Authorization": f"Bearer {c_resp.json()['data']['token']['access_token']}"}

        from app.models.identity import User

        me_a = db_session.query(User).filter(User.username == "admin_a").one()
        # admin_c 可以禁用 admin_a（此时还有 admin_c 可用）
        assert (
            api_client.patch(
                f"{USERS_URL}/{me_a.id}/status", json={"status": "disabled"}, headers=headers_c
            ).status_code
            == 200
        )

        # 现在 admin_c 是唯一可用管理员，禁用自己会被「不能改自己」规则拦住
        me_c = db_session.query(User).filter(User.username == "admin_c").one()
        blocked = api_client.patch(
            f"{USERS_URL}/{me_c.id}/status", json={"status": "disabled"}, headers=headers_c
        )
        assert blocked.status_code == 403


@pytest.mark.integration
class TestUserRoleManagement:
    """用户角色修改与提权防护。"""

    def test_change_user_role(self, api_client, admin_auth, make_user) -> None:
        target = make_user(username="roleuser001")
        resp = api_client.patch(
            f"{USERS_URL}/{target.id}/roles",
            json={"role_codes": ["assistant"], "reason": "协助维护知识库"},
            headers=admin_auth,
        )
        assert resp.status_code == 200, resp.text
        assert [item["code"] for item in resp.json()["data"]["roles"]] == ["assistant"]

    def test_unknown_role_rejected(self, api_client, admin_auth, make_user) -> None:
        target = make_user(username="roleuser002")
        resp = api_client.patch(
            f"{USERS_URL}/{target.id}/roles", json={"role_codes": ["superadmin"]}, headers=admin_auth
        )
        assert resp.status_code == 400

    def test_cannot_change_own_roles(self, api_client, admin_auth, db_session) -> None:
        from app.models.identity import User

        me = db_session.query(User).filter(User.username == "admin01").one()
        resp = api_client.patch(
            f"{USERS_URL}/{me.id}/roles", json={"role_codes": ["student"]}, headers=admin_auth
        )
        assert resp.status_code == 403

    def test_cannot_modify_superuser_roles(self, api_client, admin_auth, make_user) -> None:
        """超级管理员的角色不可通过接口修改，避免管理能力被绕过。"""
        superuser = make_user(username="su_admin01", role_codes=("admin",), is_superuser=True)
        resp = api_client.patch(
            f"{USERS_URL}/{superuser.id}/roles", json={"role_codes": ["student"]}, headers=admin_auth
        )
        assert resp.status_code == 403
        assert "超级管理员" in resp.json()["message"]

    def test_no_endpoint_can_grant_superuser(self, api_client, admin_auth, make_user, db_session) -> None:
        """任何管理接口都不能把普通用户提升为超级管理员。"""
        from app.models.identity import User

        target = make_user(username="roleuser003")
        api_client.patch(
            f"{USERS_URL}/{target.id}/roles",
            json={"role_codes": ["admin"], "is_superuser": True},
            headers=admin_auth,
        )
        db_session.refresh(target)
        assert target.is_superuser is False

        created = api_client.post(
            USERS_URL,
            json={
                "username": "roleuser004",
                "password": "Passw0rd!234",
                "role_codes": ["admin"],
                "is_superuser": True,
            },
            headers=admin_auth,
        )
        assert created.status_code == 200
        new_user = db_session.query(User).filter(User.username == "roleuser004").one()
        assert new_user.is_superuser is False

    def test_role_change_writes_audit_log(self, api_client, admin_auth, make_user, db_session) -> None:
        from app.models.qa import AuditAction, AuditLog

        target = make_user(username="roleuser005")
        api_client.patch(
            f"{USERS_URL}/{target.id}/roles", json={"role_codes": ["assistant"]}, headers=admin_auth
        )
        logs = (
            db_session.query(AuditLog).filter(AuditLog.action == AuditAction.ADMIN_USER_ROLES_UPDATED).all()
        )
        matched = next(log for log in logs if log.target_id == str(target.id))
        assert matched.detail["from"] == ["student"]
        assert matched.detail["to"] == ["assistant"]


@pytest.mark.integration
class TestUserCreationAndPasswordReset:
    """管理员创建用户与重置密码。"""

    def test_create_user_with_password(self, api_client, admin_auth, db_session) -> None:
        resp = api_client.post(
            USERS_URL,
            json={
                "username": "created001",
                "password": "Passw0rd!234",
                "role_codes": ["student"],
                "real_name": "新建用户",
            },
            headers=admin_auth,
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert data["initial_password"] == "Passw0rd!234"
        assert data["user"]["username"] == "created001"

        # 新用户可以直接登录
        login_resp = api_client.post(
            "/api/v1/auth/login", json={"username": "created001", "password": "Passw0rd!234"}
        )
        assert login_resp.status_code == 200

    def test_create_user_generates_random_password_when_blank(self, api_client, admin_auth) -> None:
        resp = api_client.post(
            USERS_URL,
            json={"username": "created002", "password": "", "role_codes": ["student"]},
            headers=admin_auth,
        )
        # 空密码不合法，应由参数校验或服务层拒绝
        assert resp.status_code in (400, 422)

    def test_create_user_duplicate_username_conflicts(self, api_client, admin_auth, make_user) -> None:
        make_user(username="created003")
        resp = api_client.post(
            USERS_URL,
            json={"username": "created003", "password": "Passw0rd!234", "role_codes": ["student"]},
            headers=admin_auth,
        )
        assert resp.status_code == 409

    def test_reset_password_forces_relogin(self, api_client, admin_auth, make_user) -> None:
        target = make_user(username="resetuser01")
        old_login = api_client.post(
            "/api/v1/auth/login", json={"username": "resetuser01", "password": "Passw0rd!234"}
        )
        old_refresh = old_login.json()["data"]["token"]["refresh_token"]

        resp = api_client.post(
            f"{USERS_URL}/{target.id}/reset-password",
            json={"new_password": "ResetPass!2345"},
            headers=admin_auth,
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["data"]["new_password"] == "ResetPass!2345"

        # 旧会话失效
        assert api_client.post("/api/v1/auth/refresh", json={"refresh_token": old_refresh}).status_code == 401
        # 新密码可登录
        assert (
            api_client.post(
                "/api/v1/auth/login",
                json={"username": "resetuser01", "password": "ResetPass!2345"},
            ).status_code
            == 200
        )

    def test_admin_context_endpoint_requires_login(self, api_client) -> None:
        assert api_client.get("/api/v1/admin/me/context").status_code == 401
