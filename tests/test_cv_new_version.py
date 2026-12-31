"""L7 (backlog of 30/12/2026): HR uploads a newer CV of someone already in the pool.

The new file used to be dropped with "đã có trong kho". Now HR chooses, and the old version is kept
for the applications made with it.
"""
import pytest
from bson import ObjectId

from tests.conftest import run
from tests.test_talent_pool_sources import company  # noqa: F401

API = "/api/v1"


@pytest.fixture
def pool(company, client, db, monkeypatch):  # noqa: F811
    from app.main import app
    from app.routers import cv_router
    from app.services import cv_versions
    from app.services.ai_scoring_service import AIScoringService
    state = {"text": "Python FastAPI", "n": 0, "deleted": []}

    async def parse(file, content, name):
        return state["text"], {"email": "an@example.com", "candidate_name": "An", "skills": ["Python"]}, None, [0.1]

    async def upload(content, name, **kw):
        state["n"] += 1
        return f"https://f/new{state['n']}.pdf"

    async def delete(url):
        state["deleted"].append(url)
        return True

    monkeypatch.setattr(AIScoringService, "process_uploaded_cv", staticmethod(parse))
    monkeypatch.setattr(cv_router, "upload_file_to_cloudinary", upload)
    monkeypatch.setattr(cv_router, "delete_file_from_cloudinary", delete)
    monkeypatch.setattr(cv_versions, "delete_file_from_cloudinary", delete)
    # the two gates before the upload (quota, credits) have their own tests
    route = next(r for r in __import__("tests.conftest", fromlist=["all_routes"]).all_routes(app)
                 if getattr(r, "path", "") == f"{API}/cv/upload")
    for dep in route.dependant.dependencies:
        if dep.call is cv_router.monthly_parse_quota:
            app.dependency_overrides[dep.call] = lambda: None
        elif dep.name == "current_user":
            from app.core.security import require_hr
            from fastapi import Depends

            async def user(u=Depends(require_hr)):
                return u
            app.dependency_overrides[dep.call] = user

    def send(headers=company["owner_h"]):
        r = client.post(f"{API}/cv/upload", files={"file": ("new.pdf", b"%PDF", "application/pdf")},
                        data={"consent_confirmed": "true"}, headers=headers)
        assert r.status_code == 200, r.text
        return r.json()

    def answer(pending, replace, headers=company["owner_h"]):
        return client.post(f"{API}/cv/pool/new-version", json={"pending_cv_id": pending, "replace": replace}, headers=headers)

    yield {**company, "send": send, "answer": answer, "state": state}
    app.dependency_overrides.clear()


def _cv(db, cv_id):
    return run(db.cvs.find_one({"_id": ObjectId(cv_id)}))


def test_replacing_keeps_the_old_version_for_its_applications(pool, client, db):
    old = pool["hr_cv"]("an@example.com")
    job = pool["job"]()
    assert client.post(f"{API}/cv/{old}/map", json={"job_id": job}, headers=pool["owner_h"]).status_code == 200

    r = pool["send"]()
    assert r["is_existing"] and r["cv_id"] == old and r["existing"]["filename"] == "hr.pdf"
    assert [row["id"] for row in pool["pool"]()] == [old]  # nothing changes before the answer

    assert pool["answer"](r["pending_cv_id"], True).status_code == 200
    rows = pool["pool"]()
    assert [row["id"] for row in rows] == [r["pending_cv_id"]]
    assert rows[0]["filename"] == "new.pdf" and rows[0]["previous_versions"][0]["filename"] == "hr.pdf"
    application = run(db.applications.find_one({"job_id": job}))
    assert application["cv_snapshot"]["cv_document_id"] == old and _cv(db, old)["raw_text"] == "Python"

    # the same person cannot be put twice in the job through the new version
    assert client.post(f"{API}/cv/{r['pending_cv_id']}/map", json={"job_id": job}, headers=pool["owner_h"]).status_code == 400
    assert pool["answer"](r["pending_cv_id"], True).status_code == 404  # answered once

    # deleting the person deletes every version and its applications
    assert client.delete(f"{API}/cv/{r['pending_cv_id']}", headers=pool["owner_h"]).status_code == 200
    assert set(pool["state"]["deleted"]) == {"https://f/hr.pdf", "https://f/new1.pdf"}
    assert run(db.applications.count_documents({"job_id": job})) == 0


def test_keeping_the_old_one_erases_the_new_file(pool, db):
    old = pool["hr_cv"]("an@example.com")
    pending = pool["send"]()["pending_cv_id"]
    assert pool["answer"](pending, False).json()["cv_id"] == old
    assert [row["id"] for row in pool["pool"]()] == [old]
    left = _cv(db, pending)
    assert pool["state"]["deleted"] == ["https://f/new1.pdf"] and "raw_text" not in left and "candidate_info" not in left
    assert left["company_id"] and left["uploaded_by_user_id"]  # still counts in the monthly quota


def test_an_unanswered_upload_is_dropped_by_the_next_one(pool, db):
    pool["hr_cv"]("an@example.com")
    first, second = pool["send"]()["pending_cv_id"], pool["send"]()["pending_cv_id"]
    assert pool["state"]["deleted"] == ["https://f/new1.pdf"]
    assert pool["answer"](first, True).status_code == 404 and pool["answer"](second, True).status_code == 200


def test_the_same_cv_or_a_colleagues_cv_is_not_offered(pool):
    pool["hr_cv"]("an@example.com")  # uploaded by the Owner
    assert "pending_cv_id" not in pool["send"](pool["member_h"])
    pool["state"]["text"] = "  Python "
    r = pool["send"]()
    assert "pending_cv_id" not in r and "giống" in r["message"] and pool["state"]["n"] == 0
