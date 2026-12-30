"""B3: open jobs above the limit after a paid plan has ended.

Kept 14 days (`company.job_grace` = {ends_at, limit, keep, warned}), the Owners told at once and again
3 days before. Then the jobs above the limit close: those the Owner chose stay, else the newest. The
applications are kept, and a closed job can be opened again once the plan is renewed. The 14 days
start at the first notice, so nobody is closed without one."""
import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

from bson import ObjectId
from fastapi import BackgroundTasks, HTTPException

from app.database.config import Collections, get_db
from app.repositories.user_repository import UserRepository
from app.schemas.common_schema import JobStatus, UserRole
from app.services.application_workflow import VN_TZ
from app.services.domain.subscription_service import OWNER_COMPANY, SUB_EXPIRED, SubscriptionService, as_aware
from app.services.email_service import email_language, send_plain_email
from app.services.notify import notify

logger = logging.getLogger(__name__)
GRACE = timedelta(days=14)
WARN_BEFORE = timedelta(days=3)


async def _open_jobs(company_id: str) -> list:
    """Newest first."""
    return await get_db()[Collections.JOBS].find(
        {"company_id": company_id, "status": JobStatus.OPEN.value, "deleted_at": None}, {"title": 1}).sort([("created_at", -1), ("_id", -1)]).to_list(None)


async def _limit(company_id: str) -> int:
    return (await SubscriptionService.get_features(OWNER_COMPANY, company_id)).get("max_active_jobs", 3)


async def grace(company_id: str) -> Optional[dict]:
    """For the HR pages: {ends_at, limit, keep}."""
    company = await get_db()[Collections.COMPANIES].find_one({"_id": ObjectId(company_id)}, {"job_grace": 1}) if ObjectId.is_valid(company_id or "") else None
    value = (company or {}).get("job_grace")
    limit = await _limit(company_id) if value else 0
    if not value or await get_db()[Collections.JOBS].count_documents({"company_id": company_id, "status": JobStatus.OPEN.value, "deleted_at": None}) <= limit:
        return None  # renewed, or enough jobs closed: the next sweep forgets it
    return {"ends_at": as_aware(value["ends_at"]), "limit": limit, "keep": value.get("keep") or []}


async def choose(company_id: str, job_ids: list) -> dict:
    value = await grace(company_id)
    if not value:
        raise HTTPException(status_code=409, detail="Công ty không có tin nào vượt hạn mức")
    ids = list(dict.fromkeys(job_ids))
    if len(ids) > value["limit"]:
        raise HTTPException(status_code=400, detail=f"Chỉ giữ được tối đa {value['limit']} tin")
    if not set(ids) <= {str(j["_id"]) for j in await _open_jobs(company_id)}:
        raise HTTPException(status_code=400, detail="Có tin không còn mở. Hãy tải lại trang.")
    await get_db()[Collections.COMPANIES].update_one({"_id": ObjectId(company_id)}, {"$set": {"job_grace.keep": ids}})
    return {"status": "success", "message": f"Đã chọn {len(ids)} tin giữ lại"}


def _day(value: datetime) -> str:
    return f"{as_aware(value).astimezone(VN_TZ):%d/%m/%Y}"


async def _tell(company_id: str, vi: tuple, en: tuple, mails: BackgroundTasks) -> None:
    for user in await UserRepository.find_many({"company_id": company_id, "role": UserRole.HR_OWNER.value, "is_active": {"$ne": False}}, limit=0):
        await notify([user["id"]], *vi, "/hr/jobs", kind="warning")
        if user.get("email"):
            lang = email_language(user)
            send_plain_email(mails, user["email"], user.get("full_name") or user["email"], *(en if lang == "en" else vi), "/hr/jobs",
                             "View the jobs" if lang == "en" else "Xem các tin", lang)


async def _check(company_id: str, value: Optional[dict], now: datetime, mails: BackgroundTasks) -> bool:
    companies = get_db()[Collections.COMPANIES]
    me = {"_id": ObjectId(company_id)}
    jobs, limit = await _open_jobs(company_id), await _limit(company_id)
    above = len(jobs) - limit
    if above <= 0:
        if value:
            await companies.update_one(me, {"$unset": {"job_grace": ""}})
        return False
    if not value or as_aware(value["ends_at"]) - now <= WARN_BEFORE and not value.get("warned") and as_aware(value["ends_at"]) > now:
        ends = as_aware(value["ends_at"]) if value else now + GRACE
        await companies.update_one(me, {"$set": {"job_grace.ends_at": ends, "job_grace.warned": bool(value)}})
        day = _day(ends)
        await _tell(company_id,
                    (f"{above} tin vượt hạn mức sẽ đóng ngày {day}", f"Gói đã hết hạn, gói hiện tại cho mở {limit} tin và công ty đang mở {len(jobs)}. "
                     "Hãy gia hạn, hoặc chọn tin giữ lại. Nếu không chọn, Verisem giữ các tin mới nhất."),
                    (f"{above} jobs above the limit close on {day}", f"The plan has ended. The current plan allows {limit} open jobs and you have {len(jobs)}. "
                     "Renew the plan, or choose the jobs to keep. Otherwise the newest ones stay."), mails)
        return True
    if as_aware(value["ends_at"]) > now:
        return False
    chosen = set(value.get("keep") or [])
    ranked = sorted(jobs, key=lambda j: str(j["_id"]) not in chosen)  # stable: chosen first, then the newest
    closing = ranked[max(limit, 0):]
    await get_db()[Collections.JOBS].update_many({"_id": {"$in": [j["_id"] for j in closing]}, "status": JobStatus.OPEN.value},
                                                 {"$set": {"status": JobStatus.CLOSED.value, "closed_at": now, "updated_at": now}})
    await companies.update_one(me, {"$unset": {"job_grace": ""}})
    titles = ", ".join(j.get("title") or "" for j in closing[:3]) + (f" (+{len(closing) - 3})" if len(closing) > 3 else "")
    await _tell(company_id, (f"Đã đóng {len(closing)} tin vượt hạn mức", f"{titles}. Hồ sơ đã nộp vẫn còn. Gia hạn gói rồi mở lại tin khi cần."),
                (f"{len(closing)} jobs above the limit are closed", f"{titles}. The applications are kept. Renew the plan to open the jobs again."), mails)
    return True


async def sweep(now: Optional[datetime] = None) -> int:
    """Returns the number of companies told or changed."""
    now = now or datetime.now(timezone.utc)
    db, done, mails = get_db(), 0, BackgroundTasks()
    ended = set(await db[Collections.SUBSCRIPTIONS].distinct("owner_id", {"owner_type": OWNER_COMPANY, "status": SUB_EXPIRED}))
    ids = [ObjectId(i) for i in map(str, ended) if ObjectId.is_valid(i)]
    for company in await db[Collections.COMPANIES].find({"deleted_at": None, "$or": [{"_id": {"$in": ids}}, {"job_grace": {"$ne": None}}]}, {"job_grace": 1}).to_list(None):
        try:
            done += await _check(str(company["_id"]), company.get("job_grace"), now, mails)
        except Exception:
            logger.exception("Could not check the open jobs of company %s", company["_id"])
    await mails()
    return done
