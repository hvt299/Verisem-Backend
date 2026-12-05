"""P3-1c, SEC-03: the web app calls the API through its own /api/v1 proxy, so the API
must take the browser's IP from the proxy's header, and only when the shared secret
matches (otherwise anyone could choose their own rate-limit bucket).
"""
from starlette.requests import Request

from app.middleware.rate_limit import client_ip, ip_key

SECRET = "proxy-secret-for-tests"


def _request(peer="10.0.0.5", **headers):
    raw = [(k.replace("_", "-").lower().encode(), v.encode()) for k, v in headers.items()]
    return Request({"type": "http", "client": (peer, 1234), "headers": raw, "method": "GET", "path": "/"})


def test_proxy_header_with_the_right_secret_gives_the_browser_ip(monkeypatch):
    monkeypatch.setenv("PROXY_SHARED_SECRET", SECRET)
    req = _request(x_verisem_client_ip="203.0.113.9", x_verisem_proxy_key=SECRET)
    assert client_ip(req) == "203.0.113.9"
    assert ip_key(req) == "ip:203.0.113.9"


def test_proxy_header_with_a_wrong_or_missing_secret_is_ignored(monkeypatch):
    monkeypatch.setenv("PROXY_SHARED_SECRET", SECRET)
    assert client_ip(_request(x_verisem_client_ip="1.2.3.4", x_verisem_proxy_key="guess")) == "10.0.0.5"
    assert client_ip(_request(x_verisem_client_ip="1.2.3.4")) == "10.0.0.5"


def test_proxy_header_is_ignored_when_no_secret_is_configured(monkeypatch):
    monkeypatch.setenv("PROXY_SHARED_SECRET", "")
    assert client_ip(_request(x_verisem_client_ip="1.2.3.4", x_verisem_proxy_key="")) == "10.0.0.5"


def test_login_lockout_follows_the_forwarded_ip(client, db, monkeypatch):
    import uuid
    from bson import ObjectId
    from app.core.security import get_password_hash
    from tests.conftest import run

    monkeypatch.setenv("PROXY_SHARED_SECRET", SECRET)
    email = f"proxied-{uuid.uuid4().hex[:8]}@example.com"
    run(db.users.insert_one({"_id": ObjectId(), "email": email, "full_name": "P", "role": "applicant",
                             "hashed_password": get_password_hash("Right-Passw0rd!"), "is_active": True,
                             "is_verified": True, "deleted_at": None}))

    def login(ip, password):
        return client.post("/api/v1/auth/login", json={"email": email, "password": password},
                           headers={"X-Verisem-Client-IP": ip, "X-Verisem-Proxy-Key": SECRET})

    for _ in range(5):
        assert login("203.0.113.66", "Wrong-Passw0rd!").status_code == 401
    assert login("203.0.113.66", "Right-Passw0rd!").status_code == 429
    # Same proxy (same TCP peer), different browser: not locked.
    assert login("198.51.100.7", "Right-Passw0rd!").status_code == 200
