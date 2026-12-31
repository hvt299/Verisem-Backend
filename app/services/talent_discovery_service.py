"""Talent discovery ("Săn ứng viên", P3 group 3, decided 05/12).

For one job, scan the applicant profiles that turned on "let employers find me" (sequential scan,
no Atlas Vector Search: P2-7 stays future work) and score their CV with the same engine as
applications. Results are cached on the job for CACHE_TTL so reopening the page is not charged
again; a changed JD (updated_at) invalidates the cache.

Privacy: results never carry e-mail or phone. The contact of a saved candidate is shown only once
they applied to one of the company's jobs.
"""
from fastapi.concurrency import run_in_threadpool
from datetime import datetime, timedelta, timezone
from typing import Optional

from bson import ObjectId

from app.repositories.applicant_profile_repository import ApplicantProfileRepository
from app.repositories.application_repository import ApplicationRepository
from app.repositories.job_repository import JobRepository
from app.repositories.user_interactions_repository import TalentPoolRepository
from app.repositories.user_repository import UserRepository
from app.schemas.common_schema import UserRole
from app.services.ai_scoring_service import AIScoringService, _skill_names

CACHE_TTL = timedelta(hours=6)
SCAN_LIMIT = 300
MAX_RESULTS = 30


def _aware(value) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    return None


def cached_results(job: dict) -> Optional[dict]:
    cache = job.get("talent_discovery") or {}
    generated = _aware(cache.get("generated_at"))
    if not generated or datetime.now(timezone.utc) - generated > CACHE_TTL:
        return None
    if _aware(cache.get("jd_updated_at")) != _aware(job.get("updated_at")):
        return None  # the JD changed since the scan
    return cache


def _location(profile: dict) -> Optional[str]:
    loc = profile.get("current_location") or {}
    return loc.get("province_name") or loc.get("province") or loc.get("address") or None


async def scan(job: dict) -> dict:
    candidates = await ApplicantProfileRepository.find_candidates_for_job(job, limit=SCAN_LIMIT)
    required = _skill_names(job.get("required_skills"))
    names = {}
    user_ids = [c.get("user_id") for c in candidates if ObjectId.is_valid(c.get("user_id") or "")]
    if user_ids:
        users = await UserRepository.find_many(
            {"_id": {"$in": [ObjectId(u) for u in user_ids]}, "role": UserRole.APPLICANT.value, "is_active": {"$ne": False}},
            projection={"full_name": 1}, limit=0)
        names = {u["id"]: u.get("full_name") for u in users}

    results = []
    for candidate in candidates:
        uid = candidate.get("user_id")
        cv = candidate.get("cv_data") or {}
        if uid not in names:
            continue  # deleted / locked account
        scoring, _ = await run_in_threadpool(
            AIScoringService.prepare_and_score_cv,
            {"raw_text": cv.get("raw_text", ""), "cv_vector_ref": cv.get("cv_vector_ref", []),
             "candidate_info": cv.get("candidate_info", {}), "extracted_skills": cv.get("extracted_skills", [])},
            job, job.get("jd_search_text", ""))
        matched = scoring.get("matched_skills") or []
        matched_lower = {m.lower() for m in matched}
        info = cv.get("candidate_info") or {}
        results.append({
            "applicant_user_id": uid,
            "full_name": names.get(uid) or info.get("full_name") or "Ứng viên",
            "headline": candidate.get("headline") or "",
            "location": _location(candidate),
            "expected_salary_min": candidate.get("expected_salary_min"),
            "expected_salary_max": candidate.get("expected_salary_max"),
            "years_of_experience": info.get("years_of_experience"),
            "education_level": info.get("education_level"),
            "total_score": scoring.get("total_score", 0),
            "match_tier": scoring.get("match_tier"),
            "badges": scoring.get("badges", []),
            "matched_skills": matched,
            "missing_skills": [s for s in required if s.lower() not in matched_lower],
        })
    results.sort(key=lambda r: r["total_score"], reverse=True)
    return {"generated_at": datetime.now(timezone.utc), "jd_updated_at": _aware(job.get("updated_at")),
            "total_scanned": len(candidates), "results": results[:MAX_RESULTS]}


async def save_cache(job_id: str, cache: dict) -> None:
    await JobRepository.update_custom({"_id": ObjectId(job_id)}, {"$set": {"talent_discovery": cache}})


async def pro_badges(user_ids: list) -> set:
    """Applicants whose current plan has `has_pro_badge` (Pro, VIP). P3 3.5: the feature was sold
    in the applicant plans and shown nowhere; HR now sees the badge in Săn ứng viên."""
    import asyncio
    from app.services.domain.subscription_service import SubscriptionService, OWNER_APPLICANT
    ids = list(dict.fromkeys(u for u in user_ids if u))
    features = await asyncio.gather(*(SubscriptionService.get_features(OWNER_APPLICANT, u) for u in ids))
    return {u for u, f in zip(ids, features) if (f or {}).get("has_pro_badge")}


async def with_status(results: list, company_id: str, job_id: str, user=None) -> list:
    """Per-request flags (not cached): already applied to this job, saved, invited to this job. A
    person who hid from the company, or stopped being searchable, after the scan is left out."""
    ids = [r["applicant_user_id"] for r in results]
    visible = {p.get("user_id") for p in await ApplicantProfileRepository.find_many(
        {"user_id": {"$in": ids}, "is_searchable": True, "hidden_from_company_ids": {"$ne": company_id}},
        projection={"user_id": 1}, limit=0)} if ids else set()
    results = [r for r in results if r["applicant_user_id"] in visible]
    ids = [r["applicant_user_id"] for r in results]
    known = set(await ApplicationRepository.distinct(
        "applicant_user_id", {"company_id": company_id, "applicant_user_id": {"$in": ids}})) if ids else set()
    applied = set(await ApplicationRepository.distinct(
        "applicant_user_id", {"job_id": job_id, "applicant_user_id": {"$in": ids}})) if ids else set()
    saved = {b.get("applicant_user_id"): b for b in await TalentPoolRepository.find_many(
        {"company_id": company_id, "applicant_user_id": {"$in": ids}}, limit=0)} if ids else {}
    badges = await pro_badges(ids)
    from app.services.company_workspace import do_not_contact
    labels = await do_not_contact(company_id, user)
    emails = {u["id"]: u.get("email") for u in await UserRepository.find_many(
        {"_id": {"$in": [ObjectId(i) for i in ids if ObjectId.is_valid(i)]}}, projection={"email": 1}, limit=0)} if labels.entries else {}
    out = []
    for r in results:
        b = saved.get(r["applicant_user_id"]) or {}
        invitation = next((i for i in b.get("invitations") or [] if i.get("job_id") == job_id), None)
        agreed = (contact_answer(b.get("invitations")) or {}).get("status") == "contact_allowed"
        out.append({**r,
                    "full_name": r["full_name"] if agreed or r["applicant_user_id"] in known else short_name(r["full_name"]),
                    "has_pro_badge": r["applicant_user_id"] in badges,
                    "already_applied": r["applicant_user_id"] in applied,
                    "is_saved": bool(b),
                    "do_not_contact": labels.find(user_id=r["applicant_user_id"], email=emails.get(r["applicant_user_id"])),
                    "invited": bool(invitation),
                    "invitation_response": ((invitation or {}).get("response") or {}).get("status")})
    return out


def short_name(full_name: Optional[str]) -> str:
    """"Nguyễn Văn An" -> "Nguyễn V. A.": what an employer reads until the person applies or agrees
    to be contacted (U1)."""
    parts = (full_name or "").split()
    return " ".join([parts[0]] + [f"{p[0].upper()}." for p in parts[1:]]) if parts else "Ứng viên"


def contact_answer(invitations: list) -> Optional[dict]:
    """The applicant's latest answer to this company's invitations; it decides whether HR sees the
    contact details, so declining later takes them back."""
    answers = [i["response"] for i in invitations or [] if (i.get("response") or {}).get("at")]
    return max(answers, key=lambda a: a["at"], default=None)


async def searchable_applicant(user_id: str, company_id: Optional[str] = None) -> Optional[dict]:
    """The applicant user, if the account is active, the profile is searchable, and this company is
    not one the applicant chose to hide from."""
    if not ObjectId.is_valid(user_id or ""):
        return None
    user = await UserRepository.find_one({"_id": ObjectId(user_id), "role": UserRole.APPLICANT.value,
                                          "is_active": {"$ne": False}})
    if not user:
        return None
    profile = await ApplicantProfileRepository.get_by_user_id(user_id)
    if not profile or not profile.get("is_searchable") or \
            (company_id and company_id in (profile.get("hidden_from_company_ids") or [])):
        return None
    return {**user, "profile": profile}
