"""People joining and leaving a company: invitations to existing accounts (L2), and the work left
behind by someone who is no longer part of it (L1)."""
from datetime import datetime, timezone
from typing import Optional

import jwt
from fastapi import HTTPException

from app.core.security import (CurrentUser, TOKEN_INVITE, build_token_payload, create_access_token, decode_token)
from app.database.config import Collections, get_db
from app.repositories.company_repository import CompanyRepository
from app.repositories.user_repository import UserRepository
from app.schemas.common_schema import AuditAction, CompanyStatus, UserRole
from app.services.audit_service import log_action

INVITE_INVALID = "Lời mời không hợp lệ hoặc đã hết hạn. Hãy nhờ công ty gửi lại."


def invite_block(user: Optional[dict], company_id: str) -> Optional[str]:
    """Why an existing account cannot join the company, or None. Only an applicant account can."""
    if not user:
        return None
    if user.get("company_id") == company_id:
        return "Người này đã là thành viên của công ty"
    if user.get("company_id"):
        return "Tài khoản này đang thuộc một công ty khác, cần rời công ty đó trước"
    if user.get("role") == UserRole.ADMIN.value or user.get("is_active") is False:
        return "Không thể mời tài khoản này"
    return None


async def read_invitation(token: str) -> tuple[dict, dict]:
    """(claims, company) of an invitation that can still be used."""
    try:
        claims = decode_token(token, TOKEN_INVITE)
    except jwt.PyJWTError:
        raise HTTPException(status_code=400, detail=INVITE_INVALID)
    company = await CompanyRepository.get_by_id(claims.get("company_id") or "")
    if not company or company.get("status") == CompanyStatus.SUSPENDED.value:
        raise HTTPException(status_code=400, detail=INVITE_INVALID)
    return claims, company


def _left_since(user: dict, claims: dict) -> bool:
    left = user.get("company_left") or {}
    if left.get("company_id") != claims.get("company_id") or not left.get("at"):
        return False
    at = left["at"] if left["at"].tzinfo else left["at"].replace(tzinfo=timezone.utc)
    return at.timestamp() >= claims.get("iat", 0)


async def invitation_state(token: str, current_user: Optional[CurrentUser]) -> dict:
    """state: register | login | wrong_account | accept | member | blocked."""
    claims, company = await read_invitation(token)
    user = await UserRepository.get_by_email(claims["email"])
    out = {"email": claims["email"], "company_name": company.get("name") or "Công ty", "reason": None}
    if not user:  # the sign-up form is closed to someone who is signed in
        return {**out, "state": "wrong_account" if current_user else "register"}
    if user.get("company_id") == claims["company_id"]:
        return {**out, "state": "member"}
    block = INVITE_INVALID if _left_since(user, claims) else invite_block(user, claims["company_id"])
    if block:
        return {**out, "state": "blocked", "reason": block}
    if not current_user:
        return {**out, "state": "login"}
    return {**out, "state": "accept" if current_user.id == user["id"] else "wrong_account"}


async def accept_invitation(token: str, current_user: CurrentUser) -> dict:
    from app.services.notify import job_hr_ids, notify
    claims, company = await read_invitation(token)
    user = await UserRepository.get_by_id(current_user.id)
    if not user or user["email"] != claims["email"]:
        raise HTTPException(status_code=403, detail=f"Lời mời này gửi cho {claims['email']}. Hãy đăng nhập đúng tài khoản đó.")
    block = INVITE_INVALID if _left_since(user, claims) else invite_block(user, claims["company_id"])
    if block:
        raise HTTPException(status_code=409, detail=block)
    now = datetime.now(timezone.utc)
    role = claims.get("role") or UserRole.HR_MEMBER.value
    # The condition on company_id makes two invitations accepted at the same time join one company only.
    joined = await UserRepository.update(current_user.id, {
        "role": role, "company_id": claims["company_id"], "department_id": claims.get("department_id"),
        "department_roles": claims.get("department_roles") or [], "is_verified": True, "updated_at": now,
    }, extra_query={"company_id": None})
    if not joined:
        raise HTTPException(status_code=409, detail="Tài khoản này đang thuộc một công ty khác, cần rời công ty đó trước")
    await log_action(actor_id=current_user.id, actor_role=role, action=AuditAction.USER_ROLE_UPDATED.value,
                     target_type="user", target_id=current_user.id, note="Nhận lời mời vào công ty",
                     before_state={"role": user.get("role"), "company_id": None},
                     after_state={"role": role, "company_id": claims["company_id"]})
    await notify(await job_hr_ids({"company_id": claims["company_id"]}), "Thành viên mới",
                 f"{user.get('full_name') or user['email']} đã nhận lời mời vào công ty.", "/hr/settings",
                 sender_id=current_user.id, sender="hr_user")
    user = await UserRepository.get_by_id(current_user.id)
    return {"status": "success", "message": f"Bạn đã vào nhóm tuyển dụng của {company.get('name') or 'công ty'}",
            "access_token": create_access_token(build_token_payload(user))}


async def release_member(user_id: str, company_id: str) -> dict:
    """Take a former member off their jobs and off the interview rounds still ahead.
    Returns what now has nobody in charge, so that the Owner can hand it over."""
    db = get_db()
    now = datetime.now(timezone.utc)
    jobs = await db[Collections.JOBS].find(
        {"company_id": company_id, "assigned_hr_ids": user_id}, {"title": 1, "status": 1, "deleted_at": 1, "assigned_hr_ids": 1}).to_list(None)
    if jobs:
        await db[Collections.JOBS].update_many({"_id": {"$in": [j["_id"] for j in jobs]}},
                                               {"$pull": {"assigned_hr_ids": user_id}, "$set": {"updated_at": now}})
    ahead = {"company_id": company_id, "interviewers": user_id, "status": "scheduled", "scheduled_time": {"$gt": now}}
    rounds = await db[Collections.INTERVIEWS].find(ahead, {"interviewers": 1, "round_name": 1, "job_id": 1}).to_list(None)
    if rounds:
        await db[Collections.INTERVIEWS].update_many({"_id": {"$in": [r["_id"] for r in rounds]}},
                                                     {"$pull": {"interviewers": user_id}, "$set": {"updated_at": now}})
    return {
        "jobs_without_hr": [{"id": str(j["_id"]), "title": j.get("title") or "Tin tuyển dụng"} for j in jobs
                            if j["assigned_hr_ids"] == [user_id] and not j.get("deleted_at") and j.get("status") == "open"],
        "interviews_without_interviewer": sum(1 for r in rounds if r["interviewers"] == [user_id]),
    }


async def tell_owners_what_is_left(company_id: str, name: str, left: dict) -> None:
    """One notification listing the open jobs and rounds that now need someone."""
    from app.services.notify import job_hr_ids, notify
    parts = []
    if left["jobs_without_hr"]:
        titles = ", ".join(j["title"] for j in left["jobs_without_hr"][:3])
        more = len(left["jobs_without_hr"]) - 3
        parts.append(f"tin chưa có người phụ trách: {titles}" + (f" và {more} tin khác" if more > 0 else ""))
    if left["interviews_without_interviewer"]:
        parts.append(f"{left['interviews_without_interviewer']} vòng phỏng vấn chưa có người phỏng vấn")
    if parts:
        await notify(await job_hr_ids({"company_id": company_id}), f"{name} đã rời công ty",
                     "Cần giao lại " + "; ".join(parts) + ".",
                     "/hr/jobs" if left["jobs_without_hr"] else "/hr/interviews", kind="warning")
