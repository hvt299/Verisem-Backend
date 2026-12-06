"""P3 3.5, small tasks: plan features that were shown in the price table but not enforced.

- can_customize_ai_weights: the job form locked the sliders in the web app only; the backend
  stored any score_weights, and the web app always sent 40/30/20/10, so jobs of plans without
  the feature ignored the industry weights configured by the Admin.
- max_cv_parses_per_month: never checked (HR could upload any number of CVs).
"""
from datetime import datetime, timedelta, timezone

import pytest
from bson import ObjectId

from tests.conftest import run

JOB = {"title": "Backend", "required_skills": [{"name": "Python"}], "description": "<p>d</p>",
       "requirements": "<p>r</p>", "industry": "it"}
CUSTOM = {"skills_weight": 0.6, "nlp_weight": 0.2, "experience_weight": 0.1, "education_weight": 0.1}


@pytest.fixture
def company(client, db, make_user, monkeypatch):
    from app.routers import job_router
    import app.middleware.subscription as subscription

    plan = {"max_active_jobs": 10, "max_job_edits": 10, "can_customize_ai_weights": False, "max_cv_parses_per_month": 2}

    async def features(company_id):
        return dict(plan)

    async def embedding(text):
        return [0.0] * 8

    monkeypatch.setattr(job_router, "get_company_plan_features", features)
    monkeypatch.setattr(subscription, "get_company_plan_features", features)
    monkeypatch.setattr(job_router, "get_embedding", embedding)

    cid = ObjectId()
    run(db.companies.insert_one({"_id": cid, "name": "Acme", "status": "verified", "industries": ["it"], "deleted_at": None}))
    owner_id, owner_h = make_user("hr_owner", company_id=str(cid))
    return {"id": str(cid), "owner_id": owner_id, "h": owner_h, "plan": plan}


def _create(client, company, **extra):
    r = client.post("/api/v1/jobs/", json={**JOB, "company_id": company["id"], **extra}, headers=company["h"])
    assert r.status_code == 200, r.text
    return r.json()["job_id"]


def test_custom_weights_need_the_plan_feature(company, client, db):
    job_id = _create(client, company, score_weights=CUSTOM)
    assert run(db.jobs.find_one({"_id": ObjectId(job_id)}))["score_weights"] is None  # industry weights

    company["plan"]["can_customize_ai_weights"] = True
    job_id = _create(client, company, score_weights=CUSTOM)
    assert run(db.jobs.find_one({"_id": ObjectId(job_id)}))["score_weights"] == CUSTOM


def test_edit_without_the_feature_keeps_the_weights(company, client, db):
    company["plan"]["can_customize_ai_weights"] = True
    job_id = _create(client, company, score_weights=CUSTOM)
    company["plan"]["can_customize_ai_weights"] = False  # plan downgraded

    other = {"skills_weight": 0.4, "nlp_weight": 0.3, "experience_weight": 0.2, "education_weight": 0.1}
    r = client.put(f"/api/v1/jobs/{job_id}", json={**JOB, "company_id": company["id"], "score_weights": other}, headers=company["h"])
    assert r.status_code == 200, r.text
    assert run(db.jobs.find_one({"_id": ObjectId(job_id)}))["score_weights"] == CUSTOM


def _upload(client, company):
    return client.post("/api/v1/cv/upload", files={"file": ("cv.pdf", b"%PDF-1.4 x", "application/pdf")},
                       headers=company["h"])


def test_monthly_cv_parse_limit(company, client, db, monkeypatch):
    from app.services.ai_scoring_service import AIScoringService

    async def broken(*a, **k):
        raise RuntimeError("parser not available in tests")
    monkeypatch.setattr(AIScoringService, "process_uploaded_cv", broken)

    now = datetime.now(timezone.utc)
    run(db.cvs.insert_one({"company_id": company["id"], "uploaded_by_user_id": company["owner_id"],
                           "created_at": now, "deleted_at": None}))
    run(db.cvs.insert_one({"company_id": company["id"], "uploaded_by_user_id": company["owner_id"],
                           "created_at": now - timedelta(days=40), "deleted_at": None}))  # last month
    assert _upload(client, company).status_code != 403  # 1 of 2 used: reaches the parser

    run(db.cvs.insert_one({"company_id": company["id"], "uploaded_by_user_id": company["owner_id"],
                           "created_at": now, "deleted_at": now}))  # deleted still counts
    r = _upload(client, company)
    assert r.status_code == 403, r.text
    assert "2 lượt" in r.json()["detail"]


def test_only_real_changes_use_an_edit_and_a_rescoring(company, client, db, monkeypatch):
    """max_job_edits: an unchanged save counted as an edit and re-scored every candidate."""
    from app.routers import job_router

    queued = []

    async def enqueue(job_id, background_tasks):
        queued.append(job_id)
        return "background"
    monkeypatch.setattr(job_router, "enqueue_rescore", enqueue)
    company["plan"]["max_rescores_per_job"] = 5
    job_id = _create(client, company)
    body = {**JOB, "company_id": company["id"]}

    def put(**extra):
        r = client.put(f"/api/v1/jobs/{job_id}", json={**body, **extra}, headers=company["h"])
        assert r.status_code == 200, r.text
        return run(db.jobs.find_one({"_id": ObjectId(job_id)}))

    assert put().get("edit_count", 0) == 0 and queued == []  # nothing changed

    dept = client.post("/api/v1/companies/departments", json={"name": "Platform"}, headers=company["h"]).json()["id"]
    job = put(department_id=dept)
    assert job["department_id"] == dept and job.get("edit_count", 0) == 0 and queued == []

    job = put(department_id=dept, title="Backend Senior")
    assert job["edit_count"] == 1 and queued == [job_id]


def test_hot_flag_on_edit_follows_the_plan(company, client, db, monkeypatch):
    """Decided 06/12: a plan with can_set_hot_job may turn "hot" on/off when editing (it was
    admin-only since 3a4b2ff, while the form showed the switch). It uses no edit and no re-score."""
    from app.routers import job_router

    queued = []

    async def enqueue(job_id, background_tasks):
        queued.append(job_id)
        return "background"
    monkeypatch.setattr(job_router, "enqueue_rescore", enqueue)
    job_id = _create(client, company)
    body = {**JOB, "company_id": company["id"], "is_hot": True}

    client.put(f"/api/v1/jobs/{job_id}", json=body, headers=company["h"])
    assert not run(db.jobs.find_one({"_id": ObjectId(job_id)})).get("is_hot")  # plan without the feature

    company["plan"]["can_set_hot_job"] = True
    r = client.put(f"/api/v1/jobs/{job_id}", json=body, headers=company["h"])
    assert r.status_code == 200, r.text
    job = run(db.jobs.find_one({"_id": ObjectId(job_id)}))
    assert job["is_hot"] is True and job.get("edit_count", 0) == 0 and queued == []
