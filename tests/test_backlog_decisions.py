"""Decisions of 31/12/2026: how long applications are kept, withdrawing consent, consent again after a
policy change, open jobs after a plan has ended, refunds, and a company leaving Verisem."""
from datetime import timedelta

import pytest
from bson import ObjectId

from tests.conftest import run
from tests.test_backlog_group_2_3 import _now, _payload, company, outbox, posting  # noqa: F401
from tests.test_backlog_ready_now import _app, _apply, an, job, member  # noqa: F401
from tests.test_backlog_ready_now import _notes
from tests.test_billing_webhook import CODE, TOKEN, _Client, _pay

API = "/api/v1"


@pytest.fixture
def erased(monkeypatch):
    """Files deleted from storage."""
    urls = []

    async def fake(url):
        urls.append(url)
    monkeypatch.setattr("app.services.storage_service.delete_file_from_cloudinary", fake)
    return urls


def _ended(status, days, keep=False, **extra):
    return {"status": status, "retention": {"keep": keep, "at": _now(days=-days - 1)},
            "status_history": [{"from_status": "new", "to_status": status, "changed_at": _now(days=-days)}], **extra}


# ---------------------------------------------------------------- retention

def test_ended_applications_are_anonymised_in_time(client, db, company, job, an, erased):  # noqa: F811
    from app.services import retention
    cv, kept_cv = ObjectId(), ObjectId()
    run(db.cvs.insert_many([
        {"_id": cv, "owner_user_id": an["id"], "file_url": "https://f/removed.pdf", "raw_text": "x", "deleted_at": _now(days=-2)},
        {"_id": kept_cv, "owner_user_id": an["id"], "file_url": "https://f/library.pdf", "raw_text": "x", "deleted_at": None}]))

    def snapshot(cv_id):
        return {"candidate_info": {"full_name": "Nguyễn Văn An", "email": "an@example.com"}, "cv_document_id": str(cv_id), "file_url": "u"}
    due = _apply(db, company, job, an["id"], **_ended("rejected", 31, cv_snapshot=snapshot(cv), notes="Gọi lại", messages=[{"text": "Chào"}],
                 ai_score={"total_score": 80, "explain": {"top_contributing_sentences": ["Nguyễn Văn An"]}}))
    library = _apply(db, company, job, an["id"], **_ended("withdrawn", 31, cv_snapshot=snapshot(kept_cv)))
    stay = [_apply(db, company, job, an["id"], **_ended("rejected", 29)), _apply(db, company, job, an["id"], **_ended("rejected", 200, keep=True)),
            _apply(db, company, job, an["id"], **_ended("hired", 400)),
            _apply(db, company, job, an["id"], **{**_ended("rejected", 400), "retention": None})]  # sent before this rule
    long_gone = _apply(db, company, job, an["id"], **_ended("rejected", 366, keep=True))
    run(db.interviews.insert_one({"application_id": due, "candidate_response": {"status": "declined", "note": "Ốm"}, "deleted_at": None}))
    round_id = str(run(db.interviews.find_one({}))["_id"])
    run(db.interview_feedbacks.insert_one({"interview_id": round_id, "strengths": "An giỏi", "concerns": "x", "rating": 4}))
    run(db.notifications.insert_one({"recipient_user_id": company["owner_id"], "title": "Đơn mới", "entity_ref": {"type": "application", "id": due}}))

    assert run(retention.sweep()) == 3 and run(retention.sweep()) == 0
    app = _app(db, due)
    assert "Nguyễn" not in str(app) and "an@example.com" not in str(app) and "Chào" not in str(app) and "Gọi" not in str(app)
    assert app["ai_score"]["total_score"] == 80 and app["status"] == "rejected"
    assert run(db.interviews.find_one({}))["candidate_response"]["note"] is None
    feedback = run(db.interview_feedbacks.find_one({}))
    assert feedback["strengths"] is None and feedback["rating"] == 4
    assert not _notes(db, company["owner_id"])
    assert erased == ["https://f/removed.pdf"]  # the CV still in the library is the applicant's
    assert "raw_text" not in run(db.cvs.find_one({"_id": cv})) and _app(db, library)["applicant_anonymized_at"]
    assert _app(db, long_gone)["applicant_anonymized_at"] and not any(_app(db, a)["applicant_anonymized_at"] for a in stay)

    # nothing more can be done with it
    assert client.patch(f"{API}/cv/applications/{due}", json={"status": "reviewing"}, headers=company["h"]).status_code in (400, 409)
    r = client.post(f"{API}/cv/applications/{due}/messages", json={"text": "Chào bạn"}, headers=company["h"])
    assert r.status_code == 409, r.text
    rows = client.get(f"{API}/cv/pool", headers=company["h"]).json()
    assert due not in str(rows)


def test_expired_counts_from_the_end_of_the_job(db, company, job, an, erased):  # noqa: F811
    from app.services import retention
    app = _app(db, _apply(db, company, job, an["id"], **_ended("expired", 1)))
    closed = {"status": "closed", "closed_at": _now(days=-31)}
    assert retention.anonymize_at(app, closed) == closed["closed_at"] + timedelta(days=30)


def test_the_applicant_changes_the_choice(client, db, company, job, an, make_user):  # noqa: F811
    app_id = _apply(db, company, job, an["id"], **_ended("rejected", 2))
    url = f"{API}/apply/applications/{app_id}/retention"
    row = client.get(f"{API}/apply/my-applications", headers=an["h"]).json()
    before = (row if isinstance(row, list) else row["data"])[0]
    assert before["retention"]["keep"] is False and before["anonymize_at"]
    r = client.put(url, json={"keep": True}, headers=an["h"])
    assert r.status_code == 200 and r.json()["anonymize_at"][:4] >= before["anonymize_at"][:4], r.text
    assert _app(db, app_id)["retention"]["keep"] is True
    assert client.put(url, json={"keep": False}, headers=make_user("applicant")[1]).status_code == 404
    ranking = client.get(f"{API}/jobs/{job}/ranking", headers=company["h"]).json()
    assert "anonymize_at" in str(ranking)


# ---------------------------------------------------------------- withdrawing consent

def test_stop_and_resume(client, db, company, member, job, an, outbox, erased):  # noqa: F811
    open_app, old = _apply(db, company, job, an["id"]), _apply(db, company, job, an["id"], **_ended("rejected", 5, keep=True))
    hired = _apply(db, company, job, an["id"], status="hired")
    run(db.talent_pools.insert_one({"company_id": company["id"], "applicant_user_id": an["id"], "deleted_at": None,
                                    "invitations": [{"job_id": job, "response": {"status": "contact_allowed", "at": _now(), "cv_id": "x"}}]}))
    assert client.post(f"{API}/auth/me/processing/stop", headers=company["h"]).status_code == 403
    r = client.post(f"{API}/auth/me/processing/stop", headers=an["h"])
    assert r.status_code == 200 and "1 đơn" in r.json()["message"], r.text
    assert _app(db, open_app)["status"] == "withdrawn" and _app(db, hired)["status"] == "hired" and not _app(db, hired).get("retention")
    assert _app(db, old)["retention"]["keep"] is False
    assert "Ứng viên rút hồ sơ" in _notes(db, member["id"])
    assert run(db.applicant_profiles.find_one({"user_id": an["id"]}))["is_searchable"] is False
    assert run(db.talent_pools.find_one({}))["invitations"][0]["response"]["status"] == "declined"

    me = client.get(f"{API}/auth/me", headers=an["h"]).json()
    assert me["processing_stopped_at"] and me["policy"] is None
    assert client.post(f"{API}/apply/jobs/{job}", json={"cv_id": str(ObjectId())}, headers=an["h"]).status_code == 403
    assert client.patch(f"{API}/auth/profile", json={"is_searchable": True}, headers=an["h"]).status_code == 403
    from app.services.job_recommendation_service import recommend
    assert run(recommend(an["id"])) == []

    url = f"{API}/auth/me/processing/resume"
    assert client.post(url, json={"purposes": ["personal_data"]}, headers=an["h"]).status_code == 400
    assert client.post(url, json={"purposes": ["personal_data", "ai_transfer_abroad"]}, headers=an["h"]).status_code == 200
    user = run(db.users.find_one({"_id": ObjectId(an["id"])}))
    assert not user.get("processing_stopped_at") and [c["granted"] for c in user["consents"]] == [False, False, True, True]


def test_erase_keeps_the_account(client, db, company, job, an, outbox, erased):  # noqa: F811
    app_id = _apply(db, company, job, an["id"])
    cv = run(db.cvs.insert_one({"owner_user_id": an["id"], "file_url": "https://f/a.pdf", "raw_text": "x", "deleted_at": None})).inserted_id
    run(db.applicant_profiles.update_one({"user_id": an["id"]}, {"$set": {"phone": "09"}}))
    r = client.post(f"{API}/auth/me/erase", headers=an["h"])
    assert r.status_code == 200, r.text
    app = _app(db, app_id)
    assert app["cv_snapshot"]["candidate_info"] == {"full_name": "Ứng viên đã xóa dữ liệu"} and app["status"] == "withdrawn"
    assert erased == ["https://f/a.pdf"] and run(db.cvs.find_one({"_id": cv}))["erased_at"]
    user = run(db.users.find_one({"_id": ObjectId(an["id"])}))
    assert user["is_active"] and user["email"] == "an@example.com" and user["processing_stopped_at"]
    assert "phone" not in run(db.applicant_profiles.find_one({"user_id": an["id"]}))


# ---------------------------------------------------------------- consent again

def test_policy_state(monkeypatch):
    from app.services import consent
    monkeypatch.setattr(consent, "TERMS_VERSION", "2027-02-01")
    monkeypatch.setattr(consent, "CONSENT_SINCE", "2027-01-01")

    def user(version, role="applicant", **extra):
        return {"role": role, "consents": [{"purpose": p, "granted": True, "version": version} for p in consent.required(role)], **extra}
    assert consent.state({"role": "applicant"})["ask"] == ["terms", "personal_data", "ai_transfer_abroad"]
    assert consent.state(user("2026-12-31", "hr_member"))["ask"] == ["terms", "personal_data"]
    assert consent.state(user("2027-01-01")) == {"notice": "2027-02-01"}
    assert consent.state(user("2027-01-01", policy_seen="2027-02-01")) is None and consent.state(user("2027-02-01")) is None
    assert consent.state({"role": "admin"}) is None and consent.state({"role": "applicant", "processing_stopped_at": 1}) is None


def test_accepting_the_policy(client, db, an):  # noqa: F811
    assert client.get(f"{API}/auth/me", headers=an["h"]).json()["policy"]["ask"]
    url = f"{API}/auth/me/consents"
    assert client.post(url, json={"purposes": ["terms"]}, headers=an["h"]).status_code == 400
    assert client.post(url, json={"purposes": ["terms", "personal_data", "ai_transfer_abroad"]}, headers=an["h"]).status_code == 200
    assert client.get(f"{API}/auth/me", headers=an["h"]).json()["policy"] is None
    assert client.post(f"{API}/auth/me/policy-seen", headers=an["h"]).status_code == 200


# ---------------------------------------------------------------- open jobs above the limit

@pytest.fixture
def five_jobs(db, company):  # noqa: F811
    """A company whose paid plan ended; the free plan allows 2 open jobs."""
    run(db.subscription_plans.insert_one({"plan_code": "hr_free", "is_active": True, "deleted_at": None, "features": {"max_active_jobs": 2}}))
    run(db.subscriptions.insert_one({"owner_type": "company", "owner_id": company["id"], "status": "expired", "period_end": _now(days=-1)}))
    ids = [ObjectId() for _ in range(5)]
    run(db.jobs.insert_many([{"_id": j, "title": f"Tin {n}", "company_id": company["id"], "status": "open", "deleted_at": None,
                              "created_at": _now(days=-10 + n)} for n, j in enumerate(ids)]))
    return [str(j) for j in ids]


def _open(db, company):  # noqa: F811
    return {j["title"] for j in run(db.jobs.find({"company_id": company["id"], "status": "open"}).to_list(None))}


def test_jobs_above_the_limit_close_after_14_days(client, db, company, member, five_jobs, outbox):  # noqa: F811
    from app.services import plan_limits
    assert run(plan_limits.sweep()) == 1 and run(plan_limits.sweep()) == 0
    assert len(_open(db, company)) == 5 and len(outbox) == 1 and "3 tin vượt hạn mức" in outbox[0]["subject"]
    grace = client.get(f"{API}/jobs/quota/active", headers=company["h"]).json()["grace"]
    assert grace["limit"] == 2 and grace["keep"] == []

    url = f"{API}/companies/workspace/kept-jobs"
    assert client.put(url, json={"job_ids": five_jobs[:1]}, headers=member["h"]).status_code == 403
    assert client.put(url, json={"job_ids": five_jobs[:3]}, headers=company["h"]).status_code == 400
    assert client.put(url, json={"job_ids": [str(ObjectId())]}, headers=company["h"]).status_code == 400
    assert client.put(url, json={"job_ids": five_jobs[:1]}, headers=company["h"]).status_code == 200

    assert run(plan_limits.sweep(_now(days=12))) == 1 and run(plan_limits.sweep(_now(days=12))) == 0  # the reminder, once
    assert len(_open(db, company)) == 5
    assert run(plan_limits.sweep(_now(days=15))) == 1
    assert _open(db, company) == {"Tin 0", "Tin 4"}  # the chosen one, then the newest
    assert not run(db.companies.find_one({})).get("job_grace")


def test_closing_enough_jobs_ends_the_grace(client, db, company, five_jobs, outbox):  # noqa: F811
    from app.services import plan_limits
    run(plan_limits.sweep())
    run(db.jobs.update_many({"title": {"$in": ["Tin 0", "Tin 1", "Tin 2"]}}, {"$set": {"status": "closed"}}))
    assert client.get(f"{API}/jobs/quota/active", headers=company["h"]).json()["grace"] is None
    run(plan_limits.sweep(_now(days=15)))
    assert _open(db, company) == {"Tin 3", "Tin 4"} and not run(db.companies.find_one({})).get("job_grace")


# ---------------------------------------------------------------- refunds

BANK = {"bank": "MB", "number": "0123456789", "holder": "NGUYEN VAN AN"}


@pytest.fixture
def order(db, an, monkeypatch):  # noqa: F811
    """An's paid plan: 100.000 ₫, 30 days, 50 credits. Returns a function that ages and uses it."""
    from app.database.config import db_instance
    from app.services.domain.subscription_service import SubscriptionService
    monkeypatch.setenv("SEPAY_WEBHOOK_TOKEN", TOKEN)
    monkeypatch.setattr(db_instance, "client", _Client())
    plan_id = run(db.subscription_plans.insert_one({"plan_code": "app_plus", "name": "Plus", "is_active": True, "features": {}})).inserted_id
    run(db.orders.insert_one({"order_code": CODE, "status": "pending", "amount": 100000, "owner_type": "applicant", "owner_id": an["id"],
                              "created_at": _now(), "plan_snapshot": {"plan_id": str(plan_id), "plan_code": "app_plus", "plan_type": "subscription",
                                                                      "billing_cycle_days": 30, "credits_granted": 50}}))
    row = run(db.orders.find_one({}))
    run(SubscriptionService.mark_order_paid({**row, "id": str(row["_id"])}, "sepay", "9001", 100000))

    def age(days, credits_left):
        run(db.orders.update_one({}, {"$set": {"paid_at": _now(days=-days)}}))
        run(db.subscriptions.update_one({}, {"$set": {"period_end": _now(days=30 - days)}}))
        run(db.credit_grants.update_one({}, {"$set": {"amount_remaining": credits_left, "expires_at": _now(days=30 - days)}}))
    return age


def _quote(db):
    from app.services import refunds
    return run(refunds.quote(run(db.orders.find_one({}))))


def test_quote(db, order):
    assert _quote(db) == {"extra": 0, "plan": 100000, "full": True}
    order(6, 49)
    assert _quote(db) == {"extra": 0, "plan": 79000, "full": False} or _quote(db)["plan"] == 80000  # 24 of 30 days left
    order(15, 10)
    assert _quote(db)["plan"] == 20000  # 10 of 50 credits left
    order(31, 50)
    assert _quote(db)["plan"] == 0
    order(15, 50)
    run(db.orders.update_one({}, {"$set": {"owner_type": "company"}}))
    assert _quote(db)["plan"] == 0


def test_refund_from_request_to_payment(client, db, an, order, make_user, outbox):  # noqa: F811
    admin_id, admin = make_user("admin")
    url, body = f"{API}/subscriptions/orders/{CODE}/refund-request", {"scope": "plan", "reason": "Mua nhầm gói", "bank": BANK}
    assert client.post(url, json={**body, "scope": "extra"}, headers=an["h"]).status_code == 400
    assert client.post(url, json=body, headers=make_user("applicant")[1]).status_code == 404
    assert client.post(url, json=body, headers=an["h"]).json()["amount"] == 100000
    assert client.post(url, json=body, headers=an["h"]).status_code == 409
    assert "Yêu cầu hoàn tiền" in _notes(db, admin_id)
    listed = client.get(f"{API}/admin/orders", params={"status": "refund_requested"}, headers=admin).json()
    assert listed["total"] == 1 and listed["data"][0]["refund_request"]["bank"] == BANK and listed["summary"]["needs_check"] == 1

    pay = f"{API}/admin/orders/{CODE}/refund"
    assert client.post(pay, json={"scope": "plan", "amount": 100001}, headers=admin).status_code == 400
    assert client.post(pay, json={"scope": "plan", "amount": 90000}, headers=an["h"]).status_code == 403
    assert client.post(pay, json={"scope": "plan", "amount": 90000, "note": "FT123"}, headers=admin).status_code == 200
    saved = run(db.orders.find_one({}))
    assert saved["status"] == "refunded" and saved["refund_request"]["status"] == "done" and "bank" not in saved["refund_request"]
    assert run(db.subscriptions.find_one({}))["status"] == "expired" and run(db.credit_grants.find_one({}))["amount_remaining"] == 0
    assert run(db.quota_transactions.find_one({"action_type": "ORDER_REFUND"}))["delta"] == -50
    assert client.post(pay, json={"scope": "plan", "amount": 1000}, headers=admin).status_code == 409
    assert client.get(f"{API}/admin/orders", headers=admin).json()["summary"]["all_time"] == {"amount": 10000, "count": 0}
    assert len(outbox) == 1 and "90.000" in outbox[0]["subject"]


def test_second_transfer_is_kept_and_paid_back(client, db, an, order, make_user, outbox):  # noqa: F811
    order(20, 5)
    _pay(client, tx_id="9002", amount=100000)
    _pay(client, tx_id="9002", amount=100000)  # delivered twice
    saved = run(db.orders.find_one({}))
    assert saved["extra_amount"] == 100000 and saved["payment_issue"] == "duplicate" and saved["sepay_tx_id"] == "9001"
    admin = make_user("admin")[1]
    assert client.post(f"{API}/admin/orders/{CODE}/refund", json={"scope": "extra", "amount": 100000}, headers=admin).status_code == 200
    saved = run(db.orders.find_one({}))
    assert saved["status"] == "paid" and saved["payment_issue"] is None and _quote(db)["extra"] == 0
    assert run(db.subscriptions.find_one({}))["status"] == "active"


def test_declined_request(client, db, an, order, make_user, outbox):  # noqa: F811
    admin = make_user("admin")[1]
    url = f"{API}/admin/orders/{CODE}/refund-decline"
    assert client.post(url, json={"note": "Không có lý do"}, headers=admin).status_code == 409
    client.post(f"{API}/subscriptions/orders/{CODE}/refund-request", json={"scope": "plan", "reason": "Mua nhầm", "bank": BANK}, headers=an["h"])
    assert client.post(url, json={"note": "Đã dùng gói"}, headers=admin).status_code == 200
    asked = client.get(f"{API}/subscriptions/orders", headers=an["h"]).json()["data"][0]["refund_request"]
    assert asked["status"] == "declined" and asked["note"] == "Đã dùng gói" and "bank" not in asked


def test_only_the_period_of_the_refunded_order_is_cut(client, db, an, order, make_user, outbox):  # noqa: F811
    run(db.subscriptions.update_one({}, {"$set": {"period_end": _now(days=60)}}))  # renewed once more
    client.post(f"{API}/admin/orders/{CODE}/refund", json={"scope": "plan", "amount": 100000}, headers=make_user("admin")[1])
    sub = run(db.subscriptions.find_one({}))
    assert sub["status"] == "active" and 28 < (sub["period_end"] - _now()).days + 1 <= 31


# ---------------------------------------------------------------- a company leaves

def test_company_leaves_and_comes_back(client, db, company, member, job, posting):  # noqa: F811
    url = f"{API}/companies/workspace/closure"
    assert client.post(url, headers=member["h"]).status_code == 403
    assert client.delete(url, headers=company["h"]).status_code == 409
    r = client.post(url, headers=company["h"])
    assert r.status_code == 200 and "1 tin" in r.json()["message"], r.text
    assert client.post(url, headers=company["h"]).status_code == 409
    assert not _open(db, company) and "Công ty ngừng dùng Verisem" in _notes(db, member["id"])
    assert client.get(f"{API}/auth/me", headers=member["h"]).json()["company_closes_at"]
    r = client.post(f"{API}/jobs", json=_payload(company["id"]), headers=member["h"])
    assert r.status_code in (400, 403, 409) and "ngừng dùng" in r.text
    run(db.subscription_plans.insert_one({"plan_code": "hr_pro", "is_active": True, "current_price": 1000, "target_audience": "hr"}))
    assert client.post(f"{API}/subscriptions/checkout/hr_pro", headers=company["h"]).status_code == 409
    assert client.delete(url, headers=company["h"]).status_code == 200
    assert client.get(f"{API}/auth/me", headers=member["h"]).json()["company_closes_at"] is None


def test_company_is_closed_then_emptied(client, db, company, member, job, an, erased):  # noqa: F811
    from app.services import company_closing
    hired = _apply(db, company, job, an["id"], status="hired")
    mine, theirs = [run(db.cvs.insert_one({"company_id": company["id"], "owner_user_id": o, "file_url": f"https://f/{n}.pdf", "raw_text": "x",
                                          "deleted_at": None})).inserted_id for n, o in (("hr", None), ("an", an["id"]))]
    run(db.orders.insert_one({"order_code": CODE, "status": "paid", "owner_type": "company", "owner_id": company["id"]}))
    other = str(ObjectId())
    run(db.companies.insert_one({"_id": ObjectId(other), "name": "Cũ", "deleted_at": _now(days=-400)}))  # deleted before this rule
    old = _apply(db, {"id": other}, job, an["id"], status="rejected")

    client.post(f"{API}/companies/workspace/closure", headers=company["h"])
    assert run(company_closing.sweep(_now(days=29))) == 0
    assert run(company_closing.sweep(_now(days=31))) == 1
    assert run(db.companies.find_one({"_id": ObjectId(company["id"])}))["deleted_at"]
    assert client.get(f"{API}/auth/me", headers=member["h"]).status_code in (401, 403)
    assert not _app(db, hired)["applicant_anonymized_at"]

    assert run(company_closing.sweep(_now(days=91))) == 1 and run(company_closing.sweep(_now(days=92))) == 0
    assert _app(db, hired)["applicant_anonymized_at"] and not _app(db, old)["applicant_anonymized_at"]
    assert erased == ["https://f/hr.pdf"] and run(db.cvs.find_one({"_id": theirs}))["raw_text"] == "x"
    assert run(db.users.find_one({"_id": ObjectId(member["id"])}))["full_name"] == "Nhân sự cũ"
    assert run(db.users.find_one({"_id": ObjectId(an["id"])}))["is_active"] and run(db.orders.count_documents({})) == 1


def test_owner_deleting_the_account_starts_the_90_days(client, db, company, job, an, erased):  # noqa: F811
    from app.services import company_closing
    app_id = _apply(db, company, job, an["id"])
    run(db.users.delete_one({"role": "hr_member"}))
    from app.core.security import CurrentUser
    from app.services.domain.auth_service import AuthService
    run(AuthService.anonymize(CurrentUser(id=company["owner_id"], email="x@y.vn", role="hr_owner", company_id=company["id"])))
    assert run(company_closing.sweep(_now(days=89))) == 0 and run(company_closing.sweep(_now(days=91))) == 1
    assert _app(db, app_id)["applicant_anonymized_at"]
