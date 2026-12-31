"""Company reviews by verified candidates (P3, decided 06/12).

Who may review: an applicant whose own application to one of the company's jobs reached the
interview round or got a result, i.e. its status is interview / offered / hired / rejected, or
its history went through interview / offered / hired (e.g. withdrawn after the interview). This
is checked on the data, so nobody can review a company they never dealt with.

What is reviewed: the recruitment experience, 1-5 stars and an optional comment. One review per
applicant and company, editable. Reviews are shown anonymously with a "verified candidate" label;
the author id never leaves the server. The company's Owner may reply publicly but cannot delete a
review; a review that breaks the rules is reported and an Admin hides it.

companies.avg_rating / review_count are recomputed from the visible reviews after every change.
"""
from datetime import datetime, timezone
from typing import Optional

from bson import ObjectId
from fastapi import HTTPException

from app.database.config import Collections, get_db
from app.repositories.application_repository import ApplicationRepository
from app.repositories.company_repository import CompanyRepository
from app.repositories.user_interactions_repository import CompanyReviewRepository
from app.schemas.common_schema import ApplicationStatus as S

ELIGIBLE_STATUSES = {S.INTERVIEW.value, S.OFFERED.value, S.HIRED.value, S.REJECTED.value}
INTERVIEW_REACHED = {S.INTERVIEW.value, S.OFFERED.value, S.HIRED.value}


def _qualifies(application: dict) -> bool:
    if application.get("status") in ELIGIBLE_STATUSES:
        return True
    return any(h.get("to_status") in INTERVIEW_REACHED for h in application.get("status_history") or [])


async def is_eligible(user_id: str, company_id: str) -> bool:
    applications = await ApplicationRepository.find_many(
        {"applicant_user_id": user_id, "company_id": company_id},
        projection={"status": 1, "status_history.to_status": 1}, limit=0)
    return any(_qualifies(a) for a in applications)


async def get_company(company_id: str) -> dict:
    company = await CompanyRepository.get_by_id(company_id) if ObjectId.is_valid(company_id or "") else None
    if not company:
        raise HTTPException(status_code=404, detail="Không tìm thấy công ty")
    return company


async def refresh_company_rating(company_id: str) -> None:
    reviews = await CompanyReviewRepository.find_many({"company_id": company_id}, projection={"rating": 1}, limit=0)
    ratings = [r["rating"] for r in reviews if isinstance(r.get("rating"), (int, float))]
    await CompanyRepository.update(company_id, {
        "avg_rating": round(sum(ratings) / len(ratings), 1) if ratings else 0.0,
        "review_count": len(ratings),
    })


def public_view(review: dict, viewer_id: Optional[str] = None) -> dict:
    """What anyone may see: no author id, no name."""
    reply = review.get("reply") or None
    return {
        "id": review["id"],
        "rating": review.get("rating"),
        "comment": review.get("comment"),
        "created_at": review.get("created_at"),
        "updated_at": review.get("updated_at"),
        "reply": {"content": reply.get("content"), "replied_at": reply.get("replied_at")} if reply else None,
        "is_mine": bool(viewer_id) and review.get("applicant_user_id") == viewer_id,
    }


async def list_reviews(company_id: str, viewer_id: Optional[str] = None, limit: int = 50) -> dict:
    await get_company(company_id)
    reviews = await CompanyReviewRepository.find_many(
        {"company_id": company_id}, sort=[("created_at", -1)], limit=0)
    distribution = {str(i): 0 for i in range(1, 6)}
    for r in reviews:
        if str(r.get("rating")) in distribution:
            distribution[str(r["rating"])] += 1
    count = sum(distribution.values())
    avg = round(sum(int(k) * v for k, v in distribution.items()) / count, 1) if count else 0.0
    return {
        "summary": {"avg_rating": avg, "review_count": count, "distribution": distribution},
        "data": [public_view(r, viewer_id) for r in reviews[:limit]],
    }


async def my_review(user_id: str, company_id: str) -> dict:
    await get_company(company_id)
    review = await CompanyReviewRepository.find_one({"company_id": company_id, "applicant_user_id": user_id})
    return {"eligible": await is_eligible(user_id, company_id),
            "review": public_view(review, user_id) if review else None}


async def upsert_review(user_id: str, company_id: str, rating: int, comment: Optional[str]) -> dict:
    await get_company(company_id)
    if not await is_eligible(user_id, company_id):
        raise HTTPException(status_code=403, detail="Chỉ ứng viên đã tham gia phỏng vấn hoặc đã nhận kết quả "
                                                    "tuyển dụng của công ty mới được đánh giá")
    now = datetime.now(timezone.utc)
    comment = (comment or "").strip() or None
    existing = await CompanyReviewRepository.find_one({"company_id": company_id, "applicant_user_id": user_id})
    if existing:
        await CompanyReviewRepository.update(existing["id"], {"rating": rating, "comment": comment, "updated_at": now})
    else:
        await CompanyReviewRepository.create({
            "company_id": company_id, "applicant_user_id": user_id, "rating": rating, "comment": comment,
            "reply": None, "created_at": now, "updated_at": now, "deleted_at": None,
        })
        # Reviews are anonymous: the notification does not say who wrote it.
        from app.services.notify import job_hr_ids, notify
        await notify(await job_hr_ids({"company_id": company_id}), "Công ty có đánh giá mới",
                     f"Một ứng viên đã đánh giá {rating}/5 sao. Bạn có thể trả lời công khai.", f"/companies/{company_id}",
                     entity={"type": "company", "id": company_id})
    await refresh_company_rating(company_id)
    return await my_review(user_id, company_id)


async def delete_my_review(user_id: str, company_id: str) -> None:
    review = await CompanyReviewRepository.find_one({"company_id": company_id, "applicant_user_id": user_id})
    if not review:
        raise HTTPException(status_code=404, detail="Bạn chưa đánh giá công ty này")
    now = datetime.now(timezone.utc)
    await CompanyReviewRepository.update(review["id"], {"deleted_at": now, "updated_at": now})
    await refresh_company_rating(company_id)


async def reply(review_id: str, company_id: Optional[str], user_id: str, content: Optional[str]) -> dict:
    review = await CompanyReviewRepository.get_by_id(review_id) if ObjectId.is_valid(review_id or "") else None
    if not review or review.get("company_id") != company_id:
        raise HTTPException(status_code=404, detail="Không tìm thấy đánh giá")
    content = (content or "").strip()
    value = {"content": content, "replied_by": user_id, "replied_at": datetime.now(timezone.utc)} if content else None
    await CompanyReviewRepository.update(review_id, {"reply": value})
    return public_view({**review, "reply": value})


async def hide(review_id: str, reason: str, admin_id: str) -> dict:
    review = await CompanyReviewRepository.get_by_id(review_id) if ObjectId.is_valid(review_id or "") else None
    if not review:
        raise HTTPException(status_code=404, detail="Không tìm thấy đánh giá")
    now = datetime.now(timezone.utc)
    await CompanyReviewRepository.update(review_id, {
        "deleted_at": now, "updated_at": now, "hidden_by_admin_id": admin_id, "hidden_reason": reason})
    await refresh_company_rating(review["company_id"])
    return review


async def remove_reviews_of(user_id: str) -> None:
    """Account deletion: the user's reviews disappear and the ratings are recomputed."""
    reviews = await CompanyReviewRepository.find_many({"applicant_user_id": user_id}, projection={"company_id": 1}, limit=0)
    if not reviews:
        return
    now = datetime.now(timezone.utc)
    await get_db()[Collections.COMPANY_REVIEWS].update_many(
        {"applicant_user_id": user_id, "deleted_at": None}, {"$set": {"deleted_at": now, "updated_at": now}})
    for company_id in {r["company_id"] for r in reviews}:
        await refresh_company_rating(company_id)
