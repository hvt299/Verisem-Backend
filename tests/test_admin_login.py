"""S14: an admin session lasts 2 hours, sign-ins to an admin account are in the audit log, and
Google or LinkedIn cannot open one."""
import uuid

import jwt
import pytest
from bson import ObjectId

from tests.conftest import run
from tests.test_auth_tokens import _fake_google, _google

PASSWORD = "Right-Passw0rd!"


@pytest.fixture
def account(db):
    from app.core.security import get_password_hash

    def make(role):
        email = f"{role}-{uuid.uuid4().hex[:8]}@example.com"
        user_id = run(db.users.insert_one({"_id": ObjectId(), "email": email, "full_name": "A", "role": role, "is_active": True, "is_verified": True,
                                           "hashed_password": get_password_hash(PASSWORD), "deleted_at": None})).inserted_id
        return email, str(user_id)
    return make


def _login(client, email, password=PASSWORD):
    return client.post("/api/v1/auth/login", json={"email": email, "password": password})


def _minutes(token):
    claims = jwt.decode(token, options={"verify_signature": False})
    return (claims["exp"] - claims["iat"]) / 60


def _logs(db):
    return run(db.audit_logs.find({}).sort("created_at", 1).to_list(None))


def test_admin_session_is_shorter(client, account, monkeypatch):
    monkeypatch.setattr("app.core.security.ACCESS_TOKEN_EXPIRE_MINUTES", 1440)
    for role, minutes in (("admin", 120), ("hr_owner", 1440)):
        r = _login(client, account(role)[0])
        assert r.status_code == 200, r.text
        assert _minutes(r.json()["access_token"]) == minutes and f"Max-Age={minutes * 60};" in r.headers["set-cookie"]


def test_admin_sign_ins_are_logged(client, db, account):
    email, user_id = account("admin")
    assert _login(client, email, "Wrong-Passw0rd!").status_code == 401
    assert _login(client, email).status_code == 200
    failed, done = _logs(db)
    assert [failed["action"], done["action"]] == ["login_failed", "login_succeeded"]
    assert failed["actor_id"] == done["target_id"] == user_id and "testclient" in done["note"]
    assert PASSWORD not in str(_logs(db)) and "Wrong-Passw0rd!" not in str(_logs(db))


def test_other_sign_ins_are_not_logged(client, db, account):
    email, _ = account("applicant")
    _login(client, email, "Wrong-Passw0rd!"), _login(client, email), _login(client, "nobody@example.com")
    assert _logs(db) == []


def test_google_does_not_open_an_admin_account(client, db, account, monkeypatch):
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "verisem.apps.googleusercontent.com")
    email, _ = account("admin")
    _fake_google(monkeypatch, aud="verisem.apps.googleusercontent.com", email=email)
    r = _google(client)
    assert r.status_code == 403 and "access_token" not in r.json() and "set-cookie" not in r.headers
    assert [x["action"] for x in _logs(db)] == ["login_failed"]
