"""
Move the demo data in time for the thesis defence (04-10/01/2027) (P3, requested 07/12).

The demo data was made around its "present", REFERENCE = 07/12/2026 00:00 (Vietnam time): the
latest applications, reviews, orders, quota records are from the weeks before it, and every
status (open / expired job, active / expired plan, interview round ...) matches that date.
The dashboards show the last 7, 14 or 30 days, so on the defence day they would be empty, and
75 of the 80 open jobs have the same deadline (20/12/2026): all of them would have expired.

1. Uniform shift: every datetime of the demo collections moves by ANCHOR - REFERENCE (28 days with
   the default anchor 04/01/2027 00:00, so weekdays stay the same). Everything keeps its order and
   meaning: what is 3 days old / expires in 10 days today is 3 days old / expires in 10 days on
   04/01. So on the defence days the mix is the one of today: 72 jobs expired 2-4 weeks earlier,
   59 closed, companies with a yearly plan still active, the monthly plans that ended in
   November ended in December, the applications and reviews from the 2-4 weeks before.
   Not moved: reference data (administrative units, skills, languages, certifications, plan
   catalogue, system settings); dates written in the CV text; a value after REFERENCE that is
   not a due date (it was made by real use after this script was written), and a document
   created after REFERENCE.
2. Open job deadlines: the open jobs without applications get their deadline spread over the
   45 days after the anchor (about 15 % during the defence week, then the next weeks), instead
   of all on one day. The 5 jobs with applications keep their (moved) deadline.

The shift already applied is kept in data_migrations, so running it again (even with another
anchor) only applies the difference. Nothing is written without --apply.

Usage (from Verisem-Backend/):
  venv\\Scripts\\python.exe -B scripts\\retime_demo_data.py                     # dry run
  venv\\Scripts\\python.exe -B scripts\\retime_demo_data.py --apply [--anchor 2027-01-04T00:00:00+07:00]
Take a backup (scripts/backup_collections.py) before --apply, and a new one after.
"""
import argparse
import asyncio
import hashlib
import os
from collections import Counter
from datetime import datetime, timedelta, timezone

VN_TZ = timezone(timedelta(hours=7))
REFERENCE = datetime(2026, 12, 7, 0, 0, tzinfo=VN_TZ)
DEFAULT_ANCHOR = datetime(2027, 1, 4, 0, 0, tzinfo=VN_TZ)
MARKER = "retime_demo_data"
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

SKIP_COLLECTIONS = {"administrative_units", "skills", "languages", "certifications", "subscription_plans",
                    "system_settings", "data_migrations"}
# Due dates: moved even when after REFERENCE (they belong to the timeline of the document).
DUE_FIELDS = {"deadline", "expires_at", "period_end", "current_period_end", "start_date", "scheduled_time", "valid_until"}
BIRTH_FIELDS = ("created_at", "applied_at")


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def shift_doc(doc, delta: timedelta, counter: Counter, path: str = ""):
    """Return (new value, changed) with every datetime moved, following the rules above."""
    if isinstance(doc, dict):
        out, changed = {}, False
        for k, v in doc.items():
            if k == "_id":
                out[k] = v
                continue
            out[k], c = shift_doc(v, delta, counter, f"{path}.{k}" if path else k)
            changed |= c
        return out, changed
    if isinstance(doc, list):
        items = [shift_doc(v, delta, counter, path + "[]") for v in doc]
        return [i[0] for i in items], any(i[1] for i in items)
    if isinstance(doc, datetime):
        field = path.split(".")[-1].replace("[]", "")
        if _aware(doc) <= REFERENCE or field in DUE_FIELDS:
            counter[path] += 1
            return _aware(doc) + delta, True
    return doc, False


def _born_after_reference(doc: dict) -> bool:
    return any(isinstance(doc.get(f), datetime) and _aware(doc[f]) > REFERENCE for f in BIRTH_FIELDS)


def spread_offset_days(job_id: str, rank: int, total: int) -> float:
    """Deterministic deadline for open job number `rank` (ordered by a hash of the id):
    15 % within days 1-6 after the anchor (the defence week), 35 % within days 7-20, 50 % within 21-45."""
    frac = rank / max(total, 1)
    if frac < 0.15:
        return 1 + frac / 0.15 * 5
    if frac < 0.5:
        return 7 + (frac - 0.15) / 0.35 * 13
    return 21 + (frac - 0.5) / 0.5 * 24


async def retime(db, anchor: datetime = DEFAULT_ANCHOR, apply: bool = False) -> dict:
    target = anchor - REFERENCE
    marker = await db.data_migrations.find_one({"_id": MARKER}) or {}
    done = timedelta(seconds=marker.get("shift_seconds", 0))
    delta = target - done
    report = {"target_days": target.total_seconds() / 86400, "already_days": done.total_seconds() / 86400,
              "delta_days": delta.total_seconds() / 86400, "collections": {}, "deadlines_spread": 0}

    if delta:
        for name in sorted(await db.list_collection_names()):
            if name in SKIP_COLLECTIONS or name.startswith("system."):
                continue
            counter, docs = Counter(), 0
            async for doc in db[name].find({}):
                if _born_after_reference(doc):
                    continue
                new, changed = shift_doc(doc, delta, counter)
                if changed:
                    docs += 1
                    if apply:
                        await db[name].replace_one({"_id": doc["_id"]}, new)
            if docs:
                report["collections"][name] = (docs, dict(counter))

    # Open jobs without applications: spread the deadlines after the anchor.
    with_apps = set(await db.applications.distinct("job_id", {"deleted_at": None}))
    open_jobs = [j for j in await db.jobs.find({"status": "open"}, {"deadline": 1}).to_list(None)
                 if str(j["_id"]) not in with_apps and isinstance(j.get("deadline"), datetime)]
    open_jobs.sort(key=lambda j: hashlib.md5(str(j["_id"]).encode()).hexdigest())
    for rank, job in enumerate(open_jobs):
        local = _aware(job["deadline"]).astimezone(VN_TZ)
        day = (anchor + timedelta(days=int(spread_offset_days(str(job["_id"]), rank, len(open_jobs))))).astimezone(VN_TZ)
        new_deadline = day.replace(hour=local.hour, minute=local.minute, second=local.second, microsecond=0)
        if apply:
            await db.jobs.update_one({"_id": job["_id"]}, {"$set": {"deadline": new_deadline.astimezone(timezone.utc)}})
        report["deadlines_spread"] += 1
        job["new_deadline"] = new_deadline
    report["spread_preview"] = sorted(j["new_deadline"].date().isoformat() for j in open_jobs)
    report["spread_map"] = {j["_id"]: j["new_deadline"] for j in open_jobs}

    if apply and delta:
        await db.data_migrations.update_one(
            {"_id": MARKER},
            {"$set": {"shift_seconds": target.total_seconds(), "anchor": anchor, "reference": REFERENCE,
                      "updated_at": datetime.now(timezone.utc)},
             "$push": {"runs": {"at": datetime.now(timezone.utc), "delta_seconds": delta.total_seconds()}}},
            upsert=True)
    return report


async def state_on(db, day: datetime, anchor_delta: timedelta, applied: bool, spread: dict) -> dict:
    """Job / plan states on `day` (VN), computed from the data as it is (after --apply) or as it would be."""
    shift = timedelta(0) if applied else anchor_delta
    jobs = await db.jobs.find({}, {"status": 1, "deadline": 1}).to_list(None)
    states = Counter()
    for j in jobs:
        if j["status"] == "open":
            deadline = spread.get(j["_id"]) or _aware(j["deadline"]) + shift
            states["open" if deadline > day else "expires by then"] += 1
        else:
            states[j["status"]] += 1
    subs = await db.subscriptions.find({"owner_type": "company"}, {"status": 1, "period_end": 1}).to_list(None)
    active = sum(1 for s in subs if s["status"] == "active" and s.get("period_end") and _aware(s["period_end"]) + shift > day)
    return {"jobs": dict(states), "active_company_plans": active}


async def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    parser.add_argument("--apply", action="store_true", help="write (default: dry run)")
    parser.add_argument("--anchor", default=DEFAULT_ANCHOR.isoformat(), help="where the data's present moves to")
    args = parser.parse_args()
    anchor = datetime.fromisoformat(args.anchor)
    if anchor.tzinfo is None:
        anchor = anchor.replace(tzinfo=VN_TZ)

    from dotenv import load_dotenv
    from motor.motor_asyncio import AsyncIOMotorClient

    load_dotenv(os.path.join(BASE_DIR, ".env"))
    mongo = AsyncIOMotorClient(os.getenv("MONGO_URL"), tz_aware=True)
    try:
        db = mongo.get_default_database(os.getenv("MONGO_DB_NAME", "verisem"))
        report = await retime(db, anchor, apply=args.apply)
        print(f"Database: {db.name}  ({'APPLY' if args.apply else 'dry run, nothing written'})")
        print(f"Shift: target {report['target_days']:.2f} days, already applied {report['already_days']:.2f}, "
              f"now {report['delta_days']:.2f} days")
        for name, (docs, fields) in report["collections"].items():
            top = ", ".join(f"{k} {v}" for k, v in sorted(fields.items(), key=lambda kv: -kv[1])[:6])
            print(f"  {name:20s} {docs:4d} documents  ({top})")
        preview = Counter(report["spread_preview"])
        print(f"Open job deadlines spread: {report['deadlines_spread']} "
              f"(first {report['spread_preview'][:1]}, last {report['spread_preview'][-1:]}; "
              f"{sum(n for d, n in preview.items() if d <= '2027-01-10')} during 04-10/01)")
        for day in (4, 7, 10):
            when = datetime(2027, 1, day, 12, 0, tzinfo=VN_TZ)
            state = await state_on(db, when, timedelta(days=report["delta_days"]), applied=args.apply, spread=report["spread_map"])
            print(f"  On {when:%d/%m/%Y}: jobs {state['jobs']}, active company plans {state['active_company_plans']}")
    finally:
        mongo.close()


if __name__ == "__main__":
    asyncio.run(main())
