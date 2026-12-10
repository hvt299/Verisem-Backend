"""P3 group 3: departments at the minimum level (decided 05/12): an organisational label only.

Before, the backend CRUD existed but could not be used: POST required company_id in the body,
GET returned raw documents (`_id`) against a response model that needs `id` (500), and nothing
else (jobs, the member list) carried a department. Access still follows job assignment.
"""
import pytest
from bson import ObjectId

from tests.conftest import run

JOB = {"title": "Backend", "required_skills": [{"name": "Python"}], "description": "<p>d</p>",
       "requirements": "<p>r</p>", "industry": "it"}


@pytest.fixture
def org(client, db, make_user, monkeypatch):
    from app.routers import job_router

    async def features(company_id):
        return {"max_active_jobs": 10, "max_job_edits": 10, "max_rescores_per_job": 0}

    async def embedding(text):
        return [0.0] * 8

    monkeypatch.setattr(job_router, "get_company_plan_features", features)
    monkeypatch.setattr(job_router, "get_embedding", embedding)

    cid = ObjectId()
    run(db.companies.insert_one({"_id": cid, "name": "Acme", "status": "verified", "industries": ["it"], "deleted_at": None}))
    company = str(cid)
    owner_id, owner_h = make_user("hr_owner", company_id=company)
    member_id, member_h = make_user("hr_member", company_id=company)

    def create(name, headers=owner_h):
        return client.post("/api/v1/companies/departments", json={"name": name}, headers=headers)

    return {"company": company, "owner_h": owner_h, "member_id": member_id, "member_h": member_h, "create": create}


def test_owner_creates_and_lists_departments(org, client):
    r = org["create"]("Phòng Backend")
    assert r.status_code == 200, r.text  # was 422: company_id was required in the body

    listed = client.get("/api/v1/companies/departments", headers=org["member_h"])
    assert listed.status_code == 200, listed.text  # was 500: raw _id against the response model
    assert [(d["name"], d["member_count"], d["job_count"]) for d in listed.json()] == [("Phòng Backend", 0, 0)]


def test_only_the_owner_manages_departments_and_names_are_unique(org, client):
    assert org["create"]("Sales", headers=org["member_h"]).status_code == 403
    assert org["create"]("Sales").status_code == 200
    assert org["create"](" sales ").status_code == 409
    assert org["create"]("   ").status_code == 422


def test_assign_a_member_and_delete_the_department(org, client, db):
    dept = org["create"]("QA").json()["id"]

    r = client.patch(f"/api/v1/companies/members/{org['member_id']}/department", json={"department_id": dept},
                     headers=org["owner_h"])
    assert r.status_code == 200, r.text
    assert client.get("/api/v1/companies/departments", headers=org["owner_h"]).json()[0]["member_count"] == 1

    assert client.delete(f"/api/v1/companies/departments/{dept}", headers=org["owner_h"]).status_code == 200
    assert run(db.users.find_one({"_id": ObjectId(org["member_id"])}))["department_id"] is None
    assert client.get("/api/v1/companies/departments", headers=org["owner_h"]).json() == []


def test_department_of_another_company_is_refused(org, client, make_user):
    _, other_h = make_user("hr_owner", company_id=str(ObjectId()))
    foreign = client.post("/api/v1/companies/departments", json={"name": "X"}, headers=other_h).json()["id"]

    r = client.patch(f"/api/v1/companies/members/{org['member_id']}/department", json={"department_id": foreign},
                     headers=org["owner_h"])
    assert r.status_code == 404
    assert client.delete(f"/api/v1/companies/departments/{foreign}", headers=org["owner_h"]).status_code == 404

    r = client.post("/api/v1/jobs/", json={**JOB, "company_id": org["company"], "department_id": foreign},
                    headers=org["owner_h"])
    assert r.status_code == 400


def test_job_carries_its_department_for_hr_only(org, client, db):
    dept = org["create"]("Platform").json()["id"]

    r = client.post("/api/v1/jobs/", json={**JOB, "company_id": org["company"], "department_id": dept},
                    headers=org["owner_h"])
    assert r.status_code == 200, r.text
    job_id = r.json()["job_id"]

    assert client.get(f"/api/v1/jobs/{job_id}", headers=org["owner_h"]).json()["department_id"] == dept
    assert "department_id" not in client.get(f"/api/v1/jobs/public/{job_id}").json()
    public = client.get("/api/v1/jobs/public/list").json()["items"]
    assert public and "department_id" not in public[0]
    assert client.get("/api/v1/companies/departments", headers=org["owner_h"]).json()[0]["job_count"] == 1

    client.delete(f"/api/v1/companies/departments/{dept}", headers=org["owner_h"])
    assert run(db.jobs.find_one({"_id": ObjectId(job_id)}))["department_id"] is None
