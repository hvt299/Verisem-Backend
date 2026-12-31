"""P3 group 3 (decided 05/12): an HR Member sees only the jobs assigned to them.

Before, a member saw every job, every application and the whole talent pool of the company and
was only stopped when acting (ensure_job_manager). Now what a member may SEE follows the job
assignment as well:
- jobs: list, detail, ranking;
- applications: recent applications;
- company CVs: the ones they uploaded plus the ones placed in their jobs (map / map-batch);
- interviews of an application;
- the "new application" notification goes to the Owner(s) and the HR assigned to the job, not
  to whoever created the job.
The Owner keeps the company-wide view (rights follow the role, not the web app's view mode).
"""
from datetime import datetime, timezone

import pytest
from bson import ObjectId

from tests.conftest import run
from tests.test_owner_member_permissions import pool, credits  # noqa: F401  (fixtures)


def _complete_jobs(db):
    run(db.jobs.update_many({"description": {"$exists": False}}, {"$set": {
        "description": "d", "requirements": "r", "required_skills": [], "created_at": datetime.now(timezone.utc)}}))


def _job_ids(resp):
    assert resp.status_code == 200, resp.text
    return {j["id"] for j in resp.json()}


def test_member_lists_only_assigned_jobs_owner_lists_all(pool, client, db):
    mine = pool["job"](assigned=[pool["member_id"]])
    theirs = pool["job"](assigned=[pool["other_id"]])
    nobody = pool["job"]()
    _complete_jobs(db)

    assert _job_ids(client.get("/api/v1/jobs/", headers=pool["member_h"])) == {mine}
    assert _job_ids(client.get("/api/v1/jobs/", headers=pool["owner_h"])) == {mine, theirs, nobody}


def test_member_cannot_open_an_unassigned_job_or_its_ranking(pool, client, db):
    theirs = pool["job"](assigned=[pool["other_id"]])
    mine = pool["job"](assigned=[pool["member_id"]])
    _complete_jobs(db)

    assert client.get(f"/api/v1/jobs/{theirs}", headers=pool["member_h"]).status_code == 404
    assert client.get(f"/api/v1/jobs/{theirs}/ranking", headers=pool["member_h"]).status_code == 404
    assert client.get(f"/api/v1/jobs/{mine}", headers=pool["member_h"]).status_code == 200
    assert client.get(f"/api/v1/jobs/{mine}/ranking", headers=pool["member_h"]).status_code == 200
    assert client.get(f"/api/v1/jobs/{theirs}/ranking", headers=pool["owner_h"]).status_code == 200


def test_ranking_of_an_assigned_job_lists_its_candidates(pool, client):
    mine = pool["job"](assigned=[pool["member_id"]])
    pool["apply"](pool["cv"](pool["owner_id"]), mine)

    r = client.get(f"/api/v1/jobs/{mine}/ranking", headers=pool["member_h"])

    assert r.json()["total_candidates"] == 1


def test_hr_job_list_carries_the_assignment(pool, client, db):
    mine = pool["job"](assigned=[pool["member_id"]])
    _complete_jobs(db)

    listed = client.get("/api/v1/jobs/", headers=pool["member_h"]).json()
    detail = client.get(f"/api/v1/jobs/{mine}", headers=pool["owner_h"]).json()

    assert listed[0]["assigned_hr_ids"] == [pool["member_id"]]  # was dropped by JobResponse
    assert detail["assigned_hr_ids"] == [pool["member_id"]]


def test_member_recent_applications_only_from_assigned_jobs(pool, client):
    mine = pool["job"](assigned=[pool["member_id"]])
    theirs = pool["job"](assigned=[pool["other_id"]])
    pool["apply"](pool["cv"](pool["owner_id"]), mine)
    pool["apply"](pool["cv"](pool["owner_id"]), theirs)

    member = client.get("/api/v1/cv/applications/recent", headers=pool["member_h"]).json()
    owner = client.get("/api/v1/cv/applications/recent", headers=pool["owner_h"]).json()

    assert [a["job_id"] for a in member] == [mine]
    assert len(owner) == 2


def test_member_without_jobs_sees_no_applications(pool, client):
    pool["apply"](pool["cv"](pool["owner_id"]), pool["job"]())

    assert client.get("/api/v1/cv/applications/recent", headers=pool["member_h"]).json() == []


def test_member_cannot_map_a_colleagues_cv_outside_their_jobs(pool, client, credits, db):
    mine = pool["job"](assigned=[pool["member_id"]])
    colleague_cv = pool["cv"](pool["other_id"])

    r = client.post(f"/api/v1/cv/{colleague_cv}/map", json={"job_id": mine}, headers=pool["member_h"])

    assert r.status_code == 404
    assert credits["charged"] == [] and run(db.applications.count_documents({})) == 0


def test_member_may_map_a_cv_from_one_of_their_jobs(pool, client, credits):
    mine, also_mine = pool["job"](assigned=[pool["member_id"]]), pool["job"](assigned=[pool["member_id"]])
    colleague_cv = pool["cv"](pool["other_id"])
    pool["apply"](colleague_cv, mine)

    r = client.post(f"/api/v1/cv/{colleague_cv}/map", json={"job_id": also_mine}, headers=pool["member_h"])

    assert r.status_code == 200, r.text


def test_map_batch_skips_cvs_outside_the_member_scope(pool, client, monkeypatch):
    from app.routers import cv_router
    from app.services import nlp_engine
    from app.services.ai_scoring_service import AIScoringService

    refunded = []

    async def charge(current_user, action_type, cost):
        return [{"grant_id": "g", "amount": cost}]

    async def refund(current_user, parts, action_type, amount=None):
        refunded.append(amount)

    monkeypatch.setattr(cv_router, "charge_company_credits", charge)
    monkeypatch.setattr(cv_router, "refund_company_credits", refund)
    monkeypatch.setitem(nlp_engine.GLOBAL_SYSTEM_SETTINGS, "action_costs", {"HR_MAP_BATCH_CV_AI_SCORE": 1})
    monkeypatch.setattr(AIScoringService, "prepare_and_score_cv", staticmethod(lambda cv, jd, text: ({"total_score": 70.0}, [])))

    mine = pool["job"](assigned=[pool["member_id"]])
    own_cv, colleague_cv = pool["cv"](pool["member_id"]), pool["cv"](pool["other_id"])

    r = client.post("/api/v1/cv/map-batch", json={"cv_ids": [own_cv, colleague_cv], "job_id": mine},
                    headers=pool["member_h"])

    assert r.json()["successful_maps"] == 1
    assert refunded == [1]


def test_member_cannot_read_interviews_of_an_unassigned_job(pool, client, db):
    theirs = pool["job"](assigned=[pool["other_id"]])
    app_id = ObjectId()
    run(db.applications.insert_one({"_id": app_id, "job_id": theirs, "company_id": pool["company"],
                                    "deleted_at": None, "cv_snapshot": {}}))

    r = client.get(f"/api/v1/interviews/application/{app_id}", headers=pool["member_h"])

    assert r.status_code == 403
    assert client.get(f"/api/v1/interviews/application/{app_id}", headers=pool["owner_h"]).status_code == 200


def test_new_application_notifies_owner_and_assigned_hr_not_the_creator(client, db, make_user, monkeypatch):
    from app.routers import applicant_router

    company = str(ObjectId())
    owner_id, _ = make_user("hr_owner", company_id=company)
    creator_id, _ = make_user("hr_member", company_id=company)
    assigned_id, _ = make_user("hr_member", company_id=company)
    applicant_id, applicant_h = make_user("applicant")
    job_id, cv_id = ObjectId(), ObjectId()
    run(db.jobs.insert_one({"_id": job_id, "company_id": company, "status": "open", "title": "Backend",
                            "created_by_user_id": creator_id, "assigned_hr_ids": [assigned_id],
                            "deleted_at": None}))
    run(db.cvs.insert_one({"_id": cv_id, "owner_user_id": applicant_id, "is_primary": True,
                           "candidate_info": {}, "deleted_at": None}))

    async def features(user_id):
        return {"max_job_applies_per_day": 10}

    monkeypatch.setattr(applicant_router, "get_applicant_plan_features", features)
    monkeypatch.setattr(applicant_router, "score_cv", lambda cv, job: {"total_score": 60.0})
    monkeypatch.setattr(applicant_router, "_prepare_cv_for_scoring", lambda cv, job: {})

    r = client.post(f"/api/v1/apply/jobs/{job_id}", json={"cv_document_id": str(cv_id)}, headers=applicant_h)

    assert r.status_code == 200, r.text
    recipients = {n["recipient_user_id"] for n in run(db.notifications.find({}).to_list(None))}
    assert recipients == {owner_id, assigned_id}


def test_active_job_quota_counts_the_whole_company(pool, client, monkeypatch):
    from app.routers import job_router

    async def features(company_id):
        return {"max_active_jobs": 3}

    monkeypatch.setattr(job_router, "get_company_plan_features", features)
    pool["job"](assigned=[pool["member_id"]])
    pool["job"](assigned=[pool["other_id"]])

    r = client.get("/api/v1/jobs/quota/active", headers=pool["member_h"])

    assert r.json() == {"active_jobs": 2, "max_active_jobs": 3, "grace": None}
