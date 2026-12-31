"""Does masking contact details before embedding (M1) change Table 4.3 of the thesis?

Embeds the 50 benchmark CVs twice, with the text as sent before M1 (contacts included) and as sent
now (masked), re-scores the 50 applications with each set of vectors and prints rank_exp.py for
both. Reads the newest DB snapshot (or --snapshot); never touches the database. The
modified snapshots go to a temporary folder that is removed at the end.

Needs the BGE-M3 notebook (scripts/ngrok_bge_m3.ipynb) to be running. The benchmark CVs are synthetic.

  venv\\Scripts\\python.exe -B scripts\\check_masking_benchmark.py [--url https://<id>.ngrok-free.app/api/embed]
"""
import argparse
import asyncio
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
CONCURRENCY = 4


def cv_texts(cv: dict) -> tuple:
    """(text sent before M1, text sent now) for a stored CV."""
    from app.services import vector_engine
    from app.services.ai_scoring_service import _skill_names
    from app.services.nlp_engine import remove_flagged_text

    info = cv.get("candidate_info") or {}
    text = remove_flagged_text(cv.get("raw_text") or "", info.get("fraud_analysis"))
    args = (text, info, _skill_names(cv.get("extracted_skills")))
    after = vector_engine.compress_cv_data(*args)
    mask, vector_engine.remove_contact_details = vector_engine.remove_contact_details, lambda t: t
    try:
        return vector_engine.compress_cv_data(*args), after
    finally:
        vector_engine.remove_contact_details = mask


async def main(url: str, snapshot: Path):
    from app.services.vector_engine import calculate_dense_score, chunk_text, embedding_headers
    from scripts.reembed_hashed_jobs import is_valid_embedding, make_colab_embedder

    load = lambda name: json.loads((snapshot / f"{name}.json").read_text(encoding="utf-8"))  # noqa: E731
    jobs, cvs, apps = load("jobs"), load("cvs"), load("applications")
    bench_ids = set(json.loads((ROOT / "data" / "benchmark_job_ids_mapping.json").read_text(encoding="utf-8")).values())
    cv_of = lambda a: a.get("cv_id") or (a.get("cv_snapshot") or {}).get("cv_document_id")  # noqa: E731
    wanted = {cv_of(a) for a in apps if a["job_id"] in bench_ids}
    bench = [c for c in cvs if c["_id"] in wanted]
    texts = {c["_id"]: cv_texts(c) for c in bench}

    async with httpx.AsyncClient(headers={"ngrok-skip-browser-warning": "1", **embedding_headers()}) as http:
        embed = make_colab_embedder(url, http)
        if not is_valid_embedding(await embed("kiểm tra kết nối BGE-M3")):
            sys.exit("The BGE-M3 service did not answer: start the Colab notebook and update COLAB_API_URL (or --url).")
        gate = asyncio.Semaphore(CONCURRENCY)

        async def one(chunk):
            async with gate:
                vec = await embed(chunk)
            if not is_valid_embedding(vec):
                sys.exit("An embedding request failed; run the script again.")
            return vec

        async def vectors(text):
            return await asyncio.gather(*(one(c) for c in chunk_text(text)))

        done = await asyncio.gather(*(vectors(t) for pair in texts.values() for t in pair))
    before = dict(zip(texts, done[0::2]))
    after = dict(zip(texts, done[1::2]))

    # Dense score change per benchmark pair
    job_vec = {j["_id"]: j["jd_vector_ref"] for j in jobs if j["_id"] in bench_ids}
    diffs = [abs(calculate_dense_score(after[cv_of(a)], job_vec[a["job_id"]]) -
                 calculate_dense_score(before[cv_of(a)], job_vec[a["job_id"]]))
             for a in apps if a["job_id"] in bench_ids and cv_of(a) in before]
    print(f"pairs {len(diffs)}  dense score change: mean {sum(diffs) / len(diffs):.3f}, max {max(diffs):.3f} (0-100 scale)")

    for label, vecs in (("BEFORE M1 (contacts sent)", before), ("AFTER M1 (contacts masked)", after)):
        with tempfile.TemporaryDirectory() as tmp:
            new_cvs = [{**c, "cv_vector_ref": vecs[c["_id"]]} if c["_id"] in vecs else c for c in cvs]
            write = lambda n, d: Path(tmp, f"{n}.json").write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")  # noqa: E731
            write("jobs", jobs), write("cvs", new_cvs), write("applications", rescored(new_cvs, jobs, apps, bench_ids, cv_of))
            print(f"\n===== {label}", flush=True)
            subprocess.run([sys.executable, "-B", str(ROOT / "experiments" / "rank_exp.py")], check=True,
                           env={**os.environ, "VERISEM_BACKUP_DIR": tmp})


def rescored(cvs, jobs, apps, bench_ids, cv_of):
    from app.services.ai_scoring_service import AIScoringService
    by_cv, by_job = {c["_id"]: c for c in cvs}, {j["_id"]: j for j in jobs}
    out = []
    for a in apps:
        if a["job_id"] in bench_ids and cv_of(a) in by_cv:
            job = by_job[a["job_id"]]
            score, _ = AIScoringService.prepare_and_score_cv(by_cv[cv_of(a)], job, job["jd_search_text"])
            a = {**a, "ai_score": {**a["ai_score"], "total_score": score["total_score"]}}
        out.append(a)
    return out


def load_engine_settings(snapshot: Path):
    """The weights and the skill dictionary the server loads from the database at start-up."""
    from app.services import nlp_engine
    settings = json.loads((snapshot / "system_settings.json").read_text(encoding="utf-8"))[0]
    nlp_engine.GLOBAL_SYSTEM_SETTINGS.update({k: settings.get(k, {}) for k in ("industry_weights", "action_costs", "payment_config")})
    nlp_engine.INDUSTRY_SKILL_MAP = nlp_engine.build_skill_map(json.loads((snapshot / "skills.json").read_text(encoding="utf-8")))


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--url", help="BGE-M3 embed endpoint; defaults to COLAB_API_URL")
    p.add_argument("--snapshot", help="DB snapshot folder; defaults to the newest one in backups/")
    opts = p.parse_args()
    import app.core.env  # noqa: E402,F401
    from scripts.restore_backup import newest_backup
    snap = Path(opts.snapshot) if opts.snapshot else newest_backup()
    load_engine_settings(snap)
    asyncio.run(main(opts.url or os.getenv("COLAB_API_URL", ""), snap))
