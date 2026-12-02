"""Table 4.5: document forensics on the 50 real benchmark CVs (clean) and the 50 manipulated
copies built from them by make_forensics_set.py (in memory; no file is written).

Configurations:
  A. as deployed     legacy module (commit 5833874), skill dictionary empty (COR-02)
  B. dictionary fixed legacy module with the skill dictionary loaded
  C. upgraded        app/services/document_forensics.py (P2-1)
The skill dictionary is skills.json of the newest DB snapshot (or VERISEM_BACKUP_DIR).
The original CVs are read from VERISEM_CV_DIR (default <repo>/../cv-pdf).
"""
import importlib.util
import io
import json
import os
import sys
import time
from collections import Counter
from pathlib import Path

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")
ROOT = Path(__file__).resolve().parents[1]  # Verisem-Backend/
EXP = Path(__file__).resolve().parent
for p in (str(ROOT), str(EXP)):
    if p not in sys.path:
        sys.path.insert(0, p)

import dotenv  # noqa: E402

dotenv.load_dotenv = lambda *a, **k: False  # forensics needs no secret; never load .env here

import make_forensics_set as mk  # noqa: E402
from app.services import nlp_engine as ne  # noqa: E402


def _snapshot():
    if os.environ.get("VERISEM_BACKUP_DIR"):
        return Path(os.environ["VERISEM_BACKUP_DIR"])
    snaps = [p for p in (ROOT / "backups").glob("backup_*") if (p / "skills.json").is_file()]
    return max(snaps, key=lambda p: p.name[-15:]) if snaps else None


snap = _snapshot()
if not (snap and (snap / "skills.json").is_file()):
    sys.exit("No DB snapshot with skills.json (run scripts/backup_collections.py or set VERISEM_BACKUP_DIR).")
if not mk.CV_DIR.is_dir():
    sys.exit(f"Original CVs not found: {mk.CV_DIR} (set VERISEM_CV_DIR).")

skill_map = {}
for s in json.loads((snap / "skills.json").read_text(encoding="utf-8")):
    ind, main = (s.get("industry") or "other").lower(), (s.get("canonical_name") or "").lower()
    skill_map.setdefault(ind, {})[main] = sorted({main, *[a.lower() for a in s.get("aliases", [])]})
merged = {}
for d in skill_map.values():
    for k, v in d.items():
        merged[k] = sorted(set(merged.get(k, [])) | set(v))
skill_map["all"] = merged

# Legacy module binds INDUSTRY_SKILL_MAP at import time: import it while the map is still empty.
ne.INDUSTRY_SKILL_MAP = {}
spec = importlib.util.spec_from_file_location("legacy_document_forensics", EXP / "legacy_document_forensics.py")
legacy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(legacy)
from app.services import document_forensics as upgraded  # noqa: E402

clean = [(f"job{j}/{c:02d}", p.read_bytes()) for j, c, p in mk.list_originals()]
cheats = [(f"job{j}/{c:02d}", info["type"], b) for j, c, _p, b, info in mk.build_all()]
print("snapshot:", snap.name)
print("dataset: clean", len(clean), "(real benchmark CVs); manipulated", len(cheats), dict(Counter(t for _, t, _ in cheats)))


def run(label, detect):
    tp = fp = fn = tn = 0
    per = Counter()
    t0 = time.perf_counter()
    for _name, b in clean:
        pos = detect(b)["detected"]
        fp += pos
        tn += not pos
        per["clean"] += pos
    for _name, kind, b in cheats:
        pos = detect(b)["detected"]
        tp += pos
        fn += not pos
        per[kind] += pos
    ms = (time.perf_counter() - t0) / (len(clean) + len(cheats)) * 1000
    totals = Counter(t for _, t, _ in cheats)
    shown = {"clean": f"{per['clean']}/{len(clean)}", **{k: f"{per[k]}/{totals[k]}" for k in mk.TYPES}}
    P = tp / (tp + fp) if tp + fp else 0
    R = tp / (tp + fn)
    F = 2 * P * R / (P + R) if P + R else 0
    print(label, shown, f"TP={tp} FP={fp} FN={fn} TN={tn} P={P:.2f} R={R:.2f} F1={F:.2f} avg {ms:.1f} ms/CV")


run("A. as deployed (skill map empty, COR-02):", lambda b: legacy.detect_hidden_text(b, "cv.pdf"))
legacy.INDUSTRY_SKILL_MAP = skill_map
run("B. skill map populated (COR-02 fixed):", lambda b: legacy.detect_hidden_text(b, "cv.pdf"))
ne.INDUSTRY_SKILL_MAP = skill_map
run("C. upgraded module (P2-1):", lambda b: upgraded.detect_hidden_text(b, "cv.pdf"))

print("demo CVs (job 1, upgraded module):")
for name, kind, b in cheats[:3]:
    r = upgraded.detect_hidden_text(b, "cv.pdf")
    print(f"  {name} {kind}: detected={r['detected']} risk={r['risk_score']} penalty={r['penalty']} reasons={r['reasons']}")
