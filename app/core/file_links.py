"""Short-lived links to private files (SEC-06, P3 Group 2).

Private files (CVs, cover letters, KYC licences) are stored on Cloudinary with the delivery type
"authenticated", and the database keeps their unsigned URL, which Cloudinary refuses. Clients
never see that URL: PrivateFileLinkMiddleware rewrites it, in every JSON response, into

    {BACKEND_URL}/api/v1/files/view?token=<JWT, typ "file", FILE_LINK_TTL>

The endpoint (app/routers/file_router.py) checks the token and streams the file. A response only
contains a stored URL if the route that built it already checked that the caller may see the
record (application, CV library, company settings, admin pages), so the link inherits that check;
it expires after FILE_LINK_TTL and is not tied to the session, so the Google Docs viewer used by
the web app can open it.

When a client sends a link back (e.g. the company settings form re-submits license_file_url),
resolve_file_link() turns it into the stored URL again, so a link is never saved in the database.
"""
import json
import os
from datetime import timedelta
from urllib.parse import parse_qs, urlparse

import jwt

from app.core.security import TOKEN_FILE as FILE_PURPOSE, decode_token, encode_token
from app.services.storage_service import is_private_file_url, parse_cloudinary_url

FILE_LINK_TTL = timedelta(minutes=60)
VIEW_PATH = "/api/v1/files/view"
_MARKER = b"/authenticated/"
_VIEW_MARKER = VIEW_PATH.encode()


def _base_url() -> str:
    return (os.getenv("BACKEND_URL") or "").rstrip("/")


def make_file_link(stored_url: str) -> str:
    token = encode_token(FILE_PURPOSE, {"u": stored_url}, FILE_LINK_TTL)
    # ext: a hint for the web app's viewer (PDF in the browser, Word through a document viewer);
    # the endpoint ignores it and takes everything from the token.
    fmt = (parse_cloudinary_url(stored_url) or {}).get("format")
    return f"{_base_url()}{VIEW_PATH}?token={token}" + (f"&ext={fmt}" if fmt else "")


def stored_url_from_token(token: str, verify_exp: bool = True) -> str:
    """Raises jwt.PyJWTError when the token is forged, expired (if verify_exp) or of another type."""
    payload = decode_token(token, FILE_PURPOSE, verify_exp=verify_exp)
    url = payload.get("u")
    if not is_private_file_url(url):
        raise jwt.InvalidTokenError("not a private file")
    return url


def resolve_file_link(value):
    """A link handed out by this API -> the stored URL; any other value is returned unchanged.
    The signature is checked (a forged link cannot point the record at another file), the expiry
    is not (a form left open for two hours still saves the file it shows)."""
    if not isinstance(value, str) or VIEW_PATH not in value:
        return value
    token = (parse_qs(urlparse(value).query).get("token") or [""])[0]
    try:
        return stored_url_from_token(token, verify_exp=False)
    except jwt.PyJWTError:
        return value


def resolve_file_links(obj):
    if isinstance(obj, dict):
        return {k: resolve_file_links(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [resolve_file_links(v) for v in obj]
    return resolve_file_link(obj)


def rewrite_private_urls(obj):
    if isinstance(obj, dict):
        return {k: rewrite_private_urls(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [rewrite_private_urls(v) for v in obj]
    if isinstance(obj, str) and is_private_file_url(obj):
        return make_file_link(obj)
    return obj


class PrivateFileLinkMiddleware:
    """Pure ASGI middleware. Responses: JSON that contains a private file URL is rewritten with
    links. Requests: JSON that contains a link is rewritten with the stored URL, so routes never
    see (or save) a link. Everything else passes through unchanged."""

    def __init__(self, app):
        self.app = app

    @staticmethod
    async def _resolved_receive(scope, receive):
        headers = dict((k.lower(), v) for k, v in scope.get("headers", []))
        if not headers.get(b"content-type", b"").startswith(b"application/json"):
            return receive
        chunks, more = [], True
        while more:
            message = await receive()
            if message["type"] != "http.request":
                return receive  # client went away; let the app see it
            chunks.append(message.get("body", b""))
            more = message.get("more_body", False)
        body = b"".join(chunks)
        if _VIEW_MARKER in body:
            try:
                body = json.dumps(resolve_file_links(json.loads(body)), ensure_ascii=False).encode("utf-8")
                scope["headers"] = [(k, v) for k, v in scope["headers"] if k.lower() != b"content-length"] + \
                    [(b"content-length", str(len(body)).encode())]
            except ValueError:
                pass
        sent = False

        async def replay():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()
        return replay

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        if scope.get("method") in ("POST", "PUT", "PATCH"):
            receive = await self._resolved_receive(scope, receive)

        start = None
        chunks = []
        passthrough = False

        async def send_wrapper(message):
            nonlocal start, passthrough
            if passthrough:
                return await send(message)
            if message["type"] == "http.response.start":
                headers = dict((k.lower(), v) for k, v in message.get("headers", []))
                if not headers.get(b"content-type", b"").startswith(b"application/json"):
                    passthrough = True
                    return await send(message)
                start = message
                return None
            if message["type"] == "http.response.body":
                chunks.append(message.get("body", b""))
                if message.get("more_body"):
                    return None
                body = b"".join(chunks)
                if _MARKER in body:
                    try:
                        body = json.dumps(rewrite_private_urls(json.loads(body)), ensure_ascii=False,
                                          separators=(",", ":")).encode("utf-8")
                    except ValueError:
                        pass
                headers = [(k, v) for k, v in start.get("headers", []) if k.lower() != b"content-length"]
                headers.append((b"content-length", str(len(body)).encode()))
                await send({**start, "headers": headers})
                return await send({"type": "http.response.body", "body": body})
            return await send(message)

        await self.app(scope, receive, send_wrapper)
