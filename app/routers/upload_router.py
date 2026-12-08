import logging

from fastapi import APIRouter, Depends, UploadFile, File, HTTPException
from app.core.security import get_current_user
from app.services.storage_service import upload_file_to_cloudinary, sniff_general_upload_type
from app.middleware.rate_limit import limiter, user_key
from fastapi import Request, Response

router = APIRouter(prefix="/api/v1/upload", tags=["Upload"])
logger = logging.getLogger(__name__)

MAX_FILE_SIZE = 5 * 1024 * 1024

@router.post("")
@limiter.limit("20/minute;300/day", key_func=user_key)
async def upload_general_file(
    request: Request,
    response: Response,
    file: UploadFile = File(..., description="Ảnh (JPG, PNG, WEBP, GIF), PDF, DOC hoặc DOCX"),
    private: bool = False,
    current_user = Depends(get_current_user)
):
    """private=true (SEC-06) for documents with personal or business data, such as the KYC
    licence: the file is stored as an authenticated asset and only opened through short-lived
    links. Logos, avatars and gallery images stay public."""
    # SEC-07: reject early on the declared size, then read at most MAX_FILE_SIZE + 1 bytes
    # so an oversized body is never loaded into memory in full.
    if file.size is not None and file.size > MAX_FILE_SIZE:
        raise HTTPException(status_code=400, detail="Dung lượng file vượt quá giới hạn 5MB")
    content = await file.read(MAX_FILE_SIZE + 1)
    if len(content) > MAX_FILE_SIZE:
        raise HTTPException(status_code=400, detail="Dung lượng file vượt quá giới hạn 5MB")

    # The type comes from the bytes, not from the file name or the Content-Type header.
    ext = sniff_general_upload_type(content)
    if not ext:
        raise HTTPException(status_code=400, detail="Chỉ nhận ảnh (JPG, PNG, WEBP, GIF), PDF, DOC hoặc DOCX.")

    try:
        stem = (file.filename or "file").rsplit(".", 1)[0]
        file_url = await upload_file_to_cloudinary(content, f"usr_{current_user.id}_{stem}{ext}", private=private)
    except Exception:
        # SEC-11: log the cause, do not send it to the client.
        logger.exception("Upload to Cloudinary failed")
        raise HTTPException(status_code=502, detail="Không thể lưu file lúc này. Vui lòng thử lại sau.")
    return {"url": file_url, "message": "Tải file lên thành công"}

# BUG-29: POST /upload/kyc-document was removed. It moved a verified company back to pending
# without saving the file URL, and the web app never called it. KYC goes through POST /upload
# and then PATCH /companies/settings {license_file_url}, which saves the URL and asks for review.
