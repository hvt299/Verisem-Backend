"""P3 Group 2: Docker Compose for the backend, its database and its cache, plus the script that
loads a backup into the local database. Docker itself is not run here; the file is checked for
the properties the deployment relies on, and the restore script runs against mongomock.
"""
import json
from pathlib import Path

import pytest
import yaml
from bson import ObjectId

from tests.conftest import run

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def compose():
    return yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))


def test_compose_has_api_scheduler_database_and_cache(compose):
    assert {"api", "scheduler", "mongo", "redis"} <= set(compose["services"])


def test_api_and_scheduler_use_the_local_database_not_atlas(compose):
    for name in ("api", "scheduler"):
        env = compose["services"][name]["environment"]
        assert env["MONGO_URL"].startswith("mongodb://mongo:")
        assert env["REDIS_URL"].startswith("redis://redis:")


def test_cron_jobs_run_only_in_the_scheduler_service(compose):
    api, scheduler = compose["services"]["api"], compose["services"]["scheduler"]
    assert api["environment"]["RUN_SCHEDULER"] == "false"
    assert scheduler["command"] == ["python", "-m", "app.scheduler"]


def test_backend_waits_for_healthy_dependencies(compose):
    for name in ("api", "scheduler"):
        deps = compose["services"][name]["depends_on"]
        assert deps["mongo"]["condition"] == deps["redis"]["condition"] == "service_healthy"
    assert "healthcheck" in compose["services"]["mongo"] and "healthcheck" in compose["services"]["redis"]


# ------------------------------------------------------------ restore_backup.py

def _backup(tmp_path):
    folder = tmp_path / "backup_pre_reset_20990101_000000"
    folder.mkdir()
    job_id = "6750a1b2c3d4e5f6a7b8c9d0"
    (folder / "jobs.json").write_text(json.dumps([{
        "_id": job_id, "company_id": "6750a1b2c3d4e5f6a7b8c9d1", "status": "open",
        "deadline": "2027-01-31 16:59:59+00:00", "created_at": "2026-11-01 08:00:00.123000",
        "history": [{"at": "2026-11-02 09:00:00+00:00", "note": "2026-11-02 is not a datetime"}],
    }]), encoding="utf-8")
    (folder / "manifest.json").write_text("{}", encoding="utf-8")
    return folder, job_id


def test_database_is_a_replica_set_so_transactions_work(compose):
    """Found on 10/12: credit spending (self-score, AI Mentor, talent discovery) and the payment
    webhook run in transactions, which a standalone mongod refuses."""
    mongo = compose["services"]["mongo"]
    assert "--replSet" in mongo["command"]
    assert "rs.initiate" in " ".join(mongo["healthcheck"]["test"])
    assert "isWritablePrimary" in " ".join(mongo["healthcheck"]["test"])


def test_restore_rebuilds_object_ids_and_datetimes(tmp_path):
    from mongomock_motor import AsyncMongoMockClient
    from scripts import restore_backup

    folder, job_id = _backup(tmp_path)
    db = AsyncMongoMockClient(tz_aware=True)["local_test"]

    counts = run(restore_backup.restore(db, folder))

    assert counts == {"jobs": 1}
    job = run(db.jobs.find_one({"_id": ObjectId(job_id)}))
    assert job["company_id"] == "6750a1b2c3d4e5f6a7b8c9d1"  # references stay strings, as in the app
    assert job["deadline"].year == 2027 and job["deadline"].tzinfo is not None
    assert job["created_at"].microsecond == 123000
    assert job["history"][0]["note"] == "2026-11-02 is not a datetime"
    assert job["history"][0]["at"].day == 2


def test_restore_refuses_a_non_empty_database_without_force(tmp_path):
    from mongomock_motor import AsyncMongoMockClient
    from scripts import restore_backup

    folder, _ = _backup(tmp_path)
    db = AsyncMongoMockClient(tz_aware=True)["local_test"]
    run(db.users.insert_one({"email": "x@example.com"}))

    with pytest.raises(SystemExit):
        run(restore_backup.restore(db, folder))
    run(restore_backup.restore(db, folder, force=True))
    assert run(db.jobs.count_documents({})) == 1


@pytest.mark.parametrize("url", ["mongodb+srv://u:p@cluster0.abcde.mongodb.net/verisem",
                                 "mongodb://u:p@shard-00-00.abcde.mongodb.net:27017/verisem"])
def test_restore_never_writes_to_atlas(url):
    from scripts import restore_backup

    with pytest.raises(SystemExit, match="Atlas"):
        run(restore_backup.main(["--mongo-url", url]))


def test_newest_backup_restores_completely():
    from mongomock_motor import AsyncMongoMockClient
    from scripts import restore_backup

    folder = restore_backup.newest_backup()
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    db = AsyncMongoMockClient(tz_aware=True)["local_test"]

    counts = run(restore_backup.restore(db, folder))

    assert counts == {name: info["count"] for name, info in manifest["collections"].items()}
    assert run(restore_backup.create_indexes(db)) == 7
