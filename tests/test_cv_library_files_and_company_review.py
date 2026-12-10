"""P3 group 1b.

- BUG-39: the library upload put the file on Cloudinary before re-checking the quota; a 403
  then left an orphan file.
- BUG-08: deleting a CV from the library deleted its Cloudinary file and its document even when
  it had been sent to employers, so HR lost the file and rescoring skipped the candidate.
- BUG-25: renaming a verified company did not need a new KYC review.
- BUG-29: POST /upload/kyc-document (unused by the web app) moved a verified company back to
  pending without saving the file URL; it was removed.
"""
import io

import fitz
import pytest
from bson import ObjectId

from tests.conftest import run


def _pdf():
    d = fitz.open()
    d.new_page().insert_text((72, 72), "Nguyen Van A - Python Developer", fontsize=11)
    data = d.tobytes()
    d.close()
    return data


@pytest.fixture
def storage(monkeypatch):
    from app.routers import applicant_router

    calls = {"uploaded": [], "deleted": []}

    async def upload(content, filename, target_folder="ats_cv_library"):
        url = f"https://res.cloudinary.com/demo/image/upload/v1/{filename}"
        calls["uploaded"].append(url)
        return url

    async def delete(url):
        calls["deleted"].append(url)
        return True

    monkeypatch.setattr(applicant_router, "upload_file_to_cloudinary", upload)
    monkeypatch.setattr(applicant_router, "delete_file_from_cloudinary", delete)
    return calls


# ---------- BUG-39 ----------

def test_quota_reached_during_analysis_uploads_nothing(client, db, make_user, monkeypatch, storage):
    from app.routers import applicant_router

    uid, h = make_user("applicant")

    async def features(_uid):
        return {"max_cv_uploads": 1}

    async def analyze(text):
        # another upload finishes while this one is being analysed
        run_insert = db.cvs.insert_one({"owner_user_id": uid, "raw_text": "x", "deleted_at": None})
        await run_insert
        return {"skills": []}

    async def embed(_text):
        return [[0.1]]

    monkeypatch.setattr(applicant_router, "get_applicant_plan_features", features)
    monkeypatch.setattr(applicant_router, "analyze_cv_text", analyze)
    monkeypatch.setattr(applicant_router, "get_cv_embeddings", embed)

    r = client.post("/api/v1/apply/library/upload", headers=h, files={"file": ("cv.pdf", io.BytesIO(_pdf()), "application/pdf")})

    assert r.status_code == 403
    assert storage["uploaded"] == []


# ---------- BUG-08 ----------

def _library_cv(db, uid, url="https://res.cloudinary.com/demo/image/upload/v1/cv.pdf"):
    cv = ObjectId()
    run(db.cvs.insert_one({"_id": cv, "owner_user_id": uid, "file_url": url, "raw_text": "Python",
                           "is_primary": True, "candidate_info": {}, "deleted_at": None}))
    return cv


def test_cv_sent_to_an_employer_keeps_its_file_and_document(client, db, make_user, storage):
    uid, h = make_user("applicant")
    cv = _library_cv(db, uid)
    run(db.applications.insert_one({"job_id": str(ObjectId()), "cv_id": str(cv), "deleted_at": None,
                                    "cv_snapshot": {"cv_document_id": str(cv), "file_url": "https://res.cloudinary.com/demo/image/upload/v1/cv.pdf"}}))

    r = client.delete(f"/api/v1/apply/library/{cv}", headers=h)

    assert r.status_code == 200 and "nhà tuyển dụng" in r.json()["message"]
    assert storage["deleted"] == []
    doc = run(db.cvs.find_one({"_id": cv}))
    assert doc["deleted_at"] is not None and doc["is_primary"] is False
    library = client.get("/api/v1/apply/library", headers=h).json()
    assert library == []  # gone from the applicant's library
    assert client.delete(f"/api/v1/apply/library/{cv}", headers=h).status_code == 404


def test_rescore_still_reads_a_cv_removed_from_the_library(db, monkeypatch):
    from app.services import rescore_service

    job, cv = ObjectId(), ObjectId()
    run(db.jobs.insert_one({"_id": job, "jd_search_text": "python", "deleted_at": None}))
    run(db.cvs.insert_one({"_id": cv, "raw_text": "Python", "candidate_info": {}, "deleted_at": "2026-12-05"}))
    run(db.applications.insert_one({"job_id": str(job), "cv_snapshot": {"cv_document_id": str(cv)}, "deleted_at": None}))
    monkeypatch.setattr(rescore_service, "score_cv", lambda cv_input, job_doc: {"total_score": 77.0})

    assert run(rescore_service.rescore_job_applications(str(job))) == 1


def test_unused_cv_is_deleted_with_its_file(client, db, make_user, storage):
    uid, h = make_user("applicant")
    cv = _library_cv(db, uid)

    assert client.delete(f"/api/v1/apply/library/{cv}", headers=h).status_code == 200
    assert storage["deleted"] == ["https://res.cloudinary.com/demo/image/upload/v1/cv.pdf"]
    assert run(db.cvs.find_one({"_id": cv})) is None


# ---------- BUG-25 / BUG-29 ----------

def _verified_company(db, make_user):
    company = ObjectId()
    owner, h = make_user("hr_owner", company_id=str(company))
    run(db.companies.insert_one({"_id": company, "name": "ACME Việt Nam", "tax_code": "0101234567",
                                 "logo_url": "https://x/logo.png", "license_file_url": "https://x/license.pdf",
                                 "status": "verified", "owner_user_id": owner, "deleted_at": None}))
    return company, h


def _patch(client, h, **fields):
    return client.patch("/api/v1/companies/settings", json=fields, headers=h)


def test_renaming_a_verified_company_needs_a_new_review(client, db, make_user):
    company, h = _verified_company(db, make_user)

    r = _patch(client, h, name="ACME Global")

    assert r.status_code == 200 and r.json()["new_company_status"] == "pending_verification"
    assert run(db.companies.find_one({"_id": company}))["status"] == "pending_verification"


def test_saving_the_same_name_or_a_new_logo_keeps_it_verified(client, db, make_user):
    company, h = _verified_company(db, make_user)

    r = _patch(client, h, name="  ACME Việt Nam ", logo_url="https://x/new-logo.png", website="https://acme.vn")

    assert r.status_code == 200 and r.json()["new_company_status"] == "verified"
    doc = run(db.companies.find_one({"_id": company}))
    assert doc["status"] == "verified" and doc["logo_url"] == "https://x/new-logo.png"


def test_empty_name_is_rejected(client, db, make_user):
    _, h = _verified_company(db, make_user)

    assert _patch(client, h, name="   ").status_code == 400


def test_kyc_document_endpoint_is_gone():
    from app.main import app
    from tests.conftest import all_routes

    paths = {getattr(r, "path", "") for r in all_routes(app)}
    assert "/api/v1/upload" in paths and "/api/v1/upload/kyc-document" not in paths
