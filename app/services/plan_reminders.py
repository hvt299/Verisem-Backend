"""B1: tell the owner of a paid plan before it ends (7 days, 1 day) and when it has ended.

Run by the daily subscription sweep of the scheduler. What was sent is kept on the subscription with
the end date it was sent for, so a renewal (a new end date) starts again."""
from datetime import datetime, timedelta, timezone
from typing import Optional

from bson import ObjectId
from fastapi import BackgroundTasks

from app.database.config import Collections, get_db
from app.repositories.subscription_plan_repository import SubscriptionPlanRepository
from app.repositories.user_repository import UserRepository
from app.schemas.common_schema import NotificationActorType, UserRole
from app.services.application_workflow import format_vn
from app.services.domain.subscription_service import (OWNER_COMPANY, SUB_ACTIVE, SUB_EXPIRED,
                                                          SubscriptionService, as_aware)
from app.services.email_service import email_language, send_plain_email
from app.services.notify import notify

ENDED = 0
# Only plans that ended in the last days: the first run must not write to owners of old plans.
ENDED_WINDOW = timedelta(days=3)


def _stage(end: datetime, now: datetime) -> Optional[int]:
    left = end - now
    if left <= timedelta(0):
        return ENDED if -left <= ENDED_WINDOW else None
    return 1 if left <= timedelta(days=1) else 7 if left <= timedelta(days=7) else None


def _text(stage: int, plan: str, end: datetime, lang: str) -> tuple:
    day = format_vn(end, lang)
    if lang == "en":
        return ((f"Your {plan} plan has ended", "Your account is back on the Free plan. Your data is kept; paid features "
                 "are locked until you renew.") if stage == ENDED else
                (f"Your {plan} plan ends in {'1 day' if stage == 1 else f'{stage} days'}",
                 f"The plan ends on {day}. Renew it to keep the paid features."))
    return ((f"Gói {plan} đã hết hạn", "Tài khoản đã về gói miễn phí. Dữ liệu vẫn được giữ; các chức năng trả phí "
             "tạm khóa cho tới khi bạn gia hạn.") if stage == ENDED else
            (f"Gói {plan} còn {stage} ngày", f"Gói hết hạn lúc {day}. Hãy gia hạn để không bị gián đoạn."))


async def remind_plan_expiry(now: Optional[datetime] = None) -> int:
    """Returns the number of subscriptions reminded."""
    now = now or datetime.now(timezone.utc)
    collection = get_db()[Collections.SUBSCRIPTIONS]
    subs = await collection.find({"status": {"$in": [SUB_ACTIVE, SUB_EXPIRED]},
                                  "period_end": {"$gte": now - ENDED_WINDOW, "$lte": now + timedelta(days=7)}}).to_list(None)
    reminded, mails = 0, BackgroundTasks()
    for sub in subs:
        end = as_aware(sub["period_end"])
        stage = _stage(end, now)
        sent = sub.get("expiry_reminder") or {}
        if stage is None or (sent.get("period_end") and as_aware(sent["period_end"]) == end and sent.get("stage", 99) <= stage):
            continue
        owner_type, owner_id = sub["owner_type"], str(sub["owner_id"])
        if stage == ENDED and await SubscriptionService.get_active_subscription(owner_type, owner_id):
            continue  # another plan has taken over
        await collection.update_one({"_id": sub["_id"]}, {"$set": {"expiry_reminder": {"stage": stage, "period_end": end, "at": now}}})
        company = owner_type == OWNER_COMPANY
        query = {"company_id": owner_id, "role": UserRole.HR_OWNER.value} if company else {"_id": ObjectId(owner_id)}
        plan = await SubscriptionPlanRepository.get_by_id(sub["plan_id"], include_deleted=True) or {}
        name = plan.get("name") or sub.get("plan_code") or ""
        path = "/hr/billing" if company else "/applicant/billing"
        for user in await UserRepository.find_many({**query, "is_active": {"$ne": False}}, limit=0):
            title, message = _text(stage, name, end, "vi")
            await notify([user["id"]], title, message, path, kind="warning",
                         to=NotificationActorType.HR_USER.value if company else NotificationActorType.APPLICANT.value)
            if user.get("email"):
                lang = email_language(user)
                title, message = _text(stage, name, end, lang)
                send_plain_email(mails, user["email"], user.get("full_name") or user["email"], title, message, path,
                                 "Renew the plan" if lang == "en" else "Gia hạn gói", lang)
        reminded += 1
    await mails()
    return reminded
