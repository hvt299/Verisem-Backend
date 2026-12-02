"""Valid industry codes = the industry weight profiles (system_settings.industry_weights),
without "default". A code outside this set has no weights and no skill dictionary: the
scoring engine would silently fall back to the "default" profile, so the API rejects it."""
from typing import Iterable, Optional

from fastapi import HTTPException

from app.services import nlp_engine


def valid_industry_codes() -> set:
    weights = nlp_engine.GLOBAL_SYSTEM_SETTINGS.get("industry_weights") or nlp_engine.DEFAULT_SYSTEM_SETTINGS["industry_weights"]
    return set(weights) - {"default"}


def unknown_industry_codes(codes: Iterable[Optional[str]]) -> list:
    valid = valid_industry_codes()
    return [c for c in codes if c not in valid]


def ensure_valid_industries(codes: Iterable[Optional[str]], field: str = "industry") -> None:
    unknown = unknown_industry_codes(codes)
    if unknown:
        raise HTTPException(
            status_code=422,
            detail=f"Mã ngành không hợp lệ ở trường '{field}': {', '.join(map(str, unknown))}. "
                   f"Chỉ chấp nhận các ngành có cấu hình trọng số AI.",
        )


def check_company_industries(v):
    """Pydantic validator body for a company's `industries` list (max 3, known codes)."""
    if v is None:
        return v
    if len(v) > 3:
        raise ValueError("Chỉ được chọn tối đa 3 ngành nghề cho một công ty.")
    unknown = unknown_industry_codes(v)
    if unknown:
        raise ValueError(f"Mã ngành không hợp lệ: {', '.join(map(str, unknown))}. Chỉ chấp nhận các ngành có cấu hình trọng số AI.")
    return v


def check_industry(v):
    """Pydantic validator body for a single optional industry code."""
    if v is not None and unknown_industry_codes([v]):
        raise ValueError(f"Mã ngành không hợp lệ: {v}. Chỉ chấp nhận các ngành có cấu hình trọng số AI.")
    return v
