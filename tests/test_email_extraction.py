"""P1-7: an e-mail address broken across lines by the PDF text extractor
(e.g. "...@gmail.co\\nm", "...@gmai\\nl.com") must be extracted whole.
It was wrong for 4/50 benchmark CVs (Section 4.4 "Extraction errors") and the
extracted e-mail is used to detect duplicate CVs.
"""
import json
from pathlib import Path

import pytest

from app.services.nlp_engine import extract_basic_info

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("text, expected", [
    ("0901.334.455 bach.caodinh2002@gmail.co\nm\nNam Khu phố 6", "bach.caodinh2002@gmail.com"),
    ("0932.119.988 khanhlinh.frontendweb@gmai\nl.com\nNữ Tôn Đức Thắng", "khanhlinh.frontendweb@gmail.com"),
    ("a.b@company.com.v\nn\nHà Nội", "a.b@company.com.vn"),
    ("x@gmail.co \r\n m \nNam", "x@gmail.com"),
])
def test_email_broken_across_lines_is_rejoined(text, expected):
    assert extract_basic_info(text)["email"] == expected


@pytest.mark.parametrize("text, expected", [
    ("Email: an.nguyen@gmail.com\nNam 0901234567", "an.nguyen@gmail.com"),
    ("Email: an.nguyen@gmail.com\nhanoi office", "an.nguyen@gmail.com"),
    ("contact@startup.co\nNguyen Van A", "contact@startup.co"),
    ("team@fpt.com.vn\nm", "team@fpt.com.vn"),
    ("no email here\n0901234567", None),
])
def test_complete_emails_are_not_changed(text, expected):
    assert extract_basic_info(text)["email"] == expected


def _snapshot():
    snaps = sorted((p for p in (ROOT / "backups").glob("backup_*") if (p / "cvs.json").is_file()),
                   key=lambda p: p.name[-15:])
    return snaps[-1] if snaps else None


@pytest.mark.skipif(_snapshot() is None, reason="no DB snapshot in backups/")
def test_all_benchmark_cvs_yield_the_labelled_email():
    cvs = json.loads((_snapshot() / "cvs.json").read_text(encoding="utf-8"))
    bench = json.loads((ROOT / "data" / "benchmark_case_study.json").read_text(encoding="utf-8"))
    labelled = {c["email"].lower() for c in bench["candidates"]}

    # Demo cheat CVs uploaded for the forensics demo are not part of the benchmark (see experiments/).
    is_demo = lambda cv: ((cv.get("candidate_info") or {}).get("email") or "").endswith("@forensics.example")
    demo = [cv for cv in cvs if is_demo(cv)]
    cvs = [cv for cv in cvs if not is_demo(cv)]

    extracted = [(extract_basic_info(cv["raw_text"])["email"] or "").lower() for cv in cvs]

    wrong = [e for e in extracted if e not in labelled]
    assert len(cvs) == 50 and wrong == []
    # The reserved e-mail written into each demo CV is extracted as well.
    assert all(extract_basic_info(cv["raw_text"])["email"].endswith("@forensics.example") for cv in demo)
