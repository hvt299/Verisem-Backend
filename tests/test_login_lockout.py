"""P3-1c, SEC-15: failed logins lock (email, IP), not the whole account.

Before the fix 5 wrong passwords for an email from anywhere locked that email for 15
minutes, so anyone could keep a victim (e.g. the demo HR account) locked out by typing
wrong passwords for it.
"""
import uuid

import pytest
from bson import ObjectId
from fastapi.testclient import TestClient

from tests.conftest import run

PASSWORD = "Right-Passw0rd!"


@pytest.fixture
def victim(db):
    from app.core.security import get_password_hash

    email = f"victim-{uuid.uuid4().hex[:8]}@example.com"
    run(db.users.insert_one({"_id": ObjectId(), "email": email, "full_name": "Victim", "role": "hr_owner",
                             "hashed_password": get_password_hash(PASSWORD), "is_active": True,
                             "is_verified": True, "deleted_at": None}))
    return email


def _client_from(ip):
    from app.main import app
    return TestClient(app, client=(ip, 50000))


def _login(c, email, password):
    return c.post("/api/v1/auth/login", json={"email": email, "password": password})


def test_wrong_passwords_from_another_ip_do_not_lock_the_owner(client, victim):
    attacker = _client_from("203.0.113.66")
    for _ in range(5):
        assert _login(attacker, victim, "Wrong-Passw0rd!").status_code == 401
    assert _login(attacker, victim, PASSWORD).status_code == 429  # the attacker's IP is locked

    owner = _client_from("198.51.100.7")
    assert _login(owner, victim, PASSWORD).status_code == 200


def test_same_ip_is_still_locked_after_five_failures(client, victim):
    c = _client_from("192.0.2.10")
    for _ in range(5):
        assert _login(c, victim, "Wrong-Passw0rd!").status_code == 401
    assert _login(c, victim, PASSWORD).status_code == 429
