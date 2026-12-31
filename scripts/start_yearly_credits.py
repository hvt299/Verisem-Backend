"""
Yearly plans bought before the credits were given every 30 days got them once, for the whole year.
This puts the 30-day periods STILL TO COME on those subscriptions. The periods already gone are not
given afterwards, and no credit is added now: the daily job of the scheduler gives each one on its day.
A subscription that already has periods is left alone, so running it twice changes nothing.
Nothing is written unless --apply is given.

Usage (from Verisem-Backend/):
  venv\\Scripts\\python.exe -B scripts\\start_yearly_credits.py            # dry run
  venv\\Scripts\\python.exe -B scripts\\start_yearly_credits.py --apply    # write
Take a new backup (scripts/backup_collections.py) before --apply.
"""
import argparse
import asyncio
import os
import sys
from collections import Counter
from datetime import timedelta

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # Verisem-Backend/
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)


async def plan_schedules(db, now=None) -> list:
    """[(subscription, periods to come)] of the running yearly plans that have none."""
    from app.services.domain.subscription_service import SubscriptionService, as_aware, credit_periods, credit_schedule, utc_now
    now, found = now or utc_now(), []
    for sub in await db.subscriptions.find({"status": "active", "credit_schedule": None, "period_end": {"$gt": now}}).to_list(None):
        plan = await db.subscription_plans.find_one({"plan_code": sub["plan_code"]})
        if not plan:
            continue
        start, end = as_aware(sub["period_start"]), as_aware(sub["period_end"])
        periods = credit_periods(SubscriptionService.build_plan_snapshot(plan), (end - start) // timedelta(days=1))
        ref = str(sub.get("order_id") or sub["_id"])
        coming = [e for e in credit_schedule(SubscriptionService.get_plan_credits(plan), start, end, periods, ref) if e["at"] > now]
        if not sub.get("order_id"):
            coming = [{**e, "order_id": None} for e in coming]
        if coming:
            found.append((sub, coming))
    return found


async def main(apply: bool) -> None:
    import app.core.env  # noqa: F401  loads .env.local / .env exactly like the app
    from motor.motor_asyncio import AsyncIOMotorClient

    mongo = AsyncIOMotorClient(os.getenv("MONGO_URL"), tz_aware=True)
    try:
        db = mongo.get_default_database(os.getenv("MONGO_DB_NAME", "verisem"))
        found = await plan_schedules(db)
        for sub, coming in found:
            print(f"- {sub['owner_type']} {sub['owner_id']} {sub['plan_code']}: {len(coming)} x {coming[0]['amount']} credit, "
                  f"{coming[0]['at']:%d/%m/%Y} -> {coming[-1]['at']:%d/%m/%Y}, until {coming[0]['until']:%d/%m/%Y}")
            if apply:
                await db.subscriptions.update_one({"_id": sub["_id"], "status": "active", "credit_schedule": None}, {"$set": {"credit_schedule": coming}})
        first = Counter(f"{c[0]['at']:%m/%Y}" for _, c in found)
        print(f"{'Updated' if apply else 'Would update'} {len(found)} subscription(s). Credits added now: 0. First period begins in: {dict(first)}")
    finally:
        mongo.close()


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--apply", action="store_true", help="write (default: dry run)")
    asyncio.run(main(p.parse_args().apply))
