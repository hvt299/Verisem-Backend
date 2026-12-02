"""P1-9: every industry code of the skill dictionary has its own weight profile
(no silent fallback to "default"), the code defaults match the seeded settings,
and seed data only uses industry codes that exist in the dictionary.
Note: the benchmark job already stored in the DB keeps "accounting_auditing" on
purpose (changing it would change Table 4.3); only the seed files are fixed.
"""
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
INDUSTRIES = sorted(p.name for p in (ROOT / "data" / "skills").iterdir() if p.is_dir())


def _seeded_weights():
    st = json.loads((ROOT / "data" / "system_settings" / "system_settings.json").read_text(encoding="utf-8"))
    return (st[0] if isinstance(st, list) else st)["industry_weights"]


def test_every_dictionary_industry_has_a_profile():
    assert sorted(set(INDUSTRIES) - set(_seeded_weights())) == []


def test_code_defaults_match_seeded_settings():
    from app.services.nlp_engine import DEFAULT_SYSTEM_SETTINGS
    code = {k: list(v) for k, v in DEFAULT_SYSTEM_SETTINGS["industry_weights"].items()}
    assert code == _seeded_weights()


@pytest.mark.parametrize("industry, profile", sorted(_seeded_weights().items()))
def test_profiles_are_valid(industry, profile):
    skill, nlp, exp, edu, alpha = profile
    assert abs(skill + nlp + exp + edu - 1.0) < 1e-9, industry
    assert 0.0 <= alpha <= 1.0


def test_benchmark_seed_uses_dictionary_codes():
    bench = json.loads((ROOT / "data" / "benchmark_case_study.json").read_text(encoding="utf-8"))
    used = {j["industry"] for j in bench["benchmark_jobs"]}
    assert used - set(INDUSTRIES) == set()
