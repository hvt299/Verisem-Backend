"""30/12 business review (report-drafts/bao-ve/13), part 2: what both sides told us was missing.
Messages, offers, answers to interviews and invitations, waiting reminders, CV downloads, bulk
status changes, scorecards, notifications to interviewers and administrators, orders for the admin."""
import io
import zipfile
from datetime import datetime, timedelta, timezone

import pytest
from bson import ObjectId
from openpyxl import load_workbook

from tests.conftest import run
from tests.test_hr_job_lifecycle import limits  # noqa: F401 (fixture)
from tests.test_interview_workflow import flow  # noqa: F401 (fixture)
from tests.test_talent_discovery import hunt  # noqa: F401 (fixture)

API = "/api/v1"


def _now(**delta):
    return datetime.now(timezone.utc) + timedelta(**delta)


@pytest.fixture
def mails(monkeypatch):
    from app.routers import cv_router
    sent = []
    monkeypatch.setattr(cv_router, "send_notification_email", lambda *a, **kw: sent.append(kw))
    return sent


def _app(flow, app_id):
    return run(flow["db"].applications.find_one({"_id": ObjectId(app_id)}))


def _set(flow, app_id, **fields):
    run(flow["db"].applications.update_one({"_id": ObjectId(app_id)}, {"$set": fields}))


def _notes(flow, headers):
    return flow["_client"].get(f"{API}/system/notifications", headers=headers)


def _titles_for(flow, user_id):
    return [n["title"] for n in run(flow["db"].notifications.find({"recipient_user_id": user_id}).to_list(None))]


def _mine(flow):
    rows = flow["_client"].get(f"{API}/apply/my-applications", headers=flow["applicant_h"])
    assert rows.status_code == 200, rows.text
    return rows.json()


def _full_job(flow):
    """The job list needs the fields a real job always has."""
    run(flow["db"].jobs.update_many({}, {"$set": {"required_skills": [], "description": "x", "requirements": "x", "created_at": _now()}}))


@pytest.fixture
def me(flow):
    """The applicant's id."""
    app_id = flow["application"]()
    uid = _app(flow, app_id)["applicant_user_id"]
    run(flow["db"].applications.delete_one({"_id": ObjectId(app_id)}))
    return uid


# ---------------------------------------------------------------- what the applicant sees

def test_applicant_list_never_shows_internal_hr_data(flow):
    app_id = flow["application"]("rejected")
    _set(flow, app_id, pool_note="không gọi lại", pool_tags=["x"], notes=["lương cao"], rejection_reason="già",
         ai_score={"total_score": 10}, ai_interview_questions=[{"question": "?"}],
         messages=[{"id": "1", "from": "hr", "user_id": "u", "text": "chào", "at": _now(), "read_at": None}])
    row = _mine(flow)[0]
    assert not {"pool_note", "pool_tags", "notes", "rejection_reason", "ai_score", "ai_interview_questions", "messages"} & set(row)
    assert (row["message_count"], row["unread_messages"], row["can_message"]) == (1, 1, True)


def test_urls_without_the_final_slash_do_not_redirect(flow):
    _full_job(flow)
    for path in ("/jobs", "/interviews"):
        r = flow["_client"].get(API + path, headers=flow["owner_h"], follow_redirects=False)
        assert r.status_code == 200, (path, r.status_code)


# ---------------------------------------------------------------- messages

def test_messages_go_both_ways_once_hr_wrote(flow, me, mails):
    c, app_id = flow["_client"], flow["application"]("reviewing")
    hr_url, my_url = f"{API}/cv/applications/{app_id}/messages", f"{API}/apply/applications/{app_id}/messages"
    assert c.post(my_url, json={"text": "Dạ"}, headers=flow["applicant_h"]).status_code == 403  # HR did not write yet
    assert c.post(hr_url, json={"text": "Bạn gửi thêm portfolio nhé"}, headers=flow["other_h"]).status_code == 403
    assert c.post(hr_url, json={"text": "Bạn gửi thêm portfolio nhé"}, headers=flow["member_h"]).status_code == 200
    assert c.post(hr_url, json={"text": "Cảm ơn bạn"}, headers=flow["member_h"]).status_code == 200
    assert len(mails) == 1  # one e-mail until the applicant reads

    got = c.get(my_url, headers=flow["applicant_h"]).json()
    assert got["can_write"] and [m["text"] for m in got["data"]] == ["Bạn gửi thêm portfolio nhé", "Cảm ơn bạn"]
    assert got["data"][0]["sender_name"] is None  # the applicant writes to the company
    assert _mine(flow)[0]["unread_messages"] == 0
    assert c.post(my_url, json={"text": "Dạ em gửi"}, headers=flow["applicant_h"]).status_code == 200
    assert "Tin nhắn từ ứng viên" in _titles_for(flow, flow["member_id"])
    assert c.get(hr_url, headers=flow["member_h"]).json()["data"][-1]["text"] == "Dạ em gửi"


def test_another_applicant_cannot_touch_the_application(flow, make_user):
    c, app_id = flow["_client"], flow["application"]("offered")
    _, stranger = make_user("applicant")
    assert c.get(f"{API}/apply/applications/{app_id}/messages", headers=stranger).status_code == 404
    assert c.post(f"{API}/apply/applications/{app_id}/nudge", headers=stranger).status_code == 404
    assert c.post(f"{API}/apply/applications/{app_id}/offer-response", json={"accept": True}, headers=stranger).status_code == 404


# ---------------------------------------------------------------- result, offer

def test_rejecting_sends_the_message_and_keeps_the_reason_inside(flow, me, mails):
    app_id = flow["application"]("reviewing")
    r = flow["patch"](app_id, status="rejected", rejection_reason="thiếu Docker", send_email=True,
                      candidate_message="Cảm ơn bạn, hẹn dịp khác.")
    assert r.status_code == 200, r.text
    assert "hẹn dịp khác" in mails[0]["message"] and "Docker" not in mails[0]["message"]
    note = run(flow["db"].notifications.find_one({"recipient_user_id": me}))
    assert "hẹn dịp khác" in note["message"] and "Docker" not in str(note)
    assert _mine(flow)[0]["can_message"] is True


def test_offer_is_answered_once_and_a_declined_one_blocks_hired(flow, me, mails):
    c, app_id = flow["_client"], flow["application"]("interview")
    past = {"offered_salary": 1, "respond_by": _now(days=-1).isoformat()}
    assert flow["patch"](app_id, status="offered", offer=past).status_code == 400
    offer = {"offered_salary": 20_000_000, "note": "Thử việc 2 tháng", "respond_by": _now(days=5).isoformat()}
    assert flow["patch"](app_id, status="offered", offer=offer, send_email=True).status_code == 200
    seen = _mine(flow)[0]["offer_detail"]
    assert seen["offered_salary"] == 20_000_000 and seen["response"] is None and "sent_by_user_id" not in seen

    url = f"{API}/apply/applications/{app_id}/offer-response"
    assert c.post(url, json={"accept": False, "note": "Lương chưa phù hợp"}, headers=flow["applicant_h"]).status_code == 200
    assert c.post(url, json={"accept": True}, headers=flow["applicant_h"]).status_code == 409
    assert "Ứng viên từ chối đề nghị" in _titles_for(flow, flow["member_id"])
    assert flow["patch"](app_id, status="hired").status_code == 409

    # a better offer asks again
    assert c.post(f"{API}/cv/applications/{app_id}/offer", json={"offered_salary": 25_000_000}, headers=flow["member_h"]).status_code == 200
    assert c.post(url, json={"accept": True}, headers=flow["applicant_h"]).status_code == 200
    assert flow["patch"](app_id, status="hired").status_code == 200


def test_late_offer_answer_is_refused(flow, me):
    app_id = flow["application"]("offered")
    _set(flow, app_id, offer_detail={"offered_salary": 1, "respond_by": _now(hours=-1), "response": None})
    r = flow["_client"].post(f"{API}/apply/applications/{app_id}/offer-response", json={"accept": True}, headers=flow["applicant_h"])
    assert r.status_code == 409


# ---------------------------------------------------------------- waiting, nudge, apply again

def test_nudge_after_seven_days_and_once_a_week(flow, me):
    c, app_id = flow["_client"], flow["application"]()
    url = f"{API}/apply/applications/{app_id}/nudge"
    assert c.post(url, headers=flow["applicant_h"]).status_code == 409
    _set(flow, app_id, applied_at=_now(days=-8))
    row = _mine(flow)[0]
    assert row["waiting_days"] == 8 and row["can_nudge"]
    assert c.post(url, headers=flow["applicant_h"]).status_code == 200
    assert c.post(url, headers=flow["applicant_h"]).status_code == 409
    assert "Ứng viên hỏi về kết quả" in _titles_for(flow, flow["member_id"])


def test_waiting_reminder_runs_twice_a_week_one_notification_per_hr(flow, me):
    from app.services.response_time import remind_waiting_applications
    for days in (8, 9, 2):
        _set(flow, flow["application"](), applied_at=_now(days=-days))
    monday = _now()
    monday += timedelta(days=(0 - (monday + timedelta(hours=7)).weekday()) % 7)
    assert run(remind_waiting_applications(monday + timedelta(days=1))) == 0
    run(flow["db"].applications.update_many({}, {"$set": {"status": "new"}}))
    assert run(remind_waiting_applications(monday)) == 1
    notes = run(flow["db"].notifications.find({"recipient_user_id": flow["member_id"]}).to_list(None))
    assert len(notes) == 1 and "chờ quá 7 ngày" in notes[0]["title"]


def test_company_response_needs_enough_answers(flow, me):
    from app.services.response_time import company_response
    for i in range(4):
        _set(flow, flow["application"]("reviewing"), applied_at=_now(days=-10),
             status_history=[{"changed_by_user_id": flow["member_id"], "changed_at": _now(days=-8)}])
    assert run(company_response(flow["company"])) is None  # 4 answers: too few to say anything
    _set(flow, flow["application"](), applied_at=_now(days=-10))
    assert run(company_response(flow["company"])) == {"typical_days": 2, "response_rate": 80, "sample": 5}


@pytest.fixture
def can_apply(flow, me, monkeypatch):
    from app.routers import applicant_router

    async def features(_uid):
        return {"max_job_applies_per_day": 10}
    monkeypatch.setattr(applicant_router, "get_applicant_plan_features", features)
    monkeypatch.setattr(applicant_router, "score_cv", lambda cv, job: {"total_score": 50})
    monkeypatch.setattr(applicant_router, "_prepare_cv_for_scoring", lambda cv, job: cv)
    run(flow["db"].applicant_profiles.insert_one({"user_id": me, "deleted_at": None}))

    def cv(primary=False, **extra):
        oid = ObjectId()
        run(flow["db"].cvs.insert_one({"_id": oid, "owner_user_id": me, "is_primary": primary, "display_name": "CV của tôi",
                                       "filename": "cv.pdf", "file_url": "", "candidate_info": {"full_name": "Nguyễn Văn An"},
                                       "created_at": _now(), "deleted_at": None, **extra}))
        return str(oid)
    return cv


def test_apply_again_once_after_withdrawing(flow, can_apply):
    can_apply(primary=True)
    c, h = flow["_client"], flow["applicant_h"]
    apply = lambda: c.post(f"{API}/apply/jobs/{flow['job']}", json={}, headers=h)  # noqa: E731
    first = apply()
    assert first.status_code == 200, first.text
    app_id = _mine(flow)[0]["id"]
    assert apply().status_code == 400
    withdraw = lambda: c.post(f"{API}/apply/applications/{app_id}/withdraw", headers=h)  # noqa: E731
    assert withdraw().status_code == 200 and _mine(flow)[0]["can_reapply"] is True
    assert apply().status_code == 200
    rows = _mine(flow)
    assert len(rows) == 1 and rows[0]["id"] == app_id and rows[0]["status"] == "new"
    assert withdraw().status_code == 200 and _mine(flow)[0]["can_reapply"] is False
    assert apply().status_code == 400
    note = run(flow["db"].notifications.find_one({"title": "Hồ sơ ứng tuyển mới"}))
    assert note["payload"]["applicant_name"] == "Nguyễn Văn An"


# ---------------------------------------------------------------- CV library

def test_primary_cv_is_chosen_and_passed_on_when_deleted(flow, me, can_apply):
    first, second = can_apply(primary=True), can_apply()
    c, h = flow["_client"], flow["applicant_h"]
    assert c.put(f"{API}/apply/library/{second}/primary", headers=h).status_code == 200
    primary = lambda: [str(d["_id"]) for d in run(flow["db"].cvs.find({"is_primary": True, "deleted_at": None}).to_list(None))]  # noqa: E731
    assert primary() == [second]
    assert run(flow["db"].applicant_profiles.find_one({"user_id": me}))["primary_cv_document_id"] == second
    assert c.delete(f"{API}/apply/library/{second}", headers=h).status_code == 200
    assert primary() == [first]


def test_owner_answers_a_cv_warning_and_hr_sees_it(flow, can_apply):
    clean = can_apply()
    flagged = can_apply(primary=True, candidate_info={"full_name": "An", "fraud_analysis": {"detected": True}})
    c, h = flow["_client"], flow["applicant_h"]
    url = lambda cv: f"{API}/apply/library/{cv}/warning-reply"  # noqa: E731
    assert c.post(f"{API}/apply/jobs/{flow['job']}", json={}, headers=h).status_code == 200
    assert c.put(url(clean), json={"text": "không có gì"}, headers=h).status_code == 409
    assert c.put(url(flagged), json={"text": "Do mẫu Canva"}, headers=h).status_code == 200
    ranking = c.get(f"{API}/jobs/{flow['job']}/ranking", headers=flow["member_h"])
    assert ranking.status_code == 200, ranking.text
    assert "Do mẫu Canva" in ranking.text


# ---------------------------------------------------------------- interviews

def _round(flow, app_id, headers=None, **schedule):
    r = flow["_client"].post(f"{API}/interviews", headers=headers or flow["member_h"], json={
        "application_id": app_id, "scheduled_time": _now(days=2).isoformat(), "send_email": False, **schedule})
    assert r.status_code == 200, r.text
    return r.json()["id"]


def test_applicant_answers_a_round_and_moving_it_asks_again(flow, me, make_user):
    c, app_id = flow["_client"], flow["application"]("interview")
    guest_id, guest_h = make_user("hr_member", company_id=flow["company"])
    round_id = _round(flow, app_id, interviewers=[guest_id])
    assert "Lịch phỏng vấn mới" in _titles_for(flow, me)
    assert "Bạn được mời phỏng vấn ứng viên" in _titles_for(flow, guest_id)

    url = f"{API}/apply/interviews/{round_id}/respond"
    assert c.post(url, json={"status": "reschedule_requested"}, headers=flow["applicant_h"]).status_code == 400
    assert c.post(url, json={"status": "reschedule_requested", "note": "Chiều thứ 5"}, headers=flow["applicant_h"]).status_code == 200
    rounds = lambda: c.get(f"{API}/interviews/application/{app_id}", headers=flow["member_h"]).json()["data"]  # noqa: E731
    assert rounds()[0]["candidate_response"]["note"] == "Chiều thứ 5"
    assert "Ứng viên xin đổi lịch phỏng vấn" in _titles_for(flow, guest_id)

    assert c.patch(f"{API}/interviews/{round_id}", json={"scheduled_time": _now(days=3).isoformat()}, headers=flow["member_h"]).status_code == 200
    assert not rounds()[0].get("candidate_response")
    assert "Lịch phỏng vấn đã dời" in _titles_for(flow, me) and "Lịch phỏng vấn đã dời" in _titles_for(flow, guest_id)

    ics = c.get(f"{API}/apply/interviews/{round_id}/calendar.ics", headers=flow["applicant_h"])
    assert ics.status_code == 200 and b"BEGIN:VEVENT" in ics.content
    # the guest is on the panel, not on the job: opens the candidate, without contact details
    opened = c.get(f"{API}/interviews/{round_id}/candidate", headers=guest_h)
    assert opened.status_code == 200 and "an@example.com" not in opened.text
    assert c.get(f"{API}/interviews/{round_id}/candidate", headers=flow["other_h"]).status_code == 403

    assert flow["patch"](app_id, status="rejected", rejection_reason="x").status_code == 200
    assert "Vòng phỏng vấn đã hủy" in _titles_for(flow, guest_id)


def test_conflict_warning_for_the_interviewer_or_the_candidate(flow):
    a, b = flow["application"]("interview"), flow["application"]("interview")
    start = _now(days=2).replace(microsecond=0)
    _round(flow, a, scheduled_time=start.isoformat(), duration_minutes=60)
    ask = lambda when, app: flow["_client"].get(f"{API}/interviews/conflicts", headers=flow["member_h"], params={  # noqa: E731
        "start": when.isoformat(), "duration_minutes": 30, "application_id": app}).json()["data"]
    assert len(ask(start + timedelta(minutes=30), b)) == 1
    assert ask(start + timedelta(minutes=60), b) == []
    assert ask(start, a)[0]["same_candidate"] is True


def test_scorecards_stay_hidden_until_the_interviewer_sent_theirs(flow, make_user):
    c, app_id = flow["_client"], flow["application"]("interview")
    guest_id, guest_h = make_user("hr_member", company_id=flow["company"])
    round_id = _round(flow, app_id, interviewers=[flow["member_id"], guest_id])
    url = f"{API}/interviews/{round_id}/feedback"
    card = {"overall_rating": 4, "strengths": "Nắm chắc SQL", "recommendation": "hire"}
    assert c.post(url, json=card, headers=guest_h).status_code == 409  # not held yet
    run(flow["db"].interviews.update_one({"_id": ObjectId(round_id)}, {"$set": {"scheduled_time": _now(hours=-2)}}))
    sent = c.post(url, json=card, headers=guest_h)
    assert sent.status_code == 200, sent.text
    before = c.get(url, headers=flow["member_h"]).json()
    assert before["hidden_until_submitted"] and before["data"] == [] and before["submitted"] == 1
    assert c.post(url, json={**card, "overall_rating": 2}, headers=flow["member_h"]).status_code == 200
    assert c.post(url, json={**card, "overall_rating": 3}, headers=flow["member_h"]).status_code == 200  # corrects, no second one
    after = c.get(url, headers=flow["member_h"]).json()
    assert sorted(r["overall_rating"] for r in after["data"]) == [3, 4]
    assert c.get(url, headers=flow["other_h"]).status_code == 403


# ---------------------------------------------------------------- HR lists

def test_bulk_reject_reports_what_could_not_change(flow, mails):
    a, b, done = flow["application"](), flow["application"]("reviewing"), flow["application"]("hired")
    url, h = f"{API}/cv/applications/bulk-status", flow["member_h"]
    body = {"application_ids": [a, b, done], "status": "rejected"}
    assert flow["_client"].post(url, json=body, headers=h).status_code == 400  # reason missing
    r = flow["_client"].post(url, json={**body, "rejection_reason": "x", "candidate_message": "Cảm ơn bạn", "send_email": True}, headers=h).json()
    assert sorted(r["updated_ids"]) == sorted([a, b]) and [s["id"] for s in r["skipped"]] == [done]
    assert len(mails) == 2
    none = flow["_client"].post(url, json={**body, "rejection_reason": "x"}, headers=flow["other_h"]).json()
    assert none["updated_ids"] == []


def test_history_names_people_and_reasons(flow):
    app_id = flow["application"]("reviewing")
    flow["patch"](app_id, status="rejected", rejection_reason="thiếu Docker")
    data = flow["_client"].get(f"{API}/cv/applications/{app_id}/history", headers=flow["owner_h"]).json()["data"]
    assert data["rejection_reason"] == "thiếu Docker"
    assert (data["history"][-1]["by"], data["history"][-1]["reason"]) == ("Test hr_member", "thiếu Docker")


def test_cv_zip_has_readable_names_the_list_and_what_failed(flow, limits, monkeypatch):  # noqa: F811
    from app.services import cv_files

    async def load(url):
        if "gone" in url:
            raise RuntimeError("404")
        return b"%PDF-1.4 " + url.encode()
    monkeypatch.setattr(cv_files, "load", load)
    people = [("Nguyễn Văn An", 82.4, "new", "u/1"), ("Nguyễn Văn An", 70, "new", "u/2"),
              ("Lê Bình", 90, "rejected", "u/3"), ("Trần Chi", 60, "new", "u/gone")]
    ids = []
    for name, score, status, url in people:
        app_id = flow["application"](status)
        ids.append(app_id)
        _set(flow, app_id, cv_snapshot={"display_name": "CV của tôi", "filename": "cv.pdf", "file_url": url,
                                        "candidate_info": {"full_name": name}}, ai_score={"total_score": score})
    url, h = f"{API}/jobs/{flow['job']}/cvs/download", flow["member_h"]
    r = flow["_client"].post(url, json={}, headers=h)
    assert r.status_code == 200, r.text
    assert r.headers["X-Failed-Files"] == "1"
    names = set(zipfile.ZipFile(io.BytesIO(r.content)).namelist())
    assert names == {"01_NguyenVanAn_82.pdf", "02_NguyenVanAn_70.pdf", "TuChoi_LeBinh_90.pdf",
                     "Danh_sach_ung_vien.xlsx", "CV_KHONG_TAI_DUOC.txt"}
    one = flow["_client"].post(url, json={"application_ids": [ids[1]]}, headers=h)
    assert "02_NguyenVanAn_70.pdf" in zipfile.ZipFile(io.BytesIO(one.content)).namelist()  # rank of the whole list
    single = flow["_client"].get(f"{API}/cv/applications/{ids[0]}/file", headers=h)
    assert single.status_code == 200 and "NguyenVanAn_82.pdf" in single.headers["content-disposition"]
    assert flow["_client"].post(url, json={}, headers=flow["other_h"]).status_code == 403
    limits["can_export_analytics"] = False
    assert flow["_client"].post(url, json={}, headers=h).status_code == 403


def test_owner_exports_every_candidate_of_the_company(flow, limits):  # noqa: F811
    flow["application"]()
    flow["application"]("rejected")
    url = f"{API}/companies/export/candidates"
    assert flow["_client"].get(url, headers=flow["member_h"]).status_code == 403
    r = flow["_client"].get(url, headers=flow["owner_h"])
    assert r.status_code == 200, r.text
    sheet = load_workbook(io.BytesIO(r.content)).active
    cells = [c.value for row in sheet.iter_rows() for c in row]
    assert cells.count("Backend") == 2 and cells.count("Tin tuyển dụng") == 1


def test_ranking_shows_who_waits_and_messages_count(flow):
    app_id = flow["application"]()
    _set(flow, app_id, applied_at=_now(days=-9), messages=[{"id": "1", "from": "applicant", "text": "bí mật", "at": _now(), "read_at": None}])
    r = flow["_client"].get(f"{API}/jobs/{flow['job']}/ranking", headers=flow["member_h"])
    assert '"waiting_days":9' in r.text and '"unread_messages":1' in r.text and "bí mật" not in r.text
    _full_job(flow)
    jobs = flow["_client"].get(f"{API}/jobs", headers=flow["member_h"])
    assert '"waiting_applications":1' in jobs.text, jobs.text[:500]


# ---------------------------------------------------------------- invitations

def test_invitation_answer_opens_and_closes_the_contact(hunt, client, db):  # noqa: F811
    h = hunt
    uid, applicant_h = h["seeker"](["Python"])
    job = h["job"]()
    h["discover"](job)
    invite = {"applicant_user_id": uid, "job_id": job, "message": "Bên mình cần bạn"}
    assert client.post(f"{API}/cv/talent-pool/invite", json=invite, headers=h["owner_h"]).status_code == 200
    mine = client.get(f"{API}/apply/invitations", headers=applicant_h).json()["data"]
    assert (mine[0]["message"], mine[0]["company_name"], mine[0]["response"]) == ("Bên mình cần bạn", "Acme", None)

    saved = lambda: client.get(f"{API}/cv/talent-pool/bookmarked", headers=h["owner_h"]).json()[0]  # noqa: E731
    assert saved()["email"] is None and saved()["match"]["total_score"] is not None
    url = f"{API}/apply/invitations/{job}/respond"
    assert client.post(url, json={"action": "allow_contact", "share_cv": True}, headers=applicant_h).status_code == 200
    row = saved()
    assert row["phone"] == "0900000000" and row["shared_cv"] and row["contact_allowed"] is True
    assert client.post(url, json={"action": "decline"}, headers=applicant_h).status_code == 200
    row = saved()
    assert row["email"] is None and row["phone"] is None and row["shared_cv"] is None
    _, other_h = h["seeker"](["Go"])
    assert client.post(url, json={"action": "decline"}, headers=other_h).status_code == 404


def test_unanswered_invitation_may_be_sent_again_after_two_weeks(hunt, client, db):  # noqa: F811
    h = hunt
    uid, applicant_h = h["seeker"](["Python"])
    job = h["job"]()
    invite = lambda: client.post(f"{API}/cv/talent-pool/invite", json={"applicant_user_id": uid, "job_id": job}, headers=h["owner_h"])  # noqa: E731
    assert invite().status_code == 200 and invite().status_code == 409
    run(db.talent_pools.update_one({"applicant_user_id": uid}, {"$set": {"invitations.0.invited_at": _now(days=-15)}}))
    assert invite().status_code == 200
    run(db.talent_pools.update_one({"applicant_user_id": uid}, {"$set": {"invitations.0.invited_at": _now(days=-15)}}))
    client.post(f"{API}/apply/invitations/{job}/respond", json={"action": "decline"}, headers=applicant_h)
    assert invite().status_code == 409  # said no


# ---------------------------------------------------------------- admin

def test_tickets_and_reports_reach_admins_and_the_answer_comes_back(flow, me, make_user):
    c, h = flow["_client"], flow["applicant_h"]
    admin_id, admin_h = make_user("admin")
    r = c.post(f"{API}/system/support-tickets", headers=h, json={
        "full_name": "An", "email": "an@example.com", "category": "tech_bug", "subject": "Không tải được CV", "description": "Bấm nút không có gì xảy ra"})
    assert r.status_code == 200, r.text
    assert "Yêu cầu hỗ trợ mới" in _titles_for(flow, admin_id)
    ticket = c.get(f"{API}/system/support-tickets/mine", headers=h).json()["data"][0]
    done = c.patch(f"{API}/admin/support-tickets/{ticket['id']}/resolve", headers=admin_h,
                   json={"status": "resolved", "reply_message": "Đã sửa", "admin_notes": "khách khó tính"})
    assert done.status_code == 200, done.text
    mine = c.get(f"{API}/system/support-tickets/mine", headers=h)
    assert mine.json()["data"][0]["reply_message"] == "Đã sửa" and "khó tính" not in mine.text
    assert "Yêu cầu hỗ trợ có phản hồi" in _titles_for(flow, me)


def test_suspending_a_job_tells_hr_why(flow, make_user):
    _, admin_h = make_user("admin")
    c = flow["_client"]
    assert c.patch(f"{API}/admin/moderation/jobs/{flow['job']}/suspend", json={"reason": "Thu phí ứng viên"}, headers=admin_h).status_code == 200
    note = run(flow["db"].notifications.find_one({"recipient_user_id": flow["member_id"]}))
    assert "Thu phí ứng viên" in note["message"]
    assert c.patch(f"{API}/admin/moderation/jobs/{flow['job']}/unlock", headers=admin_h).status_code == 200
    assert run(flow["db"].jobs.find_one({}))["suspend_reason"] is None


def test_admin_reads_orders_and_revenue(flow, make_user):
    _, admin_h = make_user("admin")
    base = {"owner_type": "company", "owner_id": flow["company"], "order_type": "topup", "currency": "VND"}
    run(flow["db"].orders.insert_many([
        {**base, "code": "CVR00000001", "status": "paid", "amount": 100000, "paid_at": _now(), "created_at": _now()},
        {**base, "code": "CVR00000002", "status": "paid", "amount": 50000, "paid_at": _now(days=-70), "created_at": _now(days=-70)},
        {**base, "code": "CVR00000003", "status": "pending", "amount": 70000, "created_at": _now(hours=-1), "expires_at": _now(minutes=-45)}]))
    c = flow["_client"]
    assert c.get(f"{API}/admin/orders", headers=flow["owner_h"]).status_code == 403
    body = c.get(f"{API}/admin/orders", headers=admin_h).json()
    assert body["summary"]["all_time"] == {"amount": 150000, "count": 2}
    assert body["summary"]["this_month"]["amount"] == 100000 and body["data"][0]["owner_name"] == "Acme"
    assert c.get(f"{API}/admin/orders?status=expired", headers=admin_h).json()["total"] == 1
    assert c.get(f"{API}/admin/orders?status=pending", headers=admin_h).json()["total"] == 0


def test_deleted_account_leaves_no_messages(flow, me):
    from app.services.domain.auth_service import AuthService
    app_id = flow["application"]("interview")
    _set(flow, app_id, messages=[{"id": "1", "from": "applicant", "text": "SĐT em 0900", "at": _now(), "read_at": None}])
    db = flow["db"]
    run(db.notifications.insert_many([{"sender_id": me, "message": "Tên em: xin đổi lịch"}, {"sender_id": "someone-else", "message": "x"}]))
    run(AuthService.anonymize_applications(me))
    assert run(db.notifications.count_documents({"sender_id": me})) == 0
    assert run(db.notifications.count_documents({"sender_id": "someone-else"})) == 1
    assert "messages" not in _app(flow, app_id)
