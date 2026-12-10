"""SEC-11: unexpected errors are logged in full and answered with a generic message, so
exception text (DB/driver errors, file paths, third-party responses) never reaches the client."""
import logging

from fastapi import Request
from fastapi.responses import JSONResponse

logger = logging.getLogger("verisem.errors")

INTERNAL_ERROR_DETAIL = "Lỗi máy chủ nội bộ. Vui lòng thử lại sau."


async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    logger.exception("Unhandled error on %s %s", request.method, request.url.path, exc_info=exc)
    return JSONResponse(status_code=500, content={"detail": INTERNAL_ERROR_DETAIL})
