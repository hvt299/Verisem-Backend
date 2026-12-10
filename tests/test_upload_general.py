"""P3-1c, SEC-07 / SEC-11: POST /upload (logos, gallery, KYC licence, JD file, avatar).

Before the fix the route accepted any file type (HTML and SVG were stored on the
Cloudinary domain as active content), read the whole body into memory before the size
check, and returned the raw exception text as a 500 when Cloudinary failed.
"""
import io
import zipfile

import pytest

URL = "/api/v1/upload"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
JPG = b"\xff\xd8\xff\xe0" + b"\x00" * 64
PDF = b"%PDF-1.7\n" + b"\x00" * 64


def _docx() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("word/document.xml", "<w:document/>")
    return buf.getvalue()


@pytest.fixture
def uploads(monkeypatch):
    calls = []

    async def fake_upload(content, filename, *args, **kwargs):
        calls.append(filename)
        return f"https://res.cloudinary.com/demo/{filename}"

    monkeypatch.setattr("app.routers.upload_router.upload_file_to_cloudinary", fake_upload)
    return calls


def _post(client, headers, name, content, mime="application/octet-stream"):
    return client.post(URL, headers=headers, files={"file": (name, content, mime)})


@pytest.mark.parametrize("name,content,mime", [
    ("page.html", b"<html><script>alert(1)</script></html>", "text/html"),
    ("logo.svg", b'<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"/>', "image/svg+xml"),
    ("fake.png", b"<script>alert(1)</script>", "image/png"),  # name and MIME lie, bytes do not
    ("tool.exe", b"MZ\x90\x00" + b"\x00" * 64, "application/octet-stream"),
])
def test_active_or_unknown_content_is_refused(client, make_user, uploads, name, content, mime):
    _, headers = make_user("hr_owner")
    r = _post(client, headers, name, content, mime)
    assert r.status_code == 400
    assert uploads == []


@pytest.mark.parametrize("name,content", [
    ("logo.png", PNG), ("photo.jpeg", JPG), ("license.pdf", PDF), ("jd.docx", _docx()),
])
def test_images_and_documents_are_accepted(client, make_user, uploads, name, content):
    _, headers = make_user("hr_owner")
    r = _post(client, headers, name, content)
    assert r.status_code == 200, r.text
    assert r.json()["url"].startswith("https://res.cloudinary.com/")
    assert len(uploads) == 1


def test_oversized_file_is_refused(client, make_user, uploads):
    _, headers = make_user("hr_owner")
    r = _post(client, headers, "big.pdf", PDF + b"\x00" * (5 * 1024 * 1024))
    assert r.status_code == 400
    assert uploads == []


def test_storage_failure_does_not_leak_internal_details(client, make_user, monkeypatch):
    async def broken(*args, **kwargs):
        raise Exception("cloudinary api_secret=abc123 rejected")

    monkeypatch.setattr("app.routers.upload_router.upload_file_to_cloudinary", broken)
    _, headers = make_user("hr_owner")
    r = _post(client, headers, "logo.png", PNG)
    assert r.status_code == 502
    assert "abc123" not in r.text
