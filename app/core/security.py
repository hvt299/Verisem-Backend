import hashlib
import os
from datetime import datetime, timezone, timedelta
from typing import Optional, Dict, Any

import jwt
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

def build_token_payload(user: dict) -> dict:
    return {
        "sub": str(user.get("id")),
        "email": user["email"],
        "role": user.get("role", UserRole.APPLICANT.value),
        "company_id": user.get("company_id"),
    }

def create_access_token(data: dict):
    to_encode = data.copy()
    expire = datetime.now(timezone.utc) + timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    to_encode.update({"exp": expire.timestamp()})

    encoded_jwt = jwt.encode(to_encode, JWT_SECRET, algorithm=ALGORITHM)
    return encoded_jwt

async def get_current_user(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(bearer_scheme)
) -> CurrentUser:
    token = None
    if credentials:
        token = credentials.credentials
    elif request.cookies.get("token"):
        token = request.cookies.get("token")

    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Không thể xác thực thông tin (Token không hợp lệ, đã hết hạn hoặc tài khoản bị khóa)",
        headers={"WWW-Authenticate": "Bearer"},
    )
    if not token:
        raise credentials_exception

    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=[ALGORITHM])
        user_id: str = payload.get("sub")
        if user_id is None:
            raise credentials_exception
    except jwt.PyJWTError:
        raise credentials_exception

    user = await UserRepository.get_by_id(user_id)
    
    if not user or user.get("deleted_at") is not None:
        raise credentials_exception
        
    if not user.get("is_active", True):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Tài khoản của bạn đã bị khóa."
        )

    return CurrentUser(
        id=str(user.get("id")),
        email=user["email"],
        role=UserRole(user.get("role", UserRole.APPLICANT.value)),
        company_id=user.get("company_id"),
        department_id=user.get("department_id")
    )

async def get_current_user_optional(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(bearer_scheme)
) -> Optional[CurrentUser]:
    token = None
    if credentials:
        token = credentials.credentials
    elif request.cookies.get("token"):
        token = request.cookies.get("token")
    elif request.headers.get("Authorization", "").startswith("Bearer "):
        token = request.headers.get("Authorization").split(" ")[1]
        
    if not token:
        return None
        
    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=[ALGORITHM])
        user_id = payload.get("sub")
        if not user_id:
            return None
            
        user = await UserRepository.get_by_id(user_id)
        if not user or user.get("deleted_at") is not None or not user.get("is_active", True):
            return None
            
        return CurrentUser(
            id=str(user.get("id")),
            email=user["email"],
            role=UserRole(user.get("role", UserRole.APPLICANT.value)),
            company_id=user.get("company_id"),
            department_id=user.get("department_id")
        )
    except Exception:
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
        # filter hid every record from an HR Member placed in a department. Per-job access
        # of members is enforced by ensure_job_manager (assigned_hr_ids).
        return {"company_id": current_user.company_id}
        
    elif current_user.role == UserRole.APPLICANT:
        return {"applicant_user_id": current_user.id}
        
    return {"_id": None}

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
