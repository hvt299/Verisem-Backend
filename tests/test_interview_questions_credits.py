"""P1-8 / COR-11: generating AI interview questions costs credits (Section 3.1.5),
but returning questions already generated for that application must not.
Before the fix the credit dependency charged before the handler looked at the cache.
"""
import pytest
from bson import ObjectId

from tests.conftest import run

QUESTIONS = [{"question": "Q1", "reason": "R1", "suggested_answer": "A1"}]


@pytest.fixture
def billing(monkeypatch):
    from app.middleware import subscription
    calls = {"charge": 0, "refund": 0}

    async def charge(current_user, action_type, cost):
        calls["charge"] += 1
        return [{"source": "test", "amount": cost}]

    async def refund(current_user, parts, action_type, amount=None):
        calls["refund"] += 1

    monkeypatch.setattr(subscription, "get_action_cost", lambda action: 2)
    monkeypatch.setattr(subscription, "charge_company_credits", charge)
    monkeypatch.setattr(subscription, "refund_company_credits", refund)
    return calls


def _setup(db, make_user, cached):
    company = str(ObjectId())
    _, headers = make_user("hr_owner", company_id=company)
    cv_id, job_id, app_id = ObjectId(), ObjectId(), ObjectId()
    run(db.cvs.insert_one({"_id": cv_id, "raw_text": "Python developer", "deleted_at": None}))
    run(db.jobs.insert_one({"_id": job_id, "jd_search_text": "python", "deleted_at": None}))
    run(db.applications.insert_one({"_id": app_id, "company_id": company, "job_id": str(job_id),
                                    "cv_snapshot": {"cv_document_id": str(cv_id)}, "deleted_at": None,
                                    **({"ai_interview_questions": QUESTIONS} if cached else {})}))
    return f"/api/v1/cv/applications/{app_id}/ai-interview", headers


def test_cached_questions_are_free(client, db, make_user, billing):
    url, headers = _setup(db, make_user, cached=True)

    r = client.get(url, headers=headers)

    assert r.status_code == 200, r.text
    assert r.json()["data"] == QUESTIONS
    assert billing["charge"] == 0


def test_first_generation_is_charged_once_then_cached(client, db, make_user, billing, monkeypatch):
    from app.routers import cv_router

    async def generate(cv_text, jd_text):
        return QUESTIONS

    monkeypatch.setattr(cv_router, "generate_interview_questions", generate)
    url, headers = _setup(db, make_user, cached=False)

    assert client.get(url, headers=headers).status_code == 200
    assert client.get(url, headers=headers).status_code == 200

    assert billing["charge"] == 1


def test_failed_generation_is_refunded(client, db, make_user, billing, monkeypatch):
    from app.routers import cv_router

    async def generate(cv_text, jd_text):
        return None

    monkeypatch.setattr(cv_router, "generate_interview_questions", generate)
    url, headers = _setup(db, make_user, cached=False)

    assert client.get(url, headers=headers).status_code == 500
    assert billing == {"charge": 1, "refund": 1}


def test_other_company_cannot_read_cached_questions(client, db, make_user, billing):
    url, _ = _setup(db, make_user, cached=True)
    _, other = make_user("hr_owner", company_id=str(ObjectId()))

    assert client.get(url, headers=other).status_code == 404
    assert billing["charge"] == 0


def _lock(db, url, at):
    app_id = ObjectId(url.split("/")[-2])
    run(db.applications.update_one({"_id": app_id}, {"$set": {"ai_interview_generating_at": at}}))
    return app_id


def test_request_while_generation_in_progress_is_not_charged(client, db, make_user, billing):
    """Two first requests at once must not both pay: the second sees the in-flight claim."""
    from datetime import datetime, timezone
    url, headers = _setup(db, make_user, cached=False)
    _lock(db, url, datetime.now(timezone.utc))

    r = client.get(url, headers=headers)

    assert r.status_code == 409, r.text
    assert billing["charge"] == 0


def test_stale_generation_claim_does_not_block_forever(client, db, make_user, billing, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from app.routers import cv_router

    async def generate(cv_text, jd_text):
        return QUESTIONS

    monkeypatch.setattr(cv_router, "generate_interview_questions", generate)
    url, headers = _setup(db, make_user, cached=False)
    app_id = _lock(db, url, datetime.now(timezone.utc) - timedelta(minutes=10))

    assert client.get(url, headers=headers).status_code == 200
    assert billing["charge"] == 1
    assert "ai_interview_generating_at" not in run(db.applications.find_one({"_id": app_id}))


def test_claim_is_released_after_failure(client, db, make_user, billing, monkeypatch):
    from app.routers import cv_router

    async def generate(cv_text, jd_text):
        return None

    monkeypatch.setattr(cv_router, "generate_interview_questions", generate)
    url, headers = _setup(db, make_user, cached=False)

    assert client.get(url, headers=headers).status_code == 500
    app_id = ObjectId(url.split("/")[-2])
    assert "ai_interview_generating_at" not in run(db.applications.find_one({"_id": app_id}))
