"""P3 Group 2: cron jobs outside the web process, several Uvicorn workers.

Before: the lifespan of the web app always registered the four cron jobs, so every worker and
every instance ran each job again; and an administrator's change of the system settings or of
the skill dictionary reloaded the in-memory copy of one worker only.
"""
from datetime import datetime, timezone
from pathlib import Path

import pytest

from tests.conftest import run

ROOT = Path(__file__).resolve().parents[1]


# ------------------------------------------------------------ the web process

@pytest.fixture
def lifespan_stubs(db, monkeypatch):
    """Run the real lifespan without Atlas: start-up steps that need the network are stubbed."""
    import importlib
    from apscheduler.schedulers.asyncio import AsyncIOScheduler
    from app import main

    async def nothing(*_a, **_k):
        return None

    for name in ("connect_to_mongo", "close_mongo_connection", "refresh_system_settings", "initialize_skill_map"):
        monkeypatch.setattr(main, name, nothing)
    try:
        monkeypatch.setattr(importlib.import_module("app.services.config_sync"), "watch_config_versions", nothing)
    except ImportError:  # code before the change
        pass
    started = []
    monkeypatch.setattr(AsyncIOScheduler, "start", lambda self, *a, **k: started.append(True))
    monkeypatch.setattr(AsyncIOScheduler, "shutdown", lambda self, *a, **k: None)
    return started


def _start_and_stop_the_app():
    from fastapi.testclient import TestClient
    from app.main import app
    with TestClient(app):
        pass


def test_web_workers_do_not_run_cron_jobs_when_a_scheduler_process_does(lifespan_stubs, monkeypatch):
    monkeypatch.setenv("SCHEDULER_MODE", "off")
    _start_and_stop_the_app()
    assert lifespan_stubs == []


def test_a_single_process_setup_still_runs_the_jobs(lifespan_stubs, monkeypatch):
    monkeypatch.setenv("SCHEDULER_MODE", "")
    _start_and_stop_the_app()
    assert lifespan_stubs == [True]


def test_the_container_starts_a_scheduler_process_and_several_workers():
    start = (ROOT / "scripts" / "start.sh").read_text(encoding="utf-8")
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "scripts/start.sh" in dockerfile
    assert "python -m app.scheduler" in start
    assert "export SCHEDULER_MODE=off" in start
    assert '--workers "$WEB_CONCURRENCY"' in start


# ------------------------------------------------------------ the scheduler

def test_scheduler_registers_the_four_jobs():
    from app import scheduler as cron

    jobs = {j.id: str(j.trigger) for j in cron.build_scheduler().get_jobs()}

    assert set(jobs) == {"auto_expire_jobs", "auto_downgrade_subscriptions",
                         "auto_expire_stale_applications", "cleanup_audit_logs"}
    assert "minute='0'" in jobs["auto_expire_jobs"] and "hour" not in jobs["auto_expire_jobs"]
    assert "day_of_week='sun'" in jobs["cleanup_audit_logs"]


def test_a_job_runs_once_per_tick_even_with_two_schedulers(db):
    from app import scheduler as cron

    calls = []

    async def job():
        calls.append(1)

    first, second = cron.locked("demo", job), cron.locked("demo", job)
    run(first())
    run(second())

    assert calls == [1]


def test_claims_are_per_job_and_per_minute(db):
    from app import scheduler as cron

    t = datetime(2026, 12, 7, 10, 0, 5, tzinfo=timezone.utc)
    assert run(cron.claim_run("a", t)) is True
    assert run(cron.claim_run("a", t.replace(second=50))) is False
    assert run(cron.claim_run("b", t)) is True
    assert run(cron.claim_run("a", t.replace(minute=1))) is True


# ------------------------------------------------------------ configuration of several workers

def test_admin_settings_change_reaches_the_other_workers(client, db, make_user, monkeypatch):
    """Worker A serves the admin request; worker B only sees the shared version counter."""
    from app.services import config_sync, nlp_engine

    run(db.system_settings.insert_one({"setting_type": "global_config", "industry_weights": {},
                                       "action_costs": {"AI_INTERVIEW_GEN": 2}, "payment_config": {}}))
    run(nlp_engine.refresh_system_settings())
    run(config_sync.remember_current_versions())
    seen_by_worker_b = dict(config_sync._seen)
    _, headers = make_user("admin")

    assert client.put("/api/v1/admin/system/settings", json={"action_costs": {"AI_INTERVIEW_GEN": 3}},
                      headers=headers).status_code == 200

    # worker B: its memory still has the old value, the counter tells it to reload
    nlp_engine.GLOBAL_SYSTEM_SETTINGS["action_costs"] = {"AI_INTERVIEW_GEN": 2}
    monkeypatch.setattr(config_sync, "_seen", seen_by_worker_b)
    assert run(config_sync.sync_once()) == [config_sync.SETTINGS]
    assert nlp_engine.GLOBAL_SYSTEM_SETTINGS["action_costs"] == {"AI_INTERVIEW_GEN": 3}
    assert run(config_sync.sync_once()) == []


def test_skill_change_reaches_the_other_workers(db, monkeypatch):
    from app.services import config_sync, nlp_engine

    reloads = []

    async def reload_skills():
        reloads.append(1)

    monkeypatch.setattr(nlp_engine, "initialize_skill_map", reload_skills)
    monkeypatch.setattr(config_sync, "_seen", {})
    run(config_sync.remember_current_versions())
    other_worker = dict(config_sync._seen)

    run(config_sync.bump(config_sync.SKILLS))  # what AdminService does after create/update/delete
    monkeypatch.setattr(config_sync, "_seen", other_worker)

    assert run(config_sync.sync_once()) == [config_sync.SKILLS]
    assert reloads == [1]


def test_admin_skill_endpoints_bump_the_version():
    src = (ROOT / "app" / "services" / "domain" / "admin_service.py").read_text(encoding="utf-8")
    assert src.count("await initialize_skill_map()\n") == src.count("config_sync.bump(config_sync.SKILLS)") == 3
