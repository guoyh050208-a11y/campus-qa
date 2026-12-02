"""令牌刷新、退出登录与令牌失效测试（真实 MySQL）。"""

from __future__ import annotations

import pytest

REFRESH_URL = "/api/v1/auth/refresh"
LOGOUT_URL = "/api/v1/auth/logout"


@pytest.mark.integration
class TestRefresh:
    """刷新令牌：轮转与会话校验。"""

    def test_refresh_returns_new_token_pair(self, api_client, login, make_user) -> None:
        make_user(username="refresh001")
        data, _ = login("refresh001")
        old_refresh = data["token"]["refresh_token"]

        resp = api_client.post(REFRESH_URL, json={"refresh_token": old_refresh})
        assert resp.status_code == 200, resp.text
        new_data = resp.json()["data"]
        assert new_data["token"]["access_token"]
        assert new_data["token"]["refresh_token"] != old_refresh
        assert new_data["user"]["username"] == "refresh001"

    def test_old_refresh_token_cannot_be_used_twice(self, api_client, login, make_user) -> None:
        """令牌轮转：旧刷新令牌使用一次后必须失效。"""
        make_user(username="refresh002")
        data, _ = login("refresh002")
        old_refresh = data["token"]["refresh_token"]

        first = api_client.post(REFRESH_URL, json={"refresh_token": old_refresh})
        assert first.status_code == 200

        second = api_client.post(REFRESH_URL, json={"refresh_token": old_refresh})
        assert second.status_code == 401, second.text

    def test_refresh_reuse_revokes_all_sessions(self, api_client, login, make_user, db_session) -> None:
        """检测到旧刷新令牌被复用（疑似泄露）时，撤销该用户全部会话。"""
        from app.models.identity import LoginSession

        user = make_user(username="refresh003")
        data, _ = login("refresh003")
        old_refresh = data["token"]["refresh_token"]

        # 第一次刷新得到新令牌
        refreshed = api_client.post(REFRESH_URL, json={"refresh_token": old_refresh})
        new_refresh = refreshed.json()["data"]["token"]["refresh_token"]

        # 再次使用旧令牌 -> 触发复用检测
        reuse = api_client.post(REFRESH_URL, json={"refresh_token": old_refresh})
        assert reuse.status_code == 401

        # 新令牌也应随全部会话一起失效
        after = api_client.post(REFRESH_URL, json={"refresh_token": new_refresh})
        assert after.status_code == 401

        sessions = db_session.query(LoginSession).filter(LoginSession.user_id == user.id).all()
        assert sessions
        assert all(item.revoked_at is not None for item in sessions)

    def test_refresh_with_access_token_rejected(self, api_client, login, make_user) -> None:
        """不能用访问令牌去换新令牌。"""
        make_user(username="refresh004")
        data, _ = login("refresh004")
        resp = api_client.post(REFRESH_URL, json={"refresh_token": data["token"]["access_token"]})
        assert resp.status_code == 401

    def test_refresh_with_garbage_rejected(self, api_client) -> None:
        resp = api_client.post(REFRESH_URL, json={"refresh_token": "x" * 40})
        assert resp.status_code == 401

    def test_refresh_rejected_after_account_disabled(self, api_client, login, make_user, db_session) -> None:
        from app.models.identity import User

        make_user(username="refresh005")
        data, _ = login("refresh005")

        user = db_session.query(User).filter(User.username == "refresh005").one()
        user.status = "disabled"
        db_session.add(user)
        db_session.flush()

        resp = api_client.post(REFRESH_URL, json={"refresh_token": data["token"]["refresh_token"]})
        assert resp.status_code == 403


@pytest.mark.integration
class TestLogout:
    """退出登录。"""

    def test_logout_revokes_session(self, api_client, login, make_user, db_session) -> None:
        from app.models.identity import LoginSession

        user = make_user(username="logout001")
        data, headers = login("logout001")
        refresh_token = data["token"]["refresh_token"]

        resp = api_client.post(LOGOUT_URL, json={"refresh_token": refresh_token}, headers=headers)
        assert resp.status_code == 200, resp.text
        assert resp.json()["data"]["logged_out"] is True

        session = db_session.query(LoginSession).filter(LoginSession.user_id == user.id).one()
        assert session.revoked_at is not None
        assert session.revoke_reason == "logout"

        # 已撤销的刷新令牌不能再换令牌
        again = api_client.post(REFRESH_URL, json={"refresh_token": refresh_token})
        assert again.status_code == 401

    def test_logout_requires_authentication(self, api_client, login, make_user) -> None:
        make_user(username="logout002")
        data, _ = login("logout002")
        resp = api_client.post(LOGOUT_URL, json={"refresh_token": data["token"]["refresh_token"]})
        assert resp.status_code == 401

    def test_logout_writes_audit_log(self, api_client, login, make_user, db_session) -> None:
        from app.models.qa import AuditAction, AuditLog

        make_user(username="logout003")
        data, headers = login("logout003")
        api_client.post(LOGOUT_URL, json={"refresh_token": data["token"]["refresh_token"]}, headers=headers)

        actions = {
            row.action for row in db_session.query(AuditLog).filter(AuditLog.actor_username == "logout003")
        }
        assert AuditAction.USER_LOGOUT in actions

    def test_cannot_revoke_other_users_session(self, api_client, login, make_user) -> None:
        """退出接口只能撤销自己的会话，传别人的刷新令牌不应生效。"""
        make_user(username="logout004")
        make_user(username="logout005")
        victim_data, _ = login("logout005")
        _, attacker_headers = login("logout004")

        api_client.post(
            LOGOUT_URL,
            json={"refresh_token": victim_data["token"]["refresh_token"]},
            headers=attacker_headers,
        )

        # 受害者的会话仍然有效
        still_valid = api_client.post(
            REFRESH_URL, json={"refresh_token": victim_data["token"]["refresh_token"]}
        )
        assert still_valid.status_code == 200
