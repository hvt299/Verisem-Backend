"""P1-4 / COR-13: fraud findings are stored on the CV (candidate_info.fraud_analysis),
not in ai_score.score_breakdown. The self-score response must carry them so the
applicant's page can show why points were deducted.
"""
from bson import ObjectId

from tests.conftest import run

FRAUD = {"detected": True, "penalty": 30.0, "reasons": ["Tiny font (1.0pt)", "White text"]}


def test_self_score_response_includes_the_cv_fraud_analysis(client, db, make_user, monkeypatch):
    from app.routers import applicant_router

    async def features(_uid):
        return {"max_self_scores_per_day": 3}

    monkeypatch.setattr(applicant_router, "get_applicant_plan_features", features)
    monkeypatch.setattr(applicant_router, "score_cv", lambda cv, job: {"total_score": 40.0, "score_breakdown": {"penalty_score": 30.0}})
    uid, headers = make_user("applicant")
    job_id, cv_id = ObjectId(), ObjectId()
    run(db.jobs.insert_one({"_id": job_id, "status": "open", "deleted_at": None}))
    run(db.cvs.insert_one({"_id": cv_id, "owner_user_id": uid, "raw_text": "x", "deleted_at": None,
                           "candidate_info": {"fraud_analysis": FRAUD}}))

    r = client.post("/api/v1/apply/self-score", json={"job_id": str(job_id), "cv_document_id": str(cv_id)}, headers=headers)

    assert r.status_code == 200, r.text
    assert r.json()["fraud_analysis"] == FRAUD


def test_self_score_response_has_empty_fraud_analysis_for_clean_cv(client, db, make_user, monkeypatch):
    from app.routers import applicant_router

    async def features(_uid):
        return {"max_self_scores_per_day": 3}

    monkeypatch.setattr(applicant_router, "get_applicant_plan_features", features)
    monkeypatch.setattr(applicant_router, "score_cv", lambda cv, job: {"total_score": 80.0})
    uid, headers = make_user("applicant")
    job_id, cv_id = ObjectId(), ObjectId()
    run(db.jobs.insert_one({"_id": job_id, "status": "open", "deleted_at": None}))
    run(db.cvs.insert_one({"_id": cv_id, "owner_user_id": uid, "raw_text": "x", "deleted_at": None, "candidate_info": {}}))

    r = client.post("/api/v1/apply/self-score", json={"job_id": str(job_id), "cv_document_id": str(cv_id)}, headers=headers)

    assert r.status_code == 200, r.text
    assert r.json()["fraud_analysis"] == {}
