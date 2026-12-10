"""GET /api/v1/files/view?token=... : open a private file (SEC-06, P3 Group 2).

The token is issued by app/core/file_links.py inside the API responses that may show the file;
it names the stored file and expires after FILE_LINK_TTL. No session is needed, so the link
also works in the Google Docs viewer and in a new browser tab.
"""
import logging
import mimetypes
from urllib.parse import quote

import jwt
from fastapi import APIRouter, HTTPException, Request, Response

from app.core.file_links import stored_url_from_token
from app.middleware.rate_limit import limiter
from app.services import storage_service

router = APIRouter(prefix="/api/v1/files", tags=["Files"])
logger = logging.getLogger(__name__)

_TYPES = {
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "doc": "application/msword",
}


def _sniff(content: bytes) -> str:
    kind = storage_service.sniff_general_upload_type(content)
    return kind.lstrip(".") if kind else ""


@router.get("/view")
@limiter.limit("120/minute")
async def view_private_file(request: Request, token: str):
    try:
        stored_url = stored_url_from_token(token)
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=410, detail="Liên kết xem file đã hết hạn. Vui lòng tải lại trang.")
    except jwt.PyJWTError:
        raise HTTPException(status_code=404, detail="Không tìm thấy file.")

    info = storage_service.parse_cloudinary_url(stored_url)
    try:
        content = await storage_service.fetch_private_file(stored_url)
    except Exception:
        logger.exception("Could not fetch private file %s", info and info["public_id"])
        raise HTTPException(status_code=502, detail="Không tải được file lúc này. Vui lòng thử lại sau.")

    name = info["public_id"].rsplit("/", 1)[-1]
    fmt = info["format"] or _sniff(content)  # raw files uploaded without an extension
    if fmt and not name.lower().endswith("." + fmt):
        name = f"{name}.{fmt}"
    media_type = _TYPES.get(fmt) or mimetypes.guess_type(name)[0] or "application/octet-stream"
    return Response(content=content, media_type=media_type, headers={
        "Content-Disposition": f"inline; filename*=UTF-8''{quote(name)}",
        "Cache-Control": "private, max-age=300",
        "X-Content-Type-Options": "nosniff",
    })
