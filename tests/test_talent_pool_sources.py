"""P3 group 3, talent pool option A extended (decided 05/12).

Before: GET /cv/pool listed only CVs uploaded by HR; someone who applied to job A was invisible in
the pool and could not be put into job B. Applicants could not withdraw (`withdrawn` was never set),
and deleting an applicant account left their name, e-mail and phone in every application.
"""
from datetime import datetime, timedelta, timezone

import pytest
from bson import ObjectId

from tests.conftest import run


@pytest.fixture
def company(client, db, make_user, monkeypatch):
    from app.routers import cv_router
    from app.services import nlp_engine
    from app.services.ai_scoring_service import AIScoringService

    async def charge(current_user, action_type, cost):
        return [{"grant_id": "g", "amount": cost}]

    async def refund(current_user, parts, action_type, amount=None):
        return None

    monkeypatch.setattr(cv_router, "charge_company_credits", charge)
    monkeypatch.setattr(cv_router, "refund_company_credits", refund)
    monkeypatch.setitem(nlp_engine.GLOBAL_SYSTEM_SETTINGS, "action_costs",
                        {"HR_MAP_CV_AI_SCORE": 0, "HR_MAP_BATCH_CV_AI_SCORE": 0})
    monkeypatch.setattr(AIScoringService, "prepare_and_score_cv", staticmethod(lambda cv, jd, text: ({"total_score": 70.0}, [])))

    cid = str(ObjectId())
    owner_id, owner_h = make_user("hr_owner", company_id=cid)
    member_id, member_h = make_user("hr_member", company_id=cid)
    t0 = datetime(2026, 12, 1, tzinfo=timezone.utc)

    def job(assigned=()):
        jid = ObjectId()
        run(db.jobs.insert_one({"_id": jid, "company_id": cid, "status": "open", "title": f"Job {jid}",
                                "assigned_hr_ids": list(assigned), "jd_search_text": "python", "deleted_at": None}))
        return str(jid)

    def hr_cv(email, uploaded_by=owner_id, days=0):
        oid = ObjectId()
        run(db.cvs.insert_one({"_id": oid, "company_id": cid, "uploaded_by_user_id": uploaded_by, "filename": "hr.pdf",
                               "file_url": "https://f/hr.pdf", "raw_text": "Python",
                               "candidate_info": {"full_name": "HR copy", "email": email},
                               "created_at": t0 + timedelta(days=days), "deleted_at": None}))
        return str(oid)

    def applicant(email):
        uid, h = make_user("applicant", email=email)
        cv = ObjectId()
        run(db.cvs.insert_one({"_id": cv, "owner_user_id": uid, "filename": "mine.pdf", "file_url": "https://f/a.pdf",
                               "raw_text": "Python FastAPI", "candidate_info": {"full_name": "Applicant", "email": email},
                               "deleted_at": None}))
        return uid, h, str(cv)

    def applied(uid, cv_id, job_id, email, status="new", days=0):
        aid = ObjectId()
        run(db.applications.insert_one({
            "_id": aid, "job_id": job_id, "company_id": cid, "applicant_user_id": uid, "source": "applicant_apply",
            "status": status, "applied_at": t0 + timedelta(days=days), "deleted_at": None,
            "cv_snapshot": {"cv_document_id": cv_id, "filename": "mine.pdf", "display_name": "Applicant",
                            "candidate_info": {"full_name": "Applicant", "email": email, "phone": "0900"}}}))
        return str(aid)

    def pool(headers=owner_h):
        r = client.get("/api/v1/cv/pool", headers=headers)
        assert r.status_code == 200, r.text
        return r.json()

    return {"id": cid, "owner_id": owner_id, "owner_h": owner_h, "member_id": member_id, "member_h": member_h,
            "job": job, "hr_cv": hr_cv, "applicant": applicant, "applied": applied, "pool": pool}


def test_pool_lists_applicants_and_hr_uploads(company):
    c = company
    job = c["job"]()
    c["hr_cv"]("only.hr@example.com")
    uid, _, cv = c["applicant"]("app@example.com")
    c["applied"](uid, cv, job, "app@example.com")

    rows = c["pool"]()

    assert sorted(r["sources"] for r in rows) == [["applied"], ["hr_upload"]]
    applied_row = next(r for r in rows if r["sources"] == ["applied"])
    assert applied_row["id"] == cv and applied_row["applicant_user_id"] == uid
    assert applied_row["applications"][0]["job_id"] == job


def test_same_person_in_both_sources_is_one_row(company):
    c = company
    job_a, job_b = c["job"](), c["job"]()
    uid, _, cv = c["applicant"]("Same@Example.com")
    c["applied"](uid, cv, job_a, "Same@Example.com", days=1)
    c["applied"](uid, cv, job_b, "Same@Example.com", days=2)
    c["hr_cv"]("same@example.com")

    rows = c["pool"]()

    assert len(rows) == 1
    assert sorted(rows[0]["sources"]) == ["applied", "hr_upload"]
    assert len(rows[0]["applications"]) == 2


def test_member_pool_is_own_uploads_and_assigned_jobs(company):
    c = company
    mine, other = c["job"](assigned=[c["member_id"]]), c["job"]()
    u1, _, cv1 = c["applicant"]("in.mine@example.com")
    u2, _, cv2 = c["applicant"]("in.other@example.com")
    c["applied"](u1, cv1, mine, "in.mine@example.com")
    c["applied"](u2, cv2, other, "in.other@example.com")
    c["hr_cv"]("member.upload@example.com", uploaded_by=c["member_id"])
    c["hr_cv"]("owner.upload@example.com")

    emails = {r["candidate_info"]["email"] for r in c["pool"](c["member_h"])}

    assert emails == {"in.mine@example.com", "member.upload@example.com"}
    assert len(c["pool"]()) == 4


def test_applicant_from_job_a_can_be_put_into_job_b(company, client, db):
    c = company
    job_a, job_b = c["job"](), c["job"]()
    uid, _, cv = c["applicant"]("move@example.com")
    c["applied"](uid, cv, job_a, "move@example.com")
    run(db.cvs.update_one({"_id": ObjectId(cv)}, {"$set": {"deleted_at": datetime.now(timezone.utc)}}))  # BUG-08

    r = client.post(f"/api/v1/cv/{cv}/map", json={"job_id": job_b}, headers=c["owner_h"])

    assert r.status_code == 200, r.text
    new_app = run(db.applications.find_one({"job_id": job_b}))
    assert new_app["source"] == "hr_sourced" and new_app.get("applicant_user_id") is None
    assert new_app["sourced_from_applicant_user_id"] == uid
    assert client.post(f"/api/v1/cv/{cv}/map", json={"job_id": job_b}, headers=c["owner_h"]).status_code == 400
    assert client.post(f"/api/v1/cv/{cv}/map", json={"job_id": job_a}, headers=c["owner_h"]).status_code == 400


def test_member_cannot_reuse_an_applicant_from_a_job_not_assigned(company, client):
    c = company
    other, mine = c["job"](), c["job"](assigned=[c["member_id"]])
    uid, _, cv = c["applicant"]("hidden@example.com")
    c["applied"](uid, cv, other, "hidden@example.com")

    r = client.post(f"/api/v1/cv/{cv}/map", json={"job_id": mine}, headers=c["member_h"])

    assert r.status_code == 404


def test_cv_of_an_applicant_who_never_applied_cannot_be_mapped(company, client):
    c = company
    _, _, cv = c["applicant"]("stranger@example.com")

    assert client.post(f"/api/v1/cv/{cv}/map", json={"job_id": c["job"]()}, headers=c["owner_h"]).status_code == 404


def test_labels_on_an_applicant_row_and_a_hr_row(company, client, db):
    c = company
    job = c["job"]()
    uid, _, cv = c["applicant"]("lab@example.com")
    c["applied"](uid, cv, job, "lab@example.com")
    hr = c["hr_cv"]("hr.only@example.com")

    r1 = client.put("/api/v1/cv/pool/labels", json={"pool_key": f"u:{uid}", "tags": ["Liên hệ sau", " ", "Liên hệ sau"],
                                                    "note": "gọi lại tháng 1"}, headers=c["owner_h"])
    hr_key = next(r["pool_key"] for r in c["pool"]() if r["hr_cv_id"] == hr)
    r2 = client.put("/api/v1/cv/pool/labels", json={"pool_key": hr_key, "tags": ["Tiềm năng"]}, headers=c["owner_h"])

    assert r1.status_code == 200 and r2.status_code == 200
    rows = {r["pool_key"]: r for r in c["pool"]()}
    assert rows[f"u:{uid}"]["tags"] == ["Liên hệ sau"] and rows[f"u:{uid}"]["pool_note"] == "gọi lại tháng 1"
    assert rows[hr_key]["tags"] == ["Tiềm năng"]
    assert run(db.cvs.find_one({"_id": ObjectId(cv)})).get("pool_tags") is None  # the applicant's own CV is untouched


def test_labels_on_an_unknown_or_foreign_person_is_404(company, client, make_user):
    c = company
    uid, _, cv = c["applicant"]("x@example.com")
    c["applied"](uid, cv, c["job"](), "x@example.com")
    _, other_h = make_user("hr_owner", company_id=str(ObjectId()))

    assert client.put("/api/v1/cv/pool/labels", json={"pool_key": f"u:{ObjectId()}", "tags": []},
                      headers=c["owner_h"]).status_code == 404
    assert client.put("/api/v1/cv/pool/labels", json={"pool_key": f"u:{uid}", "tags": ["x"]},
                      headers=other_h).status_code == 404
    assert client.put("/api/v1/cv/pool/labels", json={"pool_key": "bogus", "tags": []},
                      headers=c["owner_h"]).status_code == 404


def test_legacy_bookmark_of_a_cv_reads_as_label_and_is_replaced(company, client, db):
    c = company
    hr = c["hr_cv"]("old@example.com")
    run(db.talent_pools.insert_one({"company_id": c["id"], "applicant_user_id": hr, "deleted_at": None}))

    row = next(r for r in c["pool"]() if r["hr_cv_id"] == hr)
    assert row["tags"] == ["Tiềm năng"]

    client.put("/api/v1/cv/pool/labels", json={"pool_key": row["pool_key"], "tags": []}, headers=c["owner_h"])
    assert next(r for r in c["pool"]() if r["hr_cv_id"] == hr)["tags"] == []
    assert run(db.talent_pools.count_documents({})) == 0


# ---------- withdraw ----------

def test_applicant_withdraws_and_stays_in_the_pool(company, client, db):
    c = company
    job = c["job"]()
    uid, h, cv = c["applicant"]("w@example.com")
    aid = c["applied"](uid, cv, job, "w@example.com", status="reviewing")

    r = client.post(f"/api/v1/apply/applications/{aid}/withdraw", headers=h)

    assert r.status_code == 200, r.text
    doc = run(db.applications.find_one({"_id": ObjectId(aid)}))
    assert doc["status"] == "withdrawn" and doc["status_history"][-1]["from_status"] == "reviewing"
    assert run(db.notifications.find_one({"recipient_user_id": c["owner_id"]}))["title"] == "Ứng viên rút hồ sơ"
    row = c["pool"]()[0]
    assert row["is_withdrawn"] is True
    assert client.post(f"/api/v1/apply/applications/{aid}/withdraw", headers=h).status_code == 409


def test_cannot_withdraw_a_decided_or_foreign_application(company, client, make_user):
    c = company
    uid, h, cv = c["applicant"]("d@example.com")
    hired = c["applied"](uid, cv, c["job"](), "d@example.com", status="hired")
    _, other_h = make_user("applicant")

    assert client.post(f"/api/v1/apply/applications/{hired}/withdraw", headers=h).status_code == 409
    assert client.post(f"/api/v1/apply/applications/{hired}/withdraw", headers=other_h).status_code == 404
    assert client.post("/api/v1/apply/applications/not-an-id/withdraw", headers=h).status_code == 404


# ---------- account deletion ----------

def test_deleting_the_account_masks_applications_and_leaves_the_pool(company, client, db):
    c = company
    job_a, job_b = c["job"](), c["job"]()
    uid, h, cv = c["applicant"]("gone@example.com")
    open_app = c["applied"](uid, cv, job_a, "gone@example.com", status="interview")
    done_app = c["applied"](uid, cv, job_b, "gone@example.com", status="rejected")

    r = client.delete("/api/v1/auth/me/anonymize", headers=h)

    assert r.status_code == 200, r.text
    for aid, status in ((open_app, "withdrawn"), (done_app, "rejected")):
        doc = run(db.applications.find_one({"_id": ObjectId(aid)}))
        assert doc["cv_snapshot"]["candidate_info"] == {"full_name": "Ứng viên đã xóa tài khoản"}
        assert doc["status"] == status
    assert c["pool"]() == []
    assert client.post(f"/api/v1/cv/{cv}/map", json={"job_id": c["job"]()}, headers=c["owner_h"]).status_code == 404


def test_deleting_the_account_erases_cv_files(company, client, db, monkeypatch):
    """Decided 06/12: the CV / cover letter files are deleted from storage when the applicant deletes
    the account; applications keep the score without the file, and re-scoring skips them."""
    import app.services.storage_service as storage
    deleted = []

    async def fake_delete(url):
        deleted.append(url)
        return True
    monkeypatch.setattr(storage, "delete_file_from_cloudinary", fake_delete)

    c = company
    uid, h, cv = c["applicant"]("erase@example.com")
    run(db.cvs.update_one({"_id": ObjectId(cv)}, {"$set": {"file_url": "https://res.cloudinary.com/x/raw/upload/cv.pdf",
                                                           "raw_text": "Nguyen Van A 0911"}}))
    run(db.cover_letters.insert_one({"owner_user_id": uid, "file_url": "https://res.cloudinary.com/x/raw/upload/cl.pdf",
                                     "deleted_at": None}))
    aid = c["applied"](uid, cv, c["job"](), "erase@example.com", status="rejected")
    run(db.applications.update_one({"_id": ObjectId(aid)}, {"$set": {"ai_score": {"total_score": 71},
                                                                     "cv_snapshot.file_url": "https://res.cloudinary.com/x/raw/upload/cv.pdf"}}))

    assert client.delete("/api/v1/auth/me/anonymize", headers=h).status_code == 200

    assert sorted(deleted) == ["https://res.cloudinary.com/x/raw/upload/cl.pdf", "https://res.cloudinary.com/x/raw/upload/cv.pdf"]
    cv_doc = run(db.cvs.find_one({"_id": ObjectId(cv)}))
    assert cv_doc.get("erased_at") and "raw_text" not in cv_doc and "file_url" not in cv_doc
    app_doc = run(db.applications.find_one({"_id": ObjectId(aid)}))
    assert app_doc["cv_snapshot"]["file_url"] is None and app_doc["ai_score"]["total_score"] == 71
