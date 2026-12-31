"""30/12 business review (report-drafts/bao-ve/13): N1 close and reopen a job, N2 extend an expired
job, N3 cover letters, N5 the "offered" notification, N7 jobs with more than 200 applications,
N8 the Excel list, the date HR first viewed a CV, and the platform admin kept out of HR's notes."""
import io
from datetime import datetime, timedelta, timezone

import pytest
from bson import ObjectId
from openpyxl import load_workbook

from tests.conftest import run
from tests.test_interview_workflow import flow  # noqa: F401 (fixture)


def _now(**delta):
    return datetime.now(timezone.utc) + timedelta(**delta)


@pytest.fixture
def limits(monkeypatch):
    """Plan limits of the company, changed by the tests."""
    from app.middleware import subscription
    from app.routers import job_router
    features = {"max_active_jobs": 3, "max_job_edits": 5, "max_rescores_per_job": 2, "can_export_analytics": True}

    async def get(_company_id):
        return features
    monkeypatch.setattr(job_router, "get_company_plan_features", get)
    monkeypatch.setattr(subscription, "get_company_plan_features", get)
    return features


def _set_status(flow, status, headers=None):
    return flow["_client"].patch(f"/api/v1/jobs/{flow['job']}/status", json={"status": status},
                                 headers=headers or flow["member_h"])


def _job(flow):
    return run(flow["db"].jobs.find_one({"_id": ObjectId(flow["job"])}))


def _update_job(flow, **fields):
    run(flow["db"].jobs.update_one({"_id": ObjectId(flow["job"])}, {"$set": fields}))


@pytest.fixture(autouse=True)
def full_job(flow):
    """The shared fixture's job lacks fields that the job responses require."""
    _update_job(flow, required_skills=[], description="d", requirements="r", created_at=_now())


# ---------------------------------------------------------------- N1: close, reopen, delete

def test_closing_keeps_the_applications_and_the_job_can_be_reopened(flow, limits):
    app_id = flow["application"]("reviewing")

    r = _set_status(flow, "closed")
    assert r.status_code == 200, r.text
    assert _job(flow)["status"] == "closed" and _job(flow)["closed_at"]
    assert run(flow["db"].applications.find_one({"_id": ObjectId(app_id)}))["status"] == "reviewing"
    assert flow["_client"].get(f"/api/v1/jobs/public/{flow['job']}").status_code == 404

    assert _set_status(flow, "open").status_code == 200
    assert _job(flow)["status"] == "open" and _job(flow)["closed_at"] is None
    assert flow["_client"].get(f"/api/v1/jobs/public/{flow['job']}").status_code == 200


def test_who_may_close_a_job(flow, limits, make_user):
    _, stranger_h = make_user("hr_owner", company_id=str(ObjectId()))
    _, admin_h = make_user("admin")
    assert _set_status(flow, "closed", flow["other_h"]).status_code == 403  # not assigned to the job
    assert _set_status(flow, "closed", stranger_h).status_code == 404
    assert _set_status(flow, "closed", admin_h).status_code == 403
    assert _set_status(flow, "paused").status_code == 422
    assert _job(flow)["status"] == "open"


def test_reopening_checks_deadline_plan_company_and_suspension(flow, limits):
    _update_job(flow, status="closed", deadline=_now(days=-1))
    assert _set_status(flow, "open").status_code == 400

    _update_job(flow, deadline=_now(days=5))
    limits["max_active_jobs"] = 0
    assert _set_status(flow, "open").status_code == 403
    limits["max_active_jobs"] = 3

    run(flow["db"].companies.update_one({"_id": ObjectId(flow["company"])}, {"$set": {"status": "pending"}}))
    assert _set_status(flow, "open").status_code == 403
    run(flow["db"].companies.update_one({"_id": ObjectId(flow["company"])}, {"$set": {"status": "verified"}}))

    _update_job(flow, is_suspended=True)
    assert _set_status(flow, "open").status_code == 409  # locked by an administrator
    _update_job(flow, is_suspended=False)
    assert _set_status(flow, "open").status_code == 200


def test_a_job_with_applications_cannot_be_deleted(flow, limits):
    url = f"/api/v1/jobs/{flow['job']}"
    app_id = flow["application"]("hired")

    r = flow["_client"].delete(url, headers=flow["owner_h"])
    assert r.status_code == 409 and "đóng tin" in r.json()["detail"]
    assert run(flow["db"].applications.count_documents({})) == 1 and _job(flow)["deleted_at"] is None

    run(flow["db"].applications.delete_one({"_id": ObjectId(app_id)}))
    assert flow["_client"].delete(url, headers=flow["owner_h"]).status_code == 200
    assert _job(flow)["deleted_at"] is not None


def test_a_self_submitted_application_cannot_be_removed(flow):
    app_id = flow["application"]("new")
    url = f"/api/v1/cv/applications/{app_id}"
    assert flow["_client"].delete(url, headers=flow["owner_h"]).status_code == 409

    run(flow["db"].applications.update_one({"_id": ObjectId(app_id)},
                                           {"$set": {"source": "hr_sourced", "applicant_user_id": None}}))
    assert flow["_client"].delete(url, headers=flow["owner_h"]).status_code == 200


def test_stale_applications_count_from_the_closing_date(flow):
    from app.services.application_workflow import expire_stale_applications
    app_id = flow["application"]("new")
    _update_job(flow, status="closed", closed_at=_now(days=-31), updated_at=_now(days=-1))
    assert run(expire_stale_applications()) == 1
    assert run(flow["db"].applications.find_one({"_id": ObjectId(app_id)}))["status"] == "expired"


# ---------------------------------------------------------------- N2: extend an expired job

def _extend(flow, deadline):
    body = {"title": "Backend", "company_id": flow["company"], "industry": "it", "required_skills": [],
            "description": "d", "requirements": "r", "deadline": deadline.isoformat()}
    return flow["_client"].put(f"/api/v1/jobs/{flow['job']}", json=body, headers=flow["member_h"])


@pytest.fixture
def editable(flow, limits, monkeypatch):
    from app.routers import job_router

    async def vector(_text):
        return [0.1]

    async def queue(*_args):
        return "queued"
    monkeypatch.setattr(job_router, "get_embedding", vector)
    monkeypatch.setattr(job_router, "enqueue_rescore", queue)
    monkeypatch.setattr(job_router, "ensure_valid_industries", lambda codes: None)
    assert _extend(flow, _now(days=3)).status_code == 200  # stores the full form once
    return flow


def test_a_new_deadline_reopens_an_expired_job(editable, limits):
    _update_job(editable, status="expired", deadline=_now(days=-2), edit_count=5)  # no edits left

    r = _extend(editable, _now(days=10))

    assert r.status_code == 200, r.text
    assert "mở lại" in r.json()["message"]
    assert _job(editable)["status"] == "open" and _job(editable)["edit_count"] == 5
    assert editable["_client"].get(f"/api/v1/jobs/public/{editable['job']}").status_code == 200


def test_an_expired_job_stays_expired_when_it_may_not_open(editable, limits):
    _update_job(editable, status="expired", deadline=_now(days=-2))
    assert _extend(editable, _now(days=-1)).status_code == 400  # L8: a new deadline cannot be in the past
    assert _job(editable)["status"] == "expired"

    limits["max_active_jobs"] = 0
    r = _extend(editable, _now(days=10))
    assert r.status_code == 200 and "chưa mở lại" in r.json()["message"]
    assert _job(editable)["status"] == "expired"


def test_editing_a_job_closed_by_hr_does_not_reopen_it(editable):
    _update_job(editable, status="closed")
    assert _extend(editable, _now(days=20)).status_code == 200
    assert _job(editable)["status"] == "closed"


# ---------------------------------------------------------------- N3: cover letters

def _ranking(flow, **params):
    r = flow["_client"].get(f"/api/v1/jobs/{flow['job']}/ranking", params=params, headers=flow["member_h"])
    assert r.status_code == 200, r.text
    return r.json()


def _attach_letter(flow, app_id, **letter):
    _id = run(flow["db"].cover_letters.insert_one(
        {"display_name": "Thư của An", "file_url": "https://files.example.com/letter.pdf", "deleted_at": None,
         **letter})).inserted_id
    run(flow["db"].applications.update_one({"_id": ObjectId(app_id)}, {"$set": {"cover_letter_id": str(_id)}}))
    return str(_id)


def _applicant_id(flow, app_id):
    return run(flow["db"].applications.find_one({"_id": ObjectId(app_id)}))["applicant_user_id"]


def test_hr_gets_the_cover_letter_of_the_application(flow):
    app_id = flow["application"]()
    letter_id = _attach_letter(flow, app_id, owner_user_id=_applicant_id(flow, app_id))
    expected = {"name": "Thư của An", "file_url": "https://files.example.com/letter.pdf"}
    assert _ranking(flow)["leaderboard"][0]["cover_letter"] == expected

    # deleted from the applicant's library afterwards: the submitted letter stays
    r = flow["_client"].delete(f"/api/v1/apply/cover-letters/{letter_id}", headers=flow["applicant_h"])
    assert r.status_code == 200, r.text
    assert flow["_client"].get("/api/v1/apply/cover-letters", headers=flow["applicant_h"]).json() == []
    assert _ranking(flow)["leaderboard"][0]["cover_letter"] == expected


def test_an_unused_letter_is_really_deleted(flow, monkeypatch):
    from app.routers import applicant_router
    removed = []

    async def remove(url):
        removed.append(url)
    monkeypatch.setattr(applicant_router, "delete_file_from_cloudinary", remove)
    owner = _applicant_id(flow, flow["application"]())
    letter = run(flow["db"].cover_letters.insert_one({"owner_user_id": owner, "file_url": "u", "deleted_at": None}))

    r = flow["_client"].delete(f"/api/v1/apply/cover-letters/{letter.inserted_id}", headers=flow["applicant_h"])

    assert r.status_code == 200, r.text  # was a 500 after the file had already been deleted
    assert removed == ["u"] and run(flow["db"].cover_letters.count_documents({})) == 0


def test_a_letter_of_someone_else_is_not_shown(flow):
    _attach_letter(flow, flow["application"](), owner_user_id=str(ObjectId()))
    assert "cover_letter" not in _ranking(flow)["leaderboard"][0]


# ---------------------------------------------------------------- N5: notification text

def test_offered_notification_is_in_vietnamese(flow):
    assert flow["patch"](flow["application"]("reviewing"), status="offered").status_code == 200
    note = run(flow["db"].notifications.find_one({}))
    assert note["title"] == "Đề nghị nhận việc" and "offered" not in note["message"]
    assert note["action_url"] == "/applicant/my-applications"


def test_every_status_has_a_readable_notification():
    from app.routers.cv_router import get_notification_content
    from app.schemas.common_schema import ApplicationStatus
    for status in ApplicationStatus:
        assert f"'{status.value}'" not in get_notification_content(status.value, "Backend")[1]


# ---------------------------------------------------------------- N7: more than 200 applications

def test_every_application_can_be_reached(flow):
    base = {"job_id": flow["job"], "company_id": flow["company"], "status": "new", "deleted_at": None,
            "cv_snapshot": {}, "ai_score": {"total_score": 50}}
    run(flow["db"].applications.insert_many([{**base, "_id": ObjectId()} for _ in range(257)]))

    first, second = _ranking(flow), _ranking(flow, skip=200)

    assert first["total_candidates"] == second["total_candidates"] == 257  # was 200, without a warning
    assert first["job_info"]["num_applications"] == 257
    assert (len(first["leaderboard"]), len(second["leaderboard"])) == (200, 57)
    assert len({a["id"] for a in first["leaderboard"] + second["leaderboard"]}) == 257
    jobs = flow["_client"].get("/api/v1/jobs/", headers=flow["member_h"]).json()
    assert jobs[0]["num_applications"] == 257


# ---------------------------------------------------------------- N8: the Excel list

def _export(flow, headers=None, fmt="xlsx"):
    return flow["_client"].get(f"/api/v1/jobs/{flow['job']}/export", params={"format": fmt},
                               headers=headers or flow["member_h"])


def test_excel_list_is_ready_to_use(flow, limits):
    def add(name, phone, status, score, **extra):
        run(flow["db"].applications.insert_one({
            "job_id": flow["job"], "company_id": flow["company"], "status": status, "source": "applicant_apply",
            "deleted_at": None, "applied_at": datetime(2026, 12, 1, 20, 30, tzinfo=timezone.utc),
            "cv_snapshot": {"filename": "CV.pdf", "candidate_info": {"full_name": name, "phone": phone,
                                                                     "years_of_experience": 2.5}},
            "ai_score": {"total_score": score, "match_tier": "STRONG_MATCH",
                         "skill_details": [{"skill": "Python", "matched": True}, {"skill": "Go", "matched": False}]},
            **extra}))
    add("Đã Rút", "+84 912 345 678", "withdrawn", 95)
    add("Nguyễn Văn A", "0912345678", "interview", 91.5, notes=["Nói tốt", "Hẹn vòng 2"])
    add("=HYPERLINK(\"http://evil\")", "0987", "new", 60, rejection_reason="cũ")
    add("Bị Loại\x07", "1", "rejected", 10, rejection_reason="Thiếu kinh nghiệm")

    r = _export(flow)

    assert r.status_code == 200, r.text
    assert r.headers["content-type"].endswith("spreadsheetml.sheet") and ".xlsx" in r.headers["content-disposition"]
    book = load_workbook(io.BytesIO(r.content))
    main, others = book.worksheets
    col = {c.value: c.column for c in main[4]}

    def cell(ws, row, name):
        return ws.cell(row=row, column=col[name])
    assert [cell(main, i, "Họ tên").value for i in (5, 6)] == ["Nguyễn Văn A", "=HYPERLINK(\"http://evil\")"]
    assert cell(main, 6, "Họ tên").data_type == "s"  # text, not a formula
    assert cell(main, 5, "Hạng").value == 1 and main.max_row == 6  # the withdrawn person has no rank
    assert cell(main, 5, "Số điện thoại").value == "0912345678" and cell(main, 5, "Số điện thoại").number_format == "@"
    assert cell(main, 5, "Trạng thái").value == "Phỏng vấn" and cell(main, 5, "Xếp loại").value == "Rất phù hợp"
    assert cell(main, 5, "Ngày nộp").value == "02/12/2026 03:30"  # 20:30 UTC on 01/12
    assert (cell(main, 5, "Kỹ năng khớp").value, cell(main, 5, "Kỹ năng còn thiếu").value) == ("Python", "Go")
    assert cell(main, 5, "Ghi chú").value == "Nói tốt\nHẹn vòng 2"
    assert cell(main, 6, "Lý do từ chối").value is None  # not rejected any more
    assert main.freeze_panes == "C5" and main.auto_filter.ref == "A4:AB6"
    assert [cell(others, i, "Họ tên").value for i in (5, 6)] == ["Đã Rút", "Bị Loại"]
    assert cell(others, 5, "Số điện thoại").value == "+84 912 345 678"
    assert cell(others, 6, "Lý do từ chối").value == "Thiếu kinh nghiệm"


def test_exports_are_logged_and_limited_to_the_company(flow, limits, make_user):
    flow["application"]()
    assert _export(flow).status_code == 200 and _export(flow, fmt="csv").status_code == 200
    logs = run(flow["db"].audit_logs.find({"action": "candidates_exported"}).to_list(None))
    assert [log["actor_id"] for log in logs] == [flow["member_id"]] * 2 and logs[0]["target_id"] == flow["job"]

    _, stranger_h = make_user("hr_owner", company_id=str(ObjectId()))
    assert _export(flow, flow["other_h"]).status_code == 403
    assert _export(flow, stranger_h).status_code == 404


def test_an_empty_job_can_be_exported(flow, limits):
    assert _export(flow).status_code == 200


# ---------------------------------------------------------------- viewed date, platform admin

def test_the_applicant_sees_the_first_time_hr_viewed_the_cv(flow):
    app_id = flow["application"]()

    def view(value):
        r = flow["_client"].patch(f"/api/v1/cv/applications/{app_id}/view", json={"is_viewed": value},
                                  headers=flow["member_h"])
        assert r.status_code == 200, r.text
        return flow["_client"].get("/api/v1/apply/my-applications", headers=flow["applicant_h"]).json()[0].get("viewed_at")

    assert flow["_client"].get("/api/v1/apply/my-applications",
                               headers=flow["applicant_h"]).json()[0].get("viewed_at") is None
    first = view(True)
    assert first
    assert view(False) == first  # "mark as unread" is for HR only
    assert view(True) == first


def test_the_platform_admin_cannot_read_or_write_hr_data(flow, limits, make_user):
    _, admin_h = make_user("admin")
    app_id = flow["application"]("reviewing")
    assert flow["patch"](app_id, note_to_add="Ghi chú nội bộ").status_code == 200
    client, url = flow["_client"], f"/api/v1/cv/applications/{app_id}"

    responses = [
        client.get(f"/api/v1/jobs/{flow['job']}/ranking", headers=admin_h),
        _export(flow, admin_h),
        client.get("/api/v1/cv/pool", headers=admin_h),
        client.get("/api/v1/cv/applications/recent", headers=admin_h),
        client.get(f"{url}/ai-interview", headers=admin_h),
        client.patch(url, json={"note_to_add": "x"}, headers=admin_h),
        client.patch(f"{url}/view", json={"is_viewed": True}, headers=admin_h),
        client.delete(url, headers=admin_h),
    ]

    assert [r.status_code for r in responses] == [403] * 8
    assert all("Ghi chú nội bộ" not in r.text for r in responses)
    assert run(flow["db"].applications.find_one({"_id": ObjectId(app_id)}))["notes"] == ["Ghi chú nội bộ"]
