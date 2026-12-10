"""P3 3.5: "Gợi ý cho bạn - dựa trên kỹ năng và hồ sơ của bạn" showed the newest jobs of the
platform (GET /apply/jobs, first four). GET /apply/jobs/recommended ranks the open jobs by the
skills of the applicant's CVs."""
from datetime import datetime, timedelta, timezone

from bson import ObjectId

from tests.conftest import run


def _job(db, company, title, required, preferred=(), province="hn", days_ago=0, **extra):
    oid = ObjectId()
    run(db.jobs.insert_one({"_id": oid, "title": title, "company_id": company, "status": "open", "deleted_at": None,
                            "required_skills": [{"name": s} for s in required],
                            "preferred_skills": [{"name": s} for s in preferred],
                            "location": {"province_id": province}, "deadline": None,
                            "created_at": datetime.now(timezone.utc) - timedelta(days=days_ago), **extra}))
    return str(oid)


def test_recommendations_follow_the_cv_skills(client, db, make_user):
    uid, headers = make_user("applicant")
    company, unverified = ObjectId(), ObjectId()
    run(db.companies.insert_one({"_id": company, "name": "Acme", "status": "verified", "deleted_at": None}))
    run(db.companies.insert_one({"_id": unverified, "name": "Shady", "status": "pending", "deleted_at": None}))
    run(db.cvs.insert_one({"owner_user_id": uid, "deleted_at": None,
                           "extracted_skills": [{"name": "Python"}, {"name": "Docker"}, "SQL"]}))
    run(db.applicant_profiles.insert_one({"user_id": uid, "deleted_at": None,
                                          "current_location": {"province_id": "hn"}, "expected_salary_min": 20_000_000}))
    c = str(company)

    best = _job(db, c, "Backend", ["Python", "Docker"], days_ago=3)
    pref_only = _job(db, c, "Data", ["Spark"], preferred=["SQL"], province="hcm", days_ago=2)
    _job(db, c, "Designer", ["Figma"])  # no skill in common
    _job(db, c, "Python cheap", ["Python"], salary={"max_salary": 10_000_000})  # below expected salary
    _job(db, str(unverified), "Python shady", ["Python"])  # company not verified
    _job(db, c, "Python closed", ["Python"], status="closed")
    _job(db, c, "Python expired", ["Python"], deadline=datetime.now(timezone.utc) - timedelta(days=1))
    applied = _job(db, c, "Python applied", ["Python"])
    run(db.applications.insert_one({"job_id": applied, "applicant_user_id": uid, "deleted_at": None}))
    newest = _job(db, c, "Newest Go", ["Go"], days_ago=0)  # what the old list showed first

    r = client.get("/api/v1/apply/jobs/recommended", headers=headers)

    assert r.status_code == 200, r.text
    assert [j["id"] for j in r.json()] == [best, pref_only]
    assert r.json()[0]["matched_skills"] == ["Python", "Docker"]
    assert newest not in [j["id"] for j in r.json()]


def test_no_cv_no_recommendations(client, make_user):
    _, headers = make_user("applicant")
    assert client.get("/api/v1/apply/jobs/recommended", headers=headers).json() == []
