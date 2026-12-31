"""
Replace the fake (hash-projection) job vectors with real BGE-M3 embeddings (P0-11).

The old scripts/sync_bge_embeddings.py (removed, see git history) fell back to a hash projection whenever the Colab
service was offline, and wrote it into jobs.jd_vector_ref. This script:
  - selects ONLY jobs whose jd_vector_ref is not a real 1024-dim dense vector
    (jobs that already have a real vector, e.g. the 5 Chapter 4 benchmark jobs, are never touched);
  - embeds compress_jd_data(job), the same text the app embeds when a job is created/updated;
  - calls the BGE-M3 service (Colab/ngrok) only: a failed call is reported and the job is
    left unchanged, never replaced by another fake vector;
  - writes nothing unless --apply is given.

Usage (from Verisem-Backend/, BGE-M3 notebook running):
  venv\\Scripts\\python.exe -B scripts\\reembed_hashed_jobs.py                 # dry run
  venv\\Scripts\\python.exe -B scripts\\reembed_hashed_jobs.py --apply         # write
  ... --url https://<id>.ngrok-free.app/embed    # override COLAB_API_URL from .env
Take a new backup (scripts/backup_collections.py) after --apply.
"""
import argparse
import asyncio
import os
import sys

import httpx
import numpy as np

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # Verisem-Backend/
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from app.services.vector_engine import compress_jd_data, embedding_headers  # noqa: E402

VECTOR_DIM = 1024
RETRIES = 3


def is_valid_embedding(vec) -> bool:
    """A real BGE-M3 dense vector: 1024 finite floats, non-zero norm, mostly non-zero entries."""
    if not isinstance(vec, list) or len(vec) != VECTOR_DIM:
        return False
    try:
        arr = np.asarray(vec, dtype=float)
    except (TypeError, ValueError):
        return False
    if not np.all(np.isfinite(arr)) or np.linalg.norm(arr) == 0:
        return False
    return np.count_nonzero(arr) > VECTOR_DIM * 0.5  # hash projections are > 50% zeros


def is_hashed(vec) -> bool:
    """True when the stored job vector is not a real embedding (hash projection, empty, wrong size)."""
    return not is_valid_embedding(vec)


async def reembed(db, embed, apply: bool = False, log=print) -> dict:
    jobs = await db.jobs.find({}).to_list(None)
    candidates = [j for j in jobs if is_hashed(j.get("jd_vector_ref"))]
    report = {"total": len(jobs), "real": len(jobs) - len(candidates), "candidates": len(candidates),
              "updated": 0, "failed": []}
    log(f"Jobs: {report['total']} | real vector: {report['real']} | fake/missing -> re-embed: {report['candidates']}")
    if not apply:
        log("Dry run: nothing written. Re-run with --apply to write.")
        return report

    for i, job in enumerate(candidates, 1):
        full = job  # full document: the same input the app embeds
        vec = await embed(compress_jd_data(full))
        if not is_valid_embedding(vec):
            report["failed"].append(str(job["_id"]))
            log(f"[{i}/{len(candidates)}] FAILED  {job['_id']}  {full.get('title', '')[:60]}")
            continue
        # Guard: only overwrite if the stored vector is still the fake one we selected
        res = await db.jobs.update_one({"_id": job["_id"], "jd_vector_ref": job.get("jd_vector_ref")},
                                       {"$set": {"jd_vector_ref": [float(x) for x in vec]}})
        report["updated"] += res.modified_count
        log(f"[{i}/{len(candidates)}] ok      {job['_id']}  {full.get('title', '')[:60]}")
    log(f"Updated {report['updated']}/{report['candidates']}; failed {len(report['failed'])}")
    return report


def make_colab_embedder(url: str, client: httpx.AsyncClient):
    async def embed(text: str) -> list:
        for attempt in range(1, RETRIES + 1):
            try:
                r = await client.post(url, json={"text": text}, timeout=60.0)
                if r.status_code == 200:
                    return r.json().get("embedding", [])
                print(f"  BGE-M3 service HTTP {r.status_code} (attempt {attempt})")
            except (httpx.HTTPError, ValueError) as e:
                print(f"  BGE-M3 service error: {type(e).__name__} (attempt {attempt})")
            await asyncio.sleep(2 * attempt)
        return []
    return embed


async def main(args):
    import app.core.env  # noqa: F401  loads .env.local / .env exactly like the app
    from motor.motor_asyncio import AsyncIOMotorClient

    url = args.url or os.getenv("COLAB_API_URL", "")
    if not url:
        sys.exit("COLAB_API_URL is not set (use --url).")
    async with httpx.AsyncClient(headers={"ngrok-skip-browser-warning": "1", **embedding_headers()}) as http:
        embed = make_colab_embedder(url, http)
        probe = await embed("kiểm tra kết nối BGE-M3")
        if not is_valid_embedding(probe):
            sys.exit("BGE-M3 service did not return a valid 1024-dim vector: check the Colab notebook / ngrok URL.")
        print("BGE-M3 service OK (1024-dim).")

        mongo = AsyncIOMotorClient(os.getenv("MONGO_URL"))
        try:
            db = mongo.get_default_database(os.getenv("MONGO_DB_NAME", "verisem"))
            report = await reembed(db, embed, apply=args.apply)
        finally:
            mongo.close()
    if report["failed"]:
        print("Failed job ids (unchanged, re-run the script to retry):", ", ".join(report["failed"]))


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--apply", action="store_true", help="write the new vectors (default: dry run)")
    p.add_argument("--url", help="BGE-M3 embed endpoint; defaults to COLAB_API_URL")
    asyncio.run(main(p.parse_args()))
