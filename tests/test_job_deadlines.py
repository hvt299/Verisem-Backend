"""P3-1d: job deadlines are BSON dates, and the API sends them with their UTC offset.

Before: the seeded jobs stored `deadline` as an ISO string while the app writes a date. Mongo
never compares a string with a date, so the hourly auto_expire_jobs job skipped every seeded job
(72 open jobs on the demo database were past their deadline). And the Motor client returned
dates without a timezone, so the API sent "2027-01-31T16:59:59" and browsers read it as local time
(7 hours off in Vietnam).
"""
import importlib.util
from datetime import datetime, timedelta, timezone
from pathlib import Path

from bson import ObjectId

from tests.conftest import run


def _load_script():
    path = Path(__file__).resolve().parents[1] / "scripts" / "migrate_job_deadlines.py"
    spec = importlib.util.spec_from_file_location("migrate_job_deadlines", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _seed(db, deadline, status="open"):
    jid = ObjectId()
    run(db.jobs.insert_one({"_id": jid, "title": "J", "status": status, "deadline": deadline, "deleted_at": None}))
    return jid


def test_migration_converts_string_deadlines_and_is_safe_to_rerun(db):
    migrate = _load_script().migrate_job_deadlines
    now = datetime.now(timezone.utc).replace(microsecond=0)
    past = _seed(db, (now - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%S.%f+00:00"))  # seed format
    future = _seed(db, (now + timedelta(days=5)).strftime("%Y-%m-%dT%H:%M:%SZ"))
    naive = _seed(db, "2027-01-31T16:59:59", status="closed")
    already = _seed(db, now + timedelta(days=1))
    empty = _seed(db, None)
    bad = _seed(db, "next month")

    dry = run(migrate(db))
    assert (dry["string_deadlines"], dry["open_past_deadline"], dry["converted"]) == (4, 1, 0)
    assert run(db.jobs.count_documents({"deadline": {"$type": "string"}})) == 4  # dry run wrote nothing

    report = run(migrate(db, apply=True))
    assert report["converted"] == 3
    assert [u["deadline"] for u in report["unparsable"]] == ["next month"]

    def deadline(jid):
        return run(db.jobs.find_one({"_id": jid}))["deadline"]

    assert deadline(past) == now - timedelta(days=2)
    assert deadline(future) == now + timedelta(days=5)
    assert deadline(naive) == datetime(2027, 1, 31, 16, 59, 59, tzinfo=timezone.utc)  # no offset: UTC
    assert deadline(already) == now + timedelta(days=1)
    assert deadline(empty) is None
    assert deadline(bad) == "next month"

    again = run(migrate(db, apply=True))
    assert (again["string_deadlines"], again["converted"]) == (1, 0)


def test_expiry_job_closes_migrated_seed_jobs(db):
    from app.scheduler import auto_expire_jobs

    now = datetime.now(timezone.utc)
    seeded_past = _seed(db, (now - timedelta(days=1)).isoformat())
    seeded_future = _seed(db, (now + timedelta(days=1)).isoformat())
    app_past = _seed(db, now - timedelta(hours=1))
    closed_past = _seed(db, now - timedelta(days=1), status="closed")

    run(_load_script().migrate_job_deadlines(db, apply=True))
    run(auto_expire_jobs())

    status = {jid: run(db.jobs.find_one({"_id": jid}))["status"]
              for jid in (seeded_past, seeded_future, app_past, closed_past)}
    assert status == {seeded_past: "expired", seeded_future: "open", app_past: "expired", closed_past: "closed"}


def test_mongo_client_reads_dates_as_utc(monkeypatch):
    """The real client must be tz_aware; the test client (conftest) is set up the same way."""
    from app.database import config

    seen = {}

    class FakeClient:
        def __init__(self, *args, **kwargs):
            seen.update(kwargs)

        def get_default_database(self, name):
            raise RuntimeError("stop after the client is built")

    old_client, old_db = config.db_instance.client, config.db_instance.db
    monkeypatch.setattr(config, "AsyncIOMotorClient", FakeClient)
    try:
        run(config.connect_to_mongo())
    finally:
        config.db_instance.client, config.db_instance.db = old_client, old_db

    assert seen.get("tz_aware") is True


def test_public_list_sends_deadline_with_utc_offset(client, db):
    cid = ObjectId()
    run(db.companies.insert_one({"_id": cid, "name": "Co", "status": "verified", "deleted_at": None}))
    run(db.jobs.insert_one({"title": "J", "company_id": str(cid), "status": "open", "deleted_at": None,
                            "created_at": datetime(2026, 12, 1, tzinfo=timezone.utc),
                            "deadline": datetime(2027, 1, 31, 16, 59, 59, tzinfo=timezone.utc)}))

    item = client.get("/api/v1/jobs/public/list").json()["items"][0]
    assert datetime.fromisoformat(item["deadline"]) == datetime(2027, 1, 31, 16, 59, 59, tzinfo=timezone.utc)
    assert item["deadline"].endswith("+00:00")
