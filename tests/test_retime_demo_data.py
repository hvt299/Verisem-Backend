"""P3 (requested 07/12): scripts/retime_demo_data.py moves the demo data so that its "present"
(07/12/2026) becomes the defence week (04/01/2027): one shift for everything, so every status
keeps matching its dates; real records made after the reference are left alone; the open
jobs' deadlines are spread over the weeks after the anchor; a second run does nothing."""
from datetime import datetime, timedelta, timezone

from bson import ObjectId

from tests.conftest import run

VN = timezone(timedelta(hours=7))
DAY = timedelta(days=1)


def test_one_shift_keeps_order_and_states(db):
    from scripts.retime_demo_data import DEFAULT_ANCHOR, REFERENCE, retime

    shift = DEFAULT_ANCHOR - REFERENCE
    assert shift == timedelta(days=28)
    before = REFERENCE - 3 * DAY
    job_with_apps, open_job, expired_job = ObjectId(), ObjectId(), ObjectId()
    run(db.jobs.insert_many([
        {"_id": job_with_apps, "status": "open", "created_at": before - 60 * DAY, "deadline": REFERENCE + 50 * DAY},
        {"_id": open_job, "status": "open", "created_at": before - 60 * DAY, "deadline": REFERENCE + 13 * DAY},
        {"_id": expired_job, "status": "expired", "created_at": before - 90 * DAY, "deadline": REFERENCE - 20 * DAY},
    ]))
    run(db.applications.insert_one({"job_id": str(job_with_apps), "deleted_at": None, "applied_at": before,
                                    "status_history": [{"to_status": "reviewing", "changed_at": before + DAY}]}))
    # made by real use after the reference: not moved; its due date is not moved either
    later = run(db.applications.insert_one({"job_id": str(job_with_apps), "deleted_at": None, "applied_at": REFERENCE + 5 * DAY})).inserted_id
    # an older document touched after the reference: the later value stays
    run(db.subscriptions.insert_one({"_id": "s", "created_at": before, "updated_at": REFERENCE + 2 * DAY,
                                     "period_end": REFERENCE + 300 * DAY}))
    run(db.administrative_units.insert_one({"_id": "u", "valid_from": datetime(2025, 7, 1, tzinfo=timezone.utc)}))

    report = run(retime(db, apply=True))
    assert report["delta_days"] == 28

    app = run(db.applications.find_one({"job_id": str(job_with_apps), "applied_at": {"$lt": REFERENCE + 30 * DAY}}))
    assert app["applied_at"] == before + shift and app["status_history"][0]["changed_at"] == before + DAY + shift
    assert run(db.applications.find_one({"_id": later}))["applied_at"] == REFERENCE + 5 * DAY
    sub = run(db.subscriptions.find_one({"_id": "s"}))
    assert (sub["created_at"], sub["updated_at"], sub["period_end"]) == (before + shift, REFERENCE + 2 * DAY, REFERENCE + 300 * DAY + shift)
    assert run(db.administrative_units.find_one({"_id": "u"}))["valid_from"] == datetime(2025, 7, 1, tzinfo=timezone.utc)

    jobs = {j["_id"]: j for j in run(db.jobs.find({}).to_list(None))}
    assert jobs[job_with_apps]["deadline"] == REFERENCE + 50 * DAY + shift          # kept (moved only)
    assert jobs[expired_job]["deadline"] == REFERENCE - 20 * DAY + shift < DEFAULT_ANCHOR  # still expired on the anchor
    assert DEFAULT_ANCHOR < jobs[open_job]["deadline"] <= DEFAULT_ANCHOR + 46 * DAY   # spread after the anchor

    snapshot = run(db.jobs.find({}).to_list(None))
    again = run(retime(db, apply=True))
    assert again["delta_days"] == 0 and run(db.jobs.find({}).to_list(None)) == snapshot


def test_deadlines_are_spread_with_some_in_the_defence_week():
    from scripts.retime_demo_data import spread_offset_days
    offsets = [spread_offset_days("x", i, 100) for i in range(100)]
    assert min(offsets) >= 1 and max(offsets) <= 45
    assert 10 <= sum(1 for o in offsets if o < 7) <= 20
