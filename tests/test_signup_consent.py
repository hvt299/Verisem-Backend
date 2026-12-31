"""S1 (M4): the "I have read and agree" tick is stored with its time and the version of the text.

Before: the web form checked the box in the browser only; nothing was sent or stored.
"""
import pytest

from app.services.domain import auth_service
from tests.conftest import run
from tests.test_auth_tokens import PASSWORD, _fake_google

BASE = {"email": "consent@example.com", "full_name": "New User", "password": PASSWORD, "role": "applicant"}


@pytest.fixture(autouse=True)
def no_email(monkeypatch):
    monkeypatch.setattr(auth_service, "send_verification_email", lambda *a, **kw: None)


def _register(client, **extra):
    return client.post("/api/v1/auth/register", json={**BASE, **extra})


def _user(db, email=BASE["email"]):
    return run(db.users.find_one({"email": email}))


REQUIRED = {"terms_accepted": True, "privacy_accepted": True, "ai_transfer_accepted": True}


def test_register_stores_one_consent_per_purpose(client, db):
    assert _register(client, **REQUIRED, marketing_consent=False).status_code == 201
    consents = _user(db)["consents"]
    assert {c["purpose"]: c["granted"] for c in consents} == {
        "terms": True, "personal_data": True, "ai_transfer_abroad": True, "marketing": False}
    assert all(c["version"] == auth_service.TERMS_VERSION and c["at"] for c in consents)


@pytest.mark.parametrize("refused", REQUIRED)
def test_refusing_a_required_purpose_writes_nothing(client, db, refused):
    assert _register(client, **{**REQUIRED, refused: False}).status_code == 400
    assert _user(db) is None


def test_an_older_web_build_can_still_register_but_no_consent_is_invented(client, db):
    assert _register(client).status_code == 201
    assert "consents" not in _user(db)


@pytest.mark.parametrize("accepted, status", [(True, 200), (False, 400)])
def test_social_sign_up_stores_the_consent(client, db, monkeypatch, accepted, status):
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "verisem.apps.googleusercontent.com")
    _fake_google(monkeypatch, aud="verisem.apps.googleusercontent.com")
    r = client.post("/api/v1/auth/google", json={"access_token": "ya29.fake", "role": "applicant",
                                                 **REQUIRED, "ai_transfer_accepted": accepted})
    assert r.status_code == status, r.text
    user = _user(db, "g@example.com")
    assert len(user["consents"]) == 3 if accepted else user is None
