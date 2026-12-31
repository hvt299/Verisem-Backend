"""The last backlog items that needed no decision (31/12/2026): the Owner approves edits of a posted
job, papers and probation after "hired", job preferences, and a fuller copy of one's own data."""
import io
import json
import zipfile
from datetime import datetime, timedelta, timezone

import pytest
from bson import ObjectId

from tests.conftest import run
from tests.test_backlog_group_2_3 import _now, _payload, company, outbox, posting  # noqa: F401
from tests.test_backlog_ready_now import _app, _apply, _job, _notes, _set_password, an, job, member  # noqa: F401

API = "/api/v1"


# ---------------------------------------------------------------- H5: edits of a posted job

@pytest.fixture
def posted(client, db, company, member, posting, monkeypatch):  # noqa: F811
    """A member's posted job in a company whose Owner approves jobs."""
    async def features(*_a, **_k):
        return {"max_job_edits": 2, "max_active_jobs": 50, "max_rescores_per_job": 0, "can_customize_ai_weights": True}
    monkeypatch.setattr("app.routers.job_router.get_company_plan_features", features)
    r = client.post(f"{API}/jobs", json=_payload(company["id"], description="<p>Cũ</p>"), headers=member["h"])
    job_id = r.json()["job_id"]
    client.put(f"{API}/companies/workspace/job-approval", json={"enabled": True}, headers=company["h"])
    return job_id


def _edit(client, posted, company, who, params=None, **extra):  # noqa: F811
    return client.put(f"{API}/jobs/{posted}", params=params,
                      json=_payload(company["id"], **{"description": "<p>Cũ</p>", **extra}), headers=who["h"])


def test_owner_applies_a_members_edit(client, db, company, member, posted):  # noqa: F811
    new = {"description": "<p>Mới</p>", "salary": {"min_salary": 20_000_000, "max_salary": 30_000_000}}
    r = _edit(client, posted, company, member, **new)
    assert r.json()["pending_approval"], r.text
    live = _job(db, posted)
    assert live["description"] == "<p>Cũ</p>" and not live.get("edit_count") and set(live["edit_request"]["data"]) == set(new)
    assert "Phần sửa tin chờ duyệt" in _notes(db, company["owner_id"])
    # applicants see neither the edit nor that there is one
    for r in (client.get(f"{API}/jobs/public/{posted}"), client.get(f"{API}/jobs/public/list")):
        assert r.status_code == 200 and "edit_request" not in r.text and "30000000" not in r.text

    seen = client.get(f"{API}/jobs/{posted}/ranking", headers=company["h"]).json()["job_info"]["edit_request"]
    assert seen["requested_by"] == "Bình" and "data" not in seen
    changes = {c["field"]: (c["before"], c["after"]) for c in seen["changes"]}
    assert changes["description"] == ("Cũ", "Mới") and "30" in changes["salary"][1]
    listed = client.get(f"{API}/jobs", headers=company["h"]).json()
    assert next(j for j in listed if j["id"] == posted)["edit_request"] == {"id": seen["id"], "status": "pending", "reason": None}

    url, body = f"{API}/jobs/{posted}/edit-approval", {"request_id": seen["id"], "approve": True}
    assert client.post(url, json=body, headers=member["h"]).status_code == 403
    assert client.post(url, json={**body, "request_id": "old"}, headers=company["h"]).status_code == 409
    assert client.post(url, json=body, headers=company["h"]).status_code == 200
    live = _job(db, posted)
    assert live["description"] == "<p>Mới</p>" and live["salary"]["max_salary"] == 30_000_000
    assert live["edit_count"] == 1 and "edit_request" not in live
    assert "Phần sửa tin đã được duyệt" in _notes(db, member["id"])
    assert client.post(url, json=body, headers=company["h"]).status_code == 409


def test_returned_edit_is_corrected_or_dropped(client, db, company, member, posted):  # noqa: F811
    _edit(client, posted, company, member, title="Backend A")
    first = _job(db, posted)["edit_request"]["id"]
    # a second edit that does not start from the waiting one would drop it silently
    assert _edit(client, posted, company, member, title="Backend B").status_code == 409
    url = f"{API}/jobs/{posted}/edit-approval"
    assert client.post(url, json={"request_id": first, "approve": False, "reason": " "}, headers=company["h"]).status_code == 400
    assert client.post(url, json={"request_id": first, "approve": False, "reason": "Sai cấp bậc"}, headers=company["h"]).status_code == 200
    assert _job(db, posted)["edit_request"]["reason"] == "Sai cấp bậc" and "Phần sửa tin cần sửa lại" in _notes(db, member["id"])
    assert _edit(client, posted, company, member, {"edit_request_id": first}, title="Backend C").json()["pending_approval"]
    second = _job(db, posted)["edit_request"]
    assert second["status"] == "pending" and second["id"] != first and second["data"] == {"title": "Backend C"}
    assert client.delete(f"{API}/jobs/{posted}/edit-request/{first}", headers=member["h"]).status_code == 409
    assert client.delete(f"{API}/jobs/{posted}/edit-request/{second['id']}", headers=member["h"]).status_code == 200
    assert "edit_request" not in _job(db, posted) and _job(db, posted)["title"] == "Kỹ sư Backend"


def test_edits_that_wait_for_nobody(client, db, company, member, posted):  # noqa: F811
    # the deadline alone, and the form saved unchanged
    assert "pending_approval" not in _edit(client, posted, company, member, deadline=_now(days=20).isoformat()).json()
    assert _job(db, posted)["deadline"] and "edit_request" not in _job(db, posted)
    keep = {"deadline": _job(db, posted)["deadline"].isoformat()}
    # back to the posted text: the waiting edit is gone
    _edit(client, posted, company, member, title="Khác", **keep)
    waiting = _job(db, posted)["edit_request"]["id"]
    assert "pending_approval" not in _edit(client, posted, company, member, {"edit_request_id": waiting}, **keep).json()
    assert "edit_request" not in _job(db, posted)
    # the Owner corrects the waiting edit in the form: saved at once
    _edit(client, posted, company, member, title="Khác", **keep)
    waiting = _job(db, posted)["edit_request"]["id"]
    assert "pending_approval" not in _edit(client, posted, company, company, {"edit_request_id": waiting}, title="Của Owner", **keep).json()
    assert _job(db, posted)["title"] == "Của Owner" and "edit_request" not in _job(db, posted)
    # no edits left: said when saving, not when the Owner approves
    run(db.jobs.update_one({"_id": ObjectId(posted)}, {"$set": {"edit_count": 2}}))
    assert _edit(client, posted, company, member, title="Nữa", **keep).status_code == 403


def test_failed_approval_keeps_the_edit(client, db, company, member, posted):  # noqa: F811
    _edit(client, posted, company, member, title="Khác")
    waiting = _job(db, posted)["edit_request"]["id"]
    run(db.jobs.update_one({"_id": ObjectId(posted)}, {"$set": {"edit_count": 2}}))
    r = client.post(f"{API}/jobs/{posted}/edit-approval", json={"request_id": waiting, "approve": True}, headers=company["h"])
    assert r.status_code == 403 and _job(db, posted)["edit_request"]["status"] == "pending"


def test_edit_shown_as_text(db):
    from app.services.job_posting import edit_changes, needs_owner
    old = {"required_skills": [{"name": "Python", "weight": 0.5, "min_years": 1}], "is_hot": False, "deadline": None}
    new = {"required_skills": [{"name": "Go", "weight": 0.8, "min_years": 2, "is_knockout": True}], "is_hot": True,
           "deadline": datetime(2027, 1, 31, 17, tzinfo=timezone.utc), "score_weights": {"skills_weight": 0.4, "nlp_weight": 0.3, "experience_weight": 0.2, "education_weight": 0.1},
           "education": {"min_level": "Đại học", "preferred_majors": ["CNTT"]}, "screening_questions": [{"question": "Vì sao?", "required": False}],
           "languages": [{"name": "Anh", "is_knockout": True}], "headcount": 3, "gender_requirement": "Không yêu cầu"}
    shown = {c["field"]: c["after"] for c in edit_changes(old, new)}
    assert shown == {"required_skills": "Go (trọng số 0.8, từ 2 năm, bắt buộc)", "is_hot": "Có", "deadline": "01/02/2027",
                     "score_weights": "kỹ năng 40%, ngữ nghĩa 30%, kinh nghiệm 20%, học vấn 10%", "education": "Đại học. CNTT",
                     "screening_questions": "Vì sao? (không bắt buộc)", "languages": "Anh (bắt buộc)", "headcount": "3"}
    # what the form adds to a job saved without it, and a link that changed behind the same words
    form = {"salary": {"min_salary": None, "max_salary": None, "currency": "VND"}, "location": {"country": "Việt Nam", "ward_name": ""},
            "education": {"min_level": "Không yêu cầu", "preferred_majors": []}, "working_hours": "08:00 - 17:30, Thứ 2 - Thứ 6", "headcount": 1,
            "required_skills": [{"skill_id": None, "name": "Python", "weight": 0.5, "min_years": 1, "is_knockout": False}]}
    assert edit_changes(old, form) == []
    link = edit_changes({"description": '<a href="https://a.vn">Xem</a>'}, {"description": '<a href="https://b.vn">Xem</a>'})
    assert link[0]["after"].startswith("Xem\n(Chỉ khác")
    assert not needs_owner(old, {"is_hot": True, "gender_requirement": "Không yêu cầu", "benefits": "", "languages": []})


# ---------------------------------------------------------------- H9: papers and probation

def test_papers_and_probation(client, db, company, member, job, an):  # noqa: F811
    from app.services.probation_reminders import remind_probations
    app_id = _apply(db, company, job, an["id"], status="hired")
    url = f"{API}/cv/applications/{app_id}/onboarding"
    papers = [{"name": " Sổ hộ khẩu ", "done": False}, {"name": "Bằng cấp", "done": True}]
    # papers can be asked for before the first day
    assert client.post(url, json={"documents": papers}, headers=member["h"]).status_code == 200
    assert _app(db, app_id)["onboarding"]["documents"][0]["name"] == "Sổ hộ khẩu"
    body = {"result": "started", "start_date": _now(days=-55).isoformat(), "probation_end": _now(days=5).isoformat(), "documents": papers, "note": "kín"}
    assert client.post(url, json={**body, "probation_end": _now(days=-60).isoformat()}, headers=member["h"]).status_code == 400
    assert client.post(url, json={**body, "documents": [{"name": " "}]}, headers=member["h"]).status_code == 422
    assert client.post(url, json=body, headers=member["h"]).status_code == 200

    assert run(remind_probations()) == 1 and run(remind_probations()) == 0
    assert _notes(db, member["id"]).count("Sắp hết thử việc") == 1
    client.post(url, json={**body, "note": "kín hơn"}, headers=member["h"])
    assert run(remind_probations()) == 0  # editing the note is not a new date
    client.post(url, json={**body, "probation_result": "extended", "probation_end": _now(days=6).isoformat()}, headers=member["h"])
    assert run(remind_probations()) == 1
    client.post(url, json={**body, "probation_result": "passed", "probation_end": _now(days=7).isoformat()}, headers=member["h"])
    assert run(remind_probations()) == 0

    _set_password(db, an["id"])
    r = client.get(f"{API}/auth/me/data", headers=an["h"])
    work = json.loads(zipfile.ZipFile(io.BytesIO(r.content)).read("du-lieu.json"))["applications"][0]["start_of_work"]
    assert work["probation_result"] == "passed" and work["documents"][1] == {"name": "Bằng cấp", "done": True} and "note" not in work

    client.post(url, json={"result": "no_show", "documents": papers, "probation_end": _now().isoformat()}, headers=member["h"])
    kept = _app(db, app_id)["onboarding"]
    assert kept["documents"] == [] and kept["probation_end"] is None
    client.post(url, json={}, headers=member["h"])
    assert "onboarding" not in _app(db, app_id)


# ---------------------------------------------------------------- the copy of one's data

def test_data_copy_names_labels_and_counts_notes(client, db, company, member, job, an):  # noqa: F811
    _apply(db, company, job, an["id"], notes=["kín", "kín hai"])
    entry = {"id": "1", "user_id": an["id"], "emails": ["an@example.com"], "reason": "thái độ", "created_at": _now(), "created_by_user_id": member["id"]}
    run(db.companies.update_one({"_id": ObjectId(company["id"])}, {"$set": {"hr_workspace.do_not_contact": [entry, {**entry, "id": "2", "user_id": None, "emails": ["b@x.vn"]}]}}))
    _set_password(db, an["id"])
    text = zipfile.ZipFile(io.BytesIO(client.get(f"{API}/auth/me/data", headers=an["h"]).content)).read("du-lieu.json").decode()
    data = json.loads(text)
    assert [x["company"] for x in data["do_not_contact_labels"]] == ["Acme"] and data["applications"][0]["internal_notes_count"] == 2
    assert "thái độ" not in text and "kín" not in text and member["id"] not in text


# ---------------------------------------------------------------- job preferences

def test_job_preferences_narrow_the_suggestions(client, db, an):  # noqa: F811
    c = ObjectId()
    run(db.companies.insert_one({"_id": c, "name": "Acme", "status": "verified", "deleted_at": None}))
    run(db.cvs.insert_one({"owner_user_id": an["id"], "deleted_at": None, "extracted_skills": ["Python"]}))
    for title, industry, mode in (("Backend", "it", "Remote"), ("Sales Backend", "it", "Remote"), ("Salesforce", "it", "Office"), ("Giáo viên", "education", "Remote")):
        run(db.jobs.insert_one({"title": title, "company_id": str(c), "status": "open", "deleted_at": None, "industry": industry, "work_mode": mode,
                                "required_skills": [{"name": "Python"}], "deadline": None, "created_at": datetime.now(timezone.utc) - timedelta(days=1)}))

    def titles():
        r = client.get(f"{API}/apply/jobs/recommended", headers=an["h"]).json()
        return {j["title"] for j in (r if isinstance(r, list) else r["data"])}
    url = f"{API}/apply/matching-preferences"
    assert len(titles()) == 4
    assert client.post(url, json={"preferred_industries": ["nope"]}, headers=an["h"]).status_code == 422
    assert client.post(url, json={"strictly_avoided_keywords": ["x" * 51]}, headers=an["h"]).status_code == 422
    assert client.post(url, json={"preferred_industries": ["it"], "strictly_avoided_keywords": [" sales ", "sales", ""]}, headers=an["h"]).status_code in (200, 201)
    assert titles() == {"Backend", "Salesforce"}  # whole words only
    client.post(url, json={"remote_flexibility": "onsite_only"}, headers=an["h"])
    assert titles() == {"Salesforce"}
    _set_password(db, an["id"])
    data = json.loads(zipfile.ZipFile(io.BytesIO(client.get(f"{API}/auth/me/data", headers=an["h"]).content)).read("du-lieu.json"))
    assert data["job_preferences"]["remote_flexibility"] == "onsite_only"


def test_export_has_the_start_of_work():
    from app.services.candidate_export import HEADERS, _row
    app = {"status": "hired", "cv_snapshot": {}, "onboarding": {"result": "started", "start_date": datetime(2027, 1, 4, 17), "probation_end": datetime(2027, 3, 4, 17),
                                                              "documents": [{"name": "a", "done": True}, {"name": "b", "done": False}]}}

    def cells(**work):
        row = dict(zip(HEADERS, _row(1, {**app, "onboarding": {**app["onboarding"], **work}}, [])))
        return [row[h] for h in ("Nhận việc", "Ngày đi làm", "Thử việc", "Giấy tờ")]
    assert cells() == ["Đã đi làm", "05/01/2027", "Đến 05/03/2027", "Thiếu 1"]
    assert cells(probation_result="passed", documents=[{"name": "a", "done": True}])[2:] == ["Đạt", "Đủ 1"]
    assert cells(probation_result="extended", documents=[])[2:] == ["Gia hạn đến 05/03/2027", None]
