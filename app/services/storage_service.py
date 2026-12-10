import os
import cloudinary
import cloudinary.uploader
import logging
from dotenv import load_dotenv

import io
import re
import socket
import ipaddress
import zipfile
from urllib.parse import urlparse, urljoin, unquote

import httpx
from fastapi.concurrency import run_in_threadpool

load_dotenv()
logger = logging.getLogger(__name__)

cloudinary.config(
    cloud_name=os.getenv("CLOUDINARY_CLOUD_NAME"),
    api_key=os.getenv("CLOUDINARY_API_KEY"),
    api_secret=os.getenv("CLOUDINARY_API_SECRET")
)

# SEC-06 (P3 Group 2): CVs, cover letters and KYC licences are uploaded with the delivery type
# "authenticated": Cloudinary refuses the plain URL. The API hands out short-lived links to
# GET /api/v1/files/view (app/core/file_links.py), which fetches the file with a signed,
# expiring Cloudinary download URL. Logos, avatars, gallery and blog images stay public.
PRIVATE_DELIVERY_TYPE = "authenticated"
PRIVATE_URL_TTL_SECONDS = 120  # the server-side download URL; the user-facing link has its own TTL

_CLOUDINARY_URL = re.compile(
    r"^https?://res\.cloudinary\.com/(?P<cloud>[^/]+)/(?P<resource_type>image|raw|video)/"
    r"(?P<type>upload|authenticated|private)/(?:s--[\w-]+--/)?(?:v\d+/)?(?P<path>[^?#]+)")


_SIGNATURE_PART = re.compile(r"/s--[\w-]+--/")


def parse_cloudinary_url(url: str) -> dict | None:
    """{"resource_type", "type", "public_id", "format"} of a Cloudinary delivery URL, else None.
    Raw files keep their extension in the public_id; images and PDFs do not."""
    m = _CLOUDINARY_URL.match(url or "")
    if not m:
        return None
    path, resource_type = unquote(m.group("path")), m.group("resource_type")
    stem, dot, ext = path.rpartition(".")
    if resource_type == "raw" or not dot:
        public_id, fmt = path, (ext.lower() if dot else "")
    else:
        public_id, fmt = stem, ext.lower()
    return {"resource_type": resource_type, "type": m.group("type"), "public_id": public_id, "format": fmt,
            "cloud": m.group("cloud")}


def is_private_file_url(url) -> bool:
    info = parse_cloudinary_url(url) if isinstance(url, str) else None
    return bool(info and info["type"] == PRIVATE_DELIVERY_TYPE)


def _canonical_private_url(secure_url: str) -> str:
    """The URL stored in the database for a private file: the delivery URL without its
    `s--signature--` part (which would grant permanent access), so it is useless outside the server."""
    return _SIGNATURE_PART.sub("/", secure_url, count=1)


async def upload_file_to_cloudinary(file_bytes: bytes, filename: str, target_folder: str = "ats_cv_library",
                                    private: bool = False) -> str:
    try:
        random_suffix = os.urandom(4).hex()
        safe_filename = filename.split('.')[0][:30]
        options = {"resource_type": "auto", "folder": target_folder, "public_id": f"{safe_filename}_{random_suffix}"}
        ext = filename.rsplit('.', 1)[-1].lower() if '.' in filename else ""
        if ext in ("docx", "doc"):
            # Word files are stored as "raw", whose public_id is the whole file name: keep the
            # extension, otherwise the URL (and the downloaded file) has none.
            options.update(resource_type="raw", public_id=f"{safe_filename}_{random_suffix}.{ext}")
        if private:
            options["type"] = PRIVATE_DELIVERY_TYPE

        # The SDK call is blocking network I/O: run it in a worker thread, not in the event loop.
        result = await run_in_threadpool(cloudinary.uploader.upload, file_bytes, **options)
        return _canonical_private_url(result["secure_url"]) if private else result.get("secure_url")
    except Exception as e:
        logger.error(f"Lỗi khi upload lên Cloudinary: {e}")
        raise Exception("Không thể lưu trữ file vào Cloudinary lúc này")


async def delete_file_from_cloudinary(file_url: str) -> bool:
    try:
        # URL: .../<resource_type>/<upload|authenticated>/[s--sig--/][v123/]<public_id>[.<ext>]
        # destroy() needs the real resource type ("auto" is only valid for upload):
        # a PDF uploaded with "auto" is stored as "image", a DOCX as "raw".
        info = parse_cloudinary_url(file_url)
        if not info:
            return False
        options = {"resource_type": info["resource_type"], "invalidate": True}
        if info["type"] != "upload":
            options["type"] = info["type"]

        result = await run_in_threadpool(cloudinary.uploader.destroy, info["public_id"], **options)
        if (result or {}).get("result") != "ok":
            logger.warning(f"Cloudinary không xoá được file ({info['resource_type']}): {result}")
            return False
        return True
    except Exception as e:
        logger.error(f"Lỗi khi xóa file Cloudinary: {e}")
        return False


def private_download_url(file_url: str) -> str:
    """Signed Cloudinary API URL for a private file, valid PRIVATE_URL_TTL_SECONDS (server use only)."""
    import time
    import cloudinary.utils

    info = parse_cloudinary_url(file_url)
    if not info or info["type"] != PRIVATE_DELIVERY_TYPE:
        raise ValueError("not a private Cloudinary file")
    return cloudinary.utils.private_download_url(
        info["public_id"], None if info["resource_type"] == "raw" else info["format"],
        resource_type=info["resource_type"], type=PRIVATE_DELIVERY_TYPE,
        expires_at=int(time.time()) + PRIVATE_URL_TTL_SECONDS)


async def fetch_private_file(file_url: str, max_bytes: int = 10 * 1024 * 1024) -> bytes:
    """Download a private file through the Cloudinary API (the plain URL is refused)."""
    async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
        resp = await client.get(private_download_url(file_url))
        resp.raise_for_status()
        if len(resp.content) > max_bytes:
            raise ValueError("file too large")
        return resp.content

def is_safe_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https"):
            return False
            
        if parsed.hostname in ("localhost", "127.0.0.1", "169.254.169.254", "metadata.google.internal"):
            return False
            
        ip = socket.gethostbyname(parsed.hostname)
        ip_obj = ipaddress.ip_address(ip)
        
        if ip_obj.is_loopback or ip_obj.is_private or ip_obj.is_link_local or ip_obj.is_multicast:
            return False
            
        return True
    except Exception as e:
        logger.warning(f"SSRF Shield Blocked URL ({url}): {e}")
        return False

# ==========================================================
# DOWNLOAD A CV FROM A URL (CV library "add from URL")
# ==========================================================
class DocumentFetchError(Exception):
    """The URL did not lead to a readable PDF/DOCX file; the message is shown to the user."""


_DRIVE_FILE_ID = re.compile(r"^https?://drive\.google\.com/(?:file/d/([\w-]+)|(?:open|uc)\?(?:.*&)?id=([\w-]+))")
_MAX_REDIRECTS = 5


def to_direct_download_url(url: str) -> str:
    """A Google Drive share link ('.../file/d/<id>/view') points to an HTML viewer page;
    rewrite it to the direct download endpoint. Any other URL is returned unchanged."""
    m = _DRIVE_FILE_ID.match(url.strip())
    if m:
        return f"https://drive.google.com/uc?export=download&id={m.group(1) or m.group(2)}"
    return url.strip()


def sniff_document_type(content: bytes) -> str | None:
    """Detect the type from the bytes, not from the URL or the Content-Type header."""
    if b"%PDF-" in content[:1024]:
        return ".pdf"
    if content[:4] == b"PK\x03\x04":
        try:
            with zipfile.ZipFile(io.BytesIO(content)) as zf:
                if "word/document.xml" in zf.namelist():
                    return ".docx"
        except zipfile.BadZipFile:
            return None
    return None


def sniff_general_upload_type(content: bytes) -> str | None:
    """SEC-07: file types POST /upload accepts (images, KYC licence, JD file), detected from
    the bytes. SVG/HTML and anything else are refused: Cloudinary would serve them from its
    domain as active content."""
    if content[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if content[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if content[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    if content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return ".webp"
    if content[:5] == b"%PDF-":
        return ".pdf"
    if content[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        return ".doc"
    return sniff_document_type(content) if content[:4] == b"PK\x03\x04" else None


def _filename_from_url(url: str, ext: str) -> str:
    last = unquote(urlparse(url).path.rstrip("/").rsplit("/", 1)[-1])
    stem = last.rsplit(".", 1)[0] if "." in last else last
    stem = re.sub(r"[^\w\- ]", "_", stem).strip()[:50] or "url_cv"
    return f"{stem}{ext}"


async def fetch_document_from_url(url: str, max_bytes: int) -> tuple[bytes, str]:
    """Download a PDF/DOCX from a public URL. Returns (content, filename).
    Every redirect hop is re-checked with is_safe_url (SSRF), the body is capped at
    max_bytes while streaming, and the type is detected from the content."""
    current = to_direct_download_url(url)
    try:
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=False) as client:
            for _ in range(_MAX_REDIRECTS + 1):
                if not is_safe_url(current):
                    raise DocumentFetchError("URL không hợp lệ hoặc không an toàn.")
                async with client.stream("GET", current, headers={"User-Agent": "Verisem-CV-Fetcher/1.0"}) as resp:
                    if resp.is_redirect and resp.headers.get("location"):
                        current = urljoin(current, resp.headers["location"])
                        continue
                    if resp.status_code != 200:
                        raise DocumentFetchError(f"Không tải được file từ URL (HTTP {resp.status_code}).")
                    buf = bytearray()
                    async for chunk in resp.aiter_bytes():
                        buf.extend(chunk)
                        if len(buf) > max_bytes:
                            raise DocumentFetchError("Dung lượng file vượt quá 5MB.")
                    content = bytes(buf)
                    break
            else:
                raise DocumentFetchError("URL chuyển hướng quá nhiều lần.")
    except httpx.HTTPError as e:
        logger.warning(f"Tải CV từ URL thất bại ({url}): {e}")
        raise DocumentFetchError("Không kết nối được tới URL. Vui lòng kiểm tra lại đường dẫn.")

    ext = sniff_document_type(content)
    if not ext:
        raise DocumentFetchError(
            "URL không trỏ tới file PDF/DOCX. Hãy dùng link tải trực tiếp "
            "(Google Drive: chia sẻ 'Bất kỳ ai có đường liên kết') hoặc tải file lên."
        )
    return content, _filename_from_url(url, ext)
