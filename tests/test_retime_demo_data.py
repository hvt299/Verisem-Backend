"""scripts/retime_demo_data.py (31/12): the dates of the demo data move close to the defence, every
status keeps matching its dates, nothing lies in the future, no plan e-mail can be triggered, and a
second run only moves the applications of the demo jobs."""
from datetime import date, datetime, timedelta, timezone

import pytest
from bson import ObjectId

from tests.conftest import run

VN = timezone(timedelta(hours=7))
DAY = timedelta(days=1)
NOW = datetime(2026, 12, 31, 9, 0, tzinfo=VN)
FPT = ObjectId("6ad7c1d7d2623ce816f48935")
MONTHLY, FREE, YEARLY = ObjectId(), ObjectId(), ObjectId()


def at(day, month, hour=10, year=2026):
    return datetime(year, month, day, hour, tzinfo=VN)


def _job(company, status, deadline, created=at(20, 9), **more):
    return {"_id": ObjectId(), "company_id": str(company), "status": status, "deadline": deadline, "created_at": created, "updated_at": at(21, 10), **more}


@pytest.fixture
def data(db):
    d = {"demo_job": _job(FPT, "open", at(31, 1, 23, 2027), at(21, 10)) | {"updated_at": at(2, 12)}, "last_wave": _job(MONTHLY, "expired", at(20, 12)),
         "old_free": _job(MONTHLY, "expired", at(10, 11)), "old_yearly": _job(YEARLY, "expired", at(10, 11)),
         "closed": _job(FREE, "closed", at(1, 10))}
    run(db.jobs.insert_many(d.values()))
    run(db.companies.insert_many([{"_id": c, "name": "C", "created_at": at(22, 8), "updated_at": at(21, 10), "current_period_end": at(15, 11)}
                                  for c in (FPT, MONTHLY, FREE, YEARLY)]))
    sub = {"owner_type": "company", "status": "active", "created_at": at(22, 10)}
    run(db.subscriptions.insert_many([
        {**sub, "_id": "monthly", "owner_id": str(MONTHLY), "plan_code": "hr_growth_monthly", "period_start": at(16, 10), "period_end": at(15, 11)},
        {**sub, "_id": "yearly", "owner_id": str(YEARLY), "plan_code": "hr_enterprise_yearly", "period_start": at(21, 9), "period_end": at(21, 9, year=2027)},
        {**sub, "_id": "fpt", "owner_id": str(FPT), "plan_code": "hr_enterprise_yearly", "period_start": at(21, 9), "period_end": at(21, 9, year=2027)},
        {**sub, "_id": "person", "owner_type": "applicant", "owner_id": "p1", "status": "expired", "period_start": at(6, 10), "period_end": at(5, 11)}]))
    # FPT used the app in December: its credit history must keep its order.
    run(db.quota_transactions.insert_many([{"_id": i, "owner_type": "company", "owner_id": str(FPT), "created_at": t}
                                           for i, t in enumerate((at(20, 10), at(22, 10), at(2, 12), at(30, 12, 18)))]))
    run(db.orders.insert_one({"_id": "o", "owner_type": "company", "owner_id": str(MONTHLY), "created_at": at(16, 10), "paid_at": at(16, 10), "expires_at": at(16, 10, 11)}))
    apps = {}
    for name, status, person in (("hired", "hired", "p1"), ("offered", "offered", "p2"), ("going_on", "interview", "p3"),
                                 ("waiting", "interview", "p4"), ("new", "new", "p5"), ("01__cheat_white", "new", None)):
        cv = run(db.cvs.insert_one({"created_at": at(23, 11, 9)})).inserted_id
        apps[name] = run(db.applications.insert_one({
            "job_id": str(d["demo_job"]["_id"]), "company_id": str(FPT), "applicant_user_id": person, "status": status, "cv_id": str(cv),
            "cv_snapshot": {"display_name": name}, "applied_at": at(23, 11), "updated_at": at(21, 10),
            **({"offer_detail": {"start_date": at(5, 11), "currency": "VND"}} if status in ("hired", "offered") else {})})).inserted_id
    run(db.company_reviews.insert_many([{"company_id": str(FPT), "applicant_user_id": p, "created_at": t, "updated_at": t}
                                        for p, t in (("p1", at(3, 12)), ("p3", at(30, 11)))]))
    run(db.notifications.insert_many([
        {"_id": "sent", "action_type": "new_cv_received", "entity_ref": {"type": "application", "id": str(apps["new"])}, "created_at": at(23, 11)},
        # about an application the applicant has made again since
        {"_id": "old", "action_type": "application_updated", "entity_ref": {"type": "application", "id": str(ObjectId())}, "recipient_user_id": "p4", "created_at": at(3, 11)}]))
    return {**d, "apps": apps}


def _retime(db, anchor=date(2026, 12, 31), now=NOW, apply=True):
    from scripts.retime_demo_data import retime
    return run(retime(db, anchor, apply=apply, now=now))


def _all(db, name):
    return {d["_id"]: d for d in run(db[name].find({}).to_list(None))}


def test_dry_run_writes_nothing(db, data):
    before = {n: _all(db, n) for n in ("jobs", "applications", "subscriptions", "users")}
    report = _retime(db, apply=False)
    assert report["changed"]["jobs"] == 5 and report["problems"] == []
    assert {n: _all(db, n) for n in before} == before and run(db.data_migrations.count_documents({})) == 0


def test_jobs_open_again_within_the_plan_limit(db, data):
    _retime(db)
    jobs = _all(db, "jobs")
    job = lambda name: jobs[data[name]["_id"]]  # noqa: E731
    for name in ("last_wave", "old_yearly"):
        assert job(name)["status"] == "open" and at(12, 1, 0, 2027) <= job(name)["deadline"] <= at(21, 2, 0, 2027)
        assert at(20, 10, 0) < job(name)["created_at"] < job("demo_job")["created_at"]  # the demo jobs stay first
    # MONTHLY falls back to one open job when its plan ends: this one stays expired, in December.
    assert job("old_free")["status"] == "expired" and at(1, 12) < job("old_free")["deadline"] < NOW
    assert job("closed")["status"] == "closed" and job("closed")["deadline"] == at(1, 10) + 42 * DAY
    assert job("demo_job")["deadline"] == at(31, 1, 23, 2027) and job("demo_job")["created_at"] == at(1, 12)
    assert all(j["created_at"] < j["deadline"] for j in jobs.values())


def test_plans_and_orders(db, data):
    _retime(db)
    subs, tx = _all(db, "subscriptions"), _all(db, "quota_transactions")
    assert subs["monthly"]["period_end"] == at(17, 1, year=2027)
    # The scheduler treats it as reminded: no e-mail to the Owner in the defence week.
    from app.services.plan_reminders import remind_plan_expiry
    assert subs["monthly"]["expiry_reminder"]["period_end"] == subs["monthly"]["period_end"]
    assert all(run(remind_plan_expiry(NOW + n * DAY)) == 0 for n in range(0, 21))
    assert subs["person"]["status"] == "expired" and subs["person"]["period_end"] == at(3, 12)
    assert _all(db, "orders")["o"]["paid_at"] == at(18, 12)
    assert [tx[i]["created_at"] for i in range(4)] == [at(17, 11), at(19, 11), at(2, 12), at(30, 12, 18)]


def test_applications_follow_the_story_of_each_candidate(db, data):
    _retime(db)
    apps, cvs, reviews = _all(db, "applications"), _all(db, "cvs"), run(db.company_reviews.find({}).to_list(None))
    app = lambda name: apps[data["apps"][name]]  # noqa: E731
    assert at(7, 12) < app("hired")["applied_at"] < app("going_on")["applied_at"] < app("waiting")["applied_at"] < app("new")["applied_at"] < NOW
    for a in apps.values():
        assert at(1, 12) < a["applied_at"] <= a["updated_at"] < NOW
        assert cvs[ObjectId(a["cv_id"])]["created_at"] < a["applied_at"]
    assert app("hired")["offer_detail"] == {"start_date": at(11, 1, year=2027), "currency": "VND"}
    for r in reviews:
        sent = next(a for a in apps.values() if a["applicant_user_id"] == r["applicant_user_id"])["applied_at"]
        assert sent + 7 * DAY < r["created_at"] < NOW
    notes = _all(db, "notifications")
    assert notes["sent"]["created_at"] == app("new")["applied_at"] and notes["old"]["created_at"] == app("waiting")["updated_at"]


def test_second_run_moves_only_the_demo_part(db, data):
    _retime(db)
    first = {n: _all(db, n) for n in ("jobs", "subscriptions", "orders", "users", "companies", "quota_transactions", "applications", "company_reviews")}
    assert not _retime(db)["changed"]
    later = _retime(db, date(2027, 1, 8), datetime(2027, 1, 8, 20, tzinfo=VN))
    assert later["problems"] == [] and not later["history"]
    after = {n: _all(db, n) for n in first}
    changed = {n for n in first if after[n] != first[n]}
    assert changed == {"applications", "company_reviews"}
    for _id, a in after["applications"].items():
        assert a["applied_at"] - first["applications"][_id]["applied_at"] == 7 * DAY


def test_refuses_dates_that_break_the_rules(db, data):
    run(db.jobs.insert_one(_job(FREE, "expired", at(9, 12), at(1, 12))))  # + 28 days: still ahead, yet expired
    with pytest.raises(SystemExit):
        _retime(db)
    assert run(db.data_migrations.count_documents({})) == 0
