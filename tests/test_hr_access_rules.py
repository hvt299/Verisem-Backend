"""P3 group 1b: HR data scope and per-job access.

- COR-08: an HR Member placed in a department saw nothing, because get_scope_filter added
  department_id and no job/CV/application has that field.
- PATCH /cv/applications/{id}/view wrote to the DB before checking ensure_job_manager.
- DELETE /cv/applications/{id} did not check ensure_job_manager, and its `except Exception`
  turned the 404 into a 500.
- PUT /jobs/{id}/assign accepted any user id, even one from another company.
"""
from bson import ObjectId

from tests.conftest import run


def _company_with_job(db, make_user, member_assigned=False, department_id=None):
    company_id = str(ObjectId())
    owner_id, owner_h = make_user("hr_owner", company_id=company_id)
    member_id, member_h = make_user("hr_member", company_id=company_id, department_id=department_id)
    job_id, app_id = ObjectId(), ObjectId()
    run(db.jobs.insert_one({"_id": job_id, "company_id": company_id, "title": "Backend", "status": "open",
                            "assigned_hr_ids": [member_id] if member_assigned else [], "deleted_at": None}))
    run(db.applications.insert_one({"_id": app_id, "job_id": str(job_id), "company_id": company_id, "status": "new",
                                    "is_viewed": False, "deleted_at": None, "ai_score": {"total_score": 50},
                                    "cv_snapshot": {"candidate_info": {}}}))
    return {"company_id": company_id, "owner_id": owner_id, "owner_h": owner_h, "member_id": member_id,
            "member_h": member_h, "job_id": str(job_id), "app_id": str(app_id)}


# ---------- COR-08 ----------

def test_member_scope_is_the_company_even_with_a_department():
    from app.core.security import CurrentUser, get_scope_filter

    user = CurrentUser(id="u1", email="m@example.com", role="hr_member", company_id="c1", department_id="d1")
    assert run(get_scope_filter(user)) == {"company_id": "c1"}


def test_member_in_a_department_sees_the_company_applications(client, db, make_user):
    c = _company_with_job(db, make_user, member_assigned=True, department_id=str(ObjectId()))

    r = client.get(f"/api/v1/jobs/{c['job_id']}/ranking", headers=c["member_h"])

    assert r.status_code == 200, r.text  # was 404: the job has no department_id
    assert r.json()["total_candidates"] == 1


# ---------- mark as viewed ----------

def test_unassigned_member_cannot_mark_viewed_and_nothing_is_written(client, db, make_user):
    c = _company_with_job(db, make_user, member_assigned=False)

    r = client.patch(f"/api/v1/cv/applications/{c['app_id']}/view", json={"is_viewed": True}, headers=c["member_h"])

    assert r.status_code == 403
    assert run(db.applications.find_one({"_id": ObjectId(c["app_id"])}))["is_viewed"] is False


def test_assigned_member_can_mark_viewed(client, db, make_user):
    c = _company_with_job(db, make_user, member_assigned=True)

    r = client.patch(f"/api/v1/cv/applications/{c['app_id']}/view", json={"is_viewed": True}, headers=c["member_h"])

    assert r.status_code == 200
    assert run(db.applications.find_one({"_id": ObjectId(c["app_id"])}))["is_viewed"] is True


def test_mark_viewed_on_unknown_application_is_404(client, db, make_user):
    c = _company_with_job(db, make_user)

    r = client.patch(f"/api/v1/cv/applications/{ObjectId()}/view", json={"is_viewed": True}, headers=c["owner_h"])

    assert r.status_code == 404


# ---------- remove a candidate from a job ----------

def test_unassigned_member_cannot_remove_a_candidate(client, db, make_user):
    c = _company_with_job(db, make_user, member_assigned=False)

    r = client.delete(f"/api/v1/cv/applications/{c['app_id']}", headers=c["member_h"])

    assert r.status_code == 403
    assert run(db.applications.find_one({"_id": ObjectId(c["app_id"])}))["deleted_at"] is None


def test_owner_can_remove_a_candidate(client, db, make_user):
    c = _company_with_job(db, make_user)

    r = client.delete(f"/api/v1/cv/applications/{c['app_id']}", headers=c["owner_h"])

    assert r.status_code == 200


def test_removing_an_unknown_application_is_404_not_500(client, db, make_user):
    c = _company_with_job(db, make_user)

    assert client.delete(f"/api/v1/cv/applications/{ObjectId()}", headers=c["owner_h"]).status_code == 404


def test_another_company_cannot_remove_the_candidate(client, db, make_user):
    c = _company_with_job(db, make_user)
    _, other_h = make_user("hr_owner", company_id=str(ObjectId()))

    assert client.delete(f"/api/v1/cv/applications/{c['app_id']}", headers=other_h).status_code == 404


# ---------- assign HR to a job ----------

def test_assign_accepts_members_of_the_company(client, db, make_user):
    c = _company_with_job(db, make_user)

    r = client.put(f"/api/v1/jobs/{c['job_id']}/assign", json={"hr_user_ids": [c["member_id"], c["member_id"]]},
                   headers=c["owner_h"])

    assert r.status_code == 200, r.text
    assert run(db.jobs.find_one({"_id": ObjectId(c["job_id"])}))["assigned_hr_ids"] == [c["member_id"]]


def test_assign_rejects_users_of_another_company_and_applicants(client, db, make_user):
    c = _company_with_job(db, make_user)
    outsider, _ = make_user("hr_member", company_id=str(ObjectId()))
    applicant, _ = make_user("applicant")

    for bad in (outsider, applicant, str(ObjectId()), "not-an-id"):
        r = client.put(f"/api/v1/jobs/{c['job_id']}/assign", json={"hr_user_ids": [c["member_id"], bad]},
                       headers=c["owner_h"])
        assert r.status_code == 400, bad
    assert run(db.jobs.find_one({"_id": ObjectId(c["job_id"])}))["assigned_hr_ids"] == []


def test_assign_rejects_a_locked_member(client, db, make_user):
    c = _company_with_job(db, make_user)
    locked, _ = make_user("hr_member", company_id=c["company_id"], is_active=False)

    r = client.put(f"/api/v1/jobs/{c['job_id']}/assign", json={"hr_user_ids": [locked]}, headers=c["owner_h"])

    assert r.status_code == 400
