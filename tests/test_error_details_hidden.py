"""P3-1c, SEC-11: internal error text never reaches the client.

Before the fix several routes did `except Exception as e: raise HTTPException(500, str(e))`
(talent pool, recent applications, application update), CV parsing returned the exception
text with a 400, and LinkedIn login echoed LinkedIn's raw token response. Exception text
can contain connection strings, file paths or third-party responses.
"""
from fastapi.testclient import TestClient

SECRET = "mongodb+srv://admin:hunter2@cluster0.example.net"


async def _aboom(*args, **kwargs):
    raise RuntimeError(SECRET)


def test_talent_pool_error_is_generic(client, make_user, monkeypatch):
    monkeypatch.setattr("app.routers.cv_router.CVRepository.find_all", _aboom)
    _, headers = make_user("hr_owner", company_id="c1")
    r = client.get("/api/v1/cv/pool", headers=headers)
    assert r.status_code == 500
    assert "hunter2" not in r.text


def test_recent_applications_error_is_generic(client, make_user, monkeypatch):
    monkeypatch.setattr("app.routers.cv_router.ApplicationRepository.find_many", _aboom)  # the endpoint no longer aggregates (P3 group 3)
    _, headers = make_user("hr_owner", company_id="c1")
    r = client.get("/api/v1/cv/applications/recent", headers=headers)
    assert r.status_code == 500
    assert "hunter2" not in r.text


def test_linkedin_error_does_not_echo_the_provider_response(client, monkeypatch):
    async def bad_exchange(code, redirect_uri):
        raise ValueError(f"Không thể đổi mã LinkedIn lấy access_token: {SECRET}")

    monkeypatch.setattr("app.services.domain.auth_service.AuthService._exchange_linkedin_code", bad_exchange)
    r = client.post("/api/v1/auth/linkedin", json={"code": "c", "redirect_uri": "https://x.example/cb"})
    assert r.status_code == 401
    assert "hunter2" not in r.text


def test_unhandled_error_returns_generic_json(db, make_user, monkeypatch):
    from app.main import app
    from app.middleware.rate_limit import limiter

    monkeypatch.setattr("app.routers.auth_router.AuthService.get_profile", _aboom)
    _, headers = make_user("applicant")
    limiter.enabled = False
    try:
        r = TestClient(app, raise_server_exceptions=False).get("/api/v1/auth/me", headers=headers)
    finally:
        limiter.enabled = True
    assert r.status_code == 500
    assert "hunter2" not in r.text
    assert r.json()["detail"]
