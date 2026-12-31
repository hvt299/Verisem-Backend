"""How long a company keeps an application that ended without a hire (Law 91/2025/QH15, art. 25: the
data of a candidate who is not hired is deleted, unless both sides agreed otherwise).

`application.retention` = {keep, at}, chosen by the applicant when applying (the box is not ticked
beforehand) and changed at any time in "Việc làm đã nộp":
- keep False: anonymised 30 days after the rejection, the withdrawal, or the end of the job;
- keep True: anonymised after 12 months.
Hired people are left out: the company needs their file. Applications sent before this rule have no
`retention` and are not touched by the nightly sweep: nobody was asked, and they were not told.
"""
import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

from bson import ObjectId

from app.database.config import Collections, get_db
from app.schemas.common_schema import ApplicationStatus as S
from app.services.application_workflow import cancel_open_rounds, job_ended_at

logger = logging.getLogger(__name__)
SHORT = timedelta(days=30)
LONG = timedelta(days=365)
ENDED = (S.REJECTED.value, S.WITHDRAWN.value, S.EXPIRED.value)
MASKED_NAME = "Hồ sơ đã ẩn danh"
JOB_FIELDS = {"status": 1, "deadline": 1, "updated_at": 1, "closed_at": 1}


def choice(keep: bool) -> dict:
    return {"keep": bool(keep), "at": datetime.now(timezone.utc)}


def _aware(value) -> Optional[datetime]:
    return value if not value or value.tzinfo else value.replace(tzinfo=timezone.utc)


def anonymize_at(app: dict, job: Optional[dict]) -> Optional[datetime]:
    """The day the application is anonymised, or None when no date is set for it."""
    status = app.get("status")
    if not app.get("retention") or app.get("applicant_anonymized_at") or status not in ENDED:
        return None
    changed = [h.get("changed_at") for h in app.get("status_history") or [] if h.get("to_status") == status]
    ended = _aware(changed[-1] if changed else app.get("updated_at") or app.get("applied_at"))
    if status == S.EXPIRED.value:  # it expired because the job ended: the time counts from there
        ended = _aware(job_ended_at(job or {})) or ended
    return ended and ended + (LONG if app["retention"].get("keep") else SHORT)


async def for_reused_cv(company_id: str, applicant_id: Optional[str]) -> dict:
    """HR puts someone who applied into another job: the choice made for this company goes along."""
    if not applicant_id:
        return {}
    latest = await get_db()[Collections.APPLICATIONS].find_one(
        {"company_id": company_id, "applicant_user_id": applicant_id, "retention": {"$ne": None}}, {"retention": 1}, sort=[("applied_at", -1)])
    return {"retention": latest["retention"]} if latest else {}


def without_cv_text(score):
    """The score keeps its numbers; the sentences quoted from the CV go."""
    if isinstance(score, dict):
        return {k: without_cv_text(v) for k, v in score.items() if k != "top_contributing_sentences"}
    return score


async def anonymize(app: dict, now: Optional[datetime] = None) -> None:
    """The company keeps the score, the status and its dates, without the person."""
    now, app_id = now or datetime.now(timezone.utc), str(app["_id"])
    db = get_db()
    await db[Collections.APPLICATIONS].update_one({"_id": app["_id"]}, {
        "$set": {"cv_snapshot": {"candidate_info": {"full_name": MASKED_NAME}, "display_name": MASKED_NAME, "file_url": None, "file_erased_at": now},
                 "ai_score": without_cv_text(app.get("ai_score")), "applicant_anonymized_at": now, "updated_at": now},
        "$unset": {f: "" for f in ("cv_id", "cover_letter_id", "messages", "screening_answers", "notes", "pool_tags", "pool_note", "onboarding",
                                   "offer_request", "offer_detail", "ai_interview_questions", "rejection_reason", "pending_cv_id")}})
    rounds = [str(r["_id"]) for r in await db[Collections.INTERVIEWS].find({"application_id": app_id}, {"_id": 1}).to_list(None)]
    if rounds:
        await db[Collections.INTERVIEWS].update_many({"application_id": app_id, "candidate_response": {"$ne": None}}, {"$set": {"candidate_response.note": None}})
        await db[Collections.INTERVIEW_FEEDBACKS].update_many({"interview_id": {"$in": rounds}}, {"$set": {"strengths": None, "concerns": None}})
    # What HR was told about this application, with the person's name.
    await db[Collections.NOTIFICATIONS].delete_many({"entity_ref.id": app_id, "recipient_user_id": {"$ne": app.get("applicant_user_id")}})
    await _erase_unused_files(app)


async def _erase_unused_files(app: dict) -> None:
    """A CV or letter the applicant removed from the library stayed for this company only."""
    from app.repositories.cover_letter_repository import CoverLetterRepository
    from app.repositories.cv_repository import CVRepository
    from app.services.domain.auth_service import CV_CONTENT, LETTER_CONTENT, erase_documents
    db = get_db()
    snapshot = app.get("cv_snapshot") or {}
    for repo, doc_id, field, content in ((CVRepository, snapshot.get("cv_document_id"), "cv_snapshot.cv_document_id", CV_CONTENT),
                                         (CoverLetterRepository, app.get("cover_letter_id"), "cover_letter_id", LETTER_CONTENT)):
        if not doc_id or not ObjectId.is_valid(doc_id):
            continue
        doc = await repo.get_by_id(doc_id, include_deleted=True)
        if not doc or not doc.get("deleted_at") or doc.get("erased_at") or not doc.get("owner_user_id"):
            continue
        if not await db[Collections.APPLICATIONS].count_documents({field: doc_id}):
            await erase_documents(repo, [doc], content)


async def sweep(now: Optional[datetime] = None) -> int:
    """Anonymise the applications whose time has come. Returns how many."""
    now = now or datetime.now(timezone.utc)
    db, done = get_db(), 0
    apps = await db[Collections.APPLICATIONS].find(
        {"retention": {"$ne": None}, "applicant_anonymized_at": None, "status": {"$in": list(ENDED)}}).to_list(None)
    job_ids = [ObjectId(a["job_id"]) for a in apps if ObjectId.is_valid(a.get("job_id") or "")]
    jobs = {str(j["_id"]): j for j in await db[Collections.JOBS].find({"_id": {"$in": job_ids}}, JOB_FIELDS).to_list(None)}
    for app in apps:
        due = anonymize_at(app, jobs.get(app.get("job_id")))
        if not due or due > now:
            continue
        try:
            await anonymize(app, now)
            done += 1
        except Exception:
            logger.exception("Could not anonymise application %s", app["_id"])
    return done


async def anonymize_company(company_id: str) -> int:
    """The company left Verisem (company_closing): every application, hired or not."""
    apps = await get_db()[Collections.APPLICATIONS].find({"company_id": company_id, "applicant_anonymized_at": None}).to_list(None)
    for app in apps:
        await cancel_open_rounds(str(app["_id"]), "company_closed")
        await anonymize(app)
    return len(apps)
