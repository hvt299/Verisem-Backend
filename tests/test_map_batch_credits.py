"""P3 / COR-12: POST /cv/map-batch took the credits before it checked the job. A wrong job id,
another company's job, an expired job or an unassigned HR Member got an error and lost the
credits. Validation now happens first, a CV listed twice is charged once, and every CV
that is not mapped is refunded."""
from datetime import datetime, timedelta, timezone

import pytest
from bson import ObjectId

from tests.conftest import run

UNIT = 3


@pytest.fixture
def batch(client, db, make_user, monkeypatch):
    from app.routers import cv_router
    from app.services import nlp_engine
    from app.services.ai_scoring_service import AIScoringService

    calls = {"charged": [], "refunded": []}

    async def charge(current_user, action_type, cost):
        calls["charged"].append(cost)
        return [{"grant_id": "g", "amount": cost}]

    async def refund(current_user, parts, action_type, amount=None):
        calls["refunded"].append(amount)

    monkeypatch.setattr(cv_router, "charge_company_credits", charge)
    monkeypatch.setattr(cv_router, "refund_company_credits", refund)
    monkeypatch.setitem(nlp_engine.GLOBAL_SYSTEM_SETTINGS, "action_costs", {"HR_MAP_BATCH_CV_AI_SCORE": UNIT})
    monkeypatch.setattr(AIScoringService, "prepare_and_score_cv", staticmethod(lambda cv, jd, text: ({"total_score": 70.0}, [])))

    company = str(ObjectId())
    _, owner_h = make_user("hr_owner", company_id=company)
    member_id, member_h = make_user("hr_member", company_id=company)
    job_id = ObjectId()
    run(db.jobs.insert_one({"_id": job_id, "company_id": company, "status": "open", "assigned_hr_ids": [],
                            "jd_search_text": "python", "deleted_at": None}))
    cvs = [ObjectId(), ObjectId()]
    for cv in cvs:
        run(db.cvs.insert_one({"_id": cv, "company_id": company, "raw_text": "Python", "candidate_info": {},
                               "deleted_at": None}))
    calls.update(company=company, owner_h=owner_h, member_h=member_h, job_id=str(job_id), cvs=[str(c) for c in cvs])

    def post(job=None, cv_ids=None, headers=None):
        return client.post("/api/v1/cv/map-batch", headers=headers or owner_h,
                           json={"job_id": job or calls["job_id"], "cv_ids": cv_ids or calls["cvs"]})

    calls["post"] = post
    return calls


def test_all_cvs_mapped_are_charged_once(batch, db):
    r = batch["post"]()

    assert r.status_code == 200 and r.json()["successful_maps"] == 2
    assert batch["charged"] == [2 * UNIT] and batch["refunded"] == []


def test_a_cv_listed_twice_is_charged_once(batch):
    cv = batch["cvs"][0]

    r = batch["post"](cv_ids=[cv, cv])

    assert r.json()["successful_maps"] == 1
    assert batch["charged"] == [UNIT] and batch["refunded"] == []


@pytest.mark.parametrize("job, code", [("not-an-id", 400), (str(ObjectId()), 404)])
def test_unknown_job_is_not_charged(batch, job, code):
    assert batch["post"](job=job).status_code == code
    assert batch["charged"] == []


def test_another_companys_job_is_not_charged(batch, db):
    other = ObjectId()
    run(db.jobs.insert_one({"_id": other, "company_id": str(ObjectId()), "status": "open", "deleted_at": None}))

    assert batch["post"](job=str(other)).status_code == 404
    assert batch["charged"] == []


def test_expired_job_is_not_charged(batch, db):
    run(db.jobs.update_one({"_id": ObjectId(batch["job_id"])},
                           {"$set": {"deadline": datetime.now(timezone.utc) - timedelta(days=1)}}))

    assert batch["post"]().status_code == 400
    assert batch["charged"] == []


def test_unassigned_member_is_refused_before_charging(batch):
    assert batch["post"](headers=batch["member_h"]).status_code == 403
    assert batch["charged"] == []


def test_cvs_that_fail_are_refunded(batch):
    r = batch["post"](cv_ids=[batch["cvs"][0], str(ObjectId())])

    assert r.json()["successful_maps"] == 1
    assert batch["charged"] == [2 * UNIT] and batch["refunded"] == [UNIT]
