"""Groups 2 and 3 of the backlog of 30/12/2026: gender field, closing a job, followers, plan expiry,
hidden companies, interview reminders, weekly jobs, screening questions."""
from datetime import datetime, timedelta, timezone

import pytest
from bson import ObjectId

from tests.conftest import run
from tests.test_hr_job_lifecycle import editable, limits  # noqa: F401
from tests.test_talent_discovery import hunt  # noqa: F401

API = "/api/v1"
MONDAY = datetime(2027, 1, 4, 1, 0, tzinfo=timezone.utc)


def _now(**delta):
    return datetime.now(timezone.utc) + timedelta(**delta)


@pytest.fixture
def outbox(monkeypatch):
    """E-mails that would go to Brevo."""
    import app.services.email_service as es
    sent = []

    async def fake(to_email, subject, html_content, attachments=None):
        sent.append({"to": to_email, "subject": subject, "html": html_content})
    monkeypatch.setattr(es, "send_email_via_brevo", fake)
    return sent


@pytest.fixture
def company(db, make_user):
    cid = str(ObjectId())
    run(db.companies.insert_one({"_id": ObjectId(cid), "name": "Acme", "status": "verified", "industries": ["it"],
                                 "deleted_at": None}))
    owner_id, owner_h = make_user("hr_owner", company_id=cid)
    return {"id": cid, "owner_id": owner_id, "h": owner_h}


@pytest.fixture
def posting(monkeypatch):
    from app.routers import job_router

    async def features(_company):
        return {"max_active_jobs": 50, "max_job_edits": 0, "can_customize_ai_weights": True}

    async def embedding(_text):
        return [0.1]

    async def industries(*_a):
        return None
    monkeypatch.setattr(job_router, "get_company_plan_features", features)
    monkeypatch.setattr(job_router, "get_embedding", embedding)
    monkeypatch.setattr(job_router, "ensure_valid_industries", lambda *_a: None)


def _payload(company_id, **extra):
    return {"title": "Kỹ sư Backend", "company_id": company_id, "industry": "it", "required_skills": [{"name": "Python"}],
            "description": "Mô tả", "requirements": "Yêu cầu", **extra}


def _notes(db, user_id):
    return run(db.notifications.find({"recipient_user_id": user_id}).to_list(None))


# ---------------------------------------------------------------- gender (2.4)

def test_gender_needs_a_reason_and_is_not_an_edit(client, db, company, posting):
    def create(**extra):
        return client.post(f"{API}/jobs", json=_payload(company["id"], **extra), headers=company["h"])
    for reason in (None, "", "   ", "vì thế"):
        r = create(gender_requirement="Nữ", gender_reason=reason)
        assert r.status_code == 400 and "lý do" in r.json()["detail"]
    r = create(gender_requirement="Nữ", gender_reason="  Nhân viên khu tắm nữ của hồ bơi ")
    assert r.status_code == 200, r.text
    job_id = r.json()["job_id"]
    job = run(db.jobs.find_one({"_id": ObjectId(job_id)}))
    assert job["gender_reason"] == "Nhân viên khu tắm nữ của hồ bơi"

    # max_job_edits is 0 here: dropping the requirement must still be possible, and clears the reason
    body = _payload(company["id"], gender_requirement="Không yêu cầu", gender_reason="còn sót lại từ trước")
    r = client.put(f"{API}/jobs/{job_id}", json=body, headers=company["h"])
    assert r.status_code == 200, r.text
    job = run(db.jobs.find_one({"_id": ObjectId(job_id)}))
    assert (job["gender_requirement"], job["gender_reason"]) == ("Không yêu cầu", None)


# ---------------------------------------------------------------- U4

def test_followers_hear_of_a_new_job(client, db, make_user, company, posting):
    follower, _ = make_user("applicant")
    locked, _ = make_user("applicant", is_active=False)
    other, _ = make_user("applicant")
    run(db.saved_companies.insert_many([
        {"applicant_user_id": follower, "company_id": company["id"], "deleted_at": None},
        {"applicant_user_id": locked, "company_id": company["id"], "deleted_at": None},
        {"applicant_user_id": other, "company_id": str(ObjectId()), "deleted_at": None}]))
    job_id = client.post(f"{API}/jobs", json=_payload(company["id"]), headers=company["h"]).json()["job_id"]
    note, = _notes(db, follower)
    assert "Acme" in note["title"] and note["action_url"] == f"/jobs/{job_id}"
    assert not _notes(db, locked) and not _notes(db, other)


# ---------------------------------------------------------------- H3 + U6

def test_closing_summary_lists_who_waits(client, db, make_user, company):
    jid = ObjectId()
    run(db.jobs.insert_one({"_id": jid, "company_id": company["id"], "title": "T", "status": "open", "headcount": 1,
                            "required_skills": [], "assigned_hr_ids": [], "deleted_at": None}))
    ids = {}
    for status in ("new", "reviewing", "interview", "offered", "hired", "rejected", "withdrawn"):
        ids[status] = str(run(db.applications.insert_one(
            {"job_id": str(jid), "company_id": company["id"], "status": status, "applied_at": _now(), "deleted_at": None})).inserted_id)
    url = f"{API}/jobs/{jid}/closing"
    data = client.get(url, headers=company["h"]).json()["data"]
    assert data == {"headcount": 1, "hired": 1, "waiting_ids": [ids["new"], ids["reviewing"]], "in_progress": 2}
    _, member_h = make_user("hr_member", company_id=company["id"])
    _, stranger_h = make_user("hr_owner", company_id=str(ObjectId()))
    assert client.get(url, headers=member_h).status_code == 403
    assert client.get(url, headers=stranger_h).status_code == 404
    # the waiting ones are answered through the existing bulk endpoint, also once the job is closed
    assert client.patch(f"{API}/jobs/{jid}/status", json={"status": "closed"}, headers=company["h"]).status_code == 200
    r = client.post(f"{API}/cv/applications/bulk-status", headers=company["h"],
                    json={"application_ids": data["waiting_ids"], "status": "rejected", "rejection_reason": "Đã đóng tin"})
    assert r.status_code == 200 and len(r.json()["updated_ids"]) == 2, r.text


# ---------------------------------------------------------------- B1

def _subscribe(db, owner_type, owner_id, end, status="active"):
    plan = run(db.subscription_plans.insert_one({"name": "Pro", "plan_code": "hr_pro", "deleted_at": None})).inserted_id
    return run(db.subscriptions.insert_one({"owner_type": owner_type, "owner_id": owner_id, "plan_id": str(plan),
                                            "plan_code": "hr_pro", "status": status, "period_end": end})).inserted_id


def test_plan_expiry_is_announced_once_per_stage(db, company, outbox):
    from app.services.plan_reminders import remind_plan_expiry
    end = _now(days=6, hours=12).replace(microsecond=0)
    sub = _subscribe(db, "company", company["id"], end)
    remind = lambda at: run(remind_plan_expiry(at))  # noqa: E731
    assert remind(end - timedelta(days=8)) == 0
    assert remind(end - timedelta(days=6)) == 1
    assert remind(end - timedelta(days=5)) == 0
    assert remind(end - timedelta(hours=20)) == 1
    assert remind(end - timedelta(hours=1)) == 0
    # renewed: the new end date starts again
    later = end + timedelta(days=30)
    run(db.subscriptions.update_one({"_id": sub}, {"$set": {"period_end": later}}))
    assert remind(later - timedelta(days=6)) == 1
    assert [n["title"] for n in _notes(db, company["owner_id"])] == ["Gói Pro còn 7 ngày", "Gói Pro còn 1 ngày", "Gói Pro còn 7 ngày"]
    assert len(outbox) == 3 and "/hr/billing" in outbox[0]["html"]


def test_plan_ended_is_announced_to_the_right_owner(db, make_user, outbox):
    from app.services.plan_reminders import remind_plan_expiry
    ended, _ = make_user("applicant", language="en")
    old, _ = make_user("applicant")
    upgraded, _ = make_user("applicant")
    _subscribe(db, "applicant", ended, _now(hours=-2), "expired")
    _subscribe(db, "applicant", old, _now(days=-40), "expired")
    _subscribe(db, "applicant", upgraded, _now(hours=-2), "expired")
    _subscribe(db, "applicant", upgraded, _now(days=20))
    assert run(remind_plan_expiry()) == 1 and run(remind_plan_expiry()) == 0
    note, = _notes(db, ended)
    assert "đã hết hạn" in note["title"] and note["action_url"] == "/applicant/billing"
    assert not _notes(db, old) and not _notes(db, upgraded)
    assert outbox[0]["subject"] == "Your Pro plan has ended"


# ---------------------------------------------------------------- U1

def test_a_hidden_company_does_not_find_the_applicant(hunt, client, db):  # noqa: F811
    uid, h = hunt["seeker"](["Python"])
    run(db.users.update_one({"_id": ObjectId(uid)}, {"$set": {"full_name": "Nguyễn Văn An"}}))
    job = hunt["job"]()
    row, = hunt["discover"](job).json()["results"]
    assert row["full_name"] == "Nguyễn V. A."

    r = client.patch(f"{API}/auth/profile", headers=h, json={"hidden_from_company_ids": [hunt["company"], str(ObjectId()), "x"]})
    assert r.status_code == 200, r.text
    assert client.get(f"{API}/auth/profile", headers=h).json()["hidden_from_companies"] == [{"id": hunt["company"], "name": "Acme"}]
    # at once, although the scan is cached, and also on a new scan
    assert hunt["discover"](job).json()["results"] == []
    assert hunt["discover"](job, refresh=True).json()["results"] == []
    for url, body in (("invite", {"applicant_user_id": uid, "job_id": job}), ("bookmark", {"applicant_user_id": uid})):
        assert client.post(f"{API}/cv/talent-pool/{url}", json=body, headers=hunt["owner_h"]).status_code == 404
    client.patch(f"{API}/auth/profile", headers=h, json={"hidden_from_company_ids": []})
    assert len(hunt["discover"](job, refresh=True).json()["results"]) == 1


def test_the_full_name_shows_once_the_person_agrees_or_applies(hunt, client, db):  # noqa: F811
    uid, _ = hunt["seeker"](["Python"])
    run(db.users.update_one({"_id": ObjectId(uid)}, {"$set": {"full_name": "Trần Thị Bích"}}))
    job = hunt["job"]()
    hunt["discover"](job)
    assert client.post(f"{API}/cv/talent-pool/bookmark", json={"applicant_user_id": uid, "job_id": job},
                       headers=hunt["owner_h"]).status_code == 200

    def names():
        saved = client.get(f"{API}/cv/talent-pool/bookmarked", headers=hunt["owner_h"]).json()
        return saved[0]["full_name"], hunt["discover"](job).json()["results"][0]["full_name"]
    assert names() == ("Trần T. B.", "Trần T. B.")
    answer = {"job_id": job, "response": {"status": "contact_allowed", "at": _now(hours=-1)}}
    run(db.talent_pools.update_one({"applicant_user_id": uid}, {"$set": {"invitations": [answer]}}))
    assert names() == ("Trần Thị Bích", "Trần Thị Bích")
    run(db.talent_pools.update_one({"applicant_user_id": uid}, {"$push": {
        "invitations": {"job_id": "j2", "response": {"status": "declined", "at": _now()}}}}))
    assert names() == ("Trần T. B.", "Trần T. B.")  # the latest answer counts
    run(db.applications.insert_one({"company_id": hunt["company"], "job_id": str(ObjectId()), "applicant_user_id": uid,
                                    "status": "new", "deleted_at": None}))
    assert names() == ("Trần Thị Bích", "Trần Thị Bích")


# ---------------------------------------------------------------- U2

def test_interviews_are_reminded_a_day_before(db, make_user, company, outbox):
    from app.services.interview_reminders import remind_interviews
    applicant, _ = make_user("applicant", language="en")
    former, _ = make_user("hr_member", company_id=str(ObjectId()))
    jid = run(db.jobs.insert_one({"company_id": company["id"], "title": "Backend", "status": "open", "deleted_at": None})).inserted_id
    app_id = run(db.applications.insert_one({
        "job_id": str(jid), "company_id": company["id"], "applicant_user_id": applicant, "status": "interview",
        "cv_snapshot": {"candidate_info": {"full_name": "An", "email": "an@example.com"}}, "deleted_at": None})).inserted_id
    now = _now().replace(microsecond=0)

    def book(hours, **extra):
        return run(db.interviews.insert_one({
            "application_id": str(app_id), "job_id": str(jid), "company_id": company["id"], "status": "scheduled",
            "scheduled_time": now + timedelta(hours=hours), "interviewers": [company["owner_id"], former],
            "location": "Tầng 5", "created_at": now - timedelta(days=3), "deleted_at": None, **extra})).inserted_id
    soon = book(20)
    book(48)
    book(-1)
    book(5, status="cancelled")
    book(6, created_at=now - timedelta(hours=1))  # just invited
    book(7, candidate_response={"status": "declined"})
    assert run(remind_interviews(now)) == 1 and run(remind_interviews(now)) == 0
    assert len(_notes(db, applicant)) == len(_notes(db, company["owner_id"])) == 1 and not _notes(db, former)
    assert outbox[0]["to"] == "an@example.com" and outbox[0]["subject"].startswith("Interview reminder")
    assert "Tầng 5" in outbox[0]["html"] and len(outbox) == 2
    run(db.interviews.update_one({"_id": soon}, {"$set": {"scheduled_time": now + timedelta(hours=23)}}))
    assert run(remind_interviews(now)) == 1  # moved: reminded for the new time


# ---------------------------------------------------------------- U3

def test_weekly_jobs_only_for_those_who_asked(client, db, make_user, company, outbox):
    from app.services.job_alerts import send_job_alerts

    def seeker(alerts):
        uid, h = make_user("applicant")
        run(db.applicant_profiles.insert_one({"user_id": uid, "deleted_at": None}))
        run(db.cvs.insert_one({"owner_user_id": uid, "extracted_skills": [{"name": "Python"}], "deleted_at": None}))
        if alerts:
            assert client.patch(f"{API}/auth/profile", json={"job_alerts": True}, headers=h).status_code == 200
        return uid
    asked, silent = seeker(True), seeker(False)

    def job(title, days_ago, skill="Python"):
        run(db.jobs.insert_one({"company_id": company["id"], "title": title, "status": "open", "deadline": None,
                                "required_skills": [{"name": skill}], "created_at": MONDAY - timedelta(days=days_ago), "deleted_at": None}))
    job("Mới", 2)
    job("Cũ", 20)
    job("Khác", 1, skill="Kế toán")
    assert run(send_job_alerts(MONDAY + timedelta(days=1))) == 0
    assert run(send_job_alerts(MONDAY)) == 1 and run(send_job_alerts(MONDAY + timedelta(hours=1))) == 0
    assert "Mới" in outbox[0]["html"] and "Cũ" not in outbox[0]["html"] and "Khác" not in outbox[0]["html"]
    assert _notes(db, asked) and not _notes(db, silent)


# ---------------------------------------------------------------- H1

def test_screening_questions_are_answered_when_applying(client, db, make_user, company, posting, monkeypatch):
    from app.routers import applicant_router
    monkeypatch.setattr(applicant_router, "score_cv", lambda *_a: {"total_score": 50.0})
    questions = [{"question": "Mức lương mong muốn?"}, {"question": "Bạn làm ca đêm được không?", "kind": "yes_no"},
                 {"question": "Ghi chú thêm?", "required": False}]
    post = lambda qs: client.post(f"{API}/jobs", json=_payload(company["id"], screening_questions=qs), headers=company["h"])  # noqa: E731
    assert post(questions * 2).status_code == 422
    assert post([questions[0], {"question": "mức LƯƠNG mong muốn? "}]).status_code == 400
    job_id = post(questions).json()["job_id"]
    assert [q["question"] for q in client.get(f"{API}/jobs/public/{job_id}").json()["screening_questions"]] == \
        [q["question"] for q in questions]

    uid, h = make_user("applicant")
    run(db.cvs.insert_one({"owner_user_id": uid, "is_primary": True, "raw_text": "x", "candidate_info": {"full_name": "An"},
                           "extracted_skills": [], "deleted_at": None}))

    def apply(*answers):
        return client.post(f"{API}/apply/jobs/{job_id}", headers=h,
                           json={"answers": [{"question": q["question"], "answer": a} for q, a in zip(questions, answers)]})
    assert apply().status_code == 400 and apply("20 triệu", "có thể").status_code == 400
    r = apply(" 20 triệu ", "yes")
    assert r.status_code == 200, r.text
    row, = client.get(f"{API}/jobs/{job_id}/ranking", headers=company["h"]).json()["leaderboard"]
    assert row["screening_answers"] == [{"question": "Mức lương mong muốn?", "kind": "text", "answer": "20 triệu"},
                                        {"question": "Bạn làm ca đêm được không?", "kind": "yes_no", "answer": "yes"}]
    # changing the questions uses no edit of the plan (0 left here) and keeps the answers as given
    r = client.put(f"{API}/jobs/{job_id}", json=_payload(company["id"], screening_questions=questions[:1]), headers=company["h"])
    assert r.status_code == 200, r.text
    from app.services.domain.auth_service import AuthService
    run(AuthService.anonymize_applications(uid))
    assert "screening_answers" not in run(db.applications.find_one({"applicant_user_id": uid}))
