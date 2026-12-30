"""L1 and L2 (backlog of 30/12/2026): people leaving and joining a company.

L1: a removed member stayed in the jobs and interview panels, and kept receiving notifications with
candidate names. L2: an e-mail that already had an account could not be invited at all, while signing
in with Google and an invitation link changed the role at once, without asking.
"""
from datetime import datetime, timedelta, timezone

import pytest
from bson import ObjectId

from tests.conftest import run

API = "/api/v1"


@pytest.fixture
def team(client, db, make_user, monkeypatch):
    sent = []
    monkeypatch.setattr("app.routers.company_router.send_hr_invite_email", lambda _bg, **kw: sent.append(kw))
    company = str(ObjectId())
    run(db.companies.insert_one({"_id": ObjectId(company), "name": "Acme", "status": "verified", "deleted_at": None}))
    owner_id, owner_h = make_user("hr_owner", company_id=company)
    member_id, member_h = make_user("hr_member", company_id=company)
    other_id, _ = make_user("hr_member", company_id=company)

    def job(title, hr, **extra):
        oid = ObjectId()
        run(db.jobs.insert_one({"_id": oid, "title": title, "company_id": company, "status": "open",
                                "assigned_hr_ids": hr, "deleted_at": None, **extra}))
        return oid

    def round_(people, days, status="scheduled"):
        oid = ObjectId()
        run(db.interviews.insert_one({"_id": oid, "company_id": company, "interviewers": people, "status": status,
                                      "scheduled_time": datetime.now(timezone.utc) + timedelta(days=days), "deleted_at": None}))
        return oid

    def invite(email, headers=owner_h):
        return client.post(f"{API}/companies/invite", json={"email": email}, headers=headers)

    return {"company": company, "owner_id": owner_id, "owner_h": owner_h, "member_id": member_id, "member_h": member_h,
            "other_id": other_id, "job": job, "round": round_, "invite": invite, "sent": sent}


def _notes(db, uid):
    return run(db.notifications.find({"recipient_user_id": uid}).to_list(None))


# ---------------------------------------------------------------- L1

def test_removed_member_leaves_jobs_and_upcoming_rounds(client, db, team):
    alone = team["job"]("Kế toán", [team["member_id"]])
    shared = team["job"]("Backend", [team["member_id"], team["other_id"]])
    closed = team["job"]("Cũ", [team["member_id"]], status="closed")
    ahead, past = team["round"]([team["member_id"]], 2), team["round"]([team["member_id"]], -2, "completed")

    r = client.delete(f"{API}/companies/members/{team['member_id']}", headers=team["owner_h"])

    assert r.status_code == 200, r.text
    assert [j["title"] for j in r.json()["jobs_without_hr"]] == ["Kế toán"]  # closed jobs need nobody
    assert r.json()["interviews_without_interviewer"] == 1
    hr = lambda j: run(db.jobs.find_one({"_id": j}))["assigned_hr_ids"]  # noqa: E731
    assert (hr(alone), hr(shared), hr(closed)) == ([], [team["other_id"]], [])
    assert run(db.interviews.find_one({"_id": ahead}))["interviewers"] == []
    assert run(db.interviews.find_one({"_id": past}))["interviewers"] == [team["member_id"]]  # history stays
    assert "Kế toán" in _notes(db, team["owner_id"])[0]["message"]


def test_nobody_is_told_when_nothing_is_left_behind(client, db, team):
    team["job"]("Backend", [team["member_id"], team["other_id"]])
    assert client.delete(f"{API}/companies/members/{team['member_id']}", headers=team["owner_h"]).status_code == 200
    assert _notes(db, team["owner_id"]) == []


def test_a_former_member_still_listed_gets_no_notification(db, team, make_user):
    from app.services.notify import job_hr_ids
    from app.services.response_time import remind_waiting_applications
    former, _ = make_user("applicant")
    elsewhere, _ = make_user("hr_member", company_id=str(ObjectId()))
    locked, _ = make_user("hr_member", company_id=team["company"], is_active=False)
    job = team["job"]("Backend", [former, elsewhere, locked, team["member_id"]])
    doc = run(db.jobs.find_one({"_id": job}))
    assert run(job_hr_ids(doc)) == [team["owner_id"], team["member_id"]]

    now = datetime(2026, 12, 28, 3, tzinfo=timezone.utc)  # a Monday
    run(db.applications.insert_one({"job_id": str(job), "company_id": team["company"], "status": "new",
                                    "applied_at": now - timedelta(days=20), "deleted_at": None}))
    run(remind_waiting_applications(now))
    assert _notes(db, former) == _notes(db, elsewhere) == _notes(db, locked) == []
    assert len(_notes(db, team["member_id"])) == 1


def test_a_member_who_deletes_the_account_is_released_too(client, db, team):
    job = team["job"]("Kế toán", [team["member_id"]])
    assert client.delete(f"{API}/auth/me/anonymize", headers=team["member_h"]).status_code == 200
    assert run(db.jobs.find_one({"_id": job}))["assigned_hr_ids"] == []
    assert len(_notes(db, team["owner_id"])) == 1


# ---------------------------------------------------------------- L2

def _state(client, token, headers=None):
    client.cookies.clear()
    r = client.post(f"{API}/companies/invite/preview", json={"token": token}, headers=headers or {})
    assert r.status_code == 200, r.text
    return r.json()


def _accept(client, token, headers):
    client.cookies.clear()
    return client.post(f"{API}/companies/invite/accept", json={"token": token}, headers=headers)


def test_an_applicant_joins_only_after_accepting(client, db, team, make_user):
    uid, h = make_user("applicant", email="an@example.com", language="en")
    _, stranger_h = make_user("applicant")

    assert team["invite"]("an@example.com").status_code == 200
    token = team["sent"][-1]["token"]
    assert team["sent"][-1]["lang"] == "en"
    assert run(db.users.find_one({"_id": ObjectId(uid)}))["role"] == "applicant"  # nothing changed yet
    assert _notes(db, uid)[0]["action_url"] == f"/invite?token={token}"

    assert _state(client, token)["state"] == "login"
    assert _state(client, token, stranger_h)["state"] == "wrong_account"
    assert _accept(client, token, stranger_h).status_code == 403
    page = _state(client, token, h)
    assert page["state"] == "accept" and page["company_name"] == "Acme"

    r = _accept(client, token, h)
    assert r.status_code == 200, r.text
    assert "access_token" not in r.json() and r.cookies.get("token")  # the new role comes in the cookie
    user = run(db.users.find_one({"_id": ObjectId(uid)}))
    assert user["role"] == "hr_member" and user["company_id"] == team["company"]
    assert client.get(f"{API}/companies/members", headers={"Authorization": f"Bearer {r.cookies['token']}"}).status_code == 200
    assert _state(client, token, h)["state"] == "member"
    assert _accept(client, token, h).status_code == 409


def test_an_old_invitation_does_not_bring_a_removed_member_back(client, db, team, make_user):
    uid, h = make_user("applicant", email="an@example.com")
    team["invite"]("an@example.com")
    token = team["sent"][-1]["token"]
    assert _accept(client, token, h).status_code == 200
    client.cookies.clear()
    assert client.delete(f"{API}/companies/members/{uid}", headers=team["owner_h"]).status_code == 200
    assert _state(client, token, h)["state"] == "blocked"
    assert _accept(client, token, h).status_code == 409


def test_who_cannot_be_invited(client, db, team, make_user):
    make_user("hr_owner", company_id=str(ObjectId()), email="boss@other.com")
    make_user("admin", email="admin@verisem.com")
    make_user("applicant", email="locked@example.com", is_active=False)
    make_user("hr_member", company_id=team["company"], email="here@example.com")
    for email in ("boss@other.com", "admin@verisem.com", "locked@example.com", "here@example.com"):
        assert team["invite"](email).status_code == 400, email
    assert team["sent"] == []


def test_a_new_person_is_sent_to_the_sign_up_form(client, team):
    assert team["invite"]("new@example.com").status_code == 200
    page = _state(client, team["sent"][-1]["token"])
    assert page["state"] == "register" and page["email"] == "new@example.com"
    assert client.post(f"{API}/companies/invite/preview", json={"token": "x"}).status_code == 400


def test_signing_in_with_google_never_changes_the_company(client, db, team, make_user):
    from fastapi import BackgroundTasks
    from app.routers.auth_router import SocialAuthRequest
    from app.services.domain.auth_service import AuthService
    uid, _ = make_user("applicant", email="an@example.com")
    team["invite"]("an@example.com")
    request = SocialAuthRequest(access_token="x", invite_token=team["sent"][-1]["token"])
    run(AuthService._process_social_login("an@example.com", "An", "", request, BackgroundTasks()))
    assert run(db.users.find_one({"_id": ObjectId(uid)}))["role"] == "applicant"
