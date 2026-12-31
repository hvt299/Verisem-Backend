"""A plan made for one company (phase 1: the admin sets the price).

The HR Owner says what is needed; the admin answers with a plan only that company can see, a price and a
last day to accept. The Owner buys it like any other plan. `plan_quotes`: {company_id, needs, status:
new | offered | accepted | declined, offer: {plan_id, valid_until, note}}. A company has one open request:
sending another replaces it."""
import secrets
from datetime import date, datetime, time, timezone
from typing import List, Literal, Optional

from bson import ObjectId
from fastapi import BackgroundTasks, HTTPException
from pydantic import BaseModel, Field

from app.database.config import Collections, get_db
from app.repositories.subscription_plan_repository import SubscriptionPlanRepository
from app.repositories.user_repository import UserRepository
from app.schemas.common_schema import AuditAction, UserRole
from app.services.application_workflow import VN_TZ
from app.services.audit_service import log_action
from app.services.domain.plan_change import CUSTOM_TIER
from app.services.domain.subscription_service import SubscriptionService, as_aware
from app.services.email_service import email_language, send_plain_email
from app.services.notify import notify, notify_admins

Cycle = Literal[30, 90, 180, 365]


class QuoteNeeds(BaseModel):
    jobs: int = Field(..., ge=1, le=1000, description="Số tin cùng mở")
    cvs: int = Field(..., ge=1, le=100000, description="Số CV mỗi tháng")
    credits: int = Field(0, ge=0, le=1000000, description="Credit AI mỗi kỳ")
    cycle_days: Cycle = 30
    note: str = Field("", max_length=1000)


class QuoteOffer(QuoteNeeds):
    name: str = Field(..., min_length=3, max_length=80)
    price: int = Field(..., ge=10000, le=10_000_000_000)
    valid_until: date


def _quotes():
    return get_db()[Collections.PLAN_QUOTES]


async def _present(rows: List[dict]) -> List[dict]:
    ids = [ObjectId(r["offer"]["plan_id"]) for r in rows if r.get("offer")]
    plans = {p["id"]: p for p in await SubscriptionPlanRepository.find_many({"_id": {"$in": ids}}, limit=0, include_deleted=True)} if ids else {}
    out, now = [], datetime.now(timezone.utc)
    for row in rows:
        offer = row.get("offer")
        plan = plans.get(offer["plan_id"]) if offer else None
        status = "expired" if row["status"] == "offered" and as_aware(offer["valid_until"]) <= now else row["status"]
        out.append({
            "id": str(row["_id"]), "company_id": row["company_id"], "status": status, "needs": row["needs"], "created_at": as_aware(row["created_at"]),
            "note": row.get("answer_note"),
            "offer": {**{k: plan.get(k) for k in ("plan_code", "name", "current_price", "billing_cycle_days", "features", "display_features")},
                      "valid_until": as_aware(offer["valid_until"])} if plan else None})
    return out


async def ask(user, needs: QuoteNeeds) -> dict:
    if user.role != UserRole.HR_OWNER.value or not user.company_id:
        raise HTTPException(status_code=403, detail="Chỉ HR Owner mới được yêu cầu báo giá cho công ty")
    now = datetime.now(timezone.utc)
    body = {**needs.model_dump(), "note": needs.note.strip()}
    result = await _quotes().find_one_and_update(
        {"company_id": user.company_id, "status": "new"},
        {"$set": {"needs": body, "user_id": user.id, "created_at": now}, "$setOnInsert": {"company_id": user.company_id, "status": "new"}},
        upsert=True, return_document=True)
    company = await get_db()[Collections.COMPANIES].find_one({"_id": ObjectId(user.company_id)}, {"name": 1}) or {}
    await notify_admins("Yêu cầu báo giá gói riêng", f"{company.get('name') or 'Công ty'}: {needs.jobs} tin, {needs.cvs} CV mỗi tháng, {needs.credits} credit.",
                        "/admin/subscriptions?tab=quotes", entity={"type": "plan_quote", "id": str(result["_id"])})
    return {"status": "success", "message": "Đã gửi yêu cầu. Verisem trả lời trong 2 ngày làm việc, bạn sẽ nhận thông báo và email."}


async def of_company(user) -> List[dict]:
    if user.role != UserRole.HR_OWNER.value or not user.company_id:
        return []
    return await _present(await _quotes().find({"company_id": user.company_id}).sort("created_at", -1).to_list(10))


async def list_all(status: Optional[str]) -> List[dict]:
    rows = await _present(await _quotes().find({"status": status} if status else {}).sort("created_at", -1).to_list(200))
    ids = [ObjectId(r["company_id"]) for r in rows if ObjectId.is_valid(r["company_id"])]
    names = {str(c["_id"]): c.get("name") for c in await get_db()[Collections.COMPANIES].find({"_id": {"$in": ids}}, {"name": 1}).to_list(None)}
    plans = {}
    for company_id in {r["company_id"] for r in rows}:
        plan, _ = await SubscriptionService.get_current_plan("company", company_id)
        plans[company_id] = (plan or {}).get("name")
    return [{**r, "company_name": names.get(r["company_id"]), "current_plan": plans.get(r["company_id"])} for r in rows]


async def _open(quote_id: str) -> dict:
    row = await _quotes().find_one({"_id": ObjectId(quote_id)}) if ObjectId.is_valid(quote_id) else None
    if not row:
        raise HTTPException(status_code=404, detail="Không tìm thấy yêu cầu báo giá")
    if row["status"] not in ("new", "offered"):
        raise HTTPException(status_code=409, detail="Yêu cầu này đã được xử lý")
    return row


async def _tell(company_id: str, vi: tuple, en: tuple, mails: BackgroundTasks) -> None:
    for user in await UserRepository.find_many({"company_id": company_id, "role": UserRole.HR_OWNER.value, "is_active": {"$ne": False}}, limit=0):
        await notify([user["id"]], *vi, "/hr/billing")
        if user.get("email"):
            lang = email_language(user)
            send_plain_email(mails, user["email"], user.get("full_name") or user["email"], *(en if lang == "en" else vi), "/hr/billing",
                             "View the offer" if lang == "en" else "Xem báo giá", lang)


def _number(value: int) -> str:
    return f"{value:,}".replace(",", ".")


async def offer(quote_id: str, admin, payload: QuoteOffer, mails: BackgroundTasks) -> dict:
    """Create (or replace) the plan of this company."""
    row, now = await _open(quote_id), datetime.now(timezone.utc)
    until = datetime.combine(payload.valid_until, time(23, 59, 59), VN_TZ).astimezone(timezone.utc)
    if until <= now:
        raise HTTPException(status_code=400, detail="Hạn chấp nhận phải từ hôm nay trở đi")
    # Everything the highest public plan has, with the agreed numbers.
    base = await SubscriptionPlanRepository.find_many({"target_audience": "hr", "company_id": None, "plan_type": {"$ne": "topup"}}, sort=[("tier_level", -1)], limit=1)
    features = {**(base[0].get("features") or {} if base else {}), "max_active_jobs": payload.jobs, "max_cv_parses_per_month": payload.cvs,
                "monthly_ai_credits": payload.credits}
    plan_id = str(await SubscriptionPlanRepository.create({
        "plan_code": f"hr_custom_{secrets.token_hex(4)}", "name": payload.name.strip(), "description": None, "badge": None, "display_order": 0,
        "tier_level": CUSTOM_TIER, "target_audience": "hr", "plan_type": "subscription", "company_id": row["company_id"], "valid_until": until,
        "credits_granted": payload.credits, "credit_validity_days": None, "original_price": payload.price, "current_price": payload.price,
        "currency": "VND", "billing_cycle_days": payload.cycle_days, "features": features, "is_active": True, "created_at": now, "updated_at": now,
        "display_features": [f"{_number(payload.jobs)} tin mở cùng lúc", f"{_number(payload.cvs)} CV mỗi tháng", f"{_number(payload.credits)} credit AI mỗi kỳ",
                             "Đủ chức năng của gói cao nhất"]}))
    if row.get("offer"):  # an earlier offer can no longer be accepted
        await SubscriptionPlanRepository.update(row["offer"]["plan_id"], {"is_active": False, "updated_at": now})
    await _quotes().update_one({"_id": row["_id"]}, {"$set": {
        "status": "offered", "offer": {"plan_id": plan_id, "valid_until": until}, "answer_note": payload.note.strip() or None, "answered_at": now}})
    await log_action(actor_id=admin.id, actor_role=admin.role, action=AuditAction.PLAN_CREATED, target_type="subscription_plan", target_id=plan_id,
                     note=f"Báo giá gói riêng cho công ty {row['company_id']}: {payload.price} ₫")
    day, price = f"{payload.valid_until:%d/%m/%Y}", f"{_number(payload.price)} ₫"
    await _tell(row["company_id"], (f"Verisem đã báo giá gói {payload.name.strip()}", f"Giá {price} cho {payload.cycle_days} ngày. Báo giá có hiệu lực tới hết ngày {day}."),
                (f"Your offer for {payload.name.strip()} is ready", f"{price} for {payload.cycle_days} days. The offer is valid until {day}."), mails)
    return {"status": "success", "message": "Đã gửi báo giá cho công ty"}


async def decline(quote_id: str, admin, note: str, mails: BackgroundTasks) -> dict:
    row = await _open(quote_id)
    if row.get("offer"):
        await SubscriptionPlanRepository.update(row["offer"]["plan_id"], {"is_active": False})
    await _quotes().update_one({"_id": row["_id"]}, {"$set": {"status": "declined", "answer_note": note, "answered_at": datetime.now(timezone.utc)}})
    await log_action(actor_id=admin.id, actor_role=admin.role, action=AuditAction.PLAN_UPDATED, target_type="company", target_id=row["company_id"], note=f"Từ chối báo giá gói riêng: {note}")
    await _tell(row["company_id"], ("Yêu cầu báo giá không được chấp nhận", f"Lý do: {note}"), ("Your request for an offer was declined", f"Reason: {note}"), mails)
    return {"status": "success", "message": "Đã từ chối yêu cầu"}


async def assert_still_offered(plan: dict, owner_type: str, owner_id: str) -> None:
    """The first purchase must come before the last day of the offer; a company on the plan can renew it."""
    until = as_aware(plan.get("valid_until"))
    if until and until <= datetime.now(timezone.utc):
        sub = await SubscriptionService.get_active_subscription(owner_type, owner_id)
        if not sub or sub["plan_id"] != str(plan["id"]):
            raise HTTPException(status_code=409, detail="Báo giá này đã hết hạn. Hãy gửi yêu cầu báo giá mới.")


async def mark_accepted(plan_id: str) -> None:
    await _quotes().update_one({"offer.plan_id": str(plan_id), "status": "offered"}, {"$set": {"status": "accepted"}})
