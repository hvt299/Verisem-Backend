import hashlib
import hmac
import os
from datetime import datetime, timezone, timedelta
from typing import Optional, Dict, Any

import jwt
from bson import ObjectId
from passlib.context import CryptContext
from pydantic import BaseModel, EmailStr
from fastapi import Depends, HTTPException, status, Request
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from qstash import Receiver

from app.schemas.common_schema import UserRole
from app.repositories.user_repository import UserRepository

JWT_SECRET = os.environ["JWT_SECRET"]
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = int(os.getenv("JWT_EXPIRATION_MINUTES", 1440))
# An admin session reaches every company and applicant, so it is short.
ADMIN_TOKEN_EXPIRE_MINUTES = int(os.getenv("ADMIN_SESSION_MINUTES") or 120)

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")

bearer_scheme = HTTPBearer(auto_error=False)

class CurrentUser(BaseModel):
    id: str
    email: EmailStr
    role: UserRole
    company_id: Optional[str] = None
    department_id: Optional[str] = None

def verify_password(plain_password: str, hashed_password: str):
    pre_hashed_password = hashlib.sha256(plain_password.encode()).hexdigest()
    return pwd_context.verify(pre_hashed_password, hashed_password)

def get_password_hash(password: str):
    pre_hashed_password = hashlib.sha256(password.encode()).hexdigest()
    return pwd_context.hash(pre_hashed_password)

# ---------------------------------------------------------------------
# Tokens (SEC-04): every JWT carries its purpose in `typ` and `aud` and is signed with
# a key derived from JWT_SECRET for that purpose, so an email-verification or invite
# token can never be replayed as an access token.
# ---------------------------------------------------------------------
TOKEN_ACCESS = "access"
TOKEN_EMAIL_VERIFY = "email_verify"
TOKEN_INVITE = "invite"
TOKEN_EMAIL_CHANGE = "email_change"
TOKEN_FILE = "file"  # SEC-06: short-lived link to a private file (app/core/file_links.py)
_TOKEN_PURPOSES = (TOKEN_ACCESS, TOKEN_EMAIL_VERIFY, TOKEN_INVITE, TOKEN_EMAIL_CHANGE, TOKEN_FILE)


def _signing_key(purpose: str) -> bytes:
    if purpose not in _TOKEN_PURPOSES:
        raise ValueError(f"Unknown token purpose: {purpose}")
    return hmac.new(JWT_SECRET.encode(), f"verisem:{purpose}".encode(), hashlib.sha256).digest()


def encode_token(purpose: str, claims: dict, expires_delta: timedelta) -> str:
    now = datetime.now(timezone.utc)
    payload = {**claims, "typ": purpose, "aud": f"verisem:{purpose}", "iat": now, "exp": now + expires_delta}
    return jwt.encode(payload, _signing_key(purpose), algorithm=ALGORITHM)


def decode_token(token: str, purpose: str, verify_exp: bool = True) -> dict:
    """Verify signature, expiry (unless verify_exp=False), audience and type. Raises jwt.PyJWTError on any mismatch."""
    payload = jwt.decode(
        token, _signing_key(purpose), algorithms=[ALGORITHM],
        audience=f"verisem:{purpose}", options={"require": ["exp", "aud", "typ"], "verify_exp": verify_exp},
    )
    if payload.get("typ") != purpose:
        raise jwt.InvalidTokenError("Wrong token type")
    return payload


def build_token_payload(user: dict) -> dict:
    return {
        "sub": str(user.get("id")),
        "email": user["email"],
        "role": user.get("role", UserRole.APPLICANT.value),
        "company_id": user.get("company_id"),
        # SEC-08: bumping users.token_version revokes every token issued before.
        "tv": int(user.get("token_version") or 0),
    }

def session_minutes(role: Optional[str]) -> int:
    return min(ADMIN_TOKEN_EXPIRE_MINUTES, ACCESS_TOKEN_EXPIRE_MINUTES) if role == UserRole.ADMIN.value else ACCESS_TOKEN_EXPIRE_MINUTES


def create_access_token(data: dict):
    return encode_token(TOKEN_ACCESS, data, timedelta(minutes=session_minutes(data.get("role"))))


def token_from_request(request: Request, credentials: Optional[HTTPAuthorizationCredentials] = None) -> Optional[str]:
    if credentials:
        return credentials.credentials
    if request.cookies.get("token"):
        return request.cookies.get("token")
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        return auth_header.split(" ", 1)[1]
    return None


async def revoke_user_tokens(user_id: str) -> None:
    """SEC-08: invalidate every access token of the user (logout, password change/reset)."""
    if ObjectId.is_valid(user_id):
        await UserRepository.update_custom({"_id": ObjectId(user_id)}, {"$inc": {"token_version": 1}}, include_deleted=True)


_CREDENTIALS_DETAIL = "Không thể xác thực thông tin (Token không hợp lệ, đã hết hạn hoặc tài khoản bị khóa)"


async def _resolve_user(token: Optional[str]) -> CurrentUser:
    """Map an access token to its user; raises 401/403 HTTPException when it must be refused."""
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=_CREDENTIALS_DETAIL,
        headers={"WWW-Authenticate": "Bearer"},
    )
    if not token:
        raise credentials_exception

    try:
        payload = decode_token(token, TOKEN_ACCESS)
    except jwt.PyJWTError:
        raise credentials_exception
    user_id = payload.get("sub")
    if not user_id:
        raise credentials_exception

    user = await UserRepository.get_by_id(user_id)
    if not user or user.get("deleted_at") is not None:
        raise credentials_exception
    if int(payload.get("tv") or 0) != int(user.get("token_version") or 0):
        raise credentials_exception

    if not user.get("is_active", True):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Tài khoản của bạn đã bị khóa."
        )
    if not user.get("is_verified", False):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Tài khoản chưa kích hoạt email."
        )

    return CurrentUser(
        id=str(user.get("id")),
        email=user["email"],
        role=UserRole(user.get("role", UserRole.APPLICANT.value)),
        company_id=user.get("company_id"),
        department_id=user.get("department_id")
    )


async def get_current_user(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(bearer_scheme)
) -> CurrentUser:
    return await _resolve_user(token_from_request(request, credentials))

async def get_current_user_optional(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(bearer_scheme)
) -> Optional[CurrentUser]:
    token = token_from_request(request, credentials)
    if not token:
        return None
    try:
        return await _resolve_user(token)
    except HTTPException:
        return None

async def require_admin(current_user: CurrentUser = Depends(get_current_user)) -> CurrentUser:
    if current_user.role != UserRole.ADMIN:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Truy cập bị từ chối: Yêu cầu đặc quyền Quản trị viên (Admin)."
        )
    return current_user

async def require_hr(current_user: CurrentUser = Depends(get_current_user)) -> CurrentUser:
    if current_user.role not in [UserRole.HR_OWNER, UserRole.HR_MEMBER]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Truy cập bị từ chối: Yêu cầu đặc quyền Nhân sự (HR)."
        )
    return current_user

async def require_hr_or_admin(current_user: CurrentUser = Depends(get_current_user)) -> CurrentUser:
    if current_user.role not in [UserRole.HR_OWNER, UserRole.HR_MEMBER, UserRole.ADMIN]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Truy cập bị từ chối: Yêu cầu đặc quyền Nhân sự (HR) hoặc Admin."
        )
    return current_user

async def get_scope_filter(current_user: CurrentUser = Depends(get_current_user)) -> Dict[str, Any]:
    if current_user.role == UserRole.ADMIN:
        return {}
        
    elif current_user.role == UserRole.HR_OWNER:
        if not current_user.company_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Tài khoản HR Owner chưa được gắn với công ty nào."
            )
        return {"company_id": current_user.company_id}
        
    elif current_user.role == UserRole.HR_MEMBER:
        if not current_user.company_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Tài khoản HR Member chưa được gắn với công ty nào."
            )
        # COR-08: jobs, CVs and applications carry no department_id, so adding it to the
        # filter hid every record from an HR Member placed in a department. This is the
        # company-wide ownership filter; what a member may SEE is narrowed further by
        # get_job_scope_filter / get_application_scope_filter / get_cv_scope_filter (P3 group 3:
        # a member sees only the jobs assigned to them), and writes go through ensure_job_manager.
        return {"company_id": current_user.company_id}
        
    elif current_user.role == UserRole.APPLICANT:
        return {"applicant_user_id": current_user.id}
        
    return {"_id": None}


def is_hr_member(current_user) -> bool:
    return current_user.role == UserRole.HR_MEMBER.value


async def member_job_ids(current_user) -> list:
    """Ids (str) of the jobs of the member's company that are assigned to the member."""
    from app.repositories.job_repository import JobRepository
    jobs = await JobRepository.find_many(
        {"company_id": current_user.company_id, "assigned_hr_ids": current_user.id},
        projection={"_id": 1}, limit=0,
    )
    return [j["id"] for j in jobs]


async def get_job_scope_filter(current_user: CurrentUser = Depends(get_current_user)) -> Dict[str, Any]:
    """Jobs the user may see. P3 group 3 (decided 05/12): an HR Member sees only the jobs assigned
    to them; the Owner sees every job of the company (by role, so also in the Member view)."""
    scope = await get_scope_filter(current_user)
    if is_hr_member(current_user):
        scope["assigned_hr_ids"] = current_user.id
    return scope


async def get_application_scope_filter(current_user: CurrentUser = Depends(get_current_user)) -> Dict[str, Any]:
    """Applications the user may see: for an HR Member, only those of the jobs assigned to them."""
    scope = await get_scope_filter(current_user)
    if is_hr_member(current_user):
        scope["job_id"] = {"$in": await member_job_ids(current_user)}
    return scope


async def get_cv_scope_filter(current_user: CurrentUser = Depends(get_current_user)) -> Dict[str, Any]:
    """Company CVs (uploaded by HR, `cvs.company_id`) the user may see. An HR Member sees the CVs
    they uploaded and the CVs placed in the jobs assigned to them."""
    scope = await get_scope_filter(current_user)
    if not is_hr_member(current_user):
        return scope
    from app.repositories.application_repository import ApplicationRepository
    job_ids = await member_job_ids(current_user)
    cv_ids = await ApplicationRepository.distinct(
        "cv_snapshot.cv_document_id", {"company_id": current_user.company_id, "job_id": {"$in": job_ids}}
    ) if job_ids else []
    object_ids = [ObjectId(c) for c in cv_ids if c and ObjectId.is_valid(c)]
    scope["$or"] = [{"uploaded_by_user_id": current_user.id}, {"_id": {"$in": object_ids}},
                    # a newer version of a CV placed in one of their jobs (L7)
                    {"previous_versions.cv_id": {"$in": [str(o) for o in object_ids]}}]
    return scope


get_current_user_with_role = get_current_user

QSTASH_CURRENT_SIGNING_KEY = os.getenv("QSTASH_CURRENT_SIGNING_KEY", "")
QSTASH_NEXT_SIGNING_KEY = os.getenv("QSTASH_NEXT_SIGNING_KEY", "")

receiver = None
if QSTASH_CURRENT_SIGNING_KEY:
    receiver = Receiver(
        current_signing_key=QSTASH_CURRENT_SIGNING_KEY,
        next_signing_key=QSTASH_NEXT_SIGNING_KEY
    )

BACKEND_URL = os.getenv("BACKEND_URL", "http://localhost:8000")


async def require_qstash_signature(request: Request):
    # Fail closed (SEC-09): without a signing key nobody may call the internal webhook.
    if receiver is None:
        raise HTTPException(status_code=503, detail="QStash webhook is not configured")

    signature = request.headers.get("Upstash-Signature")
    if not signature:
        raise HTTPException(status_code=401, detail="Missing Upstash-Signature header")

    body = await request.body()
    try:
        # QStash signs the destination URL it was given (BACKEND_URL + path), which differs from
        # request.url behind Render's TLS-terminating proxy (http vs https).
        receiver.verify(
            body=body.decode("utf-8"),
            signature=signature,
            url=f"{BACKEND_URL.rstrip('/')}{request.url.path}"
        )
        return True
    except Exception:
        raise HTTPException(status_code=401, detail="Invalid webhook signature")

async def ensure_job_manager(job_id: str, current_user):
    from app.repositories.job_repository import JobRepository
    from app.schemas.common_schema import UserRole
    from fastapi import HTTPException
    if current_user.role == UserRole.HR_MEMBER.value:
        job = await JobRepository.get_by_id(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Job not found")
        assigned_hr_ids = job.get('assigned_hr_ids', [])
        if current_user.id not in assigned_hr_ids:
            raise HTTPException(status_code=403, detail="Permission denied. You are not assigned to this job.")
