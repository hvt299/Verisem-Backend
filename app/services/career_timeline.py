"""Deterministic career metrics from the timeline copied out of a CV.

The LLM only transcribes the periods written in the CV (organisation, start, end, type);
years of experience, job hops and the largest career gap are computed here, so the same
dates always give the same numbers.

Conventions:
- A year without a month starts in January and ends in December, so year-only dates never
  create a gap inside the same year (the benefit of the doubt goes to the candidate).
- "present" / "hiện tại" / "nay" is the current month; ends in the future are clipped to it.
- A career gap is a run of months without work, internship or study, counted only after the
  first non-internship job has started: looking for the first job after graduation is not a gap.
  The time between the last job and today is not counted either.
- Internships fill gaps but do not count as experience or as a job hop.
- Job hops = number of distinct organisations of the non-internship jobs (at least 1).
"""
import re
import unicodedata
from datetime import date
from typing import Iterable, List, Optional, Tuple

PRESENT_WORDS = ("present", "now", "current", "hien tai", "nay", "den nay")
INTERNSHIP = "internship"

_YM = re.compile(r"^(\d{4})\s*[-/.]\s*(\d{1,2})$")
_MY = re.compile(r"^(\d{1,2})\s*[-/.]\s*(\d{4})$")
_Y = re.compile(r"^(\d{4})$")


def _fold(text: str) -> str:
    text = unicodedata.normalize("NFD", text or "")
    text = "".join(ch for ch in text if unicodedata.category(ch) != "Mn")
    return text.replace("đ", "d").replace("Đ", "D").lower().strip()


def parse_month(raw, *, is_end: bool, today: date) -> Optional[Tuple[int, int]]:
    """'2021-09' | '09/2021' | '2021' | 'present' -> (year, month), or None if unreadable."""
    text = _fold(str(raw or ""))
    if not text:
        return None
    if text in PRESENT_WORDS:
        return (today.year, today.month) if is_end else None
    m = _YM.match(text)
    if m:
        year, month = int(m.group(1)), int(m.group(2))
    else:
        m = _MY.match(text)
        if m:
            month, year = int(m.group(1)), int(m.group(2))
        else:
            m = _Y.match(text)
            if not m:
                return None
            year, month = int(m.group(1)), 12 if is_end else 1
    # Future ends (expected graduation, contract end) are accepted here and clipped to today later.
    if not (1950 <= year <= 2100 and 1 <= month <= 12):
        return None
    return year, month


def _index(ym: Tuple[int, int]) -> int:
    return ym[0] * 12 + ym[1] - 1


def _interval(item: dict, today: date) -> Optional[Tuple[int, int]]:
    start = parse_month(item.get("start"), is_end=False, today=today)
    if start is None:
        return None
    end = parse_month(item.get("end"), is_end=True, today=today)
    if end is None:
        # Missing end: a single period inside the start year/month.
        end = parse_month(item.get("start"), is_end=True, today=today)
    now = _index((today.year, today.month))
    s, e = _index(start), min(_index(end), now)
    if s > now or s > e:
        return None
    return s, e


def _merge(intervals: Iterable[Tuple[int, int]]) -> List[Tuple[int, int]]:
    merged: List[Tuple[int, int]] = []
    for s, e in sorted(intervals):
        if merged and s <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        else:
            merged.append((s, e))
    return merged


def compute_career_metrics(work_history, education_history, today: Optional[date] = None) -> dict:
    today = today or date.today()
    jobs, internships, organisations = [], [], set()
    for item in work_history or []:
        if not isinstance(item, dict):
            continue
        span = _interval(item, today)
        if span is None:
            continue
        if _fold(item.get("employment_type", "")) == INTERNSHIP:
            internships.append(span)
        else:
            jobs.append(span)
            org = " ".join(_fold(item.get("organization", "")).split())
            organisations.add(org or f"#{len(organisations)}")
    studies = [span for item in education_history or [] if isinstance(item, dict)
               for span in [_interval(item, today)] if span is not None]

    work = _merge(jobs)
    years = round(sum(e - s + 1 for s, e in work) / 12, 1)

    gap = 0
    if work:
        career_start = work[0][0]
        covered = _merge(span for span in jobs + internships + studies if span[1] >= career_start)
        covered = [(max(s, career_start), e) for s, e in covered]
        for (_, prev_end), (next_start, _) in zip(covered, covered[1:]):
            gap = max(gap, next_start - prev_end - 1)

    return {"years_of_experience": years, "job_hops": max(len(organisations), 1), "gap_months": gap}
