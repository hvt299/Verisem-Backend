"""P1-3 / COR-04: language / certification knock-out.

Before the fix the scoring input never contained the CV's languages/certifications
and names were compared verbatim ("Tiếng Anh" vs "English"), so every candidate
was penalised 25 points when a JD marked a language or certificate as knock-out.
All scoring paths must build their input with one function, build_scoring_input().
"""
import pytest
from bson import ObjectId

from tests.conftest import run


@pytest.fixture(autouse=True)
def weights():
    from app.services import nlp_engine
    saved = dict(nlp_engine.GLOBAL_SYSTEM_SETTINGS)
    nlp_engine.GLOBAL_SYSTEM_SETTINGS["industry_weights"] = {"default": [0.4, 0.2, 0.3, 0.1, 0.5]}
    yield
    nlp_engine.GLOBAL_SYSTEM_SETTINGS.clear()
    nlp_engine.GLOBAL_SYSTEM_SETTINGS.update(saved)


def _jd(languages=(), certs=()):
    return {"industry": "it", "required_skills": [], "preferred_skills": [], "min_yoe": 0,
            "jd_search_text": "backend developer python",
            "languages": [{"name": n, "is_knockout": k} for n, k in languages],
            "required_certifications": [{"name": n, "is_knockout": k} for n, k in certs]}


def _cv(languages=(), certs=(), text="Backend developer with three years of Python and FastAPI experience."):
    return {"raw_text": text, "extracted_skills": [{"name": "Python"}, "FastAPI"], "cv_vector_ref": [],
            "candidate_info": {"years_of_experience": 3, "education_level": "Cử nhân",
                               "languages": list(languages), "certifications": list(certs)}}


def _score(cv, jd):
    from app.services.ai_scoring_service import AIScoringService
    result, _ = AIScoringService.prepare_and_score_cv(cv, jd, jd["jd_search_text"])
    return result


def _knocked(result):
    return any(b["type"] == "KNOCKOUT" for b in result["badges"])


def test_vietnamese_language_name_satisfies_english_knockout():
    r = _score(_cv(languages=["Tiếng Anh (IELTS 7.0)"]), _jd(languages=[("English", True)]))
    assert not _knocked(r)
    assert r["score_breakdown"]["penalty_score"] == 0


def test_english_name_satisfies_vietnamese_knockout():
    assert not _knocked(_score(_cv(languages=["English - fluent"]), _jd(languages=[("Tiếng Anh", True)])))


def test_language_certificate_counts_as_the_language():
    assert not _knocked(_score(_cv(certs=["TOEIC 850"]), _jd(languages=[("English", True)])))


def test_missing_language_is_still_knocked_out():
    r = _score(_cv(languages=["Tiếng Anh"]), _jd(languages=[("Japanese", True)]))
    assert _knocked(r)
    assert r["score_breakdown"]["penalty_score"] == 25


def test_certificate_acronym_matches_full_name():
    jd = _jd(certs=[("Cisco Certified Network Associate (CCNA)", True)])
    assert not _knocked(_score(_cv(certs=["CCNA 200-301"]), jd))


def test_missing_certificate_is_still_knocked_out():
    assert _knocked(_score(_cv(certs=["TOEIC 850"]), _jd(certs=[("AWS Certified Solutions Architect", True)])))


def test_non_knockout_requirements_never_penalise():
    r = _score(_cv(), _jd(languages=[("Japanese", False)], certs=[("PMP", False)]))
    assert not _knocked(r)


def test_build_scoring_input_carries_languages_certifications_and_normalised_skills():
    from app.services.ai_scoring_service import build_scoring_input
    data = build_scoring_input(_cv(languages=["Tiếng Anh"], certs=["TOEIC 850"]), "python developer")
    assert data["languages"] == ["Tiếng Anh"]
    assert data["certifications"] == ["TOEIC 850"]
    assert data["skills"] == ["Python", "FastAPI"]
    assert data["years_of_experience"] == 3


# ---- the other scoring paths must use the same input builder -----------------

def test_self_score_endpoint_does_not_penalise_vietnamese_language(client, db, make_user, monkeypatch):
    from app.routers import applicant_router

    async def features(_uid):
        return {"max_self_scores_per_day": 3}

    monkeypatch.setattr(applicant_router, "get_applicant_plan_features", features)
    uid, headers = make_user("applicant")
    job_id, cv_id = ObjectId(), ObjectId()
    run(db.jobs.insert_one({"_id": job_id, "status": "open", "deleted_at": None, **_jd(languages=[("English", True)])}))
    run(db.cvs.insert_one({"_id": cv_id, "owner_user_id": uid, "deleted_at": None, **_cv(languages=["Tiếng Anh"])}))

    r = client.post("/api/v1/apply/self-score", json={"job_id": str(job_id), "cv_document_id": str(cv_id)}, headers=headers)

    assert r.status_code == 200, r.text
    assert not _knocked(r.json()["ai_score"])


def test_rescore_does_not_penalise_vietnamese_language(db):
    from app.core.security import CurrentUser
    from app.routers.job_router import rescore_all_applications_for_job

    jd = _jd(languages=[("English", True)])
    cv_id, app_id = ObjectId(), ObjectId()
    run(db.cvs.insert_one({"_id": cv_id, "deleted_at": None, **_cv(languages=["Tiếng Anh (English)"])}))
    run(db.applications.insert_one({"_id": app_id, "job_id": "J1", "cv_snapshot": {"cv_document_id": str(cv_id)},
                                    "ai_score": {}, "deleted_at": None}))
    hr = CurrentUser(id=str(ObjectId()), email="hr@example.com", role="hr_owner", company_id="C1")

    run(rescore_all_applications_for_job("J1", jd, hr))

    stored = run(db.applications.find_one({"_id": app_id}))["ai_score"]
    assert stored and not _knocked(stored)
