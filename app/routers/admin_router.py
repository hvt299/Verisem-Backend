from datetime import datetime
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Body, Query, BackgroundTasks, UploadFile, File
from pydantic import BaseModel, Field, EmailStr

from app.core.security import CurrentUser, require_admin
from app.schemas.common_schema import UserRole, ReportStatus, TicketStatus
from app.schemas.company_schema import CompanyVerifyAction
from app.schemas.subscription_plan_schema import SubscriptionPlanCreate, SubscriptionPlanUpdate
from app.schemas.skill_schema import SkillCreate, SkillUpdate
from app.schemas.administrative_unit_schema import AdministrativeUnitCreate
from app.schemas.report_schema import ReportResolve
from app.schemas.support_ticket_schema import SupportTicketResolve
from app.schemas.blog_schema import BlogAction, BlogCategory, BlogSave

from app.services import blog, plan_quotes, refunds
from bson import ObjectId
from app.database.config import Collections, get_db
from app.services.analytics_service import AnalyticsService
from app.services.domain.admin_service import AdminService
from app.repositories.administrative_unit_repository import AdministrativeUnitRepository

router = APIRouter(prefix="/api/v1/admin", tags=["Admin"])

# ---------------------------------------------------------------------
# DTOs
# ---------------------------------------------------------------------
class BootstrapRequest(BaseModel):
    secret: str = Field(..., description="Mã bảo mật lấy từ biến môi trường")
    email: EmailStr = Field(..., description="Email của tài khoản cần thăng cấp Admin")

class UpdateRoleRequest(BaseModel):
    role: UserRole = Field(..., description="Phân quyền mới")

class UpdateUserStatusRequest(BaseModel):
    is_active: bool = Field(..., description="Trạng thái khóa/mở khóa tài khoản")

class TogglePlanStatusRequest(BaseModel):
    is_active: bool = Field(..., description="Trạng thái Ẩn/Hiện gói cước")

class GrantPlanRequest(BaseModel):
    email: EmailStr = Field(..., description="Email của HR (cấp cho cả công ty) hoặc Ứng viên")
    plan_code: str = Field(..., description="Mã gói cước cần cấp")
    days: Optional[int] = Field(default=None, ge=0, description="Số ngày sử dụng. Để trống = theo chu kỳ của gói, 0 = vĩnh viễn")
    note: Optional[str] = Field(default=None, description="Lý do cấp gói (VD: tặng khách, bù sự cố)")

class SystemSettingsUpdate(BaseModel):
    industry_weights: Optional[dict] = None
    action_costs: Optional[dict] = None
    payment_config: Optional[dict] = None

class AdministrativeUnitUpdate(BaseModel):
    name: Optional[str] = None
    parent_code: Optional[str] = None
    version: Optional[str] = None

# ==========================================
# SYSTEM BOOTSTRAP
# ==========================================
@router.post("/bootstrap")
async def bootstrap_admin(payload: BootstrapRequest):
    raise HTTPException(
        status_code=410, 
        detail="API Bootstrap đã bị vô hiệu hóa vĩnh viễn trên môi trường Production để đảm bảo an toàn hệ thống."
    )

# ==========================================
# SYSTEM HEALTH
# ==========================================
from app.database.config import db_instance
import os
import time
import httpx

_health_cache = None
_health_cache_timestamp = 0
HEALTH_CACHE_TTL_SECONDS = 300  # 5 minutes TTL to avoid Gemini/BGE-M3 rate limits (429/503)

@router.get("/system-health")
async def get_system_health(current_admin: CurrentUser = Depends(require_admin)):
    global _health_cache, _health_cache_timestamp

    now = time.time()
    
    # 1. Fast local checks (MongoDB & Redis always checked in real-time)
    mongodb_status = "Không phản hồi"
    try:
        if db_instance.db is not None:
            await db_instance.db.command("ping")
            mongodb_status = "Hoạt động"
    except Exception:
        mongodb_status = "Mất kết nối"

    redis_status = "Bỏ qua"
    try:
        if db_instance.redis is not None:
            await db_instance.redis.ping()
            redis_status = "Hoạt động"
        else:
            redis_status = "Hoạt động (Local)"
    except Exception:
        redis_status = "Mất kết nối"

    # If external AI services were checked within TTL, reuse cached AI statuses
    if _health_cache and (now - _health_cache_timestamp < HEALTH_CACHE_TTL_SECONDS):
        cached_result = dict(_health_cache)
        cached_result["mongodb"] = mongodb_status
        cached_result["redis"] = redis_status
        return cached_result

    # 2. Check external AI services (Cached for 5 minutes)
    health = {
        "fastapi": "Hoạt động",
        "mongodb": mongodb_status,
        "redis": redis_status,
        "gemini_3_6": "Không phản hồi",
        "gemini_3_1_lite": "Không phản hồi",
        "gemini_2_5": "Không phản hồi",
        "bgem3": "Không phản hồi"
    }

    gemini_key = os.getenv("GEMINI_API_KEY")
    if gemini_key:
        try:
            # Use lightweight metadata endpoint (GET /models/{model}) instead of POST generateContent
            # This completely avoids consuming generate_content quota and prevents 429/503 errors!
            async with httpx.AsyncClient(timeout=4.0) as client:
                for model_key, model_name in [
                    ("gemini_3_6", "gemini-3.6-flash"),
                    ("gemini_3_1_lite", "gemini-3.1-flash-lite"),
                    ("gemini_2_5", "gemini-2.5-flash")
                ]:
                    try:
                        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}?key={gemini_key}"
                        res = await client.get(url)
                        if res.status_code == 200:
                            health[model_key] = "Hoạt động"
                        elif res.status_code == 429:
                            health[model_key] = "Giới hạn Quota (429)"
                        elif res.status_code == 503:
                            health[model_key] = "Bảo trì (503)"
                        else:
                            health[model_key] = f"Lỗi {res.status_code}"
                    except Exception:
                        health[model_key] = "Mất kết nối"
        except Exception:
            pass
    else:
        health["gemini_3_6"] = "Thiếu API Key"
        health["gemini_3_1_lite"] = "Thiếu API Key"
        health["gemini_2_5"] = "Thiếu API Key"

    # 3. Check BGE-M3 (Colab/Ngrok)
    colab_url = os.getenv("COLAB_API_URL")
    if colab_url:
        try:
            async with httpx.AsyncClient(timeout=3.0) as client:
                resp = await client.get(
                    colab_url,
                    headers={"ngrok-skip-browser-warning": "true"}
                )
                if resp.status_code in [200, 405]:
                    health["bgem3"] = "Hoạt động"
                elif resp.status_code == 429:
                    health["bgem3"] = "Quá tải (429)"
                else:
                    health["bgem3"] = f"Lỗi {resp.status_code}"
        except Exception:
            health["bgem3"] = "Mất kết nối"
    else:
        health["bgem3"] = "Chưa cấu hình URL"

    _health_cache = dict(health)
    _health_cache_timestamp = now
    return health

# ==========================================
# USER & ROLE MANAGEMENT
# ==========================================
@router.get("/users", dependencies=[Depends(require_admin)])
async def list_users(role: Optional[str] = Query(None, description="Lọc theo role"), search: Optional[str] = Query(None, description="Tìm theo email hoặc họ tên")):
    return await AdminService.list_users(role=role, search=search)

@router.patch("/users/{user_id}/role")
async def update_user_role(user_id: str, payload: UpdateRoleRequest, current_admin: CurrentUser = Depends(require_admin)):
    return await AdminService.update_user_role(user_id, payload, current_admin)

@router.patch("/users/{user_id}/status")
async def update_user_status(user_id: str, payload: UpdateUserStatusRequest, current_admin: CurrentUser = Depends(require_admin)):
    return await AdminService.update_user_status(user_id, payload, current_admin)

# ==========================================
# COMPANY MANAGEMENT & KYC
# ==========================================
@router.get("/companies", dependencies=[Depends(require_admin)])
async def list_companies(status: Optional[str] = None):
    companies = await AdminService.list_companies(status)
    for comp in companies:
        if "current_plan_id" in comp and comp["current_plan_id"] is not None:
            comp["current_plan_id"] = str(comp["current_plan_id"])
    return companies

@router.patch("/companies/{company_id}/verify")
async def verify_company(
    company_id: str, 
    action: CompanyVerifyAction,
    current_admin: CurrentUser = Depends(require_admin)
):
    return await AdminService.verify_company(company_id, action, current_admin)

@router.patch("/companies/{company_id}")
async def admin_update_company(
    company_id: str,
    update_data: dict = Body(...),
    current_admin: CurrentUser = Depends(require_admin)
):
    return await AdminService.admin_update_company(company_id, update_data, current_admin)

# ==========================================
# AUDIT LOGS
# ==========================================
@router.get("/audit-logs", dependencies=[Depends(require_admin)])
async def get_audit_logs(
    page: int = Query(1, ge=1, description="Trang hiện tại"),
    page_size: int = Query(20, ge=1, le=100, description="Số lượng record mỗi trang"),
    action: Optional[str] = Query(None, description="Lọc theo loại hành động"),
    actor_id: Optional[str] = Query(None, description="Lọc theo ID người thực hiện"),
    start_date: Optional[datetime] = Query(None, description="Từ ngày"),
    end_date: Optional[datetime] = Query(None, description="Đến ngày")
):
    return await AdminService.get_audit_logs(page, page_size, action, actor_id, start_date, end_date)

# ==========================================
# ANALYTICS & METRICS
# ==========================================
@router.get("/dashboard/metrics", dependencies=[Depends(require_admin)])
async def get_admin_dashboard(days: int = Query(30, ge=7, le=9999, description="Số ngày tính người dùng, tin, CV mới")):
    data = await AnalyticsService.get_admin_dashboard_metrics(days)
    return {"status": "success", "data": data}

@router.get("/analytics", dependencies=[Depends(require_admin)])
async def get_admin_analytics(days: int = Query(14, ge=7, le=9999, description="Số ngày cần xem")):
    data = await AnalyticsService.get_admin_system_analytics(days)
    return {"status": "success", "data": data}

# ==========================================
# SUBSCRIPTION & PRICING
# ==========================================
from app.repositories.subscription_plan_repository import SubscriptionPlanRepository
from app.services.domain.subscription_service import SubscriptionService

@router.get("/subscriptions/plans", dependencies=[Depends(require_admin)])
async def get_all_subscription_plans():
    plans = await SubscriptionPlanRepository.find_many({}, sort=[("created_at", -1)])
    for plan in plans:
        plan["plan_type"] = SubscriptionService.get_plan_type(plan)
        plan["credits_granted"] = SubscriptionService.get_plan_credits(plan)
    owners = {p["company_id"] for p in plans if p.get("company_id")}
    if owners:  # plans made for one company
        names = {str(c["_id"]): c.get("name") for c in await get_db()[Collections.COMPANIES].find(
            {"_id": {"$in": [ObjectId(i) for i in owners]}}, {"name": 1}).to_list(None)}
        for plan in plans:
            plan["company_name"] = names.get(plan.get("company_id"))
    return plans

@router.post("/subscriptions/plans", dependencies=[Depends(require_admin)])
async def create_subscription_plan(payload: SubscriptionPlanCreate, current_admin: CurrentUser = Depends(require_admin)):
    return await AdminService.create_subscription_plan(payload, current_admin)

@router.patch("/subscriptions/plans/{plan_id}", dependencies=[Depends(require_admin)])
async def update_subscription_plan(plan_id: str, payload: SubscriptionPlanUpdate, current_admin: CurrentUser = Depends(require_admin)):
    return await AdminService.update_subscription_plan(plan_id, payload, current_admin)

@router.patch("/subscriptions/plans/{plan_id}/status", dependencies=[Depends(require_admin)])
async def toggle_subscription_plan_status(plan_id: str, payload: TogglePlanStatusRequest, current_admin: CurrentUser = Depends(require_admin)):
    return await AdminService.toggle_subscription_plan_status(plan_id, payload, current_admin)

@router.post("/subscriptions/grant", dependencies=[Depends(require_admin)])
async def grant_subscription_plan(payload: GrantPlanRequest, current_admin: CurrentUser = Depends(require_admin)):
    return await AdminService.grant_subscription_plan(payload, current_admin)

@router.delete("/subscriptions/plans/{plan_id}", dependencies=[Depends(require_admin)])
async def delete_subscription_plan(plan_id: str, current_admin: CurrentUser = Depends(require_admin)):
    result = await SubscriptionPlanRepository.delete(plan_id)
    if result == 0:
        raise HTTPException(status_code=404, detail="Gói cước không tồn tại")
    return {"status": "success", "message": "Đã xóa gói cước"}

@router.get("/plan-quotes", dependencies=[Depends(require_admin)])
async def list_plan_quotes(status: Optional[Literal["new", "offered", "accepted", "declined"]] = None):
    """Companies asking for a plan of their own."""
    return {"status": "success", "data": await plan_quotes.list_all(status)}


@router.post("/plan-quotes/{quote_id}/offer")
async def offer_plan(quote_id: str, payload: plan_quotes.QuoteOffer, background_tasks: BackgroundTasks, current_admin: CurrentUser = Depends(require_admin)):
    return await plan_quotes.offer(quote_id, current_admin, payload, background_tasks)


class QuoteDecline(BaseModel):
    note: str = Field(..., min_length=5, max_length=500)


@router.post("/plan-quotes/{quote_id}/decline")
async def decline_plan_quote(quote_id: str, payload: QuoteDecline, background_tasks: BackgroundTasks, current_admin: CurrentUser = Depends(require_admin)):
    return await plan_quotes.decline(quote_id, current_admin, payload.note.strip(), background_tasks)


@router.get("/orders", dependencies=[Depends(require_admin)])
async def list_orders(status: Optional[str] = None, q: Optional[str] = Query(None, max_length=40, description="Mã đơn"), page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100)):
    """Every payment order, and the money received less refunds, in total and this month."""
    return await AdminService.list_orders(status, page, page_size, q)


class OrderRefund(BaseModel):
    scope: Literal["extra", "plan"]
    amount: int = Field(..., gt=0)
    note: str = Field(default="", max_length=500)


class RefundDecline(BaseModel):
    note: str = Field(..., min_length=5, max_length=500)


@router.post("/orders/{order_code}/refund")
async def refund_order(order_code: str, payload: OrderRefund, background_tasks: BackgroundTasks, current_admin: CurrentUser = Depends(require_admin)):
    """After the money was sent back by bank transfer."""
    return await refunds.refund(order_code, current_admin, payload.scope, payload.amount, payload.note.strip(), background_tasks)


@router.post("/orders/{order_code}/refund-decline")
async def decline_refund(order_code: str, payload: RefundDecline, background_tasks: BackgroundTasks, current_admin: CurrentUser = Depends(require_admin)):
    return await refunds.decline(order_code, current_admin, payload.note.strip(), background_tasks)

# ==========================================
# SYSTEM SETTINGS & MASTER DATA
# ==========================================
@router.get("/system/settings", dependencies=[Depends(require_admin)])
async def get_system_settings():
    return await AdminService.get_system_settings()

@router.put("/system/settings", dependencies=[Depends(require_admin)])
async def update_system_settings(payload: SystemSettingsUpdate, current_admin: CurrentUser = Depends(require_admin)):
    return await AdminService.update_system_settings(payload, current_admin)

@router.post("/system/skills", dependencies=[Depends(require_admin)])
async def create_skill(payload: SkillCreate, current_admin: CurrentUser = Depends(require_admin)):
    return await AdminService.create_skill(payload, current_admin)

@router.patch("/system/skills/{skill_id}", dependencies=[Depends(require_admin)])
async def update_skill(skill_id: str, payload: SkillUpdate, current_admin: CurrentUser = Depends(require_admin)):
    return await AdminService.update_skill(skill_id, payload, current_admin)

@router.delete("/system/skills/{skill_id}", dependencies=[Depends(require_admin)])
async def delete_skill(skill_id: str, current_admin: CurrentUser = Depends(require_admin)):
    return await AdminService.delete_skill(skill_id, current_admin)

@router.post("/system/locations", dependencies=[Depends(require_admin)])
async def create_location(payload: AdministrativeUnitCreate, current_admin: CurrentUser = Depends(require_admin)):
    return await AdminService.create_location(payload, current_admin)

@router.get("/system/locations", dependencies=[Depends(require_admin)])
async def get_admin_locations():
    locations = await AdministrativeUnitRepository.find_many({}, limit=15000)
    return locations

@router.patch("/system/locations/{location_id}", dependencies=[Depends(require_admin)])
async def update_location(location_id: str, payload: AdministrativeUnitUpdate, current_admin: CurrentUser = Depends(require_admin)):
    return await AdminService.update_location(location_id, payload, current_admin)

@router.delete("/system/locations/{location_id}", dependencies=[Depends(require_admin)])
async def delete_location(location_id: str, current_admin: CurrentUser = Depends(require_admin)):
    return await AdminService.delete_location(location_id, current_admin)

# ==========================================
# MODERATION & REPORTS
# ==========================================
@router.get("/reports", dependencies=[Depends(require_admin)])
async def get_reports(status: Optional[ReportStatus] = None, target_type: Optional[str] = None):
    return await AdminService.get_reports(status.value if status else None, target_type)

@router.patch("/reports/{report_id}/resolve", dependencies=[Depends(require_admin)])
async def resolve_report(report_id: str, payload: ReportResolve, action: str = Query(..., description="Duyệt (resolve) hoặc Từ chối (reject)"), current_admin: CurrentUser = Depends(require_admin)):
    return await AdminService.resolve_report(report_id, payload, action, current_admin)

@router.patch("/moderation/jobs/{job_id}/suspend", dependencies=[Depends(require_admin)])
async def suspend_job(job_id: str, reason: str = Body(..., embed=True), current_admin: CurrentUser = Depends(require_admin)):
    return await AdminService.suspend_job(job_id, reason, current_admin)

@router.patch("/moderation/jobs/{job_id}/unlock", dependencies=[Depends(require_admin)])
async def unlock_job(job_id: str, current_admin: CurrentUser = Depends(require_admin)):
    return await AdminService.unlock_job(job_id, current_admin)

# ==========================================
# SUPPORT TICKETS
# ==========================================
@router.get("/support-tickets", dependencies=[Depends(require_admin)])
async def get_support_tickets(status: Optional[TicketStatus] = None, category: Optional[str] = None):
    return await AdminService.get_support_tickets(status.value if status else None, category)

@router.patch("/support-tickets/{ticket_id}/resolve", dependencies=[Depends(require_admin)])
async def resolve_support_ticket(ticket_id: str, payload: SupportTicketResolve, background_tasks: BackgroundTasks, current_admin: CurrentUser = Depends(require_admin)):
    return await AdminService.resolve_support_ticket(ticket_id, payload, background_tasks, current_admin)

# ==========================================
# BLOG & CONTENT
# ==========================================
BlogState = Literal["draft", "scheduled", "published", "archived", "deleted"]

@router.get("/blogs", dependencies=[Depends(require_admin)])
async def list_blog_posts(state: Optional[BlogState] = None, q: Optional[str] = Query(None, max_length=100), category: Optional[BlogCategory] = None,
                          audience: Optional[Literal["all", "applicant", "hr"]] = None, page: int = Query(1, ge=1), limit: int = Query(20, ge=1, le=100)):
    return {"status": "success", **await blog.admin_list(state, q, category.value if category else None, audience, page, limit)}

@router.post("/blogs/upload-image", dependencies=[Depends(require_admin)])
async def upload_blog_image(file: UploadFile = File(...)):
    return await blog.upload_image(file)

@router.post("/blogs/actions")
async def move_blog_posts(payload: BlogAction, current_admin: CurrentUser = Depends(require_admin)):
    """Publish now or later, back to draft, archive, delete, restore: one post or many."""
    return await blog.act(payload.ids, payload.action, payload.at, current_admin)

@router.get("/blogs/{blog_id}", dependencies=[Depends(require_admin)])
async def get_blog_post(blog_id: str):
    return {"status": "success", "data": await blog.admin_get(blog_id)}

@router.post("/blogs")
async def create_blog_post(payload: BlogSave, current_admin: CurrentUser = Depends(require_admin)):
    return {"status": "success", "data": await blog.save(None, payload, current_admin)}

@router.patch("/blogs/{blog_id}")
async def update_blog_post(blog_id: str, payload: BlogSave, current_admin: CurrentUser = Depends(require_admin)):
    return {"status": "success", "data": await blog.save(blog_id, payload, current_admin)}

# ==========================================
# SYSTEM DATA EXPLORER (Admin Bypass)
# ==========================================
from app.repositories.job_repository import JobRepository
from app.repositories.cv_repository import CVRepository

@router.delete("/jobs/{job_id}", dependencies=[Depends(require_admin)])
async def delete_job(job_id: str, current_admin: CurrentUser = Depends(require_admin)):
    result = await JobRepository.delete(job_id)
    if result == 0:
        raise HTTPException(status_code=404, detail="Job không tồn tại")
    return {"status": "success", "message": "Đã xóa Job"}

@router.delete("/cvs/{cv_id}", dependencies=[Depends(require_admin)])
async def delete_cv(cv_id: str, current_admin: CurrentUser = Depends(require_admin)):
    result = await CVRepository.delete(cv_id)
    if result == 0:
        raise HTTPException(status_code=404, detail="CV không tồn tại")
    return {"status": "success", "message": "Đã xóa CV"}


@router.get("/jobs")
async def admin_list_jobs(
    status: Optional[str] = None,
    limit: int = Query(100, le=1000),
    current_admin: CurrentUser = Depends(require_admin)
):
    query = {}
    if status:
        query["status"] = status
    
    pipeline = [
        {"$match": query},
        {"$sort": {"created_at": -1}},
        {"$limit": limit},
        {"$addFields": {"company_obj_id": {"$toObjectId": "$company_id"}}},
        {
            "$lookup": {
                "from": "companies",
                "localField": "company_obj_id",
                "foreignField": "_id",
                "as": "company_info"
            }
        },
        {"$unwind": {"path": "$company_info", "preserveNullAndEmptyArrays": True}},
        {"$addFields": {
            "company_name": "$company_info.name",
            "company_logo": "$company_info.logo_url",
            "id": {"$toString": "$_id"}
        }},
        {"$project": {"company_info": 0, "company_obj_id": 0, "_id": 0}}
    ]
    jobs = await JobRepository.aggregate_jobs(pipeline)
    return jobs

@router.get("/cvs")
async def admin_list_cvs(
    limit: int = Query(100, le=1000),
    current_admin: CurrentUser = Depends(require_admin)
):
    cvs = await CVRepository.find_many({}, sort=[("created_at", -1)], limit=limit, include_deleted=True)
    return cvs

# A second DELETE /cvs/{cv_id} used to be declared here. It was never reached (the route
# above is registered first) and would have failed: CVRepository.delete has no hard_delete.

from app.repositories.cover_letter_repository import CoverLetterRepository

@router.get("/cover-letters")
async def admin_list_cover_letters(
    limit: int = Query(100, le=1000),
    current_admin: CurrentUser = Depends(require_admin)
):
    cls = await CoverLetterRepository.find_many({}, sort=[("created_at", -1)], limit=limit, include_deleted=True)
    return cls

@router.delete("/cover-letters/{cl_id}")
async def admin_delete_cover_letter(cl_id: str, current_admin: CurrentUser = Depends(require_admin)):
    await CoverLetterRepository.delete(cl_id, hard_delete=True)
    return {"status": "success", "message": "Đã xóa Thư giới thiệu thành công"}
