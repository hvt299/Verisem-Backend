"""
Recompute the public counters of jobs and companies from the collections they summarise (P3 3.5).

The demo seed wrote made-up counters (a job with save_count 45 while saved_jobs is empty, every
company rated 4.x with N reviews while there is no review collection), and num_applications was
never updated when someone applied. This script sets:
  - jobs.num_applications  = applications of the job (not deleted);
  - jobs.save_count         = saved_jobs of the job;
  - companies.follower_count = saved_companies of the company;
  - companies.avg_rating / review_count from company_reviews (0 when there is none);
  - with --reset-views only: jobs.view_count and companies.view_count / profile_view_count = 0
    (views cannot be recomputed; without the flag they are left as they are).
It writes nothing unless --apply is given, and prints how many documents would change.

Usage (from Verisem-Backend/):
  venv\\Scripts\\python.exe -B scripts\\recount_public_counters.py                       # dry run
  venv\\Scripts\\python.exe -B scripts\\recount_public_counters.py --apply [--reset-views]
Take a backup (scripts/backup_collections.py) before --apply.
"""
import argparse
import asyncio
import os
from collections import Counter

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # Verisem-Backend/


async def recount(db, apply: bool = False, reset_views: bool = False) -> dict:
    apps = Counter(a["job_id"] for a in await db.applications.find({"deleted_at": None}, {"job_id": 1}).to_list(None))
    saves = Counter(s.get("job_id") for s in await db.saved_jobs.find({}, {"job_id": 1}).to_list(None))
    follows = Counter(s.get("company_id") for s in await db.saved_companies.find({}, {"company_id": 1}).to_list(None))
    ratings: dict = {}
    for r in await db.company_reviews.find({"deleted_at": None}, {"company_id": 1, "rating": 1}).to_list(None):
        if isinstance(r.get("rating"), (int, float)):
            ratings.setdefault(r.get("company_id"), []).append(r["rating"])

    report = {"jobs": 0, "jobs_changed": 0, "companies": 0, "companies_changed": 0}
    for job in await db.jobs.find({}, {"num_applications": 1, "save_count": 1, "view_count": 1}).to_list(None):
        jid = str(job["_id"])
        target = {"num_applications": apps.get(jid, 0), "save_count": saves.get(jid, 0)}
        if reset_views:
            target["view_count"] = 0
        report["jobs"] += 1
        if any(job.get(k, 0) != v for k, v in target.items()):
            report["jobs_changed"] += 1
            if apply:
                await db.jobs.update_one({"_id": job["_id"]}, {"$set": target})

    for comp in await db.companies.find({}, {"follower_count": 1, "avg_rating": 1, "review_count": 1,
                                             "view_count": 1, "profile_view_count": 1}).to_list(None):
        cid = str(comp["_id"])
        rs = ratings.get(cid, [])
        target = {"follower_count": follows.get(cid, 0), "review_count": len(rs),
                  "avg_rating": round(sum(rs) / len(rs), 1) if rs else 0.0}
        if reset_views:
            target.update({"view_count": 0, "profile_view_count": 0})
        report["companies"] += 1
        if any(comp.get(k, 0) != v for k, v in target.items()):
            report["companies_changed"] += 1
            if apply:
                await db.companies.update_one({"_id": comp["_id"]}, {"$set": target})
    return report


async def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    parser.add_argument("--apply", action="store_true", help="write the counters (default: dry run)")
    parser.add_argument("--reset-views", action="store_true", help="also set view counters to 0")
    args = parser.parse_args()

    from dotenv import load_dotenv
    from motor.motor_asyncio import AsyncIOMotorClient

    load_dotenv(os.path.join(BASE_DIR, ".env"))
    mongo = AsyncIOMotorClient(os.getenv("MONGO_URL"), tz_aware=True)
    try:
        db = mongo.get_default_database(os.getenv("MONGO_DB_NAME", "verisem"))
        report = await recount(db, apply=args.apply, reset_views=args.reset_views)
    finally:
        mongo.close()
    print(f"Database: {db.name}  ({'APPLY' if args.apply else 'dry run, nothing written'})"
          f"{'  + reset views' if args.reset_views else ''}")
    print(f"Jobs:      {report['jobs_changed']} of {report['jobs']} would change" if not args.apply
          else f"Jobs:      {report['jobs_changed']} of {report['jobs']} updated")
    print(f"Companies: {report['companies_changed']} of {report['companies']} would change" if not args.apply
          else f"Companies: {report['companies_changed']} of {report['companies']} updated")


if __name__ == "__main__":
    asyncio.run(main())
