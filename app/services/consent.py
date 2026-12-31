"""Consent to the Terms and the Privacy Policy after sign-up.

A new consent is asked (blocking window at the next sign-in) only when a purpose, a kind of data or
a recipient changes: move CONSENT_SINCE to that version. For any other edit of the text, changing
TERMS_VERSION shows a notice. Accounts created before consents were stored are asked once.
"""
from datetime import datetime, timezone
from typing import Optional

from bson import ObjectId
from fastapi import HTTPException

from app.repositories.user_repository import UserRepository
from app.schemas.common_schema import UserRole

# Version of the Terms and Privacy Policy shown on the website (Verisem-Web locales/*/legal.json; the date is
# in terms.hero.desc and privacy.hero.desc of public_pages.json). Change it whenever either text changes.
TERMS_VERSION = "2026-12-31"
CONSENT_SINCE = "2026-12-31"


def required(role: str) -> list:
    if role == UserRole.ADMIN.value:
        return []
    return ["terms", "personal_data", *(["ai_transfer_abroad"] if role == UserRole.APPLICANT.value else [])]


def _latest(user: dict, purpose: str) -> dict:
    return next((c for c in reversed(user.get("consents") or []) if c.get("purpose") == purpose), {})


def state(user: dict) -> Optional[dict]:
    """What the web app asks: {"ask": [purposes]}, {"notice": version}, or None."""
    purposes = required(user.get("role") or "")
    if not purposes or user.get("processing_stopped_at"):
        return None
    ask = [p for p in purposes if not _latest(user, p).get("granted") or _latest(user, p).get("version", "") < CONSENT_SINCE]
    if ask:
        return {"ask": ask, "version": TERMS_VERSION}
    seen = max([user.get("policy_seen") or "", *(_latest(user, p)["version"] for p in purposes)])
    return {"notice": TERMS_VERSION} if seen < TERMS_VERSION else None


def entries(purposes: list, granted: bool = True) -> list:
    now = datetime.now(timezone.utc)
    return [{"purpose": p, "granted": granted, "version": TERMS_VERSION, "at": now} for p in purposes]


async def accept(user_id: str, purposes: list) -> dict:
    user = await UserRepository.get_by_id(user_id) or {}
    ask = (state(user) or {}).get("ask") or []
    if not set(ask) <= set(purposes):
        raise HTTPException(status_code=400, detail="Hãy tích đủ các ô đồng ý bắt buộc để tiếp tục")
    if ask:
        await UserRepository.update_custom({"_id": ObjectId(user_id)}, {"$push": {"consents": {"$each": entries(ask)}}})
    return {"status": "success", "message": "Đã ghi nhận đồng ý"}


async def notice_seen(user_id: str) -> None:
    await UserRepository.update(user_id, {"policy_seen": TERMS_VERSION})
