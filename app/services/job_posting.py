"""H5: when the company asks for it, a new job written by a member is a draft until an Owner posts it.

The draft keeps `posting_request`: {status: pending | returned, requested_by_user_id, requested_at,
reason}. A draft always has one, and it is removed when the job is posted. Drafts are never public:
every page and job for applicants asks for the status "open".
"""
from datetime import datetime, timezone

from bson import ObjectId

from app.repositories.job_repository import JobRepository
from app.schemas.common_schema import JobStatus, NotificationActorType
from app.services import company_workspace
from app.services.notify import job_hr_ids, members_only, notify

WAITING_MESSAGE = "Đã gửi tin cho Owner duyệt. Ứng viên chưa thấy tin này."


def request_by(user) -> dict:
    return {"status": "pending", "requested_by_user_id": user.id, "requested_at": datetime.now(timezone.utc), "reason": None}


async def tell_owners(job_id: str, job: dict, user) -> None:
    await notify(await job_hr_ids({"company_id": job["company_id"]}), "Tin tuyển dụng chờ duyệt",
                 f"{job.get('title')}. Hãy đăng tin hoặc trả lại để sửa.", f"/hr/jobs/{job_id}", kind="warning",
                 sender_id=user.id, sender=NotificationActorType.HR_USER.value, entity={"type": "job", "id": job_id})


async def ask_again(job_id: str, job: dict, user) -> bool:
    """The member corrected a returned draft: it waits for the Owner again."""
    if (job.get("posting_request") or {}).get("status") != "returned" or not await company_workspace.job_needs_approval(user):
        return False
    if not await JobRepository.update_custom({"_id": ObjectId(job_id), "status": JobStatus.DRAFT.value, "posting_request.status": "returned"},
                                             {"$set": {"posting_request": request_by(user)}}):
        return False
    await tell_owners(job_id, job, user)
    return True


async def give_back(job_id: str, job: dict, reason: str, user) -> bool:
    """False when somebody else posted or returned the draft in the meantime."""
    waiting = job["posting_request"]
    if not await JobRepository.update_custom(
            {"_id": ObjectId(job_id), "posting_request.status": "pending", "posting_request.requested_at": waiting["requested_at"]},
            {"$set": {"posting_request.status": "returned", "posting_request.reason": reason}}):
        return False
    await _tell_writer(job_id, job, waiting, user, "Tin tuyển dụng cần sửa lại", f"{job.get('title')}: {reason}", "warning")
    return True


async def tell_posted(job_id: str, job: dict, user) -> None:
    await _tell_writer(job_id, job, job["posting_request"], user, "Tin tuyển dụng đã được đăng", job.get("title") or "", "success")


async def _tell_writer(job_id: str, job: dict, waiting: dict, user, title: str, message: str, kind: str) -> None:
    await notify(await members_only(job.get("company_id"), [waiting.get("requested_by_user_id")]), title, message,
                 f"/hr/jobs/{job_id}", kind=kind, sender_id=user.id, sender=NotificationActorType.HR_USER.value,
                 entity={"type": "job", "id": job_id})
