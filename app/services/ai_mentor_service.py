"""AI Mentor (COR-22): suggests how to rewrite sentences of an applicant's CV for one job.

Split of work, as in career_timeline: the LLM proposes rewrites, the code decides what is
true. Missing JD skills are computed here, and a suggestion is kept only when the sentence
it quotes really occurs in the CV text, so an invented "original" is never shown.
The result is cached per (CV, job) and reused for free until the job is edited."""
import re
import unicodedata
from datetime import datetime, timedelta, timezone
from typing import List, Optional

from bson import ObjectId

from app.repositories.cv_repository import CVRepository
from app.services.llm_service import generate_cv_mentor_review
from app.services.nlp_engine import get_smart_skill_pattern

ACTION_TYPE = "APPLICANT_AI_CV_REVIEW"
CLAIM_TTL = timedelta(minutes=2)
MAX_SUGGESTIONS = 6
MIN_ORIGINAL_WORDS = 4


def _norm(text: str) -> str:
    text = unicodedata.normalize("NFC", text or "").lower()
    text = re.sub(r"[•●▪\-–—•*·]+", " ", text)  # bullets and dashes
    return " ".join(text.split())


def _skill_names(items) -> List[str]:
    names = []
    for it in items or []:
        name = it.get("name") if isinstance(it, dict) else it
        if isinstance(name, str) and name.strip():
            names.append(name.strip())
    return names


def missing_skills(job: dict, cv_doc: dict) -> List[str]:
    """JD skills (required first, then preferred) not found in the CV's skills or text."""
    have = {s.lower() for s in _skill_names(cv_doc.get("extracted_skills"))}
    text = cv_doc.get("raw_text") or ""
    out = []
    for name in _skill_names(job.get("required_skills")) + _skill_names(job.get("preferred_skills")):
        if name.lower() in have or name in out:
            continue
        try:
            if re.search(get_smart_skill_pattern(name.lower()), text.lower()):
                continue
        except re.error:
            pass
        out.append(name)
    return out


def keep_grounded_suggestions(suggestions: list, cv_text: str) -> list:
    """Drop suggestions whose quoted sentence is not in the CV, empty rewrites and duplicates."""
    cv_norm = _norm(cv_text)
    kept, seen = [], set()
    for s in suggestions or []:
        if not isinstance(s, dict):
            continue
        original, rewrite = (s.get("original") or "").strip(), (s.get("rewrite") or "").strip()
        key = _norm(original)
        if len(key.split()) < MIN_ORIGINAL_WORDS or key not in cv_norm or key in seen:
            continue
        if not rewrite or _norm(rewrite) == key:
            continue
        seen.add(key)
        kept.append({
            "original": original,
            "issue": (s.get("issue") or "").strip(),
            "rewrite": rewrite,
            "jd_keywords": [k for k in (s.get("jd_keywords") or []) if isinstance(k, str) and k.strip()][:6],
        })
        if len(kept) == MAX_SUGGESTIONS:
            break
    return kept


def job_version(job: dict) -> str:
    stamp = job.get("updated_at") or job.get("created_at")
    return stamp.isoformat() if isinstance(stamp, datetime) else str(stamp or "")


def cached_review(cv_doc: dict, job_id: str, job: dict) -> Optional[dict]:
    review = ((cv_doc.get("ai_mentor_reviews") or {}).get(job_id)) or None
    if review and review.get("suggestions") and review.get("job_version") == job_version(job):
        return review
    return None


async def claim(cv_id: str, job_id: str) -> bool:
    """Atomically mark this (CV, job) review as being generated, so a double click is not charged twice."""
    now = datetime.now(timezone.utc)
    field = f"ai_mentor_generating.{job_id}"
    return bool(await CVRepository.update_custom(
        {"_id": ObjectId(cv_id), "$or": [{field: {"$exists": False}}, {field: None}, {field: {"$lt": now - CLAIM_TTL}}]},
        {"$set": {field: now}},
    ))


async def release(cv_id: str, job_id: str):
    await CVRepository.update_custom({"_id": ObjectId(cv_id)}, {"$unset": {f"ai_mentor_generating.{job_id}": ""}})


async def generate(cv_doc: dict, job: dict) -> Optional[dict]:
    """Call the LLM and return a grounded review, or None when nothing usable came back."""
    missing = missing_skills(job, cv_doc)
    raw = await generate_cv_mentor_review(cv_doc.get("raw_text") or "", job.get("jd_search_text") or "",
                                          job.get("title") or "", missing)
    if not raw:
        return None
    suggestions = keep_grounded_suggestions(raw.get("suggestions"), cv_doc.get("raw_text") or "")
    if not suggestions:
        return None
    return {
        "summary": (raw.get("summary") or "").strip(),
        "suggestions": suggestions,
        "missing_skills": missing,
        "job_version": job_version(job),
        "llm_model": raw.get("llm_model"),
        "created_at": datetime.now(timezone.utc),
    }


async def save(cv_id: str, job_id: str, review: dict):
    await CVRepository.update_custom(
        {"_id": ObjectId(cv_id)},
        {"$set": {f"ai_mentor_reviews.{job_id}": review}, "$unset": {f"ai_mentor_generating.{job_id}": ""}},
    )
