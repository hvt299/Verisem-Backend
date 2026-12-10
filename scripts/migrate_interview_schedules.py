"""
Copy the old in-application interview schedules into the `interviews` collection (P3 group 3).

Before, the HR screen pushed {interview_time (free text), location, meeting_link, message} into
applications.interview_schedules, while the `interviews` collection (one document per round)
was written by an API no screen called. The app now reads and writes rounds only in
`interviews`. This script:
  - selects applications that have interview_schedules and no interview_schedules_migrated_at;
  - reads "HH:MM ... dd/mm/yyyy" from the free text as Vietnam time; text it cannot read keeps
    the time the schedule was created, with time_unparsed=true and the text in legacy_time_text;
  - inserts one round per schedule: "completed" if its time has passed, else "scheduled";
    interviewers = the HR who moved the application to "interview" (status_history), if known;
  - marks the application with interview_schedules_migrated_at (safe to run twice) and keeps
    the old array untouched, so nothing is lost;
  - writes nothing unless --apply is given.

Usage (from Verisem-Backend/):
  venv\\Scripts\\python.exe -B scripts\\migrate_interview_schedules.py            # dry run
  venv\\Scripts\\python.exe -B scripts\\migrate_interview_schedules.py --apply    # write
Take a backup (scripts/backup_collections.py) before --apply.
"""
import argparse
import asyncio
import os
import re
from datetime import datetime, timezone, timedelta

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # Verisem-Backend/
VN_TZ = timezone(timedelta(hours=7))
_TIME = re.compile(r"(\d{1,2})[:hH](\d{2})")
_DATE = re.compile(r"(\d{1,2})/(\d{1,2})/(\d{4})")


def parse_interview_time(text):
    """'14:00 - Thứ Tư, 20/10/2026' -> UTC datetime, or None. An ISO string is accepted too."""
    if isinstance(text, datetime):
        return text if text.tzinfo else text.replace(tzinfo=timezone.utc)
    if not isinstance(text, str) or not text.strip():
        return None
    try:
        parsed = datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
        return (parsed if parsed.tzinfo else parsed.replace(tzinfo=VN_TZ)).astimezone(timezone.utc)
    except ValueError:
        pass
    d, t = _DATE.search(text), _TIME.search(text)
    if not d:
        return None
    hour, minute = (int(t.group(1)), int(t.group(2))) if t else (9, 0)
    try:
        local = datetime(int(d.group(3)), int(d.group(2)), int(d.group(1)), hour, minute, tzinfo=VN_TZ)
    except ValueError:
        return None
    return local.astimezone(timezone.utc)


def _aware(value):
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    return None


async def migrate_interview_schedules(db, apply: bool = False) -> dict:
    now = datetime.now(timezone.utc)
    apps = await db.applications.find(
        {"interview_schedules.0": {"$exists": True}, "interview_schedules_migrated_at": None},
        {"interview_schedules": 1, "job_id": 1, "company_id": 1, "status_history": 1, "applied_at": 1},
    ).to_list(None)
    report = {"applications": len(apps), "rounds": 0, "unparsed": [], "inserted": 0}
    for app in apps:
        app_id = str(app["_id"])
        mover = next((h.get("changed_by_user_id") for h in reversed(app.get("status_history") or [])
                      if h.get("to_status") == "interview" and h.get("changed_by_user_id")), None)
        docs = []
        for index, item in enumerate(app.get("interview_schedules") or []):
            text = item.get("interview_time")
            when = parse_interview_time(text)
            unparsed = when is None
            if unparsed:
                when = _aware(item.get("created_at")) or _aware(app.get("applied_at")) or now
                report["unparsed"].append({"application_id": app_id, "text": text})
            docs.append({
                "application_id": app_id,
                "job_id": app.get("job_id"),
                "company_id": app.get("company_id"),
                "round_name": f"Vòng {index + 1}",
                "scheduled_time": when,
                "duration_minutes": 60,
                "location": item.get("location") or None,
                "meeting_url": item.get("meeting_link") or None,
                "message": item.get("message") or None,
                "interviewers": [mover] if mover else [],
                "status": "completed" if when < now else "scheduled",
                "created_by_user_id": mover,
                "created_at": _aware(item.get("created_at")) or now,
                "updated_at": now,
                "legacy_source": {"application_id": app_id, "index": index},
                "legacy_time_text": text if isinstance(text, str) else None,
                "time_unparsed": unparsed,
            })
        report["rounds"] += len(docs)
        if apply and docs:
            res = await db.applications.update_one(
                {"_id": app["_id"], "interview_schedules_migrated_at": None},
                {"$set": {"interview_schedules_migrated_at": now}})
            if res.modified_count:  # claimed by this run: insert its rounds once
                await db.interviews.insert_many(docs)
                report["inserted"] += len(docs)
    return report


async def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    parser.add_argument("--apply", action="store_true", help="write the rounds (default: dry run)")
    args = parser.parse_args()

    from dotenv import load_dotenv
    from motor.motor_asyncio import AsyncIOMotorClient

    load_dotenv(os.path.join(BASE_DIR, ".env"))
    mongo = AsyncIOMotorClient(os.getenv("MONGO_URL"), tz_aware=True)
    try:
        db = mongo.get_default_database(os.getenv("MONGO_DB_NAME", "verisem"))
        report = await migrate_interview_schedules(db, apply=args.apply)
    finally:
        mongo.close()

    print(f"Database: {db.name}  ({'APPLY' if args.apply else 'dry run, nothing written'})")
    print(f"Applications with old schedules: {report['applications']}")
    print(f"Rounds to copy:                  {report['rounds']}")
    print(f"Rounds inserted:                 {report['inserted']}")
    print(f"Times not read (kept as created): {len(report['unparsed'])}")
    for item in report["unparsed"]:
        print(f"    {item['application_id']}: {item['text']!r}")


if __name__ == "__main__":
    asyncio.run(main())
