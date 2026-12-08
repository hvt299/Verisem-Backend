"""P3 group 1b.

- COR-16: the nightly downgrade cron edited billing-v1 fields (companies.subscription_tier),
  which nothing reads, so expired v2 subscriptions stayed "active" in the collection.
- COR-17: two route sets existed for following a company. FastAPI kept the second POST
  (save_count +1) and the first DELETE (follower_count -1, and 404 when not followed).
"""
from datetime import datetime, timedelta, timezone

from bson import ObjectId

from tests.conftest import run


# ---------- COR-16 ----------

def test_cron_expires_overdue_subscriptions_only(db):
    from app.scheduler import auto_downgrade_subscriptions

    now = datetime.now(timezone.utc)
    overdue, current, open_ended, replaced = ObjectId(), ObjectId(), ObjectId(), ObjectId()
    run(db.subscriptions.insert_many([
        {"_id": overdue, "status": "active", "period_end": now - timedelta(days=1)},
        {"_id": current, "status": "active", "period_end": now + timedelta(days=5)},
        {"_id": open_ended, "status": "active", "period_end": None},
        {"_id": replaced, "status": "replaced", "period_end": now - timedelta(days=9)},
    ]))
    company = ObjectId()
    run(db.companies.insert_one({"_id": company, "subscription_tier": "pro",
                                 "subscription_expires_at": now - timedelta(days=1)}))

    run(auto_downgrade_subscriptions())

    status = {d["_id"]: d["status"] for d in run(db.subscriptions.find({}).to_list(None))}
    assert status == {overdue: "expired", current: "active", open_ended: "active", replaced: "replaced"}
    assert run(db.companies.find_one({"_id": company}))["subscription_tier"] == "pro"  # v1 fields left alone


# ---------- COR-17 ----------

def _company(db, followers=0):
    cid = ObjectId()
    run(db.companies.insert_one({"_id": cid, "name": "ACME", "follower_count": followers, "save_count": 0,
                                 "deleted_at": None}))
    return str(cid)


def _followers(db, cid):
    return run(db.companies.find_one({"_id": ObjectId(cid)}))["follower_count"]


def test_follow_and_unfollow_use_the_same_counter(client, db, make_user):
    cid = _company(db, followers=10)
    _, h = make_user("applicant")

    assert client.post(f"/api/v1/apply/saved-companies/{cid}", headers=h).status_code == 200
    assert client.post(f"/api/v1/apply/saved-companies/{cid}", headers=h).status_code == 200  # idempotent
    assert _followers(db, cid) == 11
    assert run(db.companies.find_one({"_id": ObjectId(cid)}))["save_count"] == 0

    assert client.delete(f"/api/v1/apply/saved-companies/{cid}", headers=h).status_code == 200
    assert client.delete(f"/api/v1/apply/saved-companies/{cid}", headers=h).status_code == 200  # idempotent
    assert _followers(db, cid) == 10


def test_counter_never_goes_negative(client, db, make_user):
    cid = _company(db, followers=0)
    uid, h = make_user("applicant")
    run(db.saved_companies.insert_one({"applicant_user_id": uid, "company_id": cid, "deleted_at": None}))

    assert client.delete(f"/api/v1/apply/saved-companies/{cid}", headers=h).status_code == 200
    assert _followers(db, cid) == 0


def test_following_an_unknown_company_is_404(client, db, make_user):
    _, h = make_user("applicant")

    assert client.post(f"/api/v1/apply/saved-companies/{ObjectId()}", headers=h).status_code == 404
    assert client.post("/api/v1/apply/saved-companies/not-an-id", headers=h).status_code == 404
    assert run(db.saved_companies.count_documents({})) == 0


def test_followed_company_is_listed(client, db, make_user):
    cid = _company(db)
    _, h = make_user("applicant")
    client.post(f"/api/v1/apply/saved-companies/{cid}", headers=h)

    data = client.get("/api/v1/apply/saved-companies/list", headers=h).json()["data"]

    assert [c["name"] for c in data] == ["ACME"]


def test_only_one_route_per_method_and_path():
    from collections import Counter
    from app.main import app
    from tests.conftest import all_routes

    routes = all_routes(app)
    assert any(getattr(r, "path", "") == "/api/v1/apply/saved-companies/{company_id}" for r in routes)
    seen = Counter((m, r.path) for r in routes for m in getattr(r, "methods", ()) or ())
    assert [k for k, n in seen.items() if n > 1] == []
