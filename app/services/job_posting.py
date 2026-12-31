"""H5: when the company asks for it, a new job written by a member is a draft until an Owner posts it.

The draft keeps `posting_request`: {status: pending | returned, requested_by_user_id, requested_at,
reason}. A draft always has one, and it is removed when the job is posted. Drafts are never public:
every page and job for applicants asks for the status "open".

A member's edit of a posted job waits the same way in `edit_request`: {id, status, data: only the
fields to change, requested_by_user_id, requested_at, reason}. The posted job stays as it is until an
Owner applies the edit, or saves the form that was filled with it.
"""
import html
import re
from datetime import datetime, timezone
from typing import Optional
from uuid import uuid4

from bson import ObjectId
from fastapi import HTTPException

from app.repositories.job_repository import JobRepository
from app.schemas.common_schema import JobStatus, NotificationActorType
from app.schemas.job_schema import JobCreateEnterprise
from app.services import company_workspace, job_changes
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


# ---------------------------------------------------------------- edits of a posted job

# Applicants are not misled by these, and a member must be able to reopen an expired job alone.
FREE_FIELDS = {"department_id", "is_hot", "deadline"}
EDIT_MESSAGE = "Đã gửi phần sửa cho Owner duyệt. Tin đang đăng giữ nguyên cho tới lúc đó."
_SAYS_NOTHING = (None, "", [], {}, 0, "VND", "Việt Nam", "Không yêu cầu")


def _stated(value):
    """Without the empty and implied parts that the form adds to a job saved without them."""
    if isinstance(value, dict):
        return {k: v for k, v in ((k, _stated(v)) for k, v in value.items()) if v not in _SAYS_NOTHING}
    if isinstance(value, list):
        return [v for v in map(_stated, value) if v not in _SAYS_NOTHING]
    return value


def _current(job: dict, field: str):
    """The job's value; for a job saved without this field, the default it is read with."""
    value, known = job.get(field), JobCreateEnterprise.model_fields.get(field)
    return known.default if value is None and known and not known.is_required() else value


def real_changes(job: dict, data: dict) -> dict:
    return {k: v for k, v in data.items() if _stated({k: _current(job, k)}) != _stated({k: v})}


def needs_owner(job: dict, data: dict) -> bool:
    """Whether the edit touches more than the free fields."""
    return not real_changes(job, data).keys() <= FREE_FIELDS


async def ask_edit(job_id: str, job: dict, data: dict, user, replaces: Optional[str]) -> dict:
    """`replaces`: the waiting edit the form was filled with. Without it a second edit would silently
    drop the first one."""
    waiting = job.get("edit_request")
    request = {"id": uuid4().hex, "data": real_changes(job, data), **request_by(user)}
    query = {"edit_request.id": replaces, "edit_request.status": {"$ne": "applying"}} if waiting else {"edit_request": None}
    if not await JobRepository.update_custom({"_id": ObjectId(job_id), **query}, {"$set": {"edit_request": request}}):
        raise HTTPException(status_code=409, detail="Tin này có phần sửa khác đang chờ duyệt. Hãy tải lại trang rồi sửa tiếp trên bản đó.")
    await notify(await job_hr_ids({"company_id": job["company_id"]}), "Phần sửa tin chờ duyệt",
                 f"{job.get('title')}. Hãy áp dụng hoặc trả lại để sửa.", f"/hr/jobs/{job_id}", kind="warning",
                 sender_id=user.id, sender=NotificationActorType.HR_USER.value, entity={"type": "job", "id": job_id})
    return {"status": "success", "pending_approval": True, "message": EDIT_MESSAGE, "rescore": "unchanged"}


async def mark_edit(job_id: str, request_id: str, before: str, after: str, reason: Optional[str] = None) -> bool:
    """One of two Owners deciding at the same time gets False."""
    return bool(await JobRepository.update_custom(
        {"_id": ObjectId(job_id), "edit_request.id": request_id, "edit_request.status": before},
        {"$set": {"edit_request.status": after, "edit_request.reason": reason}}))


async def close_edit(job_id: str, job: dict, request_id: Optional[str], user, applied: bool = True) -> None:
    """The edit is saved, given up, or settled by the Owner in the form filled with it."""
    waiting = job.get("edit_request") or {}
    if not request_id or waiting.get("id") != request_id:
        return
    if await JobRepository.update_custom({"_id": ObjectId(job_id), "edit_request.id": request_id}, {"$unset": {"edit_request": ""}}):
        title = job.get("title") or ""
        await _tell_writer(job_id, job, waiting, user, "Phần sửa tin đã được duyệt" if applied else "Phần sửa tin không được áp dụng",
                           title if applied else f"{title}: Owner giữ nguyên nội dung đang đăng.", "success" if applied else "warning")


async def return_edit(job_id: str, job: dict, reason: str, user) -> bool:
    waiting = job["edit_request"]
    if not await mark_edit(job_id, waiting["id"], "pending", "returned", reason):
        return False
    await _tell_writer(job_id, job, waiting, user, "Phần sửa tin cần sửa lại", f"{job.get('title')}: {reason}", "warning")
    return True


def _text(value) -> str:
    """Rich text as plain lines."""
    lines = html.unescape(re.sub(r"<[^>]+>", "", re.sub(r"(?i)<br[^>]*>|</(p|li|h[1-6]|div)>", "\n", str(value or "")))).split("\n")
    return "\n".join(line.strip() for line in lines if line.strip())


def _day(value) -> str:
    from app.services.application_workflow import VN_TZ
    if not isinstance(value, datetime):
        return ""
    return f"{(value if value.tzinfo else value.replace(tzinfo=timezone.utc)).astimezone(VN_TZ):%d/%m/%Y}"


def _skills(items) -> str:
    return "\n".join(f"{s.get('name')} (trọng số {s.get('weight', 0.5):g}, từ {s.get('min_years') or 0:g} năm"
                     f"{', bắt buộc' if s.get('is_knockout') else ''})" for s in items or [])


def _named(items) -> str:
    return ", ".join(f"{i.get('name')}{' (bắt buộc)' if i.get('is_knockout') else ''}" if isinstance(i, dict) else str(i) for i in items or [])


def _education(value) -> str:
    value = value or {}
    return ". ".join(filter(None, (value.get("min_level"), ", ".join(value.get("preferred_majors") or []))))


def _weights(value) -> str:
    names = (("skills_weight", "kỹ năng"), ("nlp_weight", "ngữ nghĩa"), ("experience_weight", "kinh nghiệm"), ("education_weight", "học vấn"))
    return ", ".join(f"{name} {value.get(k, 0):.0%}" for k, name in names) if value else "Theo ngành"


def _questions(items) -> str:
    return "\n".join(f"{q.get('question')}{'' if q.get('required', True) else ' (không bắt buộc)'}" for q in items or [])


def edit_changes(job: dict, data: dict) -> list:
    """[{field, before, after}] as text, for the Owner to compare."""
    shown = {"salary": lambda v: job_changes._salary({"salary": v}, "vi"), "location": lambda v: job_changes._location({"location": v}, "vi"),
             "work_mode": lambda v: job_changes._work_mode({"work_mode": v}, "vi"), "deadline": _day, "is_hot": lambda v: "Có" if v else "Không",
             "required_skills": _skills, "preferred_skills": _skills, "languages": _named, "required_certifications": _named,
             "education": _education, "score_weights": _weights, "screening_questions": _questions,
             **{f: _text for f in ("description", "requirements", "benefits", "other_info")}}
    out = []
    for field, value in real_changes(job, data).items():
        show = shown.get(field, lambda v: "" if v is None else str(getattr(v, "value", v)))
        before, after = show(_current(job, field)), show(value)
        if before == after:
            if field == "deadline":  # the same day
                continue
            after = f"{after}\n(Chỉ khác định dạng, đường dẫn hoặc chi tiết phụ)"
        out.append({"field": field, "before": before, "after": after})
    return out
