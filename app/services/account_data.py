"""U8, "Tài khoản và dữ liệu": change the sign-in e-mail, and download a copy of one's own data."""
import asyncio
import json
import logging
import os
import re
import tempfile
import zipfile
from datetime import datetime, timedelta, timezone

import jwt
from bson import ObjectId
from fastapi import BackgroundTasks, HTTPException

from app.core.security import TOKEN_EMAIL_CHANGE, decode_token, encode_token, revoke_user_tokens, verify_password
from app.database.config import Collections, get_db
from app.repositories.user_repository import UserRepository
from app.schemas.common_schema import UserRole
from app.services import company_workspace, cv_files
from app.services.email_service import email_language, send_plain_email

logger = logging.getLogger(__name__)
LINK_HOURS = 24
LINK_INVALID = "Link đổi email không hợp lệ hoặc đã hết hạn. Hãy yêu cầu lại ở trang Tài khoản và dữ liệu."


# ---------------------------------------------------------------- change the e-mail

async def request_email_change(user_id: str, new_email: str, password: str, background_tasks: BackgroundTasks) -> dict:
    """Nothing changes until the link sent to the new address is opened."""
    user = await UserRepository.get_by_id(user_id)
    if not user.get("hashed_password") or not verify_password(password, user["hashed_password"]):
        raise HTTPException(status_code=400, detail="Mật khẩu không đúng. Nếu bạn vẫn đăng nhập bằng Google hoặc LinkedIn, "
                                                    "hãy tạo mật khẩu bằng \"Quên mật khẩu\" ở trang đăng nhập trước.")
    if new_email.lower() == user["email"].lower():
        raise HTTPException(status_code=400, detail="Đây đang là email của bạn")
    if await UserRepository.get_by_email(new_email):
        raise HTTPException(status_code=409, detail="Email này đã có tài khoản khác")
    token = encode_token(TOKEN_EMAIL_CHANGE, {"sub": user_id, "old": user["email"], "new": new_email}, timedelta(hours=LINK_HOURS))
    en = email_language(user) == "en"
    send_plain_email(background_tasks, new_email, user.get("full_name") or new_email,
                     "Confirm your new e-mail" if en else "Xác nhận email mới",
                     (f"Open the link within {LINK_HOURS} hours to sign in to Verisem with this address. If you did not ask for this, "
                      "ignore this e-mail." if en else
                      f"Mở link trong vòng {LINK_HOURS} giờ để dùng địa chỉ này đăng nhập Verisem. Nếu bạn không yêu cầu, hãy bỏ qua email này."),
                     f"/confirm-email?token={token}", "Confirm" if en else "Xác nhận email", "en" if en else "vi")
    return {"status": "success", "message": f"Đã gửi link xác nhận đến {new_email}. Email chỉ đổi sau khi bạn mở link đó."}


async def confirm_email_change(token: str, background_tasks: BackgroundTasks) -> dict:
    try:
        claims = decode_token(token, TOKEN_EMAIL_CHANGE)
    except jwt.PyJWTError:
        raise HTTPException(status_code=400, detail=LINK_INVALID)
    user = await UserRepository.get_by_id(claims.get("sub") or "")
    if not user or user.get("is_active") is False or user["email"] != claims["old"]:  # used already, or changed since
        raise HTTPException(status_code=400, detail=LINK_INVALID)
    if await UserRepository.get_by_email(claims["new"]):
        raise HTTPException(status_code=409, detail="Email này đã có tài khoản khác")
    changed = await UserRepository.update(user["id"], {"email": claims["new"], "is_verified": True,
                                                       "updated_at": datetime.now(timezone.utc)}, extra_query={"email": claims["old"]})
    if not changed:
        raise HTTPException(status_code=400, detail=LINK_INVALID)
    await revoke_user_tokens(user["id"])
    en = email_language(user) == "en"
    send_plain_email(background_tasks, claims["old"], user.get("full_name") or claims["old"],
                     "Your Verisem e-mail has changed" if en else "Email đăng nhập Verisem đã đổi",
                     ("Your account now uses another address and this one no longer signs in. If this was not you, contact us at once."
                      if en else "Tài khoản của bạn đã chuyển sang địa chỉ khác, địa chỉ này không còn đăng nhập được. "
                                 "Nếu không phải bạn làm, hãy liên hệ chúng tôi ngay."),
                     "/support", "Contact support" if en else "Liên hệ hỗ trợ", "en" if en else "vi")
    if user.get("role") == UserRole.APPLICANT.value:
        from app.services.domain.auth_service import AuthService
        background_tasks.add_task(AuthService.merge_ghost_profiles, user["id"], claims["new"])
    return {"status": "success", "message": "Đã đổi email. Hãy đăng nhập lại bằng email mới.", "email": claims["new"]}


# ---------------------------------------------------------------- download one's own data

SECRET_USER_FIELDS = {"hashed_password", "reset_password_token", "reset_password_expires", "token_version"}
HIDDEN_CV_FIELDS = {"cv_vector_ref", "file_url", "ai_mentor_generating", "pool_tags", "pool_note", "uploaded_by_user_id", "company_id"}


def _plain(value):
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    return value if value is None or isinstance(value, (bool, int, float, str)) else str(value)


async def _applicant_data(user_id: str, email: str) -> tuple[dict, list]:
    """(what is written to du-lieu.json, [(name in the archive, file url)])."""
    from app.routers.applicant_router import MY_APPLICATION_FIELDS
    db = get_db()

    async def rows(collection: str, query: dict, projection=None) -> list:
        return await db[collection].find({**query, "deleted_at": None}, projection).sort("_id", 1).to_list(None)

    async def names(collection: str, ids, field: str) -> dict:
        valid = [ObjectId(i) for i in {i for i in ids if ObjectId.is_valid(i or "")}]
        return {str(d["_id"]): d.get(field) for d in await db[collection].find({"_id": {"$in": valid}}, {field: 1}).to_list(None)}

    mine = {"applicant_user_id": user_id}
    cvs = await rows(Collections.CVS, {"owner_user_id": user_id})
    letters = await rows(Collections.COVER_LETTERS, {"owner_user_id": user_id})
    apps = await rows(Collections.APPLICATIONS, mine, {f: 1 for f in MY_APPLICATION_FIELDS})
    saved = await rows(Collections.SAVED_JOBS, {"user_id": user_id})
    followed = await rows(Collections.SAVED_COMPANIES, mine)
    invited = [{**i, "company_id": r.get("company_id")} for r in await rows(Collections.TALENT_POOLS, mine) for i in r.get("invitations") or []]
    rounds = await rows(Collections.INTERVIEWS, {"application_id": {"$in": [str(a["_id"]) for a in apps]}},
                        {f: 1 for f in ("application_id", "round_name", "scheduled_time", "duration_minutes", "location", "meeting_url",
                                        "message", "status", "cancel_reason", "candidate_response")}) if apps else []
    profile = await db[Collections.APPLICANT_PROFILES].find_one({"user_id": user_id}) or {}
    jobs = await names(Collections.JOBS, [x.get("job_id") for x in (*apps, *saved, *invited)], "title")
    companies = await names(Collections.COMPANIES, [*(x.get("company_id") for x in (*apps, *followed, *invited)),
                                                    *(profile.get("hidden_from_company_ids") or [])], "name")

    # What companies keep about the person: the facts, and that a label or a note exists. The words HR
    # wrote for colleagues are not copied; the person asks for them through Support.
    internal = {str(a["_id"]): a for a in await db[Collections.APPLICATIONS].find(
        {**mine, "deleted_at": None}, {"notes": 1, "onboarding": 1}).to_list(None)}
    labels = await company_workspace.labels_on(user_id, email)

    def start_of_work(app_id: str):
        work = internal.get(app_id, {}).get("onboarding")
        return work and {k: work.get(k) for k in ("result", "start_date", "probation_end", "probation_result", "documents")}

    def application(app: dict) -> dict:
        snapshot = {k: v for k, v in (app.pop("cv_snapshot", None) or {}).items() if k not in HIDDEN_CV_FIELDS}
        offer = {k: v for k, v in (app.pop("offer_detail", None) or {}).items() if k != "sent_by_user_id"}
        messages = [{"from": "employer" if m.get("from") == "hr" else "me", "text": m.get("text"), "at": m.get("at")}
                    for m in app.pop("messages", None) or []]
        history = [{k: h.get(k) for k in ("from_status", "to_status", "changed_at")} for h in app.pop("status_history", None) or []]
        return {**app, "job_title": jobs.get(app.get("job_id")), "company_name": companies.get(app.get("company_id")),
                "cv": snapshot, "offer": offer or None, "messages": messages, "status_history": history,
                "internal_notes_count": len(internal.get(str(app["_id"]), {}).get("notes") or []), "start_of_work": start_of_work(str(app["_id"])),
                "interviews": [r for r in rounds if r["application_id"] == str(app["_id"])]}

    files = []
    for folder, docs in (("cv", cvs), ("thu-gioi-thieu", letters)):
        for n, doc in enumerate(docs, start=1):
            if doc.get("file_url"):
                name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", doc.get("filename") or "file")[-80:]
                files.append((f"{folder}/{n:02d}_{name}", doc["file_url"]))
    return {
        "profile": profile and {**profile, "hidden_from_companies": [companies.get(i) for i in profile.get("hidden_from_company_ids") or []]},
        "cvs": [{k: v for k, v in d.items() if k not in HIDDEN_CV_FIELDS} for d in cvs],
        "cover_letters": [{k: v for k, v in d.items() if k not in HIDDEN_CV_FIELDS} for d in letters],
        "applications": [application(a) for a in apps],
        "saved_jobs": [{"job_id": s.get("job_id"), "title": jobs.get(s.get("job_id"))} for s in saved],
        "followed_companies": [{"company_id": f.get("company_id"), "name": companies.get(f.get("company_id"))} for f in followed],
        "invitations": [{"company": companies.get(i.get("company_id")), "job_title": i.get("job_title"), "message": i.get("message"),
                         "invited_at": i.get("invited_at"), "response": i.get("response")} for i in invited],
        "company_reviews": await rows(Collections.COMPANY_REVIEWS, mine),
        "job_preferences": next(iter(await rows(Collections.MATCHING_PREFERENCES, mine)), None),
        "do_not_contact_labels": labels,
    }, files


async def export(user_id: str) -> str:
    """Path of a temporary .zip: du-lieu.json and the person's own files."""
    db = get_db()
    user = await UserRepository.get_by_id(user_id)
    data = {"exported_at": datetime.now(timezone.utc), "account": {k: v for k, v in user.items() if k not in SECRET_USER_FIELDS}}
    files: list = []
    if user.get("role") == UserRole.APPLICANT.value:
        more, files = await _applicant_data(user_id, user["email"])
        data.update(more)
    data["support_tickets"] = await db[Collections.SUPPORT_TICKETS].find(
        {"user_id": user_id}, {f: 1 for f in ("ticket_number", "category", "subject", "description", "status", "reply_message", "created_at")}).to_list(None)

    fd, path = tempfile.mkstemp(suffix=".zip", prefix="verisem_data_")
    try:
        with os.fdopen(fd, "wb") as raw, zipfile.ZipFile(raw, "w", zipfile.ZIP_DEFLATED) as archive:
            missing = []
            for name, url in files:
                try:
                    content = await cv_files.load(url)
                except Exception:
                    logger.exception("A file could not be added to the data export of %s", user_id)
                    missing.append(name)
                    continue
                await asyncio.to_thread(archive.writestr, name, content)
            data["files_not_included"] = missing
            archive.writestr("du-lieu.json", json.dumps(_plain(data), ensure_ascii=False, indent=2))
    except BaseException:
        cv_files.remove(path)
        raise
    return path
