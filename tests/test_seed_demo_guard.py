"""P0-4: the demo seed script writes `target_score` straight into `ai_score`
(fake scores, bypassing the engine) and wipes applications/cvs/cover_letters.
It must be clearly named and must refuse to run without explicit confirmation.
"""
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OLD = ROOT / "scripts" / "seed_cvs_and_applications.py"
NEW = ROOT / "scripts" / "seed_demo_ui_only.py"
FLAG = "I_KNOW_SCORES_ARE_FAKE"


def _run(extra_env):
    env = {k: v for k, v in os.environ.items() if k != FLAG}
    # Unreachable DB: if the guard were missing, the script would try to connect here.
    env["MONGO_URL"] = "mongodb://127.0.0.1:1/?serverSelectionTimeoutMS=300"
    env["PYTHONIOENCODING"] = "utf-8"
    env.update(extra_env)
    return subprocess.run(
        [sys.executable, "-B", str(NEW)], cwd=ROOT, env=env,
        capture_output=True, text=True, encoding="utf-8", timeout=120,
    )


def test_old_script_name_is_gone():
    assert not OLD.exists()


def test_new_script_has_warning_header():
    head = NEW.read_text(encoding="utf-8")[:1500]
    assert "WARNING" in head
    assert FLAG in head


def test_refuses_without_confirmation():
    r = _run({})
    out = r.stdout + r.stderr
    assert r.returncode == 2, out
    assert FLAG in out
    assert "BẮT ĐẦU" not in out  # seeding never started


def test_refuses_with_wrong_confirmation_value():
    r = _run({FLAG: "yes"})
    assert r.returncode == 2, r.stdout + r.stderr
