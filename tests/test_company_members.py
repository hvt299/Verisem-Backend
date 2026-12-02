"""P1-6 / COR-07: the HR Owner changes a member's role or removes a member
(Figure C.2). Before the fix both called UserRepository.update_by_query (does not
exist) and UserRole.USER (does not exist) -> HTTP 500.
"""
from bson import ObjectId

from tests.conftest import run


def _team(make_user):
    company = str(ObjectId())
    owner_id, owner_h = make_user("hr_owner", company_id=company)
    member_id, member_h = make_user("hr_member", company_id=company, department_id=str(ObjectId()),
                                    department_roles=["viewer"])
    return company, owner_h, member_id, member_h


def _user(db, uid):
    return run(db.users.find_one({"_id": ObjectId(uid)}))


def test_owner_changes_member_role(client, db, make_user):
    _, owner_h, member_id, _ = _team(make_user)

    r = client.patch(f"/api/v1/companies/members/{member_id}/role", json={"role": "hr_owner"}, headers=owner_h)

    assert r.status_code == 200, r.text
    assert _user(db, member_id)["role"] == "hr_owner"
    assert run(db.audit_logs.count_documents({"action": "user_role_updated", "target_id": member_id})) == 1


def test_invalid_role_is_rejected(client, db, make_user):
    _, owner_h, member_id, _ = _team(make_user)
    r = client.patch(f"/api/v1/companies/members/{member_id}/role", json={"role": "admin"}, headers=owner_h)
    assert r.status_code == 400
    assert _user(db, member_id)["role"] == "hr_member"


def test_member_cannot_change_roles(client, db, make_user):
    company, _, member_id, member_h = _team(make_user)
    other_id, _ = make_user("hr_member", company_id=company)
    r = client.patch(f"/api/v1/companies/members/{other_id}/role", json={"role": "hr_owner"}, headers=member_h)
    assert r.status_code == 403


def test_owner_cannot_touch_users_of_another_company(client, db, make_user):
    _, owner_h, _, _ = _team(make_user)
    stranger_id, _ = make_user("hr_member", company_id=str(ObjectId()))
    assert client.patch(f"/api/v1/companies/members/{stranger_id}/role", json={"role": "hr_owner"}, headers=owner_h).status_code == 404
    assert client.delete(f"/api/v1/companies/members/{stranger_id}", headers=owner_h).status_code == 404


def test_owner_removes_member(client, db, make_user):
    _, owner_h, member_id, _ = _team(make_user)

    r = client.delete(f"/api/v1/companies/members/{member_id}", headers=owner_h)

    assert r.status_code == 200, r.text
    u = _user(db, member_id)
    assert u["company_id"] is None and u["department_id"] is None and u["department_roles"] == []
    assert u["role"] == "applicant"
    assert run(db.audit_logs.count_documents({"action": "hr_member_removed", "target_id": member_id})) == 1


def test_removed_member_loses_access_to_company_data(client, db, make_user):
    _, owner_h, member_id, member_h = _team(make_user)
    assert client.delete(f"/api/v1/companies/members/{member_id}", headers=owner_h).status_code == 200

    # the same token now resolves to an applicant without a company
    assert client.get("/api/v1/companies/members", headers=member_h).status_code in (401, 403)
