"""
Load a backup made by scripts/backup_collections.py into a LOCAL MongoDB, e.g. the "mongo"
service of docker-compose.yml (P3, Group 2).

The backup is plain JSON: ObjectId and datetime values were written as strings. They are
restored as follows: a 24-hex `_id` becomes an ObjectId again, and a string shaped like a
datetime written by Python ("2026-12-05 22:02:50.123000+00:00") becomes a UTC datetime. Other
references (job_id, company_id, ...) are strings in the application as well and stay strings.

Safety: the target must not be MongoDB Atlas (mongodb+srv:// or *.mongodb.net) and the target
database must be empty, unless --force is given. Nothing is read from .env.

Usage (from Verisem-Backend/):
    venv\\Scripts\\python.exe -B scripts\\restore_backup.py --mongo-url mongodb://localhost:27017/verisem
    docker compose run --rm api python scripts/restore_backup.py --mongo-url mongodb://mongo:27017/verisem
Default backup: the newest backups/backup_pre_reset_* folder.
"""
import argparse
import asyncio
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

from bson import ObjectId

BASE_DIR = Path(__file__).resolve().parents[1]
BACKUP_ROOT = BASE_DIR / "backups"

_OBJECT_ID = re.compile(r"^[0-9a-f]{24}$")
_DATETIME = re.compile(r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(\.\d{1,6})?([+-]\d{2}:\d{2}|Z)?$")


def newest_backup(root: Path = BACKUP_ROOT) -> Path:
    folders = sorted(p for p in root.glob("backup_pre_reset_*") if p.is_dir())
    if not folders:
        raise SystemExit(f"No backup folder in {root}")
    return folders[-1]


def is_remote_atlas(url: str) -> bool:
    return url.startswith("mongodb+srv://") or ".mongodb.net" in url


def _restore_value(value):
    if isinstance(value, dict):
        return {k: _restore_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_restore_value(v) for v in value]
    if isinstance(value, str) and _DATETIME.match(value):
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    return value


def restore_document(doc: dict) -> dict:
    out = _restore_value(doc)
    _id = out.get("_id")
    if isinstance(_id, str) and _OBJECT_ID.match(_id):
        out["_id"] = ObjectId(_id)
    return out


# Indexes that exist on Atlas but are not created by the app at start-up (read from Atlas on
# 07/12/2026). The text indexes are required: /companies?q= uses $text.
ATLAS_INDEXES = {
    "applications": [([("job_id", 1), ("ai_score", -1)], {"name": "job_id_ai_score_idx"})],
    "companies": [
        ([("status", 1), ("deleted_at", 1), ("avg_rating", -1), ("view_count", -1)], {}),
        ([("industries", 1)], {}),
        ([("name", "text"), ("description", "text")],
         {"name": "companies_text_search_idx", "weights": {"name": 10, "description": 2}, "default_language": "none"}),
    ],
    "jobs": [
        ([("status", 1), ("deleted_at", 1), ("created_at", -1)], {}),
        ([("company_id", 1)], {}),
        ([("title", "text"), ("company_name", "text"), ("requirements", "text"), ("description", "text")],
         {"name": "jobs_text_search_idx", "weights": {"title": 10, "company_name": 5, "requirements": 3, "description": 1},
          "default_language": "none"}),
    ],
}


async def create_indexes(db) -> int:
    n = 0
    for coll, specs in ATLAS_INDEXES.items():
        for keys, options in specs:
            await db[coll].create_index(keys, **options)
            n += 1
    return n


async def restore(db, backup_dir: Path, force: bool = False) -> dict:
    existing = [c for c in await db.list_collection_names() if not c.startswith("system.")]
    if existing and not force:
        raise SystemExit(f"Target database is not empty ({len(existing)} collections); use --force to drop and replace them")
    counts = {}
    for file in sorted(backup_dir.glob("*.json")):
        if file.name == "manifest.json":
            continue
        docs = [restore_document(d) for d in json.loads(file.read_text(encoding="utf-8"))]
        coll = db[file.stem]
        if force:
            await coll.drop()
        if docs:
            await coll.insert_many(docs)
        counts[file.stem] = len(docs)
    return counts


async def main(argv=None) -> None:
    from motor.motor_asyncio import AsyncIOMotorClient

    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--mongo-url", required=True, help="local MongoDB URL including the database name")
    parser.add_argument("--backup", type=Path, default=None, help="backup folder (default: newest)")
    parser.add_argument("--force", action="store_true", help="drop the collections that the backup contains")
    parser.add_argument("--allow-atlas", action="store_true", help="allow a MongoDB Atlas target (never for the demo DB)")
    args = parser.parse_args(argv)

    if is_remote_atlas(args.mongo_url) and not args.allow_atlas:
        raise SystemExit("Refusing to write to MongoDB Atlas; this script is meant for a local database")
    backup_dir = args.backup or newest_backup()
    client = AsyncIOMotorClient(args.mongo_url, tz_aware=True)
    try:
        db = client.get_default_database("verisem")
        counts = await restore(db, backup_dir, force=args.force)
        await create_indexes(db)
    finally:
        client.close()
    print(f"Restored {sum(counts.values())} documents in {len(counts)} collections from {backup_dir.name} into {db.name}")


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    asyncio.run(main())
