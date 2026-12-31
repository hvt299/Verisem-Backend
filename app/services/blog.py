"""Articles of the career handbook.

status: draft | published | archived. A published post whose `published_at` is still to come is
"scheduled": it shows up by itself when the time comes, no job has to run. Deleting only sets
`deleted_at`; a restored post comes back as a draft.

Posts written before 31/12/2026 have no `status`: they are read from `is_published`, `created_at` and
`thumbnail_url` (scripts/migrate_blog_posts.py adds the new fields). The version of the app without
this service reads the same database, so `_mirror` keeps its fields right; drop it once that version is gone.
"""
import math
import re
from datetime import datetime, timezone
from typing import List, Optional

import unidecode
from bson import ObjectId
from fastapi import HTTPException, Request
from pymongo.errors import DuplicateKeyError

from app.core.html_sanitizer import sanitize_article_html
from app.database.config import Collections, get_db
from app.schemas.common_schema import AuditAction
from app.services.audit_service import log_action
from app.services.domain.subscription_service import as_aware
from app.services.quick_search import _all_words, split_words
from app.services.storage_service import upload_file_to_cloudinary

STATES = ("draft", "scheduled", "published", "archived", "deleted")
IMAGE_TYPES = {"image/jpeg", "image/png", "image/webp", "image/gif"}  # no SVG: it can carry a script
IMAGE_MAX_SIZE = 5 * 1024 * 1024
EDITOR_NAME = "Ban biên tập Verisem"
_LIST_FIELDS = {"content_html": 0}


def _posts():
    return get_db()[Collections.BLOG_POSTS]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def state_query(state: str, now: Optional[datetime] = None) -> dict:
    now = now or _now()
    if state == "deleted":
        return {"deleted_at": {"$ne": None}}
    return {"deleted_at": None, **{
        "published": {"$or": [{"status": "published", "published_at": {"$lte": now}}, {"status": None, "is_published": True}]},
        "scheduled": {"status": "published", "published_at": {"$gt": now}},
        "draft": {"$or": [{"status": "draft"}, {"status": None, "is_published": {"$ne": True}}]},
        "archived": {"status": "archived"},
    }[state]}


def state_of(doc: dict, now: Optional[datetime] = None) -> str:
    if doc.get("deleted_at"):
        return "deleted"
    status = doc.get("status") or ("published" if doc.get("is_published") else "draft")
    return "scheduled" if status == "published" and doc.get("published_at") and as_aware(doc["published_at"]) > (now or _now()) else status


def _was_public(doc: dict) -> bool:
    """Its address may have been shared, so it can no longer change."""
    at = as_aware(doc.get("published_at"))
    return bool(at and at <= _now()) if doc.get("status") else bool(doc.get("is_published"))


def text_of(html: Optional[str]) -> str:
    return " ".join(re.sub(r"<[^>]+>|&nbsp;", " ", html or "").split())


def reading_minutes(html: str) -> int:
    return max(1, math.ceil(len(text_of(html).split()) / 200))


def slugify(text: str) -> str:
    return re.sub(r"[\s-]+", "-", re.sub(r"[^a-z0-9\s-]", "", unidecode.unidecode(text or "").lower())).strip("-")[:120].strip("-")


def missing(doc: dict) -> List[str]:
    """What a post still needs before it can be published."""
    cover = present(doc)["cover"] or {}
    return [name for name, there in (
        ("title", (doc.get("title") or "").strip()), ("category", doc.get("category")), ("summary", (doc.get("summary") or "").strip()),
        ("content", text_of(doc.get("content_html"))), ("cover", cover.get("url")), ("cover_alt", not cover.get("url") or cover.get("alt"))) if not there]


def present(doc: dict) -> dict:
    """One shape for old and new posts. Nothing is made up: what is missing stays empty."""
    old = not doc.get("status")
    image = doc.get("banner_url") or doc.get("thumbnail_url")
    return {
        "id": str(doc.get("_id") or doc.get("id") or ""), "slug": doc.get("slug"), "title": doc.get("title") or "", "category": doc.get("category"),
        "target_audience": doc.get("target_audience") or "all", "summary": doc.get("summary") or "", "tags": doc.get("tags") or [],
        "key_takeaways": doc.get("key_takeaways") or [],
        "cover": ({"url": image, "alt": "", "credit": ""} if image else None) if old else doc.get("cover"),
        "author": {"name": doc.get("author_name") or EDITOR_NAME, "role": "", "bio": ""} if old else doc.get("author") or {"name": EDITOR_NAME, "role": "", "bio": ""},
        "is_featured": bool(doc.get("is_featured")), "reading_time_minutes": doc.get("reading_time_minutes") or 1, "view_count": doc.get("view_count") or 0,
        "published_at": as_aware(doc.get("published_at") or (doc.get("created_at") if old and doc.get("is_published") else None)),
        "created_at": as_aware(doc.get("created_at")), "updated_at": as_aware(doc.get("updated_at")),
        **({"content_html": doc["content_html"] or ""} if "content_html" in doc else {}),
    }


def _search(q: Optional[str]) -> dict:
    words = split_words(q or "")
    return {"$and": _all_words(words, ["title", "summary", "tags"])} if words else {}


# ---------------------------------------------------------------- public pages

async def public_list(q: Optional[str], category: Optional[str], audience: Optional[str], tag: Optional[str], sort: str, page: int, limit: int) -> dict:
    """One page of posts without their text. The featured post is returned apart, on the first page and
    only when nothing narrows the list. `categories` counts the posts of the same audience."""
    base = state_query("published")
    if audience in ("applicant", "hr"):
        base = {"$and": [base, {"target_audience": {"$in": [audience, "all", None]}}]}
    query = {"$and": [base, _search(q), {"category": category} if category else {}, {"tags": tag} if tag else {}]}
    query["$and"] = [part for part in query["$and"] if part]
    narrowed = bool((q or "").strip() or category or tag)
    featured = None
    if not narrowed and sort == "latest":
        featured = await _posts().find_one({"$and": [base, {"is_featured": True}]}, _LIST_FIELDS, sort=[("published_at", -1), ("created_at", -1)])
        if featured:
            query["$and"].append({"_id": {"$ne": featured["_id"]}})
    order = [("view_count", -1)] if sort == "popular" else []
    rows = await _posts().find(query, _LIST_FIELDS).sort([*order, ("published_at", -1), ("created_at", -1), ("_id", -1)]).skip((page - 1) * limit).limit(limit).to_list(limit)
    counts = await _posts().aggregate([{"$match": base}, {"$group": {"_id": "$category", "n": {"$sum": 1}}}]).to_list(None)
    return {"data": [present(r) for r in rows], "total": await _posts().count_documents(query), "page": page, "limit": limit,
            "featured": present(featured) if featured and page == 1 else None, "categories": {c["_id"]: c["n"] for c in counts if c["_id"]}}


async def _related(post: dict) -> List[dict]:
    same = [{"category": post.get("category")}, {"tags": {"$in": post.get("tags") or []}}]
    rows = await _posts().find({"$and": [state_query("published"), {"_id": {"$ne": post["_id"]}}, {"$or": same}]}, _LIST_FIELDS).sort(
        [("published_at", -1), ("created_at", -1)]).to_list(200)
    tags = set(post.get("tags") or [])
    return [present(r) for r in sorted(rows, key=lambda r: -(2 * len(tags & set(r.get("tags") or [])) + (r.get("category") == post.get("category"))))[:3]]


async def public_detail(slug: str, request: Request, track: bool) -> dict:
    from app.services.view_counter import should_count
    post = await _posts().find_one({"$and": [state_query("published"), {"slug": slug}]})
    if not post:
        raise HTTPException(status_code=404, detail="Không tìm thấy bài viết")
    if track and should_count(request, "blog", str(post["_id"])):
        await _posts().update_one({"_id": post["_id"]}, {"$inc": {"view_count": 1}})
        post["view_count"] = (post.get("view_count") or 0) + 1
    return {**present(post), "related": await _related(post)}


# ---------------------------------------------------------------- admin

async def admin_list(state: Optional[str], q: Optional[str], category: Optional[str], audience: Optional[str], page: int, limit: int) -> dict:
    now = _now()
    narrow = [p for p in (_search(q), {"category": category} if category else {}, {"target_audience": audience} if audience else {}) if p]

    def query(state_name: Optional[str]) -> dict:
        return {"$and": [state_query(state_name, now) if state_name else {"deleted_at": None}, *narrow]}
    rows = await _posts().find(query(state)).sort([("updated_at", -1), ("_id", -1)]).skip((page - 1) * limit).limit(limit).to_list(limit)
    data = [{**present(r), "state": state_of(r, now), "missing": missing(r)} for r in rows]
    for row in data:
        row.pop("content_html", None)
    counts = {name: await _posts().count_documents(query(name)) for name in STATES}
    return {"data": data, "total": counts[state] if state else sum(counts.values()) - counts["deleted"], "page": page, "limit": limit, "counts": counts}


async def _get(post_id: str) -> dict:
    post = await _posts().find_one({"_id": ObjectId(post_id)}) if ObjectId.is_valid(post_id) else None
    if not post:
        raise HTTPException(status_code=404, detail="Không tìm thấy bài viết")
    return post


def _admin_view(post: dict) -> dict:
    return {**present(post), "state": state_of(post), "missing": missing(post), "slug_locked": _was_public(post)}


async def admin_get(post_id: str) -> dict:
    return _admin_view(await _get(post_id))


async def _free_slug(wanted: str, own_id=None) -> str:
    base = slugify(wanted) or "bai-viet"
    slug, n = base, 2
    while await _posts().find_one({"slug": slug, "_id": {"$ne": own_id}}, {"_id": 1}):
        slug, n = f"{base}-{n}", n + 1
    return slug


def _mirror(post: dict) -> dict:
    """Fields the earlier version of the app reads."""
    return {"is_published": state_of(post) == "published", "thumbnail_url": (post.get("cover") or {}).get("url") or "", "banner_url": None,
            "author_name": (post.get("author") or {}).get("name") or EDITOR_NAME}


async def _write(post: dict, changes: dict) -> dict:
    """Save the changes, moving an old post to the new fields on the way."""
    if not post.get("status"):
        view = present(post)
        changes = {"status": state_of(post) if not post.get("deleted_at") else "draft", "published_at": view["published_at"], "cover": view["cover"], "author": view["author"], **changes}
    after = {**post, **changes}
    changes = {**changes, **_mirror(after), "updated_at": _now()}
    try:
        await _posts().update_one({"_id": post["_id"]}, {"$set": changes})
    except DuplicateKeyError:
        raise HTTPException(status_code=409, detail="Đường dẫn này vừa được bài khác dùng. Hãy lưu lại.")
    if changes.get("is_featured"):  # one at a time
        await _posts().update_many({"_id": {"$ne": post["_id"]}, "is_featured": True}, {"$set": {"is_featured": False}})
    return {**post, **changes}


async def save(post_id: Optional[str], payload, admin) -> dict:
    changes = payload.model_dump(exclude_unset=True, mode="json")
    if "content_html" in changes:
        changes["content_html"] = sanitize_article_html(changes["content_html"])
        changes["reading_time_minutes"] = reading_minutes(changes["content_html"])
    if "title" in changes:
        changes["title"] = " ".join((changes["title"] or "").split())
        if not changes["title"]:
            raise HTTPException(status_code=400, detail="Bài viết cần có tiêu đề")
    if "summary" in changes:
        changes["summary"] = changes["summary"].strip()
    if changes.get("author") is not None:
        changes["author"] = {**changes["author"], "name": changes["author"].get("name", "").strip() or EDITOR_NAME}

    if post_id is None:
        if not changes.get("title"):
            raise HTTPException(status_code=400, detail="Bài viết cần có tiêu đề")
        now = _now()
        post = {**payload.model_dump(mode="json"), "author": {"name": EDITOR_NAME, "role": "", "bio": ""}, "reading_time_minutes": 1, **changes,
                "slug": await _free_slug(changes.get("slug") or changes["title"]), "status": "draft", "published_at": None, "view_count": 0,
                "created_by_admin_id": admin.id, "created_at": now, "updated_at": now, "deleted_at": None}
        post = {**post, **_mirror(post)}
        try:
            post["_id"] = (await _posts().insert_one(post)).inserted_id
        except DuplicateKeyError:
            raise HTTPException(status_code=409, detail="Đường dẫn này vừa được bài khác dùng. Hãy lưu lại.")
        if post["is_featured"]:
            await _write(post, {"is_featured": True})
        await log_action(actor_id=admin.id, actor_role=admin.role, action=AuditAction.BLOG_CREATED, target_type="blog_post", target_id=str(post["_id"]), note=f"Tạo bài: {post['title']}")
        return _admin_view(post)

    post = await _get(post_id)
    if post.get("deleted_at"):
        raise HTTPException(status_code=409, detail="Bài đã xóa. Hãy khôi phục trước khi sửa.")
    if _was_public(post):
        if changes.pop("slug", None) not in (None, "", post["slug"]):
            raise HTTPException(status_code=400, detail="Bài đã từng đăng nên không đổi được đường dẫn")
    elif "slug" in changes or "title" in changes:
        changes["slug"] = await _free_slug(changes.get("slug") or (post["slug"] if "slug" not in changes else changes.get("title") or post["title"]), post["_id"])
    state = state_of(post)
    if state in ("published", "scheduled"):  # what readers get may not lose a required part
        gone = [m for m in missing({**post, **changes, "status": post.get("status") or "published", "cover": changes.get("cover", present(post)["cover"])}) if m not in missing(post)]
        if gone:
            raise HTTPException(status_code=422, detail={"code": "BLOG_INCOMPLETE", "missing": gone, "message": "Bài đang đăng không được thiếu phần bắt buộc"})
    post = await _write(post, changes)
    if state != "draft":  # drafts are saved every few seconds
        await log_action(actor_id=admin.id, actor_role=admin.role, action=AuditAction.BLOG_UPDATED, target_type="blog_post", target_id=post_id, note=f"Sửa bài: {post['title']}")
    return _admin_view(post)


async def act(ids: List[str], action: str, at: Optional[datetime], admin) -> dict:
    """Move posts to another state. Posts that cannot are returned with the reason."""
    now, done, skipped = _now(), [], []
    at = as_aware(at)
    for post_id in dict.fromkeys(ids):
        post = await _get(post_id)
        state = state_of(post, now)
        if (action == "restore") != (state == "deleted"):
            skipped.append({"id": post_id, "title": post.get("title"), "missing": []})
            continue
        if action == "publish":
            if state == "published" and not at:
                continue
            lacks = missing(post) if state != "published" else []
            if lacks:
                skipped.append({"id": post_id, "title": post.get("title"), "missing": lacks})
                continue
            before = present(post)["published_at"]
            changes = {"status": "published", "published_at": at or (before if before and before <= now else now)}
        elif action == "delete":
            changes = {"deleted_at": now, "is_featured": False}
        else:  # draft, archive, restore
            before = present(post)["published_at"]
            changes = {"status": "archived" if action == "archive" else "draft", "published_at": before if before and before <= now else None}
            if action == "restore":
                changes["deleted_at"] = None
            else:
                changes["is_featured"] = False
        await _write(post, changes)
        done.append(post_id)
        await log_action(actor_id=admin.id, actor_role=admin.role, action=AuditAction.BLOG_DELETED if action == "delete" else AuditAction.BLOG_UPDATED,
                         target_type="blog_post", target_id=post_id, note=f"{action}: {post.get('title')}" + (f" ({at:%d/%m/%Y %H:%M} UTC)" if at else ""))
    return {"status": "success", "done": done, "skipped": skipped}


async def upload_image(file) -> dict:
    if file.content_type not in IMAGE_TYPES:
        raise HTTPException(status_code=400, detail="Chỉ chấp nhận ảnh JPG, PNG, WEBP hoặc GIF")
    content = await file.read(IMAGE_MAX_SIZE + 1)
    if len(content) > IMAGE_MAX_SIZE:
        raise HTTPException(status_code=400, detail="Ảnh vượt quá giới hạn 5MB")
    try:
        return {"status": "success", "url": await upload_file_to_cloudinary(content, file.filename or "blog_image", target_folder="blog_images")}
    except Exception:
        raise HTTPException(status_code=500, detail="Không thể tải ảnh lên lúc này")

