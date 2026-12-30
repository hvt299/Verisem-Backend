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
from app.services.calendar_file import interview_ics
from app.services.email_service import language_of, send_interview_email
from app.services.notify import job_hr_ids, members_only, notify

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


async def _round_visible_to(interview_id: str, current_user: CurrentUser) -> dict:
    """A round the user may read: they manage its job, or they sit on its panel."""
    interview = await InterviewRepository.get_by_id(interview_id)
    if not interview or interview.get("company_id") != current_user.company_id:
        raise HTTPException(status_code=404, detail="Không tìm thấy lịch phỏng vấn")
    if current_user.id not in (interview.get("interviewers") or []):
        await ensure_job_manager(interview.get("job_id"), current_user)
    return interview


async def _titles(record: dict) -> tuple[str, str]:
    job = await JobRepository.get_by_id(record.get("job_id"), include_deleted=True) or {}
    company = await CompanyRepository.get_by_id(record.get("company_id")) or {}
    return job.get("title") or "Vị trí tuyển dụng", company.get("name") or "Công ty"


async def _tell_applicant(application: dict, interview: dict, title: str, text: str, sender_id: str, kind: str = "info"):
    """In-app, always: only the e-mail depends on the box HR ticks."""
    job_title, company_name = await _titles(interview)
    await notify([application.get("applicant_user_id")], title,
                 f"{company_name}, vị trí '{job_title}': {interview.get('round_name')}, {text}",
                 "/applicant/my-applications", to="applicant", kind=kind, action_type="interview_scheduled",
                 sender_id=sender_id, sender="hr_user", entity={"type": "application", "id": application.get("id")})


CHANGE_NOTES = {
    "moved": {"vi": "Lịch phỏng vấn đã được dời sang thời gian mới.", "en": "The interview has been moved to a new time."},
    "cancelled": {"vi": "Vòng phỏng vấn này đã bị hủy.", "en": "This interview has been cancelled."},
}


async def _email_candidate(background_tasks: BackgroundTasks, application: dict, interview: dict, change: Optional[str] = None):
    snapshot = application.get("cv_snapshot") or {}
    email = (snapshot.get("candidate_info") or {}).get("email")
    if not email:
        return
    job_title, company_name = await _titles(application)
    message = interview.get("message")
    lang = await language_of(application.get("applicant_user_id"))
    if change:
        note = CHANGE_NOTES[change][lang]
        message = f"{note}\n{message}" if message else note
    send_interview_email(
        background_tasks=background_tasks,
        to=email,
        name=wf.candidate_name(application),
        job_title=job_title,
        company_name=company_name,
        interview_time=f"{wf.format_vn(interview['scheduled_time'], lang)} ({interview.get('round_name')})",
        location=interview.get("location") or "Online",
        meeting_link=interview.get("meeting_url"),
        custom_message=message,
        has_account=bool(application.get("applicant_user_id")),
        calendar=interview_ics(interview, job_title, company_name),
        cancelled=interview.get("status") == InterviewStatus.CANCELLED.value,
        lang=lang,
    )


async def _enrich(rounds: list) -> list:
    """Add the candidate name, job title and interviewer names a list screen needs."""
    app_ids = list({r["application_id"] for r in rounds if ObjectId.is_valid(r.get("application_id") or "")})
    job_ids = list({r["job_id"] for r in rounds if ObjectId.is_valid(r.get("job_id") or "")})
    user_ids = list({u for r in rounds for u in r.get("interviewers") or [] if ObjectId.is_valid(u)})
    apps = await ApplicationRepository.find_many({"_id": {"$in": [ObjectId(i) for i in app_ids]}},
                                                 projection={"cv_snapshot.display_name": 1, "cv_snapshot.filename": 1,
                                                             "cv_snapshot.candidate_info.full_name": 1, "status": 1}, limit=0,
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
        r["candidate_name"] = wf.candidate_name(a)
        r["application_status"] = a.get("status")
        r["job_title"] = job_by.get(r.get("job_id"))
        r["interviewer_names"] = [user_by.get(u) or "Nhân sự" for u in r.get("interviewers") or []]
    feedback = await InterviewFeedbackRepository.find_many({"interview_id": {"$in": [r["id"] for r in rounds]}},
                                                           projection={"interview_id": 1, "interviewer_user_id": 1},
                                                           limit=0) if rounds else []
    for r in rounds:
        r["feedback_by"] = [f["interviewer_user_id"] for f in feedback if f["interview_id"] == r["id"]]
    return rounds


@router.post("", include_in_schema=False)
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
    interview = await InterviewRepository.get_by_id(interview_id)
    await _tell_applicant(application, interview, "Lịch phỏng vấn mới", wf.format_vn(interview["scheduled_time"]), current_user.id, "success")
    if payload.send_email:
        await _email_candidate(background_tasks, application, interview)
    return {"status": "success", "message": "Đã lên lịch phỏng vấn", "id": interview_id}


@router.get("", include_in_schema=False)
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


@router.get("/conflicts")
async def interview_conflicts(
    start: datetime = Query(...),
    duration_minutes: int = Query(60, ge=15, le=480),
    interviewers: str = Query("", description="ID cách nhau bằng dấu phẩy; trống thì là người gọi"),
    application_id: Optional[str] = None,
    exclude_id: Optional[str] = None,
    current_user: CurrentUser = Depends(require_hr)
):
    """Rounds that overlap a time HR is choosing. A warning, not a refusal: HR may double-book on
    purpose. Candidate names are left out, the caller may not manage those jobs."""
    ids = [i for i in interviewers.split(",") if i] or [current_user.id]
    rounds = await _enrich(await wf.conflicts(current_user.company_id, start, duration_minutes, ids, application_id, exclude_id))
    return {"status": "success", "data": [
        {"id": r["id"], "scheduled_time": r["scheduled_time"], "duration_minutes": r.get("duration_minutes"),
         "round_name": r.get("round_name"), "job_title": r.get("job_title"),
         "same_candidate": bool(application_id) and r.get("application_id") == application_id,
         "interviewer_names": [n for i, n in zip(r.get("interviewers") or [], r["interviewer_names"]) if i in ids]}
        for r in rounds]}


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
        update["$unset"] = {"candidate_response": ""}  # the answer was about the old time
    await InterviewRepository.update_custom({"_id": ObjectId(interview_id)}, update)

    cancelled = changes.get("status") == InterviewStatus.CANCELLED.value
    application = await ApplicationRepository.get_by_id(interview["application_id"]) or {}
    merged = {**interview, **changes}
    if rescheduled:
        merged["reschedule_history"] = (interview.get("reschedule_history") or []) + [{}]
    when = wf.format_vn(merged["scheduled_time"])
    if application and (cancelled or (rescheduled and "status" not in changes)):
        if cancelled:
            await _tell_applicant(application, merged, "Vòng phỏng vấn đã hủy", f"{when}. Bạn không cần tham dự.", current_user.id, "warning")
        else:
            await _tell_applicant(application, merged, "Lịch phỏng vấn đã dời", f"thời gian mới {when}", current_user.id, "warning")
        await wf.tell_interviewers(merged, application, interview.get("interviewers") or [], "cancelled" if cancelled else "moved", current_user.id)
    if application and "interviewers" in changes and not cancelled:
        added = [i for i in changes["interviewers"] if i not in (interview.get("interviewers") or [])]
        await wf.tell_interviewers(merged, application, added, "new", current_user.id)

    if application and payload.send_email and (rescheduled or cancelled):
        await _email_candidate(background_tasks, application, merged,
                               "moved" if rescheduled and "status" not in changes else "cancelled")
    return {"status": "success", "message": "Đã cập nhật lịch phỏng vấn"}


@router.get("/{interview_id}/calendar.ics")
async def interview_calendar(interview_id: str, current_user: CurrentUser = Depends(require_hr)):
    interview = await _round_visible_to(interview_id, current_user)
    return Response(content=interview_ics(interview, *await _titles(interview)), media_type="text/calendar; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="phong-van.ics"'})


@router.get("/{interview_id}/candidate")
async def interview_candidate(interview_id: str, current_user: CurrentUser = Depends(require_hr)):
    """What someone on the panel needs to prepare: the CV, the letter, the job. An interviewer who
    is not assigned to the job saw the round but could not open the candidate. HR's internal notes
    and the contact details stay with the people in charge of the job."""
    from app.routers.job_router import _attach_cover_letters
    interview = await _round_visible_to(interview_id, current_user)
    application = await ApplicationRepository.get_by_id(interview["application_id"])
    if not application:
        raise HTTPException(status_code=404, detail="Hồ sơ ứng tuyển không còn")
    await _attach_cover_letters([application])
    job = await JobRepository.get_by_id(interview.get("job_id"), include_deleted=True) or {}
    snapshot = application.get("cv_snapshot") or {}
    info = snapshot.get("candidate_info") or {}
    score = application.get("ai_score") or {}
    details = [d for d in score.get("skill_details") or [] if isinstance(d, dict)]
    return {"status": "success", "data": {
        "candidate_name": wf.candidate_name(application), "status": application.get("status"),
        "cv": {"name": snapshot.get("filename"), "file_url": snapshot.get("file_url")},
        "cover_letter": application.get("cover_letter"),
        "years_of_experience": info.get("years_of_experience"), "education_level": info.get("education_level"),
        "matched_skills": [d.get("skill") for d in details if d.get("matched")],
        "missing_skills": [d.get("skill") for d in details if not d.get("matched")],
        "total_score": score.get("total_score"),
        "job": {"id": job.get("id"), "title": job.get("title"), "description": job.get("description"),
                "requirements": job.get("requirements")}}}


@router.get("/{interview_id}/feedback")
async def list_interview_feedback(interview_id: str, current_user: CurrentUser = Depends(require_hr)):
    """The scorecards of a round. An interviewer sees the others' only after sending their own, so
    that one opinion does not steer the next."""
    interview = await _round_visible_to(interview_id, current_user)
    rows = await InterviewFeedbackRepository.find_many({"interview_id": interview_id}, sort=[("created_at", 1)], limit=0)
    ids = [ObjectId(r["interviewer_user_id"]) for r in rows if ObjectId.is_valid(r.get("interviewer_user_id") or "")]
    names = {u["id"]: u.get("full_name") for u in await UserRepository.find_many(
        {"_id": {"$in": ids}}, projection={"full_name": 1}, limit=0, include_deleted=True)} if ids else {}
    on_panel = current_user.id in (interview.get("interviewers") or [])
    mine = next((r for r in rows if r.get("interviewer_user_id") == current_user.id), None)
    hidden = on_panel and not mine and len(rows) > 0
    return {"status": "success", "can_submit": on_panel and _feedback_block(interview) is None,
            "block_reason": _feedback_block(interview) if on_panel else None,
            "expected": len(interview.get("interviewers") or []), "submitted": len(rows), "hidden_until_submitted": hidden,
            "mine": mine, "data": [] if hidden else [
                {**r, "interviewer_name": names.get(r.get("interviewer_user_id")) or "Nhân sự",
                 "is_mine": r.get("interviewer_user_id") == current_user.id} for r in rows]}


def _feedback_block(interview: dict) -> Optional[str]:
    if interview.get("status") in (InterviewStatus.CANCELLED.value, InterviewStatus.NO_SHOW.value):
        return "Vòng này đã hủy hoặc ứng viên vắng mặt nên không có đánh giá"
    when = interview["scheduled_time"]
    when = when if when.tzinfo else when.replace(tzinfo=timezone.utc)
    if interview.get("status") == wf.ROUND_SCHEDULED and when > datetime.now(timezone.utc):
        return "Vòng phỏng vấn chưa diễn ra"
    return None


@router.post("/{interview_id}/feedback")
async def submit_interview_feedback(
    interview_id: str,
    payload: InterviewFeedbackCreate,
    current_user: CurrentUser = Depends(require_hr)
):
    """One scorecard per interviewer and round; sending again corrects it."""
    interview = await InterviewRepository.get_by_id(interview_id)
    if not interview or interview.get("company_id") != current_user.company_id:
        raise HTTPException(status_code=404, detail="Không tìm thấy lịch phỏng vấn")
    if current_user.id not in interview.get("interviewers", []):
        raise HTTPException(status_code=403, detail="Bạn không nằm trong danh sách hội đồng của vòng phỏng vấn này")
    block = _feedback_block(interview)
    if block:
        raise HTTPException(status_code=409, detail=block)

    now = datetime.now(timezone.utc)
    record = {**payload.model_dump(mode="json"), "interview_id": interview_id, "application_id": interview["application_id"]}
    existing = await InterviewFeedbackRepository.find_one({"interview_id": interview_id, "interviewer_user_id": current_user.id})
    if existing:
        await InterviewFeedbackRepository.update(existing["id"], {**record, "updated_at": now})
        return {"status": "success", "message": "Đã cập nhật đánh giá", "id": existing["id"]}
    _id = await InterviewFeedbackRepository.create({**record, "interviewer_user_id": current_user.id, "created_at": now})
    job = await JobRepository.get_by_id(interview.get("job_id"), include_deleted=True) or {}
    application = await ApplicationRepository.get_by_id(interview["application_id"]) or {}
    company_id = interview.get("company_id")
    readers = await members_only(company_id, job.get("assigned_hr_ids") or []) \
        or await members_only(company_id, [interview.get("created_by_user_id")]) or await job_hr_ids(job)
    await notify(readers, "Có đánh giá phỏng vấn mới",
                 f"{wf.candidate_name(application)}: {interview.get('round_name')}", f"/hr/jobs/{interview.get('job_id')}",
                 sender_id=current_user.id, sender="hr_user", entity={"type": "interview", "id": interview_id})
    return {"status": "success", "message": "Đã nộp đánh giá phỏng vấn", "id": _id}
