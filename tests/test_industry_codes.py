"""Industry codes must be the same everywhere: jobs, companies, the skill dictionary and the
weight profiles (system_settings.industry_weights). The skill seed used to take the code from
the CSV text ("CustomerService" -> "customerservice") instead of the folder name
("customer_service"), and one benchmark job used "accounting_auditing" (no weight profile).
Both were fixed in the database on 02/12/2026; these tests keep them fixed.
"""
import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
WEIGHT_KEYS = set(json.loads((ROOT / "data" / "system_settings" / "system_settings.json").read_text(encoding="utf-8"))[0]["industry_weights"])


def _load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_skill_seed_uses_weight_profile_codes():
    rows = _load("seed_skills").load_skill_rows(str(ROOT / "data" / "skills"))
    assert len(rows) > 1000
    codes = {r["industry"] for r in rows}
    assert codes <= WEIGHT_KEYS, codes - WEIGHT_KEYS
    assert {"customer_service", "electronics_telecom", "energy_agriculture", "media_publishing", "retail_lifestyle"} <= codes



def _newest_snapshot():
    snaps = [p for p in (ROOT / "backups").glob("backup_*") if (p / "jobs.json").is_file()]
    return max(snaps, key=lambda p: p.name[-15:]) if snaps else None


@pytest.mark.skipif(_newest_snapshot() is None, reason="no DB snapshot in backups/")
def test_database_snapshot_uses_only_profile_codes():
    snap = _newest_snapshot()
    load = lambda c: json.loads((snap / f"{c}.json").read_text(encoding="utf-8"))
    valid = set(load("system_settings")[0]["industry_weights"]) - {"default"}
    assert {j.get("industry") for j in load("jobs")} - valid == set()
    assert {i for c in load("companies") for i in c.get("industries") or []} - valid == set()
    assert {s.get("industry") for s in load("skills")} - valid == set()
