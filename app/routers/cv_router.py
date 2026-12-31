import logging
from fastapi.concurrency import run_in_threadpool

from fastapi import APIRouter, Depends, UploadFile, File, Form, HTTPException, Body, Request, Response, BackgroundTasks
from bson import ObjectId
from datetime import datetime, timedelta, timezone
from pydantic import BaseModel, Field
from typing import Optional

from app.database.config import Collections
from app.schemas.application_schema import ApplicationUpdate, BulkStatusUpdate, MessageCreate, OfferDecision, OfferDetail, OnboardingUpdate
from app.schemas.common_schema import UserRole, ApplicationStatus, ApplicationSource, NotificationType, AuditAction, NotificationActorType, NotificationActionType
from app.schemas.user_interaction_schema import TalentPoolCreate
from app.repositories.job_repository import JobRepository
from app.repositories.company_repository import CompanyRepository
from app.repositories.application_repository import ApplicationRepository
from app.repositories.cv_repository import CVRepository
from app.repositories.user_interactions_repository import TalentPoolRepository
from app.repositories.applicant_profile_repository import ApplicantProfileRepository
from app.repositories.cover_letter_repository import CoverLetterRepository

from app.services.ai_scoring_service import AIScoringService
from app.services.audit_service import log_action
from app.services.vector_engine import compress_jd_data, get_embedding
from app.services.nlp_engine import GLOBAL_SYSTEM_SETTINGS
from app.core.security import ensure_job_manager, require_hr, require_hr_or_admin, get_scope_filter, get_application_scope_filter, get_cv_scope_filter, CurrentUser
from app.core.errors import INTERNAL_ERROR_DETAIL
from app.middleware.rate_limit import limiter, user_key
from app.middleware.subscription import get_action_cost, require_tier, require_credits, require_credits_unless, charge_company_credits, refund_company_credits, refund_charged_credits
from app.services.storage_service import upload_file_to_cloudinary, delete_file_from_cloudinary
from app.services.email_service import language_of, send_interview_email, send_notification_email, wants_email_id
from app.services.llm_service import generate_interview_questions
from app.services import application_messages, application_workflow, calendar_file, company_workspace, cv_files, cv_versions, data_rights, retention, talent_pool_service
from app.services.notify import job_hr_ids, notify

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/cv", tags=["CV Processing & Talent Pool"])

MAX_FILE_SIZE = 5 * 1024 * 1024

class MapCVRequest(BaseModel):
    job_id: str
    cover_letter_id: Optional[str] = Field(default=None, description="ID của Thư giới thiệu (nếu HR có đính kèm thêm)")

class MapBatchCVRequest(BaseModel):
    cv_ids: list[str]
    job_id: str

def get_notification_content(status: str, job_title: str):
    status_map = {
        ApplicationStatus.NEW.value: ("Hồ sơ đã được tiếp nhận", f"Hồ sơ của bạn cho vị trí '{job_title}' đã được tiếp nhận và đang chờ xem xét.", NotificationType.INFO.value),
        ApplicationStatus.REVIEWING.value: ("Hồ sơ đang được xem xét", f"Hồ sơ của bạn cho vị trí '{job_title}' đang được HR xem xét kỹ lưỡng.", NotificationType.INFO.value),
        ApplicationStatus.INTERVIEW.value: ("Mời phỏng vấn", f"Chúc mừng! Bạn đã được mời phỏng vấn cho vị trí '{job_title}'. HR sẽ liên hệ với bạn sớm.", NotificationType.SUCCESS.value),
        ApplicationStatus.OFFERED.value: ("Đề nghị nhận việc", f"Chúc mừng! Nhà tuyển dụng muốn mời bạn nhận việc ở vị trí '{job_title}'. Hãy xem chi tiết và trả lời trong mục Đơn ứng tuyển.", NotificationType.SUCCESS.value),
        ApplicationStatus.HIRED.value: ("Chúc mừng - Trúng tuyển!", f"Chúc mừng bạn đã trúng tuyển vị trí '{job_title}'! Chào mừng bạn đến với đội ngũ của chúng tôi.", NotificationType.SUCCESS.value),
        ApplicationStatus.REJECTED.value: ("Thông báo kết quả", f"Cảm ơn bạn đã quan tâm đến vị trí '{job_title}'. Rất tiếc lần này chúng tôi không thể tiếp tục với hồ sơ của bạn.", NotificationType.ERROR.value),
    }
    
    return status_map.get(status, ("Cập nhật trạng thái", f"Trạng thái hồ sơ của bạn cho vị trí '{job_title}' đã được cập nhật thành '{application_workflow.STATUS_LABELS.get(status, status)}'.", NotificationType.INFO.value))


# The same results in English, for the e-mail only: in-app notifications are still Vietnamese (L9).
RESULT_EMAIL_EN = {
    ApplicationStatus.OFFERED.value: "Congratulations! The employer would like to offer you the '{job}' position. "
                                     "Please see the details and answer in My applications.",
    ApplicationStatus.HIRED.value: "Congratulations! You have been hired for the '{job}' position. Welcome to the team.",
    ApplicationStatus.REJECTED.value: "Thank you for your interest in the '{job}' position. Unfortunately, "
                                      "we will not be moving forward with your application this time.",
}


async def monthly_parse_quota(current_user: CurrentUser = Depends(require_hr)) -> None:
    """P3 3.5: `max_cv_parses_per_month` was in every plan and the price table but never checked.
    Counts the CVs the company uploaded this calendar month (Vietnam time), deleted ones included
    so that deleting and uploading again does not reset it. Runs before any credit is charged."""
    from app.middleware.subscription import get_company_plan_features
    from app.services.application_workflow import VN_TZ
    limit = (await get_company_plan_features(current_user.company_id)).get("max_cv_parses_per_month", 20)
    month_start = datetime.now(VN_TZ).replace(day=1, hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    used = await CVRepository.count_documents(
        {"company_id": current_user.company_id, "uploaded_by_user_id": {"$ne": None},
         "created_at": {"$gte": month_start}}, include_deleted=True)
    if used >= limit:
        raise HTTPException(status_code=403, detail=f"Công ty đã dùng hết {limit} lượt tải CV của tháng này. "
                                                    "Vui lòng nâng cấp gói cước hoặc chờ sang tháng mới.")


@router.post("/upload")
@limiter.limit("30/minute", key_func=user_key)
async def upload_cv_to_pool(
    request: Request,
    response: Response,
    file: UploadFile = File(..., description="File CV định dạng PDF hoặc DOCX"),
    consent_confirmed: bool = Form(False, description="HR xác nhận ứng viên đã đồng ý cho công ty xử lý CV"),
    _quota: None = Depends(monthly_parse_quota),
    current_user: CurrentUser = Depends(require_credits(action_type="HR_PARSE_CV"))
):
    content = await file.read()
    
    if len(content) > MAX_FILE_SIZE:
        raise HTTPException(status_code=400, detail="Dung lượng file vượt quá 5MB giới hạn")
    
    try:
        raw_text, cv_data, fraud_result, cv_vector = await AIScoringService.process_uploaded_cv(file, content, file.filename)
    except Exception:
        logger.exception("CV parsing failed for %s", file.filename)  # SEC-11: details stay in the log
        raise HTTPException(status_code=400, detail="Hệ thống không thể xử lý file này. Hãy kiểm tra file PDF/DOCX có đọc được không.")
        
    if not raw_text.strip():
        raise HTTPException(status_code=400, detail="Không thể trích xuất văn bản.")

    candidate_email = cv_data.get("email")
    
    if candidate_email:
        existing_cv = await CVRepository.find_one({"company_id": current_user.company_id, "candidate_info.email": candidate_email})
    else:
        existing_cv = None
    if existing_cv:
        same_text = " ".join(raw_text.split()) == " ".join((existing_cv.get("raw_text") or "").split())
        scope = await get_cv_scope_filter(current_user)
        may_replace = not same_text and bool(await CVRepository.find_one({**scope, "_id": ObjectId(existing_cv["id"])}))
        if not may_replace:
            return {
                "message": "CV này giống bản đang có trong Kho hồ sơ" if same_text else "Ứng viên này đã có CV trong Kho hồ sơ của công ty",
                "cv_id": str(existing_cv.get("id")),
                "candidate_email": candidate_email,
                "is_existing": True
            }

    file_url = await upload_file_to_cloudinary(content, file.filename, private=True)  # SEC-06
    
    pool_record = {
        "filename": file.filename,
        "file_url": file_url,
        "raw_text": raw_text,
        "cv_vector_ref": cv_vector,
        "candidate_info": {
            "full_name": cv_data.get("candidate_name"),
            "email": cv_data.get("email"),
            "phone": cv_data.get("phone"),
            "github": cv_data.get("github"),
            "linkedin": cv_data.get("linkedin"),
            "portfolio": cv_data.get("portfolio", []),
            "skill_experience": cv_data.get("skill_experience", {}),
            "education_level": cv_data.get("education_level", "Không đề cập"),
            "years_of_experience": cv_data.get("years_of_experience", 0),
            "languages": cv_data.get("languages", []),
            "certifications": cv_data.get("certifications", []),
            "job_hops": cv_data.get("job_hops", 1),
            "gap_months": cv_data.get("gap_months", 0),
            "fraud_analysis": fraud_result
        },
        "extracted_skills": cv_data.get("skills", []),
        "uploaded_by_user_id": current_user.id,
        # The candidate is not here to consent: HR confirms they asked (Law 91/2025/QH15).
        "candidate_consent": {"confirmed": consent_confirmed, "by_user_id": current_user.id,
                              "at": datetime.now(timezone.utc)},
        "company_id": current_user.company_id,
        "created_at": datetime.now(timezone.utc)
    }

    if existing_cv:  # L7: ask "replace with the newer one?" instead of dropping the file
        return {
            "message": "Ứng viên này đã có CV trong Kho hồ sơ. Thay bằng bản mới?",
            "cv_id": existing_cv["id"], "candidate_email": candidate_email, "is_existing": True,
            "pending_cv_id": await cv_versions.save_pending(existing_cv, pool_record),
            "existing": {"full_name": (existing_cv.get("candidate_info") or {}).get("full_name"),
                         "filename": existing_cv.get("filename"), "created_at": existing_cv.get("created_at")},
        }

    cv_id = await CVRepository.create(pool_record)

    return {
        "message": "Tải CV lên Kho hồ sơ (Talent Pool) thành công",
        "cv_id": str(cv_id),
        "candidate_email": candidate_email,
        "is_existing": False
    }

@router.post("/{cv_id}/map")
@limiter.limit("30/minute", key_func=user_key)
async def map_cv_to_job(
    request: Request,
    response: Response,
    cv_id: str,
    payload: MapCVRequest,
    current_user: CurrentUser = Depends(require_hr),
    scope_filter: dict = Depends(get_scope_filter),
):
    # Credits are taken only after the job, the access and the CV are checked (like map-batch,
    # COR-12): the old require_credits dependency charged first and never refunded a 400/403/404.
    job_id = payload.job_id
    
    try:
        jd_data = await JobRepository.find_one({"_id": ObjectId(payload.job_id), **scope_filter})
    except:
        raise HTTPException(status_code=400, detail="Mã Job ID không hợp lệ")
        
    if not jd_data:
        raise HTTPException(status_code=404, detail="Không tìm thấy chiến dịch tuyển dụng")
    # An HR Member may only add candidates to jobs assigned to them (map-batch already checked this).
    await ensure_job_manager(job_id, current_user)

    deadline = jd_data.get("deadline")
    if deadline:
        now_utc = datetime.now(timezone.utc)
        if isinstance(deadline, str):
            deadline_dt = datetime.fromisoformat(deadline.replace("Z", "+00:00"))
        else:
            deadline_dt = deadline
        if deadline_dt.tzinfo is None:
            deadline_dt = deadline_dt.replace(tzinfo=timezone.utc)

        if now_utc > deadline_dt:
            raise HTTPException(
                status_code=400, 
                detail=f"Chiến dịch đã hết hạn vào {deadline_dt.strftime('%d/%m/%Y %H:%M')} (UTC)"
            )
        
    if payload.cover_letter_id:
        letter = await CoverLetterRepository.get_by_id(payload.cover_letter_id)
        if not letter or letter.get("company_id") != current_user.company_id:
            raise HTTPException(status_code=404, detail="Không tìm thấy Thư giới thiệu")

    # A company CV, or the CV of an applicant who applied to one of the jobs in scope (talent pool A)
    cv_record = await talent_pool_service.find_mappable_cv(
        cv_id, await get_cv_scope_filter(current_user), await get_application_scope_filter(current_user))
    if not cv_record:
        raise HTTPException(status_code=404, detail="Không tìm thấy CV trong Kho hồ sơ")

    existing_app = await ApplicationRepository.find_one({"job_id": payload.job_id, "$or": _same_person(cv_id, cv_record)})
    if existing_app:
        raise HTTPException(status_code=400, detail="Hồ sơ này đã được đưa vào chiến dịch này rồi!")

    action_type = "HR_MAP_CV_AI_SCORE"
    cost = get_action_cost(action_type)
    parts = await charge_company_credits(current_user, action_type, cost) if cost > 0 else None
    try:
        app_id, scoring_result = await _score_and_create_application(cv_id, cv_record, jd_data, job_id, current_user, payload.cover_letter_id)
    except BaseException:
        if parts:
            await refund_company_credits(current_user, parts, action_type)
        raise

    return {
        "message": "Ghép nối CV vào chiến dịch và chấm điểm thành công",
        "application_id": str(app_id),
        "ai_score": scoring_result
    }


def _same_person(cv_id: str, cv_record: dict) -> list:
    """An application of the same person: same CV, or (for an applicant's CV) the same applicant
    applied to the job with another CV."""
    same = [{"cv_snapshot.cv_document_id": {"$in": cv_versions.version_ids({**cv_record, "id": cv_id})}}]
    uid = cv_record.get("_pool_applicant_user_id")
    if uid:
        same += [{"applicant_user_id": uid}, {"sourced_from_applicant_user_id": uid}]
    return same


async def _score_and_create_application(cv_id, cv_record, jd_data, job_id, current_user, cover_letter_id):
    jd_search_text = jd_data.get("jd_search_text", "")
    scoring_result, top_sentences = await run_in_threadpool(AIScoringService.prepare_and_score_cv, cv_record, jd_data, jd_search_text)

    cv_snapshot = {
        "cv_document_id": cv_id,
        "display_name": cv_record.get("display_name", cv_record.get("filename")),
        "filename": cv_record.get("filename"),
        "file_url": cv_record.get("file_url", ""),
        "candidate_info": cv_record.get("candidate_info", {}),
        "extracted_skills": cv_record.get("extracted_skills", [])
    }

    application_record = {
        "job_id": job_id,
        "cv_snapshot": cv_snapshot,
        "company_id": current_user.company_id,
        "source": ApplicationSource.HR_SOURCED.value,
        "status": ApplicationStatus.NEW.value,
        "ai_score": scoring_result,
        "applied_at": datetime.now(timezone.utc),
        "cover_letter_id": cover_letter_id,
        # set when HR reuses the CV of someone who applied to another job (talent pool A)
        "sourced_from_applicant_user_id": cv_record.get("_pool_applicant_user_id"),
        **await retention.for_reused_cv(current_user.company_id, cv_record.get("_pool_applicant_user_id")),
    }
    app_id = await ApplicationRepository.create(application_record)
    return app_id, scoring_result

class NewVersionAnswer(BaseModel):
    pending_cv_id: str
    replace: bool


@router.post("/pool/new-version")
@limiter.limit("60/minute", key_func=user_key)
async def answer_new_version(request: Request, response: Response, payload: NewVersionAnswer,
                             current_user: CurrentUser = Depends(require_hr)):
    """HR's answer to "Thay bằng bản mới?" after uploading a CV of someone already in the pool."""
    cv_id = await cv_versions.answer(payload.pending_cv_id, payload.replace, await get_cv_scope_filter(current_user),
                                     current_user.id, current_user.company_id)
    return {"status": "success", "cv_id": cv_id,
            "message": "Đã thay bằng bản mới, bản cũ được giữ trong lịch sử" if payload.replace else "Đã giữ bản cũ"}


@router.post("/map-batch")
@limiter.limit("30/minute", key_func=user_key)
async def map_multiple_cvs_to_job(
    request: Request,
    response: Response,
    payload: MapBatchCVRequest,
    current_user: CurrentUser = Depends(require_hr),
    scope_filter: dict = Depends(get_scope_filter)
):
    job_id = payload.job_id
    cv_ids = list(dict.fromkeys(payload.cv_ids or []))  # the same CV twice must not be charged twice

    if not cv_ids:
         raise HTTPException(status_code=400, detail="Danh sách CV không được để trống")

    if len(cv_ids) > 50:
         raise HTTPException(status_code=400, detail="Chỉ được phép xử lý tối đa 50 CV trong một lần để đảm bảo hiệu suất.")
         
    unit_cost = GLOBAL_SYSTEM_SETTINGS.get("action_costs", {}).get("HR_MAP_BATCH_CV_AI_SCORE")
    if unit_cost is None:
        raise HTTPException(status_code=503, detail="Hệ thống chưa cấu hình giá cho tính năng chấm điểm hàng loạt.")
        
    # COR-12: validate the job (exists, in scope, assigned, not expired) BEFORE charging;
    # these errors used to be raised after the credits were taken, with no refund.
    if not ObjectId.is_valid(job_id):
        raise HTTPException(status_code=400, detail="Mã Job ID không hợp lệ")
    jd_data = await JobRepository.find_one({"_id": ObjectId(job_id), **scope_filter})
    if not jd_data:
        raise HTTPException(status_code=404, detail="Không tìm thấy chiến dịch tuyển dụng")
    await ensure_job_manager(job_id, current_user)

    deadline = jd_data.get("deadline")
    if deadline:
        now_utc = datetime.now(timezone.utc)
        deadline_dt = datetime.fromisoformat(deadline.replace("Z", "+00:00")) if isinstance(deadline, str) else deadline
        if deadline_dt.tzinfo is None:
            deadline_dt = deadline_dt.replace(tzinfo=timezone.utc)
            
        if now_utc > deadline_dt:
            raise HTTPException(
                status_code=400, 
                detail=f"Chiến dịch đã hết hạn vào {deadline_dt.strftime('%d/%m/%Y %H:%M')} (UTC)"
            )

    cost = len(cv_ids) * unit_cost
    credit_parts = await charge_company_credits(current_user, "HR_MAP_BATCH_CV_AI_SCORE", cost)

    progress = {"mapped": 0, "errors": []}
    try:
        await _map_batch(cv_ids, job_id, jd_data, current_user,
                         (await get_cv_scope_filter(current_user), await get_application_scope_filter(current_user)), progress)
    except BaseException:
        # Unexpected failure (e.g. cancelled request): refund every CV not mapped yet.
        if credit_parts:
            await refund_company_credits(current_user, credit_parts, "HR_MAP_BATCH_CV_AI_SCORE",
                                         amount=(len(cv_ids) - progress["mapped"]) * unit_cost)
        raise
    successful_maps, errors = progress["mapped"], progress["errors"]

    # Hoàn credit cho các CV không chấm được
    failed_count = len(cv_ids) - successful_maps
    if failed_count > 0 and credit_parts:
        await refund_company_credits(current_user, credit_parts, "HR_MAP_BATCH_CV_AI_SCORE", amount=failed_count * unit_cost)

    return {
        "message": f"Đã ghép nối thành công {successful_maps}/{len(cv_ids)} CV.",
        "successful_maps": successful_maps,
        "errors": errors
    }


async def _map_batch(cv_ids, job_id, jd_data, current_user, scopes, progress):
    """Score and attach each CV; progress["mapped"] / progress["errors"] are updated as it goes."""
    errors = progress["errors"]

    for cv_id in cv_ids:
        try:
            cv_record = await talent_pool_service.find_mappable_cv(cv_id, *scopes)
            if not cv_record:
                errors.append(f"Không tìm thấy CV ID: {cv_id}")
                continue

            existing_app = await ApplicationRepository.find_one({"job_id": job_id, "$or": _same_person(cv_id, cv_record)})
            if existing_app:
                errors.append(f"CV {cv_record.get('filename')} đã tồn tại trong chiến dịch này")
                continue

            jd_search_text = jd_data.get("jd_search_text", "")
            
            scoring_result, top_sentences = await run_in_threadpool(AIScoringService.prepare_and_score_cv, cv_record, jd_data, jd_search_text)

            cv_snapshot = {
                "cv_document_id": cv_id,
                "display_name": cv_record.get("display_name", cv_record.get("filename")),
                "filename": cv_record.get("filename"),
                "file_url": cv_record.get("file_url", ""),
                "candidate_info": cv_record.get("candidate_info", {}),
                "extracted_skills": cv_record.get("extracted_skills", [])
            }

            application_record = {
                "job_id": job_id,
                "cv_snapshot": cv_snapshot,
                "company_id": current_user.company_id,
                "source": ApplicationSource.HR_SOURCED.value,
                "status": ApplicationStatus.NEW.value,
                "ai_score": scoring_result,
                "applied_at": datetime.now(timezone.utc),
                "sourced_from_applicant_user_id": cv_record.get("_pool_applicant_user_id"),
                **await retention.for_reused_cv(current_user.company_id, cv_record.get("_pool_applicant_user_id")),
            }

            await ApplicationRepository.create(application_record)
            progress["mapped"] += 1

        except Exception:
            logger.exception("map-batch failed for CV %s", cv_id)
            errors.append(f"Lỗi hệ thống khi xử lý CV ID {cv_id}")

def _offer_record(offer: OfferDetail, user_id: str) -> dict:
    now = datetime.now(timezone.utc)
    respond_by = application_workflow.as_utc(offer.respond_by) if offer.respond_by else None
    if respond_by and respond_by <= now:
        raise HTTPException(status_code=400, detail="Hạn trả lời đề nghị phải ở tương lai")
    return {**offer.model_dump(), "respond_by": respond_by,
            "start_date": application_workflow.as_utc(offer.start_date) if offer.start_date else None,
            "sent_at": now, "sent_by_user_id": user_id, "response": None, "response_note": None, "responded_at": None}


def _candidate_email(app: dict) -> Optional[str]:
    return ((app.get("cv_snapshot") or {}).get("candidate_info") or {}).get("email")


async def _change_application(current_app: dict, update_data: ApplicationUpdate, current_user: CurrentUser,
                              background_tasks: BackgroundTasks) -> Optional[str]:
    """Status change and/or note on one application the caller may manage: writes it, tells the
    candidate, logs it. Returns the id of the interview round it created."""
    app_id = current_app["id"]
    old_status = current_app.get("status")
    new_status = update_data.status.value if update_data.status is not None else old_status
    status_changed = new_status != old_status
    now = datetime.now(timezone.utc)
    set_data, push, round_id = {}, {}, None

    if status_changed:
        # P3 group 3, workflow step 1: only valid transitions (409), a reason to reject,
        # no "hired" while a round is still ahead.
        reason = (update_data.rejection_reason or "").strip() or None
        await application_workflow.check_transition(current_app, new_status, current_user, reason)
        if new_status == ApplicationStatus.OFFERED.value and update_data.offer:
            set_data["offer_detail"] = _offer_record(update_data.offer, current_user.id)
        set_data["status"] = new_status
        push["status_history"] = {"from_status": old_status, "to_status": new_status,
                                  "changed_by_user_id": current_user.id, "changed_at": now, "reason": reason}
        if new_status == ApplicationStatus.REJECTED.value:
            set_data["rejection_reason"] = reason

        # Workflow step 2: the schedule is a round of the `interviews` collection.
        if new_status == ApplicationStatus.INTERVIEW.value and update_data.interview_schedule:
            round_id = await application_workflow.create_round(current_app, update_data.interview_schedule, current_user)

    if update_data.note_to_add:
        push["notes"] = update_data.note_to_add
    if not set_data and not push:
        return None

    # An offer waiting for the Owner, or "đã đi làm", says nothing about the new status.
    unset = {f: "" for f in ("offer_request", "onboarding") if status_changed and current_app.get(f)}

    # A note-only update has an empty $set: keep it and stamp updated_at (COR-05)
    set_data["updated_at"] = now
    query = {"_id": ObjectId(app_id)}
    if status_changed:
        query["status"] = old_status  # two HR at the same time: the second one gets a 409
    changed = await ApplicationRepository.update_by_query(query, {"$set": set_data, **({"$push": push} if push else {}),
                                                                    **({"$unset": unset} if unset else {})})
    if not changed:
        if round_id:
            from app.repositories.interview_repository import InterviewRepository
            await InterviewRepository.update(round_id, {"status": "cancelled", "cancel_reason": "Hồ sơ đã đổi trạng thái"})
        raise HTTPException(status_code=409, detail="Hồ sơ vừa được người khác cập nhật. Hãy tải lại trang.")

    if status_changed:
        if new_status == ApplicationStatus.REJECTED.value:
            await application_workflow.cancel_open_rounds(app_id, "rejected", current_app, current_user.id)
        await _tell_candidate(current_app, new_status, update_data, current_user, background_tasks, round_id)

    await log_action(
        actor_id=current_user.id, actor_role=current_user.role,
        action=AuditAction.APPLICATION_STATUS_CHANGED if status_changed else AuditAction.APPLICATION_NOTE_ADDED,
        target_type="application", target_id=app_id,
        note=f"Đổi trạng thái ứng viên: {old_status} -> {new_status}" if status_changed else "Thêm ghi chú cho ứng viên",
        before_state={"status": old_status}, after_state={"status": new_status})
    return round_id


async def _tell_candidate(app: dict, status: str, update: ApplicationUpdate, user: CurrentUser,
                          background_tasks: BackgroundTasks, round_id: Optional[str]) -> None:
    job = await JobRepository.get_by_id(app["job_id"], include_deleted=True) or {}
    job_title = job.get("title") or "Vị trí tuyển dụng"
    applicant_id = app.get("applicant_user_id")
    title, text, kind = get_notification_content(status, job_title)
    custom = (update.candidate_message or "").strip()

    # HR's own words also open the conversation, so that the applicant can answer them.
    if custom and applicant_id:
        try:
            await application_messages.add(app, application_messages.HR, user.id, custom)
        except HTTPException:
            pass  # the thread is full: the notification and the e-mail still carry the message

    email = _candidate_email(app)
    if update.send_email and email:
        company = await CompanyRepository.get_by_id(app["company_id"]) or {}
        company_name = company.get("name") or "Công ty của chúng tôi"
        name = application_workflow.candidate_name(app)
        lang = await language_of(applicant_id)
        if round_id:
            from app.repositories.interview_repository import InterviewRepository
            schedule = update.interview_schedule
            round_doc = await InterviewRepository.get_by_id(round_id)
            send_interview_email(
                background_tasks=background_tasks, to=email, name=name, job_title=job_title, company_name=company_name,
                interview_time=application_workflow.format_vn(application_workflow.as_utc(schedule.scheduled_time), lang),
                location=schedule.location or "Online", meeting_link=schedule.meeting_link,
                custom_message=schedule.message, has_account=bool(applicant_id),
                calendar=calendar_file.interview_ics(round_doc, job_title, company_name), lang=lang)
        elif status in (ApplicationStatus.REJECTED.value, ApplicationStatus.OFFERED.value, ApplicationStatus.HIRED.value):
            send_notification_email(
                background_tasks, to=email, name=name, job_title=job_title, company_name=company_name,
                status_label=(application_workflow.STATUS_LABELS_EN if lang == "en" else application_workflow.STATUS_LABELS)[status],
                message=custom or (RESULT_EMAIL_EN[status].format(job=job_title) if lang == "en" else text),
                has_account=bool(applicant_id), lang=lang)

    if applicant_id:
        await notify([applicant_id], title, f"{text} Lời nhắn: {custom}" if custom else text, "/applicant/my-applications",
                     to=NotificationActorType.APPLICANT.value, kind=kind,
                     action_type=NotificationActionType.APPLICATION_UPDATED.value,
                     sender_id=user.id, sender=NotificationActorType.HR_USER.value,
                     entity={"type": "application", "id": app["id"]}, payload={"job_title": job_title, "status": status})


async def _managed_application(app_id: str, current_user: CurrentUser) -> dict:
    """An application of the company, in a job the caller manages."""
    app = await ApplicationRepository.get_by_id(app_id, {"company_id": current_user.company_id})
    if not app:
        raise HTTPException(status_code=404, detail="Không tìm thấy hồ sơ ứng tuyển này")
    await ensure_job_manager(app.get("job_id"), current_user)
    return app


@router.patch("/applications/{app_id}")
async def update_application_status(
    app_id: str, 
    background_tasks: BackgroundTasks,
    update_data: ApplicationUpdate = Body(...),
    current_user: CurrentUser = Depends(require_hr),
):
    current_app = await _managed_application(app_id, current_user)
    status_same = update_data.status is None or update_data.status.value == current_app.get("status")
    if status_same and not update_data.note_to_add:
        return {"message": "Không có dữ liệu mới nào để cập nhật"}
    if not status_same and update_data.status == ApplicationStatus.OFFERED and await company_workspace.offer_needs_approval(current_user):
        await application_workflow.check_transition(current_app, ApplicationStatus.OFFERED.value, current_user, None)
        if not update_data.offer:
            raise HTTPException(status_code=409, detail="Công ty yêu cầu Owner duyệt đề nghị. Hãy nhập nội dung đề nghị để gửi duyệt.")
        return await _ask_offer_approval(current_app, update_data.offer, update_data, current_user)
    try:
        round_id = await _change_application(current_app, update_data, current_user, background_tasks)
    except HTTPException:
        raise
    except Exception:
        logger.exception("Updating application %s failed", app_id)
        raise HTTPException(status_code=500, detail=INTERNAL_ERROR_DETAIL)
    return {"status": "success", "message": "Đã cập nhật trạng thái ứng viên thành công", "interview_id": round_id}


@router.post("/applications/bulk-status")
@limiter.limit("20/minute", key_func=user_key)
async def bulk_update_applications(
    request: Request,
    response: Response,
    payload: BulkStatusUpdate,
    background_tasks: BackgroundTasks,
    current_user: CurrentUser = Depends(require_hr),
):
    """Move several applications to "reviewing" or "rejected". Each one follows the same rules as a
    single change; those that may not move are reported and the others are changed."""
    update = ApplicationUpdate(status=payload.status, rejection_reason=payload.rejection_reason,
                               candidate_message=payload.candidate_message, send_email=payload.send_email)
    if payload.status == ApplicationStatus.REJECTED.value and not (payload.rejection_reason or "").strip():
        raise HTTPException(status_code=400, detail="Vui lòng nhập lý do từ chối")
    updated, skipped = [], []
    for app_id in dict.fromkeys(payload.application_ids):
        name = None
        try:
            app = await _managed_application(app_id, current_user)
            name = application_workflow.candidate_name(app)
            if app.get("status") == payload.status:
                skipped.append({"id": app_id, "name": name, "reason": "Đã ở trạng thái này"})
                continue
            await _change_application(app, update, current_user, background_tasks)
            updated.append(app_id)
        except HTTPException as e:
            skipped.append({"id": app_id, "name": name, "reason": e.detail})
        except Exception:
            logger.exception("Bulk status change failed for application %s", app_id)
            skipped.append({"id": app_id, "name": name, "reason": INTERNAL_ERROR_DETAIL})
    return {"status": "success", "updated_ids": updated, "skipped": skipped,
            "message": f"Đã cập nhật {len(updated)} hồ sơ" + (f", bỏ qua {len(skipped)} hồ sơ" if skipped else "")}


@router.post("/applications/{app_id}/offer")
async def send_offer(app_id: str, payload: OfferDetail, background_tasks: BackgroundTasks, send_email: bool = True,
                     current_user: CurrentUser = Depends(require_hr)):
    """A new or corrected offer for an application already at "offered"; asks for a new answer."""
    app = await _managed_application(app_id, current_user)
    if app.get("status") != ApplicationStatus.OFFERED.value:
        raise HTTPException(status_code=409, detail="Chuyển đơn sang trạng thái \"Đề nghị\" trước khi gửi đề nghị")
    update = ApplicationUpdate(send_email=send_email)
    if await company_workspace.offer_needs_approval(current_user):
        return await _ask_offer_approval(app, payload, update, current_user)
    await _replace_offer(app, payload, update, current_user, background_tasks)
    return {"status": "success", "message": "Đã gửi đề nghị cho ứng viên"}


async def _replace_offer(app: dict, offer: OfferDetail, update: ApplicationUpdate, current_user: CurrentUser,
                         background_tasks: BackgroundTasks) -> None:
    record = _offer_record(offer, current_user.id)
    await ApplicationRepository.update_custom({"_id": ObjectId(app["id"])},
                                              {"$set": {"offer_detail": record, "updated_at": datetime.now(timezone.utc)},
                                               "$unset": {"offer_request": ""}})
    await _tell_candidate(app, ApplicationStatus.OFFERED.value, update, current_user, background_tasks, None)
    await log_action(actor_id=current_user.id, actor_role=current_user.role, action=AuditAction.APPLICATION_STATUS_CHANGED,
                     target_type="application", target_id=app["id"], note="Gửi đề nghị nhận việc")


async def _ask_offer_approval(app: dict, offer: OfferDetail, update: ApplicationUpdate, current_user: CurrentUser) -> dict:
    """H5: the offer waits on the application; the candidate and the status do not change yet."""
    _offer_record(offer, current_user.id)  # the same checks as an offer that is sent
    now = datetime.now(timezone.utc)
    push = {"$push": {"notes": update.note_to_add}} if update.note_to_add else {}
    await ApplicationRepository.update_custom({"_id": ObjectId(app["id"])}, {"$set": {"updated_at": now, "offer_request": {
        "status": "pending", "offer": offer.model_dump(), "send_email": update.send_email,
        "candidate_message": (update.candidate_message or "").strip() or None,
        "requested_by_user_id": current_user.id, "requested_at": now, "reason": None}}, **push})
    job = await JobRepository.get_by_id(app.get("job_id"), include_deleted=True) or {}
    await notify(await job_hr_ids({"company_id": app["company_id"]}), "Đề nghị nhận việc chờ duyệt",
                 f"{application_workflow.candidate_name(app)}, {job.get('title') or 'Vị trí tuyển dụng'}. Hãy duyệt hoặc trả lại để sửa.",
                 f"/hr/jobs/{app.get('job_id')}?offer={app['id']}", kind="warning", sender_id=current_user.id,
                 sender=NotificationActorType.HR_USER.value, entity={"type": "application", "id": app["id"]})
    await log_action(actor_id=current_user.id, actor_role=current_user.role, action=AuditAction.APPLICATION_STATUS_CHANGED,
                     target_type="application", target_id=app["id"], note="Gửi đề nghị nhận việc cho Owner duyệt")
    return {"status": "success", "pending_approval": True, "message": "Đã gửi đề nghị cho Owner duyệt. Ứng viên chưa nhận được gì."}


@router.post("/applications/{app_id}/offer-approval")
async def decide_offer(app_id: str, payload: OfferDecision, background_tasks: BackgroundTasks,
                       current_user: CurrentUser = Depends(require_hr)):
    """H5: the Owner sends the offer a member prepared, or returns it with a reason."""
    if current_user.role != UserRole.HR_OWNER.value:
        raise HTTPException(status_code=403, detail="Chỉ Owner mới duyệt được đề nghị")
    app = await _managed_application(app_id, current_user)
    waiting = app.get("offer_request") or {}
    if waiting.get("status") != "pending":
        raise HTTPException(status_code=409, detail="Không có đề nghị nào đang chờ duyệt ở hồ sơ này")
    reason = (payload.reason or "").strip() or None
    if not payload.approve and not reason:
        raise HTTPException(status_code=400, detail="Hãy ghi lý do để người gửi biết cần sửa gì")

    async def mark(before: str, after: str, **extra) -> int:
        fields = {"status": after, "decided_by_user_id": current_user.id, "decided_at": datetime.now(timezone.utc), **extra}
        return await ApplicationRepository.update_custom(
            {"_id": ObjectId(app_id), "offer_request.status": before, "offer_request.requested_at": waiting["requested_at"]},
            {"$set": {f"offer_request.{k}": v for k, v in fields.items()}})

    if not await mark("pending", "sending" if payload.approve else "returned", reason=reason):
        raise HTTPException(status_code=409, detail="Đề nghị này vừa được xử lý. Hãy tải lại trang.")
    if payload.approve:
        offer = OfferDetail(**waiting["offer"])
        update = ApplicationUpdate(status=ApplicationStatus.OFFERED, offer=offer, send_email=waiting.get("send_email", False),
                                   candidate_message=waiting.get("candidate_message"))
        try:
            if app.get("status") == ApplicationStatus.OFFERED.value:
                await _replace_offer(app, offer, update, current_user, background_tasks)
            else:
                await _change_application(app, update, current_user, background_tasks)
        except BaseException:
            await mark("sending", "pending")
            raise
    name = application_workflow.candidate_name(app)
    await notify([waiting.get("requested_by_user_id")], "Đề nghị đã được duyệt" if payload.approve else "Đề nghị cần sửa lại",
                 f"{name}: " + ("đề nghị đã gửi cho ứng viên." if payload.approve else reason),
                 f"/hr/jobs/{app.get('job_id')}" + ("" if payload.approve else f"?offer={app_id}"),
                 kind="success" if payload.approve else "warning", sender_id=current_user.id,
                 sender=NotificationActorType.HR_USER.value, entity={"type": "application", "id": app_id})
    return {"status": "success", "message": "Đã gửi đề nghị cho ứng viên" if payload.approve else "Đã trả lại đề nghị để sửa"}


@router.post("/applications/{app_id}/onboarding")
async def set_onboarding(app_id: str, payload: OnboardingUpdate, current_user: CurrentUser = Depends(require_hr)):
    """H9: did the hired person come to work, the papers received and the probation. The applicant is
    not told, but the facts (never the note) are in the copy of their data."""
    app = await _managed_application(app_id, current_user)
    if app.get("status") != ApplicationStatus.HIRED.value:
        raise HTTPException(status_code=409, detail="Chỉ ghi nhận được với ứng viên đã trúng tuyển")
    facts = payload.model_dump()
    facts["note"] = (payload.note or "").strip() or None
    if payload.result != "started":
        facts.update(start_date=None, probation_end=None, probation_result=None)
    elif payload.start_date and payload.probation_end and payload.probation_end.date() < payload.start_date.date():
        raise HTTPException(status_code=400, detail="Ngày hết thử việc phải sau ngày đi làm")
    if payload.result == "no_show":
        facts["documents"] = []
    has_facts = any(facts.values())
    before = app.get("onboarding") or {}
    if before.get("reminded_for"):
        facts["reminded_for"] = before["reminded_for"]
    await ApplicationRepository.update_custom(
        {"_id": ObjectId(app_id)}, {"$set": {"onboarding": {**facts, "by_user_id": current_user.id, "at": datetime.now(timezone.utc)}}}
        if has_facts else {"$unset": {"onboarding": ""}})
    label = {"started": "đã đi làm", "no_show": "không đến nhận việc"}.get(payload.result, "chưa rõ")
    if facts["probation_result"]:
        label += {"passed": ", đạt thử việc", "failed": ", không đạt thử việc", "extended": ", gia hạn thử việc"}[facts["probation_result"]]
    await log_action(actor_id=current_user.id, actor_role=current_user.role, action=AuditAction.APPLICATION_NOTE_ADDED,
                     target_type="application", target_id=app_id, note=f"Kết quả nhận việc: {label}")
    return {"status": "success", "message": f"Đã ghi nhận: {label}"}


SYSTEM_REASONS = {"account_deleted": "Ứng viên xóa tài khoản", "data_erased": "Ứng viên xóa dữ liệu ứng tuyển",
                  "processing_stopped": "Ứng viên ngừng cho xử lý dữ liệu", "company_closed": "Công ty ngừng dùng Verisem"}


@router.get("/applications/{app_id}/history")
async def application_history(app_id: str, current_user: CurrentUser = Depends(require_hr)):
    """Every status change with who made it and why; it was stored and shown nowhere."""
    from app.repositories.user_repository import UserRepository
    app = await _managed_application(app_id, current_user)
    history = app.get("status_history") or []
    ids = {h.get("changed_by_user_id") for h in history if ObjectId.is_valid(h.get("changed_by_user_id") or "")}
    names = {u["id"]: u.get("full_name") or u.get("email") for u in await UserRepository.find_many(
        {"_id": {"$in": [ObjectId(i) for i in ids]}, "company_id": current_user.company_id},
        projection={"full_name": 1, "email": 1}, limit=0, include_deleted=True)} if ids else {}

    def who(user_id):
        if not user_id:
            return "Hệ thống"
        return "Ứng viên" if user_id == app.get("applicant_user_id") else names.get(user_id) or "Nhân sự cũ"
    return {"status": "success", "data": {
        "applied_at": app.get("applied_at"), "viewed_at": app.get("viewed_at"),
        "rejection_reason": app.get("rejection_reason"),
        "history": [{"from_status": h.get("from_status"), "to_status": h.get("to_status"), "at": h.get("changed_at"),
                     "by": who(h.get("changed_by_user_id")),
                     "reason": SYSTEM_REASONS.get(h.get("reason"), h.get("reason"))}
                    for h in history]}}


@router.get("/applications/{app_id}/messages")
async def get_messages(app_id: str, current_user: CurrentUser = Depends(require_hr)):
    from app.repositories.user_repository import UserRepository
    app = await _managed_application(app_id, current_user)
    names = {u["id"]: u.get("full_name") for u in await UserRepository.find_many(
        {"company_id": current_user.company_id}, projection={"full_name": 1}, limit=0, include_deleted=True)}
    return {"status": "success", "can_write": bool(app.get("applicant_user_id")) and not app.get("applicant_anonymized_at"),
            "data": await application_messages.read(app, application_messages.HR, names)}


@router.post("/applications/{app_id}/messages")
@limiter.limit("60/hour", key_func=user_key)
async def send_message(request: Request, response: Response, app_id: str, payload: MessageCreate,
                       background_tasks: BackgroundTasks, current_user: CurrentUser = Depends(require_hr)):
    app = await _managed_application(app_id, current_user)
    already_waiting = application_messages.summary(app, application_messages.APPLICANT)["unread_messages"] > 0
    await application_messages.add(app, application_messages.HR, current_user.id, payload.text)
    job = await JobRepository.get_by_id(app["job_id"], include_deleted=True) or {}
    company = await CompanyRepository.get_by_id(app["company_id"]) or {}
    company_name, job_title = company.get("name") or "Nhà tuyển dụng", job.get("title") or "Vị trí tuyển dụng"
    await notify([app["applicant_user_id"]], f"Tin nhắn từ {company_name}", f"{job_title}: {payload.text.strip()[:200]}",
                 f"/applicant/my-applications?messages={app_id}", to=NotificationActorType.APPLICANT.value,
                 action_type=NotificationActionType.APPLICATION_UPDATED.value,
                 sender_id=current_user.id, sender=NotificationActorType.HR_USER.value,
                 entity={"type": "application", "id": app_id})
    if _candidate_email(app) and not already_waiting and await wants_email_id(app.get("applicant_user_id"), "messages"):  # one e-mail until the applicant reads the thread
        lang = await language_of(app["applicant_user_id"])
        send_notification_email(
            background_tasks, to=_candidate_email(app), name=application_workflow.candidate_name(app), job_title=job_title,
            company_name=company_name, message=payload.text.strip(), lang=lang,
            status_label="New message from the employer" if lang == "en" else "Tin nhắn mới từ nhà tuyển dụng")
    return {"status": "success", "message": "Đã gửi tin nhắn"}


@router.get("/applications/{app_id}/file")
@limiter.limit("60/minute", key_func=user_key)
async def download_application_cv(request: Request, app_id: str, current_user: CurrentUser = Depends(require_hr)):
    """The CV as a download named after the candidate (the preview link opens it in a tab, under
    the name the applicant gave the file)."""
    app = await _managed_application(app_id, current_user)
    url = (app.get("cv_snapshot") or {}).get("file_url")
    if not url:
        raise HTTPException(status_code=404, detail="Hồ sơ này không còn file CV")
    try:
        content = await cv_files.load(url)
    except Exception:
        logger.exception("Could not download the CV of application %s", app_id)
        raise HTTPException(status_code=502, detail="Không tải được file lúc này. Vui lòng thử lại sau.")
    name = cv_files.file_name(app, content)
    return Response(content=content, media_type="application/octet-stream", headers={
        "Content-Disposition": f'attachment; filename="{name}"', "X-Content-Type-Options": "nosniff"})


MAX_BULK_DELETE = 100


class BulkDeleteCVRequest(BaseModel):
    cv_ids: list[str] = Field(..., min_length=1, max_length=MAX_BULK_DELETE)


async def _pool_cv_delete_block(cv_id: str, current_user: CurrentUser, scope_filter: dict) -> tuple[Optional[dict], Optional[tuple[int, str]]]:
    """Return (cv, None) when the user may delete this talent-pool CV, else (None, (status, reason)).

    An HR Owner (or admin) may delete any CV of the company. An HR Member may delete only CVs they
    uploaded, and only when the CV is not in a job they do not manage: deleting a CV also removes
    its applications, so it would otherwise remove candidates from a colleague's job.
    """
    if not ObjectId.is_valid(cv_id):
        return None, (404, "Không tìm thấy CV")
    cv = await CVRepository.find_one({"_id": ObjectId(cv_id), **scope_filter})
    if not cv:
        return None, (404, "Không tìm thấy CV trong kho hoặc từ chối quyền truy cập")
    if current_user.role != UserRole.HR_MEMBER.value:
        return cv, None

    if cv.get("uploaded_by_user_id") != current_user.id:
        return None, (403, "HR Member chỉ được xóa CV do chính mình tải lên")
    job_ids = await ApplicationRepository.distinct("job_id", {"cv_snapshot.cv_document_id": {"$in": cv_versions.version_ids(cv)}})
    valid_ids = [ObjectId(j) for j in job_ids if j and ObjectId.is_valid(j)]
    if valid_ids:
        foreign = await JobRepository.count_documents({"_id": {"$in": valid_ids}, "assigned_hr_ids": {"$ne": current_user.id}})
        if foreign:
            return None, (403, "CV đang nằm trong chiến dịch bạn không được giao, hãy nhờ HR Owner xóa")
    return cv, None


async def _delete_pool_cv(cv: dict, scope_filter: dict) -> None:
    cv_id = str(cv.get("id") or cv.get("_id"))
    if cv.get("file_url"):
        await delete_file_from_cloudinary(cv["file_url"])
    for version in cv.get("previous_versions") or []:
        if version.get("file_url"):
            await delete_file_from_cloudinary(version["file_url"])
    await CVRepository.delete(cv_id, scope_filter)
    await ApplicationRepository.delete_many({"cv_snapshot.cv_document_id": {"$in": cv_versions.version_ids(cv)}})


@router.delete("/{cv_id}", dependencies=[Depends(require_hr_or_admin)])
async def delete_cv_from_pool(
    cv_id: str,
    current_user: CurrentUser = Depends(require_hr_or_admin),
    scope_filter: dict = Depends(get_scope_filter),
):
    cv, block = await _pool_cv_delete_block(cv_id, current_user, scope_filter)
    if block:
        raise HTTPException(status_code=block[0], detail=block[1])
    await _delete_pool_cv(cv, scope_filter)
    return {"status": "success", "message": "Đã xóa vĩnh viễn CV khỏi hệ thống"}


@router.post("/bulk-delete", dependencies=[Depends(require_hr_or_admin)])
@limiter.limit("20/minute", key_func=user_key)
async def bulk_delete_cvs_from_pool(
    request: Request,
    response: Response,
    payload: BulkDeleteCVRequest,
    current_user: CurrentUser = Depends(require_hr_or_admin),
    scope_filter: dict = Depends(get_scope_filter),
):
    """Delete several talent-pool CVs. Each CV follows the same rules as DELETE /cv/{id}; the
    ones that may not be deleted are skipped and reported, the others are deleted."""
    deleted, skipped = [], []
    for cv_id in dict.fromkeys(payload.cv_ids):
        cv, block = await _pool_cv_delete_block(cv_id, current_user, scope_filter)
        if block:
            skipped.append({"cv_id": cv_id, "reason": block[1]})
            continue
        try:
            await _delete_pool_cv(cv, scope_filter)
            deleted.append(cv_id)
        except Exception:
            logger.exception("Bulk delete failed for CV %s", cv_id)
            skipped.append({"cv_id": cv_id, "reason": "Lỗi hệ thống khi xóa CV"})

    return {
        "status": "success",
        "message": f"Đã xóa {len(deleted)} CV" + (f", bỏ qua {len(skipped)} CV" if skipped else ""),
        "deleted_ids": deleted,
        "skipped": skipped,
    }

@router.post("/cover-letters/upload")
@limiter.limit("30/minute", key_func=user_key)
async def upload_cover_letter_for_candidate(
    request: Request,
    response: Response,
    file: UploadFile = File(...),
    current_user: CurrentUser = Depends(require_hr)
):
    """
    API dành cho HR tải lên Thư giới thiệu (nhận từ nguồn ngoài) để đính kèm vào Application.
    Không cần lưu vào Thư viện của HR, chỉ tạo bản ghi lấy ID.
    """
    content = await file.read()
    if len(content) > MAX_FILE_SIZE:
        raise HTTPException(status_code=400, detail="Dung lượng file vượt quá 5MB.")
        
    file_url = await upload_file_to_cloudinary(content, file.filename, private=True)  # SEC-06
    
    cl_doc = {
        "display_name": f"Thư giới thiệu tải lên bởi HR - {file.filename}",
        "filename": file.filename,
        "file_url": file_url,
        "owner_user_id": None,
        "company_id": current_user.company_id,
        "created_at": datetime.now(timezone.utc)
    }
    
    cl_id = await CoverLetterRepository.create(cl_doc)
    return {
        "status": "success",
        "cover_letter_id": str(cl_id),
        "file_url": file_url,
        "filename": file.filename
    }

@router.get("/pool")
async def get_talent_pool(current_user: CurrentUser = Depends(require_hr)):
    """P3 group 3, option A extended: one row per person, from CVs uploaded by HR and from
    applications to the company's jobs (an HR Member: their own uploads and their jobs)."""
    try:
        rows = await talent_pool_service.build_pool(
            await get_cv_scope_filter(current_user), await get_application_scope_filter(current_user),
            current_user.company_id)
        labels = await company_workspace.do_not_contact(current_user.company_id, current_user)
        for row in rows:
            row["do_not_contact"] = labels.find(user_id=row["applicant_user_id"], email=(row["candidate_info"] or {}).get("email"),
                                                cv_ids=(row["id"], row["hr_cv_id"]))
        return rows
    except Exception:
        logger.exception("Loading the talent pool failed")
        raise HTTPException(status_code=500, detail=INTERNAL_ERROR_DETAIL)


class PoolLabelsRequest(BaseModel):
    pool_key: str = Field(..., max_length=200)
    tags: list[str] = Field(default_factory=list, max_length=talent_pool_service.MAX_TAGS)
    note: Optional[str] = Field(default=None, max_length=talent_pool_service.MAX_NOTE_LENGTH)


class DoNotContactRequest(BaseModel):
    pool_key: Optional[str] = Field(default=None, max_length=200, description="Một dòng của Kho hồ sơ")
    applicant_user_id: Optional[str] = Field(default=None, max_length=40, description="Hoặc một ứng viên săn được")
    reason: str = Field(..., max_length=300)


@router.post("/pool/do-not-contact")
async def add_do_not_contact(payload: DoNotContactRequest, current_user: CurrentUser = Depends(require_hr)):
    """H8: a label of the whole company, with a reason. Inviting the person asks for confirmation."""
    reason = payload.reason.strip()
    if not reason:
        raise HTTPException(status_code=400, detail="Hãy ghi lý do để đồng nghiệp hiểu")
    emails, cv_ids, user_id = set(), set(), None
    if payload.applicant_user_id:
        target = await _hunted_target(payload.applicant_user_id, current_user.company_id)
        user_id = target["id"]
    elif payload.pool_key:
        cv_q, apps_q = await talent_pool_service.documents_of_person(
            payload.pool_key, await get_cv_scope_filter(current_user), await get_application_scope_filter(current_user))
        cvs = await CVRepository.find_many(dict(cv_q), projection={"candidate_info.email": 1}, limit=0) if cv_q else []
        apps = await ApplicationRepository.find_many(
            dict(apps_q), projection={"applicant_user_id": 1, "cv_snapshot.candidate_info.email": 1}, limit=0) if apps_q else []
        cv_ids = {c["id"] for c in cvs}
        infos = [c.get("candidate_info") for c in cvs] + [(a.get("cv_snapshot") or {}).get("candidate_info") for a in apps]
        emails = {(i or {}).get("email") for i in infos}
        user_id = next((a["applicant_user_id"] for a in apps if a.get("applicant_user_id")), None)
        if not cvs and not apps:
            raise HTTPException(status_code=404, detail="Không tìm thấy người này trong Kho hồ sơ")
    else:
        raise HTTPException(status_code=400, detail="Hãy chọn một người")
    entry = await company_workspace.add_do_not_contact(current_user.company_id, current_user, reason,
                                                       user_id=user_id, emails=emails, cv_ids=cv_ids)
    return {"status": "success", "message": "Đã gắn nhãn \"Không liên hệ nữa\"", "id": entry["id"]}


@router.delete("/pool/do-not-contact/{entry_id}")
async def remove_do_not_contact(entry_id: str, current_user: CurrentUser = Depends(require_hr)):
    await company_workspace.remove_do_not_contact(current_user.company_id, current_user, entry_id)
    return {"status": "success", "message": "Đã gỡ nhãn"}


@router.put("/pool/labels")
async def set_talent_pool_labels(payload: PoolLabelsRequest, current_user: CurrentUser = Depends(require_hr)):
    """Labels ("Tiềm năng", "Liên hệ sau", custom) and a note on a person of the pool; they replace
    the old "Lưu hồ sơ" bookmark (section 3.4)."""
    touched = await talent_pool_service.set_labels(
        payload.pool_key, payload.tags, payload.note,
        await get_cv_scope_filter(current_user), await get_application_scope_filter(current_user),
        current_user.company_id)
    if not touched:
        raise HTTPException(status_code=404, detail="Không tìm thấy hồ sơ trong kho")
    return {"status": "success", "tags": talent_pool_service._clean_tags(payload.tags)}

@router.delete("/applications/{app_id}")
async def remove_application_from_job(
    app_id: str,
    current_user: CurrentUser = Depends(require_hr),
    scope_filter: dict = Depends(get_scope_filter)
):
    # An HR Member may only remove candidates from jobs assigned to them (ensure_job_manager).
    if not ObjectId.is_valid(app_id):
        raise HTTPException(status_code=404, detail="Không tìm thấy hồ sơ ứng tuyển này")
    current_app = await ApplicationRepository.find_one({"_id": ObjectId(app_id), **scope_filter})
    if not current_app:
        raise HTTPException(status_code=404, detail="Không tìm thấy hồ sơ ứng tuyển này")
    await ensure_job_manager(current_app.get("job_id"), current_user)
    # Removing erases the application, so it is only for a CV that HR put into the job.
    if current_app.get("source") == ApplicationSource.APPLICANT_APPLY.value or current_app.get("applicant_user_id"):
        raise HTTPException(status_code=409, detail="Ứng viên tự nộp hồ sơ này nên không gỡ được. "
                                                    "Hãy chuyển sang \"Từ chối\" để ứng viên biết kết quả.")

    if await ApplicationRepository.delete(app_id, scope_filter) == 0:
        raise HTTPException(status_code=404, detail="Không tìm thấy hồ sơ ứng tuyển này")
    return {"status": "success", "message": "Đã gỡ CV khỏi chiến dịch thành công"}

@router.get("/applications/recent", dependencies=[Depends(require_hr)])
async def get_recent_applications(scope_filter: dict = Depends(get_application_scope_filter)):
    try:
        applications = await ApplicationRepository.find_many(dict(scope_filter), sort=[("applied_at", -1)], limit=100)
        job_ids = {a.get("job_id") for a in applications if ObjectId.is_valid(a.get("job_id") or "")}
        jobs = await JobRepository.find_many(
            {"_id": {"$in": [ObjectId(j) for j in job_ids]}}, projection={"title": 1}, limit=0
        ) if job_ids else []
        titles = {j["id"]: j.get("title") for j in jobs}

        result = []
        for app in applications:
            cv_snap = app.pop("cv_snapshot", None) or {}
            app["filename"] = cv_snap.get("filename", "CV Ẩn")
            app["candidate_name"] = application_workflow.candidate_name({"cv_snapshot": cv_snap})
            app.pop("messages", None)
            app["candidate_email"] = (cv_snap.get("candidate_info") or {}).get("email", "")
            app["file_url"] = cv_snap.get("file_url", "")
            app["job_title"] = titles.get(app.get("job_id")) or "Chiến dịch đã xóa"
            result.append(app)

        return result
    except Exception:
        logger.exception("Loading recent applications failed")
        raise HTTPException(status_code=500, detail=INTERNAL_ERROR_DETAIL)

class ViewToggleRequest(BaseModel):
    is_viewed: bool

@router.patch("/applications/{app_id}/view")
async def toggle_application_viewed(
    app_id: str, 
    payload: ViewToggleRequest = Body(...),
    current_user: CurrentUser = Depends(require_hr),
    scope_filter: dict = Depends(get_scope_filter)
):
    # Check access BEFORE writing (the write used to happen first, then ensure_job_manager).
    if not ObjectId.is_valid(app_id):
        raise HTTPException(status_code=404, detail="Không tìm thấy hồ sơ ứng tuyển")
    filter_query = {"_id": ObjectId(app_id), **scope_filter}
    current_app = await ApplicationRepository.find_one(filter_query)
    if not current_app:
        raise HTTPException(status_code=404, detail="Không tìm thấy hồ sơ ứng tuyển")
    await ensure_job_manager(current_app.get("job_id"), current_user)

    set_data = {"is_viewed": payload.is_viewed, "updated_at": datetime.now(timezone.utc)}
    # The applicant sees this date: it is the first time HR opened the CV and never moves.
    if payload.is_viewed and not current_app.get("viewed_at"):
        set_data["viewed_at"] = datetime.now(timezone.utc)
    await ApplicationRepository.update_by_query(filter_query, {"$set": set_data})
    return {"status": "success", "is_viewed": payload.is_viewed}

INTERVIEW_GEN_CLAIM_TTL = timedelta(minutes=2)


async def _interview_questions_need_no_charge(request: Request, current_user: CurrentUser) -> bool:
    """Không trừ credit khi câu hỏi đã được sinh trước đó (cache) hoặc hồ sơ không thuộc
    phạm vi của người gọi (endpoint sẽ trả 404) — COR-11.

    Lần sinh đầu tiên giữ chỗ nguyên tử bằng `ai_interview_generating_at`, nên hai request
    đồng thời không cùng bị trừ credit: request đến sau nhận 409 và không bị trừ.
    Chỗ giữ quá INTERVIEW_GEN_CLAIM_TTL (request trước bị treo/chết) được coi là hết hạn."""
    app_id = request.path_params.get("app_id", "")
    if not ObjectId.is_valid(app_id):
        return True
    scope_filter = await get_scope_filter(current_user)
    app_record = await ApplicationRepository.find_one({"_id": ObjectId(app_id), **scope_filter})
    if not app_record or app_record.get("ai_interview_questions"):
        return True

    now = datetime.now(timezone.utc)
    claimed = await ApplicationRepository.update_custom(
        {
            "_id": ObjectId(app_id), **scope_filter,
            "ai_interview_questions": {"$in": [None, []]},
            "$or": [
                {"ai_interview_generating_at": {"$exists": False}},
                {"ai_interview_generating_at": None},
                {"ai_interview_generating_at": {"$lt": now - INTERVIEW_GEN_CLAIM_TTL}},
            ],
        },
        {"$set": {"ai_interview_generating_at": now}},
    )
    if not claimed:
        raise HTTPException(status_code=409, detail="Câu hỏi phỏng vấn đang được tạo, vui lòng thử lại sau giây lát.")
    return False

@router.get("/applications/{app_id}/ai-interview", dependencies=[Depends(require_hr)])
async def get_ai_interview_questions(
    app_id: str,
    request: Request,
    current_user: CurrentUser = Depends(require_hr),
    scope_filter: dict = Depends(get_scope_filter),
    # LƯU Ý: CẤM XÓA VĨNH VIỄN ĐOẠN NÀY (vẫn là cổng trừ credit; chỉ bỏ qua khi đã có cache)
    _ = Depends(require_credits_unless(action_type="AI_INTERVIEW_GEN", no_charge_needed=_interview_questions_need_no_charge))
):
    filter_query = {"_id": ObjectId(app_id), **scope_filter}
    app_record = await ApplicationRepository.find_one(filter_query)
    if not app_record:
        raise HTTPException(status_code=404, detail="Không tìm thấy hồ sơ ứng tuyển này")
        
    existing_questions = app_record.get("ai_interview_questions")
    if existing_questions:
        await ensure_job_manager(app_record.get("job_id"), current_user)
        return {"status": "success", "data": existing_questions}

    # From here on this request holds the generation claim (ai_interview_generating_at):
    # release it on every exit, and refund whatever was charged if no questions are produced.
    try:
        await ensure_job_manager(app_record.get("job_id"), current_user)

        cv_id = app_record.get("cv_snapshot", {}).get("cv_document_id")
        job_id = app_record.get("job_id")

        cv_record = await CVRepository.get_by_id(cv_id, include_deleted=True)  # BUG-08: CV removed from the library but kept for applications
        job_record = await JobRepository.get_by_id(job_id)

        if not cv_record or not job_record:
            raise HTTPException(status_code=400, detail="Dữ liệu CV hoặc JD không tồn tại để sinh câu hỏi")
        if cv_record.get("erased_at"):
            raise HTTPException(status_code=410, detail="Ứng viên đã xóa tài khoản, nội dung CV không còn để sinh câu hỏi")
        if app_record.get("applicant_anonymized_at") or await data_rights.stopped([cv_record.get("owner_user_id")]):
            raise HTTPException(status_code=409, detail="Ứng viên không còn cho AI xử lý hồ sơ này")

        cv_text = cv_record.get("raw_text", "")
        jd_text = job_record.get("jd_search_text", "")

        try:
            questions = await generate_interview_questions(cv_text, jd_text)
        except Exception:
            questions = None

        if not questions:
            raise HTTPException(status_code=500, detail="AI đang bận, không thể sinh câu hỏi lúc này. Credit đã được hoàn lại.")
    except BaseException:
        await ApplicationRepository.update_by_query(filter_query, {"$unset": {"ai_interview_generating_at": ""}})
        await refund_charged_credits(request, current_user)
        raise

    await ApplicationRepository.update_by_query(filter_query, {
        "$set": {"ai_interview_questions": questions, "updated_at": datetime.now(timezone.utc)},
        "$unset": {"ai_interview_generating_at": ""},
    })

    return {"status": "success", "data": questions}

# ---------- "Ứng viên săn được" and talent discovery (P3 group 3, section 3.4) ----------
# The old "Hồ sơ đã lưu" stored CV ids of the company's own pool in applicant_user_id; it now holds
# only real applicant accounts found through talent discovery. Labels replace it in the pool.

async def _hunted_target(applicant_user_id: str, company_id: str) -> dict:
    """An applicant that may be saved or invited: a searchable profile, or someone who already
    applied to one of the company's jobs."""
    from app.services import talent_discovery_service as tds
    found = await tds.searchable_applicant(applicant_user_id, company_id)
    if found:
        return found
    if ObjectId.is_valid(applicant_user_id or "") and await ApplicationRepository.find_one(
            {"company_id": company_id, "applicant_user_id": applicant_user_id}):
        from app.repositories.user_repository import UserRepository
        user = await UserRepository.find_one({"_id": ObjectId(applicant_user_id), "role": UserRole.APPLICANT.value,
                                              "is_active": {"$ne": False}})
        if user:
            return {**user, "profile": await ApplicantProfileRepository.get_by_user_id(applicant_user_id) or {}}
    raise HTTPException(status_code=404, detail="Không tìm thấy ứng viên hoặc ứng viên đã tắt chế độ cho nhà tuyển dụng tìm")


async def _match_snapshot(job_id: Optional[str], applicant_user_id: str, company_id: str) -> Optional[dict]:
    """The score and skills of the scan that found this person, read from the job's own cache (never
    from the request). They used to be lost as soon as HR saved the candidate."""
    if not ObjectId.is_valid(job_id or ""):
        return None
    job = await JobRepository.find_one({"_id": ObjectId(job_id), "company_id": company_id})
    found = next((r for r in ((job or {}).get("talent_discovery") or {}).get("results") or []
                  if r.get("applicant_user_id") == applicant_user_id), None)
    if not found:
        return None
    return {"job_id": job_id, "job_title": job.get("title"), "at": job["talent_discovery"].get("generated_at"),
            **{k: found.get(k) for k in ("total_score", "matched_skills", "missing_skills", "years_of_experience",
                                         "education_level", "location")}}


@router.post("/talent-pool/bookmark")
async def bookmark_candidate_to_pool(
    payload: TalentPoolCreate,
    current_user: CurrentUser = Depends(require_hr)
):
    await _hunted_target(payload.applicant_user_id, current_user.company_id)
    existing = await TalentPoolRepository.find_one({
        "applicant_user_id": payload.applicant_user_id,
        "company_id": current_user.company_id
    })
    if existing:
        raise HTTPException(status_code=400, detail="Ứng viên này đã có trong danh sách Ứng viên săn được")

    record = payload.model_dump(exclude={"job_id"})
    record.update({
        "match": await _match_snapshot(payload.job_id, payload.applicant_user_id, current_user.company_id),
        "hr_user_id": current_user.id,
        "company_id": current_user.company_id,
        "invitations": [],
        "created_at": datetime.now(timezone.utc),
        "updated_at": datetime.now(timezone.utc)
    })

    _id = await TalentPoolRepository.create(record)
    return {"status": "success", "message": "Đã lưu vào Ứng viên săn được", "id": _id}

@router.delete("/talent-pool/bookmark/{applicant_user_id}", dependencies=[Depends(require_hr)])
async def remove_candidate_from_pool(
    applicant_user_id: str,
    current_user: CurrentUser = Depends(require_hr)
):
    deleted_count = await TalentPoolRepository.delete_many({
        "applicant_user_id": applicant_user_id,
        "company_id": current_user.company_id
    })
    if deleted_count == 0:
        raise HTTPException(status_code=404, detail="Không tìm thấy ứng viên trong danh sách")
    return {"status": "success", "message": "Đã bỏ lưu ứng viên"}

@router.get("/talent-pool/bookmarked", dependencies=[Depends(require_hr)])
async def get_bookmarked_candidates(current_user: CurrentUser = Depends(require_hr)):
    """Ứng viên săn được: real applicant accounts only. Legacy bookmarks that stored a CV id are
    shown in the talent pool as the label "Tiềm năng" instead. E-mail and phone appear only once
    the candidate applied to one of the company's jobs, or agreed to be contacted."""
    from app.repositories.user_repository import UserRepository
    records = await TalentPoolRepository.find_many({"company_id": current_user.company_id},
                                                   sort=[("created_at", -1)], limit=0)
    ids = [r.get("applicant_user_id") for r in records if ObjectId.is_valid(r.get("applicant_user_id") or "")]
    users = {u["id"]: u for u in await UserRepository.find_many(
        {"_id": {"$in": [ObjectId(i) for i in ids]}, "role": UserRole.APPLICANT.value}, limit=0)} if ids else {}
    profiles = {p.get("user_id"): p for p in await ApplicantProfileRepository.find_many(
        {"user_id": {"$in": list(users)}}, limit=0, include_deleted=True)} if users else {}
    applied = set(await ApplicationRepository.distinct(
        "applicant_user_id", {"company_id": current_user.company_id, "applicant_user_id": {"$in": list(users)},
                              "applicant_anonymized_at": None})) if users else set()

    from app.services import talent_discovery_service as tds
    badges = await tds.pro_badges(list(users))
    labels = await company_workspace.do_not_contact(current_user.company_id, current_user)
    result = []
    for r in records:
        uid = r.get("applicant_user_id")
        user = users.get(uid)
        if not user or user.get("deleted_at") or user.get("is_active") is False:
            continue
        profile = profiles.get(uid) or {}
        has_applied = uid in applied
        answer = tds.contact_answer(r.get("invitations")) or {}
        agreed = answer.get("status") == "contact_allowed"
        show_contact = has_applied or agreed
        cv = await CVRepository.find_one({"_id": ObjectId(answer["cv_id"]), "owner_user_id": uid}) \
            if agreed and ObjectId.is_valid(answer.get("cv_id") or "") else None
        result.append({
            "id": r["id"],
            "applicant_user_id": uid,
            "full_name": user.get("full_name") if show_contact else tds.short_name(user.get("full_name")),
            "headline": profile.get("headline"),
            "expected_salary_min": profile.get("expected_salary_min"),
            "expected_salary_max": profile.get("expected_salary_max"),
            "is_searchable": bool(profile.get("is_searchable"))
            and current_user.company_id not in (profile.get("hidden_from_company_ids") or []),
            "has_pro_badge": uid in badges,
            "has_applied": has_applied,
            "contact_allowed": agreed,
            "email": user.get("email") if show_contact else None,
            "phone": user.get("phone") if show_contact else None,
            "shared_cv": {"name": cv.get("display_name") or cv.get("filename"), "file_url": cv.get("file_url")} if cv else None,
            "match": r.get("match"),
            "notes": r.get("notes"),
            "do_not_contact": labels.find(user_id=uid, email=user.get("email")),
            "invitations": r.get("invitations") or [],
            "created_at": r.get("created_at"),
        })
    return result


class DiscoverRequest(BaseModel):
    job_id: str
    refresh: bool = Field(default=False, description="Bỏ qua kết quả đã lưu và quét lại (trừ credit)")


async def _discovery_job(job_id: str, current_user: CurrentUser) -> dict:
    if not ObjectId.is_valid(job_id or ""):
        raise HTTPException(status_code=404, detail="Không tìm thấy chiến dịch")
    job = await JobRepository.find_one({"_id": ObjectId(job_id), "company_id": current_user.company_id})
    if not job:
        raise HTTPException(status_code=404, detail="Không tìm thấy chiến dịch")
    await ensure_job_manager(job_id, current_user)  # a member: only assigned jobs
    return job


@router.get("/talent-pool/discover/{job_id}", dependencies=[Depends(require_tier("can_use_reverse_matching"))])
async def get_last_discovery(job_id: str, current_user: CurrentUser = Depends(require_hr)):
    """The last scan of this job if it is still valid (no credit)."""
    from app.services import talent_discovery_service as tds
    job = await _discovery_job(job_id, current_user)
    cache = tds.cached_results(job)
    if not cache:
        return {"status": "success", "cached": False, "results": None}
    return {"status": "success", "cached": True, "generated_at": cache["generated_at"],
            "total_scanned": cache.get("total_scanned", 0),
            "results": await tds.with_status(cache["results"], current_user.company_id, job_id, current_user)}


@router.post("/talent-pool/discover")
@limiter.limit("10/minute", key_func=user_key)
async def discover_talents(
    request: Request,
    response: Response,
    payload: DiscoverRequest,
    current_user: CurrentUser = Depends(require_tier("can_use_reverse_matching")),
):
    """Scan searchable applicants for a job. Checks the job and the access first and charges after
    (the old require_credits dependency charged before anything was checked, like COR-12); a valid
    cached scan is returned without charge unless refresh is asked."""
    from app.services import talent_discovery_service as tds
    job = await _discovery_job(payload.job_id, current_user)

    cache = None if payload.refresh else tds.cached_results(job)
    charged = 0
    if not cache:
        action_type = "REVERSE_MATCHING"
        cost = get_action_cost(action_type)
        parts = await charge_company_credits(current_user, action_type, cost) if cost > 0 else None
        try:
            cache = await tds.scan(job)
            await tds.save_cache(payload.job_id, cache)
        except BaseException:
            if parts:
                await refund_company_credits(current_user, parts, action_type)
            raise
        charged = cost

    return {
        "status": "success",
        "cached": charged == 0 and not payload.refresh,
        "charged": charged,
        "generated_at": cache["generated_at"],
        "total_scanned": cache.get("total_scanned", 0),
        "results": await tds.with_status(cache["results"], current_user.company_id, payload.job_id, current_user),
    }


class InviteRequest(BaseModel):
    applicant_user_id: str
    job_id: str
    message: Optional[str] = Field(default=None, max_length=1000, description="Lời nhắn riêng của HR")
    contact_anyway: bool = Field(default=False, description="HR đã đọc nhãn \"Không liên hệ nữa\" và vẫn mời")


REINVITE_AFTER_DAYS = 14


@router.post("/talent-pool/invite")
@limiter.limit("30/minute", key_func=user_key)
async def invite_candidate_to_apply(
    request: Request,
    response: Response,
    payload: InviteRequest,
    background_tasks: BackgroundTasks,
    current_user: CurrentUser = Depends(require_hr),
):
    """Mời ứng tuyển: notification + e-mail with a link to the job. The candidate is saved to
    "Ứng viên săn được" if not yet. One invitation per job; an unanswered one may be sent again
    after REINVITE_AFTER_DAYS."""
    job = await _discovery_job(payload.job_id, current_user)
    if job.get("status") != "open":
        raise HTTPException(status_code=400, detail="Chỉ mời ứng tuyển vào chiến dịch đang mở")
    target = await _hunted_target(payload.applicant_user_id, current_user.company_id)
    label = (await company_workspace.do_not_contact(current_user.company_id)).find(user_id=target["id"], email=target.get("email"))
    if label and not payload.contact_anyway:
        raise HTTPException(status_code=409, detail=f"Công ty đã ghi \"Không liên hệ nữa\" với người này: {label['reason']}")
    if await ApplicationRepository.find_one({"job_id": payload.job_id, "applicant_user_id": payload.applicant_user_id}):
        raise HTTPException(status_code=409, detail="Ứng viên đã nộp hồ sơ vào chiến dịch này")

    now = datetime.now(timezone.utc)
    record = await TalentPoolRepository.find_one({"company_id": current_user.company_id,
                                                  "applicant_user_id": payload.applicant_user_id})
    message = (payload.message or "").strip() or None
    invitation = {"job_id": payload.job_id, "job_title": job.get("title"), "invited_by_user_id": current_user.id,
                  "invited_at": now, "message": message, "response": None}
    earlier = next((i for i in (record or {}).get("invitations") or [] if i.get("job_id") == payload.job_id), None)
    if earlier:
        if earlier.get("response"):
            raise HTTPException(status_code=409, detail="Ứng viên đã trả lời lời mời này")
        wait = REINVITE_AFTER_DAYS - (now - application_workflow.as_utc(earlier["invited_at"])).days
        if wait > 0:
            raise HTTPException(status_code=409, detail=f"Đã mời ứng viên này vào chiến dịch này rồi. Có thể nhắc lại sau {wait} ngày.")
        await TalentPoolRepository.update_custom(
            {"_id": ObjectId(record["id"]), "invitations.job_id": payload.job_id},
            {"$set": {"invitations.$.invited_at": now, "invitations.$.message": message,
                      "invitations.$.reminded": True, "updated_at": now}})
    elif record:
        await TalentPoolRepository.update_custom({"_id": ObjectId(record["id"])},
                                                 {"$push": {"invitations": invitation}, "$set": {"updated_at": now}})
    else:
        await TalentPoolRepository.create({"applicant_user_id": payload.applicant_user_id, "company_id": current_user.company_id,
                                           "hr_user_id": current_user.id, "notes": None, "tags": [],
                                           "match": await _match_snapshot(payload.job_id, payload.applicant_user_id, current_user.company_id),
                                           "invitations": [invitation], "created_at": now, "updated_at": now,
                                           "deleted_at": None})

    company = await CompanyRepository.get_by_id(current_user.company_id) or {}
    company_name = company.get("name") or "Nhà tuyển dụng"
    await notify([payload.applicant_user_id], "Lời mời ứng tuyển",
                 f"{company_name} mời bạn ứng tuyển vị trí '{job.get('title')}'" + (f". Lời nhắn: {message}" if message else ""),
                 "/applicant/invitations", to=NotificationActorType.APPLICANT.value,
                 sender_id=current_user.id, sender=NotificationActorType.HR_USER.value,
                 entity={"type": "job", "id": payload.job_id},
                 payload={"job_id": payload.job_id, "company_name": company_name})
    if target.get("email"):
        from app.services.email_service import email_language, send_job_invitation_email
        send_job_invitation_email(background_tasks, to=target["email"], name=target.get("full_name") or "bạn",
                                  job_title=job.get("title") or "", company_name=company_name, custom_message=message,
                                  lang=email_language(target))
    return {"status": "success", "message": "Đã gửi lời mời ứng tuyển"}
