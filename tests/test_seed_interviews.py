"""scripts/seed_interviews.py: the sample rounds follow the rules of the app, move with the anchor and
never lead to an e-mail."""
from datetime import date, datetime, timedelta, timezone

import pytest
from bson import ObjectId

from scripts import seed_interviews as si
from tests.conftest import run

APPLIED = datetime(2026, 11, 23, 3, 45, tzinfo=timezone.utc)
REVIEWED = datetime(2026, 12, 1, 14, 0, tzinfo=timezone.utc)
ANCHORS = [date(2026, 12, 31) + timedelta(days=n) for n in range(0, 18)]
COMPANY_SIZE = 4  # applications per company, in the order of PLAN


@pytest.fixture
def demo(db):
    """The 5 companies of the plan with their HR, job and applications; ids of each company in a list."""
    companies = []
    ids = list(si.PLAN)
    for n in range(0, len(ids), COMPANY_SIZE):
        company_id, job_id = str(ObjectId()), ObjectId()
        run(db.companies.insert_one({"_id": ObjectId(company_id), "name": f"Công ty {n}", "deleted_at": None}))
        run(db.jobs.insert_one({"_id": job_id, "title": "Kỹ sư", "company_id": company_id, "status": "open", "deleted_at": None,
                                "location": {"address_detail": "Tầng 3"}}))
        staff = {}
        for key, role in (("O", "hr_owner"), ("A", "hr_member"), ("B", "hr_member"), ("C", "hr_member")):
            staff[key] = str(run(db.users.insert_one({"email": f"{key}{n}@verisem.vn", "full_name": key, "role": role, "company_id": company_id,
                                                      "is_active": True, "is_verified": True, "deleted_at": None})).inserted_id)
        for app_id in ids[n:n + COMPANY_SIZE]:
            run(db.applications.insert_one({
                "_id": ObjectId(app_id), "job_id": str(job_id), "company_id": company_id, "applicant_user_id": f"u{app_id}", "applied_at": APPLIED,
                "status": si.PLAN[app_id][0], "deleted_at": None, "cv_snapshot": {"candidate_info": {"full_name": "Nguyễn An", "email": "an@gmail.com"}}}))
            if any(r["status"] == "completed" and r["when"][0] == "past" for r in si.PLAN[app_id][1]):
                run(db.company_reviews.insert_one({"company_id": company_id, "applicant_user_id": f"u{app_id}", "created_at": REVIEWED}))
        companies.append({"id": company_id, **staff})
    return companies


@pytest.mark.parametrize("anchor", ANCHORS)
def test_no_rule_is_broken_whatever_the_day(db, demo, anchor):
    data = run(si.build(db, anchor))
    assert data["problems"] == [] and data["skipped"] == []
    assert len(data["rounds"]) == len({r["_id"] for r in data["rounds"]}) == 43


def test_dry_run_writes_nothing(db, demo):
    data = run(si.seed(db, date(2027, 1, 8)))
    assert data["rounds"] and run(db.interviews.count_documents({})) == run(db.interview_feedbacks.count_documents({})) == 0


def test_running_again_moves_the_rounds_and_keeps_the_others(db, demo):
    mine = run(db.interviews.insert_one({"application_id": "x", "round_name": "Tạo trong app"})).inserted_id
    first = run(si.seed(db, date(2027, 1, 4), apply=True))
    run(db.interview_feedbacks.insert_one({"interview_id": str(first["rounds"][0]["_id"]), "interviewer_user_id": "demo"}))
    ahead = {"status": "scheduled"}
    before = {r["_id"]: r["scheduled_time"] for r in run(db.interviews.find(ahead).to_list(None))}
    second = run(si.seed(db, date(2027, 1, 8), apply=True))
    assert second["replaced"] == 43 and second["others"] == 1
    assert run(db.interviews.count_documents({})) == 44 and run(db.interviews.find_one({"_id": mine}))
    assert run(db.interview_feedbacks.count_documents({})) == len(second["cards"])
    after = {r["_id"]: r["scheduled_time"] for r in run(db.interviews.find(ahead).to_list(None))}
    assert before.keys() == after.keys() and all(after[i] > before[i] for i in after)


def test_an_application_that_moved_on_is_left_alone(db, demo):
    app_id = "6b03bb4d60a15dec13e0f239"
    run(db.applications.update_one({"_id": ObjectId(app_id)}, {"$set": {"status": "rejected"}}))
    data = run(si.build(db, date(2027, 1, 8)))
    assert [s[0] for s in data["skipped"]] == [app_id] and not any(r["application_id"] == app_id for r in data["rounds"])


def test_the_hourly_reminder_sends_nothing(db, demo, monkeypatch):
    from app.services import interview_reminders
    sent = []
    monkeypatch.setattr(interview_reminders, "send_plain_email", lambda *a, **k: sent.append(a))
    data = run(si.seed(db, date(2027, 1, 8), apply=True))
    for r in data["rounds"]:
        assert run(interview_reminders.remind_interviews(r["scheduled_time"] - timedelta(hours=3))) == 0
    assert sent == [] and run(db.notifications.count_documents({})) == 0


def test_the_schedule_shows_them(client, db, demo, make_user):
    """Through the API: names, scorecard counts, the overlap, and the rounds a member sits on."""
    from app.core.security import build_token_payload, create_access_token
    run(si.seed(db, date(2027, 1, 8), apply=True))
    fpt = demo[0]

    def week(user_id, start="2027-01-04T00:00:00+07:00", end="2027-01-11T00:00:00+07:00"):
        user = run(db.users.find_one({"_id": ObjectId(user_id)}))
        token = create_access_token(build_token_payload({**user, "id": user_id}))
        r = client.get("/api/v1/interviews", params={"from": start, "to": end}, headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 200, r.text
        return r.json()["data"]
    rows = week(fpt["O"])
    assert [r["status"] for r in rows] == ["cancelled", "no_show", "completed", "scheduled", "scheduled"]
    assert len(rows[2]["feedback_by"]) == 1 and len(rows[2]["interviewers"]) == 2 and rows[0]["candidate_name"] == "Nguyễn An"
    assert set(rows[3]["interviewers"]) & set(rows[4]["interviewers"])
    assert {r["status"] for r in week(fpt["B"])} == {"cancelled", "no_show", "scheduled"}  # only the rounds of member B
    assert week(fpt["C"]) == []
    assert len(week(fpt["O"], "2027-01-11T00:00:00+07:00", "2027-01-18T00:00:00+07:00")) == 1
