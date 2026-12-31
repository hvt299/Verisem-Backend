
import httpx
import os
from fastapi import HTTPException

async def verify_turnstile(token: str):
    # Chỉ dùng khi chạy local / test tự động. KHÔNG bật trên production
    if os.getenv("DISABLE_TURNSTILE", "false").lower() == "true":
        return True

    secret = os.getenv('CLOUDFLARE_TURNSTILE_SECRET')
    if not secret:
        raise HTTPException(status_code=500, detail="Hệ thống chưa được cấu hình CLOUDFLARE_TURNSTILE_SECRET.")
    
    if not token:
        raise HTTPException(status_code=400, detail="Vui lòng hoàn thành xác minh Cloudflare trước khi tiếp tục.")

    async with httpx.AsyncClient(timeout=10.0) as client:
        try:
            response = await client.post(
                "https://challenges.cloudflare.com/turnstile/v0/siteverify",
                data={
                    "secret": secret,
                    "response": token
                }
            )
            result = response.json()
        except (httpx.RequestError, ValueError):
            raise HTTPException(status_code=503, detail="Không kết nối được máy chủ xác minh Cloudflare. Vui lòng thử lại.")

    if not result.get("success"):
        raise HTTPException(status_code=400, detail="Xác minh Cloudflare thất bại hoặc đã hết hạn. Vui lòng xác minh lại.")
    return True

import logging
import secrets
import hashlib
import time
import urllib.parse
from datetime import datetime, timezone, timedelta
import httpx
import jwt
import os
from bson import ObjectId
from fastapi import HTTPException, BackgroundTasks
from fastapi.responses import JSONResponse

from app.services.domain.subscription_service import SubscriptionService, OWNER_COMPANY, OWNER_APPLICANT
from app.schemas.common_schema import UserRole, CompanyStatus, JobStatus, utc_now, AuditAction, ApplicationSource
from app.repositories.user_repository import UserRepository
from app.repositories.company_repository import CompanyRepository
from app.repositories.job_repository import JobRepository
from app.repositories.refresh_token_repository import RefreshTokenRepository
from app.repositories.applicant_profile_repository import ApplicantProfileRepository
from app.repositories.cv_repository import CVRepository
from app.repositories.application_repository import ApplicationRepository
from app.repositories.subscription_plan_repository import SubscriptionPlanRepository
from app.services import consent
from app.services.audit_service import log_action
from app.services.consent import TERMS_VERSION
from app.services.email_service import OPTIONAL_EMAILS, email_language, wants_email, send_verification_email, send_reset_password_email
from app.core.security import (
    get_password_hash, verify_password, create_access_token, build_token_payload,
    encode_token, decode_token, revoke_user_tokens, TOKEN_EMAIL_VERIFY,
)
from app.middleware.rate_limit import login_failure_throttle, login_failure_email_ceiling, forgot_password_throttle

logger = logging.getLogger(__name__)

SELF_REGISTERABLE_ROLES = (UserRole.APPLICANT, UserRole.HR_OWNER)
LINKEDIN_CLIENT_ID = os.environ.get("LINKEDIN_CLIENT_ID", "")
LINKEDIN_CLIENT_SECRET = os.environ.get("LINKEDIN_CLIENT_SECRET", "")

# Request flag -> (purpose stored on the user, needed to create the account)
CONSENT_PURPOSES = {
    "terms_accepted": ("terms", True),
    "privacy_accepted": ("personal_data", True),
    "ai_transfer_accepted": ("ai_transfer_abroad", True),  # asked of applicants only
    "marketing_consent": ("marketing", False),
}

def consent_fields(req_data) -> dict:
    """S1: proof of what the new user ticked at sign-up, one entry per purpose (Law 91/2025/QH15, art. 9).
    A client that does not send a flag (older web build) can still register: nothing is recorded for
    that purpose, never a consent that was not given."""
    now = datetime.now(timezone.utc)
    consents = []
    for flag, (purpose, required) in CONSENT_PURPOSES.items():
        granted = getattr(req_data, flag, None)
        if granted is None:
            continue
        if required and not granted:
            raise HTTPException(status_code=400, detail="Vui lòng tích đủ các ô đồng ý bắt buộc để tạo tài khoản.")
        consents.append({"purpose": purpose, "granted": granted, "version": TERMS_VERSION, "at": now})
    return {"consents": consents} if consents else {}

CV_CONTENT = ("file_url", "raw_text", "candidate_info", "cv_vector_ref", "extracted_skills", "ai_mentor_reviews",
              "career_timeline", "warning_reply")
LETTER_CONTENT = ("file_url", "raw_text", "content")


async def erase_documents(repo, docs: list, fields: tuple) -> None:
    """Delete the files of CVs or cover letters from storage, and what was read from them."""
    from app.services.storage_service import delete_file_from_cloudinary
    now = utc_now()
    for doc in docs:
        for url in filter(None, [doc.get("file_url"), *(v.get("file_url") for v in doc.get("previous_versions") or [])]):
            try:
                await delete_file_from_cloudinary(url)
            except Exception:
                logger.exception("Could not delete file of %s %s", repo.collection_name, doc["id"])
        await repo.update_custom({"_id": ObjectId(doc["id"])},
                                 {"$set": {"erased_at": now, "deleted_at": now},
                                  "$unset": {f: "" for f in (*fields, "previous_versions")}}, include_deleted=True)


class AuthService:
    @staticmethod
    def _make_avatar_url(full_name: str) -> str:
        encoded_name = urllib.parse.quote(full_name)
        return f"https://ui-avatars.com/api/?name={encoded_name}&background=random&color=fff&size=200"

    @staticmethod
    def _company_industries(req_data) -> list:
        """`industries` (list, sent by the FE) wins; the legacy single `industry` is kept as a fallback."""
        industries = [i for i in (getattr(req_data, 'industries', None) or []) if i]
        legacy = getattr(req_data, 'industry', None)
        return industries[:3] or ([legacy] if legacy else ["other"])

    @staticmethod
    async def _create_company(req_data) -> str:
        company_doc = {
            "name": req_data.company_name,
            "tax_code": req_data.tax_code,
            "industries": AuthService._company_industries(req_data),
            "size": getattr(req_data, 'size', None),
            "address": getattr(req_data, 'address', None),
            "website": getattr(req_data, 'website', None),
            "status": CompanyStatus.PENDING_VERIFICATION.value,
            "created_at": datetime.now(timezone.utc)
        }

        company_id = await CompanyRepository.create(company_doc)
        from app.services.notify import notify_admins
        await notify_admins("Công ty mới chờ duyệt", f"{req_data.company_name} (MST {req_data.tax_code}) vừa đăng ký.",
                            "/admin/companies", entity={"type": "company", "id": str(company_id)})
        # Gói Free không cần bản ghi subscription, chỉ tặng credit khởi tạo (nếu có)
        await SubscriptionService.grant_free_credits(OWNER_COMPANY, str(company_id))
        return company_id

    @staticmethod
    async def register(payload, background_tasks: BackgroundTasks):
        await verify_turnstile(getattr(payload, "cf_turnstile_response", None))
        consents = consent_fields(payload)  # before anything is written

        if payload.invite_token:
            try:
                from app.services.company_members import tell_joined, usable_invitation
                token_data = await usable_invitation(payload.invite_token)
                if token_data.get("email") != payload.email:
                    raise HTTPException(status_code=400, detail="Email đăng ký không khớp email mời!")
                if await UserRepository.get_by_email(payload.email):
                    raise HTTPException(status_code=400, detail="Email đã tồn tại!")
                
                user_id = await UserRepository.create({
                    "email": payload.email,
                    "full_name": payload.full_name,
                    "hashed_password": get_password_hash(payload.password),
                    "avatar_url": AuthService._make_avatar_url(payload.full_name),
                    "original_avatar_url": AuthService._make_avatar_url(payload.full_name),
                    "role": token_data.get("role", UserRole.HR_MEMBER.value),
                    "company_id": token_data.get("company_id"),
                    "department_id": token_data.get("department_id"),
                    "department_roles": token_data.get("department_roles") or [],
                    "language": payload.language,
                    "is_verified": True,
                    "created_at": datetime.now(timezone.utc),
                    **consents,
                })
                
                if token_data.get("role") == UserRole.APPLICANT.value:
                    await ApplicantProfileRepository.create({"user_id": str(user_id), "created_at": datetime.now(timezone.utc)})
                await tell_joined(token_data, str(user_id), payload.full_name)
                return {"status": "success", "message": "Gia nhập thành công!"}
            except jwt.PyJWTError:
                raise HTTPException(status_code=400, detail="Link mời không hợp lệ.")

        if payload.role not in SELF_REGISTERABLE_ROLES:
            raise HTTPException(status_code=400, detail="Quyền đăng ký không hợp lệ.")
        if await UserRepository.get_by_email(payload.email):
            raise HTTPException(status_code=400, detail="Email này đã được đăng ký!")

        company_id = None
        if payload.role == UserRole.HR_OWNER:
            if not payload.company_name or not payload.tax_code:
                raise HTTPException(status_code=400, detail="Thiếu company_name/tax_code")
            company_id = await AuthService._create_company(payload)

        user_id = await UserRepository.create({
            "email": payload.email,
            "full_name": payload.full_name,
            "hashed_password": get_password_hash(payload.password),
            "avatar_url": AuthService._make_avatar_url(payload.full_name),
            "role": payload.role.value,
            "company_id": company_id,
            "language": payload.language,
            "is_verified": False,
            "created_at": datetime.now(timezone.utc),
            **consents,
        })

        if payload.role == UserRole.APPLICANT:
            profile_data = {"user_id": str(user_id), "created_at": datetime.now(timezone.utc)}
            
            await ApplicantProfileRepository.create(profile_data)
            await SubscriptionService.grant_free_credits(OWNER_APPLICANT, str(user_id))

        verify_token = encode_token(TOKEN_EMAIL_VERIFY, {"sub": str(user_id)}, timedelta(days=1))
        send_verification_email(background_tasks, payload.email, payload.full_name, verify_token, lang=payload.language or "vi")
        return {"status": "success", "message": "Đăng ký thành công! Vui lòng kiểm tra email."}

    @staticmethod
    async def _log_admin_login(user, succeeded: bool, note: str) -> None:
        """Sign-ins to the admin accounts only: those of the other roles are not recorded."""
        if user and user.get("role") == UserRole.ADMIN.value:
            action = AuditAction.LOGIN_SUCCEEDED if succeeded else AuditAction.LOGIN_FAILED
            await log_action(actor_id=str(user["id"]), actor_role=UserRole.ADMIN.value, action=action.value,
                             target_type="user", target_id=str(user["id"]), note=note)

    @staticmethod
    async def login(credentials, client_ip: str = ""):
        await verify_turnstile(credentials.cf_turnstile_response)

        # SEC-15: per (email, IP) lockout plus a looser per-email ceiling (see rate_limit.py)
        email_key = (credentials.email or "").strip().lower()
        pair_key = f"{email_key}|{client_ip}"
        login_failure_throttle.ensure_allowed(pair_key)
        login_failure_email_ceiling.ensure_allowed(email_key)

        user = await UserRepository.get_by_email(credentials.email)
        if not user or not user.get("hashed_password") or not verify_password(credentials.password, user["hashed_password"]):
            login_failure_email_ceiling.hit(email_key)
            login_failure_throttle.hit(pair_key)
            await AuthService._log_admin_login(user, False, f"Sai mật khẩu, từ {client_ip or 'không rõ IP'}")
            raise HTTPException(status_code=401, detail="Email hoặc mật khẩu sai")
        login_failure_throttle.reset(pair_key)
        if not user.get("is_verified", False):
            raise HTTPException(status_code=401, detail="Chưa kích hoạt email!")
        await AuthService._log_admin_login(user, True, f"Từ {client_ip or 'không rõ IP'}")
        return {"access_token": create_access_token(build_token_payload(user)), "token_type": "bearer"}

    @staticmethod
    async def anonymize_applications(user_id: str, name: str = "Ứng viên đã xóa tài khoản", reason: str = "account_deleted"):
        """P3 group 3 (section 3.1): the applications of a deleted account kept the name, e-mail and
        phone in cv_snapshot. Mask them, withdraw the open ones, and drop the person from every
        company's talent pool (applicant_anonymized_at)."""
        from app.schemas.common_schema import ApplicationStatus
        now = utc_now()
        from app.services.retention import without_cv_text
        masked = {"full_name": name}
        open_statuses = [ApplicationStatus.NEW.value, ApplicationStatus.REVIEWING.value,
                         ApplicationStatus.INTERVIEW.value, ApplicationStatus.OFFERED.value]
        for query in ({"applicant_user_id": user_id}, {"sourced_from_applicant_user_id": user_id}):
            apps = await ApplicationRepository.find_many(dict(query), projection={"status": 1, "ai_score": 1}, limit=0)
            for app in apps:
                update = {"$set": {"ai_score": without_cv_text(app.get("ai_score")), "cv_snapshot.candidate_info": masked, "cv_snapshot.display_name": masked["full_name"],
                                   "applicant_anonymized_at": now, "updated_at": now},
                          "$unset": {"messages": "", "screening_answers": "", "offer_request.candidate_message": "", "onboarding.note": "", "onboarding.documents": "", "cv_snapshot.warning_reply": "", "offer_detail.response_note": ""}}
                if app.get("status") in open_statuses:
                    update["$set"]["status"] = ApplicationStatus.WITHDRAWN.value
                    update["$push"] = {"status_history": {"from_status": app.get("status"),
                                                          "to_status": ApplicationStatus.WITHDRAWN.value,
                                                          "changed_by_user_id": user_id, "changed_at": now,
                                                          "reason": reason}}
                await ApplicationRepository.update_custom({"_id": ObjectId(app["id"])}, update)
                if app.get("status") in open_statuses:
                    from app.services.application_workflow import cancel_open_rounds
                    await cancel_open_rounds(app["id"], reason)
        from app.database.config import get_db, Collections
        ids = [a["id"] for a in await ApplicationRepository.find_many({"applicant_user_id": user_id}, projection={"_id": 1}, limit=0)]
        await get_db()[Collections.INTERVIEWS].update_many({"application_id": {"$in": ids}, "candidate_response": {"$ne": None}},
                                                           {"$set": {"candidate_response.note": None}})
        # What the applicant did, told to HR with their name and words.
        await get_db()[Collections.NOTIFICATIONS].delete_many({"sender_id": user_id})

    @staticmethod
    async def erase_applicant_files(user_id: str):
        """Decided 06/12 (P3, question "how long may HR keep the CV file"): when an applicant deletes
        the account, the files of their CVs and cover letters are deleted from storage at once, and
        the text extracted from them (name, contact, raw text, vectors) is removed. Applications keep
        their score and the masked candidate data, without the file. Re-scoring skips these CVs."""
        from app.repositories.cover_letter_repository import CoverLetterRepository
        now = utc_now()
        for repo, fields in ((CVRepository, CV_CONTENT), (CoverLetterRepository, LETTER_CONTENT)):
            docs = await repo.find_many({"owner_user_id": user_id}, projection={"file_url": 1, "previous_versions": 1}, limit=0, include_deleted=True)
            await erase_documents(repo, docs, fields)
        from app.database.config import get_db, Collections
        await get_db()[Collections.APPLICATIONS].update_many(
            {"$or": [{"applicant_user_id": user_id}, {"sourced_from_applicant_user_id": user_id}]},
            {"$set": {"cv_snapshot.file_url": None, "cv_snapshot.file_erased_at": now},
             "$unset": {"cv_snapshot.raw_text": ""}})

    @staticmethod
    async def anonymize(current_user):
        user = await UserRepository.get_by_id(current_user.id)
        if user.get("role") == UserRole.HR_OWNER.value and user.get("company_id"):
            from app.services.company_closing import closure
            hr_count = await UserRepository.count_documents({"company_id": user["company_id"], "role": {"$in": [UserRole.HR_OWNER.value, UserRole.HR_MEMBER.value]}})
            if hr_count > 1:
                raise HTTPException(status_code=400, detail="Công ty còn thành viên khác. Hãy xóa họ khỏi công ty trước khi xóa tài khoản.")
            await CompanyRepository.update(user["company_id"], {"status": CompanyStatus.SUSPENDED.value, "deleted_at": utc_now(),
                                                             "closure": closure(utc_now(), current_user.id)})
            await JobRepository.update_many({"company_id": user["company_id"], "status": JobStatus.OPEN.value}, {"status": JobStatus.CLOSED.value})

        anonymized_email = f"deleted_{int(time.time())}_{current_user.id}@anonymized.local"
        await UserRepository.update_custom(
            {"_id": ObjectId(current_user.id)},
            {"$set": {"email": anonymized_email, "hashed_password": get_password_hash(secrets.token_urlsafe(32)), "full_name": "Người dùng đã xóa", "is_active": False, "deleted_at": utc_now()},
             "$unset": {"phone": "", "bio": "", "github": "", "linkedin": "", "job_title_internal": ""},
             "$inc": {"token_version": 1}}
        )
        from app.services.company_workspace import forget_person
        await forget_person(current_user.id, user.get("email"))
        if user.get("role") == UserRole.APPLICANT.value:
            await ApplicantProfileRepository.update_custom({"user_id": current_user.id}, {"$set": {"deleted_at": utc_now()}, "$unset": {"phone": "", "address": ""}})
            await AuthService.anonymize_applications(current_user.id)
            await AuthService.erase_applicant_files(current_user.id)
            from app.repositories.user_interactions_repository import MatchingPreferencesRepository
            from app.services.company_review_service import remove_reviews_of
            await remove_reviews_of(current_user.id)
            await MatchingPreferencesRepository.delete_many({"applicant_user_id": current_user.id})
        if user.get("role") == UserRole.HR_MEMBER.value and user.get("company_id"):
            from app.services.company_members import release_member, tell_owners_what_is_left
            left = await release_member(current_user.id, user["company_id"])
            await tell_owners_what_is_left(user["company_id"], user.get("full_name") or "Thành viên", left)
        await RefreshTokenRepository.delete_many({"user_id": current_user.id})
        await log_action(actor_id=current_user.id, actor_role=user.get("role"), action=AuditAction.USER_ANONYMIZED, target_type="user", target_id=current_user.id, note="Xóa ẩn danh")
        return {"status": "success", "message": "Xóa và ẩn danh thành công."}

    @staticmethod
    async def verify(token: str, background_tasks: BackgroundTasks):
        try:
            payload = decode_token(token, TOKEN_EMAIL_VERIFY)
            user_id = payload.get("sub")

            modified_count = await UserRepository.update(user_id, {"is_verified": True})
            if modified_count == 0:
                raise HTTPException(status_code=400, detail="Tài khoản không tồn tại hoặc đã được xác thực.")

            user = await UserRepository.get_by_id(user_id)
            if user and user.get("role") == UserRole.APPLICANT.value:
                background_tasks.add_task(AuthService.merge_ghost_profiles, user_id, user.get("email"))

            return {"message": "Xác thực thành công! Tài khoản của bạn đã được kích hoạt."}
        except jwt.PyJWTError:
            raise HTTPException(status_code=400, detail="Link xác thực không hợp lệ hoặc đã hết hạn.")

    @staticmethod
    async def forgot_password(email: str, background_tasks: BackgroundTasks):
        # Chống spam email khôi phục vào cùng một hộp thư
        forgot_password_throttle.hit(email)

        user = await UserRepository.get_by_email(email)
        msg = "Nếu email tồn tại trên hệ thống, link khôi phục đã được gửi."
        if not user:
            return {"message": msg}

        reset_token = secrets.token_hex(32)
        hashed_token = hashlib.sha256(reset_token.encode()).hexdigest()

        await UserRepository.update(str(user.get("id")), {
            "reset_password_token": hashed_token,
            "reset_password_expires": datetime.now(timezone.utc) + timedelta(minutes=15)
        })

        send_reset_password_email(background_tasks, user["email"], user["full_name"], reset_token, lang=email_language(user))
        return {"message": msg}

    @staticmethod
    async def reset_password(payload):
        hashed_token = hashlib.sha256(payload.token.encode()).hexdigest()
        user = await UserRepository.find_one({
            "reset_password_token": hashed_token, 
            "reset_password_expires": {"$gt": datetime.now(timezone.utc)}
        })
        
        if not user:
            raise HTTPException(status_code=400, detail="Link khôi phục không hợp lệ hoặc đã hết hạn!")

        hashed_pw = get_password_hash(payload.new_password)
        await UserRepository.update_custom(
            {"_id": ObjectId(user.get("id"))},
            {"$set": {"hashed_password": hashed_pw}, "$unset": {"reset_password_token": "", "reset_password_expires": ""},
             "$inc": {"token_version": 1}}  # SEC-08: sessions opened with the old password end
        )
        return {"message": "Mật khẩu đã được đặt lại thành công! Bạn có thể đăng nhập."}

    @staticmethod
    async def _process_social_login(email: str, full_name: str, picture: str, social_request, background_tasks: BackgroundTasks):
        user = await UserRepository.get_by_email(email)
        if user and user.get("role") == UserRole.ADMIN.value:
            # An admin account is only as safe as its own password, not as the mailbox at Google or LinkedIn.
            await AuthService._log_admin_login(user, False, "Đăng nhập bằng Google hoặc LinkedIn bị từ chối")
            raise HTTPException(status_code=403, detail="Tài khoản quản trị đăng nhập bằng email và mật khẩu")

        if not user:
            consents = consent_fields(social_request)
            company_id, department, invited = None, {}, None
            assigned_role = social_request.role

            if social_request.invite_token:
                try:
                    from app.services.company_members import usable_invitation
                    token_data = invited = await usable_invitation(social_request.invite_token)
                    if token_data.get("email") != email:
                        raise HTTPException(status_code=400, detail="Email tài khoản xã hội không khớp với email được mời!")
                    assigned_role = token_data.get("role", UserRole.HR_MEMBER.value)
                    company_id = token_data.get("company_id")
                    department = {"department_id": token_data.get("department_id"),
                                  "department_roles": token_data.get("department_roles") or []}
                except jwt.PyJWTError:
                    raise HTTPException(status_code=400, detail="Link mời không hợp lệ hoặc đã hết hạn.")
            else:
                if not assigned_role:
                    return {
                        "action": "require_role", 
                        "message": "Vui lòng chọn vai trò để hoàn tất", 
                        "email": email
                    }

                if assigned_role not in SELF_REGISTERABLE_ROLES:
                    raise HTTPException(status_code=400, detail="Quyền đăng ký không hợp lệ qua mạng xã hội.")

                if assigned_role == UserRole.HR_OWNER:
                    if not social_request.company_name or not social_request.tax_code:
                        raise HTTPException(status_code=400, detail="company_name và tax_code là bắt buộc.")
                    company_id = await AuthService._create_company(social_request)

            hashed_pw = get_password_hash(secrets.token_urlsafe(32))
            final_avatar = picture if picture else AuthService._make_avatar_url(full_name)
            role_val = assigned_role.value if hasattr(assigned_role, 'value') else assigned_role

            new_user = {
                "email": email,
                "full_name": full_name,
                "hashed_password": hashed_pw,
                "avatar_url": final_avatar,
                "original_avatar_url": final_avatar,
                "role": role_val,
                "company_id": company_id,
                "language": social_request.language,
                "is_verified": True,
                "created_at": datetime.now(timezone.utc),
                **department,
                **consents,
            }
            user_id = await UserRepository.create(new_user)
            if invited:
                from app.services.company_members import tell_joined
                await tell_joined(invited, str(user_id), full_name)

            if role_val == UserRole.APPLICANT.value or role_val == UserRole.APPLICANT:
                profile_data = {"user_id": str(user_id), "created_at": datetime.now(timezone.utc), "deleted_at": None}
                
                await ApplicantProfileRepository.create(profile_data)
                await SubscriptionService.grant_free_credits(OWNER_APPLICANT, str(user_id))
                
            user = await UserRepository.get_by_id(user_id)

        else:
            # An invitation is accepted on the /invite page (company_members.accept_invitation): signing in
            # used to change the role and the company at once, without asking, even of another company's HR.
            update_fields = {}
            if not user.get("is_verified", False):
                update_fields["is_verified"] = True

            current_avatar = user.get("avatar_url", "")
            if picture and "ui-avatars.com" in current_avatar:
                update_fields["avatar_url"] = picture
                update_fields["original_avatar_url"] = picture

            if update_fields:
                update_fields["updated_at"] = datetime.now(timezone.utc)
                await UserRepository.update(str(user.get("id")), update_fields)
                user.update(update_fields)

        if user.get("role") == UserRole.APPLICANT.value or user.get("role") == UserRole.APPLICANT:
             background_tasks.add_task(AuthService.merge_ghost_profiles, str(user.get("id")), user.get("email"))

        return {"access_token": create_access_token(build_token_payload(user)), "token_type": "bearer"}

    @staticmethod
    async def _verify_google_access_token(access_token: str) -> dict:
        """SEC-05: the token must have been issued to Verisem's own OAuth client (aud) and the
        Google account's email must be verified. Returns the userinfo document."""
        client_id = os.getenv("GOOGLE_CLIENT_ID", "").strip()
        if not client_id:
            raise HTTPException(status_code=503, detail="Đăng nhập Google chưa được cấu hình (GOOGLE_CLIENT_ID).")
        if not access_token:
            raise ValueError("Thiếu access_token")

        async with httpx.AsyncClient(timeout=10.0) as client:
            info_res = await client.get("https://oauth2.googleapis.com/tokeninfo", params={"access_token": access_token})
            if info_res.status_code != 200:
                raise ValueError("Token không hợp lệ")
            tokeninfo = info_res.json()
            if client_id not in (tokeninfo.get("aud"), tokeninfo.get("azp")):
                raise ValueError("Token không được cấp cho Verisem")

            user_res = await client.get("https://www.googleapis.com/oauth2/v3/userinfo",
                                        headers={"Authorization": f"Bearer {access_token}"})
            if user_res.status_code != 200:
                raise ValueError("Token không hợp lệ")
            idinfo = user_res.json()

        if tokeninfo.get("sub") and idinfo.get("sub") != tokeninfo.get("sub"):
            raise ValueError("Token không khớp tài khoản")
        if not idinfo.get("email") or str(idinfo.get("email_verified")).lower() != "true":
            raise ValueError("Email Google chưa được xác minh")
        return idinfo

    @staticmethod
    async def google_login(social_request, background_tasks: BackgroundTasks):
        try:
            idinfo = await AuthService._verify_google_access_token(social_request.access_token)
        except (ValueError, httpx.RequestError):
            raise HTTPException(status_code=401, detail="Token từ Google không hợp lệ hoặc đã hết hạn")
        return await AuthService._process_social_login(idinfo['email'], idinfo.get('name', 'Người dùng Google'), idinfo.get('picture', ''), social_request, background_tasks)

    @staticmethod
    async def _exchange_linkedin_code(code: str, redirect_uri: str) -> str:
        async with httpx.AsyncClient() as client:
            token_res = await client.post(
                "https://www.linkedin.com/oauth/v2/accessToken",
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": redirect_uri,
                    "client_id": LINKEDIN_CLIENT_ID,
                    "client_secret": LINKEDIN_CLIENT_SECRET,
                },
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
        if token_res.status_code != 200:
            raise ValueError(f"Không thể đổi mã LinkedIn lấy access_token: {token_res.text}")
        
        access_token = token_res.json().get("access_token")
        if not access_token:
            raise ValueError("Phản hồi từ LinkedIn không chứa access_token")
        return access_token

    @staticmethod
    async def linkedin_login(social_request, background_tasks: BackgroundTasks):
        try:
            if not social_request.code or not social_request.redirect_uri:
                raise HTTPException(status_code=400, detail="Thiếu 'code' hoặc 'redirect_uri' để xác thực LinkedIn.")
            
            access_token = await AuthService._exchange_linkedin_code(social_request.code, social_request.redirect_uri)
            
            async with httpx.AsyncClient() as client:
                res = await client.get("https://api.linkedin.com/v2/userinfo", headers={"Authorization": f"Bearer {access_token}"})
                if res.status_code != 200:
                    raise ValueError("Token LinkedIn không hợp lệ")
                idinfo = res.json()
            if not idinfo.get('email') or idinfo.get('email_verified') is False:
                raise ValueError("Email LinkedIn chưa được xác minh")

            return await AuthService._process_social_login(idinfo.get('email'), idinfo.get('name', 'Người dùng LinkedIn'), idinfo.get('picture', ''), social_request, background_tasks)
        except (ValueError, httpx.RequestError) as e:
            # SEC-11: the message may carry LinkedIn's raw response; keep it in the log only.
            logger.warning("LinkedIn login refused: %s", e)
            raise HTTPException(status_code=401, detail="Token từ LinkedIn không hợp lệ hoặc đã hết hạn")

    @staticmethod
    async def get_profile(user_id: str):
        user = await UserRepository.get_by_id(user_id)
        if not user:
            raise HTTPException(status_code=404, detail="Không tìm thấy thông tin người dùng")

        profile = {}
        if user.get("role") == UserRole.APPLICANT.value:
            profile = await ApplicantProfileRepository.get_by_user_id(user_id) or {}
        hidden_ids = [ObjectId(i) for i in profile.get("hidden_from_company_ids") or [] if ObjectId.is_valid(i)]
        hidden_from = [{"id": c["id"], "name": c.get("name")} for c in await CompanyRepository.find_many(
            {"_id": {"$in": hidden_ids}}, projection={"name": 1}, limit=0)] if hidden_ids else []

        return {
            "id": user_id,
            "email": user["email"],
            "full_name": user.get("full_name", ""),
            "phone": user.get("phone", ""),
            "bio": user.get("bio", ""),
            "job_title_internal": user.get("job_title_internal", ""),
            "extension_phone": user.get("extension_phone", ""),
            "current_location": profile.get("current_location", {}),
            "portfolio": profile.get("portfolio", []),
            "linkedin": profile.get("linkedin", ""),
            "headline": profile.get("headline", ""),
            "expected_salary_min": profile.get("expected_salary_min"),
            "expected_salary_max": profile.get("expected_salary_max"),
            # "Cho nhà tuyển dụng tìm thấy tôi" (talent discovery, P3 group 3); off unless turned on
            "is_searchable": bool(profile.get("is_searchable", False)),
            "hidden_from_companies": hidden_from,
            "job_alerts": bool(profile.get("job_alerts", False)),
            "email_prefs": {kind: wants_email(user, kind) for kind in OPTIONAL_EMAILS},
            "avatar_url": user.get("avatar_url", ""),
            "role": user.get("role"),
            "company_id": user.get("company_id"),
            "language": user.get("language"),
            "policy": consent.state(user),
            "processing_stopped_at": user.get("processing_stopped_at"),
        }

    @staticmethod
    async def update_profile(user_id: str, profile_data):
        user = await UserRepository.get_by_id(user_id)
        if not user:
            raise HTTPException(status_code=404, detail="Không tìm thấy người dùng")

        user_update = {}
        for field in ("full_name", "phone", "bio", "job_title_internal", "extension_phone", "language"):
            value = getattr(profile_data, field, None)
            if value is not None:
                user_update[field] = value

        if getattr(profile_data, "email_prefs", None) is not None:
            user_update["email_prefs"] = {**(user.get("email_prefs") or {}), **profile_data.email_prefs}

        if profile_data.avatar is not None:
            user_update["avatar_url"] = profile_data.avatar
        elif getattr(profile_data, "avatar_url", None) is not None:
            user_update["avatar_url"] = profile_data.avatar_url

        if user_update:
            user_update["updated_at"] = datetime.now(timezone.utc)
            await UserRepository.update(user_id, user_update)

        if user.get("role") == UserRole.APPLICANT.value:
            if user.get("processing_stopped_at") and (getattr(profile_data, "is_searchable", None) or getattr(profile_data, "job_alerts", None)):
                from app.services.data_rights import STOPPED_DETAIL
                raise HTTPException(status_code=403, detail=STOPPED_DETAIL)
            profile_update = {}
            for field in ("linkedin", "portfolio", "industry_specific_data", "headline", "expected_salary_min", "expected_salary_max", "is_searchable", "job_alerts"):
                value = getattr(profile_data, field, None)
                if value is not None:
                    profile_update[field] = value
                    
            hidden = getattr(profile_data, "hidden_from_company_ids", None)
            if hidden is not None:
                known = await CompanyRepository.find_many(
                    {"_id": {"$in": [ObjectId(i) for i in hidden if ObjectId.is_valid(i)]}}, projection={"_id": 1}, limit=0)
                profile_update["hidden_from_company_ids"] = [c["id"] for c in known]

            if profile_data.external_cv_links is not None:
                profile_update["external_cv_links"] = [link.model_dump() for link in profile_data.external_cv_links]
            if profile_data.current_location is not None:
                profile_update["current_location"] = profile_data.current_location.model_dump(exclude_unset=True)

            if profile_update:
                profile_update["updated_at"] = datetime.now(timezone.utc)
                existing_profile = await ApplicantProfileRepository.get_by_user_id(user_id)
                if existing_profile:
                    await ApplicantProfileRepository.update(str(existing_profile.get("id")), profile_update)
                else:
                    profile_update.update({"user_id": user_id, "created_at": datetime.now(timezone.utc), "deleted_at": None})
                    await ApplicantProfileRepository.create(profile_update)

        return {"status": "success", "message": "Cập nhật thông tin thành công"}

    @staticmethod
    async def change_password(user_id: str, password_data):
        user = await UserRepository.get_by_id(user_id)
        if not user:
            raise HTTPException(status_code=404, detail="Không tìm thấy người dùng")

        if not user.get("hashed_password"):  # signed up with Google or LinkedIn
            raise HTTPException(status_code=400, detail="Tài khoản này đăng nhập bằng Google hoặc LinkedIn nên chưa có mật khẩu. "
                                                        "Hãy dùng \"Quên mật khẩu\" ở trang đăng nhập để tạo.")
        if not verify_password(password_data.current_password, user["hashed_password"]):
            raise HTTPException(status_code=400, detail="Mật khẩu hiện tại không đúng")

        await UserRepository.update(user_id, {
            "hashed_password": get_password_hash(password_data.new_password),
            "updated_at": datetime.now(timezone.utc)
        })
        # SEC-08: end every other session; the caller gets a fresh token for this one.
        await revoke_user_tokens(user_id)
        user = await UserRepository.get_by_id(user_id)
        return {"status": "success", "message": "Đổi mật khẩu thành công",
                "access_token": create_access_token(build_token_payload(user))}

    @staticmethod
    async def merge_ghost_profiles(user_id: str, email: str):
        try:
            # find_many returns formatted documents ("id"); limit=0 = no limit. HR-sourced applications
            # reference the CV through cv_snapshot.cv_document_id (cv_id only on applicant uploads).
            ghost_cvs = await CVRepository.find_many({"candidate_info.email": email, "owner_user_id": {"$ne": user_id}}, limit=0)
            if not ghost_cvs:
                return

            for cv in ghost_cvs:
                cv_id = str(cv.get("id"))
                await CVRepository.update(cv_id, {"owner_user_id": user_id})

                ghost_apps = await ApplicationRepository.find_many(
                    {"$or": [{"cv_id": cv_id}, {"cv_snapshot.cv_document_id": cv_id}],
                     "source": ApplicationSource.HR_SOURCED.value}, limit=0)
                for app in ghost_apps:
                    await ApplicationRepository.update(str(app.get("id")), {"applicant_user_id": user_id})

            # The user id identifies the account; the e-mail address stays out of the logs.
            logger.info("Ghost merge: %d CV(s) attached to user %s", len(ghost_cvs), user_id)
        except Exception:
            logger.exception("Ghost merge failed for user %s", user_id)