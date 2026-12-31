"""Refunds. The money is paid back by hand (bank transfer) by an admin within 30 days; this module says
how much, records it, and takes back what the order gave.

What can be paid back on one order:
- "extra": money received above the price, a second transfer, or a transfer for an order that could
  not be applied. Always in full; the plan stays.
- "plan": the price. In full within 7 days when no credit of the order was used. Later, an applicant
  gets the unused part (the lower of the time left and the credits left) and a company gets nothing.
  The plan and the credits of the order end. Credits already used are never paid back.
  A plan paid in advance that has not started is paid back in full at any time: asking for it cancels
  the plan. For an upgrade only the money transferred is paid back; the plan it replaced runs again
  until its own end date. An order whose unused days were taken off an upgrade is not paid back again.
The admin may pay another amount than the suggested one, up to what was received."""
from datetime import datetime, timedelta, timezone
from typing import Optional

from bson import ObjectId
from fastapi import BackgroundTasks, HTTPException

from app.database.config import Collections, db_instance, get_db
from app.repositories.user_repository import UserRepository
from app.schemas.common_schema import AuditAction, UserRole
from app.services.audit_service import log_action
from app.services.domain.subscription_service import (ORDER_PAID, ORDER_REFUNDED, OWNER_COMPANY, PLAN_TYPE_TOPUP, SUB_ACTIVE, SUB_CANCELLED,
                                                      SUB_EXPIRED, SUB_REPLACED, SUB_SCHEDULED,
                                                      SubscriptionService, as_aware)
from app.services.email_service import email_language, send_plain_email
from app.services.notify import notify, notify_admins

FULL_REFUND = timedelta(days=7)


def _money(value) -> str:
    return f"{int(value):,}".replace(",", ".") + " ₫"


async def _grants_of(order: dict, session=None) -> list:
    """The credits this order gave: once, or every 30 days for a yearly plan. The oldest first."""
    db = get_db()
    entries = await db[Collections.QUOTA_TRANSACTIONS].find({"order_id": str(order["_id"]), "delta": {"$gt": 0}}, session=session).to_list(None)
    ids = [ObjectId(e["grant_id"]) for e in entries if ObjectId.is_valid(e.get("grant_id") or "")]
    return await db[Collections.CREDIT_GRANTS].find({"_id": {"$in": ids}}, session=session).sort("created_at", 1).to_list(None) if ids else []


async def _subscription_of(order: dict, grant: Optional[dict], session=None) -> Optional[dict]:
    snapshot = order.get("plan_snapshot") or {}
    if snapshot.get("plan_type") == PLAN_TYPE_TOPUP:
        return None
    subs = get_db()[Collections.SUBSCRIPTIONS]
    ref = (grant or {}).get("source_ref")
    if ObjectId.is_valid(ref or ""):
        return await subs.find_one({"_id": ObjectId(ref)}, session=session)
    return await subs.find_one({"order_id": str(order["_id"])}, session=session) or await subs.find_one(
        {"owner_type": order["owner_type"], "owner_id": order["owner_id"], "plan_id": snapshot.get("plan_id"), "status": SUB_ACTIVE}, session=session)


def _days_of(order: dict) -> int:
    """Days the order added."""
    return ((order.get("plan_snapshot") or {}).get("billing_cycle_days") or 0) + ((order.get("change") or {}).get("extra_days") or 0)


async def _set_waiting(order: dict, before: str, after: str) -> None:
    """A plan paid in advance is given up while its refund is handled, and waits again if that is declined."""
    await get_db()[Collections.SUBSCRIPTIONS].update_one({"order_id": str(order["_id"]), "status": before}, {"$set": {"status": after}})


async def quote(order: dict, now: Optional[datetime] = None) -> dict:
    """{"extra": amount, "plan": amount, "full": bool}: what the policy pays back today."""
    now = now or datetime.now(timezone.utc)
    received, back = (order.get("paid_amount") or 0) + (order.get("extra_amount") or 0), order.get("refunded_amount") or 0
    if order.get("status") != ORDER_PAID:  # not applied, or already refunded: whatever is left
        return {"extra": max(received - back, 0), "plan": 0, "full": False}
    price = order.get("amount") or 0
    extra = max(received - price - back, 0)
    grants, snapshot = await _grants_of(order), order.get("plan_snapshot") or {}
    grant = grants[0] if grants else None
    sub = await _subscription_of(order, grant)
    if sub and sub.get("status") in (SUB_SCHEDULED, SUB_CANCELLED):
        return {"extra": extra, "plan": price, "full": True}
    if sub and sub.get("status") == SUB_REPLACED and sub.get("credited"):
        return {"extra": extra, "plan": 0, "full": False}
    untouched = all(g["amount_remaining"] >= g["amount_granted"] for g in grants)
    paid_at = as_aware(order.get("paid_at"))
    if untouched and paid_at and now - paid_at <= FULL_REFUND:
        return {"extra": extra, "plan": price, "full": True}
    if order.get("owner_type") == OWNER_COMPANY:
        return {"extra": extra, "plan": 0, "full": False}
    left = 1.0
    if grant and grant["amount_granted"]:
        expires = as_aware(grant.get("expires_at"))
        # A yearly plan: the credits of the periods to come are not used either.
        coming = sum(e["amount"] for e in (sub or {}).get("credit_schedule") or [] if e.get("order_id") == str(order["_id"]))
        left = 0.0 if expires and expires <= now else (
            (sum(g["amount_remaining"] for g in grants) + coming) / (sum(g["amount_granted"] for g in grants) + coming))
    if snapshot.get("plan_type") != PLAN_TYPE_TOPUP:
        cycle = _days_of(order)
        end = as_aware((grant or {}).get("expires_at") or (sub or {}).get("period_end"))
        if not sub or sub.get("status") != SUB_ACTIVE:
            left = 0.0
        elif cycle and end:
            left = min(left, max((end - now) / timedelta(days=cycle), 0.0))
    elif not grant:
        left = 0.0
    return {"extra": extra, "plan": int(price * min(left, 1.0)) // 1000 * 1000, "full": False}


async def request(order_code: str, user, scope: str, reason: str, bank: dict) -> dict:
    owner_type, owner_id = SubscriptionService.resolve_owner(user)
    if user.role == UserRole.HR_MEMBER.value:
        raise HTTPException(status_code=403, detail="Chỉ HR Owner mới được yêu cầu hoàn tiền")
    orders = get_db()[Collections.ORDERS]
    order = await orders.find_one({"order_code": order_code.upper(), "owner_type": owner_type, "owner_id": owner_id})
    if not order:
        raise HTTPException(status_code=404, detail="Không tìm thấy đơn hàng")
    amount = (await quote(order))[scope]
    if amount <= 0:
        raise HTTPException(status_code=400, detail="Đơn này không còn khoản nào được hoàn theo Điều khoản. Cần trao đổi thêm, hãy gửi yêu cầu hỗ trợ.")
    result = await orders.update_one({"_id": order["_id"], "refund_request.status": {"$ne": "pending"}}, {"$set": {"refund_request": {
        "status": "pending", "scope": scope, "reason": reason, "bank": bank, "amount": amount, "at": datetime.now(timezone.utc), "by": user.id}}})
    if not result.modified_count:
        raise HTTPException(status_code=409, detail="Đơn này đã có yêu cầu hoàn tiền đang chờ")
    if scope == "plan":
        await _set_waiting(order, SUB_SCHEDULED, SUB_CANCELLED)
    await notify_admins("Yêu cầu hoàn tiền", f"Đơn {order['order_code']}: {_money(amount)}. Lý do: {reason[:200]}", "/admin/orders",
                        entity={"type": "order", "id": str(order["_id"])})
    return {"status": "success", "amount": amount, "message": f"Đã gửi yêu cầu hoàn {_money(amount)}. Verisem trả lời trong 2 ngày làm việc và chuyển tiền trong 30 ngày."}


async def _tell_owner(order: dict, vi: tuple, en: tuple, mails: BackgroundTasks) -> None:
    company = order["owner_type"] == OWNER_COMPANY
    query = {"company_id": order["owner_id"], "role": UserRole.HR_OWNER.value} if company else {"_id": ObjectId(order["owner_id"])}
    path = "/hr/billing" if company else "/applicant/billing"
    for user in await UserRepository.find_many({**query, "is_active": {"$ne": False}}, limit=0):
        await notify([user["id"]], *vi, path)
        if user.get("email"):
            lang = email_language(user)
            send_plain_email(mails, user["email"], user.get("full_name") or user["email"], *(en if lang == "en" else vi), path,
                             "View orders" if lang == "en" else "Xem đơn hàng", lang)


async def _order(order_code: str) -> dict:
    order = await get_db()[Collections.ORDERS].find_one({"order_code": order_code.upper()})
    if not order:
        raise HTTPException(status_code=404, detail="Không tìm thấy đơn hàng")
    return order


async def _take_back(order: dict, admin_id: str, session) -> None:
    """End the period and the credits that the order gave."""
    db, now = get_db(), datetime.now(timezone.utc)
    grants, order_id = await _grants_of(order, session), str(order["_id"])
    sub = await _subscription_of(order, grants[0] if grants else None, session)
    if sub and sub.get("status") == SUB_ACTIVE:
        cycle, end = _days_of(order), as_aware(sub.get("period_end"))
        end = end - timedelta(days=cycle) if cycle and end else now
        coming = sub.get("credit_schedule") or []
        ended = max((as_aware(e["until"]) for e in coming if e.get("order_id") == order_id), default=None)
        back = timedelta(days=cycle)  # the periods paid by a later order move up with it
        schedule = [{**e, "at": as_aware(e["at"]) - back, "until": as_aware(e["until"]) - back} if ended and as_aware(e["until"]) > ended else e
                    for e in coming if e.get("order_id") != order_id]
        await db[Collections.SUBSCRIPTIONS].update_one({"_id": sub["_id"]}, {"$set": {
            "period_end": max(end, now), "status": SUB_ACTIVE if end > now else SUB_EXPIRED, "credit_schedule": schedule, "updated_at": now}}, session=session)
        if end <= now and ObjectId.is_valid(sub.get("replaces") or ""):  # an upgrade is undone: the plan before it runs on
            await db[Collections.SUBSCRIPTIONS].update_one(
                {"_id": ObjectId(sub["replaces"]), "status": SUB_REPLACED, "$or": [{"period_end": None}, {"period_end": {"$gt": now}}]},
                {"$set": {"status": SUB_ACTIVE, "credited": False, "updated_at": now}}, session=session)
    elif sub and sub.get("status") == SUB_SCHEDULED:
        await db[Collections.SUBSCRIPTIONS].update_one({"_id": sub["_id"]}, {"$set": {"status": SUB_CANCELLED, "updated_at": now}}, session=session)
    for grant in (g for g in grants if g["amount_remaining"] > 0):
        await db[Collections.CREDIT_GRANTS].update_one({"_id": grant["_id"]}, {"$set": {"amount_remaining": 0}}, session=session)
        balance = await SubscriptionService.get_balance(order["owner_type"], order["owner_id"], session=session)
        await SubscriptionService._record_ledger(order["owner_type"], order["owner_id"], admin_id, -grant["amount_remaining"], "ORDER_REFUND",
                                                 balance, grant_id=str(grant["_id"]), order_id=str(order["_id"]), session=session)


async def refund(order_code: str, admin, scope: str, amount: int, note: str, mails: BackgroundTasks) -> dict:
    """Record a transfer the admin has made back to the customer."""
    order = await _order(order_code)
    back = order.get("refunded_amount") or 0
    if scope == "plan" and order.get("status") != ORDER_PAID:
        raise HTTPException(status_code=409, detail="Đơn này không có gói đang áp dụng để hoàn")
    if amount > (order.get("paid_amount") or 0) + (order.get("extra_amount") or 0) - back:
        raise HTTPException(status_code=400, detail="Số tiền hoàn lớn hơn số tiền còn lại đã nhận của đơn")
    now = datetime.now(timezone.utc)
    changes = {"refunded_amount": back + amount, "payment_issue": None}
    if scope == "plan" or order.get("status") != ORDER_PAID:
        changes["status"] = ORDER_REFUNDED
    asked = order.get("refund_request")
    if asked:  # the bank account was needed for this transfer only
        changes["refund_request"] = {**{k: v for k, v in asked.items() if k != "bank"}, "status": "done", "note": note, "answered_at": now}

    async def _txn(session):
        result = await get_db()[Collections.ORDERS].update_one(
            {"_id": order["_id"], "status": order["status"], "refunded_amount": order.get("refunded_amount")},
            {"$set": changes, "$push": {"refunds": {"scope": scope, "amount": amount, "note": note, "at": now, "by": admin.id}}}, session=session)
        if not result.modified_count:
            raise HTTPException(status_code=409, detail="Đơn vừa thay đổi. Hãy tải lại trang.")
        if scope == "plan":
            await _take_back(order, admin.id, session)

    async with await db_instance.client.start_session() as session:
        await session.with_transaction(_txn)
    await log_action(actor_id=admin.id, actor_role=admin.role, action=AuditAction.ORDER_REFUNDED, target_type="order", target_id=str(order["_id"]),
                     after_state={"scope": scope, "amount": amount}, note=note)
    ended = scope == "plan"
    await _tell_owner(order, (f"Đã hoàn {_money(amount)} cho đơn {order['order_code']}", "Tiền đã được chuyển về tài khoản bạn cung cấp."
                              + (" Gói và credit chưa dùng của đơn này đã kết thúc." if ended else "")),
                      (f"{_money(amount)} refunded for order {order['order_code']}", "The money was sent to the bank account you gave."
                       + (" The plan and the unused credits of this order have ended." if ended else "")), mails)
    return {"status": "success", "message": f"Đã ghi nhận hoàn {_money(amount)}"}


async def decline(order_code: str, admin, note: str, mails: BackgroundTasks) -> dict:
    order = await _order(order_code)
    result = await get_db()[Collections.ORDERS].update_one({"_id": order["_id"], "refund_request.status": "pending"}, {
        "$set": {"refund_request.status": "declined", "refund_request.note": note, "refund_request.answered_at": datetime.now(timezone.utc)},
        "$unset": {"refund_request.bank": ""}})
    if not result.modified_count:
        raise HTTPException(status_code=409, detail="Đơn này không có yêu cầu hoàn tiền đang chờ")
    if order["refund_request"].get("scope") == "plan" and not await get_db()[Collections.SUBSCRIPTIONS].find_one(
            {"owner_type": order["owner_type"], "owner_id": order["owner_id"], "status": SUB_SCHEDULED}):
        await _set_waiting(order, SUB_CANCELLED, SUB_SCHEDULED)
    await log_action(actor_id=admin.id, actor_role=admin.role, action=AuditAction.ORDER_REFUNDED, target_type="order", target_id=str(order["_id"]),
                     note=f"Từ chối: {note}")
    await _tell_owner(order, (f"Yêu cầu hoàn tiền đơn {order['order_code']} không được chấp nhận", f"Lý do: {note}"),
                      (f"The refund of order {order['order_code']} was declined", f"Reason: {note}"), mails)
    return {"status": "success", "message": "Đã từ chối yêu cầu hoàn tiền"}
