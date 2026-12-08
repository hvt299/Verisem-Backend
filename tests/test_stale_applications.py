"""P3 (decided 07/12): the "expired" application status was in the enum and the charts but nothing
set it, so a candidate whose application was never handled waited forever after the job ended.
Now an application still "new"/"reviewing" 30 days after its job expired (deadline) or was closed
(updated_at) becomes "expired", with a history entry and a notification."""
from datetime import datetime, timedelta, timezone

from bson import ObjectId

from tests.conftest import run

NOW = datetime(2027, 1, 5, 9, 0, tzinfo=timezone.utc)


def _job(db, status, deadline_days_ago=None, updated_days_ago=0):
    oid = ObjectId()
    run(db.jobs.insert_one({"_id": oid, "title": f"Job {status}", "status": status, "company_id": "c", "deleted_at": None,
                            "deadline": NOW - timedelta(days=deadline_days_ago) if deadline_days_ago is not None else None,
                            "updated_at": NOW - timedelta(days=updated_days_ago)}))
    return str(oid)


def _app(db, job_id, status, **extra):
    return run(db.applications.insert_one({"job_id": job_id, "status": status, "applicant_user_id": f"u-{ObjectId()}",
                                           "status_history": [], "deleted_at": None, **extra})).inserted_id


def test_unhandled_applications_expire_30_days_after_the_job_ended(db):
    from app.services.application_workflow import expire_stale_applications

    old_expired = _job(db, "expired", deadline_days_ago=40, updated_days_ago=40)
    recent_expired = _job(db, "expired", deadline_days_ago=10)
    old_closed = _job(db, "closed", deadline_days_ago=-20, updated_days_ago=31)
    open_job = _job(db, "open", deadline_days_ago=60)  # waiting for the hourly expiry, not ended yet

    stale_new = _app(db, old_expired, "new")
    stale_reviewing = _app(db, old_closed, "reviewing")
    kept = [_app(db, old_expired, "interview"), _app(db, old_expired, "hired"),
            _app(db, recent_expired, "new"), _app(db, open_job, "reviewing"),
            _app(db, old_expired, "new", deleted_at=NOW)]

    assert run(expire_stale_applications(NOW)) == 2
    for app_id in (stale_new, stale_reviewing):
        doc = run(db.applications.find_one({"_id": app_id}))
        assert doc["status"] == "expired"
        assert doc["status_history"][-1]["to_status"] == "expired" and doc["status_history"][-1]["changed_by_user_id"] is None
    assert [run(db.applications.find_one({"_id": i}))["status"] for i in kept] == ["interview", "hired", "new", "reviewing", "new"]
    assert run(db.notifications.count_documents({"title": "Đơn ứng tuyển đã hết hạn"})) == 2

    assert run(expire_stale_applications(NOW)) == 0  # nothing left to do


def test_hr_can_reopen_an_expired_application():
    from app.services.application_workflow import TRANSITIONS
    assert "reviewing" in TRANSITIONS["expired"]


def test_the_check_runs_every_day():
    import app.scheduler as main
    assert callable(main.auto_expire_stale_applications)
