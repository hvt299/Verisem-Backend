"""Count a page view once per viewer per VIEW_TTL (P3 3.5).

Before, every request to a public job or company page added a view: refreshes, React StrictMode
double effects in development, and the job page also loading its company (so every job view was
a company view too). HR users viewing their own company's pages were counted as well.

The viewer is the signed-in user, else the client IP (rate_limit.client_ip, which trusts the
web app's proxy header only with the shared secret). The memory is per process and bounded:
on a restart a viewer may be counted once more, which is acceptable for a view counter.
"""
import time
from collections import OrderedDict

from fastapi import Request

from app.middleware.rate_limit import _token_payload, client_ip

VIEW_TTL = 6 * 3600
MAX_KEYS = 50_000
_seen: "OrderedDict[str, float]" = OrderedDict()


def viewer(request: Request) -> tuple:
    payload = _token_payload(request)
    who = f"user:{payload['sub']}" if payload.get("sub") else f"ip:{client_ip(request)}"
    return who, payload.get("company_id")


def should_count(request: Request, kind: str, entity_id: str, owner_company_id: str = None) -> bool:
    who, company_id = viewer(request)
    if owner_company_id and company_id == owner_company_id:
        return False  # the company's own HR
    key = f"{kind}:{entity_id}:{who}"
    now = time.monotonic()
    seen_at = _seen.get(key)
    if seen_at is not None and now - seen_at < VIEW_TTL:
        return False
    _seen[key] = now
    _seen.move_to_end(key)
    while len(_seen) > MAX_KEYS:
        _seen.popitem(last=False)
    return True


def reset() -> None:
    _seen.clear()
