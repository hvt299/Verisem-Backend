"""People joining and leaving a company: invitations to existing accounts (L2), and the work left
behind by someone who is no longer part of it (L1)."""
from datetime import datetime, timedelta, timezone
from typing import Optional

import jwt
from fastapi import BackgroundTasks, HTTPException

from app.core.security import (CurrentUser, TOKEN_INVITE, build_token_payload, create_access_token,
                               decode_token, encode_token)
from app.database.config import Collections, get_db
from app.repositories.company_repository import CompanyRepository
from app.repositories.user_repository import UserRepository
from app.schemas.common_schema import AuditAction, CompanyStatus, UserRole
from app.services import company_workspace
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


def require_founder(company: dict, user: CurrentUser) -> None:
    """Only the Owner who created the company invites people, the first time and again."""
    if company.get("owner_user_id") and str(company["owner_user_id"]) != str(user.id):
        raise HTTPException(status_code=403, detail="Từ chối truy cập: Chỉ người tạo (Owner gốc) mới được quyền mời thành viên.")


async def send_invitation(background_tasks: BackgroundTasks, inviter: CurrentUser, email: str,
                          department_id: Optional[str], department_roles: Optional[list]) -> None:
    """E-mail the link and keep the invitation in the waiting list, so it can be sent again or revoked (H7)."""
    from app.services.email_service import email_language, send_hr_invite_email
    from app.services.notify import notify
    existing = await UserRepository.find_one({"email": email})
    block = invite_block(existing, inviter.company_id)
    if block:
        raise HTTPException(status_code=400, detail=block)
    company = await CompanyRepository.get_by_id(inviter.company_id) or {}
    user = await UserRepository.get_by_id(inviter.id) or {}
    waiting = await company_workspace.save_invitation(inviter.company_id, email, inviter.id, department_id, department_roles)
    token = encode_token(TOKEN_INVITE, {
        "email": email, "company_id": inviter.company_id, "role": UserRole.HR_MEMBER.value, "invite_id": waiting["id"],
        "department_id": department_id, "department_roles": department_roles,
    }, timedelta(days=company_workspace.INVITATION_DAYS))
    send_hr_invite_email(background_tasks, to=email, inviter_name=user.get("full_name") or "Quản lý",
                         company_name=company.get("name") or "Công ty", token=token, lang=email_language(existing or user))
    if existing:  # already on Verisem: also shown in the app; nothing changes until they accept
        await notify([existing["id"]], "Lời mời làm nhân sự tuyển dụng",
                     f"{company.get('name') or 'Một công ty'} mời bạn vào nhóm tuyển dụng. "
                     f"Lời mời hết hạn sau {company_workspace.INVITATION_DAYS} ngày.",
                     f"/invite?token={token}", to="applicant", sender_id=inviter.id, sender="hr_user",
                     entity={"type": "company", "id": inviter.company_id})


async def _was_revoked(claims: dict) -> bool:
    """Invitations sent before they were kept in a list have no id and end by themselves after 7 days."""
    return bool(claims.get("invite_id")) and not await company_workspace.invitation(claims["company_id"], claims["invite_id"])


async def usable_invitation(token: str) -> dict:
    """The claims of an invitation used to create an account."""
    claims, _ = await read_invitation(token)
    if await _was_revoked(claims):
        raise HTTPException(status_code=400, detail=INVITE_INVALID)
    return claims


async def tell_joined(claims: dict, user_id: str, name: str) -> None:
    from app.services.notify import job_hr_ids, notify
    await company_workspace.close_invitation(claims["company_id"], claims.get("invite_id"))
    await notify(await job_hr_ids({"company_id": claims["company_id"]}), "Thành viên mới",
                 f"{name} đã nhận lời mời vào công ty.", "/hr/settings", sender_id=user_id, sender="hr_user")


async def read_invitation(token: str) -> tuple[dict, dict]:
    """(claims, company) of an invitation whose link is genuine and still in date."""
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
    if not user and await _was_revoked(claims):
        raise HTTPException(status_code=400, detail=INVITE_INVALID)
    if not user:  # the sign-up form is closed to someone who is signed in
        return {**out, "state": "wrong_account" if current_user else "register"}
    if user.get("company_id") == claims["company_id"]:
        return {**out, "state": "member"}
    block = INVITE_INVALID if _left_since(user, claims) or await _was_revoked(claims) else invite_block(user, claims["company_id"])
    if block:
        return {**out, "state": "blocked", "reason": block}
    if not current_user:
        return {**out, "state": "login"}
    return {**out, "state": "accept" if current_user.id == user["id"] else "wrong_account"}


async def accept_invitation(token: str, current_user: CurrentUser) -> dict:
    claims, company = await read_invitation(token)
    user = await UserRepository.get_by_id(current_user.id)
    if not user or user["email"] != claims["email"]:
        raise HTTPException(status_code=403, detail=f"Lời mời này gửi cho {claims['email']}. Hãy đăng nhập đúng tài khoản đó.")
    block = INVITE_INVALID if _left_since(user, claims) or await _was_revoked(claims) else invite_block(user, claims["company_id"])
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
    await tell_joined(claims, current_user.id, user.get("full_name") or user["email"])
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
