"""What only the HR of a company sees and shares: invitations still waiting (H7), message templates
(H6), people not to contact again (H8) and the rules that the Owner approves offers and new jobs (H5).

Kept in one field of the company document (`hr_workspace`), so no collection is added. The field
never leaves CompanyRepository: it is read only through load().
"""
from datetime import datetime, timedelta, timezone
from typing import Optional
from uuid import uuid4

from bson import ObjectId
from fastapi import HTTPException

from app.database.config import Collections, get_db
from app.repositories.company_repository import CompanyRepository
from app.schemas.common_schema import UserRole

FIELD = "hr_workspace"
MAX_TEMPLATES = 50
INVITATION_DAYS = 7
KEEP_EXPIRED_DAYS = 30


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


async def load(company_id: Optional[str]) -> dict:
    if not ObjectId.is_valid(company_id or ""):
        return {}
    doc = await get_db()[Collections.COMPANIES].find_one({"_id": ObjectId(company_id)}, {FIELD: 1})
    return (doc or {}).get(FIELD) or {}


async def _write(company_id: str, update: dict, **query) -> int:
    return await CompanyRepository.update_custom({"_id": ObjectId(company_id), **query}, update)


async def _append(company_id: str, name: str, entry: dict) -> dict:
    entry = {"id": uuid4().hex, **entry}
    await _write(company_id, {"$push": {f"{FIELD}.{name}": entry}})
    return entry


async def _remove(company_id: str, name: str, entry_id: str) -> None:
    await _write(company_id, {"$pull": {f"{FIELD}.{name}": {"id": entry_id}}})


# ---------------------------------------------------------------- H7: invitations still waiting

async def save_invitation(company_id: str, email: str, invited_by: str, department_id: Optional[str],
                          department_roles: Optional[list]) -> dict:
    """One waiting invitation per address: inviting again renews it, and its earlier link keeps working."""
    now = datetime.now(timezone.utc)
    waiting = (await load(company_id)).get("invitations") or []
    for old in waiting:
        if _aware(old["expires_at"]) < now - timedelta(days=KEEP_EXPIRED_DAYS):
            await _remove(company_id, "invitations", old["id"])
    earlier = next((i for i in waiting if i["email"].lower() == email.lower()), None)
    if earlier:
        await _remove(company_id, "invitations", earlier["id"])
    return await _append(company_id, "invitations", {
        **({"id": earlier["id"]} if earlier else {}), "email": email, "invited_by_user_id": invited_by,
        "department_id": department_id, "department_roles": department_roles or [],
        "sent_at": now, "expires_at": now + timedelta(days=INVITATION_DAYS),
        "times_sent": (earlier or {}).get("times_sent", 0) + 1})


async def invitations(company_id: str) -> list:
    now = datetime.now(timezone.utc)
    rows = [{**i, "expired": _aware(i["expires_at"]) <= now} for i in (await load(company_id)).get("invitations") or []
            if _aware(i["expires_at"]) >= now - timedelta(days=KEEP_EXPIRED_DAYS)]
    return sorted(rows, key=lambda i: _aware(i["sent_at"]), reverse=True)


async def invitation(company_id: str, invitation_id: Optional[str]) -> Optional[dict]:
    return next((i for i in (await load(company_id)).get("invitations") or [] if i["id"] == invitation_id), None)


async def close_invitation(company_id: str, invitation_id: Optional[str]) -> None:
    if invitation_id:
        await _remove(company_id, "invitations", invitation_id)


# ---------------------------------------------------------------- H6: message templates

async def save_template(company_id: str, user, name: str, kind: str, body: str, template_id: Optional[str] = None) -> dict:
    templates = (await load(company_id)).get("message_templates") or []
    if any(t["name"].strip().lower() == name.lower() and t["id"] != template_id for t in templates):
        raise HTTPException(status_code=409, detail="Đã có mẫu cùng tên. Hãy đặt tên khác.")
    fields = {"name": name, "kind": kind, "body": body, "updated_at": datetime.now(timezone.utc)}
    if not template_id:
        if len(templates) >= MAX_TEMPLATES:
            raise HTTPException(status_code=409, detail=f"Thư viện đã có {MAX_TEMPLATES} mẫu. Hãy xóa mẫu không dùng nữa.")
        return await _append(company_id, "message_templates", {**fields, "created_by_user_id": user.id})
    template = _own(templates, template_id, user, "Không tìm thấy mẫu tin nhắn", "Chỉ người tạo hoặc Owner mới sửa được mẫu này")
    changed = {**template, **fields}
    await _write(company_id, {"$set": {f"{FIELD}.message_templates.$": changed}},
                 **{f"{FIELD}.message_templates.id": template_id})
    return changed


async def delete_template(company_id: str, user, template_id: str) -> None:
    _own((await load(company_id)).get("message_templates") or [], template_id, user,
         "Không tìm thấy mẫu tin nhắn", "Chỉ người tạo hoặc Owner mới xóa được mẫu này")
    await _remove(company_id, "message_templates", template_id)


def may_change(entry: dict, user) -> bool:
    return user.role == UserRole.HR_OWNER.value or entry.get("created_by_user_id") == user.id


def _own(entries: list, entry_id: str, user, missing: str, refused: str) -> dict:
    entry = next((e for e in entries if e["id"] == entry_id), None)
    if not entry:
        raise HTTPException(status_code=404, detail=missing)
    if not may_change(entry, user):
        raise HTTPException(status_code=403, detail=refused)
    return entry


# ---------------------------------------------------------------- H8: do not contact again

class DoNotContact:
    """The labels of a company, looked up by any of the ids a person is known by."""

    def __init__(self, entries: list, names: Optional[dict] = None, user=None):
        self.entries, self.names, self.user = entries or [], names or {}, user

    def find(self, *, user_id: Optional[str] = None, email: Optional[str] = None, cv_ids: tuple = ()) -> Optional[dict]:
        email = (email or "").strip().lower()
        for e in self.entries:
            if (user_id and user_id == e.get("user_id")) or (email and email in (e.get("emails") or [])) \
                    or any(c and c in (e.get("cv_ids") or []) for c in cv_ids):
                return {"id": e["id"], "reason": e["reason"], "at": e["created_at"],
                        "by": self.names.get(e.get("created_by_user_id")) or "Nhân sự cũ",
                        "can_remove": bool(self.user) and may_change(e, self.user)}
        return None


async def do_not_contact(company_id: str, user=None) -> DoNotContact:
    from app.repositories.user_repository import UserRepository
    entries = (await load(company_id)).get("do_not_contact") or []
    names = {u["id"]: u.get("full_name") or u.get("email") for u in await UserRepository.find_many(
        {"company_id": company_id}, projection={"full_name": 1, "email": 1}, limit=0)} if entries else {}
    return DoNotContact(entries, names, user)


async def add_do_not_contact(company_id: str, user, reason: str, *, user_id: Optional[str], emails, cv_ids) -> dict:
    emails = sorted({(e or "").strip().lower() for e in emails} - {""})
    cv_ids = sorted({c for c in cv_ids if c})
    labels = await do_not_contact(company_id, user)
    if labels.find(user_id=user_id, cv_ids=tuple(cv_ids)) or any(labels.find(email=e) for e in emails):
        raise HTTPException(status_code=409, detail="Người này đã có nhãn \"Không liên hệ nữa\"")
    return await _append(company_id, "do_not_contact", {
        "user_id": user_id, "emails": emails, "cv_ids": cv_ids, "reason": reason,
        "created_by_user_id": user.id, "created_at": datetime.now(timezone.utc)})


async def labels_on(user_id: str, email: Optional[str]) -> list:
    """[{company, since}]: which companies labelled this person, for the copy of their own data."""
    email = (email or "").lower()
    out = []
    async for c in get_db()[Collections.COMPANIES].find(
            {"deleted_at": None, "$or": [{f"{FIELD}.do_not_contact.user_id": user_id}, *([{f"{FIELD}.do_not_contact.emails": email}] if email else [])]},
            {"name": 1, f"{FIELD}.do_not_contact": 1}):
        out += [{"company": c.get("name"), "since": e.get("created_at")} for e in c[FIELD]["do_not_contact"]
                if e.get("user_id") == user_id or (email and email in (e.get("emails") or []))]
    return out


async def remove_do_not_contact(company_id: str, user, entry_id: str) -> None:
    _own((await load(company_id)).get("do_not_contact") or [], entry_id, user,
         "Nhãn này không còn", "Chỉ người gắn nhãn hoặc Owner mới gỡ được")
    await _remove(company_id, "do_not_contact", entry_id)


async def forget_person(user_id: str, email: Optional[str]) -> None:
    """The person deleted the account: no company keeps their address in a label or an invitation."""
    companies = get_db()[Collections.COMPANIES]
    await companies.update_many({f"{FIELD}.do_not_contact.user_id": user_id},
                                {"$pull": {f"{FIELD}.do_not_contact": {"user_id": user_id}}})
    if email:
        await companies.update_many({f"{FIELD}.do_not_contact.emails": email.lower()},
                                    {"$pull": {f"{FIELD}.do_not_contact": {"emails": email.lower()}}})
        await companies.update_many({f"{FIELD}.invitations.email": email},
                                    {"$pull": {f"{FIELD}.invitations": {"email": email}}})


# ---------------------------------------------------------------- H5: the Owner approves offers

async def set_offer_approval(company_id: str, enabled: bool) -> None:
    await _write(company_id, {"$set": {f"{FIELD}.offer_approval": enabled}})


async def offer_needs_approval(user) -> bool:
    return user.role == UserRole.HR_MEMBER.value and bool((await load(user.company_id)).get("offer_approval"))


async def set_job_approval(company_id: str, enabled: bool) -> None:
    await _write(company_id, {"$set": {f"{FIELD}.job_approval": enabled}})


async def job_needs_approval(user) -> bool:
    return user.role == UserRole.HR_MEMBER.value and bool((await load(user.company_id)).get("job_approval"))
