"""
SEC-06 (P3 Group 2): turn the CV, cover-letter, offer and KYC files uploaded before the change
into private Cloudinary assets, and update every reference in the database.

New uploads are already private. Files uploaded before keep a public URL and still work; this
script moves them too. For each distinct public URL found in the fields below it calls
Cloudinary rename(... to_type="authenticated") (the file is not copied, its delivery type
changes, so the old URL stops working at once) and replaces the URL in every field that holds it.

Fields: cvs.file_url, cover_letters.file_url, applications.cv_snapshot.file_url,
applications.offer_detail.offer_file_url, companies.license_file_url.

Dry run by default (reads only). --apply writes to Cloudinary and to the database: take a backup
first (scripts/backup_collections.py), and a new one afterwards. Running it again only moves the
files that are still public. A file that Cloudinary cannot move (e.g. deleted) is reported and
its references are left unchanged.

Usage (from Verisem-Backend/):  venv\\Scripts\\python.exe -B scripts\\privatize_existing_files.py [--apply]
"""
import argparse
import asyncio
import os
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

FIELDS = [
    ("cvs", "file_url"),
    ("cover_letters", "file_url"),
    ("applications", "cv_snapshot.file_url"),
    ("applications", "offer_detail.offer_file_url"),
    ("companies", "license_file_url"),
]
MARKER = "sec06_privatize_files"


def _is_public_cloudinary(url) -> bool:
    from app.services.storage_service import parse_cloudinary_url
    info = parse_cloudinary_url(url) if isinstance(url, str) else None
    return bool(info and info["type"] == "upload")


async def collect(db) -> dict:
    """{public_url: [(collection, field), ...]} for every public file referenced in FIELDS."""
    refs = defaultdict(list)
    for coll, field in FIELDS:
        async for doc in db[coll].find({field: {"$regex": r"^https?://res\.cloudinary\.com/[^/]+/\w+/upload/"}},
                                       projection={field: 1}):
            value = doc
            for part in field.split("."):
                value = (value or {}).get(part)
            if _is_public_cloudinary(value) and (coll, field) not in refs[value]:
                refs[value].append((coll, field))
    return dict(refs)


def move_to_private(url: str) -> str:
    """Change the delivery type on Cloudinary; returns the stored (unsigned) private URL."""
    import cloudinary.uploader
    from app.services.storage_service import PRIVATE_DELIVERY_TYPE, _canonical_private_url, parse_cloudinary_url

    info = parse_cloudinary_url(url)
    result = cloudinary.uploader.rename(info["public_id"], info["public_id"], resource_type=info["resource_type"],
                                        type="upload", to_type=PRIVATE_DELIVERY_TYPE, invalidate=True)
    return _canonical_private_url(result["secure_url"])


async def privatize(db, apply: bool = False, mover=move_to_private) -> dict:
    refs = await collect(db)
    by_field = Counter(f"{c}.{f}" for places in refs.values() for c, f in places)
    report = {"files": len(refs), "references_by_field": dict(by_field), "moved": 0, "failed": [], "updated": 0}
    if not apply:
        return report

    for old_url, places in refs.items():
        try:
            new_url = await asyncio.to_thread(mover, old_url)
        except Exception as e:  # reported, references left as they are
            report["failed"].append((old_url, str(e)[:200]))
            continue
        report["moved"] += 1
        for coll, field in places:
            res = await db[coll].update_many({field: old_url}, {"$set": {field: new_url}})
            report["updated"] += res.modified_count

    await db.data_migrations.update_one(
        {"_id": MARKER},
        {"$set": {"last_run_at": datetime.now(timezone.utc)}, "$inc": {"files_moved": report["moved"]}},
        upsert=True)
    return report


async def main(argv=None) -> None:
    from dotenv import load_dotenv
    from motor.motor_asyncio import AsyncIOMotorClient

    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true", help="write to Cloudinary and the database")
    args = parser.parse_args(argv)

    load_dotenv(os.path.join(BASE_DIR, ".env"))
    import app.services.storage_service  # noqa: F401  (configures the Cloudinary SDK from the environment)

    client = AsyncIOMotorClient(os.getenv("MONGO_URL"), tz_aware=True)
    db = client.get_default_database(os.getenv("MONGO_DB_NAME", "verisem"))
    try:
        report = await privatize(db, apply=args.apply)
    finally:
        client.close()
    print(("APPLIED" if args.apply else "DRY RUN (nothing written)") + f": {report['files']} public files")
    for field, n in report["references_by_field"].items():
        print(f"  {field:<42} {n:>5} references")
    if args.apply:
        print(f"  moved {report['moved']}, references updated {report['updated']}, failed {len(report['failed'])}")
        for url, err in report["failed"]:
            print(f"  FAILED {url}: {err}")


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    asyncio.run(main())
