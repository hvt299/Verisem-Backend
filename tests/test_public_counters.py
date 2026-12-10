"""P3 3.5 (06/12, user report): view, save and applicant counts of jobs and companies were wrong
or seed values, and the member dashboard charts mislabeled their data.

- num_applications was never updated when someone applied; save_count / follower_count held seed
  values. Detail pages now count applications and saves from their collections.
- every request added a view (refresh, the job page loading its company, the company's own HR).
- member charts: "processing velocity" counted new applications, "time to first action" used
  updated_at - applied_at (negative on real data), statuses were raw codes.
"""
from datetime import datetime, timedelta, timezone

import pytest
from bson import ObjectId

from tests.conftest import run


@pytest.fixture(autouse=True)
def _fresh_views():
    try:
        from app.services import view_counter
    except ImportError:  # running against the code before the fix
        yield
        return
    view_counter.reset()
    yield
    view_counter.reset()


@pytest.fixture
def site(db, make_user):
    company = ObjectId()
    run(db.companies.insert_one({"_id": company, "name": "Acme", "status": "verified", "deleted_at": None,
                                 "view_count": 189, "follower_count": 35, "avg_rating": 4.2, "review_count": 5,
                                 "tax_code": "0100000000", "created_at": datetime.now(timezone.utc)}))
    job = ObjectId()
    run(db.jobs.insert_one({"_id": job, "title": "Backend", "company_id": str(company), "status": "open",
                            "deleted_at": None, "description": "d", "requirements": "r", "required_skills": [],
                            "created_at": datetime.now(timezone.utc),
                            "view_count": 381, "save_count": 45, "num_applications": 10}))
    for _ in range(2):
        run(db.applications.insert_one({"job_id": str(job), "company_id": str(company), "deleted_at": None}))
    run(db.saved_jobs.insert_one({"job_id": str(job), "applicant_user_id": "a"}))
    return {"company": str(company), "job": str(job)}


def test_job_detail_counts_applications_and_saves(site, client, make_user):
    body = client.get(f"/api/v1/jobs/public/{site['job']}").json()
    assert (body["num_applications"], body["save_count"]) == (2, 1)  # was 10 and 45 (seed)

    _, owner_h = make_user("hr_owner", company_id=site["company"])
    hr = client.get(f"/api/v1/jobs/{site['job']}", headers=owner_h).json()
    assert (hr["num_applications"], hr["save_count"]) == (2, 1)


def test_job_view_counted_once_per_viewer_and_not_for_own_hr(site, client, db, make_user):
    def views():
        return run(db.jobs.find_one({"_id": ObjectId(site["job"])}))["view_count"]

    client.get(f"/api/v1/jobs/public/{site['job']}")
    client.get(f"/api/v1/jobs/public/{site['job']}")  # refresh
    assert views() == 382

    _, applicant_h = make_user("applicant")
    client.get(f"/api/v1/jobs/public/{site['job']}", headers=applicant_h)
    assert views() == 383

    _, own_hr = make_user("hr_member", company_id=site["company"])
    client.get(f"/api/v1/jobs/public/{site['job']}", headers=own_hr)
    assert views() == 383


def test_company_view_not_counted_from_the_job_page(site, client, db):
    def views():
        return run(db.companies.find_one({"_id": ObjectId(site["company"])}))["view_count"]

    client.get(f"/api/v1/companies/public/{site['company']}", params={"track": "false"})
    assert views() == 189
    client.get(f"/api/v1/companies/public/{site['company']}")
    client.get(f"/api/v1/companies/public/{site['company']}")
    assert views() == 190


def test_recount_script(site, db):
    from scripts.recount_public_counters import recount

    dry = run(recount(db))
    assert dry["jobs_changed"] == 1 and dry["companies_changed"] == 1
    assert run(db.jobs.find_one({"_id": ObjectId(site["job"])}))["save_count"] == 45  # dry run

    run(recount(db, apply=True))
    job = run(db.jobs.find_one({"_id": ObjectId(site["job"])}))
    comp = run(db.companies.find_one({"_id": ObjectId(site["company"])}))
    assert (job["num_applications"], job["save_count"], job["view_count"]) == (2, 1, 381)
    assert (comp["follower_count"], comp["avg_rating"], comp["review_count"], comp["view_count"]) == (0, 0.0, 0, 189)

    run(recount(db, apply=True, reset_views=True))
    assert run(db.jobs.find_one({"_id": ObjectId(site["job"])}))["view_count"] == 0


def test_member_charts_use_real_actions(db, make_user, monkeypatch):
    from app.services.analytics_service import AnalyticsService
    from app.repositories.job_repository import JobRepository

    member_id, _ = make_user("hr_member", company_id="c")
    job = str(ObjectId())

    async def pipelines(query):
        return [{"job_id": job, "title": "Backend", "new_cvs": 0, "total_cvs": 2}]
    monkeypatch.setattr(JobRepository, "get_active_pipelines", pipelines)

    now = datetime.now(timezone.utc)
    applied = now - timedelta(days=3)
    run(db.applications.insert_one({  # applied 3 days ago, reviewed by the member 1 day later
        "job_id": job, "status": "reviewing", "deleted_at": None, "applied_at": applied, "updated_at": applied - timedelta(days=30),
        "status_history": [{"from_status": "new", "to_status": "reviewing", "changed_by_user_id": member_id,
                            "changed_at": applied + timedelta(days=1)}]}))
    run(db.applications.insert_one({"job_id": job, "status": "new", "deleted_at": None, "applied_at": now}))

    charts = run(AnalyticsService.get_member_workspace_metrics(member_id))["charts"]

    assert sum(d["count"] for d in charts["daily_assigned_cvs"]) == 1  # one action, not two applications
    assert [round(x["days"]) for x in charts["time_in_stage"]] == [1]  # not negative
    assert {x["name"] for x in charts["status_distribution"]} == {"Đang xem xét", "Mới nộp"}
