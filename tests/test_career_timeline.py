"""Career metrics are computed in code from the dates the LLM copies out of the CV,
so the same CV always gets the same gap / hops / years (no free-form LLM arithmetic)."""
import asyncio
from datetime import date

import pytest

from app.services import nlp_engine
from app.services.career_timeline import compute_career_metrics, parse_month

TODAY = date(2026, 12, 3)


def job(org, start, end, kind="full-time"):
    return {"organization": org, "title": "Dev", "start": start, "end": end, "employment_type": kind}


def edu(start, end):
    return {"institution": "Uni", "start": start, "end": end}


@pytest.mark.parametrize("raw,is_end,expected", [
    ("2021-09", False, (2021, 9)),
    ("09/2021", False, (2021, 9)),
    ("9/2021", True, (2021, 9)),
    ("2020", False, (2020, 1)),
    ("2020", True, (2020, 12)),
    ("present", True, (2026, 12)),
    ("Hiện tại", True, (2026, 12)),
    ("", True, None),
    ("unknown", False, None),
])
def test_parse_month(raw, is_end, expected):
    assert parse_month(raw, is_end=is_end, today=TODAY) == expected


def test_graduation_to_first_job_is_not_a_career_gap():
    # The case reported on the demo CV: study 2015-2020, first job 09/2021 - now.
    m = compute_career_metrics([job("FPT", "2021-09", "present")], [edu("2015", "2020")], today=TODAY)
    assert m == {"years_of_experience": 5.3, "job_hops": 1, "gap_months": 0}


def test_gap_between_two_jobs():
    work = [job("A", "2019-01", "2020-06"), job("B", "2021-08", "present")]
    m = compute_career_metrics(work, [], today=TODAY)
    assert m["gap_months"] == 13          # 07/2020 .. 07/2021
    assert m["job_hops"] == 2


def test_study_or_internship_fills_a_gap():
    work = [job("A", "2018-01", "2019-12"), job("B", "2022-01", "present"),
            job("C", "2021-06", "2021-12", kind="internship")]
    m = compute_career_metrics(work, [edu("2020-01", "2021-05")], today=TODAY)
    assert m["gap_months"] == 0


def test_overlapping_jobs_are_merged_and_same_company_counted_once():
    work = [job("FPT Software", "2019-01", "2021-12"), job("fpt software ", "2022-01", "2023-12"),
            job("Freelance", "2020-01", "2020-12", kind="freelance")]
    m = compute_career_metrics(work, [], today=TODAY)
    assert m == {"years_of_experience": 5.0, "job_hops": 2, "gap_months": 0}


def test_internships_do_not_count_as_experience_or_hops():
    work = [job("A", "2024-06", "2024-08", kind="internship"), job("B", "2025-01", "2025-03", kind="internship")]
    m = compute_career_metrics(work, [], today=TODAY)
    assert m == {"years_of_experience": 0.0, "job_hops": 1, "gap_months": 0}


def test_year_only_dates_never_create_a_gap_inside_the_same_year():
    work = [job("A", "2019", "2020"), job("B", "2021", "present")]
    assert compute_career_metrics(work, [], today=TODAY)["gap_months"] == 0


def test_invalid_or_future_periods_are_ignored_or_clipped():
    work = [job("A", "garbage", "2020"), job("B", "2025-01", "2030-12"), job("C", "2024-05", "2023-01")]
    m = compute_career_metrics(work, [], today=TODAY)
    assert m == {"years_of_experience": 2.0, "job_hops": 1, "gap_months": 0}


def test_empty_history_gives_defaults():
    assert compute_career_metrics([], [], today=TODAY) == {"years_of_experience": 0.0, "job_hops": 1, "gap_months": 0}


def _analyze(monkeypatch, llm):
    async def fake_llm(text):
        return llm
    monkeypatch.setattr(nlp_engine, "extract_cv_metrics_with_llm", fake_llm)
    return asyncio.run(nlp_engine.analyze_cv_text("Nguyen Van A\nemail a@x.vn\nPython developer"))


def test_analyze_cv_text_uses_computed_metrics_not_llm_numbers(monkeypatch):
    llm = {"is_fallback": False, "education_level": "Cử nhân", "languages": [], "certifications": [], "skills": [],
           "work_history": [job("A", "2019-01", "2020-06"), job("B", "2021-08", "2022-12")],
           "education_history": [edu("2015", "2018")],
           # Numbers a model might still return: they must be ignored.
           "gap_months": 14, "job_hops": 7, "years_of_experience": 9.0}
    out = _analyze(monkeypatch, llm)
    assert (out["gap_months"], out["job_hops"], out["years_of_experience"]) == (13, 2, 2.9)


def test_analyze_cv_text_without_dates_keeps_regex_years(monkeypatch):
    llm = {"is_fallback": False, "education_level": "Cử nhân", "languages": [], "certifications": [], "skills": [],
           "work_history": [], "education_history": []}

    async def fake_llm(text):
        return llm
    monkeypatch.setattr(nlp_engine, "extract_cv_metrics_with_llm", fake_llm)
    out = asyncio.run(nlp_engine.analyze_cv_text("Python developer with 4 years of experience"))
    assert (out["gap_months"], out["job_hops"], out["years_of_experience"]) == (0, 1, 4.0)
