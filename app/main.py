import sys
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")
from app.core import env

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from contextlib import asynccontextmanager
import os

from slowapi.middleware import SlowAPIMiddleware
from slowapi.errors import RateLimitExceeded
from app.middleware.rate_limit import limiter, rate_limit_exceeded_handler
from app.core.errors import unhandled_exception_handler

import logging
from datetime import datetime, timezone
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from app.database.config import connect_to_mongo, close_mongo_connection
from app.routers import auth_router, cv_router, job_router, admin_router, applicant_router, company_router, company_review_router, system_router, interview_router, subscription_router
from app.routers.upload_router import router as upload_router
from app.services.nlp_engine import initialize_skill_map, refresh_system_settings
from datetime import timedelta
from app.repositories.job_repository import JobRepository
from app.services.domain.subscription_service import SubscriptionService
from app.repositories.audit_repository import AuditRepository
from app.schemas.common_schema import JobStatus

logger = logging.getLogger("verisem_cron")
scheduler = AsyncIOScheduler()

async def auto_expire_jobs():
    try:
        now = datetime.now(timezone.utc)
        modified_count = await JobRepository.update_many(
            {"status": JobStatus.OPEN.value, "deadline": {"$lt": now}},
            {"status": JobStatus.EXPIRED.value, "updated_at": now}
        )
        if modified_count > 0:
            logger.info(f"Cronjob Auto-Expire: Đã tự động đóng {modified_count} chiến dịch hết hạn.")
    except Exception as e:
        logger.error(f"Cronjob Lỗi auto_expire_jobs: {str(e)}")

async def auto_expire_stale_applications():
    # P3 (07/12): applications left "new"/"reviewing" 30 days after their job ended become "expired".
    try:
        from app.services.application_workflow import expire_stale_applications
        count = await expire_stale_applications()
        if count > 0:
            logger.info(f"Cronjob Applications: {count} đơn chưa xử lý của tin đã đóng quá 30 ngày chuyển sang 'Hết hạn'.")
    except Exception as e:
        logger.error(f"Cronjob Lỗi auto_expire_stale_applications: {str(e)}")

async def auto_downgrade_subscriptions():
    # COR-16: billing v2 keeps plans in the subscriptions collection; the old version edited the
    # v1 fields companies.subscription_tier / subscription_expires_at, which nothing reads any more.
    # An owner without an active subscription falls back to the Free plan.
    try:
        modified_count = await SubscriptionService.expire_overdue_subscriptions()
        if modified_count > 0:
            logger.info(f"Cronjob Subscriptions: {modified_count} gói đã hết hạn, chủ sở hữu quay về gói Free.")
    except Exception as e:
        logger.error(f"Cronjob Lỗi auto_downgrade_subscriptions: {str(e)}")

async def cleanup_audit_logs():
    try:
        now = datetime.now(timezone.utc)
        ninety_days_ago = now - timedelta(days=90)
        
        deleted_count = await AuditRepository.delete_many({"created_at": {"$lt": ninety_days_ago}})
        if deleted_count > 0:
            logger.info(f"Cronjob Audit Logs: Đã xóa cứng {deleted_count} bản ghi cũ hơn 90 ngày.")
    except Exception as e:
        logger.error(f"Cronjob Lỗi cleanup_audit_logs: {str(e)}")

@asynccontextmanager
async def lifespan(app: FastAPI):
    await connect_to_mongo()
    await refresh_system_settings()
    await initialize_skill_map()
    
    scheduler.add_job(auto_expire_jobs, CronTrigger(minute=0)) 
    
    scheduler.add_job(auto_downgrade_subscriptions, CronTrigger(hour=0, minute=0))
    
    scheduler.add_job(auto_expire_stale_applications, CronTrigger(hour=1, minute=0))
    
    scheduler.add_job(cleanup_audit_logs, CronTrigger(day_of_week='sun', hour=2, minute=0))
    
    scheduler.start()
    logger.info("Background Schedulers (Cronjobs) đã khởi động toàn diện.")
    
    yield
    
    scheduler.shutdown()
    await close_mongo_connection()

app = FastAPI(
    title="Verisem API",
    version="3.0.0", 
    description="Verisem (Version 3.0) - Nền tảng Quản trị Tuyển dụng và Đánh giá Ứng viên Thông minh ứng dụng Trí tuệ Nhân tạo",
    lifespan=lifespan
)

app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, rate_limit_exceeded_handler)
app.add_exception_handler(Exception, unhandled_exception_handler)  # SEC-11
app.add_middleware(SlowAPIMiddleware)

allowed_origins = [
    origin.strip()
    for origin in os.getenv("ALLOWED_ORIGINS", "http://localhost:3000").split(",")
    if origin.strip()
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(auth_router.router)
app.include_router(admin_router.router)
app.include_router(job_router.router)
app.include_router(cv_router.router)
app.include_router(applicant_router.router)
app.include_router(company_router.router)
app.include_router(company_review_router.router)
app.include_router(upload_router)
app.include_router(system_router.router)
app.include_router(interview_router.router)
app.include_router(subscription_router.router)

@app.get("/", tags=["Health Check"])
def root():
    return {"message": "Verisem API v3.0 is running smoothly!"}

@app.get("/ping", tags=["Health Check"])
def ping():
    return {"status": "ok"}