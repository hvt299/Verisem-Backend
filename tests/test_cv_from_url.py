"""P3: a CV added to the library by URL (/apply/library/url) was stored with no text,
skills or vector, so it scored close to 0 against every job. The URL is now downloaded
(SSRF-checked on every redirect, 5 MB cap, type sniffed from the bytes) and analysed
like an uploaded file."""
import io

import docx
import fitz
import httpx
import pytest

from tests.conftest import run

MB = 1024 * 1024


def _pdf_bytes(text="Nguyen Van A - Python Developer"):
    d = fitz.open()
    d.new_page().insert_text((72, 72), text, fontsize=11)
    data = d.tobytes()
    d.close()
    return data


def _docx_bytes():
    d = docx.Document()
    d.add_paragraph("Python Developer")
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()


# ---------- helpers ----------

@pytest.mark.parametrize("url", [
    "https://drive.google.com/file/d/1AbC_x-9/view?usp=sharing",
    "https://drive.google.com/open?id=1AbC_x-9",
    "https://drive.google.com/uc?export=download&id=1AbC_x-9",
])
def test_google_drive_share_links_become_direct_downloads(url):
    from app.services.storage_service import to_direct_download_url

    assert to_direct_download_url(url) == "https://drive.google.com/uc?export=download&id=1AbC_x-9"


def test_other_urls_are_left_alone():
    from app.services.storage_service import to_direct_download_url

    assert to_direct_download_url("https://example.com/cv.pdf") == "https://example.com/cv.pdf"


def test_type_is_detected_from_the_content():
    from app.services.storage_service import sniff_document_type

    assert sniff_document_type(_pdf_bytes()) == ".pdf"
    assert sniff_document_type(_docx_bytes()) == ".docx"
    assert sniff_document_type(b"<!doctype html><html>Google Drive</html>") is None
    assert sniff_document_type(b"PK\x03\x04 not really a zip") is None


# ---------- fetcher (fake network) ----------

@pytest.fixture
def fake_web(monkeypatch):
    """Serve `routes` (url -> httpx.Response) instead of the network; 'internal.test' plays a private host."""
    from app.services import storage_service

    routes = {}

    def handler(request):
        return routes.get(str(request.url), httpx.Response(404))

    real_client = httpx.AsyncClient
    monkeypatch.setattr(storage_service.httpx, "AsyncClient",
                        lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw))
    monkeypatch.setattr(storage_service, "is_safe_url", lambda url: "internal.test" not in url)
    return routes


def test_pdf_is_downloaded_with_a_clean_filename(fake_web):
    from app.services.storage_service import fetch_document_from_url

    fake_web["https://cdn.example/files/My%20CV.pdf"] = httpx.Response(200, content=_pdf_bytes())

    content, name = run(fetch_document_from_url("https://cdn.example/files/My%20CV.pdf", 5 * MB))

    assert content.startswith(b"%PDF") and name == "My CV.pdf"


def test_extension_comes_from_the_content_not_the_url(fake_web):
    from app.services.storage_service import fetch_document_from_url

    fake_web["https://cdn.example/download?id=7"] = httpx.Response(200, content=_docx_bytes())

    _, name = run(fetch_document_from_url("https://cdn.example/download?id=7", 5 * MB))

    assert name == "download.docx"


def test_redirects_are_followed(fake_web):
    from app.services.storage_service import fetch_document_from_url

    fake_web["https://short.example/cv"] = httpx.Response(302, headers={"location": "https://cdn.example/cv.pdf"})
    fake_web["https://cdn.example/cv.pdf"] = httpx.Response(200, content=_pdf_bytes())

    content, _ = run(fetch_document_from_url("https://short.example/cv", 5 * MB))

    assert content.startswith(b"%PDF")


def test_a_redirect_to_a_private_host_is_blocked(fake_web):
    from app.services.storage_service import DocumentFetchError, fetch_document_from_url

    fake_web["https://short.example/cv"] = httpx.Response(302, headers={"location": "http://internal.test/admin"})

    with pytest.raises(DocumentFetchError, match="không an toàn"):
        run(fetch_document_from_url("https://short.example/cv", 5 * MB))


def test_files_over_the_limit_are_refused(fake_web):
    from app.services.storage_service import DocumentFetchError, fetch_document_from_url

    fake_web["https://cdn.example/big.pdf"] = httpx.Response(200, content=b"%PDF-" + b"0" * (2 * MB))

    with pytest.raises(DocumentFetchError, match="5MB"):
        run(fetch_document_from_url("https://cdn.example/big.pdf", 1 * MB))


@pytest.mark.parametrize("response", [
    httpx.Response(200, content=b"<html>Sign in to Google Drive</html>"),
    httpx.Response(403),
])
def test_html_pages_and_errors_are_refused(fake_web, response):
    from app.services.storage_service import DocumentFetchError, fetch_document_from_url

    fake_web["https://notion.example/my-cv"] = response

    with pytest.raises(DocumentFetchError):
        run(fetch_document_from_url("https://notion.example/my-cv", 5 * MB))


# ---------- endpoint ----------

def _patch_endpoint(monkeypatch, fetch):
    from app.routers import applicant_router
    from app.services import ai_scoring_service

    async def features(_uid):
        return {"max_cv_uploads": 3}

    async def fake_analyze(text):
        return {"candidate_name": "Nguyen Van A", "skills": ["Python"], "years_of_experience": 2}

    async def fake_embed(_text):
        return [[0.1] * 4]

    monkeypatch.setattr(applicant_router, "get_applicant_plan_features", features)
    monkeypatch.setattr(applicant_router, "is_safe_url", lambda url: True)
    monkeypatch.setattr(applicant_router, "fetch_document_from_url", fetch)
    monkeypatch.setattr(ai_scoring_service, "analyze_cv_text", fake_analyze)
    monkeypatch.setattr(ai_scoring_service, "get_cv_embeddings", fake_embed)


def test_cv_added_by_url_is_analysed_like_an_upload(client, db, make_user, monkeypatch):
    uid, headers = make_user("applicant")

    async def fetch(url, max_bytes):
        return _pdf_bytes(), "cv.pdf"

    _patch_endpoint(monkeypatch, fetch)

    r = client.post("/api/v1/apply/library/url", headers=headers,
                    json={"url": "https://cdn.example/cv.pdf", "display_name": "CV từ link"})

    assert r.status_code == 200, r.text
    cv = run(db.cvs.find_one({"owner_user_id": uid}))
    assert "Python Developer" in cv["raw_text"]
    assert cv["extracted_skills"] == ["Python"]
    assert cv["cv_vector_ref"] == [[0.1] * 4]
    assert cv["candidate_info"]["full_name"] == "Nguyen Van A"
    assert cv["candidate_info"]["years_of_experience"] == 2
    assert cv["candidate_info"]["fraud_analysis"]["detected"] is False
    assert cv["file_url"] == "https://cdn.example/cv.pdf" and cv["is_primary"] is True


def test_an_unreadable_url_is_rejected_and_nothing_is_stored(client, db, make_user, monkeypatch):
    from app.services.storage_service import DocumentFetchError

    uid, headers = make_user("applicant")

    async def fetch(url, max_bytes):
        raise DocumentFetchError("URL không trỏ tới file PDF/DOCX.")

    _patch_endpoint(monkeypatch, fetch)

    r = client.post("/api/v1/apply/library/url", headers=headers,
                    json={"url": "https://notion.example/my-cv", "display_name": "CV"})

    assert r.status_code == 400 and "PDF/DOCX" in r.json()["detail"]
    assert run(db.cvs.count_documents({"owner_user_id": uid})) == 0
