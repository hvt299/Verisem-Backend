from fastapi import APIRouter, Depends, HTTPException, Body, BackgroundTasks, Query
from typing import List, Literal, Optional, Dict, Any
from datetime import datetime, timezone
from bson import ObjectId
from fastapi.concurrency import run_in_threadpool

from app.core.security import ensure_job_manager, get_current_user_optional, CurrentUser, require_hr, require_hr_or_admin, get_scope_filter, get_job_scope_filter
from app.middleware.subscription import get_company_plan_features, require_tier
from app.database.config import Collections, db_instance
from app.schemas.job_schema import JobCreateEnterprise, JobResponse, HRJobResponse
from app.schemas.common_schema import JobStatus, UserRole, CompanyStatus, AuditAction
from app.repositories.job_repository import JobRepository
from app.repositories.company_repository import CompanyRepository
from app.repositories.application_repository import ApplicationRepository
from app.repositories.user_repository import UserRepository

from app.services.industry_codes import ensure_valid_industries
from app.services.rescore_service import enqueue_rescore, rescore_job_applications
from app.services.vector_engine import compress_jd_data, get_embedding, get_top_contributing_sentences
from app.services import (application_messages, candidate_export, company_closing, company_workspace, cv_files, job_changes, job_posting,
                          plan_limits, response_time, retention)
from app.services.application_workflow import candidate_name
from app.services.notify import notify, tell_followers
from app.services.audit_service import log_action
from app.services.analytics_service import AnalyticsService
from app.middleware.rate_limit import limiter, user_key, company_key
from app.core.html_sanitizer import sanitize_rich_html
from fastapi import Request, Response
from fastapi.responses import FileResponse
from app.core.security import ensure_job_manager, require_qstash_signature
from pydantic import BaseModel, Field

RICH_TEXT_JOB_FIELDS = ("description", "requirements", "benefits", "other_info")
# Changing only these does not use an edit of max_job_edits and does not re-score (P3 3.5).
# The deadline is not part of the AI scoring either: extending a job must stay possible after the
# last edit of the plan, or an expired job could never be reopened.
LABEL_ONLY_FIELDS = {"department_id", "is_hot", "deadline", "gender_requirement", "gender_reason", "screening_questions"}
ANY_GENDER = "Không yêu cầu"
MIN_GENDER_REASON = 10
# _id breaks ties, so that the pages of the ranking never repeat or skip a candidate.
RANKING_SORT = {"ai_score.total_score": -1, "_id": 1}


async def _valid_department(department_id, company_id):
    """A job's department must be one of the company's departments (or none)."""
    if not department_id:
        return None
    from app.repositories.department_repository import DepartmentRepository
    dept = await DepartmentRepository.get_by_id(department_id) if ObjectId.is_valid(department_id) else None
    if not dept or dept.get("company_id") != company_id:
        raise HTTPException(status_code=400, detail="Phòng ban không thuộc công ty")
    return department_id

router = APIRouter(prefix="/api/v1/jobs", tags=["Job Management & Ranking"])


def _deadline_passed(deadline) -> bool:
    if isinstance(deadline, str):
        deadline = datetime.fromisoformat(deadline.replace("Z", "+00:00"))
    if not deadline:
        return False
    if deadline.tzinfo is None:
        deadline = deadline.replace(tzinfo=timezone.utc)
    return deadline <= datetime.now(timezone.utc)


def _check_job_input(job: dict, existing: Optional[dict] = None) -> None:
    """L8: rules that only the web form checked, or nobody. Not in the schema: JobResponse shares it,
    and an old job breaking a rule must still be readable. On an update a value left as it was is
    accepted, so that the other fields of an expired job can be edited."""
    old = existing or {}
    salary = job.get("salary") or {}
    low, high = salary.get("min_salary"), salary.get("max_salary")
    if job.get("salary") != old.get("salary") or not existing:
        if (low or 0) < 0 or (high or 0) < 0:
            raise HTTPException(status_code=400, detail="Mức lương không được âm")
        if low and high and low > high:
            raise HTTPException(status_code=400, detail="Lương tối thiểu không được lớn hơn lương tối đa")
    if job.get("headcount") is not None and job["headcount"] < 1 and job["headcount"] != old.get("headcount"):
        raise HTTPException(status_code=400, detail="Số lượng tuyển phải từ 1 trở lên")
    if _deadline_passed(job.get("deadline")) and _as_day(job["deadline"]) != _as_day(old.get("deadline")):
        raise HTTPException(status_code=400, detail="Hạn nộp hồ sơ phải từ hôm nay trở đi")


def _check_gender(job: dict) -> None:
    """A job open to one gender only is discrimination unless the work itself requires it, so the
    reason is mandatory and applicants can read it. The field takes no part in the scoring."""
    if (job.get("gender_requirement") or ANY_GENDER) == ANY_GENDER:
        job["gender_requirement"], job["gender_reason"] = ANY_GENDER, None
        return
    job["gender_reason"] = (job.get("gender_reason") or "").strip()
    if len(job["gender_reason"]) < MIN_GENDER_REASON:
        raise HTTPException(status_code=400, detail="Chỉ được yêu cầu giới tính khi công việc bắt buộc. Hãy ghi lý do "
                                                    f"nghề nghiệp (từ {MIN_GENDER_REASON} ký tự) hoặc chọn \"Không yêu cầu\".")


def _check_questions(job: dict) -> None:
    asked = [q["question"].casefold() for q in job.get("screening_questions") or []]
    if len(set(asked)) != len(asked):  # an answer is matched to its question by the text
        raise HTTPException(status_code=400, detail="Có hai câu hỏi sàng lọc giống nhau. Hãy bỏ bớt một câu.")


def _as_day(value):
    """The deadline's day in Vietnam: the form sends the day back with another number of milliseconds."""
    from app.services.application_workflow import VN_TZ
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if not value:
        return None
    return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).astimezone(VN_TZ).date()


def _no_edits_left(max_edits: int) -> str:
    return (f"Chiến dịch đã đạt giới hạn chỉnh sửa ({max_edits} lần). Nhằm tối ưu hệ thống AI, "
            "vui lòng tạo chiến dịch mới nếu thay đổi quá nhiều.")


async def _active_job_limit_error(company_id: str) -> Optional[str]:
    """Why the company cannot have one more open job, or None."""
    if await company_closing.is_closing(company_id):
        return company_closing.CLOSING_DETAIL
    max_active = (await get_company_plan_features(company_id)).get("max_active_jobs", 3)
    active = await JobRepository.count_documents({"company_id": company_id, "status": JobStatus.OPEN.value})
    if active >= max_active:
        return f"Công ty đã đạt giới hạn mở tối đa {max_active} chiến dịch cùng lúc. Vui lòng nâng cấp gói cước."
    return None


# Both spellings: without the bare path FastAPI answers "/jobs" with a redirect to its own host, and
# the browser drops the login cookie when the web app is on another domain.
@router.post("", include_in_schema=False)
@router.post("/")
@limiter.limit("30/minute", key_func=user_key)
async def create_job(request: Request, response: Response, job: JobCreateEnterprise, background_tasks: BackgroundTasks,
                     current_user: CurrentUser = Depends(require_hr)):
    limit_error = await _active_job_limit_error(current_user.company_id)
    if limit_error:
        raise HTTPException(status_code=403, detail=limit_error)
    
    job_dict = job.model_dump()
    _check_job_input(job_dict)
    _check_gender(job_dict)
    _check_questions(job_dict)
    for field in RICH_TEXT_JOB_FIELDS:
        job_dict[field] = sanitize_rich_html(job_dict.get(field))

    if current_user.role == UserRole.HR_MEMBER.value:
        job_dict["assigned_hr_ids"] = [current_user.id]

    if current_user.role != UserRole.ADMIN:
        job_dict["company_id"] = current_user.company_id

        features = await get_company_plan_features(current_user.company_id)
        if not features.get("can_set_hot_job", False):
            job_dict.pop("is_hot", None)
        # P3 3.5: custom AI weights were locked in the web app only. Without the feature the job
        # is scored with the industry weights configured by the Admin.
        if not features.get("can_customize_ai_weights", False):
            job_dict["score_weights"] = None

    job_dict["department_id"] = await _valid_department(job_dict.get("department_id"), job_dict["company_id"])

    company = await CompanyRepository.get_by_id(job_dict["company_id"])
    if not company or company.get("status") != CompanyStatus.VERIFIED.value:
        raise HTTPException(
            status_code=403, 
            detail="Công ty của bạn chưa được xác thực (KYC). Vui lòng chờ Admin duyệt để có thể đăng chiến dịch tuyển dụng."
        )

    if not job_dict.get("industry") or job_dict["industry"] == "other":
        company_industries = company.get("industries", ["other"])
        job_dict["industry"] = company_industries[0] if company_industries else "other"
    ensure_valid_industries([job_dict["industry"]])

    compressed_jd = compress_jd_data(job_dict)
    jd_vector = await get_embedding(compressed_jd)
    
    jd_search_text = f"{job.description} {job.requirements} {job.benefits or ''} {job.other_info or ''}".lower()
    
    job_dict.update({
        "created_by_user_id": current_user.id,
        "created_at": datetime.now(timezone.utc),
        "status": JobStatus.OPEN.value,
        "jd_search_text": jd_search_text,
        "jd_vector_ref": jd_vector
    })
    
    needs_approval = await company_workspace.job_needs_approval(current_user)
    if needs_approval:
        job_dict.update(status=JobStatus.DRAFT.value, posting_request=job_posting.request_by(current_user))

    job_id = await JobRepository.create(job_dict)
    if needs_approval:
        await job_posting.tell_owners(job_id, job_dict, current_user)
        return {"message": job_posting.WAITING_MESSAGE, "job_id": job_id, "semantic_ready": bool(jd_vector), "pending_approval": True}
    background_tasks.add_task(tell_followers, company, job_id, job.title)
    return {"message": "Tạo chiến dịch thành công", "job_id": job_id, "semantic_ready": bool(jd_vector)}

@router.get("/quota/active")
async def get_active_job_quota(current_user: CurrentUser = Depends(require_hr)):
    """Open jobs of the whole company against the plan limit (what POST /jobs checks). The job list
    of an HR Member holds only their assigned jobs, so the web app cannot count from it."""
    features = await get_company_plan_features(current_user.company_id)
    active = await JobRepository.count_documents({"company_id": current_user.company_id, "status": JobStatus.OPEN.value})
    return {"active_jobs": active, "max_active_jobs": features.get("max_active_jobs", 3), "grace": await plan_limits.grace(current_user.company_id)}


@router.get("", response_model=List[HRJobResponse], dependencies=[Depends(require_hr_or_admin)], include_in_schema=False)
@router.get("/", response_model=List[HRJobResponse], dependencies=[Depends(require_hr_or_admin)])
async def get_my_jobs(skip: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=100),
                      scope_filter: dict = Depends(get_job_scope_filter)):
    """One page, newest first. The list stopped at 100 jobs without saying so (L3): the web app now
    asks for the next page until one comes back shorter than `limit`."""
    # Plain queries instead of $lookup/let: same result, and testable on mongomock.
    jobs = await JobRepository.find_many(dict(scope_filter), sort=[("created_at", -1), ("_id", -1)], limit=limit, skip=skip)
    company_ids = {j.get("company_id") for j in jobs if ObjectId.is_valid(j.get("company_id") or "")}
    companies = await CompanyRepository.find_many(
        {"_id": {"$in": [ObjectId(c) for c in company_ids]}}, projection={"name": 1}, limit=0, include_deleted=True
    ) if company_ids else []
    names = {c["id"]: c.get("name") for c in companies}
    for job in jobs:
        job["company_name"] = names.get(job.get("company_id")) or "Công ty Ẩn danh"
    # Live count for the job cards (they used to download the whole ranking of every job).
    counts = {row["_id"]: row["n"] for row in await ApplicationRepository.aggregate_applications([
        {"$match": {"job_id": {"$in": [job["id"] for job in jobs]}}},
        {"$group": {"_id": "$job_id", "n": {"$sum": 1}}},
    ])} if jobs else {}
    waiting: dict = {}
    for app in await ApplicationRepository.find_many(
            {"job_id": {"$in": [job["id"] for job in jobs]}, "status": {"$in": list(response_time.WAITING_STATUSES)}},
            projection={"job_id": 1, "status": 1, "applied_at": 1, "status_history.changed_at": 1}, limit=0) if jobs else []:
        if (response_time.waiting_days(app) or 0) >= response_time.WAITING_DAYS:
            waiting[app["job_id"]] = waiting.get(app["job_id"], 0) + 1
    for job in jobs:
        job["num_applications"] = counts.get(job["id"], 0)
        job["waiting_applications"] = waiting.get(job["id"], 0)
        if job.get("edit_request"):
            job["edit_request"] = {k: job["edit_request"].get(k) for k in ("id", "status", "reason")}
    return jobs

@router.get("/{job_id}", response_model=HRJobResponse, dependencies=[Depends(require_hr_or_admin)])
async def get_job_detail(job_id: str, scope_filter: dict = Depends(get_job_scope_filter)):
    try:
        obj_id = ObjectId(job_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Định dạng ID không hợp lệ")

    job = await JobRepository.find_one({"_id": obj_id, **scope_filter})
    if not job:
        raise HTTPException(status_code=404, detail="Không tìm thấy chiến dịch hoặc bạn không có quyền xem")
    await live_job_counts(job)
    return job

@router.put("/{job_id}")
@limiter.limit("30/minute", key_func=user_key)
async def update_job(
    request: Request,
    response: Response,
    job_id: str,
    background_tasks: BackgroundTasks,
    job_update: JobCreateEnterprise = Body(...),
    edit_request_id: Optional[str] = Query(None, max_length=40, description="H5: phần sửa chờ duyệt đã điền sẵn trong form"),
    current_user: CurrentUser = Depends(require_hr),
    scope_filter: dict = Depends(get_scope_filter)
):
    await ensure_job_manager(job_id, current_user)
    before = await JobRepository.get_by_id(job_id, extra_query=scope_filter) or {}
    result = await _update_job(job_id, job_update, background_tasks, current_user, scope_filter, edit_request_id)
    if not result.get("pending_approval"):
        await job_posting.close_edit(job_id, before, edit_request_id, current_user, applied=result.get("rescore") != "no_change")
        if result.get("rescore") == "no_change":
            result["rescore"] = "unchanged"
    return result


async def _update_job(job_id: str, job_update: JobCreateEnterprise, background_tasks: BackgroundTasks, current_user: CurrentUser,
                      scope_filter: dict, edit_request_id: Optional[str] = None) -> dict:
    update_data = job_update.model_dump()
    
    if current_user.role != UserRole.ADMIN:
        features = await get_company_plan_features(current_user.company_id)
        if not features.get("can_set_hot_job", False):
            update_data.pop("is_hot", None)

        company = await CompanyRepository.get_by_id(current_user.company_id)
        if not company or company.get("status") != CompanyStatus.VERIFIED.value:
            raise HTTPException(
                status_code=403, 
                detail="Công ty của bạn chưa được xác thực (KYC). Vui lòng chờ Admin duyệt để có thể cập nhật chiến dịch tuyển dụng."
            )
    
    existing_job = await JobRepository.get_by_id(job_id, extra_query=scope_filter)
    
    if not existing_job:
        raise HTTPException(status_code=404, detail="Không tìm thấy Job hoặc bạn không có quyền chỉnh sửa")

    features = await get_company_plan_features(current_user.company_id)
    _check_job_input(update_data, existing_job)
    max_edits = features.get("max_job_edits", 5)
    current_edits = existing_job.get("edit_count", 0)
    is_draft = existing_job.get("status") == JobStatus.DRAFT.value  # waits for the Owner: correcting it costs no edit

    update_data = job_update.model_dump()
    _check_gender(update_data)
    _check_questions(update_data)
    if current_user.role != UserRole.ADMIN and not features.get("can_customize_ai_weights", False):
        update_data["score_weights"] = existing_job.get("score_weights")  # P3 3.5: keep, never set
    # Không cho đổi công ty sở hữu job qua payload (chống chuyển job sang công ty khác)
    update_data["company_id"] = existing_job.get("company_id")
    update_data["department_id"] = await _valid_department(update_data.get("department_id"), update_data["company_id"])
    for field in RICH_TEXT_JOB_FIELDS:
        update_data[field] = sanitize_rich_html(update_data.get(field))
    
    # P3 (decided 06/12): a plan with can_set_hot_job may also turn "hot" on or off when editing
    # (3a4b2ff had made it admin-only, while the edit form showed the switch).
    if current_user.role != UserRole.ADMIN and not features.get("can_set_hot_job", False):
        update_data.pop("is_hot", None)

    if not update_data.get("industry") or update_data["industry"] == "other":
        target_company_id = update_data.get("company_id") or existing_job.get("company_id")
        if target_company_id:
            company_data = await CompanyRepository.get_by_id(target_company_id)
            if company_data:
                company_industries = company_data.get("industries", ["other"])
                update_data["industry"] = company_industries[0] if company_industries else "other"
    ensure_valid_industries([update_data.get("industry")])

    # P3 3.5: every save used to count as an edit and re-score all candidates, even with nothing
    # changed. Now an unchanged form costs nothing, and moving the job to another department
    # (an organisational label) is saved without using an edit or a re-scoring.
    changed = {k for k, v in update_data.items() if existing_job.get(k) != v}
    if not changed:
        return {"status": "success", "message": "Không có thay đổi nào để lưu.", "rescore": "no_change"}

    if not is_draft and await company_workspace.job_needs_approval(current_user):
        wanted = {k: update_data[k] for k in changed}
        if job_posting.needs_owner(existing_job, wanted):
            if current_edits >= max_edits and not changed <= LABEL_ONLY_FIELDS:
                raise HTTPException(status_code=403, detail=_no_edits_left(max_edits))
            return await job_posting.ask_edit(job_id, existing_job, wanted, current_user, edit_request_id)

    # A new deadline reopens a job that had expired. Before, the job stayed "expired": hidden from
    # applicants while the HR pages showed it as open.
    reopen_note = ""
    if existing_job.get("status") == JobStatus.EXPIRED.value and not _deadline_passed(update_data.get("deadline")):
        limit_error = await _active_job_limit_error(existing_job.get("company_id"))
        if existing_job.get("is_suspended"):
            reopen_note = " Tin đang bị quản trị viên khóa nên chưa mở lại."
        elif limit_error:
            reopen_note = f" Tin chưa mở lại: {limit_error}"
        else:
            update_data["status"] = JobStatus.OPEN.value
            changed.add("status")
            reopen_note = " Tin đã mở lại."

    if changed <= LABEL_ONLY_FIELDS | {"status"}:
        await JobRepository.update(job_id, {**{k: update_data[k] for k in changed},
                                            "updated_at": datetime.now(timezone.utc)}, extra_query=scope_filter)
        if await job_posting.ask_again(job_id, existing_job, current_user):
            return {"status": "success", "message": job_posting.WAITING_MESSAGE, "rescore": "unchanged"}
        return {"status": "success", "message": "Đã cập nhật chiến dịch (không tính lượt sửa)." + reopen_note,
                "rescore": "unchanged"}

    if current_edits >= max_edits and not is_draft:
        raise HTTPException(status_code=403, detail=_no_edits_left(max_edits))
    if not is_draft:
        update_data["edit_count"] = current_edits + 1

    compressed_jd = compress_jd_data(update_data)
    
    new_jd_vector = await get_embedding(compressed_jd)
    
    jd_search_text = f"{job_update.description} {job_update.requirements} {job_update.benefits or ''} {job_update.other_info or ''}".lower()
    
    update_data.update({
        "updated_at": datetime.now(timezone.utc), 
        "jd_search_text": jd_search_text,
        "jd_vector_ref": new_jd_vector
    })

    await JobRepository.update(job_id, update_data, extra_query=scope_filter)

    if job_changes.changes(existing_job, update_data):
        told = await job_changes.count_affected(job_id)
        background_tasks.add_task(job_changes.tell_applicants, existing_job, update_data, job_id)
        if told:
            reopen_note += f" Đã báo thay đổi cho {told} ứng viên đã nộp đơn."

    before_state = {k: v for k, v in existing_job.items() if k != "_id"}
    after_state = {**before_state, **update_data}

    await log_action(
        actor_id=current_user.id,
        actor_role=current_user.role,
        action=AuditAction.JOB_UPDATED if hasattr(AuditAction, 'JOB_UPDATED') else "job_updated",
        target_type="job",
        target_id=job_id,
        note="Cập nhật JD hoặc Trọng số AI",
        before_state=before_state,
        after_state=after_state
    )

    if is_draft:
        asked = await job_posting.ask_again(job_id, {**existing_job, "title": update_data["title"]}, current_user)
        if not await ApplicationRepository.count_documents({"job_id": job_id}):
            return {"status": "success", "message": job_posting.WAITING_MESSAGE if asked else "Đã lưu tin.", "rescore": "unchanged"}

    max_rescores = features.get("max_rescores_per_job", 2)
    current_rescores = existing_job.get("rescore_count", 0)

    # Within the plan's re-scoring quota: queue the re-scoring (QStash, or a background task as
    # fallback). Over the quota: the JD is saved but the existing scores are kept (COR-01).
    if current_rescores < max_rescores:
        await JobRepository.update_custom({"_id": ObjectId(job_id)}, {"$inc": {"rescore_count": 1}})
        mode = await enqueue_rescore(job_id, background_tasks)
        message = "Cập nhật JD thành công. Hệ thống đã đưa tác vụ chấm lại CV vào hàng đợi."
    else:
        mode = "quota_exceeded"
        message = (f"Cập nhật JD thành công. Chiến dịch đã dùng hết {max_rescores} lượt chấm lại tự động "
                   "của gói cước, điểm hiện tại của ứng viên được giữ nguyên.")

    return {"status": "success", "message": message + reopen_note, "rescore": mode}


@router.get("/{job_id}/closing")
async def closing_summary(job_id: str, current_user: CurrentUser = Depends(require_hr),
                          scope_filter: dict = Depends(get_scope_filter)):
    """What the "close this job" dialog shows (H3, U6): how many were hired, and which applicants
    would be left without an answer. The web app answers them through /cv/applications/bulk-status."""
    job = await JobRepository.get_by_id(job_id, extra_query=scope_filter)
    if not job:
        raise HTTPException(status_code=404, detail="Không tìm thấy Job hoặc bạn không có quyền chỉnh sửa")
    await ensure_job_manager(job_id, current_user)
    by_status: dict = {}
    for app in await ApplicationRepository.find_many({"job_id": job_id}, projection={"status": 1},
                                                     sort=[("applied_at", 1), ("_id", 1)], limit=0):
        by_status.setdefault(app.get("status") or "new", []).append(app["id"])
    return {"status": "success", "data": {
        "headcount": job.get("headcount"), "hired": len(by_status.get("hired", [])),
        "waiting_ids": [i for s in response_time.WAITING_STATUSES for i in by_status.get(s, [])],
        "in_progress": len(by_status.get("interview", [])) + len(by_status.get("offered", []))}}


class JobStatusRequest(BaseModel):
    status: Literal["open", "closed"]


@router.patch("/{job_id}/status")
@limiter.limit("30/minute", key_func=user_key)
async def set_job_status(
    request: Request,
    response: Response,
    job_id: str,
    payload: JobStatusRequest,
    background_tasks: BackgroundTasks,
    current_user: CurrentUser = Depends(require_hr),
    scope_filter: dict = Depends(get_scope_filter)
):
    """Close a job (no new applications, every candidate is kept) or open it again. Opening a draft
    posts it (H5); a member who needs the Owner's approval only asks for it."""
    job = await JobRepository.get_by_id(job_id, extra_query=scope_filter)
    if not job:
        raise HTTPException(status_code=404, detail="Không tìm thấy Job hoặc bạn không có quyền chỉnh sửa")
    await ensure_job_manager(job_id, current_user)
    if job.get("is_suspended"):
        raise HTTPException(status_code=409, detail="Tin đang bị quản trị viên khóa. Vui lòng gửi yêu cầu qua trang Hỗ trợ.")
    if job.get("status") == payload.status:
        return {"status": "success", "job_status": payload.status, "message": "Tin đã ở trạng thái này."}
    is_draft = job.get("status") == JobStatus.DRAFT.value
    if is_draft and payload.status == JobStatus.CLOSED.value:
        raise HTTPException(status_code=409, detail="Tin này chưa đăng nên không cần đóng. Bạn có thể xóa tin.")
    if is_draft and await company_workspace.job_needs_approval(current_user):
        await job_posting.ask_again(job_id, job, current_user)
        return {"status": "success", "job_status": JobStatus.DRAFT.value, "message": job_posting.WAITING_MESSAGE}

    now = datetime.now(timezone.utc)
    changes = {"status": payload.status, "updated_at": now, "closed_at": now}
    if payload.status == JobStatus.OPEN.value:
        changes["closed_at"] = None
        if _deadline_passed(job.get("deadline")):
            raise HTTPException(status_code=400, detail="Hạn nộp đã qua. Hãy sửa hạn nộp sang ngày mới rồi mở lại tin.")
        company = await CompanyRepository.get_by_id(job.get("company_id"))
        if not company or company.get("status") != CompanyStatus.VERIFIED.value:
            raise HTTPException(status_code=403, detail="Công ty chưa được xác thực (KYC) nên chưa mở tin được.")
        limit_error = await _active_job_limit_error(job.get("company_id"))
        if limit_error:
            raise HTTPException(status_code=403, detail=limit_error)

    if is_draft:
        # The day applicants see is the day it was posted. The status in the query: posted once only.
        if not await JobRepository.update_custom({"_id": ObjectId(job_id), "status": JobStatus.DRAFT.value},
                                                 {"$set": {**changes, "created_at": now}, "$unset": {"posting_request": ""}}):
            raise HTTPException(status_code=409, detail="Tin này vừa được xử lý. Hãy tải lại trang.")
        await job_posting.tell_posted(job_id, job, current_user)
        background_tasks.add_task(tell_followers, company, job_id, job.get("title") or "")
    else:
        await JobRepository.update(job_id, changes, extra_query=scope_filter)
    await log_action(
        actor_id=current_user.id, actor_role=current_user.role, action=AuditAction.JOB_UPDATED,
        target_type="job", target_id=job_id,
        note="Đăng tin tuyển dụng" if is_draft else "Mở lại tin tuyển dụng" if payload.status == JobStatus.OPEN.value else "Đóng tin tuyển dụng",
        before_state={"status": job.get("status")}, after_state={"status": payload.status})
    return {"status": "success", "job_status": payload.status,
            "message": "Đã đăng tin." if is_draft else "Đã mở lại tin." if payload.status == JobStatus.OPEN.value
            else "Đã đóng tin. Hồ sơ ứng viên được giữ nguyên."}


class ReturnRequest(BaseModel):
    reason: str = Field(..., max_length=500)


@router.post("/{job_id}/return")
async def return_job(job_id: str, payload: ReturnRequest, current_user: CurrentUser = Depends(require_hr),
                     scope_filter: dict = Depends(get_scope_filter)):
    """H5: the Owner sends a draft back to its writer with the reason."""
    if current_user.role != UserRole.HR_OWNER.value:
        raise HTTPException(status_code=403, detail="Chỉ Owner mới trả lại được tin")
    job = await JobRepository.get_by_id(job_id, extra_query=scope_filter)
    if not job:
        raise HTTPException(status_code=404, detail="Không tìm thấy Job hoặc bạn không có quyền chỉnh sửa")
    if not payload.reason.strip():
        raise HTTPException(status_code=400, detail="Hãy ghi lý do để người soạn biết cần sửa gì")
    if (job.get("posting_request") or {}).get("status") != "pending" or not await job_posting.give_back(
            job_id, job, payload.reason.strip(), current_user):
        raise HTTPException(status_code=409, detail="Tin này không còn chờ duyệt. Hãy tải lại trang.")
    await log_action(actor_id=current_user.id, actor_role=current_user.role, action=AuditAction.JOB_UPDATED,
                     target_type="job", target_id=job_id, note="Trả lại tin chờ duyệt")
    return {"status": "success", "message": "Đã trả lại tin cho người soạn"}


class EditDecision(BaseModel):
    request_id: str = Field(..., max_length=40)
    approve: bool
    reason: Optional[str] = Field(default=None, max_length=500)


@router.post("/{job_id}/edit-approval")
async def decide_edit(job_id: str, payload: EditDecision, background_tasks: BackgroundTasks,
                      current_user: CurrentUser = Depends(require_hr), scope_filter: dict = Depends(get_scope_filter)):
    """H5: the Owner applies a member's edit of a posted job, or returns it with a reason."""
    if current_user.role != UserRole.HR_OWNER.value:
        raise HTTPException(status_code=403, detail="Chỉ Owner mới duyệt được phần sửa tin")
    job = await JobRepository.get_by_id(job_id, extra_query=scope_filter)
    if not job:
        raise HTTPException(status_code=404, detail="Không tìm thấy Job hoặc bạn không có quyền chỉnh sửa")
    reason = (payload.reason or "").strip()
    if not payload.approve and not reason:
        raise HTTPException(status_code=400, detail="Hãy ghi lý do để người soạn biết cần sửa gì")
    waiting = job.get("edit_request") or {}
    gone = HTTPException(status_code=409, detail="Phần sửa này vừa thay đổi hoặc không còn chờ duyệt. Hãy tải lại trang.")
    if waiting.get("id") != payload.request_id or waiting.get("status") != "pending":
        raise gone
    if not payload.approve:
        if not await job_posting.return_edit(job_id, job, reason, current_user):
            raise gone
        await log_action(actor_id=current_user.id, actor_role=current_user.role, action=AuditAction.JOB_UPDATED,
                         target_type="job", target_id=job_id, note="Trả lại phần sửa tin")
        return {"status": "success", "message": "Đã trả lại phần sửa cho người soạn"}
    if not await job_posting.mark_edit(job_id, waiting["id"], "pending", "applying"):
        raise gone
    try:
        current = {k: job[k] for k in JobCreateEnterprise.model_fields if job.get(k) is not None}
        result = await _update_job(job_id, JobCreateEnterprise(**{**current, **waiting["data"]}), background_tasks, current_user, scope_filter)
    except BaseException:
        await job_posting.mark_edit(job_id, waiting["id"], "applying", "pending")
        raise
    await job_posting.close_edit(job_id, job, waiting["id"], current_user)
    return {**result, "rescore": "unchanged" if result["rescore"] == "no_change" else result["rescore"]}


@router.delete("/{job_id}/edit-request/{request_id}")
async def drop_edit(job_id: str, request_id: str, current_user: CurrentUser = Depends(require_hr), scope_filter: dict = Depends(get_scope_filter)):
    """The member gives up the edit; the posted job was never changed."""
    await ensure_job_manager(job_id, current_user)
    job = await JobRepository.get_by_id(job_id, extra_query=scope_filter)
    if not job or (job.get("edit_request") or {}).get("id") != request_id or (job["edit_request"]["status"] == "applying" and current_user.role != UserRole.HR_OWNER.value):
        raise HTTPException(status_code=409, detail="Phần sửa này không còn chờ duyệt. Hãy tải lại trang.")
    await job_posting.close_edit(job_id, job, request_id, current_user, applied=False)
    return {"status": "success", "message": "Đã bỏ phần sửa. Tin đang đăng giữ nguyên."}


@router.delete("/{job_id}", dependencies=[Depends(require_hr)])
async def delete_job(job_id: str, current_user: CurrentUser = Depends(require_hr), scope_filter: dict = Depends(get_scope_filter)):
    """Only a job without applications. Deleting used to erase every application with it, so the
    applicants lost their history and the company lost the record of whom it hired."""
    await ensure_job_manager(job_id, current_user)
    if not await JobRepository.get_by_id(job_id, extra_query=scope_filter):
        raise HTTPException(status_code=404, detail="Không tìm thấy Job hoặc bạn không có quyền xóa")
    applications = await ApplicationRepository.count_documents({"job_id": job_id})
    if applications:
        raise HTTPException(status_code=409, detail=f"Tin đã có {applications} hồ sơ ứng tuyển nên không xóa được. "
                                                    "Hãy đóng tin để ngừng nhận hồ sơ mới.")
    deleted_count = await JobRepository.delete(job_id, extra_query=scope_filter)
    if deleted_count == 0:
        raise HTTPException(status_code=404, detail="Không tìm thấy Job hoặc bạn không có quyền xóa")
        
    await log_action(
        actor_id=current_user.id, actor_role=current_user.role, action=AuditAction.JOB_DELETED,
        target_type="job", target_id=job_id, note="Xóa tin chưa có hồ sơ ứng tuyển")
    return {"status": "success", "message": "Đã xóa chiến dịch."}


async def _attach_cover_letters(applications: list) -> None:
    """Add `cover_letter` {name, file_url} to the applications sent with one. A letter the applicant
    removed from their library afterwards is still part of the application (include_deleted). It
    must belong to that applicant, or to the company when HR attached it."""
    from app.repositories.cover_letter_repository import CoverLetterRepository
    ids = {a["cover_letter_id"] for a in applications if ObjectId.is_valid(a.get("cover_letter_id") or "")}
    letters = {c["id"]: c for c in await CoverLetterRepository.find_many(
        {"_id": {"$in": [ObjectId(i) for i in ids]}}, limit=0, include_deleted=True)} if ids else {}
    for a in applications:
        letter = letters.get(a.get("cover_letter_id"))
        if not letter or not letter.get("file_url"):
            continue
        owner = letter.get("owner_user_id")
        if (owner and owner == a.get("applicant_user_id")) or \
                (not owner and letter.get("company_id") == a.get("company_id")):
            a["cover_letter"] = {"name": letter.get("display_name") or letter.get("filename") or "Thư giới thiệu",
                                 "file_url": letter["file_url"]}


# The ranking holds HR's internal notes, scores and rejection reasons: the company's HR only,
# not the platform's administrators.
@router.get("/{job_id}/ranking", dependencies=[Depends(require_hr)])
async def get_job_ranking(job_id: str,
                          skip: int = Query(0, ge=0),
                          limit: int = Query(200, ge=1, le=200),
                          scope_filter: dict = Depends(get_scope_filter),
                          job_scope: dict = Depends(get_job_scope_filter)):
    try:
        job = await JobRepository.get_by_id(job_id, extra_query=job_scope)
    except:
        raise HTTPException(status_code=400, detail="Mã Job không hợp lệ")
        
    if not job:
        raise HTTPException(status_code=404, detail="Không tìm thấy chiến dịch hoặc bạn không có quyền xem")

    company_info = None
    if job.get("company_id"):
        try:
            company = await CompanyRepository.get_by_id(job["company_id"])
            if company:
                company["id"] = company.get("id") or str(company.pop("_id", ""))
                # Dữ liệu cũ có thể lưu các field tham chiếu dạng ObjectId → ép về str để serialize được
                for key, value in company.items():
                    if isinstance(value, ObjectId):
                        company[key] = str(value)
                company_info = company
        except:
            pass

    match_stage = {"job_id": job_id}
    if scope_filter:
        match_stage.update(scope_filter)

    pipeline = [
        {"$match": match_stage},
        {"$sort": RANKING_SORT},
        {"$skip": skip},
        {"$limit": limit}
    ]
    total = await ApplicationRepository.count_documents(dict(match_stage))
    
    applications = await ApplicationRepository.aggregate_applications(pipeline)
    
    # The semantic part needs a vector of the job and of the CV. Both stay empty when the embedding
    # service was off, and the score is then too low without any sign of it.
    cv_ids = [ObjectId(c) for c in {(a.get("cv_snapshot") or {}).get("cv_document_id") for a in applications} if ObjectId.is_valid(c or "")]
    from app.repositories.cv_repository import CVRepository
    no_vector = {c["id"] for c in await CVRepository.find_many(
        {"_id": {"$in": cv_ids}, "cv_vector_ref": {"$in": [None, []]}, "erased_at": None},
        projection={"_id": 1}, limit=0, include_deleted=True)} if cv_ids else set()
    job_has_vector = bool(job.get("jd_vector_ref"))

    from app.services.company_workspace import do_not_contact
    labels = await do_not_contact(job.get("company_id"))
    leaderboard = []
    for app in applications:
        snapshot = app.get("cv_snapshot") or {}
        app["do_not_contact"] = labels.find(user_id=app.get("applicant_user_id"), cv_ids=(snapshot.get("cv_document_id"),),
                                            email=(snapshot.get("candidate_info") or {}).get("email"))
        app.update(application_messages.summary(app, application_messages.HR))
        app.pop("messages", None)
        app["candidate_name"] = candidate_name(app)
        app["waiting_days"] = response_time.waiting_days(app)
        app["anonymize_at"] = retention.anonymize_at(app, job)
        app["semantic_missing"] = not job_has_vector or (app.get("cv_snapshot") or {}).get("cv_document_id") in no_vector
        app["id"] = app.get("id") or str(app.pop("_id", ""))
        
        cv_snap = app.get("cv_snapshot", {})
        app["candidate_info"] = cv_snap.get("candidate_info", {})
        app["filename"] = cv_snap.get("filename", "CV Không xác định")
        app["extracted_skills"] = cv_snap.get("extracted_skills", [])
        app["file_url"] = cv_snap.get("file_url", "")
        
        leaderboard.append(app)
    await _attach_cover_letters(leaderboard)
    await _name_senders([a["offer_request"] for a in leaderboard if a.get("offer_request")]
                        + [job[k] for k in ("posting_request", "edit_request") if job.get(k)])
    if job.get("edit_request"):
        job["edit_request"]["changes"] = job_posting.edit_changes(job, job["edit_request"].pop("data"))
    job["num_applications"] = total  # the stored counter is never updated (live_job_counts)

    job["id"] = job.get("id") or str(job.pop("_id", ""))
    job["semantic_ready"] = job_has_vector
    
    return {
        "job_info": job,
        "company_info": company_info,
        "total_candidates": total,  # of the whole job; `leaderboard` is one page (skip, limit)
        "leaderboard": leaderboard
    }

@router.get("/{job_id}/export", dependencies=[Depends(require_tier("can_export_analytics"))])
async def export_job_analytics(
    job_id: str, 
    format: str = Query("csv", description="xlsx (Excel, cho HR) hoặc csv (cho phần mềm khác)"),
    current_user: CurrentUser = Depends(require_hr),
    scope_filter: dict = Depends(get_scope_filter)
):
    """The job's candidates as a file. Every export is written to the audit log: it holds the
    names, e-mails and phone numbers of all candidates."""
    kind = {"xlsx": "xlsx", "excel": "xlsx", "csv": "csv"}.get(format.lower())
    if not kind:
        raise HTTPException(status_code=400, detail="Chỉ hỗ trợ xuất Excel (xlsx) hoặc CSV.")
    try:
        job = await JobRepository.get_by_id(job_id, extra_query=scope_filter)
    except Exception:
        raise HTTPException(status_code=400, detail="Mã Job không hợp lệ")
    if not job:
        raise HTTPException(status_code=404, detail="Không tìm thấy chiến dịch tuyển dụng")
    await ensure_job_manager(job_id, current_user)

    match_stage = {"job_id": job_id, **(scope_filter or {})}
    applications = await ApplicationRepository.aggregate_applications([
        {"$match": match_stage},
        {"$sort": RANKING_SORT},
    ])
    ranked, others = candidate_export.build_rows(applications, await _rounds_by_application(job))
    if kind == "xlsx":
        content = await run_in_threadpool(candidate_export.to_xlsx, job, ranked, others)
        media_type = candidate_export.XLSX_MEDIA_TYPE
    else:
        content = candidate_export.to_csv(ranked, others)
        media_type = "text/csv; charset=utf-8"

    await log_action(
        actor_id=current_user.id, actor_role=current_user.role, action=AuditAction.CANDIDATES_EXPORTED,
        target_type="job", target_id=job_id, note=f"Xuất danh sách {len(applications)} ứng viên ({kind})")
    return Response(
        content=content,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="verisem_job_{job_id}_ranking.{kind}"'},
    )

class CVDownloadRequest(BaseModel):
    application_ids: Optional[List[str]] = None  # empty: every candidate of the job
    statuses: Optional[List[str]] = None


@router.post("/{job_id}/cvs/download", dependencies=[Depends(require_tier("can_export_analytics"))])
@limiter.limit("10/hour", key_func=user_key)
async def download_job_cvs(
    request: Request,
    job_id: str,
    payload: CVDownloadRequest,
    background_tasks: BackgroundTasks,
    current_user: CurrentUser = Depends(require_hr),
    scope_filter: dict = Depends(get_scope_filter)
):
    """The CV files of a job in one .zip, with the Excel list. A file starts with the rank the
    candidate has in that list. Same plan feature and audit log as the export."""
    job = await JobRepository.get_by_id(job_id, extra_query=scope_filter)
    if not job:
        raise HTTPException(status_code=404, detail="Không tìm thấy chiến dịch tuyển dụng")
    await ensure_job_manager(job_id, current_user)

    applications = await ApplicationRepository.aggregate_applications([
        {"$match": {"job_id": job_id, **(scope_filter or {})}}, {"$sort": RANKING_SORT}])
    wanted, ranked_apps, rank = set(payload.application_ids or []), [], 0
    for app in applications:
        app["id"] = app.get("id") or str(app.pop("_id", ""))
        counted = app.get("status") not in candidate_export.UNRANKED
        rank += counted
        if (not wanted or app["id"] in wanted) and (not payload.statuses or app.get("status") in payload.statuses):
            ranked_apps.append((rank if counted else None, app))
    if not ranked_apps:
        raise HTTPException(status_code=404, detail="Không có hồ sơ nào phù hợp để tải")
    if len(ranked_apps) > cv_files.MAX_FILES:
        raise HTTPException(status_code=400, detail=f"Có {len(ranked_apps)} CV, mỗi lần tải tối đa {cv_files.MAX_FILES}. "
                                                    "Hãy lọc theo trạng thái hoặc chọn từng ứng viên.")
    ranked, others = candidate_export.build_rows(applications, await _rounds_by_application(job))
    sheet = await run_in_threadpool(candidate_export.to_xlsx, job, ranked, others)
    path, failed = await cv_files.build_zip(ranked_apps, {"Danh_sach_ung_vien.xlsx": sheet})
    if failed == len(ranked_apps):
        cv_files.remove(path)
        raise HTTPException(status_code=502, detail="Không tải được CV nào lúc này. Vui lòng thử lại sau.")
    await log_action(
        actor_id=current_user.id, actor_role=current_user.role, action=AuditAction.CANDIDATES_EXPORTED,
        target_type="job", target_id=job_id, note=f"Tải {len(ranked_apps) - failed} file CV (zip)")
    background_tasks.add_task(cv_files.remove, path)
    return FileResponse(path, media_type="application/zip", filename=f"verisem_job_{job_id}_cv.zip",
                        headers={"X-Failed-Files": str(failed)}, background=background_tasks)


async def _rounds_by_application(job: dict) -> dict:
    from app.repositories.interview_repository import InterviewRepository
    rounds: dict = {}
    for r in await InterviewRepository.find_many({"job_id": job["id"], "company_id": job.get("company_id")},
                                                 sort=[("scheduled_time", 1)], limit=0):
        rounds.setdefault(r.get("application_id"), []).append(r)
    return rounds


@router.get("/dashboard/metrics")
async def get_dashboard_metrics(
    scope: str = Query("company", description="Góc nhìn: 'company' (Owner) hoặc 'me' (Member)"),
    current_user: CurrentUser = Depends(require_hr)
):
    if scope == "me":
        data = await AnalyticsService.get_member_workspace_metrics(current_user.id)
        return {"status": "success", "data": data}
    else:
        if current_user.role != UserRole.HR_OWNER.value:
            raise HTTPException(status_code=403, detail="Chỉ HR Owner mới được xem số liệu toàn công ty")
            
        data = await AnalyticsService.get_owner_dashboard_metrics(current_user.company_id)
        return {"status": "success", "data": data}

@router.get("/public/list")
async def get_public_jobs(
    page: int = Query(1, ge=1, description="Số trang"),
    page_size: int = Query(20, ge=1, le=100, description="Kích thước trang (tối đa 100)"),
    q: Optional[str] = Query(None, max_length=200, description="Từ khóa: tiêu đề, công ty, mô tả, địa chỉ"),
    status: Optional[str] = Query(None, description="open | closed | expired (mặc định: cả ba)"),
    industry: Optional[str] = Query(None, description="Mã ngành, nhiều giá trị cách nhau bởi dấu phẩy"),
    job_level: Optional[str] = Query(None, description="Cấp bậc, nhiều giá trị (không phân biệt hoa/thường)"),
    work_mode: Optional[str] = Query(None, description="Office, Hybrid, Remote (nhiều giá trị)"),
    employment_type: Optional[str] = Query(None, description="Full-time, Part-time... (nhiều giá trị)"),
    company_id: Optional[str] = Query(None, description="Chỉ job của công ty này"),
    company: Optional[str] = Query(None, max_length=200, description="Tên công ty (khớp chính xác)"),
    provinces: Optional[str] = Query(None, description="Mã tỉnh/thành, nhiều giá trị"),
    districts: Optional[str] = Query(None, description="Mã quận/huyện, nhiều giá trị"),
    wards: Optional[str] = Query(None, description="Mã phường/xã, nhiều giá trị"),
    foreign: Optional[str] = Query(None, max_length=100, description="Địa điểm nước ngoài (tìm trong địa chỉ)"),
    is_hot: Optional[bool] = Query(None, description="true: chỉ job hot; false: chỉ job thường"),
    salary: Optional[str] = Query(None, description="'negotiable' hoặc 'min-max' theo VND ('50000000-' = không trần)"),
    experience: Optional[str] = Query(None, description="'none', 'intern', 'fresher' hoặc 'min-max' năm"),
    skills: Optional[str] = Query(None, description="Kỹ năng bắt buộc, nhiều giá trị (có ít nhất một)"),
    related_to: Optional[str] = Query(None, description="ID job: trả các job cùng công ty hoặc cùng ngành, trừ chính nó"),
    deadline_within: Optional[int] = Query(None, ge=1, le=365, description="Chỉ job đang mở, hết hạn trong số ngày này"),
    sort: Literal["featured", "newest", "oldest", "deadline_soon", "salary_high", "salary_low"] = Query(
        "featured", description="featured: job đang mở, rồi nổi bật, rồi mới; deadline_soon: chỉ job đang mở và còn hạn"),
):
    """P3-1d: always one page (default 20, at most 100). Filtering and sorting run in MongoDB;
    the web pages used to download every job and filter in the browser."""
    import hashlib
    import json
    import math
    from app.services.public_job_search import (
        build_public_jobs_query, parse_object_id, PUBLIC_JOB_PROJECTION, SORTS,
    )

    params = dict(page=page, page_size=page_size, q=q, status=status, industry=industry, job_level=job_level,
                  work_mode=work_mode, employment_type=employment_type, company_id=company_id, company=company,
                  provinces=provinces, districts=districts, wards=wards, foreign=foreign, is_hot=is_hot,
                  salary=salary, experience=experience, skills=skills, related_to=related_to, deadline_within=deadline_within, sort=sort)
    redis = db_instance.redis
    cache_key = "cache:jobs:public:list_v5:" + hashlib.sha1(
        json.dumps(params, sort_keys=True, default=str).encode()).hexdigest()
    if redis:
        try:
            cached = await redis.get(cache_key)
            if cached:
                return json.loads(cached)
        except Exception:
            pass

    db = db_instance.db
    v_comps = await db[Collections.COMPANIES].find(
        {"status": CompanyStatus.VERIFIED.value, "deleted_at": None},
        {"_id": 1, "name": 1, "logo_url": 1}
    ).to_list(None)
    comp_map = {str(c["_id"]): c for c in v_comps}

    company_ids = None
    if company_id:
        company_ids = [company_id]
    if company and company.strip():
        named = [cid for cid, c in comp_map.items() if (c.get("name") or "").strip() == company.strip()]
        company_ids = named if company_ids is None else [c for c in company_ids if c in named]

    related = None
    if related_to:
        rid = parse_object_id(related_to)
        base = await db[Collections.JOBS].find_one({"_id": rid}, {"company_id": 1, "industry": 1}) if rid else None
        if not base:
            raise HTTPException(status_code=404, detail="Không tìm thấy việc làm")
        related = base

    query = build_public_jobs_query(
        verified_company_ids=list(comp_map), status=status, q=q, industry=industry, job_level=job_level,
        work_mode=work_mode, employment_type=employment_type, company_ids=company_ids,
        provinces=provinces, districts=districts, wards=wards, foreign=foreign, is_hot=is_hot,
        salary=salary, experience=experience, skills=skills, related=related,
        with_deadline=sort == "deadline_soon", deadline_within=deadline_within,
    )

    total = await db[Collections.JOBS].count_documents(query)
    cursor = (db[Collections.JOBS].find(query, PUBLIC_JOB_PROJECTION)
              .sort(SORTS[sort]).skip((page - 1) * page_size).limit(page_size))
    raw_jobs = await cursor.to_list(page_size)

    result = []
    for job in raw_jobs:
        comp_info = comp_map.get(str(job.get("company_id", "")))
        if comp_info:
            job["company_name"] = comp_info.get("name") or job.get("company_name", "Công ty Ẩn danh")
            job["company_logo"] = comp_info.get("logo_url")
        else:
            job["company_name"] = job.get("company_name", "Công ty Ẩn danh")

        job["id"] = str(job.pop("_id", ""))
        for field in ("created_at", "updated_at", "deadline"):
            if isinstance(job.get(field), datetime):
                job[field] = job[field].isoformat()
        result.append(job)

    response_payload = {
        "items": result,
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": math.ceil(total / page_size) if total else 0,
    }

    if redis:
        try:
            await redis.set(cache_key, json.dumps(response_payload, default=str), ex=60)
        except Exception:
            pass

    return response_payload

async def live_job_counts(job: dict) -> None:
    """Applications and saves counted from their collections (P3 3.5): num_applications was never
    updated when someone applied, and the stored counters held seed values."""
    from app.repositories.user_interactions_repository import SavedJobRepository
    job["num_applications"] = await ApplicationRepository.count_documents({"job_id": job["id"]})
    job["save_count"] = await SavedJobRepository.count_documents({"job_id": job["id"]})


@router.get("/public/{job_id}", response_model=JobResponse)
async def get_public_job_detail(job_id: str, request: Request,
                                current_user: Optional[CurrentUser] = Depends(get_current_user_optional),
                                track: bool = Query(True, description="false: không tính lượt xem (máy chủ web đọc để làm thẻ chia sẻ)")):
    try:
        obj_id = ObjectId(job_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Định dạng ID không hợp lệ")

    # Plain queries instead of $lookup/let: same result, and testable on mongomock.
    job = await JobRepository.find_one({"_id": obj_id})
    # A closed job stays readable for the people who applied to it or were invited: the link from
    # "Đơn ứng tuyển" used to lead to a 404.
    if job and job.get("status") != JobStatus.OPEN.value and not await _knows_job(job_id, current_user):
        job = None
    company = await CompanyRepository.find_one(
        {"_id": ObjectId(job["company_id"]), "status": CompanyStatus.VERIFIED.value}
    ) if job and ObjectId.is_valid(job.get("company_id") or "") else None
    if not job or not company:
        raise HTTPException(status_code=404, detail="Không tìm thấy việc làm hoặc chiến dịch đã đóng")

    from app.services.view_counter import should_count
    if track and job.get("status") == JobStatus.OPEN.value and should_count(request, "job", job["id"], job.get("company_id")):
        await JobRepository.update_custom({"_id": obj_id}, {"$inc": {"view_count": 1}})
        job["view_count"] = job.get("view_count", 0) + 1
    await live_job_counts(job)

    job["company_name"] = company.get("name") or "Công ty Ẩn danh"
    job["company_response"] = await response_time.company_response(job["company_id"])
    return job


async def _name_senders(waiting: list) -> None:
    """H5: the Owner sees who wrote the offer or the job that waits for approval."""
    ids = [ObjectId(r["requested_by_user_id"]) for r in waiting if ObjectId.is_valid(r.get("requested_by_user_id") or "")]
    names = {u["id"]: u.get("full_name") or u.get("email") for u in await UserRepository.find_many(
        {"_id": {"$in": ids}}, projection={"full_name": 1, "email": 1}, limit=0, include_deleted=True)} if ids else {}
    for request in waiting:
        request["requested_by"] = names.get(request.get("requested_by_user_id")) or "Nhân sự cũ"


async def _knows_job(job_id: str, user: Optional[CurrentUser]) -> bool:
    if not user or user.role != UserRole.APPLICANT:
        return False
    from app.repositories.user_interactions_repository import TalentPoolRepository
    return bool(await ApplicationRepository.find_one({"job_id": job_id, "applicant_user_id": user.id})
                or await TalentPoolRepository.find_one({"applicant_user_id": user.id, "invitations.job_id": job_id}))

@router.post("/{job_id}/rescore", dependencies=[Depends(require_hr)])
@limiter.limit("5/hour", key_func=company_key)
async def manual_rescore_job(
    request: Request,
    response: Response,
    job_id: str,
    background_tasks: BackgroundTasks,
    current_user: CurrentUser = Depends(require_hr),
    scope_filter: dict = Depends(get_scope_filter)
):
    await ensure_job_manager(job_id, current_user)
    job = await JobRepository.get_by_id(job_id, extra_query=scope_filter)
    if not job:
        raise HTTPException(status_code=404, detail="Không tìm thấy Job")
        
    mode = await enqueue_rescore(job_id, background_tasks)
    return {"status": "success", "message": "Đã đưa tác vụ chấm lại toàn bộ CV vào hàng đợi. Vui lòng đợi trong giây lát.",
            "rescore": mode}

class RescoreWebhookPayload(BaseModel):
    job_id: str

@router.post("/internal/webhook/rescore", dependencies=[Depends(require_qstash_signature)], include_in_schema=False)
async def webhook_rescore_job(payload: RescoreWebhookPayload):
    job_id = payload.job_id
    if not ObjectId.is_valid(job_id) or not await JobRepository.get_by_id(job_id):
        return {"status": "ignored", "message": "Job không còn tồn tại"}

    count = await rescore_job_applications(job_id)
    return {"status": "success", "message": f"Đã chấm lại {count} CV cho Job {job_id}"}
from pydantic import BaseModel
class AssignJobRequest(BaseModel):
    hr_user_ids: List[str]

@router.put("/{job_id}/assign")
async def assign_job(
    job_id: str,
    payload: AssignJobRequest,
    current_user: CurrentUser = Depends(require_hr)
):
    if current_user.role != UserRole.HR_OWNER.value:
        raise HTTPException(
            status_code=403,
            detail="Chỉ Owner mới có quyền phân công chiến dịch"
        )

    if not ObjectId.is_valid(job_id):
        raise HTTPException(
            status_code=400,
            detail="Định dạng Job ID không hợp lệ"
        )

    job = await JobRepository.get_by_id(job_id)

    if not job or job.get("company_id") != current_user.company_id:
        raise HTTPException(
            status_code=404,
            detail="Không tìm thấy chiến dịch"
        )

    # Every assignee must be an active HR account of this company (was not checked: any user
    # id, even from another company, could be written into assigned_hr_ids).
    hr_user_ids = list(dict.fromkeys(payload.hr_user_ids))
    if any(not ObjectId.is_valid(uid) for uid in hr_user_ids):
        raise HTTPException(status_code=400, detail="Mã nhân sự không hợp lệ")
    members = await UserRepository.find_many(
        {"_id": {"$in": [ObjectId(uid) for uid in hr_user_ids]}, "company_id": current_user.company_id,
         "role": {"$in": [UserRole.HR_OWNER.value, UserRole.HR_MEMBER.value]}, "is_active": {"$ne": False}},
        limit=0,
    )
    found = {str(m.get("id") or m.get("_id")) for m in members}
    unknown = [uid for uid in hr_user_ids if uid not in found]
    if unknown:
        raise HTTPException(status_code=400, detail=f"Nhân sự không thuộc công ty hoặc đã bị khóa: {', '.join(unknown)}")

    updated = await JobRepository.update(
        job_id,
        {
            "assigned_hr_ids": hr_user_ids,
            "updated_at": datetime.now(timezone.utc)
        }
    )

    if updated == 0:
        raise HTTPException(
            status_code=404,
            detail="Không thể cập nhật phân công chiến dịch"
        )

    added = [uid for uid in hr_user_ids if uid not in (job.get("assigned_hr_ids") or [])]
    await notify(added, "Bạn được giao một tin tuyển dụng", f"Bạn phụ trách tin '{job.get('title')}'.", f"/hr/jobs/{job_id}",
                 sender_id=current_user.id, sender="hr_user", entity={"type": "job", "id": job_id})
    return {
        "status": "success",
        "message": "Đã cập nhật phân công thành công"
    }