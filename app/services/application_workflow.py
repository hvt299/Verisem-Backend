"""Application status workflow and interview rounds (P3 group 3, workflow steps 1-2).

Step 1, the state machine: HR may only move an application along the edges below; anything
else is 409. `rejected`, `withdrawn` and `hired` end the flow, and only the company Owner may
reopen them (back to `reviewing`). `withdrawn` is set by the applicant only. Rejecting needs a
reason. An application cannot become `hired` while one of its interview rounds is still ahead.

Step 2, one place for interview schedules: every round is a document of the `interviews`
collection (before, the HR screen pushed free-text `interview_schedules` into the application,
and the `interviews` collection was written by an API no screen called).
"""
from datetime import datetime, timezone, timedelta
from typing import Optional

from fastapi import HTTPException

from app.schemas.common_schema import ApplicationStatus as S, UserRole

TRANSITIONS = {
    S.NEW.value: {S.REVIEWING.value, S.INTERVIEW.value, S.REJECTED.value},
    S.REVIEWING.value: {S.INTERVIEW.value, S.OFFERED.value, S.REJECTED.value},
    S.INTERVIEW.value: {S.REVIEWING.value, S.OFFERED.value, S.HIRED.value, S.REJECTED.value},
    S.OFFERED.value: {S.HIRED.value, S.REJECTED.value},
    S.EXPIRED.value: {S.REVIEWING.value, S.REJECTED.value},
    S.HIRED.value: set(),
    S.REJECTED.value: set(),
    S.WITHDRAWN.value: set(),
}
FINAL = {S.HIRED.value, S.REJECTED.value, S.WITHDRAWN.value}
REOPEN_TO = S.REVIEWING.value

STATUS_LABELS = {
    S.NEW.value: "Mới nộp", S.REVIEWING.value: "Đang xem xét", S.INTERVIEW.value: "Phỏng vấn",
    S.OFFERED.value: "Đề nghị", S.HIRED.value: "Trúng tuyển", S.REJECTED.value: "Từ chối",
    S.WITHDRAWN.value: "Đã rút", S.EXPIRED.value: "Hết hạn",
}

STATUS_LABELS_EN = {
    S.NEW.value: "New", S.REVIEWING.value: "Under review", S.INTERVIEW.value: "Interview",
    S.OFFERED.value: "Offer", S.HIRED.value: "Hired", S.REJECTED.value: "Not selected",
    S.WITHDRAWN.value: "Withdrawn", S.EXPIRED.value: "Expired",
}

# Interview round statuses. "scheduled" is the only one still ahead.
ROUND_SCHEDULED = "scheduled"
ROUND_STATUSES = {"scheduled", "completed", "cancelled", "no_show"}

VN_TZ = timezone(timedelta(hours=7))


def vn_day_start(now: Optional[datetime] = None) -> datetime:
    """00:00 of the current day in Vietnam, in UTC: the moment daily limits start again."""
    local = (now or datetime.now(timezone.utc)).astimezone(VN_TZ)
    return local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)


def candidate_name(application: dict) -> str:
    """The person's name for HR and for greetings. display_name is the title the applicant gave the
    file ("CV của tôi"), so it comes after the name read from the CV."""
    snap = application.get("cv_snapshot") or {}
    return ((snap.get("candidate_info") or {}).get("full_name") or snap.get("display_name")
            or snap.get("filename") or "Ứng viên")


def allowed_next(current: str, role: str) -> list:
    nxt = set(TRANSITIONS.get(current, set()))
    if current in FINAL and role == UserRole.HR_OWNER.value:
        nxt.add(REOPEN_TO)
    return sorted(nxt)


async def check_transition(application: dict, target: str, user, reason: Optional[str]) -> None:
    """Raise 409/400 when HR may not move `application` to `target`."""
    if application.get("applicant_anonymized_at"):
        raise HTTPException(status_code=409, detail="Hồ sơ này đã ẩn danh nên không đổi trạng thái được nữa")
    current = application.get("status") or S.NEW.value
    if target == S.WITHDRAWN.value:
        raise HTTPException(status_code=409, detail="Chỉ ứng viên mới rút được đơn")
    if target not in allowed_next(current, user.role):
        if current in FINAL:
            detail = (f"Đơn đã ở trạng thái \"{STATUS_LABELS.get(current, current)}\". "
                      f"Chỉ Owner mở lại được, và chỉ về \"{STATUS_LABELS[REOPEN_TO]}\"")
        else:
            detail = (f"Không thể chuyển từ \"{STATUS_LABELS.get(current, current)}\" sang "
                      f"\"{STATUS_LABELS.get(target, target)}\"")
        raise HTTPException(status_code=409, detail=detail)
    if target == S.REJECTED.value and not (reason or "").strip():
        raise HTTPException(status_code=400, detail="Vui lòng nhập lý do từ chối")
    if target == S.HIRED.value and (application.get("offer_detail") or {}).get("response") == "declined":
        raise HTTPException(status_code=409, detail="Ứng viên đã từ chối đề nghị. Hãy gửi đề nghị mới hoặc chuyển sang \"Từ chối\"")
    if target == S.HIRED.value and await upcoming_rounds(str(application.get("_id") or application.get("id"))):
        raise HTTPException(status_code=409,
                            detail="Đơn còn vòng phỏng vấn chưa diễn ra. Hãy cập nhật kết quả hoặc hủy vòng đó trước")


async def upcoming_rounds(application_id: str) -> list:
    from app.repositories.interview_repository import InterviewRepository
    return await InterviewRepository.find_many(
        {"application_id": application_id, "status": ROUND_SCHEDULED,
         "scheduled_time": {"$gte": datetime.now(timezone.utc)}}, limit=0)


def as_utc(value: datetime) -> datetime:
    """Datetimes without a zone come from the HR screen in Vietnam time."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=VN_TZ)
    return value.astimezone(timezone.utc)


def format_vn(value: datetime, lang: str = "vi") -> str:
    """'14:00 thứ Tư, 20/10/2026' in Vietnam time, for emails and notifications."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    local = value.astimezone(VN_TZ)
    if lang == "en":
        days = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
        return f"{local:%H:%M}, {days[local.weekday()]} {local:%d/%m/%Y}"
    weekday = ["thứ Hai", "thứ Ba", "thứ Tư", "thứ Năm", "thứ Sáu", "thứ Bảy", "Chủ nhật"][local.weekday()]
    return f"{local:%H:%M} {weekday}, {local:%d/%m/%Y}"


async def _check_interviewers(ids: list, company_id: str) -> None:
    """Every interviewer must be an HR user of the application's company."""
    from bson import ObjectId
    from app.repositories.user_repository import UserRepository
    if not all(ObjectId.is_valid(i) for i in ids):
        raise HTTPException(status_code=400, detail="Người phỏng vấn không hợp lệ")
    found = await UserRepository.find_many(
        {"_id": {"$in": [ObjectId(i) for i in ids]}, "company_id": company_id,
         "role": {"$in": [UserRole.HR_OWNER.value, UserRole.HR_MEMBER.value]}},
        projection={"_id": 1}, limit=0)
    if len(found) != len(ids):
        raise HTTPException(status_code=400, detail="Người phỏng vấn phải là nhân sự của công ty")


async def create_round(application: dict, schedule, user) -> str:
    """Insert one interview round for `application` from an InterviewSchedule payload."""
    from app.repositories.interview_repository import InterviewRepository
    if not schedule.scheduled_time:
        raise HTTPException(status_code=400, detail="Vui lòng chọn thời gian phỏng vấn")
    interviewers = list(dict.fromkeys(schedule.interviewers or [user.id]))
    await _check_interviewers(interviewers, application.get("company_id"))
    now = datetime.now(timezone.utc)
    record = {
        "application_id": str(application.get("_id") or application.get("id")),
        "job_id": application.get("job_id"),
        "company_id": application.get("company_id"),
        "round_name": (schedule.round_name or "").strip() or "Phỏng vấn",
        "scheduled_time": as_utc(schedule.scheduled_time),
        "duration_minutes": schedule.duration_minutes,
        "location": (schedule.location or "").strip() or None,
        "meeting_url": (schedule.meeting_link or "").strip() or None,
        "message": (schedule.message or "").strip() or None,
        "interviewers": interviewers,
        "status": ROUND_SCHEDULED,
        "created_by_user_id": user.id,
        "created_at": now,
        "updated_at": now,
    }
    interview_id = await InterviewRepository.create(record)
    await tell_interviewers({**record, "id": interview_id}, application, interviewers, "new", user.id)
    return interview_id


async def tell_interviewers(interview: dict, application: dict, user_ids: list, what: str, sender_id: Optional[str]) -> None:
    """what: new | moved | cancelled. The panel had no way to know about a round."""
    from app.services.notify import notify
    titles = {"new": "Bạn được mời phỏng vấn ứng viên", "moved": "Lịch phỏng vấn đã dời",
              "cancelled": "Vòng phỏng vấn đã hủy"}
    await notify(user_ids, titles[what],
                 f"{candidate_name(application)}: {interview.get('round_name')}, {format_vn(interview['scheduled_time'])}",
                 "/hr/interviews", sender_id=sender_id, sender="hr_user",
                 action_type="interview_scheduled", kind="warning" if what == "cancelled" else "info",
                 entity={"type": "interview", "id": str(interview.get("id"))})


async def conflicts(company_id: str, start: datetime, minutes: int, interviewers: list,
                    application_id: Optional[str] = None, exclude_id: Optional[str] = None) -> list:
    """Rounds still ahead that overlap this time and share an interviewer or the candidate."""
    from app.repositories.interview_repository import InterviewRepository
    start = as_utc(start)
    end = start + timedelta(minutes=minutes)
    people = [{"interviewers": {"$in": list(interviewers)}}] if interviewers else []
    if application_id:
        people.append({"application_id": application_id})
    if not people:
        return []
    rounds = await InterviewRepository.find_many(
        {"company_id": company_id, "status": ROUND_SCHEDULED, "$or": people,
         # the longest round is 480 minutes
         "scheduled_time": {"$gt": start - timedelta(minutes=480), "$lt": end}},
        sort=[("scheduled_time", 1)], limit=0)
    out = []
    for r in rounds:
        begins = r["scheduled_time"] if r["scheduled_time"].tzinfo else r["scheduled_time"].replace(tzinfo=timezone.utc)
        if r["id"] != exclude_id and begins + timedelta(minutes=r.get("duration_minutes") or 60) > start:
            out.append(r)
    return out


async def cancel_open_rounds(application_id: str, reason: str, application: Optional[dict] = None,
                             sender_id: Optional[str] = None) -> int:
    """Cancel the rounds still ahead of an application that left the flow (rejected, withdrawn,
    deleted account), and tell their interviewers when the application is given."""
    from app.database.config import get_db, Collections
    from app.repositories.interview_repository import InterviewRepository
    now = datetime.now(timezone.utc)
    if application:
        for r in await InterviewRepository.find_many({"application_id": application_id, "status": ROUND_SCHEDULED}, limit=0):
            if as_utc(r["scheduled_time"]) > now:
                await tell_interviewers(r, application, r.get("interviewers") or [], "cancelled", sender_id)
    result = await get_db()[Collections.INTERVIEWS].update_many(
        {"application_id": application_id, "status": ROUND_SCHEDULED},
        {"$set": {"status": "cancelled", "cancel_reason": reason, "updated_at": now}})
    return result.modified_count


# ---------------------------------------------------------------------
# Stale applications (P3, decided 07/12): an application still "new" or "reviewing" on a job that
# expired or was closed more than STALE_AFTER_DAYS ago becomes "expired", so the candidate is not
# left waiting forever. HR can still move it back to "reviewing" (TRANSITIONS above).
# The job ended at its deadline when it expired, or at closed_at; jobs closed before that field
# existed (and those closed by an administrator) use updated_at.
# ---------------------------------------------------------------------
STALE_AFTER_DAYS = 30
STALE_REASON = "Tin tuyển dụng đã đóng hoặc hết hạn quá 30 ngày, đơn chưa được xử lý"


def job_ended_at(job: dict) -> Optional[datetime]:
    from app.schemas.common_schema import JobStatus
    if job.get("status") == JobStatus.EXPIRED.value:
        return as_utc(job.get("deadline")) or as_utc(job.get("updated_at"))
    if job.get("status") == JobStatus.CLOSED.value:
        return as_utc(job.get("closed_at") or job.get("updated_at"))
    return None


async def expire_stale_applications(now: Optional[datetime] = None) -> int:
    from app.database.config import Collections, get_db
    from app.schemas.common_schema import (JobStatus, NotificationActionType, NotificationActorType,
                                           NotificationReadStatus, NotificationType)

    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(days=STALE_AFTER_DAYS)
    db = get_db()
    jobs = await db[Collections.JOBS].find(
        {"status": {"$in": [JobStatus.EXPIRED.value, JobStatus.CLOSED.value]}},
        {"status": 1, "deadline": 1, "updated_at": 1, "closed_at": 1, "title": 1}).to_list(None)
    stale = {str(j["_id"]): j for j in jobs if (job_ended_at(j) or now) < cutoff}
    if not stale:
        return 0

    apps = await db[Collections.APPLICATIONS].find(
        {"job_id": {"$in": list(stale)}, "status": {"$in": [S.NEW.value, S.REVIEWING.value]}, "deleted_at": None},
        {"status": 1, "job_id": 1, "applicant_user_id": 1}).to_list(None)
    for app in apps:
        result = await db[Collections.APPLICATIONS].update_one(
            {"_id": app["_id"], "status": app["status"]},
            {"$set": {"status": S.EXPIRED.value, "updated_at": now},
             "$push": {"status_history": {"from_status": app["status"], "to_status": S.EXPIRED.value,
                                          "changed_by_user_id": None, "changed_at": now, "reason": STALE_REASON}}})
        if result.modified_count and app.get("applicant_user_id"):
            title = stale[app["job_id"]].get("title") or "Vị trí tuyển dụng"
            await db[Collections.NOTIFICATIONS].insert_one({
                "recipient_user_id": app["applicant_user_id"],
                "recipient_type": NotificationActorType.APPLICANT.value,
                "sender_id": None, "sender_type": NotificationActorType.SYSTEM.value,
                "action_type": NotificationActionType.APPLICATION_UPDATED.value,
                "title": "Đơn ứng tuyển đã hết hạn",
                "message": f"Tin \"{title}\" đã đóng và đơn của bạn chưa được xử lý, nên đơn được chuyển sang \"Hết hạn\".",
                "type": NotificationType.INFO.value,
                "entity_ref": {"type": "application", "id": str(app["_id"])},
                "payload": {"job_title": title, "status": S.EXPIRED.value},
                "action_url": "/applicant/my-applications",
                "status": NotificationReadStatus.UNREAD.value,
                "created_at": now,
            })
    return len(apps)
