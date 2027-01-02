"""Audit 02-A: an account provisioned by SSO must never get or use a local password."""
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException


@pytest.fixture
def auth():
    from app.api import auth   # imported late, so collecting this file does not bind app.db before other tests stub it
    return auth


@pytest.fixture
def users():
    from app.api.admin import users
    return users


def _conn(monkeypatch, module, row):
    cursor = MagicMock()
    cursor.fetchone.return_value = row
    conn = MagicMock()
    conn.cursor.return_value = cursor
    monkeypatch.setattr(module, "get_connection", lambda: conn)
    return cursor


def _sql(cursor):
    return " ".join(c.args[0] for c in cursor.execute.call_args_list)


SSO_USER = {"id": 7, "username": "u@corp.com", "role": "viewer", "email": "u@corp.com",
            "auth_source": "sso", "active": 1, "token_version": 0, "pw": "x"}


def test_forgot_password_creates_no_token_for_sso_user(monkeypatch, auth):
    cursor = _conn(monkeypatch, auth, dict(SSO_USER))
    monkeypatch.setattr(auth, "enforce_forgot_password_rate_limit", lambda r: None)
    out = auth.forgot_password(MagicMock(), MagicMock(), {"username": "u@corp.com"})
    assert out == auth._FORGOT_RESPONSE
    assert "INSERT" not in _sql(cursor)


def test_login_refuses_sso_user_even_with_matching_password(monkeypatch, auth):
    _conn(monkeypatch, auth, dict(SSO_USER))
    monkeypatch.setattr(auth, "enforce_login_rate_limit", lambda r, u: None)
    monkeypatch.setattr(auth, "_verify_password", lambda p, s: True)
    monkeypatch.setattr(auth, "_write_audit", lambda *a, **k: None)
    with pytest.raises(HTTPException) as exc:
        auth.login(MagicMock(), MagicMock(), {"username": "u@corp.com", "password": "whatever1"})
    assert exc.value.status_code == 401


def test_change_password_refused_for_sso_user(monkeypatch, auth):
    cursor = _conn(monkeypatch, auth, dict(SSO_USER))
    monkeypatch.setattr(auth, "enforce_change_password_rate_limit", lambda i: None)
    with pytest.raises(HTTPException) as exc:
        auth.change_password(MagicMock(), {"current_password": "oldpass123", "new_password": "newpass123"},
                             current_user={"id": 7, "username": "u@corp.com", "role": "viewer"})
    assert exc.value.status_code == 400
    assert "UPDATE" not in _sql(cursor)


def test_admin_reset_refused_for_sso_user(monkeypatch, users):
    _conn(monkeypatch, users, dict(SSO_USER))
    issued = []
    monkeypatch.setattr(users, "_issue_reset_link", lambda i: issued.append(i))
    with pytest.raises(HTTPException) as exc:
        users.admin_reset_password(7, current_user={"id": 1, "username": "a", "role": "admin"})
    assert exc.value.status_code == 409
    assert issued == []
