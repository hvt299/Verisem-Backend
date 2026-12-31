"""What buying a plan does while another one is running, and what it costs.

- new:       nothing is running, the plan starts now.
- renew:     the same plan, or the same tier with another cycle: added after the current period.
- upgrade:   a higher tier starts now. The unused days of the current plan are taken off the price.
- scheduled: a lower tier is paid now and starts when the current plan ends. It can be cancelled before that.
- topup:     credits only.

The unused value comes from what was paid for the running period, so a plan given by an admin has none.
When it is worth more than the new price, nothing is paid and the rest becomes extra days."""
from datetime import datetime, timedelta
from typing import List, Optional

from bson import ObjectId
from fastapi import HTTPException

from app.database.config import Collections, get_db
from app.repositories.subscription_plan_repository import SubscriptionPlanRepository
from app.services.domain.subscription_service import (ORDER_PAID, PLAN_TYPE_TOPUP, SUB_SCHEDULED, SubscriptionService, as_aware, days_left, utc_now)

NEW, RENEW, UPGRADE, SCHEDULED, TOPUP = "new", "renew", "upgrade", "scheduled", "topup"
# Plans made for one company sit above the public ones, so taking one is always an upgrade.
CUSTOM_TIER = 10
# Banks refuse very small transfers.
MIN_TRANSFER = 2000


def relation(plan: dict, current: dict) -> str:
    """How a plan relates to the running one. Both need `id` and `tier_level`."""
    tier, now_tier = plan.get("tier_level") or 0, current.get("tier_level") or 0
    if str(plan.get("id")) == str(current.get("id")):
        return RENEW
    if tier > now_tier or tier == now_tier >= CUSTOM_TIER:
        return UPGRADE
    return RENEW if tier == now_tier else SCHEDULED


async def scheduled_of(owner_type: str, owner_id: str, session=None) -> Optional[dict]:
    """The plan that is paid and waits for the current one to end."""
    return await get_db()[Collections.SUBSCRIPTIONS].find_one(
        {"owner_type": owner_type, "owner_id": owner_id, "status": SUB_SCHEDULED}, session=session)


async def orders_of(sub: dict, session=None) -> List[dict]:
    """The paid orders a running period is made of, the latest first."""
    query = {"owner_type": sub["owner_type"], "owner_id": sub["owner_id"], "status": ORDER_PAID, "plan_snapshot.plan_type": {"$ne": PLAN_TYPE_TOPUP}}
    if sub.get("order_ids") is not None:
        query["_id"] = {"$in": [ObjectId(i) for i in sub["order_ids"] if ObjectId.is_valid(i or "")]}
    else:  # older periods keep only the last order; every plan order paid since the start belongs to it
        query["paid_at"] = {"$gte": as_aware(sub["period_start"]) - timedelta(minutes=1)}
        query["change.kind"] = {"$ne": SCHEDULED}
    return await get_db()[Collections.ORDERS].find(query, session=session).sort("paid_at", -1).to_list(None)


async def unused_value(sub: dict, now: datetime, session=None) -> int:
    """Value of the days left (a started day counts), rounded down to 100 ₫."""
    left, value = days_left(sub.get("period_end"), now) or 0, 0.0
    for order in await orders_of(sub, session):
        snapshot = order.get("plan_snapshot") or {}
        cycle = (snapshot.get("billing_cycle_days") or 0) + ((order.get("change") or {}).get("extra_days") or 0)
        if left <= 0 or cycle <= 0:
            break
        days = min(left, cycle)
        value += (snapshot.get("price") or 0) * days / cycle
        left -= days
    return int(value + 1e-6) // 100 * 100


async def quote(plan: dict, owner_type: str, owner_id: str, now: Optional[datetime] = None) -> dict:
    """Price, amount taken off, amount to pay and the dates of the plan. Raises when it cannot be bought now."""
    now = now or utc_now()
    price, cycle = plan.get("current_price") or 0, plan.get("billing_cycle_days", 30) or 0
    result = {"kind": NEW, "price": price, "credit": 0, "unused": 0, "payable": price, "extra_days": 0, "starts_at": now,
              "ends_at": now + timedelta(days=cycle) if cycle else None, "days_left": None, "current_plan": None, "current_period_end": None,
              "next_plan": None, "base": None}
    if SubscriptionService.get_plan_type(plan) == PLAN_TYPE_TOPUP:
        validity = plan.get("credit_validity_days")
        return {**result, "kind": TOPUP, "ends_at": now + timedelta(days=validity) if validity else None}
    current, sub = await SubscriptionService.get_current_plan(owner_type, owner_id)
    if not sub or not current:
        return result

    end = as_aware(sub.get("period_end"))
    kind = relation(plan, current)
    waiting = await scheduled_of(owner_type, owner_id)
    result.update(kind=kind, current_plan=current.get("name"), current_period_end=end, days_left=days_left(end, now),
                  base={"sub_id": sub["id"], "period_end": end})
    if waiting:
        result["next_plan"] = waiting.get("plan_name") or waiting.get("plan_code")
    if kind in (RENEW, SCHEDULED):
        if end is None:
            raise HTTPException(status_code=409, detail={
                "code": "PLAN_NO_END", "message": f"Gói {current.get('name')} không có ngày hết hạn nên không cần gia hạn hay đặt gói khác."})
        if kind == SCHEDULED and waiting:
            raise HTTPException(status_code=409, detail={
                "code": "PLAN_ALREADY_SCHEDULED",
                "message": f"Bạn đã đặt trước gói {result['next_plan']}. Hãy hủy gói đó trước khi đặt gói khác."})
        return {**result, "starts_at": end, "ends_at": end + timedelta(days=cycle) if cycle else None}

    unused = await unused_value(sub, now) if end else 0
    credit, extra = min(unused, price), 0
    if price - credit < MIN_TRANSFER:
        credit = price
        extra = int((unused - price) * cycle / price) if price and unused > price else 0
    return {**result, "unused": unused, "credit": credit, "payable": price - credit, "extra_days": extra,
            "ends_at": now + timedelta(days=cycle + extra) if cycle else None}


def present(value: dict) -> dict:
    return {k: v for k, v in value.items() if k != "base"}


async def still_valid(order: dict, session=None) -> bool:
    """The money has come: is the order still what the buyer agreed to? If not, an admin looks at it."""
    change, now = order.get("change"), utc_now()
    if not change or change["kind"] == TOPUP:
        return True
    owner = (order["owner_type"], order["owner_id"])
    active, base = await SubscriptionService.get_active_subscription(*owner, session=session), change.get("base")
    if change["kind"] == SCHEDULED and await scheduled_of(*owner, session=session):
        return False
    same = active is None and base is None or bool(
        active and base and active["id"] == base["sub_id"] and as_aware(active.get("period_end")) == as_aware(base.get("period_end")))
    if same:
        if change["kind"] == UPGRADE and now > as_aware(order["expires_at"]):  # paid late: the days have run on
            return await unused_value(active, now, session) == change["unused"]
        return True
    if change["credit"] or change["kind"] in (UPGRADE, SCHEDULED):
        return False
    if not active:
        return True
    running = await SubscriptionPlanRepository.get_by_id(active["plan_id"], include_deleted=True) or {}
    snapshot = order["plan_snapshot"]
    return relation({"id": snapshot["plan_id"], "tier_level": snapshot.get("tier_level")}, {"id": active["plan_id"], "tier_level": running.get("tier_level")}) == RENEW
