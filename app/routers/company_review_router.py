"""Company reviews by verified candidates (P3, decided 06/12). Rules: app/services/company_review_service.py."""
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response

from app.services.audit_service import log_action
from app.core.security import CurrentUser, get_current_user, get_current_user_optional, require_admin
from app.middleware.rate_limit import limiter, user_key
from app.schemas.common_schema import AuditAction, UserRole
from app.schemas.user_interaction_schema import CompanyReviewHide, CompanyReviewReply, CompanyReviewUpsert
from app.services import company_review_service as reviews

router = APIRouter(prefix="/api/v1/company-reviews", tags=["Company Reviews"])


def _require_applicant(user: CurrentUser) -> None:
    if user.role != UserRole.APPLICANT:
        raise HTTPException(status_code=403, detail="Chỉ ứng viên mới được đánh giá công ty")


@router.get("/company/{company_id}")
async def list_company_reviews(company_id: str, current_user: Optional[CurrentUser] = Depends(get_current_user_optional)):
    return {"status": "success", **await reviews.list_reviews(company_id, current_user.id if current_user else None)}


@router.get("/company/{company_id}/me")
async def get_my_review(company_id: str, current_user: CurrentUser = Depends(get_current_user)):
    if current_user.role != UserRole.APPLICANT:
        return {"status": "success", "eligible": False, "review": None}
    return {"status": "success", **await reviews.my_review(current_user.id, company_id)}


@router.put("/company/{company_id}/me")
@limiter.limit("20/hour", key_func=user_key)
async def upsert_my_review(request: Request, response: Response, company_id: str, payload: CompanyReviewUpsert,
                           current_user: CurrentUser = Depends(get_current_user)):
    _require_applicant(current_user)
    data = await reviews.upsert_review(current_user.id, company_id, payload.rating, payload.comment)
    return {"status": "success", "message": "Đã lưu đánh giá của bạn", **data}


@router.delete("/company/{company_id}/me")
async def delete_my_review(company_id: str, current_user: CurrentUser = Depends(get_current_user)):
    _require_applicant(current_user)
    await reviews.delete_my_review(current_user.id, company_id)
    return {"status": "success", "message": "Đã xóa đánh giá"}


@router.put("/{review_id}/reply")
async def reply_to_review(review_id: str, payload: CompanyReviewReply, current_user: CurrentUser = Depends(get_current_user)):
    """Only the Owner speaks for the company. The reply is public; the review itself cannot be removed."""
    if current_user.role != UserRole.HR_OWNER or not current_user.company_id:
        raise HTTPException(status_code=403, detail="Chỉ chủ sở hữu công ty được trả lời đánh giá")
    data = await reviews.reply(review_id, current_user.company_id, current_user.id, payload.content)
    return {"status": "success", "message": "Đã lưu phản hồi", "data": data}


@router.patch("/{review_id}/hide")
async def hide_review(review_id: str, payload: CompanyReviewHide, current_admin: CurrentUser = Depends(require_admin)):
    await reviews.hide(review_id, payload.reason, current_admin.id)
    await log_action(actor_id=current_admin.id, actor_role=current_admin.role, action=AuditAction.REVIEW_HIDDEN,
                     target_type="company_review", target_id=review_id, note=f"Admin ẩn đánh giá. Lý do: {payload.reason}")
    return {"status": "success", "message": "Đã ẩn đánh giá"}
