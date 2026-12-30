"""H9: tell HR that a probation ends within 7 days and has no result yet.

Run by the daily application sweep of the scheduler. `onboarding.reminded_for` holds the end date it
was sent for: an extended probation, with its new date, is reminded again."""
import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

from bson import ObjectId

from app.repositories.application_repository import ApplicationRepository
from app.repositories.job_repository import JobRepository
from app.schemas.common_schema import ApplicationStatus
from app.services.application_workflow import VN_TZ, candidate_name
from app.services.notify import job_hr_ids, notify

logger = logging.getLogger(__name__)
BEFORE = timedelta(days=7)


async def remind_probations(now: Optional[datetime] = None) -> int:
    """Returns the number of probations HR was told about."""
    now = now or datetime.now(timezone.utc)
    apps = await ApplicationRepository.find_many(
        {"status": ApplicationStatus.HIRED.value, "onboarding.result": "started", "onboarding.probation_result": {"$nin": ["passed", "failed"]},
         "onboarding.probation_end": {"$gt": now - BEFORE, "$lte": now + BEFORE}},
        projection={"job_id": 1, "company_id": 1, "onboarding": 1, "cv_snapshot.candidate_info.full_name": 1, "cv_snapshot.display_name": 1}, limit=0)
    told = 0
    for app in apps:
        try:
            end = app["onboarding"]["probation_end"]
            if app["onboarding"].get("reminded_for") == end:
                continue
            await ApplicationRepository.update_custom({"_id": ObjectId(app["id"])}, {"$set": {"onboarding.reminded_for": end}})
            job = await JobRepository.get_by_id(app.get("job_id") or "", include_deleted=True) or {"company_id": app.get("company_id")}
            day = (end if end.tzinfo else end.replace(tzinfo=timezone.utc)).astimezone(VN_TZ)
            await notify(await job_hr_ids(job), "Sắp hết thử việc",
                         f"{candidate_name(app)}, {job.get('title') or 'vị trí đã tuyển'}: hết thử việc ngày {day:%d/%m/%Y}. Hãy ghi kết quả.",
                         f"/hr/jobs/{app.get('job_id')}", kind="warning", entity={"type": "application", "id": app["id"]})
            told += 1
        except Exception:
            logger.exception("Could not remind of the probation of application %s", app["id"])
    return told
