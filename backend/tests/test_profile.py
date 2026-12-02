"""个人资料与修改密码接口测试（真实 MySQL）。"""

from __future__ import annotations

import pytest

PROFILE_URL = "/api/v1/profile"
PASSWORD_URL = "/api/v1/profile/password"


@pytest.mark.integration
class TestProfile:
    """个人中心。"""

    def test_read_own_profile(self, api_client, student_auth) -> None:
        resp = api_client.get(PROFILE_URL, headers=student_auth)
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["username"] == "stu2023001"
        assert "password_hash" not in data
        assert "last_login_ip" not in data

    def test_update_profile_fields(self, api_client, student_auth) -> None:
        resp = api_client.put(
            PROFILE_URL,
            json={
                "real_name": "李四",
                "college": "电子信息学院",
                "major": "通信工程",
                "grade": "2024",
            },
            headers=student_auth,
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert data["real_name"] == "李四"
        assert data["college"] == "电子信息学院"
        assert data["major"] == "通信工程"

        # 再查一次确认已落库
        again = api_client.get(PROFILE_URL, headers=student_auth).json()["data"]
        assert again["real_name"] == "李四"

    def test_cannot_self_escalate_via_profile_update(self, api_client, student_auth, db_session) -> None:
        """资料接口不允许修改角色、状态、用户名、学号与超管标记。"""
        resp = api_client.put(
            PROFILE_URL,
            json={
                "real_name": "王五",
                "role_codes": ["admin"],
                "status": "disabled",
                "username": "hacked",
                "is_superuser": True,
            },
            headers=student_auth,
        )
        assert resp.status_code == 200, resp.text

        from app.models.identity import User

        user = db_session.query(User).filter(User.username == "stu2023001").one()
        db_session.refresh(user)
        assert user.username == "stu2023001"
        assert user.status == "active"
        assert user.is_superuser is False
        assert user.role_codes == ["student"]
        assert user.real_name == "王五"

    def test_update_profile_rejects_duplicate_email(self, api_client, student_auth, make_user) -> None:
        make_user(username="othermail1", email="occupied@example.edu.cn")
        resp = api_client.put(PROFILE_URL, json={"email": "occupied@example.edu.cn"}, headers=student_auth)
        assert resp.status_code == 409

    def test_update_profile_requires_auth(self, api_client) -> None:
        assert api_client.put(PROFILE_URL, json={"real_name": "x"}).status_code == 401


@pytest.mark.integration
class TestChangePassword:
    """修改密码。"""

    def test_change_password_success_and_old_password_invalid(self, api_client, login, make_user) -> None:
        make_user(username="pwduser001")
        _, headers = login("pwduser001")

        resp = api_client.post(
            PASSWORD_URL,
            json={
                "old_password": "Passw0rd!234",
                "new_password": "NewPassw0rd!9",
                "logout_other_devices": False,
            },
            headers=headers,
        )
        assert resp.status_code == 200, resp.text

        # 旧密码失效
        old = api_client.post(
            "/api/v1/auth/login", json={"username": "pwduser001", "password": "Passw0rd!234"}
        )
        assert old.status_code == 401

        # 新密码可用
        new = api_client.post(
            "/api/v1/auth/login", json={"username": "pwduser001", "password": "NewPassw0rd!9"}
        )
        assert new.status_code == 200

    def test_change_password_requires_correct_old_password(self, api_client, student_auth) -> None:
        resp = api_client.post(
            PASSWORD_URL,
            json={"old_password": "WrongOld123", "new_password": "NewPassw0rd!9"},
            headers=student_auth,
        )
        assert resp.status_code == 401
        assert "当前密码" in resp.json()["message"]

    def test_change_password_rejects_weak_new_password(self, api_client, student_auth) -> None:
        resp = api_client.post(
            PASSWORD_URL,
            json={"old_password": "Passw0rd!234", "new_password": "12345678"},
            headers=student_auth,
        )
        assert resp.status_code == 400

    def test_change_password_rejects_same_as_current(self, api_client, student_auth) -> None:
        resp = api_client.post(
            PASSWORD_URL,
            json={"old_password": "Passw0rd!234", "new_password": "Passw0rd!234"},
            headers=student_auth,
        )
        assert resp.status_code == 400

    def test_change_password_rejects_recent_reuse(self, api_client, login, make_user) -> None:
        """新密码不得与最近使用过的密码相同（含当前密码）。"""
        make_user(username="pwduser002")
        _, headers = login("pwduser002")

        # 第一次改密：A -> B
        assert (
            api_client.post(
                PASSWORD_URL,
                json={
                    "old_password": "Passw0rd!234",
                    "new_password": "SecondPass!23",
                    "logout_other_devices": False,
                },
                headers=headers,
            ).status_code
            == 200
        )

        # 再改回 A，应被历史密码策略拒绝（A 仍在最近 3 次使用过的密码中）
        resp = api_client.post(
            PASSWORD_URL,
            json={
                "old_password": "SecondPass!23",
                "new_password": "Passw0rd!234",
                "logout_other_devices": False,
            },
            headers=headers,
        )
        assert resp.status_code == 400
        assert "最近" in resp.json()["message"]

    def test_change_password_with_logout_other_devices_revokes_sessions(
        self, api_client, login, make_user, db_session
    ) -> None:
        """勾选注销其他设备后，其它设备的刷新令牌失效，当前会话保留。"""
        from app.models.identity import LoginSession

        user = make_user(username="pwduser003")
        create = {"username": "pwduser003", "password": "Passw0rd!234"}

        # 设备 A 登录
        resp_a = api_client.post("/api/v1/auth/login", json=create)
        data_a = resp_a.json()["data"]
        headers_a = {"Authorization": f"Bearer {data_a['token']['access_token']}"}

        # 设备 B 登录
        resp_b = api_client.post("/api/v1/auth/login", json=create)
        data_b = resp_b.json()["data"]

        # 设备 A 改密并注销其他设备
        change = api_client.post(
            PASSWORD_URL,
            json={
                "old_password": "Passw0rd!234",
                "new_password": "BrandNew!2345",
                "logout_other_devices": True,
            },
            headers=headers_a,
        )
        assert change.status_code == 200, change.text

        # 改密后立即校验会话状态：当前设备保留，其它设备被撤销
        sessions = db_session.query(LoginSession).filter(LoginSession.user_id == user.id).all()
        active = [item for item in sessions if item.revoked_at is None]
        revoked = [item for item in sessions if item.revoked_at is not None]
        assert len(sessions) == 2
        assert len(active) == 1, "当前设备会话必须保留"
        assert len(revoked) == 1, "其它设备会话必须被撤销"
        assert revoked[0].revoke_reason == "password_changed"

        # 被撤销的会话不能再刷新。注意：使用已撤销的刷新令牌会触发
        # 「刷新令牌复用」防护，从而撤销该用户全部会话（含当前设备），
        # 这是有意的安全设计，因此本次断言之后不再依赖任何旧会话。
        reuse = api_client.post(
            "/api/v1/auth/refresh", json={"refresh_token": data_b["token"]["refresh_token"]}
        )
        assert reuse.status_code == 401

        after_reuse = db_session.query(LoginSession).filter(LoginSession.user_id == user.id).all()
        db_session.expire_all()
        assert all(
            item.revoked_at is not None for item in after_reuse
        ), "检测到刷新令牌复用后，必须撤销该用户全部会话"

    def test_current_device_can_refresh_after_password_change(
        self, api_client, login, make_user, db_session
    ) -> None:
        """改密后当前设备仍可继续刷新（没有被误伤）。"""
        from app.models.identity import LoginSession

        user = make_user(username="pwduser004")
        data, headers = login("pwduser004")

        change = api_client.post(
            PASSWORD_URL,
            json={
                "old_password": "Passw0rd!234",
                "new_password": "BrandNew!2345",
                "logout_other_devices": True,
            },
            headers=headers,
        )
        assert change.status_code == 200, change.text

        kept = api_client.post("/api/v1/auth/refresh", json={"refresh_token": data["token"]["refresh_token"]})
        assert kept.status_code == 200, kept.text

        sessions = db_session.query(LoginSession).filter(LoginSession.user_id == user.id).all()
        assert any(item.revoked_at is None for item in sessions)

    def test_change_password_writes_audit_log(self, api_client, student_auth, db_session) -> None:
        from app.models.qa import AuditAction, AuditLog

        api_client.post(
            PASSWORD_URL,
            json={
                "old_password": "Passw0rd!234",
                "new_password": "AnotherPass!23",
                "logout_other_devices": False,
            },
            headers=student_auth,
        )
        actions = {
            row.action for row in db_session.query(AuditLog).filter(AuditLog.actor_username == "stu2023001")
        }
        assert AuditAction.USER_PASSWORD_CHANGED in actions

    def test_password_history_recorded(self, api_client, student_auth, db_session) -> None:
        from app.models.identity import PasswordHistory, User

        api_client.post(
            PASSWORD_URL,
            json={
                "old_password": "Passw0rd!234",
                "new_password": "HistoryPass!23",
                "logout_other_devices": False,
            },
            headers=student_auth,
        )
        user = db_session.query(User).filter(User.username == "stu2023001").one()
        rows = (
            db_session.query(PasswordHistory)
            .filter(PasswordHistory.user_id == user.id)
            .order_by(PasswordHistory.id.asc())
            .all()
        )
        # 初始密码 + 本次新密码各一条，且新密码与当前密码一致
        assert len(rows) == 2
        assert rows[-1].password_hash == user.password_hash
        assert rows[0].password_hash != rows[1].password_hash
