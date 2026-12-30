"""SEC-12 (P3 Group 2): the CV text sent to Gemini and to the embedding service carries no e-mail, phone number or profile link.

Before: extract_cv_metrics_with_llm, generate_interview_questions and generate_cv_mentor_review
sent the first 8,000 characters of the CV as they were. The contact details are not needed by
any of the three prompts (they are extracted by rules on the server).
"""
import json
import re
import types as pytypes

import pytest

from tests.conftest import run

CV = """Nguyễn Văn An
Email: an.nguyen@gmail.com | SĐT: 0912 345 678 | Zalo: 0987.654.321 | (+84) 903-123-456
LinkedIn: linkedin.com/in/an-nguyen | https://github.com/annguyen | Hotline: +1 (415) 555-0100
KINH NGHIỆM
06.2019 - 08.2021  Backend Developer, FPT Software (Python 3.11, Django 4.2)
01/2022 - nay      Senior Engineer, VNG: giảm 30% độ trễ, phục vụ 1,000,000 người dùng
HỌC VẤN: Đại học Bách khoa Hà Nội 2015 - 2019, GPA 3.6/4.0, IELTS 7.0
Lương mong muốn: 35.000.000 VNĐ; mã số sinh viên 20151234
"""

CONTACTS = ["an.nguyen@gmail.com", "0912 345 678", "0987.654.321", "903-123-456",
            "linkedin.com/in/an-nguyen", "github.com/annguyen", "555-0100"]
KEPT = ["Nguyễn Văn An", "06.2019 - 08.2021", "01/2022 - nay", "Python 3.11", "Django 4.2", "30%",
        "1,000,000", "2015 - 2019", "GPA 3.6/4.0", "IELTS 7.0", "35.000.000", "20151234", "FPT Software"]


def test_contact_details_are_masked_and_the_rest_is_kept():
    from app.services.pii_redaction import redact_contact_details

    out = redact_contact_details(CV)

    for contact in CONTACTS:
        assert contact not in out, contact
    for text in KEPT:
        assert text in out, text
    assert out.count("[email]") == 1 and out.count("[phone]") == 4 and out.count("[link]") == 2


@pytest.mark.parametrize("text, expected", [
    ("Email: khanh.linh@gmai\nl.com\nNữ", "Email: [email]\nNữ"),       # broken inside the domain (a benchmark CV)
    ("Email: khanh.linh@gmail\n.com\nNữ", "Email: [email]\nNữ"),
    ("Email: khanh.linh@gmail\nHỌC VẤN\n2015", "Email: [email]\nHỌC VẤN\n2015"),
    ("Spring @Transactional, ASP.NET\nNode.js", "Spring @Transactional, ASP.NET\nNode.js"),
])
def test_an_address_wrapped_by_the_pdf_extraction_is_masked(text, expected):
    from app.services.pii_redaction import redact_contact_details

    assert redact_contact_details(text) == expected


class FakeGemini:
    """Stands in for google-genai: records the prompt and returns a fixed JSON answer."""

    def __init__(self, answer: dict):
        self.prompts = []

        async def generate_content(model, contents, config):
            self.prompts.append(contents)
            return pytypes.SimpleNamespace(text=json.dumps(answer))

        self.aio = pytypes.SimpleNamespace(models=pytypes.SimpleNamespace(generate_content=generate_content))


@pytest.mark.parametrize("call, answer", [
    (lambda llm: llm.extract_cv_metrics_with_llm(CV), {"education_level": "Cử nhân"}),
    (lambda llm: llm.generate_interview_questions(CV, "Backend Python"), {"questions": []}),
    (lambda llm: llm.generate_cv_mentor_review(CV, "Backend Python", "Backend", []), {"summary": "", "suggestions": []}),
])
def test_no_contact_detail_reaches_the_llm(monkeypatch, call, answer):
    from app.services import llm_service

    fake = FakeGemini(answer)
    monkeypatch.setattr(llm_service, "client", fake)

    run(call(llm_service))

    assert fake.prompts, "the LLM was not called"
    for prompt in fake.prompts:
        for contact in CONTACTS:
            assert contact not in prompt, contact
        assert "06.2019 - 08.2021" in prompt  # the dates the extraction needs are still there


def test_every_demo_cv_loses_its_contact_details_but_no_dates():
    from app.services.pii_redaction import redact_contact_details
    from scripts.restore_backup import newest_backup

    cvs = json.loads((newest_backup() / "cvs.json").read_text(encoding="utf-8"))
    year_range = re.compile(r"\b(19|20)\d{2}\b")
    for cv in cvs:
        text = cv.get("raw_text") or ""
        out = redact_contact_details(text)
        email = (cv.get("candidate_info") or {}).get("email")
        if email and email in text:
            assert email not in out
        assert not re.search(r"[\w.+\-]+@[\w\-]+\.[a-z]{2,}", out, re.I)
        assert len(year_range.findall(out)) == len(year_range.findall(text)), cv.get("filename")
        assert out.count("[phone]") <= 2, cv.get("filename")


def test_no_contact_detail_reaches_the_embedding_service(monkeypatch):
    from app.services import vector_engine

    sent = []

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, json, headers, timeout):
            sent.append(json["text"])
            assert headers == {"X-Embedding-Key": "embed-secret"}  # M2
            return pytypes.SimpleNamespace(status_code=200, json=lambda: {"embedding": [1.0, 0.0]})

    monkeypatch.setenv("EMBEDDING_API_KEY", "embed-secret")
    monkeypatch.setattr(vector_engine, "COLAB_API_URL", "http://embedding.test/api/embed")
    monkeypatch.setattr(vector_engine.httpx, "AsyncClient", FakeClient)

    # Long enough for several 300-word chunks; the last contact line straddles character 8,000.
    filler = "Phát triển REST API với FastAPI. "
    text = CV + filler * ((7990 - len(CV)) // len(filler))
    text += " " * (7990 - len(text)) + "late.contact@gmail.com"
    info = {"education_level": "Cử nhân", "years_of_experience": 5}
    vectors = run(vector_engine.get_cv_embeddings(vector_engine.compress_cv_data(text, info, ["Python"])))

    assert len(sent) > 1 and len(vectors) == len(sent)
    body = " ".join(sent)
    for contact in CONTACTS + ["late.contact", "@gmail"]:
        assert contact not in body, contact
    for kept in ("Nguyễn Văn An", "06.2019 - 08.2021", "FPT Software", "Kỹ năng: Python"):
        assert kept in body, kept
