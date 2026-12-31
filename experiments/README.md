# Experiments (thesis Chapter 4)

Scripts that produce the numbers reported in Chapter 4 of the thesis. They only **read**
JSON files: they never connect to MongoDB, Redis, Gemini or the embedding endpoint, and
never write anything.

| Script | Thesis section | What it prints |
|---|---|---|
| `rank_exp.py` | 4.2.1 Ranking quality vs. baselines | NDCG@3/5, MRR, P@3/5 and Spearman ρ for Keyword match, TF-IDF, BM25, Verisem sparse, BGE-M3 dense, hybrid S_nlp and the full Verisem score (5 JDs × 50 labelled CVs) |
| `conf_exp.py` | 4.2.2 Context-aware verification | Distribution of skill confidences per relevance grade; CV / JD lengths |
| `foren_exp.py` | 4.2.3 Document forensics | Detection on the 50 real benchmark PDFs (clean) and 50 manipulated copies built from them in memory (one manipulation each, 6 types: 9/9/8/8/8/8). A = legacy module as deployed, B = legacy module with the skill dictionary, C = upgraded module (P2-1) |
| `make_forensics_set.py` | 4.2.3 (and the UI demo) | Builds the 50 manipulated copies; when run directly, writes them to `../cv-pdf-forensics/` with a `manifest.json`. Each copy gets the e-mail `j<job>cv<nn>@forensics.example` |
| `legacy_document_forensics.py` | — | Frozen copy of the forensics module as deployed (commit `5833874`), used only for configurations A and B |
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

- **The 50 benchmark PDFs** (`cv-pdf/job*/NN_*.pdf`, the files uploaded to the 5 benchmark jobs),
  read by `foren_exp.py` and `make_forensics_set.py` from `VERISEM_CV_DIR` (default: the folder
  `cv-pdf` next to the backend repository). `foren_exp.py` also reads `skills.json` from the snapshot.

**Forensics demo CVs in the database.** The manipulated copies of job 1 CVs 01–03 may be
uploaded into benchmark job 1 for the UI demo. `rank_exp.py` (and therefore `conf_exp.py`,
`timing.py`, `recompute.py`) drops every CV and application whose e-mail ends with
`@forensics.example`, so Tables 4.3, 4.4 and the 50/50 check are not affected
(`tests/test_experiments.py::test_demo_cheat_cvs_in_the_db_do_not_change_chapter_4`).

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
venv\Scripts\python.exe -B -I experiments\make_forensics_set.py   # optional: write the 50 cheat PDFs (demo)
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

Snapshot `backup_pre_reset_20261203_001946` (03/12/2026) adds the 3 demo cheat CVs of job 1
(`@forensics.example`, uploaded through the UI) and their applications; the career metrics of
`j1cv02` were re-extracted with the timeline-based LLM step (gap 14 → 0 months). The scripts skip
the demo domain, so every result below is unchanged on it.

Snapshot `backup_pre_reset_20261203_105123` (03/12/2026) is the same data after the career
metrics of the other two demo CVs, `j1cv01` and `j1cv03`, were re-extracted the same way
(years of experience 5.5 → 7.5 and 4.0 → 6.2; scores 69.19 → 69.14 and 63.20 unchanged). Only
those 2 CVs and their 2 applications differ, and every result below is unchanged on it.

Snapshot `backup_pre_reset_20261205_164743` (05/12/2026) differs from `105123` only in
`subscription_plans` (pricing-card text: the self-score quota and AI Mentor lines). Every other
collection file is byte-identical, so every result below is unchanged on it.

Snapshot `backup_pre_reset_20261205_220250` (05/12/2026) is the same data after
`scripts/migrate_job_deadlines.py` turned the 211 string `jobs.deadline` values into dates and the
hourly expiry job moved the 72 open demo jobs past their deadline to `expired` (P3-1d); `orders` and
`audit_logs` have one more record each from manual testing. Benchmark jobs, CVs and applications
are unchanged, so every result below is unchanged on it.

Snapshot `backup_pre_reset_20261206_232821` (06/12/2026) adds the `company_reviews` collection
(15 sample reviews by demo candidates who reached the interview, `scripts/seed_company_reviews.py`)
and recomputes `companies.avg_rating` / `review_count` from it (other companies 0); the made-up
seed counters were replaced by real counts (`scripts/recount_public_counters.py`: `num_applications`,
`save_count`, `follower_count`); company and job view counters, one job's talent-discovery cache
and one credit record changed through manual testing of P3 group 3. Benchmark jobs, CVs and applications are unchanged, so every result below
is unchanged on it.

Snapshot `backup_pre_reset_20261207_173242` (07/12/2026) is the same data after
`scripts/privatize_existing_files.py --apply` (SEC-06) made the 53 CV files private on Cloudinary:
only `cvs.file_url` and `applications.cv_snapshot.file_url` changed (`/upload/` -> `/authenticated/`),
plus one `data_migrations` record. Scores and extracted CV data are unchanged, so every result below
is unchanged on it.

Snapshot `backup_pre_reset_20261207_235037` (07/12/2026) is the same data after
`scripts/reextract_skills.py --apply` removed falsely matched skills (alias "ai" -> illustrator,
"architect" -> kiến trúc sư, "model" -> người mẫu, ...) from `cvs.extracted_skills` and
`applications.cv_snapshot.extracted_skills` of 29 CVs, dropped the alias "ai" of the skill
illustrator and added the `config_versions` record. None of the removed skills is required by a
benchmark job, so the stored scores and every result below are unchanged on it.

Snapshot `backup_pre_reset_20261231_151526` (31/12/2026) is the same data after
`scripts/retime_demo_data.py --apply` (dates close to the defence, 101 expired jobs open again),
`scripts/seed_interviews.py --apply` (43 interview rounds, 52 scorecards) and
`scripts/migrate_blog_posts.py --apply --reset-views`. Scores do not use any of these fields, so every
result below is unchanged on it. This one and `20261207_235037` are kept in `backups/`; the older ones
listed here are in the git history.

- `rank_exp.py`, full Verisem score: NDCG@3 0.985, NDCG@5 0.997, MRR 1.000, P@3 0.933,
  P@5 0.920, ρ 0.981 (identical to the earlier snapshots `backup_pre_reset_20261202_174509`,
  `backup_pre_reset_20261202_162157` and `backup_pre_reset_20261123_111119`, the last one
  used when Chapter 4 was first written). BGE-M3 dense alone: NDCG@5 0.731.
  Hybrid S_nlp: NDCG@5 0.950, ρ 0.937 (earlier snapshots: 0.951 and 0.944, because of the
  alpha of the finance job).
- `recompute.py`: `pairs 50 identical(±0.05) 50`, i.e. the current engine reproduces every
  stored score.
- `foren_exp.py` (02/12/2026, P2-1): A detects 0/50 manipulated CVs; B 9/50 (only the 1-pt
  font CVs, recall 0.18); C, the upgraded module, 50/50 (precision, recall and F1 = 1.00).
  No configuration flags any of the 50 clean CVs. The three demo CVs (job 1, 01–03: white
  text, 1-pt font, prompt injection) are each flagged with risk 60 and penalty 20.
  (Until 02/12/2026 this script used 40 synthetic one-page PDFs: A 0/30, B 5/30.)
- `timing.py`: absolute timings depend on the machine and on its load, so measure on an idle
  machine (3 warm-up runs, then 100 runs). Since P2-1 the forensics analysis renders each page to
  measure the contrast behind every span: 66.8 ms median, 71.4 ms P95 for the 2-page PDF on
  03/12/2026 (CPU < 10 %), against about 5.3 ms for the legacy module measured the same way.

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
