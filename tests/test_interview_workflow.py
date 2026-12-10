"""P3 group 3, interview workflow steps 1-2 (section 3.3).

Step 1: PATCH /cv/applications/{id} accepted any status change (new -> hired, back out of
rejected...). Now only valid transitions pass (409 otherwise), rejecting needs a reason, the
final states (hired, rejected, withdrawn) are reopened by the Owner only, and an application
cannot become hired while a round is still ahead.

Step 2: the schedule sent with "interview" was free text pushed into the application, and the
`interviews` collection had no list API. Now every round is an `interviews` document, listed by
application, interviewer and date range, and shown to the applicant.
"""
from datetime import datetime, timedelta, timezone

import pytest
from bson import ObjectId

from tests.conftest import run


@pytest.fixture
def flow(client, db, make_user, monkeypatch):
    from app.routers import cv_router, interview_router

    sent = []
    monkeypatch.setattr(cv_router, "send_interview_email", lambda **kw: sent.append(kw))
    monkeypatch.setattr(interview_router, "send_interview_email", lambda **kw: sent.append(kw))

    company = str(ObjectId())
    run(db.companies.insert_one({"_id": ObjectId(company), "name": "Acme", "status": "verified", "deleted_at": None}))
    owner_id, owner_h = make_user("hr_owner", company_id=company)
    member_id, member_h = make_user("hr_member", company_id=company)
    other_id, other_h = make_user("hr_member", company_id=company)
    applicant_id, applicant_h = make_user("applicant")
    job = ObjectId()
    run(db.jobs.insert_one({"_id": job, "title": "Backend", "company_id": company, "status": "open",
                            "assigned_hr_ids": [member_id], "deleted_at": None}))

    def application(status="new"):
        oid = ObjectId()
        run(db.applications.insert_one({
            "_id": oid, "job_id": str(job), "company_id": company, "status": status,
            "applicant_user_id": applicant_id, "source": "applicant_apply", "deleted_at": None,
            "applied_at": datetime.now(timezone.utc),
            "cv_snapshot": {"display_name": "An", "candidate_info": {"email": "an@example.com"}}}))
        return str(oid)

    def patch(app_id, headers=member_h, **body):
        return client.patch(f"/api/v1/cv/applications/{app_id}", json=body, headers=headers)

    return {"db": db, "company": company, "job": str(job), "owner_id": owner_id, "owner_h": owner_h,
            "member_id": member_id, "member_h": member_h, "other_h": other_h, "applicant_h": applicant_h,
            "application": application, "patch": patch, "sent": sent, "_client": client}


def _in(days=0, hours=0):
    return (datetime.now(timezone.utc) + timedelta(days=days, hours=hours)).isoformat()


# ---------------------------------------------------------------- step 1: state machine

def test_invalid_jumps_are_refused(flow):
    app_id = flow["application"]("new")
    r = flow["patch"](app_id, status="hired")
    assert r.status_code == 409, r.text  # was 200: new -> hired in one step
    assert flow["patch"](app_id, status="offered").status_code == 409
    assert flow["patch"](app_id, status="reviewing").status_code == 200


def test_hr_cannot_set_withdrawn(flow):
    assert flow["patch"](flow["application"]("reviewing"), status="withdrawn").status_code == 409


def test_reject_needs_a_reason_and_keeps_it(flow):
    app_id = flow["application"]("reviewing")
    assert flow["patch"](app_id, status="rejected").status_code == 400
    assert flow["patch"](app_id, status="rejected", rejection_reason="  ").status_code == 400

    r = flow["patch"](app_id, status="rejected", rejection_reason="Chưa đủ kinh nghiệm")
    assert r.status_code == 200, r.text
    doc = run(flow["db"].applications.find_one({"_id": ObjectId(app_id)}))
    assert doc["rejection_reason"] == "Chưa đủ kinh nghiệm"
    assert doc["status_history"][-1]["reason"] == "Chưa đủ kinh nghiệm"


def test_final_states_reopen_by_owner_only(flow):
    app_id = flow["application"]("rejected")
    assert flow["patch"](app_id, status="reviewing").status_code == 409  # member
    assert flow["patch"](app_id, headers=flow["owner_h"], status="interview").status_code == 409  # only to reviewing
    assert flow["patch"](app_id, headers=flow["owner_h"], status="reviewing").status_code == 200

    withdrawn = flow["application"]("withdrawn")
    assert flow["patch"](withdrawn, headers=flow["owner_h"], status="reviewing").status_code == 200


def test_not_hired_while_a_round_is_ahead(flow):
    app_id = flow["application"]("reviewing")
    r = flow["patch"](app_id, status="interview", send_email=True,
                      interview_schedule={"scheduled_time": _in(days=2), "location": "Tầng 3"})
    assert r.status_code == 200, r.text
    round_id = r.json()["interview_id"]

    assert flow["patch"](app_id, status="hired").status_code == 409

    resp = flow_client_patch_round(flow, round_id, status="cancelled")
    assert resp.status_code == 200, resp.text
    assert flow["patch"](app_id, status="hired").status_code == 200


def flow_client_patch_round(flow, round_id, headers=None, **body):
    return flow["_client"].patch(f"/api/v1/interviews/{round_id}", json=body, headers=headers or flow["member_h"])


# ---------------------------------------------------------------- step 2: one schedule store

def test_interview_status_creates_a_round_not_an_embedded_schedule(flow):
    app_id = flow["application"]("reviewing")
    r = flow["patch"](app_id, status="interview", send_email=True,
                      interview_schedule={"round_name": "Kỹ thuật", "scheduled_time": "2030-03-20T14:00:00",
                                          "duration_minutes": 90, "meeting_link": "https://meet.example.com/x"})
    assert r.status_code == 200, r.text

    doc = run(flow["db"].applications.find_one({"_id": ObjectId(app_id)}))
    assert "interview_schedules" not in doc  # was pushed into the application
    rounds = list(run(flow["db"].interviews.find({"application_id": app_id}).to_list(None)))
    assert len(rounds) == 1
    rd = rounds[0]
    assert (rd["round_name"], rd["duration_minutes"], rd["status"]) == ("Kỹ thuật", 90, "scheduled")
    assert rd["interviewers"] == [flow["member_id"]] and rd["job_id"] == flow["job"]
    # a time without a zone is Vietnam time: 14:00 +07 = 07:00 UTC
    when = rd["scheduled_time"] if rd["scheduled_time"].tzinfo else rd["scheduled_time"].replace(tzinfo=timezone.utc)
    assert when == datetime(2030, 3, 20, 7, 0, tzinfo=timezone.utc)
    assert flow["sent"] and flow["sent"][0]["interview_time"].startswith("14:00")
    assert flow["sent"][0]["job_title"] == "Backend" and flow["sent"][0]["company_name"] == "Acme"


def test_interviewers_must_belong_to_the_company(flow, make_user):
    outsider, _ = make_user("hr_owner", company_id=str(ObjectId()))
    app_id = flow["application"]("reviewing")
    r = flow["patch"](app_id, status="interview",
                      interview_schedule={"scheduled_time": _in(days=1), "interviewers": [outsider]})
    assert r.status_code == 400
    assert run(flow["db"].applications.find_one({"_id": ObjectId(app_id)}))["status"] == "reviewing"


def test_more_rounds_and_lists(flow):
    client = flow["_client"]
    app_id = flow["application"]("reviewing")
    flow["patch"](app_id, status="interview", interview_schedule={"scheduled_time": _in(days=1)})

    r = client.post("/api/v1/interviews/", headers=flow["member_h"], json={
        "application_id": app_id, "round_name": "Vòng 2", "scheduled_time": _in(days=5),
        "interviewers": [flow["member_id"], flow["owner_id"]], "send_email": False})
    assert r.status_code == 200, r.text

    by_app = client.get(f"/api/v1/interviews/application/{app_id}", headers=flow["member_h"]).json()["data"]
    assert [x["round_name"] for x in by_app] == ["Phỏng vấn", "Vòng 2"]
    assert by_app[0]["candidate_name"] == "An" and by_app[0]["job_title"] == "Backend"

    mine = client.get("/api/v1/interviews/", params={"interviewer": "me"}, headers=flow["owner_h"]).json()["data"]
    assert [x["round_name"] for x in mine] == ["Vòng 2"]

    week = client.get("/api/v1/interviews/", params={"from": _in(days=0), "to": _in(days=3)},
                      headers=flow["owner_h"]).json()["data"]
    assert [x["round_name"] for x in week] == ["Phỏng vấn"]

    # a member not assigned to the job and not on the panel sees nothing
    assert client.get("/api/v1/interviews/", headers=flow["other_h"]).json()["data"] == []
    assert client.get(f"/api/v1/interviews/application/{app_id}", headers=flow["other_h"]).status_code == 403


def test_round_only_added_at_interview_status(flow):
    app_id = flow["application"]("reviewing")
    r = flow["_client"].post("/api/v1/interviews/", headers=flow["member_h"],
                             json={"application_id": app_id, "scheduled_time": _in(days=1)})
    assert r.status_code == 409


def test_reschedule_and_outcome(flow):
    app_id = flow["application"]("reviewing")
    round_id = flow["patch"](app_id, status="interview",
                             interview_schedule={"scheduled_time": _in(days=1)}).json()["interview_id"]

    assert flow_client_patch_round(flow, round_id, status="completed").status_code == 409  # not yet held
    r = flow_client_patch_round(flow, round_id, scheduled_time=_in(days=3), send_email=True)
    assert r.status_code == 200, r.text
    doc = run(flow["db"].interviews.find_one({"_id": ObjectId(round_id)}))
    assert len(doc["reschedule_history"]) == 1
    assert flow["sent"] and "dời" in flow["sent"][-1]["custom_message"]

    run(flow["db"].interviews.update_one({"_id": ObjectId(round_id)},
                                         {"$set": {"scheduled_time": datetime.now(timezone.utc) - timedelta(hours=2)}}))
    assert flow_client_patch_round(flow, round_id, status="completed").status_code == 200
    assert flow_client_patch_round(flow, round_id, status="cancelled").status_code == 409  # already closed
    assert flow["patch"](app_id, status="hired").status_code == 200


def test_applicant_sees_rounds_but_not_hr_notes(flow):
    app_id = flow["application"]("reviewing")
    flow["patch"](app_id, status="interview", interview_schedule={"scheduled_time": _in(days=1), "location": "Tầng 3"})
    run(flow["db"].applications.update_one({"_id": ObjectId(app_id)}, {"$set": {"notes": ["nội bộ"], "ai_score": {"x": 1}}}))

    r = flow["_client"].get("/api/v1/apply/my-applications", headers=flow["applicant_h"])
    assert r.status_code == 200, r.text
    item = next(a for a in r.json() if a["id"] == app_id)
    assert item["job_title"] == "Backend" and item["company_name"] == "Acme"
    assert [(x["location"], x["status"]) for x in item["interviews"]] == [("Tầng 3", "scheduled")]
    assert "notes" not in item and "ai_score" not in item
    assert all(set(h) <= {"from_status", "to_status", "changed_at"} for h in item["status_history"])


def test_withdraw_cancels_the_rounds_ahead(flow):
    app_id = flow["application"]("reviewing")
    round_id = flow["patch"](app_id, status="interview",
                             interview_schedule={"scheduled_time": _in(days=1)}).json()["interview_id"]

    r = flow["_client"].post(f"/api/v1/apply/applications/{app_id}/withdraw", headers=flow["applicant_h"])
    assert r.status_code == 200, r.text
    assert run(flow["db"].interviews.find_one({"_id": ObjectId(round_id)}))["status"] == "cancelled"


def test_migration_copies_old_schedules_once(db):
    from scripts.migrate_interview_schedules import migrate_interview_schedules, parse_interview_time

    assert parse_interview_time("14:00 - Thứ Tư, 20/10/2026") == datetime(2026, 10, 20, 7, 0, tzinfo=timezone.utc)
    assert parse_interview_time("chiều mai") is None

    app = ObjectId()
    run(db.applications.insert_one({"_id": app, "job_id": "j", "company_id": "c", "status": "interview",
                                    "status_history": [{"to_status": "interview", "changed_by_user_id": "hr1"}],
                                    "interview_schedules": [
                                        {"interview_time": "09:30 - 01/02/2020", "location": "HN"},
                                        {"interview_time": "chiều mai", "location": "HCM",
                                         "created_at": datetime(2099, 1, 1, tzinfo=timezone.utc)}]}))

    dry = run(migrate_interview_schedules(db))
    assert (dry["applications"], dry["rounds"], dry["inserted"]) == (1, 2, 0)
    assert run(db.interviews.count_documents({})) == 0

    done = run(migrate_interview_schedules(db, apply=True))
    assert done["inserted"] == 2
    rounds = run(db.interviews.find({"application_id": str(app)}).sort("legacy_source.index", 1).to_list(None))
    assert [(r["status"], r["time_unparsed"], r["interviewers"]) for r in rounds] == [
        ("completed", False, ["hr1"]), ("scheduled", True, ["hr1"])]

    again = run(migrate_interview_schedules(db, apply=True))
    assert again["applications"] == 0 and run(db.interviews.count_documents({})) == 2


def test_member_dashboard_reads_real_rounds(flow, monkeypatch):
    """The member dashboard showed fixed times (09:30, 11:00...) over applications at "interview"."""
    from app.services.analytics_service import AnalyticsService
    from app.repositories.job_repository import JobRepository
    VN_TZ = timezone(timedelta(hours=7))

    async def pipelines(query):
        return [{"job_id": flow["job"], "title": "Backend", "new_cvs": 0, "total_cvs": 1}]
    monkeypatch.setattr(JobRepository, "get_active_pipelines", pipelines)

    app_id = flow["application"]("reviewing")
    local_now = datetime.now(VN_TZ)
    today_at = (local_now + timedelta(minutes=30)) if local_now.hour < 23 else local_now
    if today_at.date() != local_now.date():  # keep the round on today's local date
        today_at = local_now
    flow["patch"](app_id, status="interview",
                  interview_schedule={"round_name": "Kỹ thuật", "scheduled_time": today_at.isoformat()})

    data = run(AnalyticsService.get_member_workspace_metrics(flow["member_id"]))

    rounds = [x for x in data["today_schedule"] if x["type"] == "interview"]
    assert [(x["time"], x["title"]) for x in rounds] == [(f"{today_at:%H:%M}", "Kỹ thuật - Backend")]
    assert rounds[0]["subtitle"] == "Ứng viên: An"
    assert data["todo_stats"]["interviews_this_week"] == 1
