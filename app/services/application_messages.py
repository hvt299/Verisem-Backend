"""Messages between HR and an applicant about one application (30/12 business review, section 3).

Kept inside the application (`messages`, at most MAX_MESSAGES), like its notes and history. HR may
always write; the applicant may write once HR wrote first or invited them to an interview, so that
a job with hundreds of applicants does not become a flood of messages."""
import uuid
from datetime import datetime, timezone
from typing import Optional

from bson import ObjectId
from fastapi import HTTPException

from app.repositories.application_repository import ApplicationRepository
from app.schemas.common_schema import ApplicationStatus as S

HR, APPLICANT = "hr", "applicant"
MAX_MESSAGES = 200
OPEN_TO_APPLICANT = {S.INTERVIEW.value, S.OFFERED.value, S.HIRED.value}


def applicant_may_write(app: dict) -> bool:
    if app.get("status") in (S.WITHDRAWN.value, S.EXPIRED.value) or app.get("applicant_anonymized_at"):
        return False
    return app.get("status") in OPEN_TO_APPLICANT or any(m.get("from") == HR for m in app.get("messages") or [])


def summary(app: dict, side: str) -> dict:
    """For the lists: how many messages, and how many this side has not read."""
    messages = app.get("messages") or []
    return {"message_count": len(messages),
            "unread_messages": sum(1 for m in messages if m.get("from") != side and not m.get("read_at"))}


async def add(app: dict, side: str, user_id: str, text: str) -> dict:
    text = (text or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="Tin nhắn không được để trống")
    if app.get("applicant_anonymized_at"):
        raise HTTPException(status_code=409, detail="Hồ sơ này đã ẩn danh nên không nhắn tin được nữa")
    if not app.get("applicant_user_id"):
        raise HTTPException(status_code=409, detail="Ứng viên này không có tài khoản Verisem. Hãy liên hệ qua email hoặc điện thoại.")
    if len(app.get("messages") or []) >= MAX_MESSAGES:
        raise HTTPException(status_code=409, detail="Cuộc trao đổi đã đạt giới hạn tin nhắn. Hãy tiếp tục qua email hoặc điện thoại.")
    message = {"id": uuid.uuid4().hex, "from": side, "user_id": user_id, "text": text,
               "at": datetime.now(timezone.utc), "read_at": None}
    await ApplicationRepository.update_custom({"_id": ObjectId(app["id"])}, {"$push": {"messages": message}})
    return message


async def read(app: dict, side: str, names: Optional[dict] = None) -> list:
    """The thread as this side sees it; the other side's messages become read."""
    messages = app.get("messages") or []
    if any(m.get("from") != side and not m.get("read_at") for m in messages):
        now = datetime.now(timezone.utc)
        await ApplicationRepository.update_custom(
            {"_id": ObjectId(app["id"])},
            {"$set": {f"messages.{i}.read_at": now for i, m in enumerate(messages)
                      if m.get("from") != side and not m.get("read_at")}})
    return [{"id": m.get("id"), "from": m.get("from"), "mine": m.get("from") == side, "text": m.get("text"), "at": m.get("at"),
             # The applicant writes to the company, not to a named employee.
             "sender_name": (names or {}).get(m.get("user_id")) if side == HR and m.get("from") == HR else None}
            for m in messages]
