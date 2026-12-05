"""P3 / COR-19: a CV named "CV.PDF" or "CV.DOCX" (upper-case extension, common on
Windows and phone scans) was rejected with HTTP 400 "Định dạng file không hỗ trợ"."""
import io

import docx
import fitz
import pytest
from fastapi import HTTPException, UploadFile

from tests.conftest import run


def _pdf_bytes(text="Nguyen Van A - Python Developer"):
    d = fitz.open()
    d.new_page().insert_text((72, 72), text, fontsize=11)
    data = d.tobytes()
    d.close()
    return data


def _docx_bytes(text="Nguyen Van A - Python Developer"):
    d = docx.Document()
    d.add_paragraph(text)
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()


@pytest.mark.parametrize("name", ["CV.PDF", "cv.Pdf", "cv.pdf"])
def test_pdf_extension_is_case_insensitive(name):
    from app.services.nlp_engine import extract_text

    upload = UploadFile(filename=name, file=io.BytesIO(b""))
    assert "Python Developer" in run(extract_text(upload, _pdf_bytes()))


def test_docx_extension_is_case_insensitive():
    from app.services.nlp_engine import extract_text

    upload = UploadFile(filename="CV.DOCX", file=io.BytesIO(b""))
    assert "Python Developer" in run(extract_text(upload, _docx_bytes()))


def test_a_bare_filename_is_accepted():
    from app.services.nlp_engine import extract_text

    assert "Python Developer" in run(extract_text("from_url.PDF", _pdf_bytes()))


def test_other_formats_are_still_rejected():
    from app.services.nlp_engine import extract_text

    with pytest.raises(HTTPException) as exc:
        run(extract_text("cv.TXT", b"plain text"))
    assert exc.value.status_code == 400
