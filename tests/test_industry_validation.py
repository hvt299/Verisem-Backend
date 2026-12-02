"""Industry codes sent to the API must have a weight profile (system_settings.industry_weights);
otherwise the engine silently falls back to the "default" profile (this is how the finance
benchmark job ended up scored with "accounting_auditing"). Unknown codes -> 422.
"""
from bson import ObjectId

from tests.conftest import run

JOB = {"title": "Data Analyst", "required_skills": [{"name": "SQL"}],
       "description": "<p>d</p>", "requirements": "<p>r</p>"}


def _company(db, industries):
    cid = ObjectId()
    run(db.companies.insert_one({"_id": cid, "name": "C", "status": "verified", "industries": industries,
                                 "owner_user_id": None, "deleted_at": None}))
    return str(cid)


def test_valid_codes_are_the_weight_profiles():
    from app.services.industry_codes import valid_industry_codes
    codes = valid_industry_codes()
    assert "default" not in codes
    assert {"it", "finance", "accounting", "customer_service", "other"} <= codes
    assert "accounting_auditing" not in codes
    assert len(codes) == 25


def test_create_job_rejects_unknown_industry(client, db, make_user):
    cid = _company(db, ["finance"])
    _, headers = make_user("hr_owner", company_id=cid)
    r = client.post("/api/v1/jobs/", json={**JOB, "company_id": cid, "industry": "accounting_auditing"}, headers=headers)
    assert r.status_code == 422, r.text
    assert "accounting_auditing" in r.text
    assert run(db.jobs.count_documents({})) == 0


def test_create_job_rejects_company_fallback_without_profile(client, db, make_user):
    cid = _company(db, ["accounting_auditing"])
    _, headers = make_user("hr_owner", company_id=cid)
    r = client.post("/api/v1/jobs/", json={**JOB, "company_id": cid}, headers=headers)  # industry defaults to "other" -> company's
    assert r.status_code == 422, r.text


def test_update_job_rejects_unknown_industry(client, db, make_user):
    cid = _company(db, ["finance"])
    _, headers = make_user("hr_owner", company_id=cid)
    jid = ObjectId()
    run(db.jobs.insert_one({"_id": jid, "company_id": cid, "industry": "finance", "title": "x", "deleted_at": None}))
    r = client.put(f"/api/v1/jobs/{jid}", json={**JOB, "company_id": cid, "industry": "real_estate"}, headers=headers)
    assert r.status_code == 422, r.text
    assert run(db.jobs.find_one({"_id": jid}))["industry"] == "finance"


def test_company_settings_reject_unknown_industries(client, db, make_user):
    cid = _company(db, ["finance"])
    uid, headers = make_user("hr_owner", company_id=cid)
    run(db.companies.update_one({"_id": ObjectId(cid)}, {"$set": {"owner_user_id": uid}}))
    r = client.patch("/api/v1/companies/settings", json={"industries": ["finance", "banking"]}, headers=headers)
    assert r.status_code == 422, r.text
    assert run(db.companies.find_one({"_id": ObjectId(cid)}))["industries"] == ["finance"]
    ok = client.patch("/api/v1/companies/settings", json={"industries": ["finance", "accounting"]}, headers=headers)
    assert ok.status_code == 200, ok.text


def test_skill_schemas_reject_unknown_industry():
    import pytest
    from pydantic import ValidationError
    from app.schemas.skill_schema import SkillCreate, SkillUpdate
    with pytest.raises(ValidationError):
        SkillCreate(canonical_name="CRM", industry="customerservice")
    with pytest.raises(ValidationError):
        SkillUpdate(industry="customerservice")
    assert SkillCreate(canonical_name="CRM", industry="customer_service").industry == "customer_service"
    assert SkillUpdate(canonical_name="CRM").industry is None


REGISTER = {"email": "owner@example.com", "password": "Str0ng!Passw0rd", "full_name": "Owner Account",
            "role": "hr_owner", "company_name": "Acme", "tax_code": "0101234567"}


def test_register_hr_owner_keeps_company_industries(client, db):
    """The FE sends `industries` (list); the backend used to read only `industry` and dropped them."""
    r = client.post("/api/v1/auth/register", json={**REGISTER, "industries": ["it", "finance"]})
    assert r.status_code in (200, 201), r.text
    company = run(db.companies.find_one({"name": "Acme"}))
    assert company["industries"] == ["it", "finance"]


def test_register_hr_owner_rejects_unknown_industry(client, db):
    r = client.post("/api/v1/auth/register", json={**REGISTER, "industries": ["accounting_auditing"]})
    assert r.status_code == 422, r.text
    assert run(db.companies.count_documents({})) == 0 and run(db.users.count_documents({})) == 0
