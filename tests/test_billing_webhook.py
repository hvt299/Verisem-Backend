"""P2-3: SePay payment webhook is authenticated (fail closed) and idempotent.

mongomock has no multi-document transactions, so the Motor session is replaced by one that
simply runs the callback; plan activation (_apply_plan) is recorded instead of executed.
"""
import pytest
from bson import ObjectId

from tests.conftest import run

URL = "/api/v1/subscriptions/webhook/sepay"
TOKEN = "test-sepay-token"
CODE = "CVRAB12CD34"


class _Session:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def with_transaction(self, fn):
        return await fn(None)


class _Client:
    async def start_session(self):
        return _Session()


@pytest.fixture
def billing(client, db, monkeypatch):
    from app.database.config import db_instance
    from app.services.domain.subscription_service import SubscriptionService

    applied = []

    async def apply_plan(cls, snapshot, owner_type, owner_id, actor_id, reason=None, order_id=None, change=None, session=None):
        applied.append(order_id)
        return "Kích hoạt gói thành công"

    monkeypatch.setenv("SEPAY_WEBHOOK_TOKEN", TOKEN)
    monkeypatch.setattr(db_instance, "client", _Client())
    monkeypatch.setattr(SubscriptionService, "_apply_plan", classmethod(apply_plan))
    order_id = ObjectId()
    run(db.orders.insert_one({"_id": order_id, "order_code": CODE, "status": "pending", "amount": 199000,
                              "owner_type": "company", "owner_id": str(ObjectId()),
                              "plan_snapshot": {"plan_code": "pro"}}))
    return {"client": client, "db": db, "applied": applied, "order_id": order_id}


def _pay(client, tx_id="9001", amount=199000, transfer_type="in", token=TOKEN):
    payload = {"id": tx_id, "transferType": transfer_type, "transferAmount": amount, "content": f"Thanh toan {CODE}"}
    return client.post(URL, json=payload, headers={"Authorization": f"Bearer {token}"})


def _order(b):
    return run(b["db"].orders.find_one({"_id": b["order_id"]}))


def test_webhook_rejects_a_wrong_token(billing):
    assert _pay(billing["client"], token="wrong").status_code == 401
    assert billing["applied"] == []


def test_webhook_is_closed_when_no_token_is_configured(billing, monkeypatch):
    monkeypatch.delenv("SEPAY_WEBHOOK_TOKEN")
    assert _pay(billing["client"], token="").status_code == 401


def test_payment_activates_the_plan_once(billing):
    r = _pay(billing["client"])
    assert r.status_code == 200, r.text
    order = _order(billing)
    assert order["status"] == "paid" and order["sepay_tx_id"] == "9001" and order["paid_amount"] == 199000
    assert billing["applied"] == [str(billing["order_id"])]


def test_the_same_transaction_delivered_twice_is_applied_once(billing):
    assert _pay(billing["client"]).status_code == 200
    r = _pay(billing["client"])  # SePay retries the same notification
    assert r.status_code == 200
    assert len(billing["applied"]) == 1


def test_a_second_transfer_for_a_paid_order_is_not_applied(billing):
    _pay(billing["client"], tx_id="9001")
    _pay(billing["client"], tx_id="9002")
    assert len(billing["applied"]) == 1
    assert _order(billing)["sepay_tx_id"] == "9001"


def test_underpayment_is_flagged_and_not_applied(billing):
    r = _pay(billing["client"], amount=100000)
    assert r.status_code == 200
    order = _order(billing)
    assert order["status"] == "pending" and order["payment_issue"] == "underpaid"
    assert billing["applied"] == []


def test_outgoing_transfers_are_ignored(billing):
    _pay(billing["client"], transfer_type="out")
    assert _order(billing)["status"] == "pending" and billing["applied"] == []


def test_mark_order_paid_twice_applies_once(billing):
    """The conditional update (status != paid) guards against two concurrent deliveries."""
    from app.services.domain.subscription_service import SubscriptionService, _format

    order = _format(_order(billing))
    first = run(SubscriptionService.mark_order_paid(order, actor_id="t", sepay_tx_id="1"))
    second = run(SubscriptionService.mark_order_paid(order, actor_id="t", sepay_tx_id="2"))
    assert first[0] is True and second[0] is False
    assert len(billing["applied"]) == 1
