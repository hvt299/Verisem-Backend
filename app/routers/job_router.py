import csv
import io
from fastapi import APIRouter, Depends, HTTPException, Body, BackgroundTasks, Query
from typing import List, Literal, Optional, Dict, Any
from datetime import datetime, timezone
from bson import ObjectId

from app.core.security import ensure_job_manager, CurrentUser, require_hr, require_hr_or_admin, get_scope_filter, get_job_scope_filter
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
from app.services.audit_service import log_action
from app.services.analytics_service import AnalyticsService
from app.middleware.rate_limit import limiter, user_key, company_key
from app.core.html_sanitizer import sanitize_rich_html
from fastapi import Request, Response
from app.core.security import ensure_job_manager, require_qstash_signature
from pydantic import BaseModel

RICH_TEXT_JOB_FIELDS = ("description", "requirements", "benefits", "other_info")
# Changing only these does not use an edit of max_job_edits and does not re-score (P3 3.5).
LABEL_ONLY_FIELDS = {"department_id", "is_hot"}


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


@router.post("/")
@limiter.limit("30/minute", key_func=user_key)
async def create_job(request: Request, response: Response, job: JobCreateEnterprise, current_user: CurrentUser = Depends(require_hr)):
    features = await get_company_plan_features(current_user.company_id)
    max_active = features.get("max_active_jobs", 3)
    
    active_jobs = await JobRepository.count_documents({
        "company_id": current_user.company_id, 
        "status": JobStatus.OPEN.value
    })
    
    if active_jobs >= max_active:
        raise HTTPException(
            status_code=403, 
            detail=f"Công ty đã đạt giới hạn mở tối đa {max_active} chiến dịch cùng lúc. Vui lòng nâng cấp gói cước."
        )
    
    job_dict = job.model_dump()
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
    
    job_id = await JobRepository.create(job_dict)
    return {"message": "Tạo chiến dịch thành công", "job_id": job_id}

@router.get("/quota/active")
async def get_active_job_quota(current_user: CurrentUser = Depends(require_hr)):
    """Open jobs of the whole company against the plan limit (what POST /jobs checks). The job list
    of an HR Member holds only their assigned jobs, so the web app cannot count from it."""
    features = await get_company_plan_features(current_user.company_id)
    active = await JobRepository.count_documents({"company_id": current_user.company_id, "status": JobStatus.OPEN.value})
    return {"active_jobs": active, "max_active_jobs": features.get("max_active_jobs", 3)}


@router.get("/", response_model=List[HRJobResponse], dependencies=[Depends(require_hr_or_admin)])
async def get_my_jobs(scope_filter: dict = Depends(get_job_scope_filter)):
    # Plain queries instead of $lookup/let: same result, and testable on mongomock.
    jobs = await JobRepository.find_many(dict(scope_filter), sort=[("created_at", -1)], limit=100)
    company_ids = {j.get("company_id") for j in jobs if ObjectId.is_valid(j.get("company_id") or "")}
    companies = await CompanyRepository.find_many(
        {"_id": {"$in": [ObjectId(c) for c in company_ids]}}, projection={"name": 1}, limit=0, include_deleted=True
    ) if company_ids else []
    names = {c["id"]: c.get("name") for c in companies}
    for job in jobs:
        job["company_name"] = names.get(job.get("company_id")) or "Công ty Ẩn danh"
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
    current_user: CurrentUser = Depends(require_hr),
    scope_filter: dict = Depends(get_scope_filter)
):
    await ensure_job_manager(job_id, current_user)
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
    max_edits = features.get("max_job_edits", 5)
    current_edits = existing_job.get("edit_count", 0)

    update_data = job_update.model_dump()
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
        return {"status": "success", "message": "Không có thay đổi nào để lưu.", "rescore": "unchanged"}
    if changed <= LABEL_ONLY_FIELDS:
        await JobRepository.update(job_id, {**{k: update_data[k] for k in changed},
                                            "updated_at": datetime.now(timezone.utc)}, extra_query=scope_filter)
        return {"status": "success", "message": "Đã cập nhật chiến dịch (không tính lượt sửa).", "rescore": "unchanged"}

    if current_edits >= max_edits:
        raise HTTPException(status_code=403, detail=f"Chiến dịch đã đạt giới hạn chỉnh sửa ({max_edits} lần). Nhằm tối ưu hệ thống AI, vui lòng tạo chiến dịch mới nếu thay đổi quá nhiều.")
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

    return {"status": "success", "message": message, "rescore": mode}

@router.delete("/{job_id}", dependencies=[Depends(require_hr)])
async def delete_job(job_id: str, current_user: CurrentUser = Depends(require_hr), scope_filter: dict = Depends(get_scope_filter)):
    await ensure_job_manager(job_id, current_user)
    deleted_count = await JobRepository.delete(job_id, extra_query=scope_filter)
    if deleted_count == 0:
        raise HTTPException(status_code=404, detail="Không tìm thấy Job hoặc bạn không có quyền xóa")
        
    await ApplicationRepository.delete_many({"job_id": job_id})
    return {"status": "success", "message": "Đã xóa chiến dịch. CV ứng viên vẫn được bảo lưu trong Kho hồ sơ."}

@router.get("/{job_id}/ranking", dependencies=[Depends(require_hr_or_admin)])
async def get_job_ranking(job_id: str, scope_filter: dict = Depends(get_scope_filter),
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
        {"$sort": {"ai_score.total_score": -1}},
        {"$limit": 200}
    ]
    
    applications = await ApplicationRepository.aggregate_applications(pipeline)
    
    leaderboard = []
    for app in applications:
        app["id"] = app.get("id") or str(app.pop("_id", ""))
        
        cv_snap = app.get("cv_snapshot", {})
        app["candidate_info"] = cv_snap.get("candidate_info", {})
        app["filename"] = cv_snap.get("filename", "CV Không xác định")
        app["extracted_skills"] = cv_snap.get("extracted_skills", [])
        app["file_url"] = cv_snap.get("file_url", "")
        
        leaderboard.append(app)
        
    job["id"] = job.get("id") or str(job.pop("_id", ""))
    
    return {
        "job_info": job,
        "company_info": company_info,
        "total_candidates": len(leaderboard),
        "leaderboard": leaderboard
    }

EXPORT_COLUMNS = ["Hạng", "Họ tên", "Email", "Số điện thoại", "File CV", "Trạng thái", "Nguồn",
                  "Tổng điểm", "Xếp loại", "Kỹ năng", "Kinh nghiệm", "Học vấn", "Ngữ nghĩa", "Điểm phạt",
                  "Cảnh báo gian lận", "Ngày nộp"]


def _csv_safe(value):
    # A cell starting with = + - @ is run as a formula by Excel (CSV injection).
    text = "" if value is None else str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@") else text


@router.get("/{job_id}/export", dependencies=[Depends(require_tier("can_export_analytics"))])
async def export_job_analytics(
    job_id: str, 
    format: str = Query("csv", description="Định dạng: csv (mở được bằng Excel)"),
    current_user: CurrentUser = Depends(require_hr_or_admin),
    scope_filter: dict = Depends(get_scope_filter)
):
    # COR-15: this used to return a fake download URL. It now streams the ranking as CSV.
    if format.lower() not in ("csv", "excel"):
        raise HTTPException(status_code=400, detail="Chỉ hỗ trợ xuất CSV (mở được bằng Excel).")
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
        {"$sort": {"ai_score.total_score": -1}},
    ])

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(EXPORT_COLUMNS)
    for rank, app in enumerate(applications, start=1):
        snap = app.get("cv_snapshot") or {}
        info = snap.get("candidate_info") or {}
        score = app.get("ai_score") or {}
        br = score.get("score_breakdown") or {}
        fraud = info.get("fraud_analysis") or {}
        applied = app.get("applied_at")
        writer.writerow([_csv_safe(v) for v in [
            rank, info.get("full_name"), info.get("email"), info.get("phone"), snap.get("filename"),
            app.get("status"), app.get("source"),
            score.get("total_score"), score.get("match_tier"),
            br.get("skills_score"), br.get("experience_score"), br.get("education_score"), br.get("nlp_score"),
            br.get("penalty_score"),
            "Có" if fraud.get("detected") else "",
            applied.strftime("%Y-%m-%d %H:%M") if isinstance(applied, datetime) else applied,
        ]])

    filename = f"verisem_job_{job_id}_ranking.csv"
    return Response(
        content="\ufeff" + buf.getvalue(),  # BOM so Excel reads UTF-8 (Vietnamese) correctly
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )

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
    sort: Literal["newest", "oldest", "salary_high", "salary_low"] = Query("newest"),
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
                  salary=salary, experience=experience, skills=skills, related_to=related_to, sort=sort)
    redis = db_instance.redis
    cache_key = "cache:jobs:public:list_v4:" + hashlib.sha1(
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
async def get_public_job_detail(job_id: str, request: Request):
    try:
        obj_id = ObjectId(job_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Định dạng ID không hợp lệ")

    # Plain queries instead of $lookup/let: same result, and testable on mongomock.
    job = await JobRepository.find_one({"_id": obj_id, "status": JobStatus.OPEN.value})
    company = await CompanyRepository.find_one(
        {"_id": ObjectId(job["company_id"]), "status": CompanyStatus.VERIFIED.value}
    ) if job and ObjectId.is_valid(job.get("company_id") or "") else None
    if not job or not company:
        raise HTTPException(status_code=404, detail="Không tìm thấy việc làm hoặc chiến dịch đã đóng")

    from app.services.view_counter import should_count
    if should_count(request, "job", job["id"], job.get("company_id")):
        await JobRepository.update_custom({"_id": obj_id}, {"$inc": {"view_count": 1}})
        job["view_count"] = job.get("view_count", 0) + 1
    await live_job_counts(job)

    job["company_name"] = company.get("name") or "Công ty Ẩn danh"
    return job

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

    return {
        "status": "success",
        "message": "Đã cập nhật phân công thành công"
    }