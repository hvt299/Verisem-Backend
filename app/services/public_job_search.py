"""Server-side filtering, sorting and paging for GET /jobs/public/list (P3-1d).

The public pages used to download every job (up to 1,000) and filter them in the browser.
Every filter the job board offers is now a query parameter, and the endpoint always returns
one page. Values keep the format the web app already puts in its URLs, so a link such as
/jobs?jobLevel=Senior,Lead&salaryRange=50000000- maps one-to-one onto the API call.
"""
import re
from datetime import datetime, timedelta, timezone
from typing import Iterable, List, Optional

from bson import ObjectId
from fastapi import HTTPException

from app.schemas.common_schema import JobStatus

PUBLIC_STATUSES = [JobStatus.OPEN.value, JobStatus.CLOSED.value, JobStatus.EXPIRED.value]

# Internal fields a visitor never needs: embeddings, search text, the HR team, scoring setup.
PUBLIC_JOB_PROJECTION = {f: 0 for f in (
    "jd_vector_ref", "jd_search_text", "assigned_hr_ids", "created_by_user_id", "score_weights",
    "department_id", "talent_discovery", "posting_request", "edit_request",
)}

SORTS = {
    # Jobs that take applications first, hot ones on top of them, then the newest. The status goes
    # from z to a: "open", "expired", "closed".
    "featured": [("status", -1), ("is_hot", -1), ("created_at", -1), ("_id", -1)],
    "deadline_soon": [("deadline", 1), ("is_hot", -1), ("created_at", -1), ("_id", -1)],
    "newest": [("created_at", -1), ("_id", -1)],
    "oldest": [("created_at", 1), ("_id", 1)],
    "salary_high": [("salary.max_salary", -1), ("created_at", -1), ("_id", -1)],
    "salary_low": [("salary.min_salary", 1), ("created_at", -1), ("_id", -1)],
}

_MAX_LIST_VALUES = 50
_RANGE = re.compile(r"^\s*(\d+(?:\.\d+)?)?\s*-\s*(\d+(?:\.\d+)?)?\s*$")


def split_list(value: Optional[str]) -> List[str]:
    """'a, b,,c' -> ['a', 'b', 'c'] (at most 50 values)."""
    if not value:
        return []
    return [v.strip() for v in value.split(",") if v.strip()][:_MAX_LIST_VALUES]


def _ci_exact(values: Iterable[str]) -> list:
    return [re.compile(f"^{re.escape(v)}$", re.IGNORECASE) for v in values]


def _parse_range(value: str, name: str):
    """'10-20' -> (10, 20); '50-' -> (50, None); '-5' -> (0, 5)."""
    m = _RANGE.match(value)
    if not m or (m.group(1) is None and m.group(2) is None):
        raise HTTPException(status_code=422, detail=f"Giá trị '{name}' không hợp lệ")
    low = float(m.group(1)) if m.group(1) else 0.0
    high = float(m.group(2)) if m.group(2) else None
    if high is not None and high < low:
        raise HTTPException(status_code=422, detail=f"Khoảng '{name}' không hợp lệ")
    return low, high


def _range_or_missing(field: str, low: float, high: Optional[float]) -> dict:
    """Range on a numeric field; a missing value counts as 0, as the web app always did."""
    cond = {"$gte": low}
    if high is not None:
        cond["$lte"] = high
    clauses = [{field: cond}]
    if low <= 0:
        clauses.append({field: None})
    return {"$or": clauses}


def build_public_jobs_query(
    *,
    verified_company_ids: List[str],
    status: Optional[str] = None,
    q: Optional[str] = None,
    industry: Optional[str] = None,
    job_level: Optional[str] = None,
    work_mode: Optional[str] = None,
    employment_type: Optional[str] = None,
    company_ids: Optional[List[str]] = None,
    provinces: Optional[str] = None,
    districts: Optional[str] = None,
    wards: Optional[str] = None,
    foreign: Optional[str] = None,
    is_hot: Optional[bool] = None,
    salary: Optional[str] = None,
    experience: Optional[str] = None,
    skills: Optional[str] = None,
    related: Optional[dict] = None,
    with_deadline: bool = False,
    deadline_within: Optional[int] = None,
    now: Optional[datetime] = None,
) -> dict:
    """Build the MongoDB filter. Only jobs of verified companies are public: a company sent
    back to review (BUG-25) has its jobs hidden from the list, as the detail page already did."""
    and_: list = []

    allowed_companies = set(verified_company_ids)
    if company_ids is not None:
        allowed_companies &= set(company_ids)
    query: dict = {"deleted_at": None, "company_id": {"$in": sorted(allowed_companies)}}

    status = (status or "").strip()
    if not status:
        query["status"] = {"$in": PUBLIC_STATUSES}
    elif status in PUBLIC_STATUSES:
        query["status"] = status
    else:
        query["status"] = {"$in": []}  # e.g. "draft" or "paused": never public

    # "Closing soon", as an order or as a filter, is about jobs that still take applications.
    if with_deadline or deadline_within is not None:
        now = now or datetime.now(timezone.utc)
        if status not in ("", JobStatus.OPEN.value):
            query["status"] = {"$in": []}
        else:
            query["status"] = JobStatus.OPEN.value
        query["deadline"] = {"$gte": now}
        if deadline_within is not None:
            query["deadline"]["$lte"] = now + timedelta(days=deadline_within)

    if q and q.strip():
        rx = re.compile(re.escape(q.strip()[:100]), re.IGNORECASE)
        and_.append({"$or": [{f: rx} for f in (
            "title", "company_name", "description", "location.street_address",
            "location.address_detail", "location.province_name",
        )]})

    if industry:
        query["industry"] = {"$in": split_list(industry)}
    if job_level:
        query["job_level"] = {"$in": _ci_exact(split_list(job_level))}
    if work_mode:
        query["work_mode"] = {"$in": split_list(work_mode)}
    if employment_type:
        query["employment_type"] = {"$in": split_list(employment_type)}

    if is_hot is True:
        query["is_hot"] = True
    elif is_hot is False:
        query["is_hot"] = {"$ne": True}

    # Location: a job matches if it is in any selected province, district or ward, or abroad
    # with the typed text in its address.
    loc = []
    if split_list(provinces):
        loc.append({"location.province_code": {"$in": split_list(provinces)}})
    if split_list(districts):
        loc.append({"location.district_code": {"$in": split_list(districts)}})
    if split_list(wards):
        loc.append({"location.ward_code": {"$in": split_list(wards)}})
    if foreign and foreign.strip():
        loc.append({"location.country": {"$ne": "Việt Nam"},
                    "location.street_address": re.compile(re.escape(foreign.strip()[:100]), re.IGNORECASE)})
    if loc:
        and_.append({"$or": loc})

    if salary:
        if salary.strip() == "negotiable":
            query["salary.min_salary"] = {"$in": [0, None]}
            query["salary.max_salary"] = {"$in": [0, None]}
        else:
            low, high = _parse_range(salary, "salary")
            and_.append(_range_or_missing("salary.max_salary", low, high))

    if experience:
        exp = experience.strip().lower()
        if exp == "none":
            query["min_yoe"] = {"$in": [0, None]}
        elif exp in ("intern", "fresher"):
            and_.append({"job_level": re.compile(f"^{exp}$", re.IGNORECASE)})
        else:
            low, high = _parse_range(exp, "experience")
            and_.append(_range_or_missing("min_yoe", low, high))

    if skills:
        rx = _ci_exact(split_list(skills))
        and_.append({"$or": [{"required_skills.name": {"$in": rx}}, {"required_skills": {"$in": rx}}]})

    if related:
        # "Related jobs" on a job page: same company or same industry, never the job itself.
        alt = [{"company_id": related.get("company_id")}]
        if related.get("industry"):
            alt.append({"industry": related["industry"]})
        and_.append({"$or": alt})
        and_.append({"_id": {"$ne": related["_id"]}})

    if and_:
        query["$and"] = and_
    return query


def parse_object_id(value: Optional[str]) -> Optional[ObjectId]:
    if value and ObjectId.is_valid(value):
        return ObjectId(value)
    return None
