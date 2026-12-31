import os
from typing import List, Literal, Optional
import re
from fastapi import APIRouter, Depends, Body, BackgroundTasks, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, EmailStr, Field, field_validator

from app.middleware.rate_limit import limiter, user_key, client_ip
from app.schemas.common_schema import UserRole
from app.schemas.user_schema import UserCreate
from app.schemas.auth_schema import UserLogin, Token
from app.schemas.shared_schema import LocationDetail
from app.core.security import (
    CurrentUser, get_current_user, get_current_user_optional, revoke_user_tokens, TOKEN_ACCESS, decode_token, session_minutes,
)
from app.services import account_data, company_closing, consent, cv_files, data_rights
from app.services.domain.auth_service import AuthService
from app.services.industry_codes import check_company_industries, check_industry

# ---------------------------------------------------------------------
# Helper & DTOs
# ---------------------------------------------------------------------
def validate_strong_password(v: str) -> str:
    pattern = r"^(?=.*[a-z])(?=.*[A-Z])(?=.*\d)(?=.*[@$!%*?&#+\-_=])[A-Za-z\d@$!%*?&#+\-_=]{8,}$"
    if not re.match(pattern, v):
        raise ValueError("Mật khẩu phải từ 8 ký tự, gồm ít nhất 1 chữ hoa, 1 chữ thường, 1 số và 1 ký tự đặc biệt.")
    return v

class RegisterRequest(UserCreate):
    company_name: Optional[str] = Field(
        default=None,
        description="Bắt buộc nếu role=hr_owner — server dùng để tạo company mới.",
    )
    tax_code: Optional[str] = Field(
        default=None,
        description="Mã số thuế, bắt buộc nếu role=hr_owner"
    )
    industry: Optional[str] = Field(default=None, description="Cũ: một mã ngành. Dùng `industries`.")
    industries: Optional[List[str]] = Field(default=None, description="Mã ngành của công ty (tối đa 3), phần tử đầu là ngành chính.")
    size: Optional[str] = Field(default=None)
    address: Optional[str] = Field(default=None)
    website: Optional[str] = Field(default=None)
    invite_token: Optional[str] = Field(default=None, description="Token từ email mời")
    language: Optional[Literal["vi", "en"]] = Field(default=None, description="Ngôn ngữ đang chọn trên web, dùng cho email")
    terms_accepted: Optional[bool] = Field(default=None, description="Đồng ý Điều khoản dịch vụ. Server lưu từng lựa chọn kèm thời điểm và phiên bản.")
    privacy_accepted: Optional[bool] = Field(default=None, description="Đồng ý xử lý dữ liệu cá nhân theo Chính sách Quyền riêng tư.")
    ai_transfer_accepted: Optional[bool] = Field(default=None, description="Ứng viên đồng ý gửi nội dung CV tới dịch vụ AI ở nước ngoài.")
    marketing_consent: Optional[bool] = Field(default=None, description="Đồng ý nhận tin tư vấn (tùy chọn).")
    cf_turnstile_response: Optional[str] = Field(default=None, description="Token xác minh Cloudflare Turnstile")

    @field_validator("industries")
    def validate_industries(cls, v):
        return check_company_industries(v)

    @field_validator("industry")
    def validate_industry(cls, v):
        return check_industry(v)

class ExternalCVLinkDTO(BaseModel):
    provider: str
    url: str
    is_primary: bool = False

class ProfileUpdate(BaseModel):
    full_name: Optional[str] = None
    avatar: Optional[str] = None
    avatar_url: Optional[str] = None
    phone: Optional[str] = None
    bio: Optional[str] = None
    job_title_internal: Optional[str] = None
    extension_phone: Optional[str] = None
    current_location: Optional[LocationDetail] = None
    linkedin: Optional[str] = None
    portfolio: Optional[list] = None
    industry_specific_data: Optional[dict] = None
    external_cv_links: Optional[list[ExternalCVLinkDTO]] = None
    is_searchable: Optional[bool] = None
    hidden_from_company_ids: Optional[List[str]] = Field(default=None, max_length=50, description="Công ty không được thấy tôi khi săn ứng viên")
    email_prefs: Optional[dict[Literal["messages", "interview_reminders", "saved_jobs", "job_changes"], bool]] = Field(
        default=None, description="Email được nhận; loại không ghi là vẫn nhận")
    job_alerts: Optional[bool] = Field(default=None, description="Nhận email việc phù hợp mỗi tuần")
    headline: Optional[str] = None
    expected_salary_min: Optional[int] = None
    expected_salary_max: Optional[int] = None
    language: Optional[Literal["vi", "en"]] = None

class PasswordChange(BaseModel):
    current_password: str
    new_password: str

    @field_validator("new_password")
    def validate_password(cls, v):
        return validate_strong_password(v)

class ResetPasswordRequest(BaseModel):
    token: str
    new_password: str

    @field_validator("new_password")
    def validate_password(cls, v):
        return validate_strong_password(v)

class SocialAuthRequest(BaseModel):
    access_token: Optional[str] = Field(
        default=None, description="Dùng cho Google — access_token thật lấy từ @react-oauth/google."
    )
    code: Optional[str] = Field(
        default=None, description="Dùng cho LinkedIn — authorization code, backend sẽ tự exchange lấy access_token."
    )
    redirect_uri: Optional[str] = Field(
        default=None, description="Bắt buộc kèm theo 'code' của LinkedIn — phải khớp redirect_uri lúc xin code."
    )
    role: Optional[UserRole] = None
    company_name: Optional[str] = Field(
        default=None, description="Bắt buộc nếu role=hr_owner và là user mới qua Google/LinkedIn."
    )
    tax_code: Optional[str] = Field(default=None)
    industry: Optional[str] = Field(default=None, description="Cũ: một mã ngành. Dùng `industries`.")
    industries: Optional[List[str]] = Field(default=None, description="Mã ngành của công ty (tối đa 3), phần tử đầu là ngành chính.")
    size: Optional[str] = Field(default=None)
    address: Optional[str] = Field(default=None)
    website: Optional[str] = Field(default=None)
    invite_token: Optional[str] = Field(default=None, description="Token từ email mời")
    language: Optional[Literal["vi", "en"]] = Field(default=None, description="Ngôn ngữ đang chọn trên web, dùng cho email")
    terms_accepted: Optional[bool] = Field(default=None, description="Đồng ý Điều khoản dịch vụ. Server lưu từng lựa chọn kèm thời điểm và phiên bản.")
    privacy_accepted: Optional[bool] = Field(default=None, description="Đồng ý xử lý dữ liệu cá nhân theo Chính sách Quyền riêng tư.")
    ai_transfer_accepted: Optional[bool] = Field(default=None, description="Ứng viên đồng ý gửi nội dung CV tới dịch vụ AI ở nước ngoài.")
    marketing_consent: Optional[bool] = Field(default=None, description="Đồng ý nhận tin tư vấn (tùy chọn).")

    @field_validator("industries")
    def validate_industries(cls, v):
        return check_company_industries(v)

    @field_validator("industry")
    def validate_industry(cls, v):
        return check_industry(v)

router = APIRouter(prefix="/api/v1/auth", tags=["Authentication"])

# =====================================================================
# ĐĂNG KÝ / XÁC THỰC EMAIL
# =====================================================================

@router.post("/register", status_code=201)
@limiter.limit("5/hour")
async def register_user(request: Request, response: Response, background_tasks: BackgroundTasks, payload: RegisterRequest = Body(...)):
    return await AuthService.register(payload, background_tasks)

@router.get("/verify")
@limiter.limit("20/minute")
async def verify_email(request: Request, response: Response, token: str, background_tasks: BackgroundTasks):
    return await AuthService.verify(token, background_tasks)

# =====================================================================
# ĐĂNG NHẬP & QUÊN MẬT KHẨU
# =====================================================================

def set_auth_cookie(response: Response, token: str) -> None:
    is_secure = os.getenv("ENVIRONMENT", "development").lower() == "production"
    response.set_cookie(
        key="token",
        value=token,
        httponly=True,
        secure=is_secure,
        samesite="lax",
        max_age=session_minutes(decode_token(token, TOKEN_ACCESS).get("role")) * 60,  # same lifetime as the JWT inside
        path="/"
    )

@router.post("/login", response_model=Token)
@limiter.limit("20/minute")
async def login_for_access_token(request: Request, response: Response, user_credentials: UserLogin = Body(...)):
    result = await AuthService.login(user_credentials, client_ip=client_ip(request))
    set_auth_cookie(response, result["access_token"])
    return result

@router.post("/logout")
async def logout(request: Request, response: Response):
    # SEC-08: a valid token is revoked server-side (all sessions of the user end), so a
    # copied token stops working too. Logging out never fails, even with a bad token.
    current_user = await get_current_user_optional(request, None)
    if current_user:
        await revoke_user_tokens(current_user.id)
    response.delete_cookie(key="token", path="/")
    return {"message": "Đăng xuất thành công"}

@router.post("/forgot-password")
@limiter.limit("10/hour")
async def forgot_password(request: Request, response: Response, background_tasks: BackgroundTasks, email: str = Body(..., embed=True)):
    return await AuthService.forgot_password(email, background_tasks)

@router.post("/reset-password")
@limiter.limit("10/hour")
async def reset_password(request: Request, response: Response, payload: ResetPasswordRequest):
    return await AuthService.reset_password(payload)

# =====================================================================
# SOCIAL OAUTH
# =====================================================================

@router.post("/google")
@limiter.limit("10/minute")
async def google_login(request: Request, response: Response, background_tasks: BackgroundTasks, social_request: SocialAuthRequest = Body(...)):
    result = await AuthService.google_login(social_request, background_tasks)
    if result.get("action") == "require_role":
        return JSONResponse(status_code=202, content=result)
    if "access_token" in result:
        set_auth_cookie(response, result["access_token"])
    return result

@router.post("/linkedin")
@limiter.limit("10/minute")
async def linkedin_login(request: Request, response: Response, background_tasks: BackgroundTasks, social_request: SocialAuthRequest = Body(...)):
    result = await AuthService.linkedin_login(social_request, background_tasks)
    if result.get("action") == "require_role":
        return JSONResponse(status_code=202, content=result)
    if "access_token" in result:
        set_auth_cookie(response, result["access_token"])
    return result

# =====================================================================
# PROFILE MANAGEMENT
# =====================================================================

@router.get("/profile")
async def get_profile(current_user: CurrentUser = Depends(get_current_user)):
    return await AuthService.get_profile(current_user.id)

@router.patch("/profile")
async def update_profile(profile_data: ProfileUpdate, current_user: CurrentUser = Depends(get_current_user)):
    return await AuthService.update_profile(current_user.id, profile_data)

@router.patch("/change-password")
@limiter.limit("5/hour", key_func=user_key)
async def change_password(request: Request, response: Response, password_data: PasswordChange, current_user: CurrentUser = Depends(get_current_user)):
    result = await AuthService.change_password(current_user.id, password_data)
    set_auth_cookie(response, result["access_token"])
    return result

@router.get("/me")
async def get_current_user_profile(current_user: CurrentUser = Depends(get_current_user)):
    profile_data = await AuthService.get_profile(current_user.id)
    return {
        "id": profile_data["id"],
        "email": profile_data["email"],
        "full_name": profile_data["full_name"],
        "avatar_url": profile_data["avatar_url"],
        "role": profile_data["role"],
        "company_id": profile_data["company_id"],
        "language": profile_data["language"],
        "policy": profile_data["policy"],
        "processing_stopped_at": profile_data["processing_stopped_at"],
        "company_closes_at": await company_closing.closes_at(current_user),
    }


class ConsentBody(BaseModel):
    purposes: List[str] = Field(default=[], max_length=10)


@router.post("/me/consents", tags=["Profile"])
async def accept_policy(payload: ConsentBody, current_user: CurrentUser = Depends(get_current_user)):
    return await consent.accept(current_user.id, payload.purposes)


@router.post("/me/policy-seen", tags=["Profile"])
async def policy_seen(current_user: CurrentUser = Depends(get_current_user)):
    await consent.notice_seen(current_user.id)
    return {"status": "success"}


async def _applicant_only(current_user: CurrentUser = Depends(get_current_user)) -> CurrentUser:
    if current_user.role != UserRole.APPLICANT.value:
        raise HTTPException(status_code=403, detail="Chức năng này dành cho tài khoản ứng viên")
    return current_user


@router.post("/me/processing/stop", tags=["Profile"])
async def stop_processing(current_user: CurrentUser = Depends(_applicant_only)):
    return await data_rights.stop(current_user)


@router.post("/me/processing/resume", tags=["Profile"])
async def resume_processing(payload: ConsentBody, current_user: CurrentUser = Depends(_applicant_only)):
    return await data_rights.resume(current_user, payload.purposes)


@router.post("/me/erase", tags=["Profile"])
@limiter.limit("5/hour", key_func=user_key)
async def erase_my_data(request: Request, response: Response, current_user: CurrentUser = Depends(_applicant_only)):
    return await data_rights.erase(current_user)

class EmailChangeRequest(BaseModel):
    new_email: EmailStr
    password: str = Field(..., max_length=200)


class EmailChangeConfirm(BaseModel):
    token: str = Field(..., max_length=2000)


@router.post("/me/email", tags=["Profile"])
@limiter.limit("5/hour", key_func=user_key)
async def change_email(request: Request, response: Response, payload: EmailChangeRequest, background_tasks: BackgroundTasks,
                       current_user: CurrentUser = Depends(get_current_user)):
    return await account_data.request_email_change(current_user.id, str(payload.new_email), payload.password, background_tasks)


@router.post("/confirm-email-change", tags=["Profile"])
@limiter.limit("20/hour")
async def confirm_email_change(request: Request, response: Response, payload: EmailChangeConfirm, background_tasks: BackgroundTasks):
    """Opened from the new mailbox, signed in or not. POST: a mail scanner that opens links changes nothing."""
    result = await account_data.confirm_email_change(payload.token, background_tasks)
    response.delete_cookie(key="token", path="/")
    return result


@router.get("/me/data", tags=["Profile"])
@limiter.limit("5/hour", key_func=user_key)
async def download_my_data(request: Request, background_tasks: BackgroundTasks, current_user: CurrentUser = Depends(get_current_user)):
    path = await account_data.export(current_user.id)
    background_tasks.add_task(cv_files.remove, path)
    return FileResponse(path, media_type="application/zip", filename="verisem_du_lieu_cua_toi.zip", background=background_tasks)


@router.delete("/me/anonymize", status_code=200, tags=["Profile"])
async def anonymize_account(current_user: CurrentUser = Depends(get_current_user)):
    return await AuthService.anonymize(current_user)