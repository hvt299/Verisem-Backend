"""How fast a company answers, and applications left waiting (30/12 business review, section 9).

An answer is the first status change made by HR. Applicants see the figure on the job and company
pages, only when there is enough data for it to mean something."""
import math
import statistics
from datetime import datetime, timedelta, timezone
from typing import Optional

from app.schemas.common_schema import ApplicationSource, ApplicationStatus as S

WAITING_DAYS = 7
WAITING_STATUSES = (S.NEW.value, S.REVIEWING.value)
WINDOW_DAYS = 90
MIN_SAMPLE = 5


def _aware(value) -> Optional[datetime]:
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def first_answer_at(app: dict) -> Optional[datetime]:
    applicant, applied = app.get("applicant_user_id"), _aware(app.get("applied_at"))
    times = [_aware(h.get("changed_at")) for h in app.get("status_history") or []
             if h.get("changed_by_user_id") and h.get("changed_by_user_id") != applicant]
    # An application sent again after a withdrawal starts a new wait.
    return min((t for t in times if t and (not applied or t >= applied)), default=None)


def waiting_days(app: dict, now: Optional[datetime] = None) -> Optional[int]:
    """Days since the application was sent or last moved by HR; None when nobody is waiting."""
    if (app.get("status") or S.NEW.value) not in WAITING_STATUSES:
        return None
    since = [_aware(app.get("applied_at"))] + [_aware(h.get("changed_at")) for h in app.get("status_history") or []]
    since = max((t for t in since if t), default=None)
    return max(0, ((now or datetime.now(timezone.utc)) - since).days) if since else None


async def company_response(company_id: str, now: Optional[datetime] = None) -> Optional[dict]:
    from app.repositories.application_repository import ApplicationRepository
    now = now or datetime.now(timezone.utc)
    apps = await ApplicationRepository.find_many(
        {"company_id": company_id, "source": ApplicationSource.APPLICANT_APPLY.value,
         "applied_at": {"$gte": now - timedelta(days=WINDOW_DAYS)}},
        projection={"status": 1, "applied_at": 1, "status_history": 1, "applicant_user_id": 1}, limit=2000)
    days, unanswered = [], 0
    for app in apps:
        applied, answer = _aware(app.get("applied_at")), first_answer_at(app)
        if answer and applied:
            days.append(max(0.0, (answer - applied).total_seconds() / 86400))
        elif app.get("status") != S.WITHDRAWN.value and applied and (now - applied).days >= WAITING_DAYS:
            unanswered += 1  # a newer one may still be answered in time: not counted yet
    total = len(days) + unanswered
    if total < MIN_SAMPLE or not days:
        return None
    return {"typical_days": max(1, math.ceil(statistics.median(days))),
            "response_rate": round(100 * len(days) / total), "sample": total}


async def remind_waiting_applications(now: Optional[datetime] = None) -> int:
    """Mondays and Thursdays: one notification per HR with their applications that have waited
    WAITING_DAYS or more. Run by the daily application sweep of the scheduler."""
    from bson import ObjectId
    from app.database.config import Collections, get_db
    from app.services.application_workflow import VN_TZ
    from app.services.notify import job_hr_ids, members_only, notify
    now = now or datetime.now(timezone.utc)
    if now.astimezone(VN_TZ).weekday() not in (0, 3):
        return 0
    db = get_db()
    apps = await db[Collections.APPLICATIONS].find(
        {"status": {"$in": list(WAITING_STATUSES)}, "deleted_at": None,
         "applied_at": {"$lte": now - timedelta(days=WAITING_DAYS)}},
        {"job_id": 1, "status": 1, "applied_at": 1, "status_history": 1}).to_list(None)
    per_job: dict = {}
    for app in apps:
        if (waiting_days(app, now) or 0) >= WAITING_DAYS and ObjectId.is_valid(app.get("job_id") or ""):
            per_job[app["job_id"]] = per_job.get(app["job_id"], 0) + 1
    jobs = await db[Collections.JOBS].find(
        {"_id": {"$in": [ObjectId(j) for j in per_job]}, "deleted_at": None},
        {"title": 1, "company_id": 1, "assigned_hr_ids": 1}).to_list(None) if per_job else []
    per_hr: dict = {}
    for job in jobs:
        # The people in charge of the job; the Owner only when nobody is assigned.
        for hr in await members_only(job.get("company_id"), job.get("assigned_hr_ids") or []) or await job_hr_ids(job):
            per_hr.setdefault(hr, []).append((str(job["_id"]), job.get("title") or "Tin tuyển dụng", per_job[str(job["_id"])]))
    for hr, items in per_hr.items():
        items.sort(key=lambda i: -i[2])
        total = sum(i[2] for i in items)
        names = ", ".join(f"{title} ({n})" for _, title, n in items[:3]) + (" và tin khác" if len(items) > 3 else "")
        await notify([hr], f"{total} hồ sơ chờ quá {WAITING_DAYS} ngày",
                     f"Ứng viên đang đợi phản hồi: {names}. Hãy chuyển trạng thái để họ biết kết quả.",
                     f"/hr/jobs/{items[0][0]}?waiting=1", kind="warning",
                     entity={"type": "job", "id": items[0][0]})
    return len(per_hr)
