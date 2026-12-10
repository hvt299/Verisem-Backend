"""
Read-only backup of the database into backups/backup_pre_reset_<YYYYMMDD_HHMMSS>/:
one JSON file per collection (EVERY collection in the database, so the backup mirrors
the DB, including system_settings, skills, ...) plus manifest.json with document counts.
It only runs find(); nothing is written to the database.

Usage (from Verisem-Backend/):  venv\\Scripts\\python.exe -B scripts\\backup_collections.py
"""
import os
import sys
import json
import asyncio
from datetime import datetime, timezone
from dotenv import load_dotenv
from motor.motor_asyncio import AsyncIOMotorClient

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # Verisem-Backend/
BACKUP_ROOT = os.path.join(BASE_DIR, "backups")
load_dotenv(os.path.join(BASE_DIR, ".env"))

MONGO_URL = os.getenv("MONGO_URL")
MONGO_DB_NAME = os.getenv("MONGO_DB_NAME", "verisem")


async def backup_database(db, backup_root: str = BACKUP_ROOT) -> str:
    timestamp_str = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_dir = os.path.join(backup_root, f"backup_pre_reset_{timestamp_str}")
    os.makedirs(backup_dir, exist_ok=True)
    print(f"=== BẮT ĐẦU SAO LƯU DỮ LIỆU VÀO: {backup_dir} ===")

    manifest = {
        "created_at": datetime.now(timezone.utc).isoformat(),
        "database_name": db.name,
        "collections": {}
    }

    for coll_name in sorted(await db.list_collection_names()):
        if coll_name.startswith("system."):
            continue
        docs = await db[coll_name].find({}).to_list(None)
        for d in docs:
            d["_id"] = str(d["_id"])  # ObjectId -> str

        file_path = os.path.join(backup_dir, f"{coll_name}.json")
        with open(file_path, "w", encoding="utf-8") as f:
            json.dump(docs, f, ensure_ascii=False, indent=2, default=str)

        size = os.path.getsize(file_path)
        manifest["collections"][coll_name] = {"count": len(docs), "file": os.path.basename(file_path), "size_bytes": size}
        print(f"✅ Đã sao lưu: {coll_name:<22} -> {len(docs):>5} documents ({size} bytes)")

    manifest_path = os.path.join(backup_dir, "manifest.json")
    with open(manifest_path, "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)

    print(f"\n🎉 HOÀN TẤT SAO LƯU {len(manifest['collections'])} COLLECTIONS! File Manifest: {manifest_path}")
    return backup_dir


async def run_backup():
    client = AsyncIOMotorClient(MONGO_URL)
    db_name = MONGO_URL.split("?")[0].split("/")[-1] if "/" in MONGO_URL.split("?")[0].split("//")[-1] else MONGO_DB_NAME
    db = client.get_default_database(db_name)
    try:
        return await backup_database(db)
    finally:
        client.close()


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    asyncio.run(run_backup())
