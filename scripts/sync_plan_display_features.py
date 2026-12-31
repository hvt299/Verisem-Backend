"""
Copy the pricing-card text (display_features and description) of every plan from
data/subscription_plans/subscription_plans.json into the subscription_plans collection.

Why: COR-22. The applicant plans advertised "Mở khóa AI Sửa lỗi CV chi tiết" (AI Mentor),
which is only a stub. The JSON now lists the real self-score quota instead, but the
seed script only inserts plans into an empty collection, so an existing DB keeps the old text.
Only display_features and description are written. Prices, quotas and feature flags are never touched.
Nothing is written unless --apply is given.

Usage (from Verisem-Backend/):
  venv\\Scripts\\python.exe -B scripts\\sync_plan_display_features.py            # dry run
  venv\\Scripts\\python.exe -B scripts\\sync_plan_display_features.py --apply    # write
Take a new backup (scripts/backup_collections.py) after --apply.
"""
import argparse
import asyncio
import json
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # Verisem-Backend/
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

PLANS_FILE = os.path.join(BASE_DIR, "data", "subscription_plans", "subscription_plans.json")


def load_plan_descriptions(path: str = PLANS_FILE) -> dict:
    with open(path, encoding="utf-8") as f:
        return {p["plan_code"]: p["description"] for p in json.load(f) if p.get("description")}


def load_plan_texts(path: str = PLANS_FILE) -> dict:
    with open(path, encoding="utf-8") as f:
        return {p["plan_code"]: p.get("display_features", []) for p in json.load(f)}


async def sync(db, wanted: dict, apply: bool = False, log=print, descriptions: dict = None) -> dict:
    report = {"changed": [], "unchanged": 0, "missing_in_db": []}
    for code, features in wanted.items():
        doc = await db.subscription_plans.find_one({"plan_code": code})
        if not doc:
            report["missing_in_db"].append(code)
            continue
        new = {"display_features": features}
        if (descriptions or {}).get(code):
            new["description"] = descriptions[code]
        new = {k: v for k, v in new.items() if doc.get(k) != v}
        if not new:
            report["unchanged"] += 1
            continue
        report["changed"].append(code)
        for field, value in new.items():
            log(f"- {code} {field}:\n    old: {doc.get(field)}\n    new: {value}")
        if apply:
            await db.subscription_plans.update_one({"_id": doc["_id"]}, {"$set": new})
    log(f"{'Updated' if apply else 'Would update'} {len(report['changed'])} plan(s); "
        f"{report['unchanged']} already up to date; not in DB: {report['missing_in_db'] or 'none'}")
    return report


async def main(args):
    import app.core.env  # noqa: F401  loads .env.local / .env exactly like the app
    from motor.motor_asyncio import AsyncIOMotorClient

    mongo = AsyncIOMotorClient(os.getenv("MONGO_URL"))
    try:
        db = mongo.get_default_database(os.getenv("MONGO_DB_NAME", "verisem"))
        await sync(db, load_plan_texts(), apply=args.apply, descriptions=load_plan_descriptions())
    finally:
        mongo.close()


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--apply", action="store_true", help="write the new text (default: dry run)")
    asyncio.run(main(p.parse_args()))
