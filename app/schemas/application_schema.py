from pydantic import BaseModel, Field, field_validator
from typing import List, Literal, Optional, Dict
from app.schemas.common_schema import utc_now, ApplicationStatus, ApplicationSource
from datetime import datetime

class SkillMatchDetail(BaseModel):
    skill: str
    matched: bool
    confidence: float = Field(
        default=0.0,
        description="Kết quả Skill-Context Verification: skill nằm trong câu có ngữ cảnh (cao) hay chỉ trong list phẳng (thấp)"
    )
    years_experience: Optional[float] = None
    is_knockout: bool = Field(default=False)

class ScoreBreakdown(BaseModel):
    skills_score: float = 0
    experience_score: float = 0
    education_score: float = 0
    nlp_score: float = 0
    penalty_score: float = 0

class AIScore(BaseModel):
    total_score: float
    score_breakdown: ScoreBreakdown
    skill_details: List[SkillMatchDetail] = Field(default=[])
    top_contributing_sentences: List[str] = Field(
        default=[],
        description="Các câu trong CV đóng góp điểm ngữ nghĩa cao nhất — phục vụ explainability"
    )

class ApplicationCreate(BaseModel):
    job_id: str
    cv_id: str = Field(
        ...,
        description="ID của CV gốc trong Document Center (CVRepository)"
    )
    applicant_user_id: Optional[str] = Field(
        default=None,
        description="None nếu HR chủ động sourcing, có giá trị nếu ứng viên tự nộp"
    )
    source: ApplicationSource
    company_id: str = Field(
        ...,
        description="ID của công ty quản lý job và application này"
    )
    cover_letter_id: Optional[str] = Field(
        default=None,
        description="ID của Thư giới thiệu (từ Thư viện Cover Letter)"
    )

class InterviewSchedule(BaseModel):
    """One interview round, stored in the `interviews` collection (P3 group 3).

    It replaces the free-text `interview_time` that was pushed into the application.
    A time without a zone is read as Vietnam time."""
    round_name: Optional[str] = Field(default=None, max_length=100, description="VD: Vòng 1 - Kỹ thuật")
    scheduled_time: datetime = Field(..., description="Thời gian bắt đầu phỏng vấn")
    duration_minutes: int = Field(default=60, ge=15, le=480)
    location: Optional[str] = Field(default=None, max_length=300,
                                    description="Địa điểm hoặc hình thức phỏng vấn (VD: Tầng 3, Tòa nhà X / Online)")
    meeting_link: Optional[str] = Field(default=None, max_length=500, description="Link Google Meet / Zoom")
    message: Optional[str] = Field(default=None, max_length=2000, description="Lời nhắn thêm từ HR")
    interviewers: List[str] = Field(default_factory=list, description="ID HR trong hội đồng; trống thì là người tạo")

class StatusChangeEntry(BaseModel):
    from_status: ApplicationStatus
    to_status: ApplicationStatus
    changed_by_user_id: str
    changed_at: datetime = Field(default_factory=utc_now)

class OfferDetail(BaseModel):
    """What HR offers; the applicant accepts or declines it on the web page (30/12)."""
    offered_salary: int = Field(..., gt=0)
    currency: str = Field(default="VND", max_length=3)
    start_date: Optional[datetime] = None
    offer_file_url: Optional[str] = None
    note: Optional[str] = Field(default=None, max_length=2000)
    respond_by: Optional[datetime] = Field(default=None, description="Hạn trả lời của ứng viên")

class InterviewQuestion(BaseModel):
    category: str = Field(..., description="VD: Technical, Soft Skill")
    question: str
    suggested_answer_points: List[str] = Field(default=[])

class ApplicationUpdate(BaseModel):
    status: Optional[ApplicationStatus] = None
    note_to_add: Optional[str] = None
    send_email: bool = Field(default=False)
    interview_schedule: Optional[InterviewSchedule] = None
    rejection_reason: Optional[str] = Field(default=None, max_length=2000, description="Nội bộ, ứng viên không thấy")
    candidate_message: Optional[str] = Field(default=None, max_length=2000, description="Lời nhắn gửi ứng viên")
    offer: Optional[OfferDetail] = None

class OfferDecision(BaseModel):
    """The Owner's answer to an offer a member wants to send (H5)."""
    approve: bool
    reason: Optional[str] = Field(default=None, max_length=1000)

class OnboardingDocument(BaseModel):
    """A paper the new employee has to hand in: only its name and whether it was received."""
    name: str = Field(..., min_length=1, max_length=100)
    done: bool = False

    @field_validator("name", mode="before")
    def strip_name(cls, v):
        return v.strip() if isinstance(v, str) else v

class OnboardingUpdate(BaseModel):
    """What happened after "hired" (H9); an empty form clears it."""
    result: Optional[Literal["started", "no_show"]] = None
    start_date: Optional[datetime] = None
    probation_end: Optional[datetime] = None
    probation_result: Optional[Literal["passed", "failed", "extended"]] = None
    documents: List[OnboardingDocument] = Field(default=[], max_length=20)
    note: Optional[str] = Field(default=None, max_length=1000)

class BulkStatusUpdate(BaseModel):
    application_ids: List[str] = Field(..., min_length=1, max_length=100)
    status: Literal["reviewing", "rejected"]
    rejection_reason: Optional[str] = Field(default=None, max_length=2000)
    candidate_message: Optional[str] = Field(default=None, max_length=2000)
    send_email: bool = False

class MessageCreate(BaseModel):
    text: str = Field(..., min_length=1, max_length=2000)

class InterviewReply(BaseModel):
    """The applicant's answer to an interview round."""
    status: Literal["confirmed", "reschedule_requested", "declined"]
    note: Optional[str] = Field(default=None, max_length=500)

class OfferReply(BaseModel):
    accept: bool
    note: Optional[str] = Field(default=None, max_length=500)
