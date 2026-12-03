"""P2-2 (COR-01, SEC-09): asynchronous re-scoring after a job update.

Before the fix: the re-scoring function required a request-bound current_user (it crashed
when called from the job update or the webhook), the QStash URL lacked /v2/publish/, the quota
condition was inverted (re-scoring ran only once the quota was exhausted), and the webhook
accepted unsigned calls when no signing key was configured.
No test talks to QStash, Gemini or the embedding service: every outbound call is monkeypatched.
"""
from bson import ObjectId

from tests.conftest import run

JD = {
    "title": "Backend Developer", "industry": "it", "description": "Build APIs with Python",
    "requirements": "Python, FastAPI", "benefits": "", "other_info": "",
    "required_skills": [{"name": "Python", "weight": 0.8}],
}


def _fake_score(cv, job):
    return {"total_score": 77.0, "score_breakdown": {"seen_jd": job.get("description")}}


def _seed(db, company_id, n_apps=2, rescore_count=0):
    job_id = ObjectId()
    run(db.jobs.insert_one({"_id": job_id, "company_id": company_id, "status": "open", "deleted_at": None,
                            "edit_count": 0, "rescore_count": rescore_count, "jd_search_text": "python",
                            **JD, "description": "old description"}))
    for _ in range(n_apps):
        cv_id = ObjectId()
        run(db.cvs.insert_one({"_id": cv_id, "raw_text": "Python developer", "candidate_info": {}, "deleted_at": None}))
        run(db.applications.insert_one({"_id": ObjectId(), "job_id": str(job_id), "company_id": company_id,
                                        "cv_snapshot": {"cv_document_id": str(cv_id)},
                                        "ai_score": {"total_score": 10.0}, "deleted_at": None}))
    return str(job_id)


def _scores(db, job_id):
    return sorted(a["ai_score"]["total_score"] for a in run(db.applications.find({"job_id": job_id}).to_list(None)))


def _job(db, job_id):
    return run(db.jobs.find_one({"_id": ObjectId(job_id)}))


# ------------------------------------------------------------ the re-scoring function

def test_rescore_function_needs_no_request_or_user(db, monkeypatch):
    from app.services import rescore_service

    monkeypatch.setattr(rescore_service, "score_cv", _fake_score)
    job_id = _seed(db, str(ObjectId()))

    count = run(rescore_service.rescore_job_applications(job_id))

    assert count == 2
    assert _scores(db, job_id) == [77.0, 77.0]
    job = _job(db, job_id)
    assert job["rescore_status"] == "done" and job["rescored_count"] == 2 and job.get("rescored_at")


def test_rescore_uses_the_job_as_stored_in_the_db(db, monkeypatch):
    from app.services import rescore_service

    monkeypatch.setattr(rescore_service, "score_cv", _fake_score)
    job_id = _seed(db, str(ObjectId()), n_apps=1)
    run(db.jobs.update_one({"_id": ObjectId(job_id)}, {"$set": {"description": "new description"}}))

    run(rescore_service.rescore_job_applications(job_id))

    app = run(db.applications.find_one({"job_id": job_id}))
    assert app["ai_score"]["score_breakdown"]["seen_jd"] == "new description"


def test_rescore_failure_is_recorded(db, monkeypatch):
    from app.services import rescore_service

    def boom(cv, job):
        raise RuntimeError("engine error")

    monkeypatch.setattr(rescore_service, "score_cv", boom)
    job_id = _seed(db, str(ObjectId()), n_apps=1)

    run(rescore_service.rescore_job_applications(job_id))

    assert _job(db, job_id)["rescore_status"] == "failed"


def test_qstash_publish_url_has_the_v2_publish_path(monkeypatch):
    from app.services import rescore_service

    monkeypatch.setattr(rescore_service, "QSTASH_URL", "https://qstash.example/")
    monkeypatch.setattr(rescore_service, "BACKEND_URL", "https://api.example")
    assert rescore_service.qstash_publish_url() == \
        "https://qstash.example/v2/publish/https://api.example/api/v1/jobs/internal/webhook/rescore"


# ------------------------------------------------------------ PUT /jobs/{id}

def _hr(db, make_user):
    company_id = str(ObjectId())
    run(db.companies.insert_one({"_id": ObjectId(company_id), "status": "verified", "industries": ["it"], "deleted_at": None}))
    _, headers = make_user("hr_owner", company_id=company_id)
    return company_id, headers


def _patch_update_dependencies(monkeypatch, max_rescores=2):
    from app.routers import job_router
    from app.services import rescore_service

    async def features(_company_id):
        return {"max_job_edits": 5, "max_rescores_per_job": max_rescores}

    async def embedding(_text):
        return [[0.1, 0.2]]

    monkeypatch.setattr(job_router, "get_company_plan_features", features)
    monkeypatch.setattr(job_router, "get_embedding", embedding)
    monkeypatch.setattr(rescore_service, "score_cv", _fake_score)


def _put(client, job_id, company_id, headers):
    return client.put(f"/api/v1/jobs/{job_id}", json={**JD, "company_id": company_id}, headers=headers)


def test_update_within_quota_rescores_in_background_without_qstash(client, db, make_user, monkeypatch):
    from app.services import rescore_service

    _patch_update_dependencies(monkeypatch)
    monkeypatch.setattr(rescore_service, "QSTASH_TOKEN", "")
    company_id, headers = _hr(db, make_user)
    job_id = _seed(db, company_id)

    r = _put(client, job_id, company_id, headers)  # TestClient runs background tasks before returning

    assert r.status_code == 200, r.text
    assert r.json()["rescore"] == "background"
    assert _scores(db, job_id) == [77.0, 77.0]
    job = _job(db, job_id)
    assert job["rescore_count"] == 1 and job["rescore_status"] == "done"


def test_update_over_quota_does_not_rescore(client, db, make_user, monkeypatch):
    _patch_update_dependencies(monkeypatch, max_rescores=2)
    company_id, headers = _hr(db, make_user)
    job_id = _seed(db, company_id, rescore_count=2)

    r = _put(client, job_id, company_id, headers)

    assert r.status_code == 200, r.text
    assert r.json()["rescore"] == "quota_exceeded"
    assert _scores(db, job_id) == [10.0, 10.0]
    assert _job(db, job_id)["rescore_count"] == 2


class _FakeAsyncClient:
    calls = []
    fail = False

    def __init__(self, *a, **k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, headers=None, json=None):
        type(self).calls.append({"url": url, "headers": headers, "json": json})
        if type(self).fail:
            raise RuntimeError("QStash unreachable")

        class R:
            def raise_for_status(self):
                return None
        return R()


def test_update_publishes_to_qstash_when_configured(client, db, make_user, monkeypatch):
    from app.core import security
    from app.services import rescore_service

    _patch_update_dependencies(monkeypatch)
    _FakeAsyncClient.calls, _FakeAsyncClient.fail = [], False
    monkeypatch.setattr(rescore_service.httpx, "AsyncClient", _FakeAsyncClient)
    monkeypatch.setattr(rescore_service, "QSTASH_TOKEN", "token")
    monkeypatch.setattr(security, "receiver", object())  # signing key configured
    company_id, headers = _hr(db, make_user)
    job_id = _seed(db, company_id)

    r = _put(client, job_id, company_id, headers)

    assert r.status_code == 200, r.text
    assert r.json()["rescore"] == "qstash"
    assert len(_FakeAsyncClient.calls) == 1
    call = _FakeAsyncClient.calls[0]
    assert "/v2/publish/" in call["url"] and call["json"] == {"job_id": job_id}
    assert call["headers"]["Authorization"] == "Bearer token"
    assert _scores(db, job_id) == [10.0, 10.0]  # QStash will call the webhook later
    assert _job(db, job_id)["rescore_status"] == "queued"


def test_update_falls_back_to_background_when_qstash_fails(client, db, make_user, monkeypatch):
    from app.core import security
    from app.services import rescore_service

    _patch_update_dependencies(monkeypatch)
    _FakeAsyncClient.calls, _FakeAsyncClient.fail = [], True
    monkeypatch.setattr(rescore_service.httpx, "AsyncClient", _FakeAsyncClient)
    monkeypatch.setattr(rescore_service, "QSTASH_TOKEN", "token")
    monkeypatch.setattr(security, "receiver", object())  # signing key configured
    company_id, headers = _hr(db, make_user)
    job_id = _seed(db, company_id)

    r = _put(client, job_id, company_id, headers)

    assert r.status_code == 200, r.text
    assert r.json()["rescore"] == "background"
    assert _scores(db, job_id) == [77.0, 77.0]


def test_qstash_is_not_used_without_a_signing_key(client, db, make_user, monkeypatch):
    """A token without a signing key would publish messages that the closed webhook rejects."""
    from app.core import security
    from app.services import rescore_service

    _patch_update_dependencies(monkeypatch)
    _FakeAsyncClient.calls, _FakeAsyncClient.fail = [], False
    monkeypatch.setattr(rescore_service.httpx, "AsyncClient", _FakeAsyncClient)
    monkeypatch.setattr(rescore_service, "QSTASH_TOKEN", "token")
    monkeypatch.setattr(security, "receiver", None)
    company_id, headers = _hr(db, make_user)
    job_id = _seed(db, company_id)

    r = _put(client, job_id, company_id, headers)

    assert r.json()["rescore"] == "background" and _FakeAsyncClient.calls == []
    assert _scores(db, job_id) == [77.0, 77.0]


def test_manual_rescore_endpoint_works(client, db, make_user, monkeypatch):
    from app.services import rescore_service

    monkeypatch.setattr(rescore_service, "score_cv", _fake_score)
    monkeypatch.setattr(rescore_service, "QSTASH_TOKEN", "")
    company_id, headers = _hr(db, make_user)
    job_id = _seed(db, company_id)

    r = client.post(f"/api/v1/jobs/{job_id}/rescore", headers=headers)

    assert r.status_code == 200, r.text
    assert _scores(db, job_id) == [77.0, 77.0]


# ------------------------------------------------------------ webhook

def test_webhook_is_closed_when_no_signing_key_is_configured(client, db, monkeypatch):
    from app.core import security
    from app.services import rescore_service

    monkeypatch.setattr(rescore_service, "score_cv", _fake_score)
    monkeypatch.setattr(security, "receiver", None)
    job_id = _seed(db, str(ObjectId()))

    r = client.post("/api/v1/jobs/internal/webhook/rescore", json={"job_id": job_id})

    assert r.status_code == 503
    assert _scores(db, job_id) == [10.0, 10.0]


def test_webhook_rejects_a_missing_signature(client, db, monkeypatch):
    from app.core import security

    monkeypatch.setattr(security, "receiver", object())
    r = client.post("/api/v1/jobs/internal/webhook/rescore", json={"job_id": str(ObjectId())})
    assert r.status_code == 401


def test_signed_webhook_rescores_the_job(client, db, monkeypatch):
    from app.core import security
    from app.services import rescore_service

    seen = {}

    class Receiver:
        def verify(self, body, signature, url):
            seen.update(signature=signature, url=url)

    monkeypatch.setattr(security, "receiver", Receiver())
    monkeypatch.setattr(security, "BACKEND_URL", "https://api.example")
    monkeypatch.setattr(rescore_service, "score_cv", _fake_score)
    job_id = _seed(db, str(ObjectId()))

    r = client.post("/api/v1/jobs/internal/webhook/rescore", json={"job_id": job_id},
                    headers={"Upstash-Signature": "sig"})

    assert r.status_code == 200, r.text
    assert _scores(db, job_id) == [77.0, 77.0]
    # QStash signs the published destination URL, not the URL seen behind Render's proxy.
    assert seen["url"] == "https://api.example/api/v1/jobs/internal/webhook/rescore"
