"""P3, issue raised 05/12: the home page "Được tin dùng bởi các doanh nghiệp" strip.

GET /companies/public/list already returned verified companies only, but each item carried
internal fields (KYC licence URL, owner id, credits, plan) and the list was cached for 120 s,
so a company moved back to pending stayed on the home page. The internal fields are now left
out, and every company write drops the cached lists.
"""
from bson import ObjectId

from tests.conftest import run


def _company(db, status, **extra):
    cid = ObjectId()
    run(db.companies.insert_one({"_id": cid, "name": f"Co {status}", "status": status, "logo_url": "https://x/l.png",
                                 "deleted_at": None, **extra}))
    return cid


def test_public_list_has_verified_companies_without_internal_fields(client, db):
    _company(db, "verified", license_file_url="https://x/license.pdf", owner_user_id="u1", credits_remaining=50,
             current_plan_id="p1", kyc_documents=["https://x/kyc.pdf"], rejection_reason="-", tax_code="0101")
    _company(db, "pending_verification")
    _company(db, "rejected")

    data = client.get("/api/v1/companies/public/list").json()
    items = data["data"] if isinstance(data, dict) else data

    assert [c["name"] for c in items] == ["Co verified"]
    hidden = {"license_file_url", "owner_user_id", "credits_remaining", "current_plan_id", "kyc_documents", "rejection_reason"}
    assert hidden.isdisjoint(items[0])
    assert items[0]["logo_url"] == "https://x/l.png"


class FakeRedis:
    def __init__(self, keys):
        self.store = dict.fromkeys(keys, "x")

    async def scan_iter(self, match):
        prefix = match.rstrip("*")
        for k in list(self.store):
            if k.startswith(prefix):
                yield k

    async def delete(self, *keys):
        for k in keys:
            self.store.pop(k, None)


def test_company_writes_drop_the_cached_public_lists(db, monkeypatch):
    from app.database.config import db_instance
    from app.repositories.company_repository import CompanyRepository

    cid = _company(db, "verified")
    keys = ["cache:companies:public:list_v2", "cache:companies:public:list_v2:p1_s12_q", "cache:jobs:public:list"]

    for write in (lambda: CompanyRepository.update(str(cid), {"status": "pending_verification"}),
                  lambda: CompanyRepository.update_many({"_id": cid}, {"name": "New"}),
                  lambda: CompanyRepository.delete(str(cid))):
        redis = FakeRedis(keys)
        monkeypatch.setattr(db_instance, "redis", redis)
        run(write())
        assert list(redis.store) == ["cache:jobs:public:list"]
