"""Company talent pool, option A extended (P3 group 3, decided 05/12).

The pool lists PEOPLE, from two sources, without a new collection (ERD unchanged):
- "hr_upload": CVs uploaded by the company's HR (`cvs.company_id`);
- "applied":   applications made by applicants to the company's jobs (`source = applicant_apply`),
               grouped by applicant (`applicant_user_id`), showing the newest `cv_snapshot`.
The same person in both sources (same e-mail) is one row with both sources.

Labels ("Tiềm năng", "Liên hệ sau", custom) and a note replace the old "Lưu hồ sơ" bookmark.
They are stored on the documents the row is made of (`cvs.pool_tags` / `applications.pool_tags`,
same for `pool_note`), so every document of a person carries the same labels.
"""
import re
from datetime import datetime, timezone
from typing import Optional

from bson import ObjectId

from app.repositories.application_repository import ApplicationRepository
from app.repositories.cv_repository import CVRepository
from app.repositories.job_repository import JobRepository
from app.repositories.user_interactions_repository import TalentPoolRepository
from app.schemas.common_schema import ApplicationSource, ApplicationStatus

SOURCE_HR_UPLOAD = "hr_upload"
SOURCE_APPLIED = "applied"
LEGACY_BOOKMARK_TAG = "Tiềm năng"
MAX_TAGS = 10
MAX_TAG_LENGTH = 40
MAX_NOTE_LENGTH = 1000

CV_PROJECTION = {"raw_text": 0, "cv_vector_ref": 0, "ai_mentor_reviews": 0, "ai_mentor_generating": 0}
APP_PROJECTION = {"ai_score": 0, "ai_interview_questions": 0, "notes": 0}


def _email(info: Optional[dict]) -> str:
    return ((info or {}).get("email") or "").strip().lower()


def _ts(value) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    return datetime.min.replace(tzinfo=timezone.utc)


def _clean_tags(tags) -> list:
    out = []
    for t in tags or []:
        t = str(t).strip()[:MAX_TAG_LENGTH]
        if t and t not in out:
            out.append(t)
    return out[:MAX_TAGS]


def _versions(cv: dict) -> list:
    """Earlier files of this CV, newest first (L7)."""
    return [{k: v.get(k) for k in ("filename", "file_url", "uploaded_at", "replaced_at")}
            for v in reversed(cv.get("previous_versions") or [])]


def applied_pool_query(app_scope: dict) -> dict:
    """Applications that put a person in the pool through the 'applied' source."""
    return {**app_scope, "source": ApplicationSource.APPLICANT_APPLY.value,
            "applicant_anonymized_at": None}


async def build_pool(cv_scope: dict, app_scope: dict, company_id: Optional[str]) -> list:
    cvs = await CVRepository.find_all(dict(cv_scope), projection=CV_PROJECTION, limit=0)  # all of them: 500 hid the oldest
    apps = await ApplicationRepository.find_many(applied_pool_query(app_scope), projection=APP_PROJECTION,
                                                 sort=[("applied_at", -1)], limit=0)

    job_ids = {a.get("job_id") for a in apps if ObjectId.is_valid(a.get("job_id") or "")}
    jobs = await JobRepository.find_many({"_id": {"$in": [ObjectId(j) for j in job_ids]}},
                                         projection={"title": 1}, limit=0, include_deleted=True) if job_ids else []
    titles = {j["id"]: j.get("title") for j in jobs}

    rows: dict = {}
    by_email: dict = {}

    # 1) applicants, newest application first
    for app in apps:
        uid = app.get("applicant_user_id")
        snap = app.get("cv_snapshot") or {}
        key = f"u:{uid}" if uid else f"e:{_email(snap.get('candidate_info'))}" if _email(snap.get("candidate_info")) else f"a:{app['id']}"
        row = rows.get(key)
        if row is None:
            row = rows[key] = {
                "pool_key": key,
                "id": snap.get("cv_document_id"),          # CV used to map the person to another job
                "hr_cv_id": None,
                "applicant_user_id": uid,
                "sources": [SOURCE_APPLIED],
                "filename": snap.get("filename"),
                "display_name": snap.get("display_name"),
                "file_url": snap.get("file_url", ""),
                "candidate_info": snap.get("candidate_info") or {},
                "extracted_skills": snap.get("extracted_skills") or [],
                "created_at": app.get("applied_at"),
                "applications": [],
                "tags": [],
                "pool_note": None,
            }
            email = _email(snap.get("candidate_info"))
            if email:
                by_email.setdefault(email, key)
        row["applications"].append({
            "application_id": app["id"],
            "job_id": app.get("job_id"),
            "job_title": titles.get(app.get("job_id")) or "Chiến dịch đã xóa",
            "status": app.get("status"),
            "applied_at": app.get("applied_at"),
        })
        row["tags"] = _clean_tags(row["tags"] + (app.get("pool_tags") or []))
        row["pool_note"] = row["pool_note"] or app.get("pool_note")

    # 2) CVs uploaded by HR; merged into the applicant row with the same e-mail
    for cv in cvs:
        cv_id = str(cv.pop("_id", cv.get("id")))
        email = _email(cv.get("candidate_info"))
        key = by_email.get(email) if email else None
        if key:
            row = rows[key]
            if SOURCE_HR_UPLOAD not in row["sources"]:
                row["sources"].append(SOURCE_HR_UPLOAD)
            row["hr_cv_id"] = row["hr_cv_id"] or cv_id
            if _ts(cv.get("created_at")) > _ts(row["created_at"]):
                # the HR copy is newer: show it and map with it
                row.update({"id": cv_id, "filename": cv.get("filename"), "display_name": cv.get("display_name"),
                            "file_url": cv.get("file_url", ""), "candidate_info": cv.get("candidate_info") or {},
                            "extracted_skills": cv.get("extracted_skills") or [], "created_at": cv.get("created_at")})
            row["previous_versions"] = (row.get("previous_versions") or []) + _versions(cv)
        else:
            key = f"e:{email}" if email and f"e:{email}" not in rows else f"c:{cv_id}"
            row = rows[key] = {
                "pool_key": key, "id": cv_id, "hr_cv_id": cv_id, "applicant_user_id": None,
                "sources": [SOURCE_HR_UPLOAD], "filename": cv.get("filename"), "display_name": cv.get("display_name"),
                "file_url": cv.get("file_url", ""), "candidate_info": cv.get("candidate_info") or {},
                "extracted_skills": cv.get("extracted_skills") or [], "created_at": cv.get("created_at"),
                "applications": [], "tags": [], "pool_note": None, "previous_versions": _versions(cv),
            }
            if email:
                by_email.setdefault(email, key)
        row["uploaded_by_user_id"] = cv.get("uploaded_by_user_id")
        row["tags"] = _clean_tags(row["tags"] + (cv.get("pool_tags") or []))
        row["pool_note"] = row["pool_note"] or cv.get("pool_note")

    # 3) legacy "Lưu hồ sơ" bookmarks that stored a CV id (section 3.4) read as the label "Tiềm năng"
    if company_id:
        bookmarked = {b.get("applicant_user_id") for b in await TalentPoolRepository.find_many(
            {"company_id": company_id}, projection={"applicant_user_id": 1}, limit=0)}
        for row in rows.values():
            if row["hr_cv_id"] in bookmarked:
                row["tags"] = _clean_tags([LEGACY_BOOKMARK_TAG] + row["tags"])

    result = []
    for row in rows.values():
        applied = [a for a in row["applications"]]
        row["is_withdrawn"] = bool(applied) and all(a["status"] == ApplicationStatus.WITHDRAWN.value for a in applied)
        result.append(row)
    result.sort(key=lambda r: _ts(r["created_at"]), reverse=True)
    return result


def parse_pool_key(key: str) -> tuple:
    kind, _, value = (key or "").partition(":")
    if kind not in ("u", "e", "c", "a") or not value:
        return None, None
    return kind, value


async def documents_of_person(key: str, cv_scope: dict, app_scope: dict) -> tuple:
    """(cv query, application query) for the documents that make up the pool row `key`, or
    (None, None) when the key is malformed."""
    kind, value = parse_pool_key(key)
    if not kind:
        return None, None
    apps_q = applied_pool_query(app_scope)
    if kind == "u":
        apps_q["applicant_user_id"] = value
    elif kind == "e":
        apps_q["cv_snapshot.candidate_info.email"] = _ci_equals(value)
    elif kind == "a":
        apps_q["_id"] = ObjectId(value) if ObjectId.is_valid(value) else None
    else:
        apps_q = None

    emails = set()
    if kind == "e":
        emails.add(value)
    if apps_q is not None:
        for app in await ApplicationRepository.find_many(dict(apps_q), projection={"cv_snapshot.candidate_info.email": 1}, limit=0):
            e = _email((app.get("cv_snapshot") or {}).get("candidate_info"))
            if e:
                emails.add(e)

    if kind == "c":
        cv_q = {**cv_scope, "_id": ObjectId(value) if ObjectId.is_valid(value) else None}
    elif emails:
        cv_q = {**cv_scope, "candidate_info.email": {"$in": [_ci_equals(e) for e in emails]}}
    else:
        cv_q = None
    return cv_q, apps_q


def _ci_equals(email: str):
    """Case-insensitive exact match of an e-mail."""
    return re.compile(f"^{re.escape(email)}$", re.IGNORECASE)


async def set_labels(key: str, tags, note: Optional[str], cv_scope: dict, app_scope: dict, company_id: Optional[str]) -> int:
    cv_q, apps_q = await documents_of_person(key, cv_scope, app_scope)
    if cv_q is None and apps_q is None:
        return 0
    update = {"pool_tags": _clean_tags(tags), "pool_note": (note or "").strip()[:MAX_NOTE_LENGTH] or None,
              "pool_labels_updated_at": datetime.now(timezone.utc)}
    touched = 0
    if cv_q is not None:
        cvs = await CVRepository.find_many(dict(cv_q), projection={"_id": 1}, limit=0)
        if cvs:
            touched += len(cvs)
            await CVRepository.update_many({"_id": {"$in": [ObjectId(c["id"]) for c in cvs]}}, update)
            if company_id:
                # the label now lives on the CV: drop legacy bookmarks pointing at it (section 3.4)
                await TalentPoolRepository.delete_many({"company_id": company_id,
                                                        "applicant_user_id": {"$in": [c["id"] for c in cvs]}})
    if apps_q is not None:
        apps = await ApplicationRepository.find_many(dict(apps_q), projection={"_id": 1}, limit=0)
        if apps:
            touched += len(apps)
            await ApplicationRepository.update_many({"_id": {"$in": [ObjectId(a["id"]) for a in apps]}}, update)
    return touched


async def find_mappable_cv(cv_id: str, cv_scope: dict, app_scope: dict) -> Optional[dict]:
    """The CV document to score when HR puts a pool row into a job: a company CV in scope, or the
    CV an applicant used to apply to one of the jobs in scope (kept even if the applicant removed
    it from their library, BUG-08). Applicant CVs are reused as they are, never parsed again."""
    if not ObjectId.is_valid(cv_id):
        return None
    cv = await CVRepository.find_one({"_id": ObjectId(cv_id), **cv_scope})
    if cv:
        return cv
    applied = await ApplicationRepository.find_one({**applied_pool_query(app_scope), "cv_snapshot.cv_document_id": cv_id})
    if not applied:
        return None
    cv = await CVRepository.get_by_id(cv_id, include_deleted=True)
    if cv:
        cv["_pool_applicant_user_id"] = applied.get("applicant_user_id")
        from app.services.data_rights import stopped
        if await stopped([applied.get("applicant_user_id")]):
            return None  # consent withdrawn: no new scoring of this person
    return cv
