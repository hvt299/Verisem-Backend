"""Buying a plan while another one is running: renewals, upgrades with the unused days taken off, plans
paid in advance, refunds of both, and plans made for one company."""
from datetime import timedelta

import pytest
from bson import ObjectId

from tests.conftest import run
from tests.test_backlog_group_2_3 import _now
from tests.test_billing_webhook import _Client

API = "/api/v1/subscriptions"
PLANS = {  # code: (tier, price, days, credits)
    "hr_free": (0, 0, 0, 0),
    "hr_growth_monthly": (1, 499000, 30, 500), "hr_growth_yearly": (1, 4790000, 365, 500),
    "hr_pro_monthly": (2, 999000, 30, 2000), "hr_pro_yearly": (2, 9590000, 365, 2000),
}


@pytest.fixture
def shop(client, db, make_user, monkeypatch):
    """A company and the plans on sale. shop.on(code, days) puts it on a plan with that many days left."""
    from app.database.config import db_instance
    monkeypatch.setattr(db_instance, "client", _Client())
    monkeypatch.setenv("ENABLE_PAYMENT_SIMULATION", "true")
    for code, (tier, price, days, credits) in PLANS.items():
        run(db.subscription_plans.insert_one({
            "plan_code": code, "name": code, "tier_level": tier, "current_price": price, "billing_cycle_days": days, "credits_granted": credits,
            "plan_type": "subscription", "target_audience": "hr", "is_active": True, "deleted_at": None, "features": {}}))
    company_id = str(run(db.companies.insert_one({"name": "Cty A", "deleted_at": None})).inserted_id)

    class Shop:
        owner_id, h = make_user("hr_owner", company_id)
        company = company_id

        def on(self, code, days):
            plan = run(db.subscription_plans.find_one({"plan_code": code}))
            run(db.subscriptions.insert_one({
                "owner_type": "company", "owner_id": company_id, "plan_id": str(plan["_id"]), "plan_code": code, "status": "active",
                "period_start": _now(days=-1), "order_ids": [], "period_end": None if days is None else _now(days=days)}))

        def paid(self, code, days, legacy=False, **sub):
            """On a plan the company paid for, `days` days before its end. legacy: only the last order is on the period."""
            tier, price, cycle, credits = PLANS[code]
            plan = run(db.subscription_plans.find_one({"plan_code": code}))
            start = _now(days=days - cycle)
            order_id = run(db.orders.insert_one({
                "order_code": f"CVR{days:08d}", "owner_type": "company", "owner_id": company_id, "status": "paid", "amount": price, "paid_amount": price, "paid_at": start,
                "plan_snapshot": {"plan_id": str(plan["_id"]), "plan_code": code, "plan_type": "subscription", "price": price, "billing_cycle_days": cycle}})).inserted_id
            doc = {"owner_type": "company", "owner_id": company_id, "plan_id": str(plan["_id"]), "plan_code": code, "status": "active",
                   "period_start": start, "period_end": _now(days=days), "order_id": str(order_id), **sub}
            if not legacy:
                doc["order_ids"] = [str(order_id)]
            sub_id = run(db.subscriptions.insert_one(doc)).inserted_id
            grant = run(db.credit_grants.insert_one({"owner_type": "company", "owner_id": company_id, "source": "subscription", "source_ref": str(sub_id),
                                                     "amount_granted": credits, "amount_remaining": credits - 1, "expires_at": _now(days=days), "created_at": start}))
            run(db.quota_transactions.insert_one({"order_id": str(order_id), "delta": credits, "grant_id": str(grant.inserted_id)}))
            return str(order_id)

        def checkout(self, code, **params):
            return client.post(f"{API}/checkout/{code}", params=params, headers=self.h)

        def pay(self, order_code):
            return client.post(f"{API}/dev/simulate-payment/{order_code}", headers=self.h)

        def quote(self, code):
            r = client.get(f"{API}/quote/{code}", headers=self.h)
            assert r.status_code == 200, r.text
            return r.json()["data"]

        def buy(self, code):
            r = self.checkout(code, expected=self.quote(code)["payable"])
            assert r.status_code == 200, r.text
            if r.json()["data"]["paid"]:
                return
            r = self.pay(r.json()["data"]["order_code"])
            assert r.status_code == 200, r.text

        def my_plan(self):
            return client.get(f"{API}/my-plan", headers=self.h).json()["data"]

        def plan(self):
            """(plan code, days left) of the running plan."""
            sub = run(db.subscriptions.find_one({"owner_id": company_id, "status": "active"}))
            return sub["plan_code"], round((sub["period_end"] - _now()) / timedelta(days=1))
    return Shop()


def test_same_plan_is_added_after_the_current_period(shop):
    shop.on("hr_pro_monthly", 12)
    shop.buy("hr_pro_monthly")
    assert shop.plan() == ("hr_pro_monthly", 42)


@pytest.mark.parametrize("current,bought,left,after", [("hr_pro_yearly", "hr_pro_monthly", 335, 365),
                                                       ("hr_pro_monthly", "hr_pro_yearly", 10, 375)])
def test_same_tier_other_cycle_keeps_the_days_left(db, shop, current, bought, left, after):
    shop.on(current, left)
    shop.buy(bought)
    assert shop.plan()[1] == after
    assert run(db.subscriptions.count_documents({})) == 1  # nothing was replaced
    grant = run(db.credit_grants.find_one({}))
    assert grant["amount_granted"] == 2000 and grant["expires_at"] == run(db.subscriptions.find_one({}))["period_end"]


@pytest.mark.parametrize("legacy", [False, True])
def test_upgrade_takes_the_unused_days_off_the_price(db, shop, legacy):
    """The example of the plan: Growth for 15 more days, then Pro: 999.000 - 249.500 = 749.500."""
    shop.paid("hr_growth_monthly", 15, legacy)
    q = shop.quote("hr_pro_monthly")
    assert (q["kind"], q["price"], q["credit"], q["payable"], q["days_left"]) == ("upgrade", 999000, 249500, 749500, 15)
    shop.buy("hr_pro_monthly")
    assert shop.plan() == ("hr_pro_monthly", 30)
    order = run(db.orders.find_one({"plan_snapshot.plan_code": "hr_pro_monthly"}))
    assert (order["price"], order["credit"], order["amount"], order["paid_amount"]) == (999000, 249500, 749500, 749500)
    # The credits of the old plan stay usable until its old end date.
    grants = run(db.credit_grants.find({}).to_list(None))
    assert sorted(g["amount_remaining"] for g in grants) == [499, 2000]
    # Moving up again counts the full value of the period, not only the money transferred.
    from app.services.domain import plan_change
    sub = run(db.subscriptions.find_one({"status": "active"}))
    assert run(plan_change.unused_value(sub, _now())) == 999000


def test_no_order_before_the_buyer_has_seen_the_price(db, shop):
    shop.paid("hr_growth_monthly", 15)
    for params in ({}, {"expected": 999000}):
        r = shop.checkout("hr_pro_monthly", **params)
        detail = r.json()["detail"]
        assert r.status_code == 409 and detail["code"] == "PLAN_QUOTE_CHANGED" and detail["quote"]["payable"] == 749500
    assert run(db.orders.count_documents({"status": "pending"})) == 0


def test_days_given_by_an_admin_have_no_value(shop):
    shop.on("hr_growth_monthly", 20)
    q = shop.quote("hr_pro_monthly")
    assert (q["credit"], q["payable"]) == (0, 999000)


def test_value_above_the_price_becomes_extra_days(db, shop):
    shop.paid("hr_growth_yearly", 335)
    q = shop.quote("hr_pro_monthly")
    unused = int(4790000 * 335 / 365) // 100 * 100
    assert q["payable"] == 0 and q["credit"] == 999000 and q["unused"] == unused
    assert q["extra_days"] == int((unused - 999000) * 30 / 999000)
    shop.buy("hr_pro_monthly")  # nothing to transfer: applied at once
    assert shop.plan() == ("hr_pro_monthly", 30 + q["extra_days"])


def test_lower_tier_is_paid_now_and_starts_when_the_plan_ends(db, shop):
    shop.paid("hr_pro_monthly", 5)
    q = shop.quote("hr_growth_monthly")
    assert (q["kind"], q["payable"]) == ("scheduled", 499000) and q["starts_at"][:16] == q["current_period_end"][:16]
    shop.buy("hr_growth_monthly")
    assert shop.plan() == ("hr_pro_monthly", 5)
    mine = shop.my_plan()
    assert mine["current_plan_code"] == "hr_pro_monthly" and mine["scheduled"]["plan_code"] == "hr_growth_monthly" and mine["scheduled"]["order_code"]
    assert run(db.credit_grants.count_documents({"amount_granted": 500})) == 0  # credits come with the start
    r = shop.checkout("hr_growth_yearly", expected=4790000)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "PLAN_ALREADY_SCHEDULED"
    # The day comes: the nightly run starts it from the day the old one ended.
    ended = _now(hours=-6)
    run(db.subscriptions.update_one({"status": "active"}, {"$set": {"period_end": ended}}))
    from app.services.domain.subscription_service import SubscriptionService
    from app.services.plan_reminders import remind_plan_expiry
    assert run(SubscriptionService.expire_overdue_subscriptions()) == 1
    sub = run(db.subscriptions.find_one({"status": "active"}))
    assert sub["plan_code"] == "hr_growth_monthly" and abs(sub["period_start"] - ended) < timedelta(seconds=1) and sub["period_end"] - sub["period_start"] == timedelta(days=30)
    assert run(db.credit_grants.find_one({"amount_granted": 500}))["expires_at"] == sub["period_end"]
    run(remind_plan_expiry())
    titles = [n["title"] for n in run(db.notifications.find({}).to_list(None))]
    assert titles == ["Gói hr_growth_monthly đã bắt đầu"]
    run(remind_plan_expiry())
    assert run(db.notifications.count_documents({})) == 1


def test_reminder_says_that_the_next_plan_is_ready(db, shop):
    shop.paid("hr_pro_monthly", 5)
    shop.buy("hr_growth_monthly")
    from app.services.plan_reminders import remind_plan_expiry
    run(remind_plan_expiry())
    note = run(db.notifications.find_one({}))
    assert "còn 7 ngày" in note["title"] and "hr_growth_monthly tự bắt đầu" in note["message"]


def test_upgrade_or_renewal_moves_the_waiting_plan(db, shop):
    shop.paid("hr_pro_monthly", 5)
    shop.buy("hr_growth_monthly")
    shop.buy("hr_pro_monthly")
    assert shop.plan() == ("hr_pro_monthly", 35) and shop.my_plan()["scheduled"]["starts_at"][:16] == shop.my_plan()["period_end"][:16]


BANK = {"bank": "MB", "number": "0123456789", "holder": "CTY A"}


def test_waiting_plan_can_be_cancelled_for_all_the_money(client, db, shop, make_user):
    shop.paid("hr_pro_monthly", 20)
    shop.buy("hr_growth_monthly")
    code = shop.my_plan()["scheduled"]["order_code"]
    run(db.orders.update_one({"order_code": code}, {"$set": {"paid_at": _now(days=-15)}}))  # after the 7 days too
    ask = lambda: client.post(f"{API}/orders/{code}/refund-request", headers=shop.h, json={"scope": "plan", "reason": "Đổi kế hoạch", "bank": BANK})
    assert ask().json()["amount"] == 499000
    assert shop.my_plan()["scheduled"] is None  # it will not start while the refund is handled
    _, admin = make_user("admin")
    assert client.post(f"/api/v1/admin/orders/{code}/refund-decline", headers=admin, json={"note": "Sai tài khoản"}).status_code == 200
    assert shop.my_plan()["scheduled"]["plan_code"] == "hr_growth_monthly"
    ask()
    r = client.post(f"/api/v1/admin/orders/{code}/refund", headers=admin, json={"scope": "plan", "amount": 499000, "note": "Đã chuyển"})
    assert r.status_code == 200, r.text
    assert shop.plan()[0] == "hr_pro_monthly" and shop.my_plan()["scheduled"] is None
    assert run(db.orders.find_one({"order_code": code}))["status"] == "refunded"


def test_refund_of_an_upgrade_gives_back_the_transfer_and_the_old_plan(client, db, shop, make_user):
    from app.services import refunds
    first = shop.paid("hr_growth_monthly", 15)
    shop.buy("hr_pro_monthly")
    assert run(refunds.quote(run(db.orders.find_one({"_id": ObjectId(first)}))))["plan"] == 0  # its value was used already
    order = run(db.orders.find_one({"plan_snapshot.plan_code": "hr_pro_monthly"}))
    assert run(refunds.quote(order)) == {"extra": 0, "plan": 749500, "full": True}
    _, admin = make_user("admin")
    r = client.post(f"/api/v1/admin/orders/{order['order_code']}/refund", headers=admin, json={"scope": "plan", "amount": 749500, "note": "Đã chuyển"})
    assert r.status_code == 200, r.text
    assert shop.plan() == ("hr_growth_monthly", 15)


@pytest.mark.parametrize("case", ["renewed", "ended", "late"])
def test_money_for_an_outdated_price_waits_for_an_admin(db, shop, make_user, case):
    make_user("admin")
    shop.paid("hr_growth_monthly", 15)
    code = shop.checkout("hr_pro_monthly", expected=749500).json()["data"]["order_code"]
    if case == "renewed":
        shop.buy("hr_growth_monthly")
    elif case == "ended":
        run(db.subscriptions.update_one({}, {"$set": {"period_end": _now(days=-1)}}))
    else:  # two days after the order has run out
        run(db.orders.update_one({"order_code": code}, {"$set": {"expires_at": _now(days=-1)}}))
        end = _now(days=13)
        run(db.subscriptions.update_one({}, {"$set": {"period_end": end}}))
        run(db.orders.update_one({"order_code": code}, {"$set": {"change.base.period_end": end}}))
    r = shop.pay(code)
    assert r.status_code == 400 and "đã nhận tiền" in r.json()["detail"]
    order = run(db.orders.find_one({"order_code": code}))
    assert order["status"] == "pending" and order["payment_issue"] == "plan_changed" and order["paid_amount"] == 749500
    from app.services import refunds
    assert run(refunds.quote(order))["extra"] == 749500
    assert run(db.subscriptions.count_documents({"plan_code": "hr_pro_monthly"})) == 0
    assert run(db.notifications.count_documents({"title": "Đơn cần xem lại"})) == 1


def test_two_open_orders_for_the_first_plan_still_add_up(shop):
    codes = [shop.checkout("hr_growth_monthly").json()["data"]["order_code"] for _ in range(2)]
    assert [shop.pay(c).status_code for c in codes] == [200, 200]
    assert shop.plan() == ("hr_growth_monthly", 60)


def test_plan_without_an_end(shop):
    shop.on("hr_growth_monthly", None)
    assert shop.quote("hr_pro_monthly")["payable"] == 999000
    r = shop.checkout("hr_growth_yearly")
    assert r.status_code == 409 and r.json()["detail"]["code"] == "PLAN_NO_END"


def test_closing_company_does_not_start_the_waiting_plan(client, db, shop):
    shop.paid("hr_pro_monthly", 5)
    shop.buy("hr_growth_monthly")
    assert "hr_growth_monthly" in client.post("/api/v1/companies/workspace/closure", headers=shop.h).json()["message"]
    run(db.subscriptions.update_one({"status": "active"}, {"$set": {"period_end": _now(days=-1)}}))
    mine = shop.my_plan()
    assert mine["current_plan_code"] == "hr_free" and mine["scheduled"]["plan_code"] == "hr_growth_monthly"
    client.delete("/api/v1/companies/workspace/closure", headers=shop.h)
    assert shop.my_plan()["current_plan_code"] == "hr_growth_monthly"


NEEDS = {"jobs": 40, "cvs": 3000, "credits": 8000, "cycle_days": 90, "note": " Tuyển mùa vụ "}


def test_custom_plan_from_request_to_payment(client, db, shop, make_user):
    ask = lambda h=shop.h, **k: client.post(f"{API}/quote-requests", headers=h, json={**NEEDS, **k})
    _, member = make_user("hr_member", shop.company)
    assert ask(member).status_code == 403
    assert ask(jobs=10).status_code == 200 and ask().status_code == 200
    assert run(db.plan_quotes.count_documents({})) == 1  # the second one replaced the first
    _, admin = make_user("admin")
    row = client.get("/api/v1/admin/plan-quotes", headers=admin).json()["data"][0]
    assert row["company_name"] == "Cty A" and row["needs"] == {**NEEDS, "note": "Tuyển mùa vụ"}
    offer = {**NEEDS, "note": "Gồm hỗ trợ riêng", "name": "Gói Cty A", "price": 2700000, "valid_until": str(_now(days=5).date())}
    url = f"/api/v1/admin/plan-quotes/{row['id']}/offer"
    assert client.post(url, headers=shop.h, json=offer).status_code == 403
    assert client.post(url, headers=admin, json={**offer, "valid_until": "2020-01-01"}).status_code == 400
    assert client.post(url, headers=admin, json=offer).status_code == 200
    mine = client.get(f"{API}/quote-requests", headers=shop.h).json()["data"][0]
    code = mine["offer"]["plan_code"]
    assert mine["status"] == "offered" and mine["offer"]["features"]["max_active_jobs"] == 40
    # Only this company sees it and can buy it.
    listed = client.get("/api/v1/admin/subscriptions/plans", headers=admin).json()
    assert [p["company_name"] for p in listed if p["plan_code"] == code] == ["Cty A"]
    assert code not in [p["plan_code"] for p in client.get(f"{API}/plans?target=hr").json()["data"]]
    other = str(run(db.companies.insert_one({"name": "Cty B", "deleted_at": None})).inserted_id)
    _, stranger = make_user("hr_owner", other)
    assert client.get(f"{API}/quote/{code}", headers=stranger).status_code == 404
    shop.paid("hr_pro_monthly", 15)
    q = shop.quote(code)
    assert (q["kind"], q["credit"], q["payable"]) == ("upgrade", 499500, 2200500)
    shop.buy(code)
    assert shop.plan() == (code, 90) and shop.my_plan()["features"]["max_cv_parses_per_month"] == 3000
    assert client.get(f"{API}/quote-requests", headers=shop.h).json()["data"][0]["status"] == "accepted"
    assert shop.quote("hr_pro_monthly")["kind"] == "scheduled"


def test_offer_has_a_last_day(client, db, shop, make_user):
    client.post(f"{API}/quote-requests", headers=shop.h, json=NEEDS)
    _, admin = make_user("admin")
    row = client.get("/api/v1/admin/plan-quotes", headers=admin).json()["data"][0]
    client.post(f"/api/v1/admin/plan-quotes/{row['id']}/offer", headers=admin, json={**NEEDS, "name": "Gói Cty A", "price": 2700000, "valid_until": str(_now(days=5).date())})
    code = client.get(f"{API}/quote-requests", headers=shop.h).json()["data"][0]["offer"]["plan_code"]
    past = {"$set": {"valid_until": _now(days=-1), "offer.valid_until": _now(days=-1)}}
    run(db.subscription_plans.update_one({"plan_code": code}, past)), run(db.plan_quotes.update_one({}, past))
    assert client.get(f"{API}/quote/{code}", headers=shop.h).status_code == 409
    assert client.get(f"{API}/quote-requests", headers=shop.h).json()["data"][0]["status"] == "expired"
    shop.on(code, 3)  # once on the plan, it can be renewed
    assert shop.quote(code)["kind"] == "renew"


def test_the_tier_of_a_plan_no_longer_sold_still_counts(db, shop):
    """The order was created before the admin removed the running plan from sale."""
    from app.services.domain.subscription_service import SubscriptionService
    shop.on("hr_pro_yearly", 100)
    run(db.subscription_plans.update_one({"plan_code": "hr_pro_yearly"}, {"$set": {"deleted_at": _now(), "is_active": False}}))
    plan = run(db.subscription_plans.find_one({"plan_code": "hr_pro_monthly"}))
    snapshot = SubscriptionService.build_plan_snapshot({**plan, "id": str(plan["_id"])})
    run(SubscriptionService._apply_plan(snapshot, "company", shop.company, "t", "x"))
    assert shop.plan()[1] == 130
    assert ObjectId.is_valid(snapshot["plan_id"])
