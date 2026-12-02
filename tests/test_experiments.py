"""The Chapter 4 experiment scripts live in the repo, are reproducible from any
checkout location, and by default run on the newest DB backup in backups/
(produced by scripts/backup_collections.py from the current database).
"""
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
EXP = ROOT / "experiments"
SCRIPTS = ["rank_exp.py", "conf_exp.py", "foren_exp.py", "timing.py", "recompute.py"]
# On Windows a venv's sys.executable may resolve to the base interpreter; use the venv's own python.
_VENV_PY = Path(sys.prefix) / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
PYTHON = str(_VENV_PY) if _VENV_PY.exists() else sys.executable

# Snapshots whose results are documented in experiments/README.md (identical results).
# The "Verisem full" row is identical on all of them. Before 194507 the finance benchmark job
# had industry "accounting_auditing" (no weight profile -> default alpha 0.5); from 194507 on
# it is "finance" (alpha 0.45), which only changes the Hybrid S_nlp baseline row.
REFERENCE_SNAPSHOTS = {"backup_pre_reset_20261123_111119", "backup_pre_reset_20261202_162157",
                       "backup_pre_reset_20261202_174509", "backup_pre_reset_20261202_194507",
                       "backup_pre_reset_20261202_210928"}  # 210928: 131 demo-job vectors re-embedded (P0-11)
_HYBRID_FINANCE = ["0.992", "0.950", "1.000", "1.000", "0.760", "0.937"]
HYBRID_ROWS = {"backup_pre_reset_20261202_194507": _HYBRID_FINANCE, "backup_pre_reset_20261202_210928": _HYBRID_FINANCE}


def _newest_local_snapshot():
    snaps = [p for p in (ROOT / "backups").glob("backup_*") if (p / "jobs.json").is_file()]
    return max(snaps, key=lambda p: p.name[-15:]) if snaps else None  # suffix = YYYYMMDD_HHMMSS


SNAPSHOT = Path(os.environ["VERISEM_BACKUP_DIR"]) if os.environ.get("VERISEM_BACKUP_DIR") else _newest_local_snapshot()
needs_snapshot = pytest.mark.skipif(not (SNAPSHOT and SNAPSHOT.is_dir()), reason="no DB snapshot available")
needs_reference = pytest.mark.skipif(not (SNAPSHOT and SNAPSHOT.name in REFERENCE_SNAPSHOTS),
                                     reason="snapshot has no documented reference results")


def _run(script, snapshot=True):
    env = {k: v for k, v in os.environ.items() if k != "VERISEM_BACKUP_DIR"}
    env["PYTHONIOENCODING"] = "utf-8"
    if snapshot:
        env["VERISEM_BACKUP_DIR"] = str(SNAPSHOT)
    # Run from an unrelated cwd, isolated mode (-I), as the README prescribes.
    r = subprocess.run([PYTHON, "-B", "-I", str(EXP / script)], cwd=ROOT.parent, env=env,
                       capture_output=True, text=True, encoding="utf-8", timeout=600)
    assert r.returncode == 0, r.stderr[-2000:]
    return r.stdout


def test_scripts_and_readme_present():
    assert (EXP / "README.md").is_file()
    for s in SCRIPTS:
        assert (EXP / s).is_file(), s


@pytest.mark.parametrize("script", [f"experiments/{s}" for s in SCRIPTS] + ["scripts/backup_collections.py"])
def test_no_machine_specific_paths(script):
    src = (ROOT / script).read_text(encoding="utf-8")
    assert not re.search(r"[A-Za-z]:[/\\]", src), "absolute Windows path"
    assert 'open("rank_exp.py"' not in src, "depends on the current working directory"
    compile(src, script, "exec")  # syntax check, no .pyc written


def test_forensics_experiment_reproduces_reported_result():
    out = _run("foren_exp.py", snapshot=False)
    assert "TP=0 FP=0 FN=30 TN=10" in out  # config A: 0/30 detected (Section 4.2.3)
    assert "TP=5 FP=0 FN=25 TN=10" in out  # config B: recall 0.17


@needs_snapshot
def test_reports_which_snapshot_was_used():
    assert _run("rank_exp.py").splitlines()[0] == f"snapshot: {SNAPSHOT.name}"


@pytest.mark.skipif(_newest_local_snapshot() is None, reason="no snapshot in backups/")
def test_default_snapshot_is_newest_backup():
    out = _run("rank_exp.py", snapshot=False)
    assert out.splitlines()[0] == f"snapshot: {_newest_local_snapshot().name}"


@needs_snapshot
def test_recompute_matches_stored_scores():
    m = re.search(r"pairs (\d+) identical\(±0\.05\) (\d+)", _run("recompute.py"))
    assert m and m.group(1) == m.group(2) and int(m.group(1)) > 0, "current engine no longer reproduces stored scores"


@needs_reference
def test_ranking_experiment_reproduces_reported_result():
    out = _run("rank_exp.py")
    row = next(l for l in out.splitlines() if l.startswith("Verisem full"))
    assert row.split()[2:] == ["0.985", "0.997", "1.000", "0.933", "0.920", "0.981"]
    if SNAPSHOT.name in HYBRID_ROWS:
        hybrid = next(l for l in out.splitlines() if l.startswith("Hybrid S_nlp"))
        assert hybrid.split()[2:] == HYBRID_ROWS[SNAPSHOT.name]
