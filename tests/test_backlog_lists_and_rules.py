"""L3, L4, L6, L8 and L9 of the backlog of 30/12/2026."""
from datetime import datetime, timedelta, timezone

import pytest
from bson import ObjectId

from tests.conftest import run
from tests.test_hr_job_lifecycle import editable, limits  # noqa: F401
from tests.test_interview_workflow import flow  # noqa: F401

API = "/api/v1"


def _now(**delta):
    return datetime.now(timezone.utc) + timedelta(**delta)


# ---------------------------------------------------------------- L3 + L4: nothing past 100 is lost

def _pages(client, url, headers):
    out, skip = [], 0
    while True:
        r = client.get(url, params={"skip": skip, "limit": 100}, headers=headers)
        assert r.status_code == 200, r.text
        out += [x["id"] for x in r.json()]
        if len(r.json()) < 100:
            return out
        skip += 100


def test_every_job_and_application_can_be_loaded(client, db, make_user):
    company, same_moment = str(ObjectId()), _now()
    _, owner_h = make_user("hr_owner", company_id=company)
    uid, applicant_h = make_user("applicant")
    run(db.jobs.insert_many([{"title": f"Tin {i}", "company_id": company, "status": "open", "required_skills": [],
                              "description": "d", "requirements": "r", "created_at": same_moment, "deleted_at": None}
                             for i in range(130)]))
    run(db.applications.insert_many([{"applicant_user_id": uid, "job_id": str(ObjectId()), "company_id": company,
                                      "status": "new", "applied_at": same_moment, "deleted_at": None} for _ in range(130)]))
    for url, h in ((f"{API}/jobs", owner_h), (f"{API}/apply/my-applications", applicant_h)):
        ids = _pages(client, url, h)
        assert len(ids) == len(set(ids)) == 130, url


# ---------------------------------------------------------------- L6

def test_time_to_hire_uses_the_hiring_date_and_the_year(db):
    from app.services.analytics_service import AnalyticsService

    def hired(applied, at, **extra):
        history = [{"to_status": "reviewing", "changed_at": applied}] + ([{"to_status": "hired", "changed_at": at}] if at else [])
        run(db.applications.insert_one({"job_id": "j", "status": "hired", "applied_at": applied, "status_history": history,
                                        "updated_at": datetime(2027, 6, 1, tzinfo=timezone.utc), "deleted_at": None, **extra}))
    day = lambda y, m, d, h=0: datetime(y, m, d, h, tzinfo=timezone.utc)  # noqa: E731
    hired(day(2025, 12, 1), day(2025, 12, 11))
    hired(day(2026, 12, 1), day(2026, 12, 5))
    hired(day(2026, 12, 1), day(2026, 12, 7))
    hired(day(2026, 12, 29), day(2026, 12, 31, 20))  # already January in Vietnam
    hired(day(2026, 12, 1), None)                    # no recorded date: not guessed
    assert run(AnalyticsService._time_to_hire(["j"])) == [
        {"date": "Tháng 12/2025", "days": 10.0}, {"date": "Tháng 12/2026", "days": 5.0},
        {"date": "Tháng 01/2027", "days": 2.8}]


def test_company_analytics_still_answers(client, db, make_user, monkeypatch):
    from app.services.domain.subscription_service import SubscriptionService

    async def paid(*_args):
        return {"features": {"can_export_analytics": True}}, {"plan_code": "hr_pro"}
    monkeypatch.setattr(SubscriptionService, "get_current_plan", paid)
    company = str(ObjectId())
    run(db.companies.insert_one({"_id": ObjectId(company), "name": "Acme", "status": "verified", "deleted_at": None}))
    _, owner_h = make_user("hr_owner", company_id=company)
    r = client.get(f"{API}/companies/{company}/analytics", headers=owner_h)
    assert r.status_code == 200, r.text
    assert {"time_to_hire", "source_roi", "knockout_analysis", "experience_distribution"} <= set(r.json()["data"])


# ---------------------------------------------------------------- L8

def _save(flow, **changes):  # noqa: F811
    body = {"title": "Backend", "company_id": flow["company"], "industry": "it", "required_skills": [],
            "description": "d", "requirements": "r", "deadline": _now(days=3).isoformat(), **changes}
    return flow["_client"].put(f"{API}/jobs/{flow['job']}", json=body, headers=flow["member_h"])


@pytest.mark.parametrize("wrong", [
    {"salary": {"min_salary": 30, "max_salary": 20}}, {"salary": {"min_salary": -1}}, {"headcount": 0},
    {"deadline": (_now(days=-1)).isoformat()}])
def test_wrong_job_values_are_refused_on_create_and_update(editable, wrong):  # noqa: F811
    assert _save(editable, **wrong).status_code == 400
    body = {"title": "Backend", "company_id": editable["company"], "industry": "it", "required_skills": [],
            "description": "d", "requirements": "r", "deadline": _now(days=3).isoformat(), **wrong}
    r = editable["_client"].post(f"{API}/jobs", json=body, headers=editable["owner_h"])
    assert r.status_code == 400, r.text


def test_open_ended_salaries_are_fine(editable):  # noqa: F811
    for salary in ({"min_salary": 30}, {"max_salary": 20}, {"min_salary": 20, "max_salary": 20}, None):
        assert _save(editable, salary=salary).status_code == 200


def test_an_expired_job_can_be_edited_without_a_new_deadline(editable):  # noqa: F811
    old = _now(days=-5)
    run(editable["db"].jobs.update_one({"_id": ObjectId(editable["job"])}, {"$set": {"status": "expired", "deadline": old}}))
    assert _save(editable, title="Backend 2", deadline=old.isoformat()).status_code == 200


# ---------------------------------------------------------------- L9

def test_language_is_saved_and_used(client, db, make_user, monkeypatch):
    sent = []
    monkeypatch.setattr("app.services.domain.auth_service.send_reset_password_email", lambda *a, **kw: sent.append(kw["lang"]))
    uid, h = make_user("applicant", email="an@example.com")
    client.post(f"{API}/auth/forgot-password", json={"email": "an@example.com"})
    assert client.patch(f"{API}/auth/profile", json={"language": "fr"}, headers=h).status_code == 422
    assert client.patch(f"{API}/auth/profile", json={"language": "en"}, headers=h).status_code == 200
    assert client.get(f"{API}/auth/me", headers=h).json()["language"] == "en"
    client.post(f"{API}/auth/forgot-password", json={"email": "an@example.com"})
    assert sent == ["vi", "en"]


def test_interview_and_result_emails_follow_the_candidate(flow, monkeypatch):  # noqa: F811
    from app.routers import cv_router
    results = []
    monkeypatch.setattr(cv_router, "send_notification_email", lambda *a, **kw: results.append(kw))
    run(flow["db"].users.update_many({"role": "applicant"}, {"$set": {"language": "en"}}))
    app_id = flow["application"]("reviewing")
    r = flow["patch"](app_id, status="interview", send_email=True,
                      interview_schedule={"scheduled_time": "2027-01-20T07:00:00Z", "location": "Tầng 3"})
    assert r.status_code == 200, r.text
    assert flow["sent"][-1]["lang"] == "en" and flow["sent"][-1]["interview_time"] == "14:00, Wednesday 20/01/2027"
    assert flow["patch"](app_id, status="rejected", rejection_reason="x", send_email=True).status_code == 200
    assert results[-1]["status_label"] == "Not selected" and "Unfortunately" in results[-1]["message"]


def test_every_template_exists_in_both_languages():
    from app.services import email_service as es
    assert set(es.I18N_MESSAGES["vi"]) == set(es.I18N_MESSAGES["en"])
    assert set(es.INTERVIEW_TEXT["vi"]) == set(es.INTERVIEW_TEXT["en"])

    class Tasks:
        def add_task(self, _fn, *args):
            self.args = args
    t = Tasks()
    for case in ({"cancelled": True}, {"has_account": True}, {}):
        es.send_interview_email(t, "a@example.com", "An", "Dev {x}", "Acme", "10:00", "Online", custom_message="See you",
                                meeting_link="https://meet.google.com/a", lang="en", **case)
        assert not [w for w in ("phỏng vấn", "Ghi chú", "tham gia", "Bản quyền", "Vui lòng") if w in t.args[1] + t.args[2]]
