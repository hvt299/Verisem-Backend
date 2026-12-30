"""P3-1c, SEC-04 / SEC-05 / SEC-08: token purpose, verified accounts, revocation,
Google audience.

Before the fix every JWT (access, email verification, invite) was signed with the same
secret and had no type, get_current_user only needed `sub` and did not check
is_verified, logout / password change did not revoke anything, the auth cookie lived
30 days while the JWT lived 24 h, and Google login accepted any Google access token
(no `aud`, no `email_verified` check).
"""
import os

import httpx
import jwt
from bson import ObjectId

from tests.conftest import run

ME = "/api/v1/auth/me"
PASSWORD = "Old-Passw0rd!"
NEW_PASSWORD = "New-Passw0rd!"


def _bearer(token):
    return {"Authorization": f"Bearer {token}"}


def _login(client, db, email="login@example.com", **extra):
    from app.core.security import get_password_hash

    run(db.users.insert_one({"_id": ObjectId(), "email": email, "full_name": "Login User", "role": "applicant",
                             "hashed_password": get_password_hash(PASSWORD), "is_active": True,
                             "is_verified": True, "deleted_at": None, **extra}))
    r = client.post("/api/v1/auth/login", json={"email": email, "password": PASSWORD})
    assert r.status_code == 200, r.text
    return r


# ---------------------------------------------------------------- SEC-04

def test_email_verification_token_is_not_an_access_token(client, db, monkeypatch):
    sent = {}
    monkeypatch.setattr("app.services.domain.auth_service.send_verification_email",
                        lambda _bg, _to, _name, token, **_: sent.setdefault("token", token))

    r = client.post("/api/v1/auth/register", json={
        "email": "new@example.com", "full_name": "New User", "password": PASSWORD, "role": "applicant"})
    assert r.status_code == 201, r.text

    assert client.get(ME, headers=_bearer(sent["token"])).status_code == 401
    # ...but it still verifies the account
    assert client.get("/api/v1/auth/verify", params={"token": sent["token"]}).status_code == 200


def test_invite_token_is_not_an_access_token(client, db, make_user, monkeypatch):
    sent = {}
    monkeypatch.setattr("app.routers.company_router.send_hr_invite_email",
                        lambda _bg, to, inviter_name, company_name, token, **_: sent.setdefault("token", token))
    company = str(ObjectId())
    run(db.companies.insert_one({"_id": ObjectId(company), "name": "Acme"}))
    _, owner_h = make_user("hr_owner", company_id=company)

    r = client.post("/api/v1/companies/invite", json={"email": "member@example.com"}, headers=owner_h)
    assert r.status_code == 200, r.text
    assert client.get(ME, headers=_bearer(sent["token"])).status_code == 401


def test_token_signed_with_the_raw_secret_and_no_type_is_refused(client, db, make_user):
    user_id, _ = make_user("applicant")
    legacy = jwt.encode({"sub": user_id, "email": "x@example.com", "role": "applicant", "exp": 4102444800},
                        os.environ["JWT_SECRET"], algorithm="HS256")
    assert client.get(ME, headers=_bearer(legacy)).status_code == 401


def test_access_token_is_not_an_email_verification_token(client, db, make_user):
    user_id, headers = make_user("applicant", is_verified=False)
    token = headers["Authorization"].split(" ", 1)[1]
    assert client.get("/api/v1/auth/verify", params={"token": token}).status_code == 400
    assert run(db.users.find_one({"_id": ObjectId(user_id)}))["is_verified"] is False


def test_unverified_account_cannot_call_the_api(client, db, make_user):
    _, headers = make_user("applicant", is_verified=False)
    r = client.get(ME, headers=headers)
    assert r.status_code == 403
    assert "kích hoạt" in r.json()["detail"]


def test_verified_account_still_works(client, db, make_user):
    _, headers = make_user("applicant")
    assert client.get(ME, headers=headers).status_code == 200


# ---------------------------------------------------------------- SEC-08

def test_logout_revokes_the_token(client, db):
    token = _login(client, db).json()["access_token"]
    assert client.get(ME, headers=_bearer(token)).status_code == 200

    assert client.post("/api/v1/auth/logout", headers=_bearer(token)).status_code == 200
    client.cookies.clear()
    assert client.get(ME, headers=_bearer(token)).status_code == 401


def test_logout_without_a_valid_token_still_succeeds(client, db):
    assert client.post("/api/v1/auth/logout").status_code == 200
    assert client.post("/api/v1/auth/logout", headers=_bearer("garbage")).status_code == 200


def test_change_password_ends_other_sessions_and_keeps_this_one(client, db):
    other_session = _login(client, db).json()["access_token"]
    this_session = client.post("/api/v1/auth/login", json={"email": "login@example.com", "password": PASSWORD}).json()["access_token"]
    client.cookies.clear()

    r = client.patch("/api/v1/auth/change-password", headers=_bearer(this_session),
                     json={"current_password": PASSWORD, "new_password": NEW_PASSWORD})
    assert r.status_code == 200, r.text
    fresh = r.json()["access_token"]
    assert r.cookies.get("token") == fresh
    client.cookies.clear()

    assert client.get(ME, headers=_bearer(other_session)).status_code == 401
    assert client.get(ME, headers=_bearer(this_session)).status_code == 401
    assert client.get(ME, headers=_bearer(fresh)).status_code == 200


def test_password_reset_revokes_existing_tokens(client, db, monkeypatch):
    sent = {}
    monkeypatch.setattr("app.services.domain.auth_service.send_reset_password_email",
                        lambda _bg, _to, _name, token, **_: sent.setdefault("token", token))
    token = _login(client, db).json()["access_token"]
    client.cookies.clear()

    assert client.post("/api/v1/auth/forgot-password", json={"email": "login@example.com"}).status_code == 200
    r = client.post("/api/v1/auth/reset-password", json={"token": sent["token"], "new_password": NEW_PASSWORD})
    assert r.status_code == 200, r.text

    assert client.get(ME, headers=_bearer(token)).status_code == 401


def test_auth_cookie_lives_as_long_as_the_jwt(client, db):
    from app.core.security import ACCESS_TOKEN_EXPIRE_MINUTES

    r = _login(client, db)
    cookie = r.headers["set-cookie"]
    assert "HttpOnly" in cookie
    assert f"Max-Age={ACCESS_TOKEN_EXPIRE_MINUTES * 60}" in cookie


# ---------------------------------------------------------------- SEC-05

class _Resp:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload
        self.text = str(payload)

    def json(self):
        return self._payload


def _fake_google(monkeypatch, *, aud, email_verified=True, email="g@example.com"):
    async def fake_get(self, url, *args, params=None, headers=None, **kwargs):
        if "tokeninfo" in url:
            return _Resp(200, {"aud": aud, "azp": aud, "sub": "g-123", "email": email})
        if "userinfo" in url:
            return _Resp(200, {"sub": "g-123", "email": email, "email_verified": email_verified,
                               "name": "Google User", "picture": ""})
        raise AssertionError(f"unexpected URL {url}")

    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)


def _google(client):
    return client.post("/api/v1/auth/google", json={"access_token": "ya29.fake", "role": "applicant"})


def test_google_token_issued_to_another_app_is_refused(client, db, monkeypatch):
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "verisem.apps.googleusercontent.com")
    _fake_google(monkeypatch, aud="someone-else.apps.googleusercontent.com")
    assert _google(client).status_code == 401
    assert run(db.users.count_documents({"email": "g@example.com"})) == 0


def test_google_account_with_unverified_email_is_refused(client, db, monkeypatch):
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "verisem.apps.googleusercontent.com")
    _fake_google(monkeypatch, aud="verisem.apps.googleusercontent.com", email_verified=False)
    assert _google(client).status_code == 401
    assert run(db.users.count_documents({"email": "g@example.com"})) == 0


def test_google_token_for_verisem_logs_in(client, db, monkeypatch):
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "verisem.apps.googleusercontent.com")
    _fake_google(monkeypatch, aud="verisem.apps.googleusercontent.com")
    r = _google(client)
    assert r.status_code == 200, r.text
    assert client.get(ME, headers=_bearer(r.json()["access_token"])).json()["email"] == "g@example.com"


def test_google_login_is_refused_when_client_id_is_not_configured(client, db, monkeypatch):
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "")
    _fake_google(monkeypatch, aud="verisem.apps.googleusercontent.com")
    assert _google(client).status_code == 503
