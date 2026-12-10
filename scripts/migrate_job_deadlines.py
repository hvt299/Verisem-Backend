"""
Convert job deadlines stored as ISO strings into BSON dates (P3-1d).

The removed seed script (scripts/seed_jobs.py, see git history) wrote jobs.deadline as a string
such as "2027-01-31T16:59:59.000000+00:00", while the schema and the app write a date. Mongo never
compares a string with a date, so the hourly auto_expire_jobs job (app/main.py) skipped every
seeded job and open jobs past their deadline stayed open. This script:
  - selects only jobs whose deadline is a string;
  - parses it as ISO 8601 (a value without an offset is taken as UTC);
  - writes the date only if the string is still the one it read (safe to run twice);
  - reports strings it cannot parse and leaves them unchanged;
  - writes nothing unless --apply is given.
It changes nothing else: the next auto_expire_jobs run (every hour, minute 0) then moves the open
jobs past their deadline to "expired", as it does for jobs created in the app.

Usage (from Verisem-Backend/):
  venv\\Scripts\\python.exe -B scripts\\migrate_job_deadlines.py            # dry run
  venv\\Scripts\\python.exe -B scripts\\migrate_job_deadlines.py --apply    # write
Take a backup (scripts/backup_collections.py) before --apply.
"""
import argparse
import asyncio
import os
import sys
from datetime import datetime, timezone

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # Verisem-Backend/


def parse_deadline(value: str):
    """ISO 8601 string -> UTC-aware datetime, or None if it is not a date."""
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


async def migrate_job_deadlines(db, apply: bool = False) -> dict:
    now = datetime.now(timezone.utc)
    jobs = await db.jobs.find({"deadline": {"$type": "string"}}, {"deadline": 1, "status": 1}).to_list(None)
    report = {"string_deadlines": len(jobs), "converted": 0, "unparsable": [], "open_past_deadline": 0}
    for job in jobs:
        parsed = parse_deadline(job["deadline"])
        if parsed is None:
            report["unparsable"].append({"id": str(job["_id"]), "deadline": job["deadline"]})
            continue
        if job.get("status") == "open" and parsed < now:
            report["open_past_deadline"] += 1
        if apply:
            res = await db.jobs.update_one({"_id": job["_id"], "deadline": job["deadline"]},
                                           {"$set": {"deadline": parsed}})
            report["converted"] += res.modified_count
    return report


async def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    parser.add_argument("--apply", action="store_true", help="write the dates (default: dry run)")
    args = parser.parse_args()

    from dotenv import load_dotenv
    from motor.motor_asyncio import AsyncIOMotorClient

    load_dotenv(os.path.join(BASE_DIR, ".env"))
    mongo = AsyncIOMotorClient(os.getenv("MONGO_URL"))
    try:
        db = mongo.get_default_database(os.getenv("MONGO_DB_NAME", "verisem"))
        report = await migrate_job_deadlines(db, apply=args.apply)
    finally:
        mongo.close()

    print(f"Database: {db.name}  ({'APPLY' if args.apply else 'dry run, nothing written'})")
    print(f"Jobs with a string deadline:        {report['string_deadlines']}")
    print(f"  of which open and past deadline:  {report['open_past_deadline']} (expired by the next hourly run)")
    print(f"  unparsable (left unchanged):      {len(report['unparsable'])}")
    for item in report["unparsable"]:
        print(f"    {item['id']}: {item['deadline']!r}")
    if args.apply:
        print(f"Converted to dates:                 {report['converted']}")


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    asyncio.run(main())
