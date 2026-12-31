"""Scheduled jobs, separated from the web process (P3, Group 2).

Before: the four jobs were registered by the lifespan of the web app, so every Uvicorn worker
(and every instance after scaling out) ran each of them once more.

Now the jobs live here and normally run in their own process:

    python -m app.scheduler

The Docker image starts that process next to the web workers (scripts/start.sh), and Docker
Compose runs it as a separate service. The web app starts the scheduler itself only when
SCHEDULER_MODE=embedded (the default for a plain `uvicorn app.main:app` during development).

Each run also takes a lock in MongoDB (one document per job and minute, `scheduler_runs`), so a
job fires once per tick even if two schedulers are running by mistake.
"""
import asyncio
import logging
import os
import signal
from datetime import datetime, timedelta, timezone

import pymongo
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from pymongo.errors import DuplicateKeyError

from app.database.config import db_instance
from app.repositories.audit_repository import AuditRepository
from app.repositories.job_repository import JobRepository
from app.schemas.common_schema import JobStatus
from app.services.domain.subscription_service import SubscriptionService

logger = logging.getLogger("verisem_cron")

RUNS_COLLECTION = "scheduler_runs"  # operational lock records, kept 7 days (TTL index)
RUNS_TTL_SECONDS = 7 * 24 * 3600


def scheduler_mode() -> str:
    """embedded: the web process runs the jobs; off: a separate `python -m app.scheduler` does."""
    mode = (os.getenv("SCHEDULER_MODE") or "embedded").strip().lower()
    return mode if mode in ("embedded", "off") else "embedded"


# ---------------------------------------------------------------- the jobs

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
    # The same hourly sweep reminds the candidate and the panel of interviews within 24 hours.
    try:
        from app.services.interview_reminders import remind_interviews
        reminded = await remind_interviews()
        if reminded > 0:
            logger.info(f"Cronjob Interviews: đã nhắc {reminded} buổi phỏng vấn trong 24 giờ tới.")
    except Exception as e:
        logger.error(f"Cronjob Lỗi remind_interviews: {str(e)}")


async def auto_expire_stale_applications():
    # P3 (07/12): applications left "new"/"reviewing" 30 days after their job ended become "expired".
    try:
        from app.services.application_workflow import expire_stale_applications
        count = await expire_stale_applications()
        if count > 0:
            logger.info(f"Cronjob Applications: {count} đơn chưa xử lý của tin đã đóng quá 30 ngày chuyển sang 'Hết hạn'.")
    except Exception as e:
        logger.error(f"Cronjob Lỗi auto_expire_stale_applications: {str(e)}")
    # Applications that ended without a hire, once their retention time is over; companies that left.
    try:
        from app.services import company_closing, retention
        anonymized, closed = await retention.sweep(), await company_closing.sweep()
        if anonymized or closed:
            logger.info(f"Cronjob Applications: đã ẩn danh {anonymized} đơn hết thời hạn lưu, xử lý {closed} công ty ngừng dùng.")
    except Exception as e:
        logger.error(f"Cronjob Lỗi retention: {str(e)}")
    # The same daily sweep reminds HR, twice a week, of the applications still waiting.
    try:
        from app.services.response_time import remind_waiting_applications
        reminded = await remind_waiting_applications()
        if reminded > 0:
            logger.info(f"Cronjob Applications: đã nhắc {reminded} HR về đơn chờ lâu.")
    except Exception as e:
        logger.error(f"Cronjob Lỗi remind_waiting_applications: {str(e)}")
    # New CV versions HR never answered about.
    try:
        from app.services.cv_versions import drop_unanswered
        dropped = await drop_unanswered()
        if dropped > 0:
            logger.info(f"Cronjob Applications: đã bỏ {dropped} bản CV mới không được chọn sau 7 ngày.")
    except Exception as e:
        logger.error(f"Cronjob Lỗi drop_unanswered: {str(e)}")
    # Saved jobs closing within 2 days, for the applicants who have not applied.
    try:
        from app.services.saved_job_reminders import remind_saved_jobs
        reminded = await remind_saved_jobs()
        if reminded > 0:
            logger.info(f"Cronjob Applications: đã nhắc {reminded} ứng viên về việc đã lưu sắp hết hạn.")
    except Exception as e:
        logger.error(f"Cronjob Lỗi remind_saved_jobs: {str(e)}")
    # Probations that end within 7 days and have no result.
    try:
        from app.services.probation_reminders import remind_probations
        told = await remind_probations()
        if told > 0:
            logger.info(f"Cronjob Applications: đã nhắc HR về {told} người sắp hết thử việc.")
    except Exception as e:
        logger.error(f"Cronjob Lỗi remind_probations: {str(e)}")
    # Mondays: the new jobs that match, for the applicants who asked for the e-mail.
    try:
        from app.services.job_alerts import send_job_alerts
        alerted = await send_job_alerts()
        if alerted > 0:
            logger.info(f"Cronjob Applications: đã gửi việc phù hợp cho {alerted} ứng viên.")
    except Exception as e:
        logger.error(f"Cronjob Lỗi send_job_alerts: {str(e)}")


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
    # Yearly plans give their credits every 30 days.
    try:
        given = await SubscriptionService.grant_due_credits()
        if given > 0:
            logger.info(f"Cronjob Subscriptions: đã cấp credit của {given} kỳ 30 ngày cho các gói năm.")
    except Exception as e:
        logger.error(f"Cronjob Lỗi grant_due_credits: {str(e)}")
    # The same daily sweep tells the owners of plans about to end, or just ended.
    try:
        from app.services.plan_reminders import remind_plan_expiry
        reminded = await remind_plan_expiry()
        if reminded > 0:
            logger.info(f"Cronjob Subscriptions: đã nhắc {reminded} gói sắp hoặc vừa hết hạn.")
    except Exception as e:
        logger.error(f"Cronjob Lỗi remind_plan_expiry: {str(e)}")
    # Open jobs above the limit of a company whose paid plan has ended.
    try:
        from app.services import plan_limits
        handled = await plan_limits.sweep()
        if handled > 0:
            logger.info(f"Cronjob Subscriptions: đã báo hoặc đóng tin vượt hạn mức của {handled} công ty.")
    except Exception as e:
        logger.error(f"Cronjob Lỗi plan_limits: {str(e)}")


async def cleanup_audit_logs():
    try:
        ninety_days_ago = datetime.now(timezone.utc) - timedelta(days=90)
        deleted_count = await AuditRepository.delete_many({"created_at": {"$lt": ninety_days_ago}})
        if deleted_count > 0:
            logger.info(f"Cronjob Audit Logs: Đã xóa cứng {deleted_count} bản ghi cũ hơn 90 ngày.")
    except Exception as e:
        logger.error(f"Cronjob Lỗi cleanup_audit_logs: {str(e)}")


# name -> (function, cron fields)
JOBS = {
    "auto_expire_jobs": (auto_expire_jobs, {"minute": 0}),
    "auto_downgrade_subscriptions": (auto_downgrade_subscriptions, {"hour": 0, "minute": 0}),
    "auto_expire_stale_applications": (auto_expire_stale_applications, {"hour": 1, "minute": 0}),
    "cleanup_audit_logs": (cleanup_audit_logs, {"day_of_week": "sun", "hour": 2, "minute": 0}),
}


# ---------------------------------------------------------------- once per tick

async def claim_run(name: str, now: datetime | None = None) -> bool:
    """True for the first scheduler that claims this job for the current minute."""
    now = now or datetime.now(timezone.utc)
    tick = now.replace(second=0, microsecond=0)
    try:
        await db_instance.db[RUNS_COLLECTION].insert_one(
            {"_id": f"{name}:{tick.isoformat()}", "job": name, "created_at": now, "pid": os.getpid()})
        return True
    except DuplicateKeyError:
        return False


def locked(name: str, func):
    async def run_once():
        if await claim_run(name):
            await func()
        else:
            logger.info("Cronjob %s: already run by another scheduler for this tick", name)
    run_once.__name__ = f"locked_{name}"
    return run_once


async def ensure_indexes() -> None:
    await db_instance.db[RUNS_COLLECTION].create_index(
        [("created_at", pymongo.ASCENDING)], expireAfterSeconds=RUNS_TTL_SECONDS, name="ttl_7_days_scheduler_runs")


def build_scheduler() -> AsyncIOScheduler:
    scheduler = AsyncIOScheduler(timezone="UTC")
    for name, (func, cron) in JOBS.items():
        scheduler.add_job(locked(name, func), CronTrigger(timezone="UTC", **cron), id=name, name=name,
                          coalesce=True, max_instances=1)
    return scheduler


# ---------------------------------------------------------------- standalone process

async def main() -> None:
    from app.database.config import close_mongo_connection, connect_to_mongo

    # The jobs need neither the AI engine nor the system settings, so this process stays small
    # (about 65 MB, against about 200 MB for a web worker).
    await connect_to_mongo()
    await ensure_indexes()
    scheduler = build_scheduler()
    scheduler.start()
    logger.info("Scheduler process started: %s", ", ".join(JOBS))

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError):  # Windows: Ctrl+C raises KeyboardInterrupt instead
            pass
    try:
        await stop.wait()
    finally:
        scheduler.shutdown(wait=False)
        await close_mongo_connection()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
