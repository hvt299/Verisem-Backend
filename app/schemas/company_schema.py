from pydantic import BaseModel, Field, field_validator, EmailStr
from typing import Optional, List, Dict
from datetime import datetime
import re
from app.schemas.shared_schema import LocationDetail, KYCDocument
from app.schemas.common_schema import CompanyStatus

class SocialLinks(BaseModel):
    facebook: Optional[str] = None
    linkedin: Optional[str] = None
    youtube: Optional[str] = None

class CompanyCreate(BaseModel):
    name: str = Field(..., example="TechCorp VN")
    tax_code: str = Field(..., description="Mã số thuế doanh nghiệp — bắt buộc để xác minh")
    industries: List[str] = Field(default=["other"], description="Danh sách mã ngành (VD: ['it', 'finance']). Phần tử đầu tiên là Primary Industry.")
    size: Optional[str] = Field(default=None, example="50-100 nhân sự")

    @field_validator("industries")
    def validate_industries(cls, v):
        if not v or len(v) == 0:
            return ["other"]
        if len(v) > 3:
            raise ValueError("Chỉ được chọn tối đa 3 ngành nghề cho một công ty.")
        from app.services.industry_codes import check_company_industries
        return check_company_industries(v)
    website: Optional[str] = None
    
    location: Optional[LocationDetail] = None 
    
    logo_url: Optional[str] = None
    banner_url: Optional[str] = None
    description: Optional[str] = Field(default=None, description="Giới thiệu công ty (trang public)")
    
    # Các trường mới bổ sung
    gallery_urls: List[str] = Field(default_factory=list, description="Thư viện ảnh môi trường làm việc (Max 5)")
    social_links: Optional[SocialLinks] = None
    benefits: List[str] = Field(default_factory=list, description="Danh sách các phúc lợi nổi bật (Tags)")
    
    legal_representative_name: Optional[str] = None
    kyc_documents: List[KYCDocument] = Field(default_factory=list, description="Danh sách giấy tờ pháp lý")

    @field_validator("tax_code")
    def validate_tax_code_format(cls, v):
        if not re.match(r"^\d{10}(-\d{3})?$", v):
            raise ValueError("Mã số thuế không đúng định dạng (10 số, có thể kèm mã chi nhánh 3 số).")
        return v

class CompanyVerifyAction(BaseModel):
    approve: bool
    rejection_reason: Optional[str] = Field(default=None, description="Bắt buộc nếu approve=False")

    @field_validator("rejection_reason")
    def require_reason_if_rejected(cls, v, info):
        if info.data.get("approve") is False and not v:
            raise ValueError("Cần nêu lý do khi từ chối duyệt công ty.")
        return v

class DepartmentCreate(BaseModel):
    """P3 group 3: departments are an organisational label only (decided 05/12); access still
    follows job assignment. The company comes from the session, not from the payload."""
    name: str = Field(..., min_length=1, max_length=100, example="Phòng Backend")
    description: Optional[str] = Field(default=None, max_length=500)

class DepartmentUpdate(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=100)
    description: Optional[str] = Field(default=None, max_length=500)

class DepartmentResponse(BaseModel):
    id: str
    company_id: str
    name: str
    description: Optional[str] = None
    member_count: int = 0
    job_count: int = 0
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None

class CompanyResponse(CompanyCreate):
    id: str
    status: CompanyStatus
    
    current_plan_id: Optional[str] = None
    current_period_start: Optional[datetime] = None
    current_period_end: Optional[datetime] = None
    credits_remaining: int = Field(default=0)
    
    kyc_submitted_at: Optional[datetime] = None
    kyc_approved_at: Optional[datetime] = None
    verified_at: Optional[datetime] = None
    
    view_count: int = Field(default=0)
    profile_view_count: int = Field(default=0, description="Số lượt ứng viên chủ động xem trang thông tin công ty")
    follower_count: int = Field(default=0, description="Tổng số lượt lưu công ty từ bảng SavedCompany")
    
    avg_rating: float = Field(default=0.0)
    review_count: int = Field(default=0)
    company_response: Optional[dict] = None
    created_at: datetime
    updated_at: Optional[datetime] = None

class InviteMemberPayload(BaseModel):
    email: EmailStr
    department_id: Optional[str] = Field(default=None, description="ID của phòng ban (tuỳ chọn)")
    department_roles: List[str] = Field(default=["viewer"], description="Quyền hạn: 'interviewer', 'recruiter', 'viewer'")

class AssignMemberPayload(BaseModel):
    department_id: Optional[str] = Field(default=None, description="ID phòng ban (None để gỡ nhân sự khỏi phòng)")
