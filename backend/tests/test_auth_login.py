"""注册与登录接口测试（真实 MySQL）。"""

from __future__ import annotations

import pytest

REGISTER_URL = "/api/v1/auth/register"
LOGIN_URL = "/api/v1/auth/login"


@pytest.mark.integration
class TestRegister:
    """学生注册。"""

    def test_register_success_returns_profile_without_password(self, api_client) -> None:
        resp = api_client.post(
            REGISTER_URL,
            json={
                "username": "newstu001",
                "password": "Passw0rd!234",
                "real_name": "张三",
                "student_no": "2023001",
                "college": "计算机学院",
                "major": "软件工程",
                "grade": "2023",
            },
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["code"] == 0
        data = body["data"]
        assert data["username"] == "newstu001"
        assert data["real_name"] == "张三"
        # 注册一律授予 student 角色
        assert [item["code"] for item in data["roles"]] == ["student"]
        # 敏感字段绝不返回
        assert "password" not in str(data)
        assert "password_hash" not in data

    def test_register_duplicate_username_conflicts(self, api_client, make_user) -> None:
        make_user(username="dupuser001")
        resp = api_client.post(REGISTER_URL, json={"username": "dupuser001", "password": "Passw0rd!234"})
        assert resp.status_code == 409
        assert resp.json()["code"] == 40900

    def test_register_duplicate_email_conflicts(self, api_client, make_user) -> None:
        make_user(username="mailuser01", email="taken@example.edu.cn")
        resp = api_client.post(
            REGISTER_URL,
            json={
                "username": "mailuser02",
                "password": "Passw0rd!234",
                "email": "taken@example.edu.cn",
            },
        )
        assert resp.status_code == 409

    def test_register_duplicate_student_no_conflicts(self, api_client, make_user) -> None:
        make_user(username="stu_no_01", student_no="2023999")
        resp = api_client.post(
            REGISTER_URL,
            json={"username": "stu_no_02", "password": "Passw0rd!234", "student_no": "2023999"},
        )
        assert resp.status_code == 409

    def test_register_rejects_weak_password(self, api_client) -> None:
        resp = api_client.post(REGISTER_URL, json={"username": "weakuser01", "password": "12345678"})
        assert resp.status_code == 400
        assert resp.json()["code"] == 40000

    def test_register_rejects_short_username(self, api_client) -> None:
        resp = api_client.post(REGISTER_URL, json={"username": "ab", "password": "Passw0rd!234"})
        assert resp.status_code == 400

    def test_register_rejects_illegal_username_chars(self, api_client) -> None:
        """登录名含特殊字符或中文应被拒绝，避免歧义与注入风险。"""
        for bad in ["stu 001", "stu@001", "学生001", "stu;drop"]:
            resp = api_client.post(REGISTER_URL, json={"username": bad, "password": "Passw0rd!234"})
            assert resp.status_code == 400, f"{bad} 应被拒绝"

    def test_register_ignores_client_supplied_role(self, api_client) -> None:
        """客户端传入 role_codes 或 is_superuser 不应生效（防止自助提权）。"""
        resp = api_client.post(
            REGISTER_URL,
            json={
                "username": "hacker001",
                "password": "Passw0rd!234",
                "role_codes": ["admin"],
                "is_superuser": True,
                "status": "active",
            },
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert [item["code"] for item in data["roles"]] == ["student"]
        assert data["is_superuser"] is False


@pytest.mark.integration
class TestLogin:
    """登录。"""

    def test_login_success_returns_tokens_and_permissions(self, api_client, make_user) -> None:
        make_user(username="loginuser1")
        resp = api_client.post(LOGIN_URL, json={"username": "loginuser1", "password": "Passw0rd!234"})
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]

        assert data["token"]["access_token"]
        assert data["token"]["refresh_token"]
        assert data["token"]["token_type"] == "Bearer"
        assert data["token"]["expires_in"] > 0
        assert data["user"]["username"] == "loginuser1"
        # 学生权限点
        assert "qa:ask" in data["permissions"]
        assert "user:manage" not in data["permissions"]

    def test_login_wrong_password_rejected(self, api_client, make_user) -> None:
        make_user(username="loginuser2")
        resp = api_client.post(LOGIN_URL, json={"username": "loginuser2", "password": "WrongPass123"})
        assert resp.status_code == 401
        assert resp.json()["code"] == 40100

    def test_login_unknown_user_same_message_as_wrong_password(self, api_client, make_user) -> None:
        """不区分「用户不存在」与「密码错误」，避免账号枚举。"""
        make_user(username="loginuser3")
        wrong_pw = api_client.post(LOGIN_URL, json={"username": "loginuser3", "password": "WrongPass123"})
        unknown = api_client.post(LOGIN_URL, json={"username": "ghostuser99", "password": "WrongPass123"})
        assert wrong_pw.status_code == unknown.status_code == 401
        assert wrong_pw.json()["message"] == unknown.json()["message"] == "用户名或密码错误"

    def test_login_disabled_account_rejected(self, api_client, make_user) -> None:
        make_user(username="disabled01", status="disabled")
        resp = api_client.post(LOGIN_URL, json={"username": "disabled01", "password": "Passw0rd!234"})
        assert resp.status_code == 403
        assert "禁用" in resp.json()["message"]

    def test_login_locked_account_rejected(self, api_client, make_user) -> None:
        make_user(username="locked0001", status="locked")
        resp = api_client.post(LOGIN_URL, json={"username": "locked0001", "password": "Passw0rd!234"})
        assert resp.status_code == 403
        assert "锁定" in resp.json()["message"]

    def test_login_updates_last_login_info(self, api_client, make_user, db_session) -> None:
        user = make_user(username="loginuser4")
        assert user.last_login_at is None

        api_client.post(LOGIN_URL, json={"username": "loginuser4", "password": "Passw0rd!234"})
        db_session.refresh(user)
        assert user.last_login_at is not None
        assert user.last_login_ip is not None

    def test_login_writes_audit_log(self, api_client, make_user, db_session) -> None:
        """登录成功与失败都必须留痕。"""
        from app.models.qa import AuditAction, AuditLog

        make_user(username="loginuser5")
        api_client.post(LOGIN_URL, json={"username": "loginuser5", "password": "Passw0rd!234"})
        api_client.post(LOGIN_URL, json={"username": "loginuser5", "password": "WrongPass123"})

        actions = {
            row.action for row in db_session.query(AuditLog).filter(AuditLog.actor_username == "loginuser5")
        }
        assert AuditAction.USER_LOGIN in actions
        assert AuditAction.USER_LOGIN_FAILED in actions

    def test_login_creates_login_session_row(self, api_client, make_user, db_session) -> None:
        from app.models.identity import LoginSession

        user = make_user(username="loginuser6")
        api_client.post(LOGIN_URL, json={"username": "loginuser6", "password": "Passw0rd!234"})

        sessions = db_session.query(LoginSession).filter(LoginSession.user_id == user.id).all()
        assert len(sessions) == 1
        # 数据库只保存刷新令牌摘要，长度为 64 的十六进制
        assert len(sessions[0].refresh_token_hash) == 64
        assert sessions[0].revoked_at is None


@pytest.mark.integration
class TestCurrentUser:
    """当前用户接口。"""

    def test_me_without_token_rejected(self, api_client) -> None:
        resp = api_client.get("/api/v1/auth/me")
        assert resp.status_code == 401

    def test_me_with_invalid_token_rejected(self, api_client) -> None:
        resp = api_client.get("/api/v1/auth/me", headers={"Authorization": "Bearer not-a-real-token"})
        assert resp.status_code == 401

    def test_me_returns_profile(self, api_client, student_auth) -> None:
        resp = api_client.get("/api/v1/auth/me", headers=student_auth)
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["username"] == "stu2023001"
        assert "password_hash" not in data

    def test_me_permissions_endpoint(self, api_client, student_auth, admin_auth) -> None:
        student = api_client.get("/api/v1/auth/me/permissions", headers=student_auth).json()["data"]
        assert student["is_admin"] is False
        assert "user:manage" not in student["permissions"]

        admin = api_client.get("/api/v1/auth/me/permissions", headers=admin_auth).json()["data"]
        assert admin["is_admin"] is True
        assert "user:manage" in admin["permissions"]
        assert admin["is_superuser"] is True

    def test_disabled_user_token_stops_working_immediately(
        self, api_client, student_auth, db_session
    ) -> None:
        """禁用账号后，其已签发的访问令牌必须立即失效（后端每次请求校验数据库状态）。"""
        assert api_client.get("/api/v1/auth/me", headers=student_auth).status_code == 200

        from app.models.identity import User

        user = db_session.query(User).filter(User.username == "stu2023001").one()
        user.status = "disabled"
        db_session.add(user)
        db_session.flush()

        resp = api_client.get("/api/v1/auth/me", headers=student_auth)
        assert resp.status_code == 403
        assert "禁用" in resp.json()["message"]
