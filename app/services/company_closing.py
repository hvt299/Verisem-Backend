"""A company stops using Verisem: `company.closure` = {requested_at, by_user_id, closes_at, purged_at}.

Day 0: the open jobs close and no new one can be posted; HR may still sign in and export.
Day 30: the company and its HR accounts are closed. Day 90: the candidates' data is anonymised, the
CVs HR uploaded are deleted, and the HR accounts lose their name and e-mail. Orders stay (accounting).
An Owner who deletes the account closes the company at once: only the last step is left. Companies
deleted before this rule have no `closure` and are not touched."""
import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

from bson import ObjectId
from fastapi import HTTPException

from app.database.config import Collections, get_db
from app.schemas.common_schema import AuditAction, CompanyStatus, JobStatus, UserRole
from app.services.audit_service import log_action
from app.services.domain.plan_change import scheduled_of
from app.services.domain.subscription_service import OWNER_COMPANY, as_aware
from app.services.notify import notify, notify_admins

logger = logging.getLogger(__name__)
EXPORT_TIME = timedelta(days=30)
KEEP_TIME = timedelta(days=90)
CLOSING_DETAIL = "Công ty đang ngừng dùng Verisem nên không đăng tin hay mua gói được. Owner có thể hủy yêu cầu này trong Cài đặt."


def closure(now: datetime, user_id: str, wait: timedelta = timedelta(0)) -> dict:
    return {"requested_at": now, "by_user_id": user_id, "closes_at": now + wait, "purged_at": None}


async def is_closing(company_id: Optional[str]) -> bool:
    return ObjectId.is_valid(company_id or "") and bool(
        await get_db()[Collections.COMPANIES].count_documents({"_id": ObjectId(company_id), "closure": {"$ne": None}}))


async def closes_at(user) -> Optional[datetime]:
    if user.role not in (UserRole.HR_OWNER.value, UserRole.HR_MEMBER.value) or not ObjectId.is_valid(user.company_id or ""):
        return None
    company = await get_db()[Collections.COMPANIES].find_one({"_id": ObjectId(user.company_id)}, {"closure": 1}) or {}
    return as_aware((company.get("closure") or {}).get("closes_at"))


async def _hr(company_id: str) -> list:
    return await get_db()[Collections.USERS].find(
        {"company_id": company_id, "role": {"$in": [UserRole.HR_OWNER.value, UserRole.HR_MEMBER.value]}}, {"_id": 1}).to_list(None)


async def _close_jobs(company_id: str, now: datetime) -> int:
    result = await get_db()[Collections.JOBS].update_many(
        {"company_id": company_id, "status": JobStatus.OPEN.value}, {"$set": {"status": JobStatus.CLOSED.value, "closed_at": now, "updated_at": now}})
    return result.modified_count


async def request(user) -> dict:
    now = datetime.now(timezone.utc)
    value = closure(now, user.id, EXPORT_TIME)
    result = await get_db()[Collections.COMPANIES].update_one(
        {"_id": ObjectId(user.company_id), "closure": None, "deleted_at": None}, {"$set": {"closure": value}})
    if not result.modified_count:
        raise HTTPException(status_code=409, detail="Công ty đã có yêu cầu ngừng dùng")
    jobs = await _close_jobs(user.company_id, now)
    await notify([str(u["_id"]) for u in await _hr(user.company_id)], "Công ty ngừng dùng Verisem",
                 "Các tin đang mở đã đóng. Hãy xuất dữ liệu cần giữ trong 30 ngày tới, sau đó tài khoản nhân sự bị khóa.", "/hr/jobs",
                 kind="warning", sender_id=user.id)
    await log_action(actor_id=user.id, actor_role=user.role, action=AuditAction.COMPANY_CLOSING, target_type="company",
                     target_id=user.company_id, note="Yêu cầu ngừng dùng Verisem")
    message = f"Đã ghi nhận. {jobs} tin đang mở đã đóng."
    waiting = await scheduled_of(OWNER_COMPANY, user.company_id)
    if waiting:  # paid, will not start any more
        message += f" Gói {waiting.get('plan_name')} đặt trước sẽ không bắt đầu: hãy yêu cầu hoàn tiền ở trang Gói cước trong 30 ngày tới."
        await notify_admins("Công ty ngừng dùng còn gói đặt trước", f"Gói {waiting.get('plan_name')} đã trả tiền nhưng chưa bắt đầu. Cần hoàn tiền nếu công ty không yêu cầu.",
                            "/admin/orders", entity={"type": "order", "id": waiting.get("order_id")})
    return {"status": "success", "closes_at": value["closes_at"], "message": message}


async def cancel(user) -> dict:
    result = await get_db()[Collections.COMPANIES].update_one(
        {"_id": ObjectId(user.company_id), "closure": {"$ne": None}, "deleted_at": None}, {"$unset": {"closure": ""}})
    if not result.modified_count:
        raise HTTPException(status_code=409, detail="Công ty không có yêu cầu ngừng dùng nào")
    await notify([str(u["_id"]) for u in await _hr(user.company_id)], "Công ty tiếp tục dùng Verisem",
                 "Yêu cầu ngừng dùng đã được hủy. Các tin đã đóng có thể mở lại.", "/hr/jobs", sender_id=user.id)
    await log_action(actor_id=user.id, actor_role=user.role, action=AuditAction.COMPANY_CLOSING, target_type="company",
                     target_id=user.company_id, note="Hủy yêu cầu ngừng dùng Verisem")
    return {"status": "success", "message": "Công ty tiếp tục dùng Verisem. Hãy mở lại các tin cần tuyển."}


async def _purge(company_id: str, now: datetime) -> None:
    from app.repositories.cover_letter_repository import CoverLetterRepository
    from app.repositories.cv_repository import CVRepository
    from app.services.domain.auth_service import CV_CONTENT, LETTER_CONTENT, erase_documents
    from app.services.retention import anonymize_company
    db = get_db()
    await anonymize_company(company_id)
    for repo, content in ((CVRepository, CV_CONTENT), (CoverLetterRepository, LETTER_CONTENT)):
        # A CV that its owner later took over with an account belongs to that person.
        docs = await repo.find_many({"company_id": company_id, "owner_user_id": None, "erased_at": None}, limit=0, include_deleted=True)
        await erase_documents(repo, docs, content)
    await db[Collections.TALENT_POOLS].delete_many({"company_id": company_id})
    for user in await _hr(company_id):
        user_id = str(user["_id"])
        await db[Collections.USERS].update_one({"_id": user["_id"]}, {
            "$set": {"email": f"closed_{user_id}@anonymized.local", "full_name": "Nhân sự cũ", "is_active": False, "deleted_at": now},
            "$unset": {f: "" for f in ("phone", "bio", "job_title_internal", "extension_phone", "avatar_url", "original_avatar_url", "hashed_password")}})
        await db[Collections.NOTIFICATIONS].delete_many({"recipient_user_id": user_id})
    await db[Collections.COMPANIES].update_one({"_id": ObjectId(company_id)}, {"$set": {"closure.purged_at": now}, "$unset": {"hr_workspace": ""}})


async def sweep(now: Optional[datetime] = None) -> int:
    """Close and later purge the companies whose time has come. Returns how many were handled."""
    now = now or datetime.now(timezone.utc)
    db, done = get_db(), 0
    for company in await db[Collections.COMPANIES].find({"closure": {"$ne": None}, "closure.purged_at": None}, {"closure": 1, "deleted_at": 1}).to_list(None):
        company_id, value = str(company["_id"]), company["closure"]
        try:
            if not company.get("deleted_at") and as_aware(value["closes_at"]) <= now:
                await _close_jobs(company_id, now)
                await db[Collections.USERS].update_many({"_id": {"$in": [u["_id"] for u in await _hr(company_id)]}},
                                                        {"$set": {"is_active": False}, "$inc": {"token_version": 1}})
                await db[Collections.COMPANIES].update_one({"_id": company["_id"]}, {"$set": {"status": CompanyStatus.SUSPENDED.value, "deleted_at": now}})
                done += 1
            if as_aware(value["requested_at"]) + KEEP_TIME <= now:
                await _purge(company_id, now)
                done += 1
        except Exception:
            logger.exception("Could not close company %s", company_id)
    return done
