"""P3 Group 2: CPU-bound and blocking steps must not run inside the asyncio event loop.

With one event loop per worker, a synchronous call blocks every other request of that worker:
the rule-based CV analysis (one regular expression per skill variant), the scoring formula and
the Cloudinary SDK (blocking HTTP). Each of them is replaced by a probe that records whether it
was called from inside a running event loop; a worker thread has none.
"""
import asyncio

from bson import ObjectId

from tests.conftest import run


def _in_event_loop() -> bool:
    try:
        asyncio.get_running_loop()
        return True
    except RuntimeError:
        return False


class Probe:
    def __init__(self, result=None):
        self.calls, self.result = [], result

    def __call__(self, *args, **kwargs):
        self.calls.append(_in_event_loop())
        return self.result


def test_rule_based_cv_analysis_runs_in_a_worker_thread(monkeypatch):
    from app.services import nlp_engine

    probe = Probe(result=[])
    monkeypatch.setattr(nlp_engine, "extract_skills", probe)

    async def no_llm(_text):
        return {"is_fallback": True}

    monkeypatch.setattr(nlp_engine, "extract_cv_metrics_with_llm", no_llm)

    run(nlp_engine.analyze_cv_text("Python developer, 3 years of experience"))

    assert probe.calls == [False]


def test_cloudinary_upload_and_delete_run_in_a_worker_thread(monkeypatch):
    from app.services import storage_service

    upload = Probe(result={"secure_url": "https://res.cloudinary.com/demo/image/upload/v1/ats_cv_library/cv_1.pdf"})
    destroy = Probe(result={"result": "ok"})
    monkeypatch.setattr(storage_service.cloudinary.uploader, "upload", upload)
    monkeypatch.setattr(storage_service.cloudinary.uploader, "destroy", destroy)

    url = run(storage_service.upload_file_to_cloudinary(b"%PDF-1.4", "cv.pdf"))
    run(storage_service.delete_file_from_cloudinary(url))

    assert upload.calls == [False]
    assert destroy.calls == [False]


def test_rescore_scores_in_a_worker_thread(db, monkeypatch):
    from app.services import rescore_service

    probe = Probe(result={"total_score": 50.0})
    monkeypatch.setattr(rescore_service, "score_cv", probe)
    job_id, cv_id = ObjectId(), ObjectId()
    run(db.jobs.insert_one({"_id": job_id, "status": "open", "deleted_at": None, "jd_search_text": "python"}))
    run(db.cvs.insert_one({"_id": cv_id, "raw_text": "Python", "candidate_info": {}, "deleted_at": None}))
    run(db.applications.insert_one({"job_id": str(job_id), "cv_snapshot": {"cv_document_id": str(cv_id)},
                                    "ai_score": {"total_score": 1.0}, "deleted_at": None}))

    assert run(rescore_service.rescore_job_applications(str(job_id))) == 1
    assert probe.calls == [False]


def test_self_score_endpoint_scores_in_a_worker_thread(client, db, make_user, monkeypatch):
    from app.routers import applicant_router

    async def fake_features(_uid):
        return {"max_self_scores_per_day": 10}

    probe = Probe(result={"total_score": 42.0})
    monkeypatch.setattr(applicant_router, "get_applicant_plan_features", fake_features)
    monkeypatch.setattr(applicant_router, "score_cv", probe)
    uid, headers = make_user("applicant")
    job_id, cv_id = ObjectId(), ObjectId()
    run(db.jobs.insert_one({"_id": job_id, "status": "open", "title": "Backend", "deleted_at": None}))
    run(db.cvs.insert_one({"_id": cv_id, "owner_user_id": uid, "is_primary": True, "raw_text": "Python",
                           "candidate_info": {}, "deleted_at": None}))

    r = client.post("/api/v1/apply/self-score", json={"job_id": str(job_id), "cv_document_id": str(cv_id)}, headers=headers)

    assert r.status_code == 200
    assert probe.calls == [False]


def test_talent_discovery_scan_scores_in_a_worker_thread(db, monkeypatch):
    from app.services import talent_discovery_service as tds
    from app.services.ai_scoring_service import AIScoringService

    probe = Probe(result=({"total_score": 60.0, "matched_skills": []}, []))
    monkeypatch.setattr(AIScoringService, "prepare_and_score_cv", staticmethod(probe))
    user_id = ObjectId()
    run(db.users.insert_one({"_id": user_id, "role": "applicant", "full_name": "A", "is_active": True}))

    async def candidates(_job, limit):
        return [{"user_id": str(user_id), "cv_data": {"raw_text": "Python"}}]

    monkeypatch.setattr(tds.ApplicantProfileRepository, "find_candidates_for_job", staticmethod(candidates))

    result = run(tds.scan({"_id": ObjectId(), "required_skills": [], "jd_search_text": "python"}))

    assert len(result["results"]) == 1
    assert probe.calls == [False]
