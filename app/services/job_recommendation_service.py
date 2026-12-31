"""Job recommendations for an applicant (P3 3.5).

The applicant dashboard titled its list "Gợi ý cho bạn - dựa trên kỹ năng và hồ sơ của bạn" but
showed the four newest open jobs of the platform. Now the open jobs (verified company, deadline not
passed, not applied yet) are ranked by the skills of the applicant's CVs, with a small bonus for the
province of the profile. A job is suggested only if at least one required or preferred skill
matches, and not when the profile's minimum expected salary is above the job's maximum. No AI call:
it runs on every dashboard load.

"Mong muốn tìm việc" (matching_preferences) narrows the list: only the chosen industries and way of
working, and no job whose title or company contains an avoided word.
"""
import re
from datetime import datetime, timezone
from typing import Optional

from bson import ObjectId

from app.repositories.applicant_profile_repository import ApplicantProfileRepository
from app.repositories.application_repository import ApplicationRepository
from app.repositories.company_repository import CompanyRepository
from app.repositories.cv_repository import CVRepository
from app.repositories.job_repository import JobRepository
from app.repositories.user_interactions_repository import MatchingPreferencesRepository
from app.schemas.common_schema import CompanyStatus, JobStatus
from app.services.ai_scoring_service import _skill_names
from app.services.data_rights import stopped

SCAN_LIMIT = 300
WORK_MODES = {"remote_only": "Remote", "hybrid": "Hybrid", "onsite_only": "Office"}


def _province(location) -> Optional[str]:
    if not isinstance(location, dict):
        return None
    return location.get("province_id") or location.get("province_name") or None


def _aware(value):
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    return None


async def recommend(user_id: str, limit: int = 4, since: Optional[datetime] = None) -> list:
    """`since`: only the jobs posted from that moment (weekly e-mail)."""
    if await stopped([user_id]):
        return []
    cvs = await CVRepository.find_many({"owner_user_id": user_id}, projection={"extracted_skills": 1}, limit=0)
    skills = {s.lower() for cv in cvs for s in _skill_names(cv.get("extracted_skills"))}
    if not skills:
        return []

    profile = await ApplicantProfileRepository.find_one({"user_id": user_id}) or {}
    provinces = {_province(profile.get("current_location"))} | {_province(p) for p in profile.get("preferred_locations") or []}
    provinces.discard(None)
    expected_min = profile.get("expected_salary_min")

    wishes = await MatchingPreferencesRepository.get_by_applicant_id(user_id) or {}
    provinces |= {p for p in wishes.get("preferred_locations") or [] if p}
    expected_min = expected_min or wishes.get("expected_salary_min")
    industries = set(wishes.get("preferred_industries") or [])
    work_mode = WORK_MODES.get(wishes.get("remote_flexibility"))
    avoided = [re.compile(rf"(?<!\w){re.escape(w.casefold())}(?!\w)") for w in wishes.get("strictly_avoided_keywords") or [] if w.strip()]

    now = datetime.now(timezone.utc)
    jobs = await JobRepository.find_many(
        {"status": JobStatus.OPEN.value, "$or": [{"deadline": None}, {"deadline": {"$gte": now}}],
         **({"created_at": {"$gte": since}} if since else {})},
        projection={"jd_vector_ref": 0, "jd_search_text": 0, "talent_discovery": 0, "edit_request": 0},
        sort=[("created_at", -1)], limit=SCAN_LIMIT)
    applied = set(await ApplicationRepository.distinct("job_id", {"applicant_user_id": user_id}))
    company_ids = list({j.get("company_id") for j in jobs if ObjectId.is_valid(j.get("company_id") or "")})
    companies = {c["id"]: c for c in await CompanyRepository.find_many(
        {"_id": {"$in": [ObjectId(c) for c in company_ids]}, "status": CompanyStatus.VERIFIED.value},
        projection={"name": 1, "logo_url": 1}, limit=0)} if company_ids else {}

    ranked = []
    for job in jobs:
        company = companies.get(job.get("company_id"))
        if not company or job["id"] in applied:
            continue
        if (industries and job.get("industry") not in industries) or (work_mode and (job.get("work_mode") or "Office") != work_mode):
            continue
        names = f"{job.get('title') or ''}\n{company.get('name') or ''}".casefold()
        if any(word.search(names) for word in avoided):
            continue
        max_salary = (job.get("salary") or {}).get("max_salary")
        if expected_min and max_salary and expected_min > max_salary:
            continue
        required = _skill_names(job.get("required_skills"))
        preferred = _skill_names(job.get("preferred_skills"))
        matched = [s for s in required if s.lower() in skills]
        matched_pref = [s for s in preferred if s.lower() in skills]
        if not matched and not matched_pref:
            continue
        score = 2 * len(matched) + len(matched_pref)
        if job.get("work_mode") == "Remote" or _province(job.get("location")) in provinces:
            score += 1
        ranked.append((score, _aware(job.get("created_at")) or now, {
            "id": job["id"],
            "title": job.get("title"),
            "company_id": job.get("company_id"),
            "company_name": company.get("name"),
            "company_logo": company.get("logo_url"),
            "status": job.get("status"),
            "is_hot": job.get("is_hot", False),
            "industry": job.get("industry"),
            "job_level": job.get("job_level"),
            "employment_type": job.get("employment_type"),
            "work_mode": job.get("work_mode"),
            "location": job.get("location"),
            "salary": job.get("salary"),
            "deadline": job.get("deadline"),
            "required_skills": required,
            "matched_skills": matched + matched_pref,
            "created_at": job.get("created_at"),
        }))
    ranked.sort(key=lambda r: (r[0], r[1]), reverse=True)
    return [item for _, _, item in ranked[:limit]]
