"""P3 group 3: talent discovery ("Săn ứng viên") and "Ứng viên săn được" (section 3.4).

Before:
- POST /cv/talent-pool/discover crashed (ApplicantProfileRepository called cls._get_db, which does
  not exist) and charged 5 credits in a dependency before anything was checked (like COR-12);
- it only found profiles with primary_cv_document_id, a field the app never writes;
- "Hồ sơ đã lưu" stored CV ids in applicant_user_id; any string was accepted;
- there was no way to invite a found candidate.
"""
from datetime import datetime, timedelta, timezone

import pytest
from bson import ObjectId

from tests.conftest import run


@pytest.fixture
def hunt(client, db, make_user, monkeypatch):
    from app.middleware import subscription
    from app.routers import cv_router
    from app.services import nlp_engine
    from app.services.ai_scoring_service import AIScoringService

    calls = {"charged": [], "refunded": [], "emails": []}
    plan = {"can_use_reverse_matching": True}

    async def features(company_id):
        return dict(plan)

    async def charge(current_user, action_type, cost):
        calls["charged"].append((action_type, cost))
        return [{"grant_id": "g", "amount": cost}]

    async def refund(current_user, parts, action_type, amount=None):
        calls["refunded"].append(action_type)

    def score(cv, jd, text):
        skills = [s["name"] for s in cv.get("extracted_skills") or []]
        return {"total_score": 10.0 * len(skills), "match_tier": "B", "badges": [], "matched_skills": skills}, []

    monkeypatch.setattr(subscription, "get_company_plan_features", features)
    monkeypatch.setattr(cv_router, "charge_company_credits", charge)
    monkeypatch.setattr(cv_router, "refund_company_credits", refund)
    monkeypatch.setitem(nlp_engine.GLOBAL_SYSTEM_SETTINGS, "action_costs", {"REVERSE_MATCHING": 5})
    monkeypatch.setattr(AIScoringService, "prepare_and_score_cv", staticmethod(score))
    import app.services.email_service as email_service
    monkeypatch.setattr(email_service, "send_job_invitation_email",
                        lambda background_tasks, **kw: calls["emails"].append(kw))

    company = str(ObjectId())
    run(db.companies.insert_one({"_id": ObjectId(company), "name": "Acme", "deleted_at": None}))
    owner_id, owner_h = make_user("hr_owner", company_id=company)
    member_id, member_h = make_user("hr_member", company_id=company)

    def job(assigned=(), status="open"):
        jid = ObjectId()
        run(db.jobs.insert_one({"_id": jid, "company_id": company, "status": status, "title": "Backend",
                                "assigned_hr_ids": list(assigned), "jd_search_text": "python",
                                "required_skills": [{"name": "Python"}, {"name": "Docker"}, {"name": "Go"}],
                                "deleted_at": None}))
        return str(jid)

    def seeker(skills, searchable=True, primary_field=False, email=None):
        uid, h = make_user("applicant", email=email, phone="0900000000")
        cv = ObjectId()
        run(db.cvs.insert_one({"_id": cv, "owner_user_id": uid, "is_primary": True, "raw_text": "x",
                               "extracted_skills": [{"name": s} for s in skills],
                               "candidate_info": {"email": "private@example.com", "phone": "0911"},
                               "created_at": datetime.now(timezone.utc), "deleted_at": None}))
        profile = {"user_id": uid, "is_searchable": searchable, "headline": "Dev", "deleted_at": None}
        if primary_field:
            profile["primary_cv_document_id"] = str(cv)
        run(db.applicant_profiles.insert_one(profile))
        return uid, h

    def discover(job_id, headers=owner_h, refresh=False):
        return client.post("/api/v1/cv/talent-pool/discover", json={"job_id": job_id, "refresh": refresh}, headers=headers)

    return {"calls": calls, "plan": plan, "company": company, "owner_h": owner_h, "member_id": member_id,
            "member_h": member_h, "job": job, "seeker": seeker, "discover": discover}


def test_discovery_finds_searchable_applicants_and_hides_contact(hunt):
    h = hunt
    strong, _ = h["seeker"](["Python", "Docker"])
    weak, _ = h["seeker"](["Python"], primary_field=True)
    h["seeker"](["Python", "Docker", "Go"], searchable=False)

    r = h["discover"](h["job"]())

    assert r.status_code == 200, r.text
    body = r.json()
    assert [x["applicant_user_id"] for x in body["results"]] == [strong, weak]
    assert body["results"][0]["missing_skills"] == ["Go"]
    assert "private@example.com" not in r.text and "0911" not in r.text and "0900000000" not in r.text
    assert h["calls"]["charged"] == [("REVERSE_MATCHING", 5)] and body["charged"] == 5


def test_reopening_uses_the_cache_without_charge(hunt, client, db):
    h = hunt
    h["seeker"](["Python"])
    job = h["job"]()

    h["discover"](job)
    again = h["discover"](job)
    last = client.get(f"/api/v1/cv/talent-pool/discover/{job}", headers=h["owner_h"])

    assert again.json()["cached"] is True and again.json()["charged"] == 0
    assert last.json()["cached"] is True and len(last.json()["results"]) == 1
    assert len(h["calls"]["charged"]) == 1

    h["discover"](job, refresh=True)
    assert len(h["calls"]["charged"]) == 2

    run(db.jobs.update_one({"_id": ObjectId(job)}, {"$set": {"updated_at": datetime.now(timezone.utc)}}))  # JD edited
    assert client.get(f"/api/v1/cv/talent-pool/discover/{job}", headers=h["owner_h"]).json()["cached"] is False


def test_expired_cache_is_not_used(hunt, db):
    h = hunt
    job = h["job"]()
    h["discover"](job)
    old = datetime.now(timezone.utc) - timedelta(hours=7)
    run(db.jobs.update_one({"_id": ObjectId(job)}, {"$set": {"talent_discovery.generated_at": old}}))

    assert h["discover"](job).json()["charged"] == 5


def test_bad_job_or_access_is_not_charged(hunt, make_user):
    h = hunt
    _, other_h = make_user("hr_owner", company_id=str(ObjectId()))
    job = h["job"]()

    assert h["discover"](str(ObjectId())).status_code == 404
    assert h["discover"](job, headers=other_h).status_code == 404
    assert h["discover"](job, headers=h["member_h"]).status_code == 403  # not assigned
    assert h["calls"]["charged"] == []


def test_member_runs_discovery_on_an_assigned_job(hunt):
    h = hunt
    assert h["discover"](h["job"](assigned=[h["member_id"]]), headers=h["member_h"]).status_code == 200


def test_plan_without_discovery_is_refused(hunt):
    h = hunt
    h["plan"]["can_use_reverse_matching"] = False

    assert h["discover"](h["job"]()).status_code == 403
    assert h["calls"]["charged"] == []


def test_failed_scan_is_refunded(hunt, monkeypatch):
    from app.services import talent_discovery_service

    async def boom(job):
        raise RuntimeError("scan failed")

    monkeypatch.setattr(talent_discovery_service, "scan", boom)
    with pytest.raises(RuntimeError):
        hunt["discover"](hunt["job"]())
    assert hunt["calls"]["refunded"] == ["REVERSE_MATCHING"]


# ---------- Ứng viên săn được ----------

def test_only_real_searchable_applicants_can_be_saved(hunt, client, db):
    h = hunt
    found, _ = h["seeker"](["Python"])
    hidden, _ = h["seeker"](["Python"], searchable=False)
    cv_id = str(ObjectId())

    def save(uid):
        return client.post("/api/v1/cv/talent-pool/bookmark", json={"applicant_user_id": uid}, headers=h["owner_h"])

    assert save(found).status_code == 200
    assert save(found).status_code == 400
    for bad in (hidden, cv_id, "not-an-id"):
        assert save(bad).status_code == 404, bad


def test_saved_list_hides_contact_until_the_candidate_applies(hunt, client, db):
    h = hunt
    uid, _ = h["seeker"](["Python"])
    client.post("/api/v1/cv/talent-pool/bookmark", json={"applicant_user_id": uid}, headers=h["owner_h"])
    run(db.talent_pools.insert_one({"company_id": h["company"], "applicant_user_id": str(ObjectId()), "deleted_at": None}))

    before = client.get("/api/v1/cv/talent-pool/bookmarked", headers=h["owner_h"]).json()
    run(db.applications.insert_one({"job_id": h["job"](), "company_id": h["company"], "applicant_user_id": uid,
                                    "source": "applicant_apply", "status": "new", "deleted_at": None}))
    after = client.get("/api/v1/cv/talent-pool/bookmarked", headers=h["owner_h"]).json()

    assert len(before) == 1  # the legacy bookmark (a CV id) is not listed here
    assert before[0]["email"] is None and before[0]["phone"] is None and before[0]["has_applied"] is False
    assert after[0]["email"] and after[0]["phone"] == "0900000000"


def test_invite_notifies_emails_and_saves_once_per_job(hunt, client, db):
    h = hunt
    uid, _ = h["seeker"](["Python"])
    job = h["job"]()

    def invite(job_id=job, headers=h["owner_h"]):
        return client.post("/api/v1/cv/talent-pool/invite", json={"applicant_user_id": uid, "job_id": job_id}, headers=headers)

    assert invite().status_code == 200
    assert invite().status_code == 409
    note = run(db.notifications.find_one({"recipient_user_id": uid}))
    assert note["action_url"] == "/applicant/invitations"  # one page with every invitation and its answer
    assert len(h["calls"]["emails"]) == 1
    saved = run(db.talent_pools.find_one({"applicant_user_id": uid}))
    assert [i["job_id"] for i in saved["invitations"]] == [job]

    flags = h["discover"](job).json()["results"][0]
    assert flags["is_saved"] is True and flags["invited"] is True


def test_invite_refusals(hunt, client, db):
    h = hunt
    uid, _ = h["seeker"](["Python"])
    hidden, _ = h["seeker"](["Python"], searchable=False)
    job, closed, other = h["job"](), h["job"](status="closed"), h["job"](assigned=[])

    def invite(applicant, job_id, headers=h["owner_h"]):
        return client.post("/api/v1/cv/talent-pool/invite", json={"applicant_user_id": applicant, "job_id": job_id},
                           headers=headers)

    assert invite(hidden, job).status_code == 404
    assert invite(uid, closed).status_code == 400
    assert invite(uid, other, headers=h["member_h"]).status_code == 403
    run(db.applications.insert_one({"job_id": job, "company_id": h["company"], "applicant_user_id": uid,
                                    "source": "applicant_apply", "status": "new", "deleted_at": None}))
    assert invite(uid, job).status_code == 409


def test_profile_reports_the_searchable_switch(client, make_user, db):
    uid, h = make_user("applicant")
    run(db.applicant_profiles.insert_one({"user_id": uid, "deleted_at": None}))

    assert client.get("/api/v1/auth/profile", headers=h).json()["is_searchable"] is False
    client.patch("/api/v1/auth/profile", json={"is_searchable": True}, headers=h)
    assert client.get("/api/v1/auth/profile", headers=h).json()["is_searchable"] is True


def test_pro_badge_of_applicant_plan_is_shown(hunt, client, monkeypatch):
    """P3 3.5: has_pro_badge was sold in the Pro/VIP applicant plans and used nowhere."""
    from app.services.domain.subscription_service import SubscriptionService

    h = hunt
    pro, _ = h["seeker"](["Python"])
    plain, _ = h["seeker"](["Python"])

    async def features(owner_type, owner_id):
        return {"has_pro_badge": owner_id == pro}
    monkeypatch.setattr(SubscriptionService, "get_features", classmethod(lambda cls, t, o: features(t, o)))

    body = h["discover"](h["job"]()).json()
    assert {x["applicant_user_id"]: x["has_pro_badge"] for x in body["results"]} == {pro: True, plain: False}

    client.post("/api/v1/cv/talent-pool/bookmark", json={"applicant_user_id": pro}, headers=h["owner_h"])
    saved = client.get("/api/v1/cv/talent-pool/bookmarked", headers=h["owner_h"]).json()
    assert [(x["applicant_user_id"], x["has_pro_badge"]) for x in saved] == [(pro, True)]
