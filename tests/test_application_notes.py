"""P1-5 / COR-05: HR adds a note to an application (pipeline step 6, Table 2.5).
Before the fix a note-only PATCH raised KeyError on the deleted "$set" -> HTTP 500.
"""
from bson import ObjectId

from tests.conftest import run


def _setup(db, make_user):
    company_id = str(ObjectId())
    _, headers = make_user("hr_owner", company_id=company_id)
    app_id = ObjectId()
    run(db.applications.insert_one({"_id": app_id, "company_id": company_id, "job_id": str(ObjectId()),
                                    "status": "new", "notes": [], "deleted_at": None}))
    return app_id, headers


def test_hr_can_add_a_note(client, db, make_user):
    app_id, headers = _setup(db, make_user)

    r = client.patch(f"/api/v1/cv/applications/{app_id}", json={"note_to_add": "Strong backend profile"}, headers=headers)

    assert r.status_code == 200, r.text
    doc = run(db.applications.find_one({"_id": app_id}))
    assert doc["notes"] == ["Strong backend profile"]
    assert "updated_at" in doc


def test_notes_accumulate(client, db, make_user):
    app_id, headers = _setup(db, make_user)

    for note in ("first", "second"):
        assert client.patch(f"/api/v1/cv/applications/{app_id}", json={"note_to_add": note}, headers=headers).status_code == 200

    assert run(db.applications.find_one({"_id": app_id}))["notes"] == ["first", "second"]


def test_status_change_and_note_together(client, db, make_user):
    app_id, headers = _setup(db, make_user)

    r = client.patch(f"/api/v1/cv/applications/{app_id}", json={"status": "rejected", "rejection_reason": "Missing SQL", "note_to_add": "Missing SQL"}, headers=headers)

    assert r.status_code == 200, r.text
    doc = run(db.applications.find_one({"_id": app_id}))
    assert doc["status"] == "rejected" and doc["notes"] == ["Missing SQL"]


def test_hr_of_another_company_cannot_add_a_note(client, db, make_user):
    app_id, _ = _setup(db, make_user)
    _, other = make_user("hr_owner", company_id=str(ObjectId()))

    r = client.patch(f"/api/v1/cv/applications/{app_id}", json={"note_to_add": "x"}, headers=other)

    assert r.status_code == 404
    assert run(db.applications.find_one({"_id": app_id}))["notes"] == []


def test_resending_the_current_status_changes_nothing(client, db, make_user):
    app_id, headers = _setup(db, make_user)

    r = client.patch(f"/api/v1/cv/applications/{app_id}", json={"status": "new"}, headers=headers)

    assert r.status_code == 200, r.text
    doc = run(db.applications.find_one({"_id": app_id}))
    assert "status_history" not in doc and "updated_at" not in doc
    assert run(db.audit_logs.count_documents({"target_id": str(app_id)})) == 0


def test_note_with_unchanged_status_is_logged_as_a_note(client, db, make_user):
    app_id, headers = _setup(db, make_user)

    r = client.patch(f"/api/v1/cv/applications/{app_id}", json={"status": "new", "note_to_add": "Call back"}, headers=headers)

    assert r.status_code == 200, r.text
    actions = [d["action"] for d in run(db.audit_logs.find({"target_id": str(app_id)}).to_list(None))]
    assert actions == ["application_note_added"]
