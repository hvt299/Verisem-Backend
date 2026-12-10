"""P3-1c, SEC-14: behind Render's proxy the rate limiter must see each user's own IP.

Before the fix the Dockerfile trusted X-Forwarded-For only from 127.0.0.1. Render's proxy
connects from a private address, so uvicorn ignored the header and every user had the
proxy's IP: per-IP limits (login 20/min, register 5/h...) were shared by everybody.
The test runs uvicorn's own proxy-headers middleware with the value from the Dockerfile.
"""
import asyncio
import re
from pathlib import Path

from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

DOCKERFILE = Path(__file__).resolve().parents[1] / "Dockerfile"


def _trusted() -> str:
    m = re.search(r'^ENV FORWARDED_ALLOW_IPS="([^"]+)"', DOCKERFILE.read_text(encoding="utf-8"), re.M)
    assert m, "Dockerfile must set FORWARDED_ALLOW_IPS"
    return m.group(1)


def _client_seen(peer: str, xff: str | None) -> str:
    seen = {}

    async def app(scope, receive, send):
        seen["client"] = scope["client"][0]

    headers = [(b"x-forwarded-for", xff.encode())] if xff else []
    scope = {"type": "http", "client": (peer, 1234), "headers": headers, "scheme": "http"}
    asyncio.run(ProxyHeadersMiddleware(app, trusted_hosts=_trusted())(scope, None, None))
    return seen["client"]


def test_real_client_ip_is_used_behind_the_render_proxy():
    assert _client_seen("10.214.3.7", "203.0.113.5") == "203.0.113.5"


def test_a_forged_left_most_entry_is_ignored():
    # The client sent "X-Forwarded-For: 1.2.3.4"; Render appended the real address.
    assert _client_seen("10.214.3.7", "1.2.3.4, 203.0.113.5") == "203.0.113.5"


def test_header_from_an_untrusted_peer_is_ignored():
    assert _client_seen("198.51.100.20", "1.2.3.4") == "198.51.100.20"
