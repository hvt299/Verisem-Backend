"""U3: a weekly e-mail with the new jobs that match the applicant's CV, only for those who asked.

Run on Mondays by the daily application sweep of the scheduler. The jobs are the same as the
"Gợi ý cho bạn" list of the dashboard, limited to those posted since the last alert (7 days)."""
import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

from bson import ObjectId
from fastapi import BackgroundTasks

from app.repositories.applicant_profile_repository import ApplicantProfileRepository
from app.repositories.user_repository import UserRepository
from app.schemas.common_schema import NotificationActorType, UserRole
from app.services.application_workflow import VN_TZ
from app.services.email_service import email_language, send_plain_email
from app.services.job_recommendation_service import recommend
from app.services.notify import notify

logger = logging.getLogger(__name__)
PERIOD = timedelta(days=7)
MAX_JOBS = 5


async def send_job_alerts(now: Optional[datetime] = None) -> int:
    now = now or datetime.now(timezone.utc)
    if now.astimezone(VN_TZ).weekday() != 0:
        return 0
    profiles = await ApplicantProfileRepository.find_many(
        {"job_alerts": True, "$or": [{"job_alert_at": None}, {"job_alert_at": {"$lt": now - timedelta(days=6)}}]},
        projection={"user_id": 1}, limit=0)
    ids = [ObjectId(p["user_id"]) for p in profiles if ObjectId.is_valid(p.get("user_id") or "")]
    users = await UserRepository.find_many({"_id": {"$in": ids}, "role": UserRole.APPLICANT.value,
                                            "is_active": {"$ne": False}}, limit=0) if ids else []
    sent, mails = 0, BackgroundTasks()
    for user in users:
        try:
            jobs = await recommend(user["id"], limit=MAX_JOBS, since=now - PERIOD)
            await ApplicantProfileRepository.update_custom({"user_id": user["id"]}, {"$set": {"job_alert_at": now}})
            if not jobs:
                continue
            await notify([user["id"]], f"{len(jobs)} việc mới hợp với bạn", ", ".join(j["title"] or "" for j in jobs[:3]),
                         "/applicant/dashboard", to=NotificationActorType.APPLICANT.value)
            lang = email_language(user)
            en = lang == "en"
            lines = "\n".join(f"- {j['title']} ({j['company_name']})" for j in jobs)
            send_plain_email(
                mails, user["email"], user.get("full_name") or user["email"],
                f"{len(jobs)} new {'job' if len(jobs) == 1 else 'jobs'} for you this week" if en else f"{len(jobs)} việc mới hợp với bạn tuần này",
                (f"New jobs that match the skills in your CV:\n{lines}\n\nTo stop these e-mails, turn off \"Weekly job e-mail\" on the \"Account and data\" page."
                 if en else f"Việc mới khớp với kỹ năng trong CV của bạn:\n{lines}\n\nKhông muốn nhận nữa? Tắt \"Email việc phù hợp mỗi tuần\" ở trang Tài khoản và dữ liệu."),
                "/applicant/dashboard", "View the jobs" if en else "Xem việc phù hợp", lang)
            sent += 1
        except Exception:
            logger.exception("Could not send the job alert of %s", user["id"])
    await mails()
    return sent
