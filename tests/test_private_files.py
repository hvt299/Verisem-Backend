"""SEC-06 (P3 Group 2): CVs, cover letters and KYC licences are private files.

Before: every file was uploaded with the default delivery type "upload", so its URL, stored in
the database and sent to every client that could see the record, opened the file for anyone,
forever. Now these files are "authenticated" assets: the stored URL is refused by Cloudinary,
and clients get a link to GET /api/v1/files/view that expires after FILE_LINK_TTL.
No test talks to Cloudinary: the SDK and the download are monkeypatched.
"""
from datetime import timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from bson import ObjectId

from tests.conftest import run

ROOT = Path(__file__).resolve().parents[1]
PRIVATE = "https://res.cloudinary.com/demo/image/authenticated/v1733150000/ats_cv_library/CV_An_ab12cd34.pdf"
PRIVATE_DOCX = "https://res.cloudinary.com/demo/raw/authenticated/v1733150000/ats_cv_library/CV_Binh_ef56ab78.docx"
PUBLIC = "https://res.cloudinary.com/demo/image/upload/v1733150000/logos/acme.png"


@pytest.fixture(autouse=True)
def cloudinary_config(monkeypatch):
    import cloudinary
    monkeypatch.setenv("BACKEND_URL", "https://api.verisem.test")
    cloudinary.config(cloud_name="demo", api_key="123456", api_secret="test-secret")


def _token(link: str) -> str:
    return parse_qs(urlparse(link).query)["token"][0]


# ------------------------------------------------------------ upload

def test_private_upload_uses_the_authenticated_type_and_stores_no_signature(monkeypatch):
    from app.services import storage_service

    seen = {}

    def fake_upload(content, **options):
        seen.update(options)
        return {"public_id": "ats_cv_library/CV_An_ab12cd34", "version": 1733150000, "format": "pdf",
                "resource_type": "image", "type": "authenticated",
                "secure_url": "https://res.cloudinary.com/demo/image/authenticated/s--Xy12Ab34--/v1733150000/ats_cv_library/CV_An_ab12cd34.pdf"}

    monkeypatch.setattr(storage_service.cloudinary.uploader, "upload", fake_upload)

    url = run(storage_service.upload_file_to_cloudinary(b"%PDF-1.7", "CV_An.pdf", private=True))

    assert seen["type"] == "authenticated"
    assert url == PRIVATE  # no s--signature--: the stored URL alone opens nothing


def test_public_upload_is_unchanged(monkeypatch):
    from app.services import storage_service

    seen = {}

    def fake_upload(content, **options):
        seen.update(options)
        return {"secure_url": PUBLIC}

    monkeypatch.setattr(storage_service.cloudinary.uploader, "upload", fake_upload)

    assert run(storage_service.upload_file_to_cloudinary(b"\x89PNG", "acme.png")) == PUBLIC
    assert "type" not in seen


def test_cv_and_cover_letter_uploads_are_private():
    for router in ("applicant_router.py", "cv_router.py"):
        src = (ROOT / "app" / "routers" / router).read_text(encoding="utf-8")
        calls = [line for line in src.splitlines() if "await upload_file_to_cloudinary(" in line]
        assert len(calls) == 2 and all("private=True" in c for c in calls), router


def test_general_upload_is_private_only_when_asked(client, db, make_user, monkeypatch):
    calls = []

    async def fake_upload(content, filename, *args, **kwargs):
        calls.append(kwargs.get("private", False))
        return PRIVATE if kwargs.get("private") else PUBLIC

    monkeypatch.setattr("app.routers.upload_router.upload_file_to_cloudinary", fake_upload)
    _, h = make_user("hr_owner", company_id=str(ObjectId()))
    pdf = {"file": ("license.pdf", b"%PDF-1.7\n" + b"\x00" * 64, "application/pdf")}

    licence = client.post("/api/v1/upload?private=true", headers=h, files=pdf)
    logo = client.post("/api/v1/upload", headers=h, files={"file": ("logo.png", b"\x89PNG\r\n\x1a\n" + b"\x00" * 64, "image/png")})

    assert calls == [True, False]
    assert "/api/v1/files/view?token=" in licence.json()["url"]  # the response already carries a link
    assert logo.json()["url"] == PUBLIC


# ------------------------------------------------------------ responses carry links, never the stored URL

def test_api_responses_replace_private_urls_with_expiring_links(client, db, make_user):
    uid, h = make_user("applicant")
    run(db.cvs.insert_many([
        {"owner_user_id": uid, "filename": "a.pdf", "file_url": PRIVATE, "deleted_at": None},
        {"owner_user_id": uid, "filename": "b.pdf", "file_url": PUBLIC, "deleted_at": None},
    ]))

    r = client.get("/api/v1/apply/library", headers=h)

    assert r.status_code == 200
    assert "/authenticated/" not in r.text
    urls = {cv["filename"]: cv["file_url"] for cv in r.json()}
    assert urls["b.pdf"] == PUBLIC  # files uploaded before the change keep working as they are
    assert urls["a.pdf"].startswith("https://api.verisem.test/api/v1/files/view?token=")
    assert r.headers["content-length"] == str(len(r.content))


def test_link_opens_the_file_inline(client, monkeypatch):
    from app.core.file_links import make_file_link
    from app.services import storage_service

    fetched = []

    async def fake_fetch(url, max_bytes=0):
        fetched.append(url)
        return b"%PDF-1.7 content"

    monkeypatch.setattr(storage_service, "fetch_private_file", fake_fetch)

    r = client.get(f"/api/v1/files/view?token={_token(make_file_link(PRIVATE))}")

    assert r.status_code == 200 and r.content == b"%PDF-1.7 content"
    assert r.headers["content-type"] == "application/pdf"
    assert r.headers["content-disposition"].startswith("inline;")
    assert fetched == [PRIVATE]


def test_expired_forged_or_foreign_tokens_are_refused(client, monkeypatch):
    from app.core import file_links
    from app.core.security import create_access_token, encode_token, TOKEN_FILE

    expired = encode_token(TOKEN_FILE, {"u": PRIVATE}, timedelta(seconds=-1))
    access = create_access_token({"sub": "x", "role": "admin"})
    public = encode_token(TOKEN_FILE, {"u": PUBLIC}, timedelta(minutes=5))
    forged = _token(file_links.make_file_link(PRIVATE))[:-3] + "abc"

    assert client.get(f"/api/v1/files/view?token={expired}").status_code == 410
    for token in (access, public, forged):
        assert client.get(f"/api/v1/files/view?token={token}").status_code == 404


# ------------------------------------------------------------ requests: a link sent back is saved as the stored URL

def test_company_settings_keep_the_stored_licence_url(client, db, make_user):
    from app.core.file_links import make_file_link

    company = ObjectId()
    owner, h = make_user("hr_owner", company_id=str(company))
    run(db.companies.insert_one({"_id": company, "name": "ACME", "tax_code": "0101234567",
                                 "license_file_url": PRIVATE, "status": "verified",
                                 "owner_user_id": owner, "deleted_at": None}))

    # the settings form re-submits what it received: a link, not the stored URL
    r = client.patch("/api/v1/companies/settings", headers=h,
                     json={"description": "Mô tả mới", "license_file_url": make_file_link(PRIVATE)})

    assert r.status_code == 200
    saved = run(db.companies.find_one({"_id": company}))
    assert saved["license_file_url"] == PRIVATE
    assert saved["status"] == "verified"  # same licence: no new KYC review


def test_a_forged_link_is_not_resolved():
    from app.core.file_links import make_file_link, resolve_file_link

    link = make_file_link(PRIVATE)
    token = _token(link)
    forged = link.replace(token, token[:-3] + "abc")
    assert resolve_file_link(link) == PRIVATE
    assert resolve_file_link(forged) == forged
    assert resolve_file_link("https://x/license.pdf") == "https://x/license.pdf"


# ------------------------------------------------------------ storage helpers

def test_private_file_is_deleted_with_its_delivery_type(monkeypatch):
    from app.services import storage_service

    calls = []
    monkeypatch.setattr(storage_service.cloudinary.uploader, "destroy",
                        lambda public_id, **kw: calls.append((public_id, kw)) or {"result": "ok"})

    assert run(storage_service.delete_file_from_cloudinary(PRIVATE_DOCX)) is True
    assert calls == [("ats_cv_library/CV_Binh_ef56ab78.docx",
                      {"resource_type": "raw", "invalidate": True, "type": "authenticated"})]


def test_server_downloads_through_a_signed_expiring_api_url():
    from app.services import storage_service

    url = storage_service.private_download_url(PRIVATE)
    q = parse_qs(urlparse(url).query)

    assert url.startswith("https://api.cloudinary.com/v1_1/demo/image/download?")
    assert q["public_id"] == ["ats_cv_library/CV_An_ab12cd34"] and q["format"] == ["pdf"]
    assert q["type"] == ["authenticated"] and "signature" in q and "expires_at" in q
    with pytest.raises(ValueError):
        storage_service.private_download_url(PUBLIC)


def test_word_files_keep_their_extension(monkeypatch):
    """Found with the real Cloudinary on 07/12: a DOCX uploaded with resource_type "auto" is stored
    as "raw" without an extension, so the link served a nameless octet-stream."""
    from app.services import storage_service

    seen = {}

    def fake_upload(content, **options):
        seen.update(options)
        return {"secure_url": f"https://res.cloudinary.com/demo/raw/authenticated/v1/ats_cv_library/{options['public_id']}"}

    monkeypatch.setattr(storage_service.cloudinary.uploader, "upload", fake_upload)

    url = run(storage_service.upload_file_to_cloudinary(b"PK\x03\x04", "CV Binh.docx", private=True))

    assert seen["resource_type"] == "raw" and seen["public_id"].endswith(".docx")
    assert storage_service.parse_cloudinary_url(url)["format"] == "docx"


def test_link_to_a_raw_file_without_extension_gets_its_type_from_the_content(client, monkeypatch):
    import io
    import zipfile
    from app.core.file_links import make_file_link
    from app.services import storage_service

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("word/document.xml", "<w:document/>")

    async def fake_fetch(url, max_bytes=0):
        return buf.getvalue()

    monkeypatch.setattr(storage_service, "fetch_private_file", fake_fetch)
    old = "https://res.cloudinary.com/demo/raw/authenticated/v1/ats_cv_library/CV_Binh_ef56ab78"

    r = client.get(f"/api/v1/files/view?token={_token(make_file_link(old))}")

    assert r.headers["content-type"].startswith("application/vnd.openxmlformats-officedocument.wordprocessingml")
    assert "CV_Binh_ef56ab78.docx" in r.headers["content-disposition"]


def test_links_tell_the_viewer_the_file_type():
    """The web app shows PDFs in the browser and Word files through a document viewer; the link
    carries the type because the display name may have no extension."""
    from app.core.file_links import make_file_link

    assert make_file_link(PRIVATE).endswith("&ext=pdf")
    assert make_file_link(PRIVATE_DOCX).endswith("&ext=docx")
