# Experiments (thesis Chapter 4)

Scripts that produce the numbers reported in Chapter 4 of the thesis. They only **read**
JSON files: they never connect to MongoDB, Redis, Gemini or the embedding endpoint, and
never write anything.

| Script | Thesis section | What it prints |
|---|---|---|
| `rank_exp.py` | 4.2.1 Ranking quality vs. baselines | NDCG@3/5, MRR, P@3/5 and Spearman ρ for Keyword match, TF-IDF, BM25, Verisem sparse, BGE-M3 dense, hybrid S_nlp and the full Verisem score (5 JDs × 50 labelled CVs) |
| `conf_exp.py` | 4.2.2 Context-aware verification | Distribution of skill confidences per relevance grade; CV / JD lengths |
| `foren_exp.py` | 4.2.3 Document forensics | Detection on 40 generated PDFs (10 clean + 5 × 6 manipulation types), config A = code as deployed, config B = skill dictionary loaded |
| `timing.py` | 4.3 Performance | Latency of dense scoring, sparse scoring and forensics on a 2-page PDF |
| `recompute.py` | 4.1 / 4.4 Consistency check | Re-scores the stored CV–JD pairs with the **current** `score_cv` and compares with the scores stored in the snapshot |

## Inputs

- `data/benchmark_case_study.json`: the 5 benchmark jobs and 50 synthetic candidates with
  their designed `target_score` (the relevance labels). Grades: 3 if ≥ 85, 2 if 70–84,
  1 if 50–69, 0 otherwise.
- `data/benchmark_job_ids_mapping.json`, `data/system_settings/`, `data/skills/`.
- **DB snapshot** (`jobs.json`, `cvs.json`, `applications.json`; the backup contains every
  collection of the database, including `system_settings`), pulled from the current
  database by `scripts/backup_collections.py` (read-only: it only runs `find`). It holds the
  stored BGE-M3 vectors and the scores the engine computed. By default the scripts use the
  **newest** `backups/backup_*_YYYYMMDD_HHMMSS/` folder; another folder can be given with
  `VERISEM_BACKUP_DIR`. The first line of `rank_exp.py`'s output names the snapshot used.

`foren_exp.py` generates its own PDFs and does not need the snapshot.

## Running

From the backend folder, with the backend virtual environment:

```powershell
# 1. Pull the latest data from the database configured in .env (MONGO_URL) into backups/
venv\Scripts\python.exe -B scripts\backup_collections.py

# 2. Run the experiments on the newest snapshot
$env:VERISEM_BACKUP_DIR = "D:\path\to\backup_..."   # optional: pin a specific snapshot
venv\Scripts\python.exe -B -I experiments\rank_exp.py
venv\Scripts\python.exe -B -I experiments\conf_exp.py
venv\Scripts\python.exe -B -I experiments\foren_exp.py
venv\Scripts\python.exe -B -I experiments\timing.py
venv\Scripts\python.exe -B -I experiments\recompute.py
```

`tests/test_experiments.py` checks that the scripts run on the snapshot, that the current
engine reproduces the stored scores, and, for the snapshots listed below, that the reported
numbers are reproduced (snapshot-dependent checks are skipped when no snapshot is present):

```powershell
venv\Scripts\python.exe -m pytest tests\test_experiments.py
```

## Reference results

Snapshot `backup_pre_reset_20261202_194507` (02/12/2026, full backup of 24 collections;
5 benchmark jobs, 50 CVs, 50 applications; 26 industry weight profiles, 6 of them added to
the database on 02/12/2026). Taken after the one-off industry-code fix of 02/12/2026 (the
script was removed afterwards; see git history):
the finance benchmark job changed from `accounting_auditing` (a code with no weight profile,
so the engine used the `default` profile, alpha 0.5) to `finance` (alpha 0.45), its 10
applications were re-scored (9 of them −0.19 to −0.41 points, ranking unchanged), and 262
skills got the underscore industry codes (e.g. `customerservice` → `customer_service`).

Snapshot `backup_pre_reset_20261202_210928` (02/12/2026) is the same data after
`scripts/reembed_hashed_jobs.py` replaced the 131 hash-projection vectors of demo jobs with
real BGE-M3 embeddings (now 211/211 real). The 5 benchmark jobs, CVs and applications are
byte-identical, so every result below is unchanged on it.

- `rank_exp.py`, full Verisem score: NDCG@3 0.985, NDCG@5 0.997, MRR 1.000, P@3 0.933,
  P@5 0.920, ρ 0.981 (identical to the earlier snapshots `backup_pre_reset_20261202_174509`,
  `backup_pre_reset_20261202_162157` and `backup_pre_reset_20261123_111119`, the last one
  used when Chapter 4 was first written). BGE-M3 dense alone: NDCG@5 0.731.
  Hybrid S_nlp: NDCG@5 0.950, ρ 0.937 (earlier snapshots: 0.951 and 0.944, because of the
  alpha of the finance job).
- `recompute.py`: `pairs 50 identical(±0.05) 50`, i.e. the current engine reproduces every
  stored score.
- `foren_exp.py`: configuration A detects 0/30 manipulated CVs; configuration B 5/30
  (recall 0.17), with no false positives on the 10 clean CVs.
- `timing.py`: absolute timings depend on the machine.

If the scoring engine changes, `recompute.py` will no longer match the stored scores until the
applications are re-scored in the database and a new snapshot is taken. Record which engine
version and which snapshot were used for Chapter 4. After taking a new snapshot whose
numbers differ, update this section and `REFERENCE_SNAPSHOTS` in `tests/test_experiments.py`.

## Notes on the benchmark

- Applications are matched to their labelled candidate by the e-mail extracted from the
  CV, and otherwise by the candidate's phone number found in the CV text. The fallback is
  needed because the e-mail regex mis-reads e-mails broken across lines in 4/50 PDFs.
- The labels were designed by the authors (see the bias discussion in Sections 4.1 and 4.4).
- The former demo seed `scripts/seed_demo_ui_only.py` (removed; see git history) wrote the
  designed `target_score` directly as the AI score. Data produced by it must **not** be used
  with these experiments; the scores in the snapshot above come from the scoring engine
  (`recompute.py` reproduces all 50).
