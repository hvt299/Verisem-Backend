import asyncio
from fastapi.concurrency import run_in_threadpool
from fastapi import APIRouter, Depends, UploadFile, File, HTTPException, Request, Form, Query, Response

from pydantic import BaseModel, Field
from bson import ObjectId
from datetime import datetime, timedelta, timezone

from app.services.domain.subscription_service import SubscriptionService, OWNER_APPLICANT
from app.core.security import get_current_user, CurrentUser
from app.database.config import Collections
from app.repositories.applicant_profile_repository import ApplicantProfileRepository
from app.schemas.common_schema import UserRole, JobStatus, ApplicationStatus, ApplicationSource, NotificationReadStatus, NotificationType, NotificationActorType, NotificationActionType, AuditAction
from app.schemas.job_schema import MAX_SCREENING_QUESTIONS
from app.schemas.user_interaction_schema import MatchingPreferencesCreate, MatchingPreferencesUpdate
from app.repositories.job_repository import JobRepository
from app.repositories.application_repository import ApplicationRepository
from app.repositories.cv_repository import CVRepository
from app.repositories.notification_repository import NotificationRepository
from app.repositories.user_interactions_repository import SavedCompanyRepository, MatchingPreferencesRepository, SavedJobRepository
from app.repositories.company_repository import CompanyRepository
from app.repositories.subscription_plan_repository import SubscriptionPlanRepository
from app.repositories.audit_repository import AuditRepository

from app.services import application_messages, application_workflow, calendar_file, data_rights, response_time, retention
from app.services.industry_codes import ensure_valid_industries
from app.services.notify import job_hr_ids, members_only, notify
from app.schemas.application_schema import InterviewReply, MessageCreate, OfferReply
from app.services.audit_service import log_action
from app.services.analytics_service import AnalyticsService
from app.services.nlp_engine import extract_text, analyze_cv_text, score_cv, remove_flagged_text
from app.services.vector_engine import compress_cv_data, get_cv_embeddings, get_top_contributing_sentences
from app.services.document_forensics import detect_hidden_text
from app.services.ai_scoring_service import build_scoring_input, AIScoringService
from app.middleware.rate_limit import limiter, user_key
from app.middleware.subscription import get_action_cost
from app.services import ai_mentor_service
from app.services.rescore_service import fill_missing_vectors
from app.services.storage_service import upload_file_to_cloudinary, delete_file_from_cloudinary, is_safe_url, fetch_document_from_url, DocumentFetchError
from typing import Literal, Optional

router = APIRouter(prefix="/api/v1/apply", tags=["Applicant"])
MAX_FILE_SIZE = 5 * 1024 * 1024

async def require_applicant(current_user: CurrentUser = Depends(get_current_user)):
    if current_user.role != UserRole.APPLICANT:
        raise HTTPException(
            status_code=403, 
            detail="Chỉ ứng viên (Applicant) mới có thể thực hiện thao tác này"
        )
    return current_user

async def require_processing(current_applicant: CurrentUser = Depends(require_applicant)):
    """For what reads or shares the applicant's data: refused after the consent was withdrawn."""
    await data_rights.ensure_processing(current_applicant.id)
    return current_applicant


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

MY_APPLICATION_FIELDS = (
    "job_id", "company_id", "applicant_user_id", "source", "status", "applied_at", "updated_at", "is_viewed", "viewed_at",
    "withdrawn_at", "cover_letter_id", "cv_snapshot", "status_history", "offer_detail", "messages", "nudged_at",
    "reapplied_count", "screening_answers", "retention", "applicant_anonymized_at",
)
NUDGE_AFTER_DAYS = 7
MAX_REAPPLIES = 1


@router.get("/my-applications")
async def my_applications(skip: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=100),
                          current_applicant: CurrentUser = Depends(require_applicant)):
    """One page of the applicant's applications, newest first, with job title, company name and
    interview rounds. The web app loads the next pages (L4: older ones were never shown).

    Plain queries instead of $lookup (P3 group 3): the rounds now live in the `interviews`
    collection. Only the fields in MY_APPLICATION_FIELDS leave the server: with a list of hidden
    fields instead, HR's talent-pool note (`pool_note`) was sent to the applicant."""
    apps = await ApplicationRepository.find_many(
        {"applicant_user_id": current_applicant.id},
        projection={field: 1 for field in MY_APPLICATION_FIELDS},
        sort=[("applied_at", -1), ("_id", -1)], limit=limit, skip=skip,
    )
    job_ids = [ObjectId(a["job_id"]) for a in apps if ObjectId.is_valid(a.get("job_id") or "")]
    company_ids = [ObjectId(a["company_id"]) for a in apps if ObjectId.is_valid(a.get("company_id") or "")]
    jobs = {j["id"]: j for j in await JobRepository.find_many(
        {"_id": {"$in": job_ids}}, projection={"title": 1, "deleted_at": 1, **retention.JOB_FIELDS}, limit=0,
        include_deleted=True)} if job_ids else {}
    companies = {c["id"]: c.get("name") for c in await CompanyRepository.find_many(
        {"_id": {"$in": company_ids}}, projection={"name": 1}, limit=0, include_deleted=True)} if company_ids else {}

    from app.repositories.interview_repository import InterviewRepository
    rounds = await InterviewRepository.find_many(
        {"application_id": {"$in": [a["id"] for a in apps]}},
        projection={"application_id": 1, "round_name": 1, "scheduled_time": 1, "duration_minutes": 1,
                    "location": 1, "meeting_url": 1, "message": 1, "status": 1, "cancel_reason": 1,
                    "candidate_response": 1},
        sort=[("scheduled_time", 1)], limit=0,
    ) if apps else []
    rounds_by: dict = {}
    for r in rounds:
        rounds_by.setdefault(r.pop("application_id"), []).append(r)

    for a in apps:
        job = jobs.get(a.get("job_id")) or {}
        a["job_title"] = job.get("title") or "Chiến dịch đã xóa"
        a["job_status"] = "deleted" if not job or job.get("deleted_at") else job.get("status")
        a.update(application_messages.summary(a, application_messages.APPLICANT))
        a["can_message"] = application_messages.applicant_may_write(a)
        a["waiting_days"] = response_time.waiting_days(a)
        a["can_nudge"] = _nudge_block(a) is None
        a["anonymize_at"] = retention.anonymize_at(a, job)
        a["can_reapply"] = (a.get("status") == ApplicationStatus.WITHDRAWN.value and a["job_status"] == JobStatus.OPEN.value
                            and (a.get("reapplied_count") or 0) < MAX_REAPPLIES)
        a.pop("messages", None)
        if a.get("offer_detail"):
            a["offer_detail"].pop("sent_by_user_id", None)
        a["company_name"] = companies.get(a.get("company_id")) or "Công ty Ẩn danh"
        a["interviews"] = rounds_by.get(a["id"], [])
        a["status_history"] = [{k: v for k, v in h.items() if k in ("from_status", "to_status", "changed_at")}
                               for h in a.get("status_history") or []]
    return apps


async def _my_application(application_id: str, user: CurrentUser) -> dict:
    app = await ApplicationRepository.get_by_id(application_id, {"applicant_user_id": user.id})
    if not app:
        raise HTTPException(status_code=404, detail="Không tìm thấy hồ sơ ứng tuyển")
    return app


class RetentionChoice(BaseModel):
    keep: bool


@router.put("/applications/{application_id}/retention")
async def choose_retention(application_id: str, payload: RetentionChoice, current_applicant: CurrentUser = Depends(require_applicant)):
    """Let the company keep the application for 12 months, or take that back (30 days)."""
    app = await _my_application(application_id, current_applicant)
    if app.get("applicant_anonymized_at"):
        raise HTTPException(status_code=409, detail="Công ty không còn giữ hồ sơ này")
    if payload.keep:
        await data_rights.ensure_processing(current_applicant.id)
    app["retention"] = retention.choice(payload.keep)
    await ApplicationRepository.update_custom({"_id": ObjectId(application_id)}, {"$set": {"retention": app["retention"]}})
    job = await JobRepository.get_by_id(app.get("job_id"), include_deleted=True)
    return {"status": "success", "anonymize_at": retention.anonymize_at(app, job), "message": "Công ty được giữ hồ sơ 12 tháng nếu không tuyển bạn"
            if payload.keep else "Công ty chỉ giữ hồ sơ 30 ngày nếu không tuyển bạn"}


async def _tell_hr(app: dict, title: str, text: str, user: CurrentUser, *, kind: str = "info", extra: tuple = (),
                   query: str = "") -> None:
    """Notify the Owner and the HR of the job about something the applicant did."""
    job = await JobRepository.get_by_id(app.get("job_id"), include_deleted=True) or {}
    await notify([*await job_hr_ids(job), *extra], title,
                 f"{application_workflow.candidate_name(app)} ({job.get('title') or 'Vị trí tuyển dụng'}): {text}",
                 f"/hr/jobs/{app.get('job_id')}{query}", kind=kind,
                 action_type=NotificationActionType.APPLICATION_UPDATED.value,
                 sender_id=user.id, sender=NotificationActorType.APPLICANT.value,
                 entity={"type": "application", "id": app["id"]}, payload={"job_id": app.get("job_id")})


def _nudge_block(app: dict) -> Optional[str]:
    waited = response_time.waiting_days(app)
    if waited is None:
        return "Hồ sơ này không ở trạng thái chờ phản hồi"
    if waited < NUDGE_AFTER_DAYS:
        return f"Có thể nhắc nhà tuyển dụng sau {NUDGE_AFTER_DAYS - waited} ngày nữa"
    last = app.get("nudged_at")
    if last:
        last = last if last.tzinfo else last.replace(tzinfo=timezone.utc)
        since = (datetime.now(timezone.utc) - last).days
        if since < NUDGE_AFTER_DAYS:
            return f"Bạn vừa nhắc nhà tuyển dụng. Có thể nhắc lại sau {NUDGE_AFTER_DAYS - since} ngày"
    return None


@router.post("/applications/{application_id}/nudge")
@limiter.limit("20/hour", key_func=user_key)
async def nudge_employer(request: Request, response: Response, application_id: str,
                         current_applicant: CurrentUser = Depends(require_applicant)):
    """Ask for news, once every NUDGE_AFTER_DAYS, only after the application waited that long."""
    app = await _my_application(application_id, current_applicant)
    block = _nudge_block(app)
    if block:
        raise HTTPException(status_code=409, detail=block)
    await ApplicationRepository.update_custom({"_id": ObjectId(application_id)}, {"$set": {"nudged_at": datetime.now(timezone.utc)}})
    await _tell_hr(app, "Ứng viên hỏi về kết quả", f"đã chờ {response_time.waiting_days(app)} ngày, mong được phản hồi.",
                   current_applicant, kind="warning", query="?waiting=1")
    return {"status": "success", "message": "Đã nhắc nhà tuyển dụng"}


@router.get("/applications/{application_id}/messages")
async def my_messages(application_id: str, current_applicant: CurrentUser = Depends(require_applicant)):
    app = await _my_application(application_id, current_applicant)
    return {"status": "success", "can_write": application_messages.applicant_may_write(app),
            "data": await application_messages.read(app, application_messages.APPLICANT)}


@router.post("/applications/{application_id}/messages")
@limiter.limit("30/hour", key_func=user_key)
async def send_my_message(request: Request, response: Response, application_id: str, payload: MessageCreate,
                          current_applicant: CurrentUser = Depends(require_applicant)):
    app = await _my_application(application_id, current_applicant)
    if not application_messages.applicant_may_write(app):
        raise HTTPException(status_code=403, detail="Bạn có thể nhắn tin khi nhà tuyển dụng đã liên hệ hoặc mời phỏng vấn")
    already_waiting = application_messages.summary(app, application_messages.HR)["unread_messages"] > 0
    await application_messages.add(app, application_messages.APPLICANT, current_applicant.id, payload.text)
    if not already_waiting:  # one notification until HR opens the thread
        await _tell_hr(app, "Tin nhắn từ ứng viên", payload.text.strip()[:200], current_applicant, query=f"?messages={application_id}")
    return {"status": "success", "message": "Đã gửi tin nhắn"}


@router.post("/applications/{application_id}/offer-response")
async def answer_offer(application_id: str, payload: OfferReply, current_applicant: CurrentUser = Depends(require_applicant)):
    app = await _my_application(application_id, current_applicant)
    offer = app.get("offer_detail")
    if app.get("status") != ApplicationStatus.OFFERED.value or not offer:
        raise HTTPException(status_code=409, detail="Đơn này không có đề nghị đang chờ trả lời")
    if offer.get("response"):
        raise HTTPException(status_code=409, detail="Bạn đã trả lời đề nghị này. Hãy nhắn cho nhà tuyển dụng nếu muốn thay đổi.")
    now = datetime.now(timezone.utc)
    if offer.get("respond_by") and application_workflow.as_utc(offer["respond_by"]) < now:
        raise HTTPException(status_code=409, detail="Đề nghị đã quá hạn trả lời. Hãy nhắn cho nhà tuyển dụng.")
    answer = "accepted" if payload.accept else "declined"
    note = (payload.note or "").strip() or None
    changed = await ApplicationRepository.update_custom(
        {"_id": ObjectId(application_id), "status": ApplicationStatus.OFFERED.value, "offer_detail.response": None},
        {"$set": {"offer_detail.response": answer, "offer_detail.response_note": note, "offer_detail.responded_at": now,
                  "updated_at": now}})
    if not changed:
        raise HTTPException(status_code=409, detail="Đề nghị vừa thay đổi. Hãy tải lại trang.")
    await _tell_hr(app, "Ứng viên nhận đề nghị" if payload.accept else "Ứng viên từ chối đề nghị",
                   ("đã đồng ý nhận việc." if payload.accept else "đã từ chối đề nghị.") + (f" Lời nhắn: {note}" if note else ""),
                   current_applicant, kind="success" if payload.accept else "warning")
    return {"status": "success", "message": "Đã gửi câu trả lời tới nhà tuyển dụng"}


async def _my_interview(interview_id: str, user: CurrentUser) -> tuple[dict, dict]:
    from app.repositories.interview_repository import InterviewRepository
    interview = await InterviewRepository.get_by_id(interview_id)
    if not interview:
        raise HTTPException(status_code=404, detail="Không tìm thấy lịch phỏng vấn")
    return interview, await _my_application(interview["application_id"], user)


@router.post("/interviews/{interview_id}/respond")
async def answer_interview(interview_id: str, payload: InterviewReply, current_applicant: CurrentUser = Depends(require_applicant)):
    """Confirm a round, ask for another time, or decline it. HR keeps the decision: the round
    itself does not change until HR moves or cancels it."""
    from app.repositories.interview_repository import InterviewRepository
    interview, app = await _my_interview(interview_id, current_applicant)
    now = datetime.now(timezone.utc)
    when = interview["scheduled_time"] if interview["scheduled_time"].tzinfo else interview["scheduled_time"].replace(tzinfo=timezone.utc)
    if interview.get("status") != application_workflow.ROUND_SCHEDULED or when <= now:
        raise HTTPException(status_code=409, detail="Vòng phỏng vấn này đã diễn ra hoặc đã hủy")
    note = (payload.note or "").strip() or None
    if payload.status == "reschedule_requested" and not note:
        raise HTTPException(status_code=400, detail="Hãy ghi khung giờ bạn có thể tham gia")
    if (interview.get("candidate_response") or {}).get("status") == payload.status and payload.status != "reschedule_requested":
        return {"status": "success", "message": "Bạn đã gửi câu trả lời này"}
    await InterviewRepository.update(interview_id, {"candidate_response": {"status": payload.status, "note": note, "at": now}})
    title, text = {
        "confirmed": ("Ứng viên xác nhận phỏng vấn", "sẽ tham dự"),
        "reschedule_requested": ("Ứng viên xin đổi lịch phỏng vấn", "xin đổi lịch"),
        "declined": ("Ứng viên không tham dự phỏng vấn", "không tham dự"),
    }[payload.status]
    await _tell_hr(app, title, f"{text} {interview.get('round_name')}, {application_workflow.format_vn(when)}"
                   + (f". Lời nhắn: {note}" if note else ""), current_applicant,
                   kind="success" if payload.status == "confirmed" else "warning", extra=tuple(interview.get("interviewers") or []),
                   query=f"?rounds={app['id']}")
    return {"status": "success", "message": "Đã gửi câu trả lời tới nhà tuyển dụng"}


@router.get("/interviews/{interview_id}/calendar.ics")
async def my_interview_calendar(interview_id: str, current_applicant: CurrentUser = Depends(require_applicant)):
    interview, app = await _my_interview(interview_id, current_applicant)
    job = await JobRepository.get_by_id(app.get("job_id"), include_deleted=True) or {}
    company = await CompanyRepository.get_by_id(app.get("company_id")) or {}
    return Response(content=calendar_file.interview_ics(interview, job.get("title") or "Vị trí tuyển dụng", company.get("name") or "Công ty"),
                    media_type="text/calendar; charset=utf-8", headers={"Content-Disposition": 'attachment; filename="phong-van.ics"'})


# ---------------------------------------------------------------- invitations from talent discovery

class InvitationReply(BaseModel):
    action: Literal["allow_contact", "decline"]
    share_cv: bool = Field(default=False, description="Cho công ty xem CV chính")


@router.get("/invitations")
async def my_invitations(current_applicant: CurrentUser = Depends(require_applicant)):
    """Employers who invited me to apply. It was one notification among others, with no answer."""
    from app.repositories.user_interactions_repository import TalentPoolRepository
    records = await TalentPoolRepository.find_many({"applicant_user_id": current_applicant.id, "invitations.0": {"$exists": True}}, limit=0)
    rows = [(r, i) for r in records for i in r.get("invitations") or []]
    job_ids = {i["job_id"] for _, i in rows if ObjectId.is_valid(i.get("job_id") or "")}
    company_ids = {r["company_id"] for r, _ in rows if ObjectId.is_valid(r.get("company_id") or "")}
    jobs = {j["id"]: j for j in await JobRepository.find_many(
        {"_id": {"$in": [ObjectId(j) for j in job_ids]}}, projection={"title": 1, "status": 1, "salary": 1, "location": 1, "deadline": 1},
        limit=0)} if job_ids else {}
    companies = {c["id"]: c for c in await CompanyRepository.find_many(
        {"_id": {"$in": [ObjectId(c) for c in company_ids]}}, projection={"name": 1, "logo_url": 1}, limit=0)} if company_ids else {}
    applied = set(await ApplicationRepository.distinct(
        "job_id", {"applicant_user_id": current_applicant.id, "job_id": {"$in": list(job_ids)}})) if job_ids else set()
    out = []
    for record, i in rows:
        job, company = jobs.get(i.get("job_id")) or {}, companies.get(record.get("company_id")) or {}
        out.append({"job_id": i.get("job_id"), "job_title": job.get("title") or i.get("job_title"), "job_status": job.get("status"),
                    "salary": job.get("salary"), "deadline": job.get("deadline"),
                    "company_id": record.get("company_id"), "company_name": company.get("name") or "Công ty Ẩn danh",
                    "company_logo": company.get("logo_url"), "message": i.get("message"), "invited_at": i.get("invited_at"),
                    "response": (i.get("response") or {}).get("status"), "shared_cv": bool((i.get("response") or {}).get("cv_id")),
                    "has_applied": i.get("job_id") in applied})
    out.sort(key=lambda x: application_workflow.as_utc(x["invited_at"]) if x["invited_at"] else datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    return {"status": "success", "data": out}


@router.post("/invitations/{job_id}/respond")
async def answer_invitation(job_id: str, payload: InvitationReply, current_applicant: CurrentUser = Depends(require_applicant)):
    """Allow the company to see my e-mail and phone (and my main CV if I say so), or decline. The
    latest answer to a company counts: declining later takes the contact details back."""
    from app.repositories.user_interactions_repository import TalentPoolRepository
    record = await TalentPoolRepository.find_one({"applicant_user_id": current_applicant.id, "invitations.job_id": job_id})
    if not record:
        raise HTTPException(status_code=404, detail="Không tìm thấy lời mời")
    now, cv_id = datetime.now(timezone.utc), None
    if payload.action == "allow_contact":
        await data_rights.ensure_processing(current_applicant.id)
    if payload.action == "allow_contact" and payload.share_cv:
        cv = await CVRepository.find_one({"owner_user_id": current_applicant.id, "is_primary": True})
        if not cv:
            raise HTTPException(status_code=400, detail="Bạn chưa có CV chính. Hãy chọn CV chính trong Kho CV trước.")
        cv_id = cv["id"]
    status = "contact_allowed" if payload.action == "allow_contact" else "declined"
    invitation = next(i for i in record["invitations"] if i.get("job_id") == job_id)
    await TalentPoolRepository.update_custom(
        {"_id": ObjectId(record["id"]), "invitations.job_id": job_id},
        {"$set": {"invitations.$.response": {"status": status, "at": now, "cv_id": cv_id}, "updated_at": now}})
    job = await JobRepository.get_by_id(job_id, include_deleted=True) or {"company_id": record.get("company_id")}
    from app.repositories.user_repository import UserRepository
    me = await UserRepository.get_by_id(current_applicant.id) or {}
    readers = [invitation.get("invited_by_user_id"), *(job.get("assigned_hr_ids") or [])]
    await notify(await members_only(record.get("company_id"), readers) or await job_hr_ids(job),
                 "Ứng viên đồng ý cho liên hệ" if status == "contact_allowed" else "Ứng viên từ chối lời mời",
                 f"{me.get('full_name') or 'Ứng viên'}, tin '{job.get('title') or invitation.get('job_title')}'", "/hr/saved-profiles",
                 kind="success" if status == "contact_allowed" else "info",
                 sender_id=current_applicant.id, sender=NotificationActorType.APPLICANT.value, entity={"type": "job", "id": job_id})
    return {"status": "success", "message": "Đã gửi câu trả lời"}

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

class ScreeningAnswer(BaseModel):
    question: str = Field(..., max_length=200)
    answer: str = Field(default="", max_length=500)

class ApplyJobRequest(BaseModel):
    cv_document_id: Optional[str] = Field(default=None, description="Để trống nếu muốn dùng CV Mặc định (1-Click Apply)")
    cover_letter_id: Optional[str] = Field(default=None, description="ID của Thư giới thiệu (Optional)")
    answers: list[ScreeningAnswer] = Field(default=[], max_length=MAX_SCREENING_QUESTIONS)
    keep_profile: bool = Field(default=False, description="Cho công ty giữ hồ sơ 12 tháng nếu không được tuyển")


def _screening_answers(job: dict, answers: list[ScreeningAnswer]) -> list:
    """The answers in the order of the job's questions, kept with the question as the applicant read
    it: HR may change the questions later."""
    given = {a.question.strip(): a.answer.strip() for a in answers}
    out = []
    for q in job.get("screening_questions") or []:
        answer = given.get(q["question"], "")
        if q.get("kind") == "yes_no" and answer and answer not in ("yes", "no"):
            raise HTTPException(status_code=400, detail=f"Chọn Có hoặc Không cho câu: {q['question']}")
        if q.get("required", True) and not answer:
            raise HTTPException(status_code=400, detail=f"Hãy trả lời câu hỏi của nhà tuyển dụng: {q['question']}")
        if answer:
            out.append({"question": q["question"], "kind": q.get("kind") or "text", "answer": answer})
    return out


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
    current_applicant: CurrentUser = Depends(require_processing)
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
    current_applicant: CurrentUser = Depends(require_processing)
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

new_application_recipients = job_hr_ids  # the Owner(s) and the HR assigned to the job (P3 group 3)


@router.post("/jobs/{job_id}")
@limiter.limit("10/minute", key_func=user_key)
async def apply_to_job(
    request: Request,
    response: Response,
    job_id: str,
    payload: ApplyJobRequest,
    current_applicant: CurrentUser = Depends(require_processing)
):
    features = await get_applicant_plan_features(current_applicant.id)
    max_applies = features.get("max_job_applies_per_day", 10)

    apps_today = await ApplicationRepository.count_documents({
        "applicant_user_id": current_applicant.id,
        "applied_at": {"$gte": application_workflow.vn_day_start()}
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
        
    earlier = await ApplicationRepository.find_one({"applicant_user_id": current_applicant.id, "job_id": job_id})
    if earlier:
        if earlier.get("status") != ApplicationStatus.WITHDRAWN.value:
            raise HTTPException(status_code=400, detail="Bạn đã nộp hồ sơ cho vị trí này rồi!")
        if (earlier.get("reapplied_count") or 0) >= MAX_REAPPLIES:
            raise HTTPException(status_code=400, detail="Bạn đã rút hồ sơ và nộp lại vị trí này một lần nên không nộp thêm được.")

    screening_answers = _screening_answers(job, payload.answers)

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
        "extracted_skills": cv_doc.get("extracted_skills", []),
        "warning_reply": cv_doc.get("warning_reply"),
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
        "cover_letter_id": payload.cover_letter_id,
        "screening_answers": screening_answers,
        "retention": retention.choice(payload.keep_profile),
    }
    if earlier:  # sent again after a withdrawal: the same application, so HR sees one person once
        app_id, now = earlier["id"], app_record["applied_at"]
        changed = await ApplicationRepository.update_custom(
            {"_id": ObjectId(app_id), "status": ApplicationStatus.WITHDRAWN.value},
            {"$set": {**app_record, "is_viewed": False, "updated_at": now},
             "$unset": {f: "" for f in ("viewed_at", "withdrawn_at", "nudged_at", "offer_detail", "ai_interview_questions", "applicant_anonymized_at")},
             "$inc": {"reapplied_count": 1},
             "$push": {"status_history": {"from_status": ApplicationStatus.WITHDRAWN.value, "to_status": ApplicationStatus.NEW.value,
                                          "changed_by_user_id": current_applicant.id, "changed_at": now}}})
        if not changed:
            raise HTTPException(status_code=409, detail="Hồ sơ vừa thay đổi. Hãy tải lại trang.")
    else:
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
            "payload": {"job_id": job_id, "applicant_name": application_workflow.candidate_name(app_record)},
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
         "$unset": {"offer_request": ""},
         "$push": {"status_history": {"from_status": app_doc.get("status"), "to_status": ApplicationStatus.WITHDRAWN.value,
                                      "changed_by_user_id": current_applicant.id, "changed_at": now}}},
    )
    if not changed:
        raise HTTPException(status_code=409, detail="Hồ sơ này đã có kết quả hoặc đã rút, không thể rút nữa")
    from app.services.application_workflow import cancel_open_rounds
    await cancel_open_rounds(application_id, "withdrawn", app_doc, current_applicant.id)

    job = await JobRepository.get_by_id(app_doc.get("job_id"), include_deleted=True) or {}
    for hr_user_id in await new_application_recipients(job):
        await NotificationRepository.create({
            "recipient_user_id": hr_user_id,
            "recipient_type": NotificationActorType.HR_USER.value,
            "sender_id": current_applicant.id,
            "sender_type": NotificationActorType.APPLICANT.value,
            "action_type": NotificationActionType.APPLICATION_UPDATED.value,
            "title": "Ứng viên rút hồ sơ",
            "message": f"Ứng viên {application_workflow.candidate_name(app_doc)} đã rút hồ sơ khỏi vị trí '{job.get('title', '')}'",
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

async def _self_score_quota(user_id: str) -> dict:
    """Self-scores of today (Vietnam time): the plan's limit, how many were used and how many are left."""
    limit = (await get_applicant_plan_features(user_id)).get("max_self_scores_per_day", 3)
    used = await AuditRepository.count_documents({
        "actor_id": user_id,
        "action": AuditAction.APPLICANT_SELF_SCORE.value,
        "created_at": {"$gte": application_workflow.vn_day_start()}
    })
    return {"limit": limit, "used": used, "remaining": max(0, limit - used)}


@router.get("/self-score/quota")
async def get_self_score_quota(current_applicant: CurrentUser = Depends(require_applicant)):
    return await _self_score_quota(current_applicant.id)


@router.post("/self-score")
@limiter.limit("5/minute", key_func=user_key)
async def self_score_cv(
    request: Request,
    response: Response,
    payload: SelfScoreRequest,
    current_applicant: CurrentUser = Depends(require_processing)
):    
    quota = await _self_score_quota(current_applicant.id)
    if not quota["remaining"]:
        raise HTTPException(
            status_code=403, 
            detail=f"Bạn đã đạt giới hạn {quota['limit']} lần chấm điểm thử AI trong ngày. Vui lòng quay lại vào ngày mai hoặc nâng cấp gói cước."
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

    semantic_ready = await fill_missing_vectors(cv_doc, job)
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
        "semantic_partial": not semantic_ready,  # no vector: the semantic score comes from keywords only
        # Forensics findings live on the CV document, not in ai_score (COR-13)
        "fraud_analysis": (cv_doc.get("candidate_info") or {}).get("fraud_analysis") or {},
        "quota": await _self_score_quota(current_applicant.id),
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
    current_applicant: CurrentUser = Depends(require_processing)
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

async def _set_primary_cv(user_id: str, cv_id: Optional[str]) -> None:
    """The main CV: one-click apply, talent discovery and invitations use it. The profile field is
    written too because talent discovery reads it first."""
    await CVRepository.update_many({"owner_user_id": user_id, "is_primary": True}, {"is_primary": False})
    if cv_id:
        await CVRepository.update_custom({"_id": ObjectId(cv_id), "owner_user_id": user_id}, {"$set": {"is_primary": True}})
    await ApplicantProfileRepository.update_custom({"user_id": user_id}, {"$set": {"primary_cv_document_id": cv_id}})


async def _my_cv(cv_id: str, user: CurrentUser) -> dict:
    cv = await CVRepository.get_by_id(cv_id, {"owner_user_id": user.id})
    if not cv:
        raise HTTPException(status_code=404, detail="Không tìm thấy CV")
    return cv


@router.put("/library/{cv_id}/primary")
async def choose_primary_cv(cv_id: str, current_applicant: CurrentUser = Depends(require_applicant)):
    """The first CV ever uploaded stayed the main one forever."""
    await _my_cv(cv_id, current_applicant)
    await _set_primary_cv(current_applicant.id, cv_id)
    return {"status": "success", "message": "Đã chọn CV chính"}


class WarningReply(BaseModel):
    text: str = Field(..., min_length=5, max_length=1000)


@router.put("/library/{cv_id}/warning-reply")
@limiter.limit("20/hour", key_func=user_key)
async def answer_cv_warning(request: Request, response: Response, cv_id: str, payload: WarningReply,
                            current_applicant: CurrentUser = Depends(require_applicant)):
    """HR sees the warnings found in a CV; its owner can now answer them. The answer is shown next to
    the warning, also on the applications already sent with this CV."""
    cv = await _my_cv(cv_id, current_applicant)
    if not ((cv.get("candidate_info") or {}).get("fraud_analysis") or {}).get("detected"):
        raise HTTPException(status_code=409, detail="CV này không có cảnh báo nào")
    reply = {"text": payload.text.strip(), "at": datetime.now(timezone.utc)}
    await CVRepository.update_custom({"_id": ObjectId(cv_id)}, {"$set": {"warning_reply": reply}})
    await ApplicationRepository.update_many({"applicant_user_id": current_applicant.id, "cv_snapshot.cv_document_id": cv_id},
                                            {"cv_snapshot.warning_reply": reply})
    return {"status": "success", "message": "Đã lưu giải trình. Nhà tuyển dụng sẽ thấy nội dung này cạnh cảnh báo."}


async def _promote_after_delete(cv_record: dict, user_id: str) -> None:
    """When the main CV leaves the library, the newest one left takes its place."""
    if not cv_record.get("is_primary"):
        return
    rest = await CVRepository.find_many({"owner_user_id": user_id}, projection={"_id": 1}, sort=[("created_at", -1)], limit=1)
    await _set_primary_cv(user_id, rest[0]["id"] if rest else None)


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
        await _promote_after_delete(cv_record, current_applicant.id)
        return {"status": "success",
                "message": "Đã xóa CV khỏi thư viện. Bản đã nộp vẫn được giữ cho nhà tuyển dụng của các đơn ứng tuyển."}

    if cv_record.get("file_url"):
        await delete_file_from_cloudinary(cv_record["file_url"])
    await CVRepository.delete(cv_id, scope_filter={"owner_user_id": current_applicant.id})
    await _promote_after_delete(cv_record, current_applicant.id)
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
    ensure_valid_industries(payload.preferred_industries, "preferred_industries")
    await MatchingPreferencesRepository.delete_many({"applicant_user_id": current_applicant.id})
    
    record = payload.model_dump()
    record["applicant_user_id"] = current_applicant.id
    record["is_active"] = True
    record["created_at"] = datetime.now(timezone.utc)
    record["updated_at"] = datetime.now(timezone.utc)
    
    _id = await MatchingPreferencesRepository.create(record)
    return {"status": "success", "message": "Đã lưu mong muốn tìm việc", "id": _id}

@router.patch("/matching-preferences")
async def update_matching_preferences(
    payload: MatchingPreferencesUpdate,
    current_applicant: CurrentUser = Depends(require_applicant)
):
    existing_record = await MatchingPreferencesRepository.get_by_applicant_id(current_applicant.id)
    if not existing_record:
        raise HTTPException(status_code=404, detail="Bạn chưa lưu mong muốn tìm việc nào")
    
    update_data = payload.model_dump(exclude_unset=True)
    ensure_valid_industries(update_data.get("preferred_industries") or [], "preferred_industries")
    if not update_data:
        return {"status": "success", "message": "Không có dữ liệu mới để cập nhật"}
        
    update_data["updated_at"] = datetime.now(timezone.utc)
    
    await MatchingPreferencesRepository.update(
        doc_id=str(existing_record.get("id")),
        update_data=update_data
    )
    
    return {"status": "success", "message": "Đã lưu mong muốn tìm việc"}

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
    current_applicant: CurrentUser = Depends(require_processing)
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
    current_applicant: CurrentUser = Depends(require_processing)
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
    """Every saved job, the last one saved first (the list used to stop at 100, in no order)."""
    from app.repositories.job_repository import JobRepository
    from app.services.public_job_search import PUBLIC_JOB_PROJECTION
    saved = await SavedJobRepository.get_by_user_id(current_applicant.id)
    job_ids = [s["job_id"] for s in saved if ObjectId.is_valid(s.get("job_id") or "")]
    jobs = {j["id"]: j for j in await JobRepository.find_many(
        {"_id": {"$in": [ObjectId(i) for i in job_ids]}}, projection=PUBLIC_JOB_PROJECTION, limit=0)} if job_ids else {}
    company_ids = {j["company_id"] for j in jobs.values() if ObjectId.is_valid(j.get("company_id") or "")}
    companies = {c["id"]: c for c in await CompanyRepository.find_many(
        {"_id": {"$in": [ObjectId(i) for i in company_ids]}}, projection={"name": 1, "logo_url": 1}, limit=0,
        include_deleted=True)} if company_ids else {}
    for job in jobs.values():
        company = companies.get(job.get("company_id")) or {}
        job["company_name"], job["company_logo"] = company.get("name") or "Công ty Ẩn danh", company.get("logo_url")
    return {"status": "success", "data": [jobs[i] for i in dict.fromkeys(job_ids) if i in jobs]}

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
    from app.routers.company_router import PUBLIC_HIDDEN_FIELDS
    companies = await CompanyRepository.find_many({"_id": {"$in": [ObjectId(cid) for cid in company_ids]}},
                                                  projection=PUBLIC_HIDDEN_FIELDS, limit=0)
    order = {company_id: i for i, company_id in reversed(list(enumerate(company_ids)))}
    return {"status": "success", "data": sorted(companies, key=lambda c: order[c["id"]])}
