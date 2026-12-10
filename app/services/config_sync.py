"""Keep the in-memory configuration of every worker process in step (P3, Group 2).

Each Uvicorn worker holds its own copy of the system settings (credit costs, industry weights,
payment configuration) and of the skill dictionary. When an administrator changes them, the
request is served by one worker only, which reloads its own copy; the other workers would keep
the old values until restart. The admin service therefore bumps a version counter stored in
MongoDB, and every worker polls it (watch_config_versions) and reloads what changed.
"""
import asyncio
import logging

from app.database.config import db_instance

logger = logging.getLogger(__name__)

# Operational record outside the 32 domain collections, like scheduler_runs (app/scheduler.py).
VERSIONS_COLLECTION = "config_versions"
VERSIONS_FILTER = {"_id": "versions"}
SETTINGS, SKILLS = "settings", "skills"
POLL_SECONDS = 15

_seen: dict = {}


async def _read_versions() -> dict:
    doc = await db_instance.db[VERSIONS_COLLECTION].find_one(VERSIONS_FILTER) or {}
    return {SETTINGS: doc.get(SETTINGS, 0), SKILLS: doc.get(SKILLS, 0)}


async def remember_current_versions() -> None:
    """Called at start-up, after the configuration was loaded."""
    _seen.update(await _read_versions())


async def bump(kind: str) -> None:
    """Record that `kind` changed, after this worker already reloaded it."""
    doc = await db_instance.db[VERSIONS_COLLECTION].find_one_and_update(
        VERSIONS_FILTER, {"$inc": {kind: 1}}, upsert=True, return_document=True)
    _seen[kind] = (doc or {}).get(kind, 0)


async def sync_once() -> list:
    """Reload whatever another worker changed since the last check. Returns the reloaded kinds."""
    from app.services.nlp_engine import initialize_skill_map, refresh_system_settings

    current = await _read_versions()
    reloaded = []
    if current[SETTINGS] != _seen.get(SETTINGS, 0):
        await refresh_system_settings()
        reloaded.append(SETTINGS)
    if current[SKILLS] != _seen.get(SKILLS, 0):
        await initialize_skill_map()
        reloaded.append(SKILLS)
    _seen.update(current)
    return reloaded


async def watch_config_versions(interval: float = POLL_SECONDS) -> None:
    while True:
        await asyncio.sleep(interval)
        try:
            reloaded = await sync_once()
            if reloaded:
                logger.info("Reloaded %s changed by another worker", ", ".join(reloaded))
        except Exception:
            logger.exception("Config version check failed")
