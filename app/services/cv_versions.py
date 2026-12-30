"""A newer CV of someone already in the company's pool (L7).

The upload used to answer "already there" and drop the new file, so the pool kept the old CV forever.
Now the parsed file waits as a hidden document (`deleted_at` set, `pending_replace_of`) until HR
answers. "Replace" shows it in place of the old one; the old document stays, hidden, because
applications made with it are still scored and shown with that version.
"""
import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

from bson import ObjectId
from fastapi import HTTPException

from app.repositories.cv_repository import CVRepository
from app.repositories.user_interactions_repository import TalentPoolRepository
from app.services.storage_service import delete_file_from_cloudinary

logger = logging.getLogger(__name__)
KEEP_UNANSWERED_DAYS = 7


def version_ids(cv: dict) -> list:
    """The CV and its earlier versions."""
    return [str(cv.get("id") or cv.get("_id"))] + [v["cv_id"] for v in cv.get("previous_versions") or []]


async def _discard(pending: dict) -> None:
    """Forget a file HR did not keep. The empty document stays: it counts in the monthly upload quota."""
    if pending.get("file_url"):
        await delete_file_from_cloudinary(pending["file_url"])
    await CVRepository.update_custom(
        {"_id": ObjectId(pending["id"])},
        {"$set": {"discarded_at": datetime.now(timezone.utc)},
         "$unset": {f: "" for f in ("pending_replace_of", "file_url", "raw_text", "cv_vector_ref", "candidate_info",
                                    "extracted_skills", "filename")}}, include_deleted=True)


async def save_pending(existing: dict, record: dict) -> str:
    """Keep the new file aside until HR answers; a file they never answered about is dropped."""
    for old in await CVRepository.find_many({"pending_replace_of": existing["id"]}, projection={"file_url": 1},
                                            limit=0, include_deleted=True):
        await _discard(old)
    return await CVRepository.create({**record, "pending_replace_of": existing["id"],
                                      "deleted_at": datetime.now(timezone.utc)})


async def drop_unanswered(now: Optional[datetime] = None) -> int:
    """HR closed the page without choosing: the old CV stays and the file is not kept for ever."""
    limit = (now or datetime.now(timezone.utc)) - timedelta(days=KEEP_UNANSWERED_DAYS)
    waiting = await CVRepository.find_many({"pending_replace_of": {"$ne": None}, "deleted_at": {"$lt": limit}},
                                           projection={"file_url": 1}, limit=0, include_deleted=True)
    dropped = 0
    for pending in waiting:
        try:
            await _discard(pending)
            dropped += 1
        except Exception:
            logger.exception("Could not drop the unanswered CV version %s", pending["id"])
    return dropped


async def answer(pending_id: str, replace: bool, scope: dict, user_id: str, company_id: str) -> Optional[str]:
    """Returns the id of the CV now shown in the pool."""
    pending = await CVRepository.get_by_id(pending_id, {"company_id": company_id, "pending_replace_of": {"$ne": None}},
                                           include_deleted=True)
    if not pending:
        raise HTTPException(status_code=404, detail="Bản CV mới không còn. Hãy tải file lên lại.")
    old = await CVRepository.find_one({**scope, "_id": ObjectId(pending["pending_replace_of"])})
    if not old:
        raise HTTPException(status_code=404, detail="Không tìm thấy CV cũ trong kho, hoặc bạn không có quyền thay")
    if not replace:
        await _discard(pending)
        return old["id"]

    now = datetime.now(timezone.utc)
    # The old one is hidden first and only once: a double click cannot replace twice.
    hidden = await CVRepository.update(old["id"], {"deleted_at": now, "superseded_by": pending["id"]},
                                       extra_query={"deleted_at": None})
    if not hidden:
        raise HTTPException(status_code=409, detail="CV này vừa được thay. Hãy tải lại trang.")
    version = {"cv_id": old["id"], "filename": old.get("filename"), "file_url": old.get("file_url"),
               "uploaded_at": old.get("created_at"), "replaced_at": now, "replaced_by_user_id": user_id}
    await CVRepository.update_custom({"_id": ObjectId(pending["id"])}, {
        "$set": {"deleted_at": None, "previous_versions": (old.get("previous_versions") or []) + [version],
                 # whoever could see and manage the person's CV keeps that
                 "uploaded_by_user_id": old.get("uploaded_by_user_id"), "version_uploaded_by": user_id,
                 "pool_tags": old.get("pool_tags") or [], "pool_note": old.get("pool_note")},
        "$unset": {"pending_replace_of": ""}}, include_deleted=True)
    await TalentPoolRepository.update_many({"company_id": company_id, "applicant_user_id": old["id"]},
                                           {"applicant_user_id": pending["id"]})  # legacy bookmarks by CV id
    return pending["id"]
