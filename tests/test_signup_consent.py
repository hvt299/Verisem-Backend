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
    monkeypatch.setattr(auth_service, "send_verification_email", lambda *a: None)


def _register(client, **extra):
    return client.post("/api/v1/auth/register", json={**BASE, **extra})


def _user(db, email=BASE["email"]):
    return run(db.users.find_one({"email": email}))


def test_register_stores_the_consent(client, db):
    assert _register(client, terms_accepted=True, marketing_consent=False).status_code == 201
    user = _user(db)
    assert user["terms_version"] == auth_service.TERMS_VERSION and user["terms_accepted_at"]
    assert user["marketing_consent"] is False and user["marketing_consent_at"]


def test_register_without_agreeing_is_refused_and_writes_nothing(client, db):
    assert _register(client, terms_accepted=False).status_code == 400
    assert _user(db) is None


def test_an_older_web_build_can_still_register_but_no_consent_is_invented(client, db):
    assert _register(client).status_code == 201
    assert not {"terms_accepted_at", "terms_version", "marketing_consent"} & _user(db).keys()


@pytest.mark.parametrize("accepted, status", [(True, 200), (False, 400)])
def test_social_sign_up_stores_the_consent(client, db, monkeypatch, accepted, status):
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "verisem.apps.googleusercontent.com")
    _fake_google(monkeypatch, aud="verisem.apps.googleusercontent.com")
    r = client.post("/api/v1/auth/google",
                    json={"access_token": "ya29.fake", "role": "applicant", "terms_accepted": accepted})
    assert r.status_code == status, r.text
    user = _user(db, "g@example.com")
    assert (user["terms_version"] == auth_service.TERMS_VERSION) if accepted else user is None
