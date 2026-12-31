"""S13: a yearly plan gives its credits every 30 days, 12 times, and never twice; what that does to
renewals, upgrades and refunds; and the analytics API, sold with HR Pro, asks for the plan."""
from datetime import timedelta

import pytest
from bson import ObjectId

from tests.conftest import run
from tests.test_backlog_group_2_3 import _now
from tests.test_plan_changes import shop  # noqa: F401


def _sub(db, **query):
    return run(db.subscriptions.find_one({"status": "active", **query}))


def _grants(db):
    return run(db.credit_grants.find({}).to_list(None))


def _age(db, days):
    """The running period and its orders began `days` earlier."""
    back, sub = timedelta(days=days), _sub(db)
    run(db.subscriptions.update_one({"_id": sub["_id"]}, {"$set": {
        "period_start": sub["period_start"] - back, "period_end": sub["period_end"] - back,
        "credit_schedule": [{**e, "at": e["at"] - back, "until": e["until"] - back} for e in sub["credit_schedule"]]}}))
    for g in _grants(db):
        run(db.credit_grants.update_one({"_id": g["_id"]}, {"$set": {"expires_at": g["expires_at"] - back, "created_at": g["created_at"] - back}}))
    for o in run(db.orders.find({"status": "paid"}).to_list(None)):
        run(db.orders.update_one({"_id": o["_id"]}, {"$set": {"paid_at": o["paid_at"] - back}}))


def _sweep():
    from app.services.domain.subscription_service import SubscriptionService
    return run(SubscriptionService.grant_due_credits())


def test_twelve_times_in_a_year(db, shop):  # noqa: F811
    shop.buy("hr_growth_yearly")
    sub = _sub(db)
    assert len(sub["credit_schedule"]) == 11 and [g["amount_granted"] for g in _grants(db)] == [500]
    mine = shop.my_plan()
    assert mine["credits_remaining"] == 500 and mine["credits"]["next"]["amount"] == 500
    assert _sweep() == 0  # nothing is due on the first day

    _age(db, 31)
    assert _sweep() == 1 and _sweep() == 0
    assert shop.my_plan()["credits_remaining"] == 1000  # what was left stays until the end of the year
    assert all(g["expires_at"] == _sub(db)["period_end"] for g in _grants(db))
    _age(db, 330)
    _sweep()
    assert sum(g["amount_granted"] for g in _grants(db)) == 12 * 500 and _sub(db)["credit_schedule"] == []
    assert shop.my_plan()["credits"]["next"] is None


def test_opening_the_site_gives_the_credits_that_are_due(db, shop):  # noqa: F811
    shop.buy("hr_growth_yearly")
    _age(db, 30)
    assert [shop.my_plan()["credits_remaining"] for _ in range(2)] == [1000, 1000]
    entry = run(db.quota_transactions.find_one({"reason": "PERIOD_HR_GROWTH_YEARLY"}))
    assert entry["delta"] == 500 and entry["order_id"] == str(run(db.orders.find_one({}))["_id"])


def test_two_readers_give_a_period_once(db, shop):  # noqa: F811
    from app.services.domain.subscription_service import SubscriptionService
    shop.buy("hr_growth_yearly")
    _age(db, 30)
    seen_by_both = _sub(db)
    assert [run(SubscriptionService._grant_due(dict(seen_by_both))) for _ in range(2)] == [1, 0]


def test_monthly_plan_gives_them_once(db, shop):  # noqa: F811
    shop.buy("hr_growth_monthly")
    assert _sub(db)["credit_schedule"] == [] and len(_grants(db)) == 1 and shop.my_plan()["credits"]["next"] is None


def test_custom_plan_gives_them_once_per_cycle():
    from app.services.domain.subscription_service import credit_periods
    assert credit_periods({"billing_cycle_days": 365, "company_id": "c"}, 365) == 1
    assert credit_periods({"billing_cycle_days": 365}, 365) == 12
    assert credit_periods({"billing_cycle_days": 365}, 30) == 1  # an admin gave 30 days of it
    assert credit_periods({"billing_cycle_days": 30}, 45) == 1


def test_renewal_adds_its_periods_after_the_current_ones(db, shop):  # noqa: F811
    shop.buy("hr_growth_yearly")
    first_end = _sub(db)["period_end"]
    shop.buy("hr_growth_yearly")
    schedule = _sub(db)["credit_schedule"]
    assert len(schedule) == 22 and len(_grants(db)) == 2
    assert schedule[11]["at"] == first_end + timedelta(days=30) and schedule[-1]["until"] == _sub(db)["period_end"]


def test_yearly_plan_paid_in_advance_starts_its_periods_later(db, shop):  # noqa: F811
    shop.paid("hr_pro_monthly", 5)
    shop.buy("hr_growth_yearly")
    waiting = run(db.subscriptions.find_one({"status": "scheduled"}))
    assert waiting["credit_periods"] == 12 and not waiting.get("credit_schedule")
    run(db.subscriptions.update_one({"status": "active"}, {"$set": {"period_end": _now(days=-1)}}))
    shop.my_plan()
    sub = _sub(db, plan_code="hr_growth_yearly")
    assert len(sub["credit_schedule"]) == 11 and sub["credit_schedule"][0]["at"] == sub["period_start"] + timedelta(days=30)


def test_upgrade_stops_the_periods_of_the_old_plan(db, shop):  # noqa: F811
    shop.buy("hr_growth_yearly")
    shop.buy("hr_pro_yearly")
    run(db.subscriptions.update_many({}, {"$set": {"credit_schedule.0.at": _now(days=-1)}}))
    _sweep()
    assert sorted(g["amount_granted"] for g in _grants(db)) == [500, 2000, 2000]


# ---------------------------------------------------------------- refunds

@pytest.fixture
def yearly(db, shop, make_user):  # noqa: F811
    """An applicant with a yearly plan of 290.000 ₫, 50 credits every 30 days."""
    run(db.subscription_plans.insert_one({
        "plan_code": "app_plus_yearly", "name": "Plus", "tier_level": 1, "current_price": 290000, "billing_cycle_days": 365, "credits_granted": 50,
        "plan_type": "subscription", "target_audience": "applicant", "is_active": True, "deleted_at": None, "features": {}}))
    shop.owner_id, shop.h = make_user("applicant")
    shop.buy("app_plus_yearly")
    return lambda: run(db.orders.find_one({"owner_id": shop.owner_id}))


def test_refund_counts_the_credits_still_to_come(db, yearly):
    from app.services import refunds
    assert run(refunds.quote(yearly()))["full"] is True
    _age(db, 73)  # a fifth of the year, two more periods
    _sweep()
    run(db.credit_grants.update_many({}, {"$set": {"amount_remaining": 0}}))
    assert len(_grants(db)) == 3
    value = run(refunds.quote(yearly()))
    assert value["full"] is False and value["plan"] == 290000 * 9 // 12 // 1000 * 1000  # 9 of 12 periods, less than the time left


def test_refund_takes_back_every_period(client, db, yearly, make_user):
    _age(db, 40)
    _sweep()
    order = yearly()
    r = client.post(f"/api/v1/admin/orders/{order['order_code']}/refund", json={"scope": "plan", "amount": 100000}, headers=make_user("admin")[1])
    assert r.status_code == 200, r.text
    assert [g["amount_remaining"] for g in _grants(db)] == [0, 0]
    sub = run(db.subscriptions.find_one({}))
    assert sub["status"] == "expired" and sub["credit_schedule"] == []


def test_refund_of_the_first_of_two_years(client, db, yearly, shop, make_user):  # noqa: F811
    first = yearly()
    shop.buy("app_plus_yearly")
    client.post(f"/api/v1/admin/orders/{first['order_code']}/refund", json={"scope": "plan", "amount": 100000}, headers=make_user("admin")[1])
    sub = _sub(db)
    assert len(sub["credit_schedule"]) == 11 and abs(sub["credit_schedule"][0]["at"] - _now(days=30)) < timedelta(minutes=5)
    assert abs(sub["credit_schedule"][-1]["until"] - sub["period_end"]) < timedelta(minutes=5)


# ---------------------------------------------------------------- the plans bought before

def test_script_adds_only_the_periods_to_come(db, shop):  # noqa: F811
    from scripts.start_yearly_credits import plan_schedules
    shop.on("hr_growth_yearly", 265)
    run(db.subscriptions.update_one({}, {"$set": {"period_start": _now(days=-100)}}))
    [(sub, coming)] = run(plan_schedules(db))
    assert len(coming) == 8 and coming[0]["at"] > _now() and _grants(db) == []  # days 120 to 330 of the year
    run(db.subscriptions.update_one({"_id": sub["_id"]}, {"$set": {"credit_schedule": coming}}))
    assert run(plan_schedules(db)) == [] and _sweep() == 0


def test_script_leaves_monthly_plans(db, shop):  # noqa: F811
    from scripts.start_yearly_credits import plan_schedules
    shop.on("hr_growth_monthly", 20)
    assert run(plan_schedules(db)) == []


# ---------------------------------------------------------------- analytics

@pytest.mark.parametrize("allowed", [True, False])
def test_company_analytics_asks_for_the_plan(client, db, make_user, monkeypatch, allowed):
    from app.services.domain.subscription_service import SubscriptionService

    async def features(*_args):
        return {"can_export_analytics": allowed}
    monkeypatch.setattr(SubscriptionService, "get_features", features)
    company = str(run(db.companies.insert_one({"_id": ObjectId(), "name": "Acme", "status": "verified", "deleted_at": None})).inserted_id)
    url = f"/api/v1/companies/{company}/analytics"
    assert client.get(url, headers=make_user("hr_owner", company)[1]).status_code == (200 if allowed else 403)
    assert client.get(url, headers=make_user("hr_member", company)[1]).status_code == 403
