"""U2: remind the candidate and the panel of an interview, 24 hours before it.

Run by the hourly job sweep of the scheduler. `reminded_for` holds the time the reminder was sent
for: a round moved to another time is reminded again."""
import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

from bson import ObjectId
from fastapi import BackgroundTasks

from app.database.config import Collections, get_db
from app.repositories.application_repository import ApplicationRepository
from app.repositories.company_repository import CompanyRepository
from app.repositories.job_repository import JobRepository
from app.repositories.user_repository import UserRepository
from app.schemas.common_schema import NotificationActorType
from app.services.application_workflow import ROUND_SCHEDULED, candidate_name, format_vn
from app.services.email_service import email_language, language_of, send_plain_email, wants_email, wants_email_id
from app.services.notify import members_only, notify

logger = logging.getLogger(__name__)
BEFORE = timedelta(hours=24)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _where(interview: dict, lang: str) -> str:
    place = "\n".join(p for p in (interview.get("location"), interview.get("meeting_url")) if p)
    return f"\n{'Địa điểm' if lang == 'vi' else 'Place'}: {place}" if place else ""


async def _remind(interview: dict, mails: BackgroundTasks) -> None:
    app = await ApplicationRepository.get_by_id(interview["application_id"])
    if not app or app.get("applicant_anonymized_at"):
        return
    job = await JobRepository.get_by_id(interview.get("job_id") or "", include_deleted=True) or {}
    company = await CompanyRepository.get_by_id(interview.get("company_id") or "") or {}
    title, company_name = job.get("title") or "Vị trí tuyển dụng", company.get("name") or "Nhà tuyển dụng"
    start, name = _aware(interview["scheduled_time"]), candidate_name(app)
    applicant_id = app.get("applicant_user_id")

    if applicant_id:
        await notify([applicant_id], "Sắp tới giờ phỏng vấn", f"{title}, {company_name}: {format_vn(start)}",
                     "/applicant/my-applications", to=NotificationActorType.APPLICANT.value,
                     action_type="interview_scheduled", entity={"type": "application", "id": app["id"]})
    email = ((app.get("cv_snapshot") or {}).get("candidate_info") or {}).get("email")
    if email and await wants_email_id(applicant_id, "interview_reminders"):
        lang = await language_of(applicant_id)
        en = lang == "en"
        send_plain_email(
            mails, email, name, f"Interview reminder: {title}" if en else f"Nhắc lịch phỏng vấn: {title}",
            (f"Your interview with {company_name} is at {format_vn(start, lang)}." if en else
             f"Bạn có buổi phỏng vấn với {company_name} lúc {format_vn(start)}.") + _where(interview, lang),
            "/applicant/my-applications" if applicant_id else "/", "View my application" if en else "Xem đơn của tôi", lang)

    panel = await members_only(interview.get("company_id"), interview.get("interviewers") or [])
    await notify(panel, "Sắp tới giờ phỏng vấn ứng viên", f"{name}: {title}, {format_vn(start)}", "/hr/interviews",
                 action_type="interview_scheduled", entity={"type": "interview", "id": str(interview["_id"])})
    for user in await UserRepository.find_many({"_id": {"$in": [ObjectId(i) for i in panel]}}, limit=0) if panel else []:
        if user.get("email") and wants_email(user, "interview_reminders"):
            lang = email_language(user)
            en = lang == "en"
            send_plain_email(
                mails, user["email"], user.get("full_name") or user["email"],
                f"Interview reminder: {name}" if en else f"Nhắc lịch phỏng vấn: {name}",
                (f"You are interviewing {name} for {title} at {format_vn(start, lang)}." if en else
                 f"Bạn phỏng vấn {name}, vị trí {title}, lúc {format_vn(start)}.") + _where(interview, lang),
                "/hr/interviews", "Open the schedule" if en else "Mở lịch phỏng vấn", lang)


async def remind_interviews(now: Optional[datetime] = None) -> int:
    now = now or datetime.now(timezone.utc)
    collection = get_db()[Collections.INTERVIEWS]
    rounds = await collection.find({"status": ROUND_SCHEDULED, "deleted_at": None,
                                    "scheduled_time": {"$gt": now, "$lte": now + BEFORE}}).to_list(None)
    sent, mails = 0, BackgroundTasks()
    for interview in rounds:
        start = _aware(interview["scheduled_time"])
        if interview.get("reminded_for") and _aware(interview["reminded_for"]) == start:
            continue
        # Set less than a day ahead: the invitation itself has just been sent.
        if interview.get("created_at") and start - _aware(interview["created_at"]) < BEFORE:
            continue
        if (interview.get("candidate_response") or {}).get("status") == "declined":
            continue
        await collection.update_one({"_id": interview["_id"]}, {"$set": {"reminded_for": start}})
        try:
            await _remind(interview, mails)
            sent += 1
        except Exception:
            logger.exception("Could not remind interview %s", interview["_id"])
    await mails()
    return sent
