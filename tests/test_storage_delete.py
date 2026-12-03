"""Deleting a Cloudinary file: destroy() does not accept resource_type="auto"."""
import asyncio

import pytest

from app.services import storage_service


@pytest.fixture
def destroyed(monkeypatch):
    calls = []

    def fake_destroy(public_id, **kwargs):
        calls.append((public_id, kwargs))
        return {"result": "ok"}

    monkeypatch.setattr(storage_service.cloudinary.uploader, "destroy", fake_destroy)
    return calls


def _delete(url):
    return asyncio.run(storage_service.delete_file_from_cloudinary(url))


def test_pdf_uploaded_as_image_is_destroyed_as_image(destroyed):
    url = "https://res.cloudinary.com/demo/image/upload/v1733150000/ats_cv_library/CV_Nguyen_ab12cd34.pdf"
    assert _delete(url) is True
    assert destroyed == [("ats_cv_library/CV_Nguyen_ab12cd34", {"resource_type": "image", "invalidate": True})]


def test_raw_file_keeps_its_extension_in_public_id(destroyed):
    url = "https://res.cloudinary.com/demo/raw/upload/v1733150000/ats_cv_library/CV_Tran_ef56ab78.docx"
    assert _delete(url) is True
    assert destroyed == [("ats_cv_library/CV_Tran_ef56ab78.docx", {"resource_type": "raw", "invalidate": True})]


def test_url_without_version_and_with_query(destroyed):
    url = "https://res.cloudinary.com/demo/image/upload/ats_cv_library/a_b.pdf?_a=xyz"
    assert _delete(url) is True
    assert destroyed[0][0] == "ats_cv_library/a_b"


def test_non_cloudinary_url_is_ignored(destroyed):
    assert _delete("https://example.com/file.pdf") is False
    assert destroyed == []


def test_destroy_not_found_returns_false(monkeypatch):
    monkeypatch.setattr(storage_service.cloudinary.uploader, "destroy", lambda *a, **k: {"result": "not found"})
    assert _delete("https://res.cloudinary.com/demo/image/upload/v1/f/x.pdf") is False
