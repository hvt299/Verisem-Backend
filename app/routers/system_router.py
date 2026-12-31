from fastapi import APIRouter, Query, Request, Response
from app.middleware.rate_limit import limiter
from typing import Literal, Optional
import re
from bson import ObjectId

from app.repositories.administrative_unit_repository import AdministrativeUnitRepository
from app.repositories.skill_repository import SkillRepository
from app.repositories.language_repository import LanguageRepository
from app.repositories.certification_repository import CertificationRepository
from app.schemas.common_schema import AdminLevel, UserRole, CompanyStatus, JobStatus, ApplicationStatus

from app.repositories.user_repository import UserRepository
from app.repositories.company_repository import CompanyRepository
from app.repositories.job_repository import JobRepository
from app.repositories.application_repository import ApplicationRepository
from app.repositories.report_repository import ReportRepository
from app.repositories.support_ticket_repository import SupportTicketRepository
from app.schemas.blog_schema import BlogCategory
from app.services import blog
from app.schemas.report_schema import ReportCreate
from app.schemas.support_ticket_schema import SupportTicketCreate
from app.schemas.common_schema import TicketStatus
from fastapi import HTTPException
from datetime import datetime, timezone

from app.services.nlp_engine import GLOBAL_SYSTEM_SETTINGS
from app.services.notify import notify_admins

router = APIRouter(prefix="/api/v1/system", tags=["System & Master Data"])

from app.core.security import get_current_user, get_current_user_optional, CurrentUser
from fastapi import Depends


@router.post("/reports")
@limiter.limit("5/hour")
async def submit_report(request: Request, response: Response, payload: ReportCreate,
                        current_user: Optional[CurrentUser] = Depends(get_current_user_optional)):
    """Report a job or a company (P3, decided 06/12: the backend existed without any screen).
    The status always starts at "pending" and the reporter comes from the session, not the body;
    the target must exist; the same reporter cannot report the same target twice while pending."""
    from app.schemas.common_schema import ReportStatus, ReportTargetType
    record = payload.model_dump()
    target_type, target_id = record["target_type"], record.get("target_id")
    if target_type in (ReportTargetType.JOB.value, ReportTargetType.COMPANY.value):
        repo = JobRepository if target_type == ReportTargetType.JOB.value else CompanyRepository
        target = await repo.get_by_id(target_id) if ObjectId.is_valid(target_id or "") else None
        if not target:
            raise HTTPException(status_code=404, detail="Không tìm thấy nội dung cần báo cáo")
    elif target_type == ReportTargetType.REVIEW.value:
        from app.repositories.user_interactions_repository import CompanyReviewRepository
        if not (ObjectId.is_valid(target_id or "") and await CompanyReviewRepository.get_by_id(target_id)):
            raise HTTPException(status_code=404, detail="Không tìm thấy nội dung cần báo cáo")
    reporter = {"reporter_user_id": current_user.id} if current_user else {"reporter_email": record["reporter_email"]}
    if await ReportRepository.find_one({"target_type": target_type, "target_id": target_id,
                                        "status": ReportStatus.PENDING.value, **reporter}):
        raise HTTPException(status_code=409, detail="Bạn đã báo cáo nội dung này, chúng tôi đang xem xét")
    now = datetime.now(timezone.utc)
    record.update({"reporter_user_id": current_user.id if current_user else None,
                   "status": ReportStatus.PENDING.value, "created_at": now, "updated_at": now})

    _id = await ReportRepository.create(record)
    await notify_admins("Báo cáo vi phạm mới", f"{record['reason']}: {record['description'][:150]}", "/admin/reports",
                        entity={"type": "report", "id": _id})
    return {"status": "success", "message": "Cảm ơn bạn đã báo cáo. Chúng tôi sẽ xem xét và xử lý sớm nhất có thể."}

from app.core.security import get_current_user, get_current_user_optional, CurrentUser
from fastapi import Depends
import uuid

@router.post("/support-tickets")
@limiter.limit("5/hour")
async def submit_support_ticket(
    request: Request,
    response: Response,
    payload: SupportTicketCreate,
    current_user: Optional[CurrentUser] = Depends(get_current_user_optional)
):
    record = payload.model_dump()
    
    # If user is authenticated, override user_id to prevent frontend spoofing
    if current_user:
        record["user_id"] = current_user.id
        
    record["status"] = TicketStatus.OPEN.value
    record["created_at"] = datetime.now(timezone.utc)
    record["updated_at"] = datetime.now(timezone.utc)
    
    # Generate unique ticket number: ATS-{timestamp}-{random_hex}
    timestamp_hex = hex(int(datetime.now().timestamp()))[2:].upper()
    random_hex = str(uuid.uuid4())[:4].upper()
    record["ticket_number"] = f"ATS-{timestamp_hex}-{random_hex}"
    
    _id = await SupportTicketRepository.create(record)
    await notify_admins("Yêu cầu hỗ trợ mới", f"{record['full_name']}: {record['subject']}", "/admin/support-tickets",
                        entity={"type": "support_ticket", "id": _id})
    return {
        "status": "success", 
        "message": "Gửi yêu cầu hỗ trợ thành công. Chúng tôi sẽ phản hồi qua email của bạn sớm nhất.",
        "data": {
            "ticket_number": record["ticket_number"]
        }
    }

@router.get("/support-tickets/mine")
async def my_support_tickets(current_user: CurrentUser = Depends(get_current_user)):
    """What I asked and the answer (sent by e-mail only, before). Admin notes stay internal."""
    tickets = await SupportTicketRepository.find_many(
        {"user_id": current_user.id},
        projection={"ticket_number": 1, "category": 1, "subject": 1, "description": 1, "status": 1, "reply_message": 1,
                    "last_replied_at": 1, "created_at": 1}, sort=[("created_at", -1)], limit=50)
    return {"status": "success", "data": tickets}


@router.get("/reports/mine")
async def my_reports(current_user: CurrentUser = Depends(get_current_user)):
    reports = await ReportRepository.find_many(
        {"reporter_user_id": current_user.id},
        projection={"target_type": 1, "reason": 1, "description": 1, "status": 1, "created_at": 1, "resolved_at": 1},
        sort=[("created_at", -1)], limit=50)
    return {"status": "success", "data": reports}

@router.get("/sitemap")
async def public_pages():
    """B4: every public page a search engine may read, for the web app's sitemap.xml."""
    from app.database.config import Collections, get_db
    db = get_db()

    def row(doc: dict, key: str = "_id") -> dict:
        return {"id": str(doc[key]), "updated_at": doc.get("updated_at") or doc.get("created_at")}
    dates = {"created_at": 1, "updated_at": 1}
    companies = await db[Collections.COMPANIES].find({"status": CompanyStatus.VERIFIED.value, "deleted_at": None}, dates).to_list(None)
    jobs = await db[Collections.JOBS].find(
        {"status": JobStatus.OPEN.value, "deleted_at": None, "company_id": {"$in": [str(c["_id"]) for c in companies]},
         "$or": [{"deadline": None}, {"deadline": {"$gte": datetime.now(timezone.utc)}}]}, dates).sort("created_at", -1).to_list(20000)
    posts = await db[Collections.BLOG_POSTS].find(blog.state_query("published"), {**dates, "slug": 1}).to_list(None)
    return {"status": "success", "data": {"jobs": [row(j) for j in jobs], "companies": [row(c) for c in companies],
                                          "posts": [row(p, "slug") for p in posts if p.get("slug")]}}


@router.get("/blogs")
async def get_public_blogs(
    q: Optional[str] = Query(None, max_length=100),
    category: Optional[BlogCategory] = None,
    audience: Optional[Literal["applicant", "hr"]] = None,
    tag: Optional[str] = Query(None, max_length=40),
    sort: Literal["latest", "popular"] = "latest",
    page: int = Query(1, ge=1),
    limit: int = Query(12, ge=1, le=50),
):
    return {"status": "success", **await blog.public_list(q, category.value if category else None, audience, tag, sort, page, limit)}

@router.get("/blogs/{slug}")
async def get_blog_detail(slug: str, request: Request, track: bool = Query(True, description="false: không tính lượt xem (máy chủ web đọc để làm thẻ chia sẻ)")):
    return {"status": "success", "data": await blog.public_detail(slug, request, track)}

@router.get("/locations")
async def get_locations():
    from app.database.config import db_instance
    import json

    redis = db_instance.redis
    cache_key = "cache:system:locations"
    if redis:
        try:
            cached = await redis.get(cache_key)
            if cached:
                return json.loads(cached)
        except Exception:
            pass

    query = {"level": AdminLevel.PROVINCE.value}
    locations = await AdministrativeUnitRepository.find_many(query, limit=200)
    
    result = []
    for loc in locations:
        result.append({
            "id": loc.get("id"),
            "code": loc.get("code"),
            "name": loc.get("name"),
            "version": loc.get("version", "old")
        })
        
    result.sort(key=lambda x: x.get("name", ""))

    if redis and result:
        try:
            await redis.set(cache_key, json.dumps(result), ex=86400)
        except Exception:
            pass

    return result

@router.get("/languages")
async def search_languages(q: Optional[str] = Query(None), limit: int = Query(50)):
    query = {}
    if q and q.strip():
        regex_pattern = re.compile(f".*{re.escape(q.strip())}.*", re.IGNORECASE)
        query["$or"] = [
            {"canonical_name": regex_pattern},
            {"aliases": regex_pattern}
        ]
    docs = await LanguageRepository.find_many(query, limit=limit)
    result = []
    for d in docs:
        result.append(d)
    return result

@router.get("/certifications")
async def search_certifications(q: Optional[str] = Query(None), limit: int = Query(50)):
    query = {}
    if q and q.strip():
        regex_pattern = re.compile(f".*{re.escape(q.strip())}.*", re.IGNORECASE)
        query["$or"] = [
            {"canonical_name": regex_pattern},
            {"aliases": regex_pattern}
        ]
    docs = await CertificationRepository.find_many(query, limit=limit)
    result = []
    for d in docs:
        result.append(d)
    return result

@router.get("/skills")
async def search_skills(
    q: Optional[str] = Query(None, description="Từ khóa tìm kiếm kỹ năng"),
    industry: Optional[str] = Query(None, description="Lọc theo ngành nghề (Cross-filtering)"),
    limit: int = Query(50, description="Giới hạn số kết quả")
):
    query = {}
    conditions = []
    
    if q and q.strip():
        regex_pattern = re.compile(f".*{re.escape(q.strip())}.*", re.IGNORECASE)
        conditions.append({
            "$or": [
                {"canonical_name": {"$regex": regex_pattern}},
                {"aliases": {"$regex": regex_pattern}}
            ]
        })
        
    if industry and industry.strip():
        conditions.append({"industry": industry})
        
    if conditions:
        query["$and"] = conditions
        
    skills = await SkillRepository.find_many(query, limit=limit)
    return skills

@router.get("/locations/names")
async def get_location_names(
    districts: str = Query("", max_length=2000, description="Mã quận, huyện (địa giới trước 1/7/2025), cách nhau bằng dấu phẩy"),
    wards: str = Query("", max_length=2000, description="Mã phường, xã (địa giới hiện nay), cách nhau bằng dấu phẩy"),
):
    """Names of areas known only by their code, for example from the address of a shared search page.
    Old and new units reuse the same codes, so each list is looked up in its own version."""
    async def named(codes: str, level: str, version: str) -> list:
        wanted = [c.strip() for c in codes.split(",") if c.strip()][:100]
        if not wanted:
            return []
        units = await AdministrativeUnitRepository.find_many(
            {"code": {"$in": wanted}, "level": level, "version": version}, limit=100)
        return [{"code": u.get("code"), "name": u.get("name"), "parent_code": u.get("parent_code"), "version": version} for u in units]

    return {
        "districts": await named(districts, AdminLevel.DISTRICT.value, "old"),
        "wards": await named(wards, AdminLevel.WARD.value, "new"),
    }

@router.get("/locations/{parent_code}/children")
async def get_sub_locations(parent_code: str):
    query = {"parent_code": parent_code}
    locations = await AdministrativeUnitRepository.find_many(query, limit=500)
    
    result = []
    for loc in locations:
        result.append({
            "id": loc.get("id"),
            "code": loc.get("code"),
            "name": loc.get("name"),
            "parent_code": loc.get("parent_code"),
            "version": loc.get("version", "old")
        })
        
    result.sort(key=lambda x: x.get("name", ""))
    return result

@router.get("/statistics")
async def get_system_statistics():
    total_candidates = await UserRepository.count_documents({"role": UserRole.APPLICANT.value, "deleted_at": None})
    total_companies = await CompanyRepository.count_documents({"status": CompanyStatus.VERIFIED.value, "deleted_at": None})
    total_jobs = await JobRepository.count_documents({"status": JobStatus.OPEN.value, "deleted_at": None})
    
    success_rate = 0
    
    if total_jobs > 0:
        jobs_with_hq_cvs = await ApplicationRepository.distinct("job_id", {"ai_score.total_score": {"$gte": 50}})
        rate_quality = (len(jobs_with_hq_cvs) / total_jobs) * 100
        
        total_apps = await ApplicationRepository.count_documents({})
        rate_conversion = 0
        if total_apps > 0:
            success_apps = await ApplicationRepository.count_documents({
                "status": {"$in": [ApplicationStatus.INTERVIEW.value, ApplicationStatus.OFFERED.value, ApplicationStatus.HIRED.value]}
            })
            rate_conversion = (success_apps / total_apps) * 100
            
        success_rate = round((rate_quality + rate_conversion) / 2)
        success_rate = min(100, max(0, success_rate))

    return {
        "total_candidates": total_candidates,
        "total_companies": total_companies,
        "total_jobs": total_jobs,
        "success_rate": success_rate
    }

@router.get("/config/industry-weights")
async def get_industry_weights():
    weights = GLOBAL_SYSTEM_SETTINGS.get("industry_weights", {})
    return {"status": "success", "data": weights}