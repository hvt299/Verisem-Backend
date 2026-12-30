"""U7: people who applied hear when the salary, the place or the way of working of the job changes."""
import logging
from typing import Optional

from bson import ObjectId
from fastapi import BackgroundTasks

from app.repositories.application_repository import ApplicationRepository
from app.repositories.user_repository import UserRepository
from app.schemas.common_schema import ApplicationStatus as S, NotificationActorType, UserRole
from app.services.email_service import email_language, send_plain_email, wants_email
from app.services.notify import notify

logger = logging.getLogger(__name__)
STILL_OPEN = [S.NEW.value, S.REVIEWING.value, S.INTERVIEW.value, S.OFFERED.value]
WORK_MODES = {"vi": {"Office": "Tại văn phòng", "Hybrid": "Kết hợp", "Remote": "Từ xa"},
              "en": {"Office": "On site", "Hybrid": "Hybrid", "Remote": "Remote"}}
NAMES = {"vi": {"salary": "Lương", "location": "Địa điểm", "work_mode": "Hình thức làm việc"},
         "en": {"salary": "Salary", "location": "Place", "work_mode": "Work mode"}}


def _salary(job: dict, lang: str) -> str:
    salary = job.get("salary") or {}
    low, high, unit = salary.get("min_salary"), salary.get("max_salary"), salary.get("currency") or "VND"
    if not low and not high:
        return "Negotiable" if lang == "en" else "Thỏa thuận"
    amount = "{:,}".format if lang == "en" else lambda n: f"{n:,}".replace(",", ".")
    if low and high:
        return f"{amount(low)} - {amount(high)} {unit}"
    return (f"{'From' if lang == 'en' else 'Từ'} {amount(low)}" if low else f"{'Up to' if lang == 'en' else 'Đến'} {amount(high)}") + f" {unit}"


def _location(job: dict, lang: str) -> str:
    place = job.get("location") or {}
    parts = [place.get(k) for k in ("street_address", "ward_name", "district_name", "province_name")]
    text = ", ".join(p.strip() for p in parts if p and p.strip())
    return text or place.get("full_address_snapshot") or ("Not stated" if lang == "en" else "Chưa ghi")


def _work_mode(job: dict, lang: str) -> str:
    mode = getattr(job.get("work_mode"), "value", job.get("work_mode")) or "Office"
    return WORK_MODES[lang].get(mode, mode)


def changes(before: dict, after: dict, lang: str = "vi") -> list:
    """["Lương: 10.000.000 - 15.000.000 VND → Thỏa thuận", ...]. Compared as the applicant reads them,
    so a field saved in another shape is not a change."""
    out = []
    for key, text in (("salary", _salary), ("location", _location), ("work_mode", _work_mode)):
        old, new = text(before, lang), text(after, lang)
        if old != new:
            out.append(f"{NAMES[lang][key]}: {old} → {new}")
    return out


async def count_affected(job_id: str) -> int:
    return len(await ApplicationRepository.distinct("applicant_user_id", _affected(job_id)))


def _affected(job_id: str) -> dict:
    return {"job_id": job_id, "status": {"$in": STILL_OPEN}, "applicant_user_id": {"$ne": None}}


async def tell_applicants(before: dict, after: dict, job_id: str) -> int:
    if not changes(before, after):
        return 0
    ids = [ObjectId(i) for i in await ApplicationRepository.distinct("applicant_user_id", _affected(job_id)) if ObjectId.is_valid(i or "")]
    users = await UserRepository.find_many({"_id": {"$in": ids}, "role": UserRole.APPLICANT.value, "is_active": {"$ne": False}},
                                           limit=0) if ids else []
    title: Optional[str] = after.get("title") or before.get("title") or "Tin tuyển dụng"
    mails = BackgroundTasks()
    for user in users:
        await notify([user["id"]], "Tin bạn đã nộp vừa thay đổi", f"{title}. " + "; ".join(changes(before, after)),
                     f"/jobs/{job_id}", to=NotificationActorType.APPLICANT.value, kind="warning",
                     entity={"type": "job", "id": job_id})
        if user.get("email") and wants_email(user, "job_changes"):
            lang = email_language(user)
            en, listed = lang == "en", "\n".join(f"- {c}" for c in changes(before, after, lang))
            send_plain_email(
                mails, user["email"], user.get("full_name") or user["email"],
                f"A job you applied to has changed: {title}" if en else f"Tin bạn đã nộp vừa thay đổi: {title}",
                (f"The employer changed:\n{listed}\n\nIf it no longer suits you, you can withdraw in \"My applications\"." if en else
                 f"Nhà tuyển dụng vừa sửa:\n{listed}\n\nNếu không còn phù hợp, bạn có thể rút đơn ở mục \"Đơn ứng tuyển\"."),
                f"/jobs/{job_id}", "View the job" if en else "Xem tin tuyển dụng", lang)
    await mails()
    return len(users)
