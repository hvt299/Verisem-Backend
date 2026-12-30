import asyncio
from fastapi.concurrency import run_in_threadpool
from fastapi import APIRouter, Depends, UploadFile, File, HTTPException, Request, Form, Response

from pydantic import BaseModel, Field
from bson import ObjectId
from datetime import datetime, timezone

from app.services.domain.subscription_service import SubscriptionService, OWNER_APPLICANT
from app.core.security import get_current_user, CurrentUser
from app.database.config import Collections
from app.repositories.applicant_profile_repository import ApplicantProfileRepository
from app.schemas.common_schema import UserRole, JobStatus, ApplicationStatus, ApplicationSource, NotificationReadStatus, NotificationType, NotificationActorType, NotificationActionType, AuditAction
from app.schemas.user_interaction_schema import MatchingPreferencesCreate, MatchingPreferencesUpdate
from app.repositories.job_repository import JobRepository
from app.repositories.application_repository import ApplicationRepository
from app.repositories.cv_repository import CVRepository
from app.repositories.notification_repository import NotificationRepository
from app.repositories.user_interactions_repository import SavedCompanyRepository, MatchingPreferencesRepository, SavedJobRepository
from app.repositories.company_repository import CompanyRepository
from app.repositories.subscription_plan_repository import SubscriptionPlanRepository
from app.repositories.audit_repository import AuditRepository

from app.services.audit_service import log_action
from app.services.analytics_service import AnalyticsService
from app.services.nlp_engine import extract_text, analyze_cv_text, score_cv, remove_flagged_text
from app.services.vector_engine import compress_cv_data, get_cv_embeddings, get_top_contributing_sentences
from app.services.document_forensics import detect_hidden_text
from app.services.ai_scoring_service import build_scoring_input, AIScoringService
from app.middleware.rate_limit import limiter, user_key
from app.middleware.subscription import get_action_cost
from app.services import ai_mentor_service
from app.services.storage_service import upload_file_to_cloudinary, delete_file_from_cloudinary, is_safe_url, fetch_document_from_url, DocumentFetchError
from typing import Optional

router = APIRouter(prefix="/api/v1/apply", tags=["Applicant"])
MAX_FILE_SIZE = 5 * 1024 * 1024

async def require_applicant(current_user: CurrentUser = Depends(get_current_user)):
    if current_user.role != UserRole.APPLICANT:
        raise HTTPException(
            status_code=403, 
            detail="Chỉ ứng viên (Applicant) mới có thể thực hiện thao tác này"
        )
    return current_user

def _prepare_cv_for_scoring(cv_doc: dict, job: dict) -> dict:
    return build_scoring_input(cv_doc, job.get("jd_search_text", ""))

@router.get("/jobs/recommended")
async def recommended_jobs(current_applicant: CurrentUser = Depends(require_applicant)):
    """Open jobs ranked by the skills of the applicant's CVs (P3 3.5): the dashboard used to show
    the newest jobs of the platform under "based on your skills"."""
    from app.services.job_recommendation_service import recommend
    return await recommend(current_applicant.id)


@router.get("/jobs")
async def list_open_jobs():
    pipeline = [
        {"$match": {"status": JobStatus.OPEN.value}},
        {"$sort": {"created_at": -1}},
        {"$limit": 100},
        {
            "$lookup": {
                "from": Collections.COMPANIES,
                "let": {"comp_id": {"$toObjectId": "$company_id"}},
                "pipeline": [
                    {"$match": {"$expr": {"$eq": ["$_id", "$$comp_id"]}}},
                    {"$project": {"name": 1}}
                ],
                "as": "company_info"
            }
        },
        {
            "$unwind": {
                "path": "$company_info",
                "preserveNullAndEmptyArrays": True
            }
        }
    ]
    
    jobs = await JobRepository.aggregate_jobs(pipeline)
    
    result = []
    for job in jobs:
        company_name = job.get("company_info", {}).get("name", "Công ty Ẩn danh")
        
        result.append({
            "id": job.get("id") or str(job.pop("_id", "")),
            "title": job.get("title"),
            "company_id": job.get("company_id"),
            "company_name": company_name,

            "status": job.get("status"),
            "is_hot": job.get("is_hot", False),
            "industry": job.get("industry"),

            "job_level": job.get("job_level"),
            "employment_type": job.get("employment_type"),
            "work_mode": job.get("work_mode"),

            "headcount": job.get("headcount"),
            "min_yoe": job.get("min_yoe"),

            "location": job.get("location"),
            "salary": job.get("salary"),
            "deadline": job.get("deadline"),
            "education": job.get("education"),

            "description": job.get("description"),
            "requirements": job.get("requirements"),
            "benefits": job.get("benefits"),

            "required_skills": [
                s.get("name") for s in job.get("required_skills", [])
            ],

            "created_at": job.get("created_at"),
        })
    return result

@router.get("/my-applications")
async def my_applications(current_applicant: CurrentUser = Depends(require_applicant)):
    """The applicant's applications with job title, company name and interview rounds.

    Plain queries instead of $lookup (P3 group 3): the rounds now live in the `interviews`
    collection. HR-only data (score, notes, rejection reason, who changed what) is left out."""
    apps = await ApplicationRepository.find_many(
        {"applicant_user_id": current_applicant.id},
        projection={"ai_score": 0, "note": 0, "notes": 0, "rejection_reason": 0, "interview_schedules": 0},
        sort=[("applied_at", -1)], limit=100,
    )
    job_ids = [ObjectId(a["job_id"]) for a in apps if ObjectId.is_valid(a.get("job_id") or "")]
    company_ids = [ObjectId(a["company_id"]) for a in apps if ObjectId.is_valid(a.get("company_id") or "")]
    jobs = {j["id"]: j.get("title") for j in await JobRepository.find_many(
        {"_id": {"$in": job_ids}}, projection={"title": 1}, limit=0, include_deleted=True)} if job_ids else {}
    companies = {c["id"]: c.get("name") for c in await CompanyRepository.find_many(
        {"_id": {"$in": company_ids}}, projection={"name": 1}, limit=0, include_deleted=True)} if company_ids else {}

    from app.repositories.interview_repository import InterviewRepository
    rounds = await InterviewRepository.find_many(
        {"application_id": {"$in": [a["id"] for a in apps]}},
        projection={"application_id": 1, "round_name": 1, "scheduled_time": 1, "duration_minutes": 1,
                    "location": 1, "meeting_url": 1, "message": 1, "status": 1},
        sort=[("scheduled_time", 1)], limit=0,
    ) if apps else []
    rounds_by: dict = {}
    for r in rounds:
        rounds_by.setdefault(r.pop("application_id"), []).append(r)

    for a in apps:
        a["job_title"] = jobs.get(a.get("job_id")) or "Chiến dịch đã xóa"
        a["company_name"] = companies.get(a.get("company_id")) or "Công ty Ẩn danh"
        a["interviews"] = rounds_by.get(a["id"], [])
        a["status_history"] = [{k: v for k, v in h.items() if k in ("from_status", "to_status", "changed_at")}
                               for h in a.get("status_history") or []]
    return apps

@router.get("/notifications")
async def get_notifications(current_user: CurrentUser = Depends(get_current_user)):
    notifications = await NotificationRepository.find_all({"recipient_user_id": current_user.id}, limit=100)
    return notifications

@router.patch("/notifications/{notification_id}/read")
async def mark_notification_read(
    notification_id: str,
    current_user: CurrentUser = Depends(get_current_user)
):
    try:
        modified_count = await NotificationRepository.update(
            notif_id=notification_id, 
            recipient_user_id=current_user.id, 
            update_data={"status": NotificationReadStatus.READ.value, "read_at": datetime.now(timezone.utc)}
        )
        if modified_count == 0:
            raise HTTPException(status_code=404, detail="Không tìm thấy thông báo")
            
        return {"status": "success", "message": "Đã đánh dấu thông báo là đã đọc"}
    except Exception:
        raise HTTPException(status_code=400, detail="ID thông báo không hợp lệ")

@router.patch("/notifications/read-all")
async def mark_all_notifications_read(current_user: CurrentUser = Depends(get_current_user)):
    modified_count = await NotificationRepository.update_many(
        {"recipient_user_id": current_user.id, "status": NotificationReadStatus.UNREAD.value},
        {"status": NotificationReadStatus.READ.value, "read_at": datetime.now(timezone.utc)}
    )
    
    return {
        "status": "success", 
        "message": f"Đã đánh dấu {modified_count} thông báo là đã đọc"
    }

@router.delete("/notifications/{notification_id}")
async def delete_notification(
    notification_id: str,
    current_user: CurrentUser = Depends(get_current_user)
):
    try:
        deleted_count = await NotificationRepository.delete(notif_id=notification_id, recipient_user_id=current_user.id)
        if deleted_count == 0:
            raise HTTPException(status_code=404, detail="Không tìm thấy thông báo")
            
        return {"status": "success", "message": "Đã xóa thông báo"}
    except Exception:
        raise HTTPException(status_code=400, detail="ID thông báo không hợp lệ")

class ApplyJobRequest(BaseModel):
    cv_document_id: Optional[str] = Field(default=None, description="Để trống nếu muốn dùng CV Mặc định (1-Click Apply)")
    cover_letter_id: Optional[str] = Field(default=None, description="ID của Thư giới thiệu (Optional)")

class SelfScoreRequest(BaseModel):
    cv_document_id: str
    job_id: str

class AddCVUrlRequest(BaseModel):
    url: str
    display_name: str = Field(default="CV Của Tôi (Từ URL)")

class AddCoverLetterUrlRequest(BaseModel):
    url: str
    display_name: str = Field(default="Thư giới thiệu (Từ URL)")

async def get_applicant_plan_features(user_id: str) -> dict:
    return await SubscriptionService.get_features(OWNER_APPLICANT, user_id)

def _library_cv_doc(display_name, is_primary, filename, file_url, raw_text, cv_data, fraud_result, cv_vector, applicant):
    """CV library document built from an analysed file (upload or URL)."""
    return {
        "display_name": display_name,
        "is_primary": is_primary,
        "filename": filename,
        "file_url": file_url,
        "raw_text": raw_text,
        "cv_vector_ref": cv_vector,
        "candidate_info": {
            "full_name": cv_data.get("candidate_name"),
            "email": cv_data.get("email") or applicant.email,
            "phone": cv_data.get("phone"),
            "github": cv_data.get("github"),
            "linkedin": cv_data.get("linkedin"),
            "portfolio": cv_data.get("portfolio", []),
            "education_level": cv_data.get("education_level", "Không đề cập"),
            "years_of_experience": cv_data.get("years_of_experience", 0),
            "skill_experience": cv_data.get("skill_experience", {}),
            "languages": cv_data.get("languages", []),
            "certifications": cv_data.get("certifications", []),
            "job_hops": cv_data.get("job_hops", 1),
            "gap_months": cv_data.get("gap_months", 0),
            "fraud_analysis": fraud_result
        },
        "extracted_skills": cv_data.get("skills", []),
        "owner_user_id": applicant.id,
        "created_at": datetime.now(timezone.utc)
    }

@router.post("/library/upload")
@limiter.limit("10/minute", key_func=user_key)
async def upload_cv_to_library(
    request: Request,
    response: Response,
    file: UploadFile = File(...),
    display_name: str = Form("CV Của Tôi"),
    current_applicant: CurrentUser = Depends(require_applicant)
):
    features = await get_applicant_plan_features(current_applicant.id)
    max_uploads = features.get("max_cv_uploads", 3)
    
    current_cv_count = await CVRepository.count_documents({"owner_user_id": current_applicant.id})
    if current_cv_count >= max_uploads:
        raise HTTPException(
            status_code=403, 
            detail=f"Thư viện của bạn đã đạt giới hạn {max_uploads} CV. Vui lòng xóa bớt hoặc nâng cấp gói cước."
        )
    
    content = await file.read()
    
    if len(content) > MAX_FILE_SIZE:
        raise HTTPException(status_code=400, detail="Dung lượng file vượt quá 5MB.")
        
    raw_text = await extract_text(file, content)
    if not raw_text.strip():
        raise HTTPException(status_code=400, detail="Không thể đọc nội dung file")

    fraud_result = None
    if file.filename.lower().endswith((".pdf", ".docx")):
        fraud_result = await asyncio.to_thread(detect_hidden_text, content, file.filename)  # CPU-bound (renders pages)
        
    # What forensics flagged (hidden text, prompt injection) adds no skill and is not embedded.
    analysis_text = remove_flagged_text(raw_text, fraud_result)
    cv_data = await analyze_cv_text(analysis_text)
    compressed_text = compress_cv_data(analysis_text, cv_data, cv_data.get("skills", []))
    cv_vector = await get_cv_embeddings(compressed_text)

    # BUG-39: re-check the quota (another upload may have finished meanwhile) BEFORE the file
    # goes to Cloudinary; the file used to be uploaded first and left orphaned on a 403.
    existing_cvs = await CVRepository.count_documents({"owner_user_id": current_applicant.id})
    if existing_cvs >= max_uploads:
        raise HTTPException(
            status_code=403, 
            detail=f"Thư viện của bạn đã đạt giới hạn {max_uploads} CV. Vui lòng xóa bớt hoặc nâng cấp gói cước."
        )

    file_url = await upload_file_to_cloudinary(content, file.filename, private=True)  # SEC-06
    cv_doc = _library_cv_doc(display_name, existing_cvs == 0, file.filename, file_url, raw_text,
                             cv_data, fraud_result, cv_vector, current_applicant)
    try:
        cv_id = await CVRepository.create(cv_doc)
    except Exception:
        await delete_file_from_cloudinary(file_url)  # do not leave the file behind
        raise
    return {
        "status": "success",
        "cv_document_id": str(cv_id),
        "file_url": file_url,
        "filename": file.filename
    }

@router.post("/library/url")
@limiter.limit("10/minute", key_func=user_key)
async def add_cv_via_url(
    request: Request,
    response: Response,
    payload: AddCVUrlRequest,
    current_applicant: CurrentUser = Depends(require_applicant)
):
    if not is_safe_url(payload.url):
        raise HTTPException(status_code=400, detail="URL không hợp lệ hoặc không an toàn.")

    features = await get_applicant_plan_features(current_applicant.id)
    max_uploads = features.get("max_cv_uploads", 3)
    
    existing_cvs = await CVRepository.count_documents({"owner_user_id": current_applicant.id})
    if existing_cvs >= max_uploads:
        raise HTTPException(
            status_code=403, 
            detail=f"Thư viện của bạn đã đạt giới hạn {max_uploads} CV."
        )

    # The URL is downloaded and analysed like an upload; before, the CV was stored with
    # no text, skills or vector, so every score against it was close to 0.
    try:
        content, filename = await fetch_document_from_url(payload.url, MAX_FILE_SIZE)
    except DocumentFetchError as e:
        raise HTTPException(status_code=400, detail=str(e))

    raw_text, cv_data, fraud_result, cv_vector = await AIScoringService.process_uploaded_cv(filename, content, filename)
    if not raw_text.strip():
        raise HTTPException(status_code=400, detail="Không thể đọc nội dung file")

    existing_cvs = await CVRepository.count_documents({"owner_user_id": current_applicant.id})
    if existing_cvs >= max_uploads:
        raise HTTPException(status_code=403, detail=f"Thư viện của bạn đã đạt giới hạn {max_uploads} CV.")

    cv_doc = _library_cv_doc(payload.display_name, existing_cvs == 0, filename, payload.url, raw_text,
                             cv_data, fraud_result, cv_vector, current_applicant)
    cv_id = await CVRepository.create(cv_doc)
    return {
        "status": "success",
        "cv_document_id": str(cv_id),
        "file_url": payload.url,
        "filename": filename,
        "message": "Đã thêm và phân tích CV từ URL"
    }

async def new_application_recipients(job: dict) -> list:
    """HR users told about a new application: the company's Owner(s) and the HR assigned to the job
    (P3 group 3). It used to be only the job's creator, who may no longer be assigned to it."""
    from app.repositories.user_repository import UserRepository
    owners = await UserRepository.find_many(
        {"company_id": job.get("company_id"), "role": UserRole.HR_OWNER.value, "is_active": {"$ne": False}},
        projection={"_id": 1}, limit=0,
    ) if job.get("company_id") else []
    ids = [o["id"] for o in owners] + list(job.get("assigned_hr_ids") or [])
    return list(dict.fromkeys(i for i in ids if i))


@router.post("/jobs/{job_id}")
@limiter.limit("10/minute", key_func=user_key)
async def apply_to_job(
    request: Request,
    response: Response,
    job_id: str,
    payload: ApplyJobRequest,
    current_applicant: CurrentUser = Depends(require_applicant)
):
    features = await get_applicant_plan_features(current_applicant.id)
    max_applies = features.get("max_job_applies_per_day", 10)

    now = datetime.now(timezone.utc)
    start_of_day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    
    apps_today = await ApplicationRepository.count_documents({
        "applicant_user_id": current_applicant.id,
        "applied_at": {"$gte": start_of_day}
    })
    if apps_today >= max_applies:
        raise HTTPException(
            status_code=403, 
            detail=f"Bạn đã đạt giới hạn ứng tuyển {max_applies} công việc/ngày. Vui lòng quay lại vào ngày mai."
        )
    
    job = await JobRepository.find_one({"_id": ObjectId(job_id), "status": JobStatus.OPEN.value})
    if not job:
        raise HTTPException(status_code=404, detail="Không tìm thấy vị trí tuyển dụng hoặc đã đóng")
        
    deadline = job.get("deadline")
    if deadline:
        now_utc = datetime.now(timezone.utc)
        deadline_dt = datetime.fromisoformat(deadline.replace("Z", "+00:00")) if isinstance(deadline, str) else deadline
        if deadline_dt.tzinfo is None:
            deadline_dt = deadline_dt.replace(tzinfo=timezone.utc)
            
        if now_utc > deadline_dt:
            raise HTTPException(
                status_code=400, 
                detail=f"Chiến dịch đã hết hạn vào {deadline_dt.strftime('%d/%m/%Y %H:%M')}. Bạn không thể ứng tuyển."
            )
        
    if await ApplicationRepository.find_one({"applicant_user_id": current_applicant.id, "job_id": job_id}):
        raise HTTPException(status_code=400, detail="Bạn đã nộp hồ sơ cho vị trí này rồi!")

    # Validate Cover Letter ID nếu có truyền lên
    if payload.cover_letter_id:
        from app.repositories.cover_letter_repository import CoverLetterRepository
        cl_doc = await CoverLetterRepository.find_one({"_id": ObjectId(payload.cover_letter_id), "owner_user_id": current_applicant.id})
        if not cl_doc:
            raise HTTPException(status_code=404, detail="Không tìm thấy Thư giới thiệu trong thư viện cá nhân.")

    if not payload.cv_document_id:
        cv_doc = await CVRepository.find_one({"owner_user_id": current_applicant.id, "is_primary": True})
        if not cv_doc:
            raise HTTPException(status_code=400, detail="Bạn chưa có CV mặc định. Vui lòng chọn 1 CV cụ thể hoặc tải lên thư viện.")
    else:
        cv_doc = await CVRepository.find_one({"_id": ObjectId(payload.cv_document_id), "owner_user_id": current_applicant.id})
        if not cv_doc:
            raise HTTPException(status_code=404, detail="Không tìm thấy CV trong thư viện cá nhân.")

    cv_data_for_scoring = _prepare_cv_for_scoring(cv_doc, job)
    scoring_result = await run_in_threadpool(score_cv, cv_data_for_scoring, job)

    cv_snapshot = {
        "cv_document_id": str(cv_doc.get("id")),
        "display_name": cv_doc.get("display_name", "CV Ứng tuyển"),
        "filename": cv_doc.get("filename"),
        "file_url": cv_doc.get("file_url", ""),
        "candidate_info": cv_doc.get("candidate_info", {}),
        "extracted_skills": cv_doc.get("extracted_skills", [])
    }

    app_record = {
        "job_id": job_id,
        "cv_id": str(cv_doc.get("id")),
        "cv_snapshot": cv_snapshot,
        "company_id": job.get("company_id"),
        "applicant_user_id": current_applicant.id,
        "source": ApplicationSource.APPLICANT_APPLY.value,
        "status": ApplicationStatus.NEW.value,
        "ai_score": scoring_result,
        "applied_at": datetime.now(timezone.utc),
        "cover_letter_id": payload.cover_letter_id
    }
    app_id = await ApplicationRepository.create(app_record)

    for hr_user_id in await new_application_recipients(job):
        await NotificationRepository.create({
            "recipient_user_id": hr_user_id,
            "recipient_type": NotificationActorType.HR_USER.value,
            "sender_id": current_applicant.id,
            "sender_type": NotificationActorType.APPLICANT.value,
            "action_type": NotificationActionType.NEW_CV_RECEIVED.value,
            "title": "Hồ sơ ứng tuyển mới",
            "message": f"Bạn có 1 hồ sơ mới cho vị trí '{job.get('title')}'",
            "type": NotificationType.INFO.value,
            "entity_ref": {"type": "application", "id": str(app_id)},
            "payload": {"job_id": job_id, "applicant_name": cv_snapshot.get("display_name")},
            "action_url": f"/hr/jobs/{job_id}",
            "status": NotificationReadStatus.UNREAD.value,
            "created_at": datetime.now(timezone.utc)
        })

    return {"status": "success", "message": "Nộp hồ sơ thành công bằng CV từ thư viện!"}

WITHDRAWABLE_STATUSES = {ApplicationStatus.NEW.value, ApplicationStatus.REVIEWING.value,
                         ApplicationStatus.INTERVIEW.value, ApplicationStatus.OFFERED.value}


@router.post("/applications/{application_id}/withdraw")
@limiter.limit("20/minute", key_func=user_key)
async def withdraw_application(
    request: Request,
    response: Response,
    application_id: str,
    current_applicant: CurrentUser = Depends(require_applicant)
):
    """The applicant withdraws an application (status `withdrawn` existed but nothing set it).
    The person stays in the company's talent pool with the label "Đã rút"."""
    app_doc = await ApplicationRepository.find_one(
        {"_id": ObjectId(application_id), "applicant_user_id": current_applicant.id}
    ) if ObjectId.is_valid(application_id) else None
    if not app_doc:
        raise HTTPException(status_code=404, detail="Không tìm thấy hồ sơ ứng tuyển")
    if app_doc.get("status") not in WITHDRAWABLE_STATUSES:
        raise HTTPException(status_code=409, detail="Hồ sơ này đã có kết quả hoặc đã rút, không thể rút nữa")

    now = datetime.now(timezone.utc)
    changed = await ApplicationRepository.update_custom(
        {"_id": ObjectId(application_id), "applicant_user_id": current_applicant.id,
         "status": {"$in": list(WITHDRAWABLE_STATUSES)}},
        {"$set": {"status": ApplicationStatus.WITHDRAWN.value, "updated_at": now, "withdrawn_at": now},
         "$push": {"status_history": {"from_status": app_doc.get("status"), "to_status": ApplicationStatus.WITHDRAWN.value,
                                      "changed_by_user_id": current_applicant.id, "changed_at": now}}},
    )
    if not changed:
        raise HTTPException(status_code=409, detail="Hồ sơ này đã có kết quả hoặc đã rút, không thể rút nữa")
    from app.services.application_workflow import cancel_open_rounds
    await cancel_open_rounds(application_id, "withdrawn")

    job = await JobRepository.get_by_id(app_doc.get("job_id"), include_deleted=True) or {}
    for hr_user_id in await new_application_recipients(job):
        await NotificationRepository.create({
            "recipient_user_id": hr_user_id,
            "recipient_type": NotificationActorType.HR_USER.value,
            "sender_id": current_applicant.id,
            "sender_type": NotificationActorType.APPLICANT.value,
            "action_type": NotificationActionType.APPLICATION_UPDATED.value,
            "title": "Ứng viên rút hồ sơ",
            "message": f"Ứng viên {(app_doc.get('cv_snapshot') or {}).get('display_name') or ''} đã rút hồ sơ khỏi vị trí '{job.get('title', '')}'",
            "type": NotificationType.WARNING.value,
            "entity_ref": {"type": "application", "id": application_id},
            "payload": {"job_id": app_doc.get("job_id")},
            "action_url": f"/hr/jobs/{app_doc.get('job_id')}",
            "status": NotificationReadStatus.UNREAD.value,
            "created_at": now,
        })
    return {"status": "success", "message": "Đã rút hồ sơ ứng tuyển"}


@router.get("/library")
async def get_my_cv_library(current_applicant: CurrentUser = Depends(require_applicant)):
    cvs = await CVRepository.find_all(
        {"owner_user_id": current_applicant.id}, 
        projection={"raw_text": 0, "cv_vector_ref": 0, "ai_mentor_reviews": 0, "ai_mentor_generating": 0},
        limit=10
    )
    for cv in cvs:
        cv["id"] = str(cv.pop("_id", ""))
    return cvs

@router.post("/self-score")
@limiter.limit("5/minute", key_func=user_key)
async def self_score_cv(
    request: Request,
    response: Response,
    payload: SelfScoreRequest,
    current_applicant: CurrentUser = Depends(require_applicant)
):    
    features = await get_applicant_plan_features(current_applicant.id)
    max_scores = features.get("max_self_scores_per_day", 3)
    
    now = datetime.now(timezone.utc)
    start_of_day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    
    scores_today = await AuditRepository.count_documents({
        "actor_id": current_applicant.id,
        "action": AuditAction.APPLICANT_SELF_SCORE.value,
        "created_at": {"$gte": start_of_day}
    })
    
    if scores_today >= max_scores:
        raise HTTPException(
            status_code=403, 
            detail=f"Bạn đã đạt giới hạn {max_scores} lần chấm điểm thử AI trong ngày. Vui lòng quay lại vào ngày mai hoặc nâng cấp gói cước."
        )

    job = await JobRepository.find_one({"_id": ObjectId(payload.job_id), "status": JobStatus.OPEN.value})
    if not job:
        raise HTTPException(status_code=404, detail="Không tìm thấy vị trí tuyển dụng hoặc đã đóng")
        
    if not payload.cv_document_id:
        cv_doc = await CVRepository.find_one({"owner_user_id": current_applicant.id, "is_primary": True})
        if not cv_doc:
            raise HTTPException(status_code=400, detail="Bạn chưa có CV mặc định. Vui lòng chọn 1 CV cụ thể hoặc tải lên thư viện.")
    else:
        cv_doc = await CVRepository.find_one({"_id": ObjectId(payload.cv_document_id), "owner_user_id": current_applicant.id})
        if not cv_doc:
            raise HTTPException(status_code=404, detail="Không tìm thấy CV trong thư viện cá nhân.")

    cv_data_for_scoring = _prepare_cv_for_scoring(cv_doc, job)
    scoring_result = await run_in_threadpool(score_cv, cv_data_for_scoring, job)

    await log_action(
        actor_id=current_applicant.id,
        actor_role=current_applicant.role,
        action=AuditAction.APPLICANT_SELF_SCORE.value,
        target_type="job",
        target_id=payload.job_id,
        note="Ứng viên dùng tính năng chấm điểm AI thử"
    )

    return {
        "status": "success", 
        "message": "Tính điểm dự kiến thành công",
        "ai_score": scoring_result,
        # Forensics findings live on the CV document, not in ai_score (COR-13)
        "fraud_analysis": (cv_doc.get("candidate_info") or {}).get("fraud_analysis") or {}
    }

class AIMentorRequest(BaseModel):
    job_id: str
    cv_document_id: str


@router.post("/ai-mentor")
@limiter.limit("5/minute", key_func=user_key)
async def ai_mentor_review(
    request: Request,
    response: Response,
    payload: AIMentorRequest,
    current_applicant: CurrentUser = Depends(require_applicant)
):
    """AI Mentor (COR-22): suggestions to rewrite sentences of the CV for one job.
    Needs the plan flag can_use_ai_cv_review and costs APPLICANT_AI_CV_REVIEW credits; a review
    already made for this CV and this version of the job is returned again for free."""
    features = await get_applicant_plan_features(current_applicant.id)
    if not features.get("can_use_ai_cv_review"):
        raise HTTPException(status_code=403, detail="Gói cước hiện tại chưa mở khóa AI Mentor. Vui lòng nâng cấp gói.")
    if not ObjectId.is_valid(payload.job_id) or not ObjectId.is_valid(payload.cv_document_id):
        raise HTTPException(status_code=400, detail="Mã Job hoặc CV không hợp lệ")

    job = await JobRepository.find_one({"_id": ObjectId(payload.job_id)})
    if not job:
        raise HTTPException(status_code=404, detail="Không tìm thấy vị trí tuyển dụng")
    cv_doc = await CVRepository.find_one({"_id": ObjectId(payload.cv_document_id), "owner_user_id": current_applicant.id})
    if not cv_doc:
        raise HTTPException(status_code=404, detail="Không tìm thấy CV trong thư viện cá nhân.")
    if not (cv_doc.get("raw_text") or "").strip():
        raise HTTPException(status_code=400, detail="CV chưa có nội dung văn bản để phân tích.")

    cached = ai_mentor_service.cached_review(cv_doc, payload.job_id, job)
    if cached:
        return {"status": "success", "cached": True, "credits_charged": 0, "data": cached}

    if not await ai_mentor_service.claim(payload.cv_document_id, payload.job_id):
        raise HTTPException(status_code=409, detail="AI Mentor đang phân tích CV này, vui lòng chờ giây lát.")

    cost, parts = 0, []
    try:
        cost = get_action_cost(ai_mentor_service.ACTION_TYPE)
        if cost > 0:
            parts = await SubscriptionService.consume_credits(
                OWNER_APPLICANT, current_applicant.id, current_applicant.id, cost, ai_mentor_service.ACTION_TYPE)
            if parts is None:
                raise HTTPException(status_code=402, detail=f"AI Mentor cần {cost} Credit AI. Số dư không đủ, vui lòng nạp thêm.")
        review = await ai_mentor_service.generate(cv_doc, job)
        if not review:
            raise HTTPException(status_code=502, detail="AI Mentor chưa đưa ra được gợi ý lúc này. Credit đã được hoàn lại, vui lòng thử lại sau.")
    except BaseException:
        await ai_mentor_service.release(payload.cv_document_id, payload.job_id)
        if parts:
            await SubscriptionService.refund_credits(OWNER_APPLICANT, current_applicant.id, current_applicant.id, parts,
                                                     reason=f"REFUND_{ai_mentor_service.ACTION_TYPE}")
        raise

    await ai_mentor_service.save(payload.cv_document_id, payload.job_id, review)
    return {"status": "success", "cached": False, "credits_charged": cost, "data": review}

@router.delete("/library/{cv_id}")
async def delete_cv_from_library(cv_id: str, current_applicant: CurrentUser = Depends(require_applicant)):
    cv_record = await CVRepository.find_one({"_id": ObjectId(cv_id), "owner_user_id": current_applicant.id})
    if not cv_record:
        raise HTTPException(status_code=404, detail="Không tìm thấy CV")
        
    # BUG-08: an application keeps a snapshot that points to this file and to this CV document
    # (rescore, interview questions). If the CV was sent to an employer, hide it from the
    # library (soft delete) and keep the file; otherwise delete the file and the document.
    used_by_applications = await ApplicationRepository.count_documents({
        "$or": [{"cv_id": cv_id}, {"cv_snapshot.cv_document_id": cv_id}]
    })
    if used_by_applications:
        await CVRepository.update(cv_id, {"deleted_at": datetime.now(timezone.utc), "is_primary": False},
                                  extra_query={"owner_user_id": current_applicant.id})
        return {"status": "success",
                "message": "Đã xóa CV khỏi thư viện. Bản đã nộp vẫn được giữ cho nhà tuyển dụng của các đơn ứng tuyển."}

    if cv_record.get("file_url"):
        await delete_file_from_cloudinary(cv_record["file_url"])
    await CVRepository.delete(cv_id, scope_filter={"owner_user_id": current_applicant.id})
    return {"status": "success", "message": "Đã xóa CV khỏi thư viện cá nhân"}

@router.get("/saved-companies")
async def get_saved_companies(current_applicant: CurrentUser = Depends(require_applicant)):
    records = await SavedCompanyRepository.get_by_applicant_id(current_applicant.id)
    return records

@router.post("/matching-preferences")
async def setup_matching_preferences(
    payload: MatchingPreferencesCreate,
    current_applicant: CurrentUser = Depends(require_applicant)
):
    await MatchingPreferencesRepository.delete_many({"applicant_user_id": current_applicant.id})
    
    record = payload.model_dump()
    record["applicant_user_id"] = current_applicant.id
    record["is_active"] = True
    record["created_at"] = datetime.now(timezone.utc)
    record["updated_at"] = datetime.now(timezone.utc)
    
    _id = await MatchingPreferencesRepository.create(record)
    return {"status": "success", "message": "Đã lưu tiêu chí AI Matching", "id": _id}

@router.patch("/matching-preferences")
async def update_matching_preferences(
    payload: MatchingPreferencesUpdate,
    current_applicant: CurrentUser = Depends(require_applicant)
):
    existing_record = await MatchingPreferencesRepository.get_by_applicant_id(current_applicant.id)
    if not existing_record:
        raise HTTPException(status_code=404, detail="Chưa có cấu hình AI Matching. Vui lòng thiết lập (POST) trước.")
    
    update_data = payload.model_dump(exclude_unset=True)
    if not update_data:
        return {"status": "success", "message": "Không có dữ liệu mới để cập nhật"}
        
    update_data["updated_at"] = datetime.now(timezone.utc)
    
    await MatchingPreferencesRepository.update(
        doc_id=str(existing_record.get("id")),
        update_data=update_data
    )
    
    return {"status": "success", "message": "Đã cập nhật tiêu chí AI Matching"}

@router.get("/matching-preferences")
async def get_matching_preferences(current_applicant: CurrentUser = Depends(require_applicant)):
    record = await MatchingPreferencesRepository.get_by_applicant_id(current_applicant.id)
    if not record:
        return {"status": "success", "data": None}
    return {"status": "success", "data": record}

@router.get("/notifications/unread-count")
async def get_unread_notifications_count(current_user: CurrentUser = Depends(get_current_user)):
    count = await NotificationRepository.get_unread_count(current_user.id)
    return {"status": "success", "data": {"unread_count": count}}

from app.repositories.cover_letter_repository import CoverLetterRepository

@router.post("/cover-letters/upload")
@limiter.limit("10/minute", key_func=user_key)
async def upload_cover_letter(
    request: Request,
    response: Response,
    file: UploadFile = File(...),
    display_name: str = Form("Thư giới thiệu của tôi"),
    current_applicant: CurrentUser = Depends(require_applicant)
):
    # Lấy giới hạn từ gói cước
    features = await get_applicant_plan_features(current_applicant.id)
    max_uploads = features.get("max_cover_letters_uploads", 3)
    
    current_cl_count = await CoverLetterRepository.count_documents({"owner_user_id": current_applicant.id})
    if current_cl_count >= max_uploads:
        raise HTTPException(
            status_code=403, 
            detail=f"Thư viện của bạn đã đạt giới hạn {max_uploads} Thư giới thiệu. Vui lòng xóa bớt hoặc nâng cấp gói cước."
        )

    content = await file.read()
    if len(content) > MAX_FILE_SIZE:
        raise HTTPException(status_code=400, detail="Dung lượng file vượt quá 5MB.")
        
    file_url = await upload_file_to_cloudinary(content, file.filename, private=True)  # SEC-06
    
    cl_doc = {
        "display_name": display_name,
        "filename": file.filename,
        "file_url": file_url,
        "owner_user_id": current_applicant.id,
        "created_at": datetime.now(timezone.utc)
    }
    
    cl_id = await CoverLetterRepository.create(cl_doc)
    return {
        "status": "success",
        "cover_letter_id": str(cl_id),
        "file_url": file_url,
        "filename": file.filename
    }

@router.post("/cover-letters/url")
@limiter.limit("10/minute", key_func=user_key)
async def add_cover_letter_via_url(
    request: Request,
    response: Response,
    payload: AddCoverLetterUrlRequest,
    current_applicant: CurrentUser = Depends(require_applicant)
):
    if not is_safe_url(payload.url):
        raise HTTPException(status_code=400, detail="URL không hợp lệ hoặc không an toàn.")

    features = await get_applicant_plan_features(current_applicant.id)
    max_uploads = features.get("max_cover_letters_uploads", 3)
    
    current_cl_count = await CoverLetterRepository.count_documents({"owner_user_id": current_applicant.id})
    if current_cl_count >= max_uploads:
        raise HTTPException(
            status_code=403, 
            detail=f"Thư viện của bạn đã đạt giới hạn {max_uploads} Thư giới thiệu."
        )

    cl_doc = {
        "display_name": payload.display_name,
        "filename": payload.url.split('/')[-1][:50] or "url_cover_letter",
        "file_url": payload.url,
        "owner_user_id": current_applicant.id,
        "created_at": datetime.now(timezone.utc)
    }
    
    cl_id = await CoverLetterRepository.create(cl_doc)
    return {
        "status": "success",
        "cover_letter_id": str(cl_id),
        "file_url": payload.url,
        "filename": cl_doc["filename"],
        "message": "Đã thêm Thư giới thiệu từ URL"
    }

@router.get("/cover-letters")
async def get_my_cover_letters(current_applicant: CurrentUser = Depends(require_applicant)):
    letters = await CoverLetterRepository.find_many(
        {"owner_user_id": current_applicant.id}, 
        limit=10
    )
    return letters

@router.delete("/cover-letters/{cl_id}")
async def delete_cover_letter(cl_id: str, current_applicant: CurrentUser = Depends(require_applicant)):
    cl_record = await CoverLetterRepository.find_one({"_id": ObjectId(cl_id), "owner_user_id": current_applicant.id})
    if not cl_record:
        raise HTTPException(status_code=404, detail="Không tìm thấy Thư giới thiệu")

    # Like a CV (BUG-08): a letter already sent to an employer stays with that application.
    owner = {"owner_user_id": current_applicant.id}
    if await ApplicationRepository.count_documents({"cover_letter_id": cl_id}):
        await CoverLetterRepository.delete(cl_id, extra_query=owner)  # soft delete, the file is kept
        return {"status": "success",
                "message": "Đã xóa Thư giới thiệu khỏi thư viện. Bản đã nộp vẫn được giữ cho nhà tuyển dụng của các đơn ứng tuyển."}

    if cl_record.get("file_url"):
        await delete_file_from_cloudinary(cl_record["file_url"])
    await CoverLetterRepository.delete(cl_id, extra_query=owner, hard_delete=True)
    return {"status": "success", "message": "Đã xóa Thư giới thiệu khỏi thư viện cá nhân"}

@router.get("/dashboard/metrics")
async def get_applicant_dashboard_metrics(current_applicant: CurrentUser = Depends(require_applicant)):
    metrics = await AnalyticsService.get_applicant_dashboard_metrics(current_applicant.id)
    return {
        "status": "success",
        "data": metrics
    }
@router.post("/saved-jobs/{job_id}")
async def save_job(job_id: str, current_applicant: CurrentUser = Depends(require_applicant)):
    if await SavedJobRepository.check_saved(current_applicant.id, job_id):
        return {"status": "success", "message": "Đã lưu từ trước"}
    await SavedJobRepository.create({"user_id": current_applicant.id, "job_id": job_id})
    from app.repositories.job_repository import JobRepository
    from bson import ObjectId
    await JobRepository.update_custom({"_id": ObjectId(job_id)}, {"$inc": {"save_count": 1}})
    return {"status": "success", "message": "Đã lưu chiến dịch"}

@router.delete("/saved-jobs/{job_id}")
async def unsave_job(job_id: str, current_applicant: CurrentUser = Depends(require_applicant)):
    record = await SavedJobRepository.find_one({"user_id": current_applicant.id, "job_id": job_id})
    if record:
        await SavedJobRepository.delete(str(record["id"]))
        from app.repositories.job_repository import JobRepository
        from bson import ObjectId
        await JobRepository.update_custom({"_id": ObjectId(job_id)}, {"$inc": {"save_count": -1}})
    return {"status": "success", "message": "Đã bỏ lưu chiến dịch"}

@router.get("/saved-jobs/list")
async def get_saved_jobs(current_applicant: CurrentUser = Depends(require_applicant)):
    saved = await SavedJobRepository.get_by_user_id(current_applicant.id)
    job_ids = [s["job_id"] for s in saved]
    from app.repositories.job_repository import JobRepository
    from app.database.config import Collections
    from bson import ObjectId
    
    if not job_ids:
        return {"status": "success", "data": []}
        
    pipeline = [
        {"$match": {"_id": {"$in": [ObjectId(jid) for jid in job_ids]}}},
        {
            "$lookup": {
                "from": Collections.COMPANIES,
                "let": {"c_id": {"$toObjectId": "$company_id"}},
                "pipeline": [
                    {"$match": {"$expr": {"$eq": ["$_id", "$$c_id"]}}},
                    {"$project": {"name": 1, "logo_url": 1}}
                ],
                "as": "company_info"
            }
        },
        {"$unwind": {"path": "$company_info", "preserveNullAndEmptyArrays": True}}
    ]
    jobs = await JobRepository.aggregate_jobs(pipeline)
    for j in jobs:
        j["id"] = j.get("id") or str(j.pop("_id", ""))
        j["company_name"] = j.get("company_info", {}).get("name", "Công ty Ẩn danh")
        j["company_logo"] = j.get("company_info", {}).get("logo_url")
        j.pop("company_info", None)
    return {"status": "success", "data": jobs}

# COR-17: there used to be two route sets for following a company (POST with a body and
# POST /{company_id}; two DELETE /{company_id}). FastAPI kept the first DELETE and the second
# POST, so following increased save_count and unfollowing decreased follower_count.
# One set remains, on follower_count (CompanyBase schema).
@router.post("/saved-companies/{company_id}")
async def save_company(company_id: str, current_applicant: CurrentUser = Depends(require_applicant)):
    if not ObjectId.is_valid(company_id) or not await CompanyRepository.find_one({"_id": ObjectId(company_id)}):
        raise HTTPException(status_code=404, detail="Không tìm thấy công ty")
    if await SavedCompanyRepository.check_saved(current_applicant.id, company_id):
        return {"status": "success", "message": "Đã theo dõi từ trước"}
    await SavedCompanyRepository.create({"applicant_user_id": current_applicant.id, "company_id": company_id,
                                         "created_at": datetime.now(timezone.utc)})
    await CompanyRepository.update_custom({"_id": ObjectId(company_id)}, {"$inc": {"follower_count": 1}})
    return {"status": "success", "message": "Đã theo dõi công ty"}

@router.delete("/saved-companies/{company_id}")
async def unsave_company(company_id: str, current_applicant: CurrentUser = Depends(require_applicant)):
    deleted = await SavedCompanyRepository.delete_many(
        {"applicant_user_id": current_applicant.id, "company_id": company_id}
    )
    if deleted and ObjectId.is_valid(company_id):
        await CompanyRepository.update_custom(
            {"_id": ObjectId(company_id), "follower_count": {"$gte": deleted}},
            {"$inc": {"follower_count": -deleted}},
        )
    return {"status": "success", "message": "Đã hủy theo dõi công ty"}

@router.get("/saved-companies/list")
async def get_saved_companies(current_applicant: CurrentUser = Depends(require_applicant)):
    saved = await SavedCompanyRepository.get_by_applicant_id(current_applicant.id)
    company_ids = [s["company_id"] for s in saved]
    if not company_ids:
        return {"status": "success", "data": []}
    from app.repositories.company_repository import CompanyRepository
    from bson import ObjectId
    companies = await CompanyRepository.find_many({"_id": {"$in": [ObjectId(cid) for cid in company_ids]}})
    return {"status": "success", "data": companies}
