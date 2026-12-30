"""In-app notifications: one place to write them, and who must be told about a job."""
import logging
from datetime import datetime, timezone
from typing import Iterable, Optional

from app.repositories.notification_repository import NotificationRepository
from app.schemas.common_schema import (NotificationActionType, NotificationActorType, NotificationReadStatus,
                                       NotificationType, UserRole)

logger = logging.getLogger(__name__)


async def notify(user_ids: Iterable, title: str, message: str, action_url: Optional[str] = None, *,
                 to: str = NotificationActorType.HR_USER.value, kind: str = NotificationType.INFO.value,
                 action_type: str = NotificationActionType.GENERAL_ALERT.value,
                 sender_id: Optional[str] = None, sender: str = NotificationActorType.SYSTEM.value,
                 entity: Optional[dict] = None, payload: Optional[dict] = None) -> int:
    """Notify each user once, never the sender. A failed notification is logged: it must not undo
    the action it reports."""
    sent = 0
    for user_id in dict.fromkeys(str(u) for u in user_ids if u):
        if user_id == sender_id:
            continue
        try:
            await NotificationRepository.create({
                "recipient_user_id": user_id, "recipient_type": to,
                "sender_id": sender_id, "sender_type": sender, "action_type": action_type,
                "title": title, "message": message, "type": kind, "entity_ref": entity,
                "payload": payload or {}, "action_url": action_url,
                "status": NotificationReadStatus.UNREAD.value, "created_at": datetime.now(timezone.utc),
            })
            sent += 1
        except Exception:
            logger.exception("Could not notify %s: %s", user_id, title)
    return sent


async def job_hr_ids(job: dict) -> list:
    """The company's Owner(s) and the HR assigned to the job."""
    from app.repositories.user_repository import UserRepository
    owners = await UserRepository.find_many(
        {"company_id": job.get("company_id"), "role": UserRole.HR_OWNER.value, "is_active": {"$ne": False}},
        projection={"_id": 1}, limit=0,
    ) if job.get("company_id") else []
    ids = [o["id"] for o in owners] + list(job.get("assigned_hr_ids") or [])
    return list(dict.fromkeys(i for i in ids if i))


async def notify_admins(title: str, message: str, action_url: str, *, entity: Optional[dict] = None) -> int:
    from app.repositories.user_repository import UserRepository
    admins = await UserRepository.find_many({"role": UserRole.ADMIN.value, "is_active": {"$ne": False}},
                                            projection={"_id": 1}, limit=0)
    return await notify([a["id"] for a in admins], title, message, action_url,
                        to=NotificationActorType.ADMIN.value, entity=entity)
