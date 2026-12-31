"""A CV uploaded while the embedding service was off had no vector for ever: only a re-score by HR
filled it, so its owner kept a lower semantic score and was not told why."""
import asyncio

import pytest
from bson import ObjectId

from app.services import nlp_engine, rescore_service
from tests.conftest import run

VECTOR = [0.6, 0.8]


@pytest.fixture
def pair(client, db, make_user, monkeypatch):
    monkeypatch.setattr(rescore_service, "_no_fill_before", 0.0)
    monkeypatch.setitem(nlp_engine.GLOBAL_SYSTEM_SETTINGS, "industry_weights", {"default": [0.4, 0.2, 0.3, 0.1, 0.5]})
    uid, headers = make_user("applicant")

    def make(cv_vector=None, job_vector=None):
        job, cv = ObjectId(), ObjectId()
        run(db.jobs.insert_one({"_id": job, "status": "open", "title": "Backend", "jd_search_text": "python fastapi",
                                "description": "python fastapi", "jd_vector_ref": job_vector, "deleted_at": None}))
        run(db.cvs.insert_one({"_id": cv, "owner_user_id": uid, "raw_text": "Python FastAPI developer", "cv_vector_ref": cv_vector or [],
                               "candidate_info": {}, "extracted_skills": [], "deleted_at": None}))

        def score():
            r = client.post("/api/v1/apply/self-score", json={"job_id": str(job), "cv_document_id": str(cv)}, headers=headers)
            assert r.status_code == 200, r.text
            return r.json()
        return score, lambda: (run(db.cvs.find_one({"_id": cv})).get("cv_vector_ref"), run(db.jobs.find_one({"_id": job})).get("jd_vector_ref"))
    return make


@pytest.fixture
def service(monkeypatch):
    """The embedding service: `on`, or off as when the notebook does not run. Counts the calls."""
    state = {"on": True, "calls": 0, "delay": 0}

    async def embed(text):
        state["calls"] += 1
        await asyncio.sleep(state["delay"])
        return VECTOR if state["on"] else []

    async def embed_cv(text):
        vector = await embed(text)
        return [vector] if vector else []
    monkeypatch.setattr(rescore_service, "get_embedding", embed)
    monkeypatch.setattr(rescore_service, "get_cv_embeddings", embed_cv)
    return state


def test_an_old_cv_does_not_need_the_service(pair, service):
    service["on"] = False
    score, _ = pair([VECTOR], VECTOR)
    assert score()["semantic_partial"] is False
    assert service["calls"] == 0


@pytest.mark.parametrize("cv_vector, job_vector", [(None, VECTOR), ([VECTOR], None), (None, None)])
def test_missing_vectors_are_filled_and_kept(pair, service, cv_vector, job_vector):
    full = pair([VECTOR], VECTOR)[0]()["ai_score"]
    score, stored = pair(cv_vector, job_vector)
    body = score()
    assert body["semantic_partial"] is False
    assert body["ai_score"]["total_score"] == full["total_score"]
    assert stored() == ([VECTOR], VECTOR)
    calls = service["calls"]
    score()
    assert service["calls"] == calls


def test_service_off_scores_by_keywords_and_says_so(pair, service):
    full = pair([VECTOR], VECTOR)[0]()["ai_score"]["score_breakdown"]["nlp_score"]
    service["on"] = False
    score, stored = pair(None, VECTOR)
    body = score()
    assert body["semantic_partial"] is True
    assert 0 < body["ai_score"]["score_breakdown"]["nlp_score"] < full
    assert stored() == ([], VECTOR)
    calls = service["calls"]
    score()
    assert service["calls"] == calls  # not asked again for a while


def test_a_slow_service_does_not_hold_the_applicant(pair, service, monkeypatch):
    monkeypatch.setattr(rescore_service, "FILL_WAIT_SECONDS", 0.05)
    service["delay"] = 1
    assert pair(None, VECTOR)[0]()["semantic_partial"] is True


def test_the_fill_goes_on_after_the_answer(db, service, monkeypatch):
    monkeypatch.setattr(rescore_service, "_no_fill_before", 0.0)
    monkeypatch.setattr(rescore_service, "FILL_WAIT_SECONDS", 0.02)
    service["delay"] = 0.1
    oid = ObjectId()
    cv = {"id": str(oid), "raw_text": "Python", "candidate_info": {}, "extracted_skills": []}

    async def scenario():
        await db.cvs.insert_one({"_id": oid, "raw_text": "Python", "deleted_at": None})
        assert await rescore_service.fill_missing_vectors(cv, {"jd_vector_ref": VECTOR}) is False
        await asyncio.sleep(0.3)
        return (await db.cvs.find_one({"_id": oid}))["cv_vector_ref"]
    assert run(scenario()) == [VECTOR]


def test_a_cv_without_text_does_not_block_the_others(service, monkeypatch):
    monkeypatch.setattr(rescore_service, "_no_fill_before", 0.0)
    assert run(rescore_service.fill_missing_vectors({"id": str(ObjectId())}, {"jd_vector_ref": VECTOR})) is False
    assert rescore_service._no_fill_before == 0.0
