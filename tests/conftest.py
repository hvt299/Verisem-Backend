"""Shared test fixtures.

Isolation: every environment variable listed in .env.example is pre-set (empty or a
test value) BEFORE the app is imported, so load_dotenv() never picks up the real
.env. MongoDB is an in-memory mongomock database, Redis is absent, the app's
lifespan (which connects to Atlas) is never started, and rate limiting is off.
"""
import asyncio
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for _line in (ROOT / ".env.example").read_text(encoding="utf-8").splitlines():
    _key = _line.split("=", 1)[0].strip()
    if _key and not _key.startswith("#"):
        os.environ[_key] = ""
os.environ.update({
    "ENVIRONMENT": "test",
    "JWT_SECRET": "test-only-secret-0123456789abcdef0123456789abcdef",
    "JWT_EXPIRATION_MINUTES": "60",
    "MONGO_URL": "mongodb://127.0.0.1:1/verisem_test",  # unreachable on purpose
    "MONGO_DB_NAME": "verisem_test",
    "DISABLE_TURNSTILE": "true",
})
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# app/core/env.py loads .env.local with override=True, which would replace the empty
# test values above with real secrets (e.g. GEMINI_API_KEY -> real LLM calls from tests).
# Turn every load_dotenv into a no-op before any app module imports it.
import dotenv  # noqa: E402

dotenv.load_dotenv = lambda *args, **kwargs: False


def all_routes(app_or_router):
    """Every route of the app. FastAPI >= 0.162 keeps each included router behind an
    _IncludedRouter wrapper, so app.routes alone does not list the endpoints."""
    out = []
    for r in app_or_router.routes:
        inner = getattr(r, "original_router", None)
        out.extend(all_routes(inner) if inner is not None else [r])
    return out


def run(coro):
    """Run a coroutine from a synchronous test (mongomock is loop-agnostic)."""
    return asyncio.run(coro)


@pytest.fixture(scope="session", autouse=True)
def _to_list_like_motor():
    """mongomock_motor ignores the length given to to_list(); Motor returns at most that many rows,
    and none for 0. The difference hid a talent pool that was empty of HR uploads on the real database."""
    import mongomock_motor

    def like_motor(original):
        async def to_list(self, length=None):
            if length is not None and length < 0:
                raise ValueError("length must be non-negative")
            return (await original(self))[:length]
        return to_list

    patch = pytest.MonkeyPatch()
    for name in ("AsyncCursor", "AsyncCommandCursor", "AsyncLatentCommandCursor"):
        cls = getattr(mongomock_motor, name)
        patch.setattr(cls, "to_list", like_motor(cls.to_list))
    yield
    patch.undo()


@pytest.fixture
def db():
    from mongomock_motor import AsyncMongoMockClient
    from app.database.config import db_instance

    old_db, old_redis = db_instance.db, db_instance.redis
    # tz_aware like the real client (app/database/config.py): dates come back as UTC-aware datetimes
    db_instance.db = AsyncMongoMockClient(tz_aware=True)["verisem_test"]
    db_instance.redis = None
    yield db_instance.db
    db_instance.db, db_instance.redis = old_db, old_redis


@pytest.fixture
def client(db):
    from fastapi.testclient import TestClient
    from app.main import app
    from app.middleware.rate_limit import limiter

    limiter.enabled = False
    yield TestClient(app)  # not used as a context manager: the lifespan (Atlas connect) never runs
    limiter.enabled = True


@pytest.fixture
def make_user(db):
    """Insert a user and return (user_id, auth headers)."""
    from bson import ObjectId
    from app.core.security import build_token_payload, create_access_token

    def _make(role="applicant", company_id=None, email=None, **extra):
        oid = ObjectId()
        doc = {"_id": oid, "email": email or f"{role}-{oid}@example.com", "full_name": f"Test {role}",
               "role": role, "company_id": company_id, "is_active": True, "is_verified": True,
               "deleted_at": None, **extra}
        run(db.users.insert_one(doc))
        token = create_access_token(build_token_payload({**doc, "id": str(oid)}))
        return str(oid), {"Authorization": f"Bearer {token}"}

    return _make
