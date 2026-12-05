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

load_dotenv()
logger = logging.getLogger(__name__)

cloudinary.config(
    cloud_name=os.getenv("CLOUDINARY_CLOUD_NAME"),
    api_key=os.getenv("CLOUDINARY_API_KEY"),
    api_secret=os.getenv("CLOUDINARY_API_SECRET")
)

async def upload_file_to_cloudinary(file_bytes: bytes, filename: str, target_folder: str = "ats_cv_library") -> str:
    try:
        random_suffix = os.urandom(4).hex()
        safe_filename = filename.split('.')[0][:30]
        
        result = cloudinary.uploader.upload(
            file_bytes,
            resource_type="auto", 
            folder=target_folder,
            public_id=f"{safe_filename}_{random_suffix}"
        )
        return result.get("secure_url")
    except Exception as e:
        logger.error(f"Lỗi khi upload lên Cloudinary: {e}")
        raise Exception("Không thể lưu trữ file vào Cloudinary lúc này")
    
async def delete_file_from_cloudinary(file_url: str) -> bool:
    try:
        if "cloudinary.com" not in file_url:
            return False
            
        # URL: .../<resource_type>/upload/[v123/]<public_id>[.<ext>]
        # destroy() needs the real resource type ("auto" is only valid for upload):
        # a PDF uploaded with "auto" is stored as "image", a DOCX as "raw".
        path = urlparse(file_url).path
        prefix, upload_part = path.split('/upload/', 1)
        resource_type = prefix.rstrip('/').rsplit('/', 1)[-1] or "image"
        path_parts = upload_part.split('/')

        if path_parts[0].startswith('v') and path_parts[0][1:].isdigit():
            path_parts = path_parts[1:]

        file_path_with_ext = '/'.join(path_parts)
        # Raw files keep their extension in the public_id.
        public_id = file_path_with_ext if resource_type == "raw" else file_path_with_ext.rsplit('.', 1)[0]

        result = cloudinary.uploader.destroy(public_id, resource_type=resource_type, invalidate=True)
        if (result or {}).get("result") != "ok":
            logger.warning(f"Cloudinary không xoá được file ({resource_type}): {result}")
            return False
        return True
    except Exception as e:
        logger.error(f"Lỗi khi xóa file Cloudinary: {e}")
        return False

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
