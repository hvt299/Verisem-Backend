"""P2-3: unit tests of the scoring engine (Section 1.4 / 3.1.2 of the thesis).
Pure functions only: no network, no database."""
import math

import pytest

from app.services import nlp_engine, vector_engine


# ------------------------------------------------------------ dense score (top-k chunk cosine)

def test_dense_identical_vectors_score_100():
    assert vector_engine.calculate_dense_score([[1.0, 2.0, 3.0]], [1.0, 2.0, 3.0]) == 100.0


def test_dense_orthogonal_vectors_score_0():
    assert vector_engine.calculate_dense_score([[1.0, 0.0]], [0.0, 1.0]) == 0.0


def test_dense_averages_the_top_k_chunks_only():
    jd = [1.0, 0.0]
    chunks = [[1.0, 0.0], [1.0, 1.0], [0.0, 1.0], [-1.0, 0.0]]  # cosines 1, 0.707, 0, -1
    expected = round((100 + 100 / math.sqrt(2) + 0) / 3, 2)
    assert vector_engine.calculate_dense_score(chunks, jd, top_k=3) == expected


def test_dense_accepts_a_single_flat_vector():
    assert vector_engine.calculate_dense_score([0.0, 2.0], [0.0, 5.0]) == 100.0


@pytest.mark.parametrize("cv, jd", [([], [1.0]), ([[1.0]], []), ([[0.0, 0.0]], [1.0, 1.0]),
                                    ([[1.0, 2.0]], [0.0, 0.0]), ([[1.0, 2.0, 3.0]], [1.0, 2.0])])
def test_dense_degenerate_inputs_score_0(cv, jd):
    assert vector_engine.calculate_dense_score(cv, jd) == 0.0


# ------------------------------------------------------------ sparse score (BM25-inspired)

def test_sparse_full_overlap_is_high_and_bounded():
    s = vector_engine.calculate_sparse_score("python fastapi docker", "python fastapi docker")
    assert 90 <= s <= 100


def test_sparse_no_overlap_scores_0():
    assert vector_engine.calculate_sparse_score("accounting excel", "python docker") == 0.0


def test_sparse_more_matching_terms_score_higher():
    jd = "python fastapi docker kubernetes"
    low = vector_engine.calculate_sparse_score("python developer", jd)
    high = vector_engine.calculate_sparse_score("python fastapi docker developer", jd)
    assert 0 < low < high


def test_sparse_term_frequency_saturates():
    jd = "python"
    once = vector_engine.calculate_sparse_score("python", jd)
    many = vector_engine.calculate_sparse_score("python " * 50, jd)
    assert many <= 100 and many - once < once  # BM25 saturation: repeating a word adds little


@pytest.mark.parametrize("cv, jd", [("", "python"), ("python", ""), ("!!!", "python")])
def test_sparse_empty_inputs_score_0(cv, jd):
    assert vector_engine.calculate_sparse_score(cv, jd) == 0.0


# ------------------------------------------------------------ sigmoid penalties (Figure 1.7, Section 1.4.3)

@pytest.mark.parametrize("gap, expected", [(0, 0.0), (3, 0.0), (4, 1.0), (12, 12.5), (24, 24.8)])
def test_gap_penalty_matches_the_values_in_section_1_4_3(gap, expected):
    assert round(nlp_engine.calculate_gap_penalty(gap), 1) == expected


def test_gap_penalty_is_increasing_and_bounded_by_25():
    values = [nlp_engine.calculate_gap_penalty(g) for g in range(4, 61)]
    assert all(a < b for a, b in zip(values, values[1:]))
    assert values[-1] < 25.0


def test_hop_penalty_value_in_section_1_4_3():
    # 4 years at 8 companies: tenure 0.5 year -> 16.4 points
    assert round(nlp_engine.calculate_hop_penalty(4, 8), 1) == 16.4


@pytest.mark.parametrize("yoe, hops", [(0, 5), (6, 5), (3, 1), (2.4, 2)])
def test_hop_penalty_is_zero_for_stable_careers_or_no_experience(yoe, hops):
    assert nlp_engine.calculate_hop_penalty(yoe, hops) == 0.0


def test_hop_penalty_grows_as_tenure_shrinks():
    assert nlp_engine.calculate_hop_penalty(4, 8) > nlp_engine.calculate_hop_penalty(4, 5) > 0


# ------------------------------------------------------------ tier

@pytest.mark.parametrize("score, tier", [(100, "TOP_MATCH"), (90, "TOP_MATCH"), (89.99, "STRONG_MATCH"),
                                         (75, "STRONG_MATCH"), (74.99, "POTENTIAL_MATCH"), (60, "POTENTIAL_MATCH"),
                                         (59.99, "NOT_RECOMMENDED"), (0, "NOT_RECOMMENDED")])
def test_tier_thresholds(score, tier):
    assert nlp_engine.score_to_tier(score) == tier


def test_score_cv_applies_the_fraud_penalty_and_reports_the_tier(monkeypatch):
    # skill, nlp, experience, education weights and alpha (the format stored in system_settings)
    monkeypatch.setitem(nlp_engine.GLOBAL_SYSTEM_SETTINGS, "industry_weights", {"it": [0.4, 0.3, 0.2, 0.1, 0.35]})
    jd = {"industry": "it", "required_skills": [], "preferred_skills": [], "min_yoe": 0, "education": {},
          "jd_search_text": "python", "jd_vector_ref": []}
    cv = {"raw_text": "python developer", "skills": [], "years_of_experience": 2, "job_hops": 1, "gap_months": 0}
    clean = nlp_engine.score_cv(dict(cv), jd)
    cheat = nlp_engine.score_cv({**cv, "fraud_analysis": {"detected": True, "penalty": 20}}, jd)
    assert cheat["score_breakdown"]["penalty_score"] == clean["score_breakdown"]["penalty_score"] + 20
    assert cheat["total_score"] == max(0.0, round(clean["total_score"] - 20, 2))
    assert cheat["match_tier"] == nlp_engine.score_to_tier(cheat["total_score"])
