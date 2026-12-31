"""An applicant withdraws the consent to data processing (Law 91/2025/QH15, art. 10).

- stop: no more AI, no sharing; open applications are withdrawn, companies keep the finished ones for
  30 days at most. The account and the library stay, for the day the person agrees again (`resume`).
- erase: stop, then delete the CVs, the letters and the profile, and anonymise every application. The
  account, the plan and the invoices stay. Deleting the account does this too (AuthService.anonymize).
Both work at once; the law gives 15 and 20 days.
"""
from datetime import datetime, timezone
from typing import Iterable

from bson import ObjectId
from fastapi import HTTPException

from app.database.config import Collections, get_db
from app.repositories.job_repository import JobRepository
from app.repositories.user_repository import UserRepository
from app.schemas.common_schema import ApplicationStatus as S, AuditAction, NotificationActionType, NotificationActorType
from app.services import application_workflow, consent, retention
from app.services.audit_service import log_action
from app.services.notify import job_hr_ids, notify

OPEN = [S.NEW.value, S.REVIEWING.value, S.INTERVIEW.value, S.OFFERED.value]
STOPPED_DETAIL = "Bạn đã ngừng cho xử lý dữ liệu. Hãy bật lại ở trang Tài khoản và dữ liệu để dùng chức năng này."
PROFILE_CONTENT = ("phone", "address", "current_location", "portfolio", "linkedin", "headline", "expected_salary_min", "expected_salary_max",
                   "industry_specific_data", "external_cv_links", "preferred_locations")


async def stopped(user_ids: Iterable) -> set:
    """Of these users, those who withdrew their consent."""
    ids = [ObjectId(i) for i in {i for i in user_ids if ObjectId.is_valid(i or "")}]
    return {str(u["_id"]) for u in await get_db()[Collections.USERS].find(
        {"_id": {"$in": ids}, "processing_stopped_at": {"$ne": None}}, {"_id": 1}).to_list(None)} if ids else set()


async def ensure_processing(user_id: str) -> None:
    if await stopped([user_id]):
        raise HTTPException(status_code=403, detail=STOPPED_DETAIL)


async def _withdraw_all(user_id: str) -> int:
    db, now, count = get_db(), datetime.now(timezone.utc), 0
    theirs = {"$or": [{"applicant_user_id": user_id}, {"sourced_from_applicant_user_id": user_id}]}
    for app in await db[Collections.APPLICATIONS].find({**theirs, "status": {"$in": OPEN}, "deleted_at": None}).to_list(None):
        app["id"] = str(app["_id"])
        result = await db[Collections.APPLICATIONS].update_one({"_id": app["_id"], "status": app["status"]}, {
            "$set": {"status": S.WITHDRAWN.value, "withdrawn_at": now, "updated_at": now}, "$unset": {"offer_request": ""},
            "$push": {"status_history": {"from_status": app["status"], "to_status": S.WITHDRAWN.value, "changed_by_user_id": user_id,
                                         "changed_at": now, "reason": "processing_stopped"}}})
        if not result.modified_count:
            continue
        count += 1
        await application_workflow.cancel_open_rounds(app["id"], "withdrawn", app, user_id)
        job = await JobRepository.get_by_id(app.get("job_id") or "", include_deleted=True) or {"company_id": app.get("company_id")}
        await notify(await job_hr_ids(job), "Ứng viên rút hồ sơ",
                     f"{application_workflow.candidate_name(app)} ngừng cho xử lý dữ liệu và rút hồ sơ khỏi vị trí '{job.get('title') or ''}'",
                     f"/hr/jobs/{app.get('job_id')}", kind="warning", action_type=NotificationActionType.APPLICATION_UPDATED.value,
                     sender_id=user_id, sender=NotificationActorType.APPLICANT.value, entity={"type": "application", "id": app["id"]})
    # Also the applications sent before the retention rule: the person now says no.
    await db[Collections.APPLICATIONS].update_many({**theirs, "applicant_anonymized_at": None, "status": {"$ne": S.HIRED.value}},
                                                   {"$set": {"retention": retention.choice(False)}})
    return count


async def stop(user) -> dict:
    db, now = get_db(), datetime.now(timezone.utc)
    refused = consent.entries([p for p in consent.required(user.role) if p != "terms"], granted=False)
    if not await UserRepository.update_custom({"_id": ObjectId(user.id), "processing_stopped_at": None},
                                              {"$set": {"processing_stopped_at": now, "updated_at": now}, "$push": {"consents": {"$each": refused}}}):
        return {"status": "success", "message": "Bạn đã ngừng cho xử lý dữ liệu từ trước"}
    await db[Collections.APPLICANT_PROFILES].update_one({"user_id": user.id}, {"$set": {"is_searchable": False, "job_alerts": False, "updated_at": now}})
    pools = db[Collections.TALENT_POOLS]
    for record in await pools.find({"applicant_user_id": user.id, "invitations.response.status": "contact_allowed"}).to_list(None):
        for invitation in record["invitations"]:
            if (invitation.get("response") or {}).get("status") == "contact_allowed":
                invitation["response"] = {"status": "declined", "at": now, "cv_id": None}
        await pools.update_one({"_id": record["_id"]}, {"$set": {"invitations": record["invitations"], "updated_at": now}})
    count = await _withdraw_all(user.id)
    await log_action(actor_id=user.id, actor_role=user.role, action=AuditAction.CONSENT_WITHDRAWN, target_type="user", target_id=user.id,
                     note="Ngừng cho xử lý dữ liệu")
    return {"status": "success", "message": "Đã ngừng xử lý dữ liệu của bạn." + (f" Đã rút {count} đơn đang mở." if count else "")}


async def resume(user, purposes: list) -> dict:
    needed = [p for p in consent.required(user.role) if p != "terms"]
    if not set(needed) <= set(purposes):
        raise HTTPException(status_code=400, detail="Hãy tích đủ các ô đồng ý bắt buộc để tiếp tục")
    await UserRepository.update_custom({"_id": ObjectId(user.id), "processing_stopped_at": {"$ne": None}},
                                       {"$unset": {"processing_stopped_at": ""}, "$push": {"consents": {"$each": consent.entries(needed)}}})
    return {"status": "success", "message": "Đã cho xử lý dữ liệu trở lại. Các đơn đã rút không tự mở lại."}


async def erase(user) -> dict:
    from app.repositories.user_interactions_repository import MatchingPreferencesRepository
    from app.services.company_review_service import remove_reviews_of
    from app.services.company_workspace import forget_person
    from app.services.domain.auth_service import AuthService
    db = get_db()
    await stop(user)
    await AuthService.anonymize_applications(user.id, "Ứng viên đã xóa dữ liệu", "data_erased")
    await AuthService.erase_applicant_files(user.id)
    await remove_reviews_of(user.id)
    await MatchingPreferencesRepository.delete_many({"applicant_user_id": user.id})
    await db[Collections.TALENT_POOLS].delete_many({"applicant_user_id": user.id})
    await forget_person(user.id, user.email)
    await db[Collections.APPLICANT_PROFILES].update_one({"user_id": user.id}, {"$unset": {f: "" for f in PROFILE_CONTENT}})
    await db[Collections.USERS].update_one({"_id": ObjectId(user.id)}, {"$unset": {"phone": "", "bio": "", "github": "", "linkedin": ""}})
    await log_action(actor_id=user.id, actor_role=user.role, action=AuditAction.CONSENT_WITHDRAWN, target_type="user", target_id=user.id,
                     note="Xóa dữ liệu ứng tuyển, giữ tài khoản")
    return {"status": "success", "message": "Đã xóa CV, thư giới thiệu, hồ sơ và ẩn danh các đơn đã nộp. Tài khoản và gói cước vẫn còn."}
