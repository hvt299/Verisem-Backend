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

import asyncio
import logging

from app.database.config import connect_to_mongo, close_mongo_connection
from app.routers import auth_router, cv_router, job_router, admin_router, applicant_router, company_router, company_workspace_router, company_review_router, system_router, interview_router, search_router, subscription_router
from app.routers.upload_router import router as upload_router
from app.routers.file_router import router as file_router
from app.core.file_links import PrivateFileLinkMiddleware
from app.services.nlp_engine import initialize_skill_map, refresh_system_settings
from app.services import config_sync
from app import scheduler as cron

logger = logging.getLogger("verisem")


@asynccontextmanager
async def lifespan(app: FastAPI):
    await connect_to_mongo()
    await refresh_system_settings()
    await initialize_skill_map()
    await config_sync.remember_current_versions()
    # Several workers each keep a copy of the settings and the skill map: reload when another changes them.
    watcher = asyncio.create_task(config_sync.watch_config_versions())

    # P3 Group 2: the cron jobs normally run in their own process (python -m app.scheduler, started by
    # scripts/start.sh or by Docker Compose). Only a single-process setup runs them here.
    scheduler = None
    if cron.scheduler_mode() == "embedded":
        await cron.ensure_indexes()
        scheduler = cron.build_scheduler()
        scheduler.start()
        logger.info("Cron jobs run inside the web process (SCHEDULER_MODE=embedded).")

    yield

    watcher.cancel()
    if scheduler:
        scheduler.shutdown(wait=False)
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
# SEC-06: private file URLs in JSON responses become short-lived /api/v1/files/view links.
app.add_middleware(PrivateFileLinkMiddleware)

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
    expose_headers=["Content-Disposition", "X-Failed-Files"],  # read by the web app after a download
)

app.include_router(auth_router.router)
app.include_router(admin_router.router)
app.include_router(job_router.router)
app.include_router(cv_router.router)
app.include_router(applicant_router.router)
app.include_router(company_workspace_router.router)
app.include_router(company_router.router)
app.include_router(company_review_router.router)
app.include_router(upload_router)
app.include_router(file_router)
app.include_router(system_router.router)
app.include_router(search_router.router)
app.include_router(interview_router.router)
app.include_router(subscription_router.router)

@app.get("/", tags=["Health Check"])
def root():
    return {"message": "Verisem API v3.0 is running smoothly!"}

@app.get("/ping", tags=["Health Check"])
def ping():
    return {"status": "ok"}