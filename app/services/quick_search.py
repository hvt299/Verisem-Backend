"""The search box of the header (Ctrl+K): a few results of each kind, by role.

Who may see what is decided here, on the server, with the same scopes as the list screens:
an HR sees their own company, an HR Member only the jobs assigned to them (and the rounds they sit
on), an applicant only their own applications and CVs next to the public jobs and companies.
HR finds a candidate by name or position only: e-mail and phone are neither searched nor returned.
"""
import re
import unicodedata
from datetime import datetime, timedelta, timezone

from bson import ObjectId

from app.core.security import CurrentUser, get_application_scope_filter, get_job_scope_filter, is_hr_member, member_job_ids
from app.database.config import Collections, get_db
from app.schemas.common_schema import CompanyStatus, UserRole
from app.services import application_workflow as wf
from app.services.public_job_search import build_public_jobs_query

PER_GROUP = 5
_POOL = 40      # read this many matches, then keep the best PER_GROUP
_MAX_WORDS = 6
_MAX_OWN = 300  # applications or upcoming rounds compared in memory


def fold(text: str) -> str:
    """Lower case without accents: "Đà Nẵng" and "da nang" are the same."""
    text = unicodedata.normalize("NFD", text or "").replace("đ", "d").replace("Đ", "D")
    return "".join(ch for ch in text if unicodedata.category(ch) != "Mn").lower()


def _variants() -> dict:
    letters: dict = {}
    for code in [*range(0xC0, 0x250), *range(0x1EA0, 0x1EFA)]:
        base = fold(chr(code))
        if len(base) == 1 and "a" <= base <= "z":
            letters.setdefault(base, []).append(chr(code))
    return {base: f"[{base}{base.upper()}{''.join(chars)}]" for base, chars in letters.items()}


_CLASS = _variants()


def word_regex(word: str) -> re.Pattern:
    """Matches the word whatever its accents or case, in MongoDB as well as in Python."""
    return re.compile("".join(_CLASS.get(ch) or (f"[{ch}{ch.upper()}]" if ch.isalpha() and ch.isascii() else re.escape(ch))
                              for ch in fold(word)))


def split_words(text: str) -> list:
    return text.split()[:_MAX_WORDS]


def _all_words(words: list, fields: list) -> list:
    """Every word must be in one of the fields."""
    return [{"$or": [{field: word_regex(word)} for field in fields]} for word in words]


def _matches(words: list, *texts) -> bool:
    haystack = fold(" ".join(t or "" for t in texts))
    return all(fold(word) in haystack for word in words)


def _best(items: list, text: str) -> list:
    """Titles that start with the text first, then those with a word that starts with it."""
    wanted = fold(text)

    def rank(item):
        title = fold(item["title"])
        return 0 if title.startswith(wanted) else 1 if f" {wanted}" in title else 2
    return sorted(items, key=rank)[:PER_GROUP]


def _ids(values) -> list:
    return [ObjectId(v) for v in {str(v) for v in values if v} if ObjectId.is_valid(v)]


async def _names(collection: str, ids, field: str) -> dict:
    found = _ids(ids)
    if not found:
        return {}
    return {str(d["_id"]): d.get(field) for d in await get_db()[collection].find({"_id": {"$in": found}}, {field: 1}).to_list(None)}


async def _public_jobs(text: str, words: list) -> list:
    db = get_db()
    companies = {str(c["_id"]): c.get("name") for c in await db[Collections.COMPANIES].find(
        {"status": CompanyStatus.VERIFIED.value, "deleted_at": None}, {"name": 1}).to_list(None)}
    query = build_public_jobs_query(verified_company_ids=list(companies), status="open")
    named = {word: [cid for cid, name in companies.items() if _matches([word], name)] for word in words}
    query["$and"] = [*query.get("$and", []),
                     *({"$or": [{"title": word_regex(w)}, {"company_id": {"$in": named[w]}}]} for w in words)]
    rows = await db[Collections.JOBS].find(query, {"title": 1, "company_id": 1}).sort("created_at", -1).limit(_POOL).to_list(_POOL)
    return _best([{"id": str(r["_id"]), "title": r.get("title") or "", "subtitle": companies.get(str(r.get("company_id")))} for r in rows], text)


async def _public_companies(text: str, words: list) -> list:
    rows = await get_db()[Collections.COMPANIES].find(
        {"status": CompanyStatus.VERIFIED.value, "deleted_at": None, "$and": _all_words(words, ["name"])},
        {"name": 1, "industry": 1}).limit(_POOL).to_list(_POOL)
    return _best([{"id": str(r["_id"]), "title": r.get("name") or ""} for r in rows], text)


async def _own_applications(user: CurrentUser, text: str, words: list) -> list:
    rows = await get_db()[Collections.APPLICATIONS].find(
        {"applicant_user_id": user.id, "deleted_at": None}, {"job_id": 1, "company_id": 1, "status": 1}
    ).sort("applied_at", -1).limit(_MAX_OWN).to_list(_MAX_OWN)
    jobs = await _names(Collections.JOBS, (r.get("job_id") for r in rows), "title")
    companies = await _names(Collections.COMPANIES, (r.get("company_id") for r in rows), "name")
    items = [{"id": str(r["_id"]), "title": jobs.get(r.get("job_id")) or "", "subtitle": companies.get(r.get("company_id")),
              "status": r.get("status")} for r in rows]
    return _best([i for i in items if i["title"] and _matches(words, i["title"], i["subtitle"])], text)


async def _own_cvs(user: CurrentUser, text: str, words: list) -> list:
    rows = await get_db()[Collections.CVS].find(
        {"owner_user_id": user.id, "deleted_at": None, "$and": _all_words(words, ["display_name", "filename"])},
        {"display_name": 1, "filename": 1}).sort("created_at", -1).limit(_POOL).to_list(_POOL)
    return _best([{"id": str(r["_id"]), "title": r.get("display_name") or r.get("filename") or ""} for r in rows], text)


async def _hr_jobs(user: CurrentUser, text: str, words: list) -> list:
    rows = await get_db()[Collections.JOBS].find(
        {**await get_job_scope_filter(user), "deleted_at": None, "$and": _all_words(words, ["title"])},
        {"title": 1, "status": 1}).sort("created_at", -1).limit(_POOL).to_list(_POOL)
    return _best([{"id": str(r["_id"]), "title": r.get("title") or "", "status": r.get("status")} for r in rows], text)


async def _hr_candidates(user: CurrentUser, text: str, words: list) -> list:
    db = get_db()
    jobs = {str(j["_id"]): j.get("title") or "" for j in await db[Collections.JOBS].find(
        {**await get_job_scope_filter(user), "deleted_at": None}, {"title": 1}).to_list(None)}
    names = ["cv_snapshot.candidate_info.full_name", "cv_snapshot.display_name"]
    per_word = [{"$or": [*({field: word_regex(word)} for field in names),
                         {"job_id": {"$in": [jid for jid, title in jobs.items() if _matches([word], title)]}}]} for word in words]
    rows = await db[Collections.APPLICATIONS].find(
        {"$and": [await get_application_scope_filter(user), {"job_id": {"$in": list(jobs)}}, *per_word], "deleted_at": None},
        {"job_id": 1, "status": 1, "cv_snapshot.candidate_info.full_name": 1, "cv_snapshot.display_name": 1, "cv_snapshot.filename": 1},
    ).sort("applied_at", -1).limit(_POOL).to_list(_POOL)
    return _best([{"id": str(r["_id"]), "title": wf.candidate_name(r), "subtitle": jobs.get(r.get("job_id")),
                   "status": r.get("status"), "job_id": r.get("job_id")} for r in rows], text)


async def _hr_interviews(user: CurrentUser, text: str, words: list) -> list:
    query = {"company_id": user.company_id, "status": "scheduled", "deleted_at": None,
             "scheduled_time": {"$gte": datetime.now(timezone.utc) - timedelta(hours=1)}}
    if is_hr_member(user):
        query["$or"] = [{"job_id": {"$in": await member_job_ids(user)}}, {"interviewers": user.id}]
    db = get_db()
    rounds = await db[Collections.INTERVIEWS].find(
        query, {"application_id": 1, "job_id": 1, "round_name": 1, "scheduled_time": 1}
    ).sort("scheduled_time", 1).limit(_MAX_OWN).to_list(_MAX_OWN)
    applications = {str(a["_id"]): wf.candidate_name(a) for a in await db[Collections.APPLICATIONS].find(
        {"_id": {"$in": _ids(r.get("application_id") for r in rounds)}},
        {"cv_snapshot.candidate_info.full_name": 1, "cv_snapshot.display_name": 1, "cv_snapshot.filename": 1}).to_list(None)} if rounds else {}
    jobs = await _names(Collections.JOBS, (r.get("job_id") for r in rounds), "title")
    items = [{"id": str(r["_id"]), "title": applications.get(r.get("application_id")) or "Ứng viên",
              "subtitle": f"{r.get('round_name') or ''} · {jobs.get(r.get('job_id')) or ''}", "at": wf.as_utc(r["scheduled_time"]).isoformat()}
             for r in rounds]
    # The nearest round first, not the best title.
    return [i for i in items if _matches(words, i["title"], i["subtitle"])][:PER_GROUP]


async def _admin_find(collection: str, words: list, fields: list, extra: dict | None = None, deleted: bool = True) -> list:
    query = {"$and": _all_words(words, fields), **({"deleted_at": None} if deleted else {})}
    return await get_db()[collection].find(query, {f: 1 for f in [*fields, *(extra or {})]}).sort("created_at", -1).limit(_POOL).to_list(_POOL)


async def _admin_groups(text: str, words: list) -> dict:
    companies = await _admin_find(Collections.COMPANIES, words, ["name", "tax_code"], {"status": 1})
    users = await _admin_find(Collections.USERS, words, ["full_name", "email"], {"role": 1})
    orders = await _admin_find(Collections.ORDERS, words, ["order_code", "plan_name"], {"status": 1}, deleted=False)
    tickets = await _admin_find(Collections.SUPPORT_TICKETS, words, ["ticket_number", "subject"], {"status": 1})
    posts = await _admin_find(Collections.BLOG_POSTS, words, ["title"], {"slug": 1})
    return {
        "companies": _best([{"id": str(c["_id"]), "title": c.get("name") or "", "subtitle": c.get("tax_code"), "status": c.get("status")} for c in companies], text),
        "users": _best([{"id": str(u["_id"]), "title": u.get("full_name") or u.get("email") or "", "subtitle": u.get("email"), "status": u.get("role")} for u in users], text),
        "orders": _best([{"id": o.get("order_code"), "title": o.get("order_code") or "", "subtitle": o.get("plan_name"), "status": o.get("status")} for o in orders], text),
        "tickets": _best([{"id": str(s["_id"]), "title": s.get("subject") or "", "subtitle": s.get("ticket_number"), "status": s.get("status")} for s in tickets], text),
        "posts": _best([{"id": str(p["_id"]), "title": p.get("title") or ""} for p in posts], text),
    }


async def quick_search(user: CurrentUser, text: str) -> list:
    """[{"key": "jobs", "items": [...]}, ...] in display order, without the empty groups."""
    words = split_words(text)
    if not words:
        return []
    if user.role == UserRole.ADMIN.value:
        groups = await _admin_groups(text, words)
    elif user.role in (UserRole.HR_OWNER.value, UserRole.HR_MEMBER.value):
        if not user.company_id:
            return []
        groups = {
            "hr_jobs": await _hr_jobs(user, text, words),
            "candidates": await _hr_candidates(user, text, words),
            "interviews": await _hr_interviews(user, text, words),
        }
    elif user.role == UserRole.APPLICANT.value:
        groups = {
            "applications": await _own_applications(user, text, words),
            "cvs": await _own_cvs(user, text, words),
            "jobs": await _public_jobs(text, words),
            "public_companies": await _public_companies(text, words),
        }
    else:
        return []
    return [{"key": key, "items": items} for key, items in groups.items() if items]
