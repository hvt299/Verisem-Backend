from pydantic import BaseModel, Field, field_validator
from typing import Annotated, Optional, List
from enum import Enum

class CompanyReviewUpsert(BaseModel):
    """A verified candidate's review of the recruitment experience (always shown anonymously)."""
    rating: int = Field(..., ge=1, le=5)
    comment: Optional[str] = Field(None, max_length=2000)

class CompanyReviewReply(BaseModel):
    """The Owner's public reply; an empty content removes the reply."""
    content: Optional[str] = Field(None, max_length=1000)

class CompanyReviewHide(BaseModel):
    reason: str = Field(..., min_length=1, max_length=500)

class SavedJobCreate(BaseModel):
    job_id: str = Field(...)

class SavedCompanyCreate(BaseModel):
    company_id: str = Field(..., description="ID công ty mà ứng viên muốn theo dõi")

class TalentPoolCreate(BaseModel):
    applicant_user_id: str = Field(..., description="ID ứng viên được đưa vào Talent Pool")
    notes: Optional[str] = Field(None, description="Ghi chú nội bộ của HR")
    tags: List[str] = Field(default=[], description="Keywords để filter (vd: 'React', 'Senior')")
    job_id: Optional[str] = Field(None, description="Tin vừa quét ra ứng viên này, để giữ lại điểm và kỹ năng khớp")

class RemoteFlexibilityEnum(str, Enum):
    REMOTE_ONLY = "remote_only"
    HYBRID = "hybrid"
    ONSITE_ONLY = "onsite_only"
    ANY = "any"

def _clean_words(v):
    return list(dict.fromkeys(w.strip() for w in v if w and w.strip())) if v is not None else v

class MatchingPreferencesCreate(BaseModel):
    """What the applicant wants to be offered in "Gợi ý cho bạn" and the weekly e-mail. The salary and
    the places are normally those of the profile."""
    expected_salary_min: Optional[int] = Field(None, ge=0, description="Mức lương tối thiểu mong muốn")
    expected_salary_max: Optional[int] = Field(None, ge=0, description="Mức lương tối đa")
    currency: str = Field("VND", max_length=3)
    remote_flexibility: RemoteFlexibilityEnum = Field(default=RemoteFlexibilityEnum.ANY)
    preferred_industries: List[str] = Field(default=[], max_length=10)
    preferred_locations: List[str] = Field(default=[], max_length=10)
    strictly_avoided_keywords: List[Annotated[str, Field(max_length=50)]] = Field(default=[], max_length=10, description="Không gợi ý tin có từ này trong tên tin hoặc tên công ty")

    _clean = field_validator("strictly_avoided_keywords", "preferred_locations")(_clean_words)

class MatchingPreferencesUpdate(BaseModel):
    expected_salary_min: Optional[int] = Field(None, ge=0)
    expected_salary_max: Optional[int] = Field(None, ge=0)
    remote_flexibility: Optional[RemoteFlexibilityEnum] = None
    preferred_industries: Optional[List[str]] = Field(None, max_length=10)
    preferred_locations: Optional[List[str]] = Field(None, max_length=10)
    strictly_avoided_keywords: Optional[List[Annotated[str, Field(max_length=50)]]] = Field(None, max_length=10)
    is_active: Optional[bool] = None

    _clean = field_validator("strictly_avoided_keywords", "preferred_locations")(_clean_words)
