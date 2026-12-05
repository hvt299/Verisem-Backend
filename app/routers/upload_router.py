from fastapi import APIRouter, Depends, UploadFile, File, HTTPException
from app.core.security import get_current_user
from app.services.storage_service import upload_file_to_cloudinary
from app.middleware.rate_limit import limiter, user_key
from fastapi import Request, Response

router = APIRouter(prefix="/api/v1/upload", tags=["Upload"])

MAX_FILE_SIZE = 5 * 1024 * 1024

@router.post("")
@limiter.limit("20/minute;300/day", key_func=user_key)
async def upload_general_file(
    request: Request,
    response: Response,
    file: UploadFile = File(..., description="File tải lên (PDF, JPG, PNG)"),
    current_user = Depends(get_current_user)
):
    content = await file.read()
    
    if len(content) > MAX_FILE_SIZE:
        raise HTTPException(status_code=400, detail="Dung lượng file vượt quá giới hạn 5MB")
    
    try:
        safe_filename = f"usr_{current_user.id}_{file.filename}"
        file_url = await upload_file_to_cloudinary(content, safe_filename)
        
        return {"url": file_url, "message": "Tải file lên thành công"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

# BUG-29: POST /upload/kyc-document was removed. It moved a verified company back to pending
# without saving the file URL, and the web app never called it. KYC goes through POST /upload
# and then PATCH /companies/settings {license_file_url}, which saves the URL and asks for review.
