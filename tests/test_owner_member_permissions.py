"""P3, issues raised 05/12: what an HR Member may do, and talent-pool bulk delete.

- The talent pool's "Xóa đã chọn" button only showed "coming in a later version". POST
  /cv/bulk-delete now deletes the selected CVs, with the rules of DELETE /cv/{id}.
- An HR Member could delete any company CV from the pool (and with it the candidates in every
  job), buy plans with the company's money, read company-wide analytics, export or schedule
  interviews for jobs not assigned to them, and add CVs to such jobs.
- POST /cv/{id}/map took the credit before checking the job and never refunded a 400/403/404.
The HR Owner keeps every right whatever view mode the web app shows: rights follow the role.
"""
import pytest
from bson import ObjectId

from tests.conftest import run


@pytest.fixture
def pool(client, db, make_user, monkeypatch):
    from app.routers import cv_router

    deleted_files = []

    async def delete_file(url):
        deleted_files.append(url)
        return True

    monkeypatch.setattr(cv_router, "delete_file_from_cloudinary", delete_file)

    company = str(ObjectId())
    owner_id, owner_h = make_user("hr_owner", company_id=company)
    member_id, member_h = make_user("hr_member", company_id=company)
    other_id, _ = make_user("hr_member", company_id=company)

    def job(assigned=()):
        jid = ObjectId()
        run(db.jobs.insert_one({"_id": jid, "company_id": company, "status": "open", "title": "Job",
                                "assigned_hr_ids": list(assigned), "jd_search_text": "python", "deleted_at": None}))
        return str(jid)

    def cv(uploaded_by, company_id=company):
        cid = ObjectId()
        run(db.cvs.insert_one({"_id": cid, "company_id": company_id, "uploaded_by_user_id": uploaded_by,
                               "file_url": f"https://res.cloudinary.com/demo/{cid}.pdf", "raw_text": "Python",
                               "candidate_info": {}, "deleted_at": None}))
        return str(cid)

    def apply(cv_id, job_id):
        run(db.applications.insert_one({"job_id": job_id, "company_id": company, "deleted_at": None,
                                        "cv_snapshot": {"cv_document_id": cv_id}}))

    def bulk(ids, headers):
        return client.post("/api/v1/cv/bulk-delete", json={"cv_ids": ids}, headers=headers)

    return {"company": company, "owner_id": owner_id, "owner_h": owner_h, "member_id": member_id,
            "member_h": member_h, "other_id": other_id, "job": job, "cv": cv, "apply": apply, "bulk": bulk,
            "deleted_files": deleted_files}


def _exists(db, cv_id):
    return run(db.cvs.find_one({"_id": ObjectId(cv_id)})) is not None


# ---------- bulk delete ----------

def test_owner_bulk_deletes_cvs_files_and_applications(pool, db):
    a, b = pool["cv"](pool["member_id"]), pool["cv"](pool["other_id"])
    pool["apply"](a, pool["job"]())

    r = pool["bulk"]([a, b, a], pool["owner_h"])

    assert r.status_code == 200, r.text
    assert r.json()["deleted_ids"] == [a, b] and r.json()["skipped"] == []
    assert not _exists(db, a) and not _exists(db, b)
    assert len(pool["deleted_files"]) == 2
    assert run(db.applications.count_documents({})) == 0


def test_member_bulk_delete_skips_what_is_not_theirs(pool, db):
    own = pool["cv"](pool["member_id"])
    colleague = pool["cv"](pool["other_id"])
    in_foreign_job = pool["cv"](pool["member_id"])
    pool["apply"](in_foreign_job, pool["job"](assigned=[pool["other_id"]]))
    in_own_job = pool["cv"](pool["member_id"])
    pool["apply"](in_own_job, pool["job"](assigned=[pool["member_id"]]))
    other_company = pool["cv"](pool["member_id"], company_id=str(ObjectId()))

    r = pool["bulk"]([own, colleague, in_foreign_job, in_own_job, other_company, "bad-id"], pool["member_h"])

    body = r.json()
    assert r.status_code == 200
    assert body["deleted_ids"] == [own, in_own_job]
    assert [s["cv_id"] for s in body["skipped"]] == [colleague, in_foreign_job, other_company, "bad-id"]
    assert _exists(db, colleague) and _exists(db, in_foreign_job) and _exists(db, other_company)
    assert run(db.applications.count_documents({"cv_snapshot.cv_document_id": in_foreign_job})) == 1


def test_bulk_delete_limits(pool):
    assert pool["bulk"]([], pool["owner_h"]).status_code == 422
    assert pool["bulk"]([str(ObjectId()) for _ in range(101)], pool["owner_h"]).status_code == 422


def test_applicant_cannot_bulk_delete(pool, client, make_user):
    cv = pool["cv"](pool["member_id"])
    _, h = make_user("applicant")

    assert pool["bulk"]([cv], h).status_code == 403


# ---------- single delete ----------

def test_member_cannot_delete_a_colleagues_cv(pool, client, db):
    cv = pool["cv"](pool["other_id"])

    r = client.delete(f"/api/v1/cv/{cv}", headers=pool["member_h"])

    assert r.status_code == 403 and _exists(db, cv)
    assert client.delete(f"/api/v1/cv/{cv}", headers=pool["owner_h"]).status_code == 200
    assert not _exists(db, cv)


def test_deleting_an_unknown_cv_is_404_not_500(pool, client):
    assert client.delete(f"/api/v1/cv/{ObjectId()}", headers=pool["owner_h"]).status_code == 404
    assert client.delete("/api/v1/cv/not-an-id", headers=pool["owner_h"]).status_code == 404


# ---------- single map: access and credits ----------

@pytest.fixture
def credits(monkeypatch):
    from app.routers import cv_router
    from app.services import nlp_engine
    from app.services.ai_scoring_service import AIScoringService

    calls = {"charged": [], "refunded": []}

    async def charge(current_user, action_type, cost):
        calls["charged"].append(cost)
        return [{"grant_id": "g", "amount": cost}]

    async def refund(current_user, parts, action_type, amount=None):
        calls["refunded"].append(parts)

    monkeypatch.setattr(cv_router, "charge_company_credits", charge)
    monkeypatch.setattr(cv_router, "refund_company_credits", refund)
    monkeypatch.setitem(nlp_engine.GLOBAL_SYSTEM_SETTINGS, "action_costs", {"HR_MAP_CV_AI_SCORE": 2})
    monkeypatch.setattr(AIScoringService, "prepare_and_score_cv", staticmethod(lambda cv, jd, text: ({"total_score": 70.0}, [])))
    return calls


def _map(client, cv_id, job_id, headers):
    return client.post(f"/api/v1/cv/{cv_id}/map", json={"job_id": job_id}, headers=headers)


def test_unassigned_member_cannot_map_and_is_not_charged(pool, client, credits, db):
    cv = pool["cv"](pool["member_id"])

    r = _map(client, cv, pool["job"](assigned=[pool["other_id"]]), pool["member_h"])

    assert r.status_code == 403
    assert credits["charged"] == [] and run(db.applications.count_documents({})) == 0


def test_assigned_member_maps_and_is_charged_once(pool, client, credits):
    cv = pool["cv"](pool["member_id"])
    job = pool["job"](assigned=[pool["member_id"]])

    assert _map(client, cv, job, pool["member_h"]).status_code == 200
    assert credits["charged"] == [2]
    assert _map(client, cv, job, pool["member_h"]).status_code == 400  # already mapped: no second charge
    assert credits["charged"] == [2]


def test_unknown_cv_or_job_is_not_charged(pool, client, credits):
    job = pool["job"]()
    assert _map(client, str(ObjectId()), job, pool["owner_h"]).status_code == 404
    assert _map(client, pool["cv"](pool["member_id"]), str(ObjectId()), pool["owner_h"]).status_code == 404
    assert credits["charged"] == []


def test_failed_scoring_is_refunded(pool, client, credits, monkeypatch):
    from app.services.ai_scoring_service import AIScoringService

    def boom(cv, jd, text):
        raise RuntimeError("scoring failed")

    monkeypatch.setattr(AIScoringService, "prepare_and_score_cv", staticmethod(boom))

    with pytest.raises(RuntimeError):
        _map(client, pool["cv"](pool["member_id"]), pool["job"](), pool["owner_h"])
    assert credits["charged"] == [2] and len(credits["refunded"]) == 1


# ---------- owner-only company actions ----------

def test_member_cannot_buy_a_plan(pool, client):
    r = client.post("/api/v1/subscriptions/checkout/hr_pro_monthly", headers=pool["member_h"])

    assert r.status_code == 403


def test_only_the_owner_reads_company_analytics(pool, client, monkeypatch):
    from app.routers import company_router

    async def analytics(company_id, days):
        return {"data": {}}

    monkeypatch.setattr(company_router.AnalyticsService, "get_company_pro_analytics", staticmethod(analytics))

    async def features(_company_id):
        return {"can_export_analytics": True}

    from app.middleware import subscription
    monkeypatch.setattr(subscription, "get_company_plan_features", features)
    url = f"/api/v1/companies/{pool['company']}/analytics"

    assert client.get(url, headers=pool["member_h"]).status_code == 403
    assert client.get(url, headers=pool["owner_h"]).status_code == 200


def test_unassigned_member_cannot_export_a_job(pool, client, monkeypatch):
    from app.middleware import subscription

    async def features(_company_id):
        return {"can_export_analytics": True}

    monkeypatch.setattr(subscription, "get_company_plan_features", features)
    job = pool["job"](assigned=[pool["other_id"]])

    assert client.get(f"/api/v1/jobs/{job}/export", headers=pool["member_h"]).status_code == 403
    assert client.get(f"/api/v1/jobs/{job}/export", headers=pool["owner_h"]).status_code == 200


def test_unassigned_member_cannot_schedule_an_interview(pool, client, db):
    job = pool["job"](assigned=[pool["other_id"]])
    app_id = ObjectId()
    run(db.applications.insert_one({"_id": app_id, "job_id": job, "company_id": pool["company"], "deleted_at": None,
                                    "cv_snapshot": {"candidate_info": {}}}))
    body = {"application_id": str(app_id), "round_name": "Vòng 1", "scheduled_time": "2026-12-20T09:00:00Z",
            "interviewers": [pool["member_id"]]}

    r = client.post("/api/v1/interviews/", json=body, headers=pool["member_h"])

    assert r.status_code == 403
    assert run(db.interviews.count_documents({})) == 0
