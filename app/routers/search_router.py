from fastapi import APIRouter, Depends, Query, Request, Response

from app.core.security import CurrentUser, get_current_user
from app.middleware.rate_limit import limiter, user_key
from app.services.quick_search import quick_search

router = APIRouter(prefix="/api/v1/search", tags=["Search"])


@router.get("/quick")
@limiter.limit("60/minute", key_func=user_key)
async def quick(request: Request, response: Response,
                q: str = Query(..., min_length=2, max_length=80),
                current_user: CurrentUser = Depends(get_current_user)):
    """The search box of the header: at most 5 results of each kind the user may see."""
    return {"status": "success", "groups": await quick_search(current_user, q.strip())}
