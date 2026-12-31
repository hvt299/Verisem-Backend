from pydantic import BaseModel, Field
from typing import Optional, List
from datetime import datetime
from enum import Enum
from app.schemas.common_schema import RecommendationEnum
from app.schemas.application_schema import InterviewSchedule

class InterviewStatus(str, Enum):
    SCHEDULED = "scheduled"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    NO_SHOW = "no_show"

class InterviewCreate(InterviewSchedule):
    """Another round for an application that is already at "interview" (P3 group 3)."""
    application_id: str = Field(...)
    send_email: bool = Field(default=True)

class InterviewUpdate(BaseModel):
    """Reschedule a round still ahead, or record what happened to it."""
    status: Optional[InterviewStatus] = None
    round_name: Optional[str] = Field(default=None, max_length=100)
    scheduled_time: Optional[datetime] = None
    duration_minutes: Optional[int] = Field(default=None, ge=15, le=480)
    location: Optional[str] = Field(default=None, max_length=300)
    meeting_link: Optional[str] = Field(default=None, max_length=500)
    message: Optional[str] = Field(default=None, max_length=2000)
    interviewers: Optional[List[str]] = None
    cancel_reason: Optional[str] = Field(default=None, max_length=500)
    send_email: bool = Field(default=False)

class InterviewFeedbackCreate(BaseModel):
    interview_id: Optional[str] = Field(None, description="Feedback giờ đây gắn cứng vào từng vòng phỏng vấn (Interview), không phải Application")
    overall_rating: int = Field(..., ge=1, le=5)
    strengths: Optional[str] = Field(default=None, max_length=2000)
    concerns: Optional[str] = Field(default=None, max_length=2000)
    recommendation: RecommendationEnum = Field(...)