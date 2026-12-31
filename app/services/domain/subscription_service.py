import logging
import math
import re
import secrets
import string
from datetime import datetime, timezone, timedelta
from typing import Optional, Tuple, List, Dict, Any

from bson import ObjectId
from fastapi import HTTPException
from pymongo.errors import DuplicateKeyError

from app.core.security import CurrentUser
from app.database.config import Collections, db_instance, get_db
from app.schemas.common_schema import UserRole
from app.repositories.subscription_plan_repository import SubscriptionPlanRepository

logger = logging.getLogger(__name__)

OWNER_COMPANY = "company"
OWNER_APPLICANT = "applicant"

PLAN_TYPE_SUBSCRIPTION = "subscription"
PLAN_TYPE_TOPUP = "topup"

ORDER_PENDING = "pending"
ORDER_PAID = "paid"
ORDER_CANCELLED = "cancelled"
ORDER_EXPIRED = "expired"
ORDER_REFUNDED = "refunded"

SUB_ACTIVE = "active"
SUB_EXPIRED = "expired"
SUB_REPLACED = "replaced"
SUB_SCHEDULED = "scheduled"  # paid, starts when the current plan ends
SUB_CANCELLED = "cancelled"  # scheduled, then given up before it started

ORDER_CODE_PREFIX = "CVR"
ORDER_CODE_ALPHABET = string.ascii_uppercase + string.digits
ORDER_CODE_PATTERN = re.compile(r"CVR[A-Z0-9]{8}")
ORDER_TTL_MINUTES = 15
CREDIT_PERIOD_DAYS = 30

FREE_PLAN_CODES = {OWNER_COMPANY: "hr_free", OWNER_APPLICANT: "app_free"}

# Fallback cuối cùng phòng hờ DB bị xóa nhầm gói Free
FALLBACK_FREE_FEATURES = {
    OWNER_COMPANY: {
        "max_active_jobs": 1,
        "max_job_edits": 5,
        "max_rescores_per_job": 2,
        "monthly_ai_credits": 0,
        "max_cv_parses_per_month": 20,
        "can_use_reverse_matching": False,
        "can_set_hot_job": False,
        "can_export_analytics": False,
        "can_customize_ai_weights": False,
    },
    OWNER_APPLICANT: {
        "max_cv_uploads": 2,
        "max_cover_letters_uploads": 2,
        "max_job_applies_per_day": 5,
        "max_self_scores_per_day": 3,
        "ai_credits": 0,
        "has_pro_badge": False,
        "can_use_ai_cv_review": False,
    },
}

PLAN_CHANGED = "Gói của bạn đã thay đổi sau khi tạo đơn. Verisem đã nhận tiền và sẽ liên hệ trong 2 ngày làm việc."


class InsufficientCreditsError(Exception):
    pass


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def as_aware(value) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value


def days_left(period_end: Optional[datetime], now: Optional[datetime] = None) -> Optional[int]:
    """Days left, a started day counts as one. None: no end."""
    if period_end is None:
        return None
    return max(math.ceil((as_aware(period_end) - (now or utc_now())) / timedelta(days=1)), 0)


def credit_periods(snapshot: dict, days: int) -> int:
    """How many times a purchase gives its credits: a yearly plan gives them every 30 days, 12 times.
    A plan made for one company gives them once per cycle, as its offer says."""
    if snapshot.get("company_id") or (snapshot.get("billing_cycle_days") or 0) < 2 * CREDIT_PERIOD_DAYS:
        return 1
    return max(days // CREDIT_PERIOD_DAYS, 1)


def credit_schedule(credits: int, start: datetime, end: Optional[datetime], periods: int, ref: Optional[str]) -> List[dict]:
    """The credits still to come, kept on the subscription. The first period is granted at once. All of
    them can be used until the paid period ends. `ref` is the order (or the subscription, when an admin gave the plan)."""
    if credits <= 0 or end is None:
        return []
    return [{"id": f"{ref}:{k}", "order_id": ref if ObjectId.is_valid(ref or "") else None, "amount": credits, "at": start + timedelta(days=CREDIT_PERIOD_DAYS * k), "until": end}
            for k in range(1, periods)]


def _owner_query(owner_type: str, owner_id: str) -> dict:
    return {"owner_type": owner_type, "owner_id": owner_id}


def _active_grant_query(owner_type: str, owner_id: str, now: datetime) -> dict:
    return {
        **_owner_query(owner_type, owner_id),
        "amount_remaining": {"$gt": 0},
        "$or": [{"expires_at": None}, {"expires_at": {"$gt": now}}],
    }


def _format(doc: Optional[dict]) -> Optional[dict]:
    if doc and "_id" in doc:
        doc["id"] = str(doc.pop("_id"))
    return doc


class SubscriptionService:
    # ==========================================
    # PLAN HELPERS
    # ==========================================
    @staticmethod
    def get_plan_type(plan: dict) -> str:
        if plan.get("plan_type"):
            return plan["plan_type"]
        # Gói cũ chưa migrate: suy ra từ chu kỳ & giá
        if plan.get("billing_cycle_days", 30) == 0 and plan.get("current_price", 0) > 0:
            return PLAN_TYPE_TOPUP
        return PLAN_TYPE_SUBSCRIPTION

    @staticmethod
    def get_plan_credits(plan: dict) -> int:
        if plan.get("credits_granted") is not None:
            return int(plan["credits_granted"])
        features = plan.get("features", {}) or {}
        return int(features.get("monthly_ai_credits", features.get("ai_credits", 0)) or 0)

    @staticmethod
    def owner_type_for_audience(target_audience: str) -> str:
        return OWNER_COMPANY if target_audience == "hr" else OWNER_APPLICANT

    @staticmethod
    def resolve_owner(current_user: CurrentUser) -> Tuple[str, str]:
        if current_user.role in [UserRole.HR_OWNER.value, UserRole.HR_MEMBER.value]:
            if not current_user.company_id:
                raise HTTPException(status_code=400, detail="Tài khoản HR chưa thuộc công ty nào")
            return OWNER_COMPANY, current_user.company_id
        if current_user.role == UserRole.APPLICANT.value:
            return OWNER_APPLICANT, current_user.id
        raise HTTPException(status_code=403, detail="Tài khoản này không sử dụng gói cước")

    @classmethod
    def build_plan_snapshot(cls, plan: dict) -> dict:
        return {
            "plan_id": str(plan.get("id")),
            "plan_code": plan.get("plan_code"),
            "name": plan.get("name"),
            "plan_type": cls.get_plan_type(plan),
            "target_audience": plan.get("target_audience"),
            "tier_level": plan.get("tier_level", 0),
            "price": plan.get("current_price", 0),
            "billing_cycle_days": plan.get("billing_cycle_days", 30),
            "credits_granted": cls.get_plan_credits(plan),
            "credit_validity_days": plan.get("credit_validity_days"),
            "company_id": plan.get("company_id"),  # a plan made for one company
        }

    @staticmethod
    async def get_free_plan(owner_type: str) -> Optional[dict]:
        return await SubscriptionPlanRepository.find_one({"plan_code": FREE_PLAN_CODES[owner_type], "is_active": True})

    # ==========================================
    # SUBSCRIPTIONS
    # ==========================================
    @classmethod
    async def get_active_subscription(cls, owner_type: str, owner_id: str, session=None) -> Optional[dict]:
        db = get_db()
        sub = await db[Collections.SUBSCRIPTIONS].find_one(
            {**_owner_query(owner_type, owner_id), "status": SUB_ACTIVE}, session=session
        )
        if sub:
            period_end = as_aware(sub.get("period_end"))
            if not period_end or period_end > utc_now():
                if any(as_aware(e["at"]) <= utc_now() for e in sub.get("credit_schedule") or []):
                    await cls._grant_due(sub, session)
                return _format(sub)
            await db[Collections.SUBSCRIPTIONS].update_one(
                {"_id": sub["_id"], "status": SUB_ACTIVE},
                {"$set": {"status": SUB_EXPIRED, "updated_at": utc_now()}},
                session=session,
            )
        return await cls._start_scheduled(owner_type, owner_id, session)

    @classmethod
    async def _grant_due(cls, sub: dict, session=None) -> int:
        """Give the credits whose 30-day period has begun. Taking an entry off the list and granting it
        happen in one transaction, so two readers or two schedulers never give it twice."""
        async def _txn(s):
            subs, now, given = get_db()[Collections.SUBSCRIPTIONS], utc_now(), 0
            for entry in sorted(sub.get("credit_schedule") or [], key=lambda e: as_aware(e["at"])):
                if as_aware(entry["at"]) > now:
                    break
                taken = await subs.update_one({"_id": sub["_id"], "status": SUB_ACTIVE, "credit_schedule.id": entry["id"]},
                                              {"$pull": {"credit_schedule": {"id": entry["id"]}}}, session=s)
                if taken.modified_count and as_aware(entry["until"]) > now:
                    await cls.grant_credits(sub["owner_type"], sub["owner_id"], entry["amount"], source="subscription", actor_id="system",
                                            reason=f"PERIOD_{sub['plan_code'].upper()}", source_ref=str(sub["_id"]), expires_at=as_aware(entry["until"]),
                                            order_id=entry.get("order_id"), session=s)
                    given += 1
            return given

        if session is not None:
            return await _txn(session)
        async with await db_instance.client.start_session() as own:
            return await own.with_transaction(_txn)

    @classmethod
    async def grant_due_credits(cls) -> int:
        """Daily sweep, for the owners who have not opened the site since their period began."""
        given = 0
        due = {"status": SUB_ACTIVE, "credit_schedule.at": {"$lte": utc_now()}}
        for sub in await get_db()[Collections.SUBSCRIPTIONS].find(due).to_list(None):
            try:
                given += await cls._grant_due(sub)
            except Exception:
                logger.exception("Could not give the credits of subscription %s", sub["_id"])
        return given

    @classmethod
    async def _start_scheduled(cls, owner_type: str, owner_id: str, session=None) -> Optional[dict]:
        """No plan is running: start the one that was paid in advance, from the day the last one ended."""
        subs, owner = get_db()[Collections.SUBSCRIPTIONS], _owner_query(owner_type, owner_id)
        waiting = await subs.find_one({**owner, "status": SUB_SCHEDULED}, session=session)
        if not waiting:
            return None
        if owner_type == OWNER_COMPANY:
            from app.services.company_closing import is_closing
            if await is_closing(owner_id):  # nothing more is used up; the order can be refunded
                return None
        if session is None:
            async with await db_instance.client.start_session() as own:
                return await own.with_transaction(lambda s: cls._start(waiting, s))
        return await cls._start(waiting, session)

    @classmethod
    async def _start(cls, waiting: dict, session) -> Optional[dict]:
        subs, owner_type, owner_id = get_db()[Collections.SUBSCRIPTIONS], waiting["owner_type"], waiting["owner_id"]
        owner = _owner_query(owner_type, owner_id)
        now, cycle = utc_now(), waiting.get("cycle_days") or 0
        last = await subs.find_one({**owner, "status": SUB_EXPIRED}, sort=[("period_end", -1)], session=session)
        start = min(as_aware((last or {}).get("period_end")) or now, now)
        if cycle and start + timedelta(days=cycle) <= now:
            start = now
        end = start + timedelta(days=cycle) if cycle else None
        credits = int(waiting.get("credits_granted") or 0)
        schedule = credit_schedule(credits, start, end, waiting.get("credit_periods") or 1, waiting.get("order_id"))
        started = await subs.update_one({"_id": waiting["_id"], "status": SUB_SCHEDULED}, {"$set": {
            "status": SUB_ACTIVE, "period_start": start, "period_end": end, "credit_schedule": schedule, "updated_at": now, "started_notice": "due"}}, session=session)
        if not started.modified_count:
            return None
        await cls.grant_credits(owner_type, owner_id, credits, source="subscription", actor_id="system",
                                reason=f"PURCHASE_{waiting['plan_code'].upper()}", source_ref=str(waiting["_id"]), expires_at=end,
                                order_id=waiting.get("order_id"), session=session)
        return _format({**waiting, "status": SUB_ACTIVE, "period_start": start, "period_end": end, "credit_schedule": schedule})

    @staticmethod
    async def expire_overdue_subscriptions() -> int:
        """Mark every active subscription whose period has ended as expired (nightly cron, COR-16).
        get_active_subscription() does the same lazily for one owner; this keeps the
        collection right for owners nobody reads (admin charts, reports)."""
        db = get_db()
        now = utc_now()
        result = await db[Collections.SUBSCRIPTIONS].update_many(
            {"status": SUB_ACTIVE, "period_end": {"$ne": None, "$lte": now}},
            {"$set": {"status": SUB_EXPIRED, "updated_at": now}},
        )
        # The plans paid in advance take over.
        for waiting in await db[Collections.SUBSCRIPTIONS].find({"status": SUB_SCHEDULED}, {"owner_type": 1, "owner_id": 1}).to_list(None):
            try:
                await SubscriptionService.get_active_subscription(waiting["owner_type"], waiting["owner_id"])
            except Exception:
                logger.exception("Could not start the scheduled plan %s", waiting["_id"])
        return result.modified_count

    @classmethod
    async def get_current_plan(cls, owner_type: str, owner_id: str) -> Tuple[Optional[dict], Optional[dict]]:
        """Trả về (plan, subscription). Không có subscription active → gói Free."""
        sub = await cls.get_active_subscription(owner_type, owner_id)
        if sub:
            plan = await SubscriptionPlanRepository.get_by_id(sub["plan_id"])
            if plan:
                return plan, sub
        return await cls.get_free_plan(owner_type), None

    @classmethod
    async def get_features(cls, owner_type: str, owner_id: str) -> dict:
        plan, _ = await cls.get_current_plan(owner_type, owner_id)
        if plan:
            return plan.get("features", {}) or {}
        return dict(FALLBACK_FREE_FEATURES[owner_type])

    @staticmethod
    async def _tier_of(sub: dict) -> int:
        """Tier of the plan a subscription is on, also when that plan is no longer sold."""
        plan = await SubscriptionPlanRepository.get_by_id(sub.get("plan_id"), include_deleted=True)
        return (plan or {}).get("tier_level", 0) or 0

    # ==========================================
    # CREDITS
    # ==========================================
    @staticmethod
    def _sort_grants_for_consume(grants: List[dict]) -> List[dict]:
        # Hết hạn sớm nhất dùng trước, grant không hết hạn (None) dùng sau cùng
        far_future = datetime.max.replace(tzinfo=timezone.utc)
        return sorted(grants, key=lambda g: (as_aware(g.get("expires_at")) or far_future, as_aware(g.get("created_at")) or far_future))

    @staticmethod
    async def get_balance(owner_type: str, owner_id: str, session=None) -> int:
        db = get_db()
        result = await db[Collections.CREDIT_GRANTS].aggregate(
            [
                {"$match": _active_grant_query(owner_type, owner_id, utc_now())},
                {"$group": {"_id": None, "total": {"$sum": "$amount_remaining"}}},
            ],
            session=session,
        ).to_list(length=1)
        return int(result[0]["total"]) if result else 0

    @classmethod
    async def get_credit_breakdown(cls, owner_type: str, owner_id: str) -> List[dict]:
        db = get_db()
        grants = await db[Collections.CREDIT_GRANTS].find(_active_grant_query(owner_type, owner_id, utc_now())).to_list(length=200)
        return [
            {
                "grant_id": str(g["_id"]),
                "source": g.get("source"),
                "remaining": g.get("amount_remaining", 0),
                "expires_at": as_aware(g.get("expires_at")),
            }
            for g in cls._sort_grants_for_consume(grants)
        ]

    @staticmethod
    async def _record_ledger(
        owner_type: str, owner_id: str, actor_id: str, delta: int, reason: str, balance_after: int,
        grant_id: Optional[str] = None, order_id: Optional[str] = None, session=None,
    ):
        db = get_db()
        await db[Collections.QUOTA_TRANSACTIONS].insert_one(
            {
                "owner_type": owner_type,
                "owner_id": owner_id,
                "actor_id": actor_id,
                "delta": delta,
                "reason": reason,
                "grant_id": grant_id,
                "order_id": order_id,
                "balance_after": balance_after,
                # Các field cũ giữ lại để FE (BillingLedger) và dữ liệu cũ vẫn đọc được
                "company_id": owner_id if owner_type == OWNER_COMPANY else None,
                "user_id": actor_id if owner_type == OWNER_COMPANY else owner_id,
                "action_type": reason,
                "credit_cost": -delta,
                "created_at": utc_now(),
            },
            session=session,
        )

    @classmethod
    async def grant_credits(
        cls, owner_type: str, owner_id: str, amount: int, source: str, actor_id: str, reason: str,
        source_ref: Optional[str] = None, expires_at: Optional[datetime] = None,
        order_id: Optional[str] = None, session=None,
    ) -> Optional[str]:
        if amount <= 0:
            return None
        db = get_db()
        result = await db[Collections.CREDIT_GRANTS].insert_one(
            {
                **_owner_query(owner_type, owner_id),
                "source": source,
                "source_ref": source_ref,
                "amount_granted": amount,
                "amount_remaining": amount,
                "expires_at": expires_at,
                "created_at": utc_now(),
            },
            session=session,
        )
        grant_id = str(result.inserted_id)
        balance_after = await cls.get_balance(owner_type, owner_id, session=session)
        await cls._record_ledger(owner_type, owner_id, actor_id, amount, reason, balance_after,
                                 grant_id=grant_id, order_id=order_id, session=session)
        return grant_id

    @classmethod
    async def grant_free_credits(cls, owner_type: str, owner_id: str):
        """Tặng credit của gói Free khi tạo tài khoản / công ty mới."""
        free_plan = await cls.get_free_plan(owner_type)
        if not free_plan:
            return
        await cls.grant_credits(owner_type, owner_id, cls.get_plan_credits(free_plan), source="free",
                                actor_id="system", reason="FREE_PLAN_CREDITS")

    @classmethod
    async def consume_credits(cls, owner_type: str, owner_id: str, actor_id: str, cost: int, reason: str) -> Optional[List[dict]]:
        """
        Trừ credit (ưu tiên grant sắp hết hạn). Chạy trong Mongo transaction.
        Trả về danh sách phần đã trừ [{grant_id, amount}] để có thể refund, hoặc None nếu không đủ credit.
        """
        if cost <= 0:
            return []

        async def _txn(session):
            db = get_db()
            grants = await db[Collections.CREDIT_GRANTS].find(
                _active_grant_query(owner_type, owner_id, utc_now()), session=session
            ).to_list(length=200)

            if sum(g.get("amount_remaining", 0) for g in grants) < cost:
                raise InsufficientCreditsError()

            parts, need = [], cost
            for g in cls._sort_grants_for_consume(grants):
                if need <= 0:
                    break
                take = min(need, g.get("amount_remaining", 0))
                result = await db[Collections.CREDIT_GRANTS].update_one(
                    {"_id": g["_id"], "amount_remaining": {"$gte": take}},
                    {"$inc": {"amount_remaining": -take}},
                    session=session,
                )
                if result.modified_count == 0:
                    raise InsufficientCreditsError()
                parts.append({"grant_id": str(g["_id"]), "amount": take})
                need -= take

            balance_after = await cls.get_balance(owner_type, owner_id, session=session)
            await cls._record_ledger(owner_type, owner_id, actor_id, -cost, reason, balance_after,
                                     grant_id=parts[0]["grant_id"] if len(parts) == 1 else None, session=session)
            return parts

        try:
            async with await db_instance.client.start_session() as session:
                return await session.with_transaction(_txn)
        except InsufficientCreditsError:
            return None

    @classmethod
    async def refund_credits(cls, owner_type: str, owner_id: str, actor_id: str, parts: List[dict],
                             reason: str = "REFUND", amount: Optional[int] = None):
        """
        Hoàn lại credit vào đúng các grant đã trừ (VD: gọi AI thất bại).
        `amount` để hoàn một phần (hoàn ngược từ grant trừ sau cùng), bỏ trống = hoàn toàn bộ.
        """
        if amount is not None:
            remaining, partial = amount, []
            for p in reversed(parts or []):
                if remaining <= 0:
                    break
                take = min(remaining, p["amount"])
                partial.append({"grant_id": p["grant_id"], "amount": take})
                remaining -= take
            parts = partial

        total = sum(p["amount"] for p in parts or [])
        if total <= 0:
            return

        async def _txn(session):
            db = get_db()
            for p in parts:
                await db[Collections.CREDIT_GRANTS].update_one(
                    {"_id": ObjectId(p["grant_id"])}, {"$inc": {"amount_remaining": p["amount"]}}, session=session
                )
            balance_after = await cls.get_balance(owner_type, owner_id, session=session)
            await cls._record_ledger(owner_type, owner_id, actor_id, total, reason, balance_after, session=session)

        async with await db_instance.client.start_session() as session:
            await session.with_transaction(_txn)

    # ==========================================
    # ÁP DỤNG GÓI (dùng chung cho Webhook / Giả lập / Admin)
    # ==========================================
    @classmethod
    async def _apply_plan(
        cls, snapshot: dict, owner_type: str, owner_id: str, actor_id: str, reason: str,
        order_id: Optional[str] = None, cycle_days_override: Optional[int] = None,
        topup_source: str = "topup", change: Optional[dict] = None, session=None,
    ) -> str:
        from app.services.domain import plan_change
        db, change = get_db(), change or {}
        now = utc_now()
        credits = int(snapshot.get("credits_granted") or 0)

        # Gói lẻ: chỉ cộng credit, KHÔNG đụng tới gói thuê bao đang dùng
        if snapshot["plan_type"] == PLAN_TYPE_TOPUP:
            validity = snapshot.get("credit_validity_days")
            expires_at = now + timedelta(days=validity) if validity else None
            await cls.grant_credits(owner_type, owner_id, credits, source=topup_source, actor_id=actor_id,
                                    reason=reason, source_ref=order_id, expires_at=expires_at,
                                    order_id=order_id, session=session)
            return f"Đã cộng {credits} credit từ gói {snapshot['plan_code']}"

        cycle_days = cycle_days_override if cycle_days_override is not None else snapshot.get("billing_cycle_days", 30)
        periods = credit_periods(snapshot, cycle_days + (change.get("extra_days") or 0))
        active = await cls.get_active_subscription(owner_type, owner_id, session=session)

        if change.get("kind") == plan_change.SCHEDULED and active:
            await db[Collections.SUBSCRIPTIONS].insert_one({
                **_owner_query(owner_type, owner_id), "plan_id": snapshot["plan_id"], "plan_code": snapshot["plan_code"],
                "plan_name": snapshot.get("name"), "order_id": order_id, "order_ids": [order_id], "status": SUB_SCHEDULED,
                "cycle_days": cycle_days, "credits_granted": credits, "credit_periods": periods, "period_start": None, "period_end": None, "created_at": now}, session=session)
            return f"Đã đặt trước gói {snapshot['plan_code']}"

        if active and plan_change.relation(
                {"id": snapshot["plan_id"], "tier_level": snapshot.get("tier_level")},
                {"id": active.get("plan_id"), "tier_level": await cls._tier_of(active)}) == plan_change.RENEW:
            # Gia hạn: cộng dồn từ period_end cũ. Cùng cấp nhưng khác kỳ (năm/tháng) cũng nối vào, không mất ngày.
            old_end = as_aware(active.get("period_end"))
            new_end = None if (cycle_days == 0 or old_end is None) else old_end + timedelta(days=cycle_days)
            orders = active.get("order_ids")
            if orders is None:
                orders = [str(o["_id"]) for o in await plan_change.orders_of(active, session) if str(o["_id"]) != order_id]
            orders = orders + [order_id] if order_id else orders
            # Read again: the credits that were due may just have been taken off the list.
            kept = ((await db[Collections.SUBSCRIPTIONS].find_one({"_id": ObjectId(active["id"])}, session=session)) or {}).get("credit_schedule") or []
            ref = order_id or f"{active['id']}-{now:%Y%m%d%H%M%S}"
            await db[Collections.SUBSCRIPTIONS].update_one(
                {"_id": ObjectId(active["id"])},
                {"$set": {"period_end": new_end, "order_id": order_id, "order_ids": orders, "updated_at": now,
                          "credit_schedule": kept + credit_schedule(credits, old_end or now, new_end, periods, ref)}},
                session=session,
            )
            sub_id, period_end, message = active["id"], new_end, f"Gia hạn thành công gói {snapshot['plan_code']}"
        else:
            if active:
                await db[Collections.SUBSCRIPTIONS].update_one(
                    {"_id": ObjectId(active["id"])},
                    # credited: its unused days were taken off the new price, so its orders are not refunded again
                    {"$set": {"status": SUB_REPLACED, "credited": bool(change.get("credit")), "updated_at": now}},
                    session=session,
                )
            period_end = None if cycle_days == 0 else now + timedelta(days=cycle_days + (change.get("extra_days") or 0))
            ref = order_id or f"{owner_id}-{now:%Y%m%d%H%M%S}"
            result = await db[Collections.SUBSCRIPTIONS].insert_one(
                {
                    **_owner_query(owner_type, owner_id),
                    "plan_id": snapshot["plan_id"],
                    "plan_code": snapshot["plan_code"],
                    "order_id": order_id,
                    "order_ids": [order_id] if order_id else [],
                    "replaces": active["id"] if active else None,
                    "status": SUB_ACTIVE,
                    "period_start": now,
                    "period_end": period_end,
                    "credit_schedule": credit_schedule(credits, now, period_end, periods, ref),
                    "created_at": now,
                },
                session=session,
            )
            sub_id, message = str(result.inserted_id), f"Kích hoạt thành công gói {snapshot['plan_code']}"

        await cls.grant_credits(owner_type, owner_id, credits, source="subscription", actor_id=actor_id,
                                reason=reason, source_ref=sub_id, expires_at=period_end,
                                order_id=order_id, session=session)
        return message

    @classmethod
    async def admin_grant_plan(cls, plan: dict, owner_type: str, owner_id: str, actor_id: str,
                               cycle_days_override: Optional[int] = None) -> str:
        snapshot = cls.build_plan_snapshot(plan)

        async def _txn(session):
            return await cls._apply_plan(snapshot, owner_type, owner_id, actor_id,
                                         reason=f"ADMIN_GRANT_{snapshot['plan_code'].upper()}",
                                         cycle_days_override=cycle_days_override,
                                         topup_source="admin", session=session)

        async with await db_instance.client.start_session() as session:
            return await session.with_transaction(_txn)

    # ==========================================
    # ORDERS
    # ==========================================
    @staticmethod
    def _generate_order_code() -> str:
        return ORDER_CODE_PREFIX + "".join(secrets.choice(ORDER_CODE_ALPHABET) for _ in range(8))

    @classmethod
    async def create_order(cls, plan: dict, owner_type: str, owner_id: str, created_by: str, change: Optional[dict] = None) -> dict:
        """`change` is the quote the buyer agreed to (plan_change.quote): price, amount taken off and dates, kept with the order."""
        db = get_db()
        now = utc_now()
        snapshot = cls.build_plan_snapshot(plan)
        for _ in range(5):
            order = {
                "order_code": cls._generate_order_code(),
                **_owner_query(owner_type, owner_id),
                "created_by": created_by,
                "plan_id": snapshot["plan_id"],
                "plan_snapshot": snapshot,
                "price": snapshot["price"],
                "credit": (change or {}).get("credit", 0),
                "amount": change["payable"] if change else snapshot["price"],  # what must be transferred
                "change": change,
                "status": ORDER_PENDING,
                "sepay_tx_id": None,
                "paid_amount": None,
                "paid_at": None,
                "created_at": now,
                "expires_at": now + timedelta(minutes=ORDER_TTL_MINUTES),
            }
            try:
                result = await db[Collections.ORDERS].insert_one(order)
                order["id"] = str(result.inserted_id)
                order.pop("_id", None)
                return order
            except DuplicateKeyError:
                continue
        raise HTTPException(status_code=500, detail="Không thể tạo mã đơn hàng, vui lòng thử lại")

    @staticmethod
    def present_order(order: dict) -> dict:
        status = order.get("status")
        expires_at = as_aware(order.get("expires_at"))
        # Chỉ để UI ẩn QR. Tiền về muộn vẫn được Webhook xử lý.
        if status == ORDER_PENDING and expires_at and expires_at <= utc_now():
            status = ORDER_EXPIRED
        snapshot, change = order.get("plan_snapshot", {}), order.get("change")
        return {
            "order_code": order.get("order_code"),
            "status": status,
            "amount": order.get("amount"),
            "price": order.get("price", order.get("amount")),
            "credit": order.get("credit") or 0,
            "change": {k: change.get(k) for k in ("kind", "starts_at", "ends_at", "extra_days")} if change else None,
            "plan_code": snapshot.get("plan_code"),
            "plan_name": snapshot.get("name"),
            "plan_type": snapshot.get("plan_type"),
            "paid_amount": order.get("paid_amount"),
            "paid_at": as_aware(order.get("paid_at")),
            "payment_issue": order.get("payment_issue"),
            "extra_amount": order.get("extra_amount") or 0,
            "refunded_amount": order.get("refunded_amount") or 0,
            "refund_request": order.get("refund_request"),
            "created_at": as_aware(order.get("created_at")),
            "expires_at": expires_at,
        }

    @staticmethod
    async def get_owner_order(order_code: str, owner_type: str, owner_id: str) -> dict:
        db = get_db()
        order = await db[Collections.ORDERS].find_one({"order_code": order_code.upper(), **_owner_query(owner_type, owner_id)})
        if not order:
            raise HTTPException(status_code=404, detail="Không tìm thấy đơn hàng")
        return _format(order)

    @staticmethod
    async def list_owner_orders(owner_type: str, owner_id: str, limit: int = 100) -> List[dict]:
        db = get_db()
        cursor = db[Collections.ORDERS].find(_owner_query(owner_type, owner_id)).sort("created_at", -1).limit(limit)
        return [_format(o) for o in await cursor.to_list(length=limit)]

    @classmethod
    async def mark_order_paid(cls, order: dict, actor_id: str, sepay_tx_id: Optional[str] = None,
                              paid_amount: Optional[int] = None) -> Tuple[bool, str]:
        """Chuyển đơn sang PAID và áp dụng gói trong cùng một transaction (idempotent)."""
        from app.services.domain import plan_change
        order_id = order["id"]
        snapshot = order["plan_snapshot"]

        async def _txn(session):
            db = get_db()
            now = utc_now()
            if not await plan_change.still_valid(order, session):
                # The plan changed after the price was shown: nothing is applied, an admin decides.
                held = await db[Collections.ORDERS].update_one(
                    {"_id": ObjectId(order_id), "status": {"$nin": [ORDER_PAID, ORDER_REFUNDED]}},
                    {"$set": {"payment_issue": "plan_changed", "sepay_tx_id": sepay_tx_id,
                              "paid_amount": paid_amount if paid_amount is not None else order.get("amount")}}, session=session)
                return False, PLAN_CHANGED if held.modified_count else "Đơn hàng đã được xử lý trước đó"
            result = await db[Collections.ORDERS].update_one(
                {"_id": ObjectId(order_id), "status": {"$nin": [ORDER_PAID, ORDER_REFUNDED]}},
                {
                    "$set": {
                        "status": ORDER_PAID,
                        "sepay_tx_id": sepay_tx_id,
                        "paid_amount": paid_amount if paid_amount is not None else order.get("amount"),
                        "paid_at": now,
                        "payment_issue": "overpaid" if (paid_amount or 0) > (order.get("amount") or 0) else None,
                    }
                },
                session=session,
            )
            if result.modified_count == 0:
                return False, "Đơn hàng đã được xử lý trước đó"
            message = await cls._apply_plan(snapshot, order["owner_type"], order["owner_id"], actor_id,
                                            reason=f"PURCHASE_{snapshot['plan_code'].upper()}",
                                            order_id=order_id, change=order.get("change"), session=session)
            return True, message

        async with await db_instance.client.start_session() as session:
            success, message = await session.with_transaction(_txn)
        if message == PLAN_CHANGED:
            from app.services.notify import notify_admins
            await notify_admins("Đơn cần xem lại", f"Đơn {order['order_code']} đã có tiền nhưng gói của khách đã thay đổi sau khi tạo đơn.",
                                "/admin/orders", entity={"type": "order", "id": order_id})
        if success and snapshot.get("company_id"):
            from app.services import plan_quotes
            await plan_quotes.mark_accepted(snapshot["plan_id"])
        return success, message

    # ==========================================
    # WEBHOOK SEPAY
    # ==========================================
    @classmethod
    async def handle_sepay_webhook(cls, payload: dict) -> dict:
        ok = {"success": True}

        if payload.get("transferType") != "in":
            return {**ok, "message": "Chỉ xử lý tiền vào"}

        content = " ".join(str(payload.get(k) or "") for k in ("code", "content", "transactionContent", "description")).upper()
        match = ORDER_CODE_PATTERN.search(content)
        if not match:
            logger.warning("[SePay] Không tìm thấy mã đơn trong giao dịch: %s", payload)
            return {**ok, "message": "Không tìm thấy mã đơn hàng"}

        db = get_db()
        order = _format(await db[Collections.ORDERS].find_one({"order_code": match.group(0)}))
        if not order:
            logger.warning("[SePay] Mã đơn %s không tồn tại: %s", match.group(0), payload)
            return {**ok, "message": "Mã đơn hàng không tồn tại"}

        raw_tx_id = payload.get("id") or payload.get("referenceCode")
        sepay_tx_id = str(raw_tx_id) if raw_tx_id is not None else None
        if sepay_tx_id and await db[Collections.ORDERS].find_one({"sepay_tx_id": sepay_tx_id, "status": {"$in": [ORDER_PAID, ORDER_REFUNDED]}}):
            return {**ok, "message": "Giao dịch đã được xử lý"}

        paid_amount = int(payload.get("transferAmount") or 0)
        if order.get("status") in (ORDER_PAID, ORDER_REFUNDED):
            if sepay_tx_id and paid_amount > 0:  # a second transfer: kept on the order, to be paid back
                await db[Collections.ORDERS].update_one(
                    {"_id": ObjectId(order["id"]), "extra_payments.tx_id": {"$ne": sepay_tx_id}},
                    {"$push": {"extra_payments": {"tx_id": sepay_tx_id, "amount": paid_amount, "at": utc_now()}},
                     "$inc": {"extra_amount": paid_amount}, "$set": {"payment_issue": "duplicate"}})
            return {**ok, "message": "Đơn hàng đã được thanh toán"}

        if order.get("status") == ORDER_CANCELLED or paid_amount < order.get("amount", 0):
            issue = "cancelled_order" if order.get("status") == ORDER_CANCELLED else "underpaid"
            await db[Collections.ORDERS].update_one(
                {"_id": ObjectId(order["id"])},
                {"$set": {"payment_issue": issue, "paid_amount": paid_amount, "sepay_tx_id": sepay_tx_id}},
            )
            logger.warning("[SePay] Đơn %s cần xử lý tay (%s): %s", order["order_code"], issue, payload)
            return {**ok, "message": "Đơn hàng cần xử lý thủ công"}

        _, message = await cls.mark_order_paid(order, actor_id="sepay_system",
                                                sepay_tx_id=sepay_tx_id, paid_amount=paid_amount)
        return {**ok, "message": message}

    # ==========================================
    # TỔNG HỢP CHO API /my-plan
    # ==========================================
    @classmethod
    async def get_plan_summary(cls, owner_type: str, owner_id: str) -> dict:
        plan, sub = await cls.get_current_plan(owner_type, owner_id)
        from app.services.domain.plan_change import scheduled_of
        waiting = await scheduled_of(owner_type, owner_id)
        order = await get_db()[Collections.ORDERS].find_one({"_id": ObjectId(waiting["order_id"])}, {"order_code": 1}) if waiting and waiting.get("order_id") else None
        starts = as_aware(sub.get("period_end")) if sub else None
        default_name = "HR Cơ bản" if owner_type == OWNER_COMPANY else "Ứng viên Cơ bản"
        balance = await cls.get_balance(owner_type, owner_id)
        coming = min((e for e in (sub or {}).get("credit_schedule") or [] if as_aware(e["at"]) > utc_now()), key=lambda e: as_aware(e["at"]), default=None)
        return {
            "entity_type": owner_type,
            "entity_id": owner_id,
            "current_plan": plan.get("name") if plan else default_name,
            "current_plan_code": plan.get("plan_code") if plan else FREE_PLAN_CODES[owner_type],
            "tier_level": plan.get("tier_level", 0) if plan else 0,
            "credits_remaining": balance,
            "period_start": as_aware(sub.get("period_start")) if sub else None,
            "period_end": as_aware(sub.get("period_end")) if sub else None,
            # Paid in advance, starts when the current plan ends.
            "scheduled": {
                "plan": waiting.get("plan_name"), "plan_code": waiting["plan_code"], "starts_at": starts,
                "ends_at": starts + timedelta(days=waiting["cycle_days"]) if starts and waiting.get("cycle_days") else None,
                "order_code": (order or {}).get("order_code"),
            } if waiting else None,
            "credits": {"total": balance, "breakdown": await cls.get_credit_breakdown(owner_type, owner_id),
                        "next": {"amount": coming["amount"], "at": as_aware(coming["at"])} if coming else None},
            "features": plan.get("features", {}) if plan else {},
        }
