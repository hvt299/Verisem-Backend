"""
Re-extract the dictionary skills of the stored CVs with the current rules (07/12/2026).

The audit of the stored CVs found skills the candidates never claimed: "ai" (artificial
intelligence) read as the alias of Illustrator, "architect" in "AWS Solutions Architect" read as
kiến trúc sư, "model" in "PyTorch model" as người mẫu, a prompt injection read as an ATS skill.
New uploads use the new rules (nlp_engine.extract_skills, remove_flagged_text); this script brings
the stored CVs in line:

  1. removes the aliases listed in ALIAS_FIXES from the skill dictionary (also fixed in
     data/skills/), and bumps the "skills" config version so running servers reload it;
  2. recomputes cvs.extracted_skills from cvs.raw_text (minus the text forensics flagged, when the
     CV has candidate_info.fraud_analysis.flagged_text), and copies the result into
     applications.cv_snapshot.extracted_skills of the applications made with that CV.

Only the skill list changes: the LLM fields, the vectors and the stored scores are not touched
(the rescore of a job recomputes its scores). Dry run by default (reads only). --apply writes:
take a backup first (scripts/backup_collections.py), and a new one afterwards.

Usage (from Verisem-Backend/):  venv\\Scripts\\python.exe -B scripts\\reextract_skills.py [--apply] [--show N]
"""
import argparse
import asyncio
import os
import sys
from datetime import datetime, timezone

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

# (industry, canonical_name, alias): "ai" means artificial intelligence in almost every CV.
ALIAS_FIXES = [("it", "illustrator", "ai")]
MARKER = "skills_reextract_20261207"


def _fixed_dictionary(skill_docs: list) -> list:
    out = []
    for doc in skill_docs:
        drop = {a for ind, name, a in ALIAS_FIXES
                if doc.get("industry", "").lower() == ind and doc.get("canonical_name", "").lower() == name}
        out.append({**doc, "aliases": [a for a in doc.get("aliases", []) if a.lower() not in drop]} if drop else doc)
    return out


async def reextract(db, apply: bool = False) -> dict:
    from app.services import nlp_engine

    skills = await db.skills.find({"deleted_at": None}).to_list(length=None)
    nlp_engine.INDUSTRY_SKILL_MAP = nlp_engine.build_skill_map(_fixed_dictionary(skills))

    report = {"cvs": 0, "changed": [], "applications": 0, "aliases_removed": 0}
    async for cv in db.cvs.find({}, projection={"raw_text": 1, "extracted_skills": 1, "filename": 1,
                                                "candidate_info.fraud_analysis": 1}):
        report["cvs"] += 1
        fraud = (cv.get("candidate_info") or {}).get("fraud_analysis")
        new = nlp_engine.extract_skills(nlp_engine.remove_flagged_text(cv.get("raw_text") or "", fraud))
        old = cv.get("extracted_skills") or []
        if sorted(old) == new:
            continue
        report["changed"].append({"_id": cv["_id"], "filename": cv.get("filename"),
                                  "removed": sorted(set(old) - set(new)), "added": sorted(set(new) - set(old))})
        if apply:
            await db.cvs.update_one({"_id": cv["_id"]}, {"$set": {"extracted_skills": new}})
            res = await db.applications.update_many({"$or": [{"cv_snapshot.cv_document_id": str(cv["_id"])},
                                                             {"cv_id": str(cv["_id"])}]},
                                                    {"$set": {"cv_snapshot.extracted_skills": new}})
            report["applications"] += res.modified_count

    if apply:
        from app.services.config_sync import SKILLS, VERSIONS_COLLECTION, VERSIONS_FILTER
        for ind, name, alias in ALIAS_FIXES:
            res = await db.skills.update_many({"industry": ind, "canonical_name": name}, {"$pull": {"aliases": alias}})
            report["aliases_removed"] += res.modified_count
        await db[VERSIONS_COLLECTION].update_one(VERSIONS_FILTER, {"$inc": {SKILLS: 1}}, upsert=True)
        await db.data_migrations.update_one(
            {"_id": MARKER},
            {"$set": {"last_run_at": datetime.now(timezone.utc), "cvs_changed": len(report["changed"])}},
            upsert=True)
    return report


async def main(argv=None) -> None:
    from collections import Counter

    from dotenv import load_dotenv
    from motor.motor_asyncio import AsyncIOMotorClient

    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true", help="write to the database")
    parser.add_argument("--show", type=int, default=20, help="CVs listed in the report")
    args = parser.parse_args(argv)

    load_dotenv(os.path.join(BASE_DIR, ".env"))
    client = AsyncIOMotorClient(os.getenv("MONGO_URL"), tz_aware=True)
    db = client.get_default_database(os.getenv("MONGO_DB_NAME", "verisem"))
    try:
        report = await reextract(db, apply=args.apply)
    finally:
        client.close()

    print(("APPLIED" if args.apply else "DRY RUN (nothing written)")
          + f": {len(report['changed'])} of {report['cvs']} CVs change")
    removed = Counter(s for c in report["changed"] for s in c["removed"])
    added = Counter(s for c in report["changed"] for s in c["added"])
    print("  removed:", ", ".join(f"{s} ({n})" for s, n in removed.most_common()) or "-")
    print("  added:  ", ", ".join(f"{s} ({n})" for s, n in added.most_common()) or "-")
    for c in report["changed"][:args.show]:
        print(f"  {str(c.get('filename'))[:45]:<45} -{c['removed']} +{c['added']}")
    if args.apply:
        print(f"  application snapshots updated {report['applications']}, dictionary entries fixed {report['aliases_removed']}")


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    asyncio.run(main())
