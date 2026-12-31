"""The daily limits of applicants start again at 00:00 in Vietnam. They were counted from 00:00 UTC,
that is 07:00 in Vietnam, while the page said 00:00 and always showed the plan's limit as what was left."""
from datetime import datetime, timedelta, timezone

import pytest
from bson import ObjectId

from app.services.application_workflow import VN_TZ, vn_day_start
from tests.conftest import run

LATE = datetime(2027, 1, 5, 23, 30, tzinfo=VN_TZ)
AFTER_MIDNIGHT = datetime(2027, 1, 6, 0, 30, tzinfo=VN_TZ)


@pytest.fixture
def clock(monkeypatch):
    """Set the time the daily limits are read at."""
    from app.services import application_workflow

    def at(moment):
        monkeypatch.setattr(application_workflow, "vn_day_start", lambda now=None: vn_day_start(now or moment))
    return at


@pytest.fixture
def plan(monkeypatch):
    from app.routers import applicant_router

    async def features(_uid):
        return {"max_self_scores_per_day": 3, "max_job_applies_per_day": 1}
    monkeypatch.setattr(applicant_router, "get_applicant_plan_features", features)
    monkeypatch.setattr(applicant_router, "score_cv", lambda cv, job: {"total_score": 42.0})


def _scored(db, uid, *moments):
    run(db.audit_logs.insert_many([{"actor_id": uid, "action": "applicant_self_score",
                                    "created_at": m.astimezone(timezone.utc)} for m in moments]))


def _quota(client, headers):
    r = client.get("/api/v1/apply/self-score/quota", headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


@pytest.mark.parametrize("moment, start", [
    (LATE, datetime(2027, 1, 4, 17, tzinfo=timezone.utc)),
    (AFTER_MIDNIGHT, datetime(2027, 1, 5, 17, tzinfo=timezone.utc)),
    (datetime(2027, 1, 6, 6, 59, tzinfo=VN_TZ), datetime(2027, 1, 5, 17, tzinfo=timezone.utc)),
])
def test_the_day_starts_at_midnight_in_vietnam(moment, start):
    assert vn_day_start(moment) == vn_day_start(moment.astimezone(timezone.utc)) == start


def test_self_scores_come_back_after_midnight(client, db, make_user, plan, clock):
    uid, headers = make_user("applicant")
    # 06:00 is still "yesterday" in UTC: it was not counted at 23:30
    _scored(db, uid, LATE.replace(hour=6), LATE - timedelta(hours=1), LATE - timedelta(minutes=5))

    clock(LATE)
    assert _quota(client, headers) == {"limit": 3, "used": 3, "remaining": 0}
    clock(AFTER_MIDNIGHT)
    assert _quota(client, headers) == {"limit": 3, "used": 0, "remaining": 3}


def test_one_score_takes_one_turn(client, db, make_user, plan):
    uid, headers = make_user("applicant")
    job, cv = ObjectId(), ObjectId()
    run(db.jobs.insert_one({"_id": job, "status": "open", "title": "Backend", "deleted_at": None}))
    run(db.cvs.insert_one({"_id": cv, "owner_user_id": uid, "raw_text": "Python", "candidate_info": {}, "deleted_at": None}))
    body = {"job_id": str(job), "cv_document_id": str(cv)}

    assert _quota(client, headers)["remaining"] == 3
    r = client.post("/api/v1/apply/self-score", json=body, headers=headers)
    assert r.json()["quota"] == _quota(client, headers) == {"limit": 3, "used": 1, "remaining": 2}


@pytest.mark.parametrize("moment, code", [(LATE, 403), (AFTER_MIDNIGHT, 404)])
def test_applications_come_back_after_midnight(client, db, make_user, plan, clock, moment, code):
    """404: past the limit, the job of this test does not exist."""
    uid, headers = make_user("applicant")
    run(db.applications.insert_one({"applicant_user_id": uid, "job_id": "x", "deleted_at": None,
                                    "applied_at": LATE.replace(hour=6).astimezone(timezone.utc)}))
    clock(moment)
    r = client.post(f"/api/v1/apply/jobs/{ObjectId()}", json={}, headers=headers)
    assert r.status_code == code, r.text


def test_quota_is_for_applicants_only(client, make_user):
    _, headers = make_user("hr_owner", company_id=str(ObjectId()))
    assert client.get("/api/v1/apply/self-score/quota", headers=headers).status_code == 403
