"""U5: tell the applicant that a job they saved closes in 2 days and they have not applied.

Run by the daily application sweep of the scheduler. `reminded_for` on the saved job holds the
deadline it was sent for: a job with a new deadline is reminded again."""
import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

from bson import ObjectId
from fastapi import BackgroundTasks

from app.database.config import Collections, get_db
from app.repositories.application_repository import ApplicationRepository
from app.repositories.user_repository import UserRepository
from app.schemas.common_schema import JobStatus, NotificationActorType, UserRole
from app.services.application_workflow import VN_TZ
from app.services.email_service import email_language, send_plain_email, wants_email
from app.services.notify import notify

logger = logging.getLogger(__name__)
BEFORE = timedelta(days=2)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


async def remind_saved_jobs(now: Optional[datetime] = None) -> int:
    """Returns the number of applicants reminded."""
    now = now or datetime.now(timezone.utc)
    db = get_db()
    jobs = {str(j["_id"]): j for j in await db[Collections.JOBS].find(
        {"status": JobStatus.OPEN.value, "deleted_at": None, "deadline": {"$gt": now, "$lte": now + BEFORE}},
        {"title": 1, "deadline": 1}).to_list(None)}
    if not jobs:
        return 0
    saved = await db[Collections.SAVED_JOBS].find({"job_id": {"$in": list(jobs)}, "deleted_at": None}).to_list(None)
    due: dict = {}
    for s in saved:
        deadline = _aware(jobs[s["job_id"]]["deadline"])
        if s.get("reminded_for") and _aware(s["reminded_for"]) == deadline:
            continue
        due.setdefault(s.get("user_id"), {})[s["job_id"]] = (s["_id"], deadline)
    ids = [ObjectId(u) for u in due if ObjectId.is_valid(u or "")]
    users = await UserRepository.find_many({"_id": {"$in": ids}, "role": UserRole.APPLICANT.value, "is_active": {"$ne": False}},
                                           limit=0) if ids else []
    reminded, mails = 0, BackgroundTasks()
    for user in users:
        try:
            mine = due[user["id"]]
            for saved_id, deadline in mine.values():
                await db[Collections.SAVED_JOBS].update_one({"_id": saved_id}, {"$set": {"reminded_for": deadline}})
            applied = set(await ApplicationRepository.distinct("job_id", {"applicant_user_id": user["id"], "job_id": {"$in": list(mine)}}))
            left = sorted(((d, j) for j, (_, d) in mine.items() if j not in applied))
            if not left:
                continue
            lines = [f"{jobs[j].get('title') or 'Việc đã lưu'}: {d.astimezone(VN_TZ):%d/%m/%Y}" for d, j in left]
            path = f"/jobs/{left[0][1]}" if len(left) == 1 else "/applicant/saved-jobs"
            await notify([user["id"]], "Việc đã lưu sắp hết hạn" if len(left) == 1 else f"{len(left)} việc đã lưu sắp hết hạn",
                         "Hạn nộp: " + "; ".join(lines[:3]), path, to=NotificationActorType.APPLICANT.value, kind="warning")
            if user.get("email") and wants_email(user, "saved_jobs"):
                lang = email_language(user)
                en, listed = lang == "en", "\n".join(f"- {line}" for line in lines)
                send_plain_email(
                    mails, user["email"], user.get("full_name") or user["email"],
                    "Saved jobs closing soon" if en else "Việc đã lưu sắp hết hạn",
                    (f"You saved these jobs and have not applied yet. Closing dates:\n{listed}\n\nYou can turn this e-mail off in "
                     "\"Account and data\"." if en else
                     f"Bạn đã lưu nhưng chưa nộp đơn vào các việc sau. Hạn nộp:\n{listed}\n\nCó thể tắt email này ở trang "
                     "\"Tài khoản và dữ liệu\"."), path, "View the job" if en else "Xem việc làm", lang)
            reminded += 1
        except Exception:
            logger.exception("Could not remind %s of saved jobs", user["id"])
    await mails()
    return reminded
