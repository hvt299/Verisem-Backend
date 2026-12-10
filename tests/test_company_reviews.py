"""P3 (decided 06/12): company reviews. Only a candidate whose application to the company reached
the interview or got a result may review; one review per candidate, shown anonymously; the Owner
may reply but not delete; an Admin hides a reported review; the company's avg_rating /
review_count always come from the visible reviews (the seed had made-up ratings)."""
from datetime import datetime, timezone

import pytest
from bson import ObjectId

from tests.conftest import run

API = "/api/v1/company-reviews"


@pytest.fixture
def company(db, make_user):
    oid = ObjectId()
    cid = str(oid)
    run(db.companies.insert_one({"_id": oid, "name": "Công ty A", "status": "verified", "avg_rating": 4.9,
                                 "review_count": 37, "deleted_at": None}))
    owner_id, owner_h = make_user("hr_owner", company_id=cid)
    return {"id": cid, "owner_h": owner_h}


def _apply(db, uid, company_id, status, history=()):
    run(db.applications.insert_one({"applicant_user_id": uid, "company_id": company_id, "job_id": "j", "status": status,
                                    "status_history": [{"to_status": s} for s in history], "deleted_at": None,
                                    "applied_at": datetime.now(timezone.utc)}))


def _company(db, cid):
    return run(db.companies.find_one({"_id": ObjectId(cid)}))


def test_only_candidates_who_reached_the_interview_or_a_result_may_review(company, client, db, make_user):
    cid = company["id"]
    body = {"rating": 4, "comment": "Quy trình rõ ràng, phản hồi nhanh"}

    stranger, stranger_h = make_user("applicant")
    assert client.get(f"{API}/company/{cid}/me", headers=stranger_h).json()["eligible"] is False
    assert client.put(f"{API}/company/{cid}/me", json=body, headers=stranger_h).status_code == 403

    waiting, waiting_h = make_user("applicant")
    _apply(db, waiting, cid, "reviewing")
    assert client.put(f"{API}/company/{cid}/me", json=body, headers=waiting_h).status_code == 403

    quit_early, quit_early_h = make_user("applicant")
    _apply(db, quit_early, cid, "withdrawn", history=["reviewing", "withdrawn"])
    assert client.put(f"{API}/company/{cid}/me", json=body, headers=quit_early_h).status_code == 403

    _, hr_h = make_user("hr_member", company_id=cid)
    assert client.put(f"{API}/company/{cid}/me", json=body, headers=hr_h).status_code == 403

    for status, history in [("interview", ()), ("rejected", ()), ("withdrawn", ("reviewing", "interview", "withdrawn"))]:
        uid, h = make_user("applicant")
        _apply(db, uid, cid, status, history)
        assert client.get(f"{API}/company/{cid}/me", headers=h).json()["eligible"] is True
        assert client.put(f"{API}/company/{cid}/me", json=body, headers=h).status_code == 200, status


def test_one_review_per_candidate_and_the_rating_is_recomputed(company, client, db, make_user):
    cid = company["id"]
    a, a_h = make_user("applicant")
    b, b_h = make_user("applicant")
    _apply(db, a, cid, "hired")
    _apply(db, b, cid, "interview")

    client.put(f"{API}/company/{cid}/me", json={"rating": 5}, headers=a_h)
    client.put(f"{API}/company/{cid}/me", json={"rating": 2, "comment": "Hẹn lịch rồi đổi liên tục"}, headers=b_h)
    client.put(f"{API}/company/{cid}/me", json={"rating": 4}, headers=a_h)  # edit, not a second review
    assert run(db.company_reviews.count_documents({"company_id": cid})) == 2
    doc = _company(db, cid)
    assert (doc["avg_rating"], doc["review_count"]) == (3.0, 2)  # the seed's 4.9 / 37 is gone

    assert client.delete(f"{API}/company/{cid}/me", headers=b_h).status_code == 200
    doc = _company(db, cid)
    assert (doc["avg_rating"], doc["review_count"]) == (4.0, 1)


def test_public_list_is_anonymous(company, client, db, make_user):
    cid = company["id"]
    a, a_h = make_user("applicant", full_name="Nguyễn Văn A")
    _apply(db, a, cid, "offered")
    client.put(f"{API}/company/{cid}/me", json={"rating": 5, "comment": "Rất chuyên nghiệp"}, headers=a_h)

    public = client.get(f"{API}/company/{cid}").json()
    assert public["summary"] == {"avg_rating": 5.0, "review_count": 1,
                                 "distribution": {"1": 0, "2": 0, "3": 0, "4": 0, "5": 1}}
    text = str(public)
    assert a not in text and "Nguyễn Văn A" not in text and public["data"][0]["is_mine"] is False
    assert client.get(f"{API}/company/{cid}", headers=a_h).json()["data"][0]["is_mine"] is True


def test_only_the_owner_replies_and_hr_cannot_remove_a_review(company, client, db, make_user):
    cid = company["id"]
    a, a_h = make_user("applicant")
    _apply(db, a, cid, "rejected")
    client.put(f"{API}/company/{cid}/me", json={"rating": 1, "comment": "Không báo kết quả"}, headers=a_h)
    rid = client.get(f"{API}/company/{cid}").json()["data"][0]["id"]

    _, member_h = make_user("hr_member", company_id=cid)
    assert client.put(f"{API}/{rid}/reply", json={"content": "x"}, headers=member_h).status_code == 403
    _, other_owner_h = make_user("hr_owner", company_id=str(ObjectId()))
    assert client.put(f"{API}/{rid}/reply", json={"content": "x"}, headers=other_owner_h).status_code == 404

    r = client.put(f"{API}/{rid}/reply", json={"content": "Xin lỗi bạn, chúng tôi sẽ cải thiện"}, headers=company["owner_h"])
    assert r.status_code == 200
    assert client.get(f"{API}/company/{cid}").json()["data"][0]["reply"]["content"] == "Xin lỗi bạn, chúng tôi sẽ cải thiện"
    assert client.delete(f"{API}/company/{cid}/me", headers=company["owner_h"]).status_code == 403
    assert client.patch(f"{API}/{rid}/hide", json={"reason": "x"}, headers=company["owner_h"]).status_code == 403


def test_a_reported_review_is_hidden_by_the_admin(company, client, db, make_user):
    cid = company["id"]
    a, a_h = make_user("applicant")
    _apply(db, a, cid, "interview")
    client.put(f"{API}/company/{cid}/me", json={"rating": 1, "comment": "Nội dung xúc phạm"}, headers=a_h)
    rid = client.get(f"{API}/company/{cid}").json()["data"][0]["id"]

    r = client.post("/api/v1/system/reports", json={"target_type": "review", "target_id": rid, "reason": "Xúc phạm",
                                                    "description": "Đánh giá dùng lời lẽ xúc phạm", "reporter_email": "x@example.com"})
    assert r.status_code == 200, r.text
    _, admin_h = make_user("admin")
    listed = client.get("/api/v1/admin/reports", headers=admin_h).json()["data"]
    assert listed[0]["target_title"] == "Đánh giá 1★ về Công ty A" and listed[0]["target_company_id"] == cid

    assert client.patch(f"{API}/{rid}/hide", json={"reason": "Xúc phạm"}, headers=admin_h).status_code == 200
    assert client.get(f"{API}/company/{cid}").json()["data"] == []
    doc = _company(db, cid)
    assert (doc["avg_rating"], doc["review_count"]) == (0.0, 0)


def test_deleting_the_account_removes_the_review(company, client, db, make_user, monkeypatch):
    from app.services import storage_service as storage

    async def fake_delete(url):
        return True
    monkeypatch.setattr(storage, "delete_file_from_cloudinary", fake_delete)
    cid = company["id"]
    a, a_h = make_user("applicant")
    run(db.applicant_profiles.insert_one({"user_id": a, "deleted_at": None}))
    _apply(db, a, cid, "hired")
    client.put(f"{API}/company/{cid}/me", json={"rating": 5}, headers=a_h)
    assert _company(db, cid)["review_count"] == 1

    assert client.delete("/api/v1/auth/me/anonymize", headers=a_h).status_code == 200
    assert client.get(f"{API}/company/{cid}").json()["data"] == []
    assert _company(db, cid)["review_count"] == 0
