from datetime import datetime, timezone
from typing import Optional

from bson import ObjectId
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, Response

from app.core.security import CurrentUser, ensure_job_manager, is_hr_member, member_job_ids, require_hr
from app.middleware.rate_limit import limiter, user_key
from app.repositories.application_repository import ApplicationRepository
from app.repositories.company_repository import CompanyRepository
from app.repositories.interview_feedback_repository import InterviewFeedbackRepository
from app.repositories.interview_repository import InterviewRepository
from app.repositories.job_repository import JobRepository
from app.repositories.user_repository import UserRepository
from app.schemas.common_schema import ApplicationStatus
from app.schemas.interview_feedback_schema import (
    InterviewCreate, InterviewFeedbackCreate, InterviewStatus, InterviewUpdate,
)
from app.services import application_workflow as wf
from app.services.email_service import send_interview_email

router = APIRouter(prefix="/api/v1/interviews", tags=["Interview Management"])

MAX_RANGE_DAYS = 92


async def _application_for(application_id: str, current_user: CurrentUser) -> dict:
    application = await ApplicationRepository.get_by_id(application_id) if ObjectId.is_valid(application_id or "") else None
    if not application or application.get("company_id") != current_user.company_id:
        raise HTTPException(status_code=404, detail="Không tìm thấy hồ sơ ứng tuyển hợp lệ")
    # An HR Member works only on the jobs assigned to them.
    await ensure_job_manager(application.get("job_id"), current_user)
    return application


async def _round_for(interview_id: str, current_user: CurrentUser) -> dict:
    interview = await InterviewRepository.get_by_id(interview_id)
    if not interview or interview.get("company_id") != current_user.company_id:
        raise HTTPException(status_code=404, detail="Không tìm thấy lịch phỏng vấn")
    await ensure_job_manager(interview.get("job_id"), current_user)
    return interview


async def _email_candidate(background_tasks: BackgroundTasks, application: dict, interview: dict, note: Optional[str] = None):
    snapshot = application.get("cv_snapshot") or {}
    email = (snapshot.get("candidate_info") or {}).get("email")
    if not email:
        return
    job = await JobRepository.get_by_id(application.get("job_id"), include_deleted=True) or {}
    company = await CompanyRepository.get_by_id(application.get("company_id")) or {}
    message = interview.get("message")
    if note:
        message = f"{note}\n{message}" if message else note
    send_interview_email(
        background_tasks=background_tasks,
        to=email,
        name=snapshot.get("display_name") or "Ứng viên",
        job_title=job.get("title") or "Vị trí tuyển dụng",
        company_name=company.get("name") or "Công ty",
        interview_time=f"{wf.format_vn(interview['scheduled_time'])} ({interview.get('round_name')})",
        location=interview.get("location") or "Online",
        meeting_link=interview.get("meeting_url"),
        custom_message=message,
    )


async def _enrich(rounds: list) -> list:
    """Add the candidate name, job title and interviewer names a list screen needs."""
    app_ids = list({r["application_id"] for r in rounds if ObjectId.is_valid(r.get("application_id") or "")})
    job_ids = list({r["job_id"] for r in rounds if ObjectId.is_valid(r.get("job_id") or "")})
    user_ids = list({u for r in rounds for u in r.get("interviewers") or [] if ObjectId.is_valid(u)})
    apps = await ApplicationRepository.find_many({"_id": {"$in": [ObjectId(i) for i in app_ids]}},
                                                 projection={"cv_snapshot.display_name": 1, "status": 1}, limit=0,
                                                 include_deleted=True) if app_ids else []
    jobs = await JobRepository.find_many({"_id": {"$in": [ObjectId(i) for i in job_ids]}},
                                         projection={"title": 1}, limit=0, include_deleted=True) if job_ids else []
    users = await UserRepository.find_many({"_id": {"$in": [ObjectId(i) for i in user_ids]}},
                                           projection={"full_name": 1, "email": 1}, limit=0,
                                           include_deleted=True) if user_ids else []
    app_by = {a["id"]: a for a in apps}
    job_by = {j["id"]: j.get("title") for j in jobs}
    user_by = {u["id"]: u.get("full_name") or u.get("email") for u in users}
    for r in rounds:
        a = app_by.get(r.get("application_id")) or {}
        r["candidate_name"] = (a.get("cv_snapshot") or {}).get("display_name") or "Ứng viên"
        r["application_status"] = a.get("status")
        r["job_title"] = job_by.get(r.get("job_id"))
        r["interviewer_names"] = [user_by.get(u) or "Nhân sự" for u in r.get("interviewers") or []]
    return rounds


@router.post("/")
@limiter.limit("60/hour", key_func=user_key)
async def schedule_interview(
    request: Request,
    response: Response,
    payload: InterviewCreate,
    background_tasks: BackgroundTasks,
    current_user: CurrentUser = Depends(require_hr)
):
    """Another round for an application already at "interview". The first round is created
    together with the status change (PATCH /cv/applications/{id})."""
    application = await _application_for(payload.application_id, current_user)
    if application.get("status") != ApplicationStatus.INTERVIEW.value:
        raise HTTPException(status_code=409, detail="Chuyển đơn sang trạng thái \"Phỏng vấn\" trước khi thêm vòng")

    interview_id = await wf.create_round(application, payload, current_user)
    if payload.send_email:
        await _email_candidate(background_tasks, application, await InterviewRepository.get_by_id(interview_id))
    return {"status": "success", "message": "Đã lên lịch phỏng vấn", "id": interview_id}


@router.get("/")
async def list_interviews(
    start: Optional[datetime] = Query(None, alias="from"),
    end: Optional[datetime] = Query(None, alias="to"),
    interviewer: Optional[str] = Query(None, description="'me' hoặc ID của HR"),
    job_id: Optional[str] = None,
    status: Optional[InterviewStatus] = None,
    current_user: CurrentUser = Depends(require_hr)
):
    """Rounds of the company by date range, interviewer or job. An HR Member sees the rounds of
    the jobs assigned to them and the rounds they sit on."""
    query: dict = {"company_id": current_user.company_id}
    if start or end:
        start_utc = wf.as_utc(start) if start else None
        end_utc = wf.as_utc(end) if end else None
        if start_utc and end_utc and (end_utc - start_utc).days > MAX_RANGE_DAYS:
            raise HTTPException(status_code=400, detail=f"Khoảng ngày tối đa {MAX_RANGE_DAYS} ngày")
        query["scheduled_time"] = {k: v for k, v in (("$gte", start_utc), ("$lt", end_utc)) if v}
    if interviewer:
        query["interviewers"] = current_user.id if interviewer == "me" else interviewer
    if job_id:
        query["job_id"] = job_id
    if status:
        query["status"] = status.value
    if is_hr_member(current_user):
        query["$or"] = [{"job_id": {"$in": await member_job_ids(current_user)}}, {"interviewers": current_user.id}]

    rounds = await InterviewRepository.find_many(query, sort=[("scheduled_time", 1)], limit=500)
    return {"status": "success", "data": await _enrich(rounds)}


@router.get("/application/{application_id}")
async def get_interviews_for_application(
    application_id: str,
    current_user: CurrentUser = Depends(require_hr)
):
    await _application_for(application_id, current_user)
    rounds = await InterviewRepository.find_many({"application_id": application_id},
                                                 sort=[("scheduled_time", 1)], limit=0)
    return {"status": "success", "data": await _enrich(rounds)}


@router.patch("/{interview_id}")
async def update_interview(
    interview_id: str,
    payload: InterviewUpdate,
    background_tasks: BackgroundTasks,
    current_user: CurrentUser = Depends(require_hr)
):
    """Reschedule a round still ahead, or set its outcome: completed, no_show or cancelled."""
    interview = await _round_for(interview_id, current_user)
    if interview.get("status") != wf.ROUND_SCHEDULED:
        raise HTTPException(status_code=409, detail="Vòng phỏng vấn này đã kết thúc hoặc đã hủy")

    now = datetime.now(timezone.utc)
    changes: dict = {}
    for field in ("round_name", "duration_minutes", "location", "message"):
        value = getattr(payload, field)
        if value is not None:
            changes[field] = value.strip() if isinstance(value, str) else value
    if payload.meeting_link is not None:
        changes["meeting_url"] = payload.meeting_link.strip() or None
    if payload.interviewers is not None:
        ids = list(dict.fromkeys(payload.interviewers))
        if not ids:
            raise HTTPException(status_code=400, detail="Cần ít nhất một người phỏng vấn")
        await wf._check_interviewers(ids, interview.get("company_id"))
        changes["interviewers"] = ids

    rescheduled = False
    if payload.scheduled_time is not None:
        new_time = wf.as_utc(payload.scheduled_time)
        old_time = interview["scheduled_time"]
        old_time = old_time if old_time.tzinfo else old_time.replace(tzinfo=timezone.utc)
        if new_time != old_time:
            changes["scheduled_time"] = new_time
            rescheduled = True

    if payload.status is not None and payload.status.value != wf.ROUND_SCHEDULED:
        when = changes.get("scheduled_time") or interview["scheduled_time"]
        when = when if when.tzinfo else when.replace(tzinfo=timezone.utc)
        if payload.status in (InterviewStatus.COMPLETED, InterviewStatus.NO_SHOW) and when > now:
            raise HTTPException(status_code=409, detail="Vòng phỏng vấn chưa diễn ra")
        changes["status"] = payload.status.value
        if payload.status == InterviewStatus.CANCELLED:
            changes["cancel_reason"] = (payload.cancel_reason or "").strip() or None

    if not changes:
        return {"status": "success", "message": "Không có thay đổi"}
    changes["updated_at"] = now
    changes["updated_by_user_id"] = current_user.id
    update: dict = {"$set": changes}
    if rescheduled:
        update["$push"] = {"reschedule_history": {"from": interview["scheduled_time"], "to": changes["scheduled_time"],
                                                  "by_user_id": current_user.id, "at": now}}
    await InterviewRepository.update_custom({"_id": ObjectId(interview_id)}, update)

    if payload.send_email and (rescheduled or changes.get("status") == InterviewStatus.CANCELLED.value):
        application = await ApplicationRepository.get_by_id(interview["application_id"]) or {}
        merged = {**interview, **changes}
        note = ("Lịch phỏng vấn đã được dời sang thời gian mới." if rescheduled and "status" not in changes
                else "Vòng phỏng vấn này đã bị hủy.")
        await _email_candidate(background_tasks, application, merged, note)
    return {"status": "success", "message": "Đã cập nhật lịch phỏng vấn"}


@router.post("/{interview_id}/feedback")
async def submit_interview_feedback(
    interview_id: str,
    payload: InterviewFeedbackCreate,
    current_user: CurrentUser = Depends(require_hr)
):
    interview = await InterviewRepository.get_by_id(interview_id)
    if not interview or interview.get("company_id") != current_user.company_id:
        raise HTTPException(status_code=404, detail="Không tìm thấy lịch phỏng vấn")

    if current_user.id not in interview.get("interviewers", []):
        raise HTTPException(status_code=403, detail="Bạn không nằm trong danh sách hội đồng của vòng phỏng vấn này")

    existing_feedback = await InterviewFeedbackRepository.find_one({
        "interview_id": interview_id,
        "interviewer_user_id": current_user.id
    })
    if existing_feedback:
        raise HTTPException(status_code=400, detail="Bạn đã gửi đánh giá cho vòng này rồi")

    record = payload.model_dump()
    record.update({
        "application_id": interview["application_id"],
        "interviewer_user_id": current_user.id,
        "created_at": datetime.now(timezone.utc)
    })

    _id = await InterviewFeedbackRepository.create(record)
    return {"status": "success", "message": "Đã nộp đánh giá phỏng vấn", "id": _id}
