"""P3 (decided 06/12): violation reports had a backend and no screen. Hardened while adding the
screens: the client could set the status ("resolved") and the reporter id, report something that
does not exist, report the same thing repeatedly, and a report could be resolved twice."""
from datetime import datetime, timezone

import pytest
from bson import ObjectId

from tests.conftest import run

BODY = {"target_type": "job", "reason": "Lừa đảo", "description": "Yêu cầu nộp phí trước khi phỏng vấn",
        "reporter_email": "a@example.com"}


@pytest.fixture
def job(db):
    oid = ObjectId()
    run(db.jobs.insert_one({"_id": oid, "title": "Việc nhẹ lương cao", "company_id": "c", "status": "open", "deleted_at": None}))
    return str(oid)


def test_report_is_pending_and_reporter_comes_from_the_session(job, client, db, make_user):
    uid, h = make_user("applicant")
    r = client.post("/api/v1/system/reports", json={**BODY, "target_id": job, "status": "resolved",
                                                    "reporter_user_id": "someone-else"}, headers=h)
    assert r.status_code == 200, r.text
    doc = run(db.reports.find_one({"target_id": job}))
    assert doc["status"] == "pending" and doc["reporter_user_id"] == uid

    again = client.post("/api/v1/system/reports", json={**BODY, "target_id": job}, headers=h)
    assert again.status_code == 409


def test_report_target_must_exist(client):
    assert client.post("/api/v1/system/reports", json={**BODY, "target_id": str(ObjectId())}).status_code == 404
    assert client.post("/api/v1/system/reports", json={**BODY, "target_id": "x"}).status_code == 404


def test_admin_lists_with_title_and_resolves_once(job, client, db, make_user):
    client.post("/api/v1/system/reports", json={**BODY, "target_id": job})
    _, admin_h = make_user("admin")

    listed = client.get("/api/v1/admin/reports", headers=admin_h).json()["data"]
    assert [(r["target_title"], r["status"]) for r in listed] == [("Việc nhẹ lương cao", "pending")]

    rid = listed[0]["id"]
    url = f"/api/v1/admin/reports/{rid}/resolve"
    assert client.patch(url, params={"action": "delete"}, json={"admin_notes": "x"}, headers=admin_h).status_code == 400
    assert client.patch(url, params={"action": "resolve"}, json={"admin_notes": "Đã khóa tin"}, headers=admin_h).status_code == 200
    assert client.patch(url, params={"action": "reject"}, json={"admin_notes": "x"}, headers=admin_h).status_code == 409
