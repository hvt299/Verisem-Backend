"""Backlog items that needed no decision (31/12/2026): the four small bugs, H5-H9, U5, U7, U8, B4."""
import io
import json
import zipfile
from datetime import datetime, timedelta, timezone

import pytest
from bson import ObjectId

from tests.conftest import run
from tests.test_backlog_group_2_3 import _now, _payload, company, outbox, posting  # noqa: F401

API = "/api/v1"


@pytest.fixture
def member(make_user, company):  # noqa: F811
    uid, h = make_user("hr_member", company_id=company["id"], email="hr@acme.vn", full_name="Bình")
    return {"id": uid, "h": h}


@pytest.fixture
def job(db, company, member):  # noqa: F811
    jid = ObjectId()
    run(db.jobs.insert_one({"_id": jid, "title": "Backend", "company_id": company["id"], "status": "open", "deleted_at": None,
                            "assigned_hr_ids": [member["id"]], "work_mode": "Office", "salary": {"min_salary": 10_000_000, "max_salary": 15_000_000},
                            "created_at": _now(days=-3)}))
    return str(jid)


@pytest.fixture
def an(make_user, db):
    uid, h = make_user("applicant", email="an@example.com", full_name="Nguyễn Văn An")
    run(db.applicant_profiles.insert_one({"user_id": uid, "is_searchable": True, "deleted_at": None}))
    return {"id": uid, "h": h}


def _apply(db, company, job, user_id=None, status="new", **extra):  # noqa: F811
    return str(run(db.applications.insert_one({
        "job_id": job, "company_id": company["id"], "applicant_user_id": user_id, "status": status, "source": "applicant_apply",
        "applied_at": _now(days=-1), "deleted_at": None, "status_history": [], "applicant_anonymized_at": None,
        "cv_snapshot": {"candidate_info": {"full_name": "Nguyễn Văn An", "email": "an@example.com"}, "cv_document_id": str(ObjectId())},
        **extra})).inserted_id)


def _app(db, app_id):
    return run(db.applications.find_one({"_id": ObjectId(app_id)}))


def _notes(db, user_id):
    return [n["title"] for n in run(db.notifications.find({"recipient_user_id": user_id}).to_list(None))]


# ---------------------------------------------------------------- small bugs

def test_heatmap_uses_vietnam_time(db, company, job, monkeypatch):  # noqa: F811
    from app.services.analytics_service import AnalyticsService
    from app.services.domain.subscription_service import SubscriptionService

    async def paid(*_a):
        return {}, {"status": "active"}
    monkeypatch.setattr(SubscriptionService, "get_current_plan", staticmethod(paid))
    sunday = datetime.now(timezone.utc).replace(hour=20, minute=0, second=0, microsecond=0) - timedelta(days=2)
    while sunday.weekday() != 6:
        sunday -= timedelta(days=1)
    _apply(db, company, job)
    run(db.applications.update_many({}, {"$set": {"applied_at": sunday}}))  # 20:00 UTC on Sunday = 03:00 on Monday here
    result = run(AnalyticsService.get_company_pro_analytics(company["id"], 30))
    filled = [c for c in _find(result, "apply_time_heatmap") if c["value"]]
    assert filled == [{"day": "T2", "shift": "Đêm (0-6h)", "value": 1}]
    assert len(_find(result, "apply_time_heatmap")) == 28


def _find(data, key):
    if isinstance(data, dict):
        return data[key] if key in data else next((v for v in (_find(x, key) for x in data.values()) if v is not None), None)
    return None


def test_pool_shows_more_than_500_cvs(client, db, company):  # noqa: F811
    run(db.cvs.insert_many([{"company_id": company["id"], "uploaded_by_user_id": company["owner_id"], "deleted_at": None,
                             "candidate_info": {"email": f"u{i}@x.vn"}, "created_at": _now(minutes=-i)} for i in range(520)]))
    assert len(client.get(f"{API}/cv/pool", headers=company["h"]).json()) == 520


def test_answers_are_exported_and_shown_to_the_applicant(client, db, company, job, an):  # noqa: F811
    from app.services import candidate_export as ce
    answers = [{"question": "Có bằng B2?", "kind": "yes_no", "answer": "yes"}, {"question": "Khi nào đi làm?", "kind": "text", "answer": "Tháng 2"}]
    app_id = _apply(db, company, job, an["id"], screening_answers=answers)
    ranked, _ = ce.build_rows([_app(db, app_id)], {})
    assert dict(zip(ce.HEADERS, ranked[0]))["Câu trả lời khi nộp đơn"] == "Có bằng B2?: Có\nKhi nào đi làm?: Tháng 2"
    assert len(ranked[0]) == len(ce.HEADERS)
    assert client.get(f"{API}/apply/my-applications", headers=an["h"]).json()[0]["screening_answers"] == answers


def test_unanswered_cv_versions_are_dropped_after_a_week(db, company, monkeypatch):  # noqa: F811
    from app.services import cv_versions
    deleted = []

    async def delete(url):
        deleted.append(url)
    monkeypatch.setattr(cv_versions, "delete_file_from_cloudinary", delete)
    for days, name in ((8, "old"), (2, "new")):
        run(db.cvs.insert_one({"company_id": company["id"], "pending_replace_of": "x", "file_url": name, "raw_text": "t", "deleted_at": _now(days=-days)}))
    assert run(cv_versions.drop_unanswered()) == 1 and deleted == ["old"]
    assert run(cv_versions.drop_unanswered()) == 0


def test_saved_lists_hide_internal_fields(client, db, company, an):  # noqa: F811
    run(db.companies.update_one({"_id": ObjectId(company["id"])}, {"$set": {"license_file_url": "secret", "credits_remaining": 5,
                                                                            "hr_workspace": {"offer_approval": True}}}))
    run(db.saved_companies.insert_one({"applicant_user_id": an["id"], "company_id": company["id"], "deleted_at": None}))
    row = client.get(f"{API}/apply/saved-companies/list", headers=an["h"]).json()["data"][0]
    assert row["name"] == "Acme" and not {"license_file_url", "credits_remaining", "hr_workspace"} & set(row)
    assert "hr_workspace" not in client.get(f"{API}/companies/settings", headers=company["h"]).json()
    assert all("hr_workspace" not in c for c in client.get(f"{API}/companies/public/list").json())


# ---------------------------------------------------------------- H7

def _token(outbox, index=-1):  # noqa: F811
    return outbox[index]["html"].split("token=")[1].split('"')[0]


def test_invitation_is_listed_resent_and_revoked(client, db, company, member, outbox, an):  # noqa: F811
    base = f"{API}/companies/workspace/invitations"
    assert client.post(f"{API}/companies/invite", json={"email": "an@example.com"}, headers=company["h"]).status_code == 200
    first = _token(outbox)
    row = client.get(base, headers=company["h"]).json()["data"][0]
    assert row["email"] == "an@example.com" and row["times_sent"] == 1 and not row["expired"]
    assert client.get(base, headers=member["h"]).status_code == 403

    owner_id = run(db.companies.find_one({})).get("owner_user_id")
    run(db.companies.update_one({}, {"$set": {"owner_user_id": str(ObjectId())}}))  # the same rule as the first invitation
    assert client.post(f"{base}/{row['id']}/resend", headers=company["h"]).status_code == 403
    run(db.companies.update_one({}, {"$set": {"owner_user_id": owner_id}}))
    assert client.post(f"{base}/{row['id']}/resend", headers=company["h"]).status_code == 200
    rows = client.get(base, headers=company["h"]).json()["data"]
    assert len(rows) == 1 and rows[0]["id"] == row["id"] and rows[0]["times_sent"] == 2
    preview = client.post(f"{API}/companies/invite/preview", json={"token": first}, headers=an["h"]).json()
    assert preview["state"] == "accept"  # the first e-mail still works

    assert client.delete(f"{base}/{row['id']}", headers=company["h"]).status_code == 200
    assert client.post(f"{API}/companies/invite/preview", json={"token": first}, headers=an["h"]).json()["state"] == "blocked"
    assert client.post(f"{API}/companies/invite/accept", json={"token": first}, headers=an["h"]).status_code == 409
    assert client.post(f"{base}/{row['id']}/resend", headers=company["h"]).status_code == 404


def test_accepting_removes_it_from_the_list_and_a_revoked_link_cannot_register(client, db, company, outbox, an, monkeypatch):  # noqa: F811
    from app.services.domain import auth_service

    async def human(_token):
        return True
    monkeypatch.setattr(auth_service, "verify_turnstile", human)
    base = f"{API}/companies/workspace/invitations"
    client.post(f"{API}/companies/invite", json={"email": "an@example.com"}, headers=company["h"])
    token = _token(outbox)
    assert client.post(f"{API}/companies/invite/accept", json={"token": token}, headers=an["h"]).status_code == 200
    assert client.get(base, headers=company["h"]).json()["data"] == []
    assert "Thành viên mới" in _notes(db, company["owner_id"])

    def register(email):
        return client.post(f"{API}/auth/register", json={
            "email": email, "password": "Abcd@1234", "full_name": "Lê Thị Chi", "role": "hr_member", "invite_token": _token(outbox),
            "terms_accepted": True, "privacy_accepted": True}, headers={"Cookie": ""})
    client.post(f"{API}/companies/invite", json={"email": "chi@example.com"}, headers=company["h"])
    entry = client.get(base, headers=company["h"]).json()["data"][0]["id"]
    client.delete(f"{base}/{entry}", headers=company["h"])
    assert register("chi@example.com").status_code == 400
    client.post(f"{API}/companies/invite", json={"email": "chi@example.com"}, headers=company["h"])
    assert register("chi@example.com").status_code == 201
    assert client.get(base, headers=company["h"]).json()["data"] == []


# ---------------------------------------------------------------- H6

def test_message_templates(client, company, member):  # noqa: F811
    url = f"{API}/companies/workspace"
    body = {"name": "Từ chối lịch sự", "kind": "rejected", "body": "Chào {ten}, cảm ơn bạn."}
    tid = client.post(f"{url}/templates", json=body, headers=member["h"]).json()["id"]
    assert client.post(f"{url}/templates", json={**body, "name": " từ chối lịch sự"}, headers=company["h"]).status_code == 409
    assert client.post(f"{url}/templates", json={**body, "name": " "}, headers=company["h"]).status_code == 422
    other = client.post(f"{url}/templates", json={**body, "name": "Mẫu của Owner"}, headers=company["h"]).json()["id"]
    assert client.put(f"{url}/templates/{other}", json=body, headers=member["h"]).status_code == 409  # same name as the first
    assert client.put(f"{url}/templates/{other}", json={**body, "name": "Khác"}, headers=member["h"]).status_code == 403
    assert client.put(f"{url}/templates/{tid}", json={**body, "body": "Mới"}, headers=company["h"]).status_code == 200
    rows = client.get(url, headers=member["h"]).json()["data"]["message_templates"]
    assert [(t["name"], t["body"], t["can_change"]) for t in rows] == [
        ("Mẫu của Owner", body["body"], False), ("Từ chối lịch sự", "Mới", True)]
    assert client.delete(f"{url}/templates/{other}", headers=member["h"]).status_code == 403
    assert client.delete(f"{url}/templates/{other}", headers=company["h"]).status_code == 200


# ---------------------------------------------------------------- H8

def test_do_not_contact_label(client, db, company, member, job, an, outbox):  # noqa: F811
    _apply(db, company, job, an["id"])
    url = f"{API}/cv/pool/do-not-contact"
    key = client.get(f"{API}/cv/pool", headers=company["h"]).json()[0]["pool_key"]
    assert client.post(url, json={"pool_key": key, "reason": " "}, headers=company["h"]).status_code == 400
    entry = client.post(url, json={"pool_key": key, "reason": "Đã yêu cầu ngừng liên hệ"}, headers=company["h"]).json()["id"]
    assert client.post(url, json={"applicant_user_id": an["id"], "reason": "x"}, headers=member["h"]).status_code == 409

    label = client.get(f"{API}/cv/pool", headers=member["h"]).json()[0]["do_not_contact"]
    assert label["reason"] == "Đã yêu cầu ngừng liên hệ" and label["can_remove"] is False
    assert client.get(f"{API}/jobs/{job}/ranking", headers=company["h"]).json()["leaderboard"][0]["do_not_contact"]["id"] == entry

    second = str(run(db.jobs.insert_one({"title": "Data", "company_id": company["id"], "status": "open", "deleted_at": None,
                                         "assigned_hr_ids": [member["id"]]})).inserted_id)
    invite = {"applicant_user_id": an["id"], "job_id": second}
    r = client.post(f"{API}/cv/talent-pool/invite", json=invite, headers=member["h"])
    assert r.status_code == 409 and "Đã yêu cầu ngừng liên hệ" in r.json()["detail"]
    assert client.post(f"{API}/cv/talent-pool/invite", json={**invite, "contact_anyway": True}, headers=member["h"]).status_code == 200

    assert client.delete(f"{url}/{entry}", headers=member["h"]).status_code == 403
    assert client.delete(f"{url}/{entry}", headers=company["h"]).status_code == 200
    assert client.get(f"{API}/cv/pool", headers=member["h"]).json()[0]["do_not_contact"] is None


def test_deleting_the_account_forgets_labels_and_invitations(client, db, company, job, an, outbox):  # noqa: F811
    _apply(db, company, job, an["id"])
    client.post(f"{API}/cv/pool/do-not-contact", json={"pool_key": f"u:{an['id']}", "reason": "x"}, headers=company["h"])
    client.post(f"{API}/companies/invite", json={"email": "an@example.com"}, headers=company["h"])
    assert client.delete(f"{API}/auth/me/anonymize", headers=an["h"]).status_code == 200
    assert "an@example.com" not in str(run(db.companies.find_one({}))["hr_workspace"])


# ---------------------------------------------------------------- H9

def test_onboarding_result(client, db, company, member, job):  # noqa: F811
    app_id = _apply(db, company, job, status="offered")
    url = f"{API}/cv/applications/{app_id}/onboarding"
    assert client.post(url, json={"result": "started"}, headers=member["h"]).status_code == 409
    client.patch(f"{API}/cv/applications/{app_id}", json={"status": "hired"}, headers=member["h"])
    assert client.post(url, json={"result": "no_show", "note": "Nhận việc khác"}, headers=member["h"]).status_code == 200
    assert _app(db, app_id)["onboarding"]["result"] == "no_show"
    assert client.post(url, json={"result": None}, headers=member["h"]).status_code == 200
    assert "onboarding" not in _app(db, app_id)
    client.post(url, json={"result": "started"}, headers=member["h"])
    client.patch(f"{API}/cv/applications/{app_id}", json={"status": "reviewing"}, headers=company["h"])  # the Owner reopens
    assert "onboarding" not in _app(db, app_id)


# ---------------------------------------------------------------- H5

OFFER = {"offered_salary": 20_000_000, "note": "Thử việc 2 tháng"}


def test_owner_approves_an_offer(client, db, company, member, job, an, outbox):  # noqa: F811
    app_id = _apply(db, company, job, an["id"], status="interview")
    rule = f"{API}/companies/workspace/offer-approval"
    assert client.put(rule, json={"enabled": True}, headers=member["h"]).status_code == 403
    assert client.put(rule, json={"enabled": True}, headers=company["h"]).status_code == 200
    move = {"status": "offered", "send_email": True, "candidate_message": "Mừng bạn"}
    assert client.patch(f"{API}/cv/applications/{app_id}", json=move, headers=member["h"]).status_code == 409  # no content
    r = client.patch(f"{API}/cv/applications/{app_id}", json={**move, "offer": OFFER}, headers=member["h"])
    assert r.json()["pending_approval"] and _app(db, app_id)["status"] == "interview"
    assert outbox == [] and _notes(db, an["id"]) == [] and "Đề nghị nhận việc chờ duyệt" in _notes(db, company["owner_id"])
    mine = client.get(f"{API}/apply/my-applications", headers=an["h"]).json()[0]
    assert "offer_request" not in mine

    decide = f"{API}/cv/applications/{app_id}/offer-approval"
    assert client.post(decide, json={"approve": True}, headers=member["h"]).status_code == 403
    assert client.post(decide, json={"approve": False}, headers=company["h"]).status_code == 400
    assert client.post(decide, json={"approve": False, "reason": "Lương cao"}, headers=company["h"]).status_code == 200
    assert _app(db, app_id)["offer_request"]["reason"] == "Lương cao" and "Đề nghị cần sửa lại" in _notes(db, member["id"])
    assert client.post(decide, json={"approve": True}, headers=company["h"]).status_code == 409

    client.patch(f"{API}/cv/applications/{app_id}", json={**move, "offer": OFFER}, headers=member["h"])
    assert client.post(decide, json={"approve": True}, headers=company["h"]).status_code == 200
    done = _app(db, app_id)
    assert done["status"] == "offered" and done["offer_detail"]["offered_salary"] == 20_000_000 and "offer_request" not in done
    assert [m["to"] for m in outbox] == ["an@example.com"] and "Đề nghị đã được duyệt" in _notes(db, member["id"])

    # a corrected offer goes through the Owner again; the one already sent stays valid meanwhile
    r = client.post(f"{API}/cv/applications/{app_id}/offer", json={**OFFER, "offered_salary": 22_000_000}, headers=member["h"])
    assert r.json()["pending_approval"] and _app(db, app_id)["offer_detail"]["offered_salary"] == 20_000_000
    client.post(decide, json={"approve": True}, headers=company["h"])
    assert _app(db, app_id)["offer_detail"]["offered_salary"] == 22_000_000


def test_offer_waiting_when_it_can_no_longer_be_sent(client, db, company, member, job, an):  # noqa: F811
    app_id = _apply(db, company, job, an["id"], status="interview")
    client.put(f"{API}/companies/workspace/offer-approval", json={"enabled": True}, headers=company["h"])
    client.patch(f"{API}/cv/applications/{app_id}", json={"status": "offered", "offer": {**OFFER, "respond_by": _now(days=2).isoformat()}},
                 headers=member["h"])
    run(db.applications.update_one({}, {"$set": {"offer_request.offer.respond_by": _now(days=-1)}}))
    decide = f"{API}/cv/applications/{app_id}/offer-approval"
    assert client.post(decide, json={"approve": True}, headers=company["h"]).status_code == 400
    assert _app(db, app_id)["offer_request"]["status"] == "pending"  # the Owner can still return it
    assert client.post(f"{API}/apply/applications/{app_id}/withdraw", headers=an["h"]).status_code == 200
    assert "offer_request" not in _app(db, app_id)


def test_no_approval_without_the_rule_or_for_the_owner(client, db, company, member, job):  # noqa: F811
    first, second = (_apply(db, company, job, status="interview") for _ in range(2))
    assert client.patch(f"{API}/cv/applications/{first}", json={"status": "offered", "offer": OFFER}, headers=member["h"]).status_code == 200
    assert _app(db, first)["status"] == "offered"
    client.put(f"{API}/companies/workspace/offer-approval", json={"enabled": True}, headers=company["h"])
    client.patch(f"{API}/cv/applications/{second}", json={"status": "offered", "offer": OFFER}, headers=company["h"])
    assert _app(db, second)["status"] == "offered"


# ---------------------------------------------------------------- U5, U7

def test_saved_jobs_closing_soon(client, db, company, job, an, outbox):  # noqa: F811
    from app.services.saved_job_reminders import remind_saved_jobs
    run(db.jobs.update_one({"_id": ObjectId(job)}, {"$set": {"deadline": _now(days=5)}}))
    run(db.saved_jobs.insert_one({"user_id": an["id"], "job_id": job, "deleted_at": None}))
    assert run(remind_saved_jobs()) == 0
    run(db.jobs.update_one({"_id": ObjectId(job)}, {"$set": {"deadline": _now(days=1)}}))
    assert run(remind_saved_jobs()) == 1 and run(remind_saved_jobs()) == 0
    assert len(outbox) == 1 and "Backend" in outbox[0]["html"] and _notes(db, an["id"]) == ["Việc đã lưu sắp hết hạn"]

    run(db.jobs.update_one({"_id": ObjectId(job)}, {"$set": {"deadline": _now(days=2, hours=-1)}}))  # moved: told again
    client.patch(f"{API}/auth/profile", json={"email_prefs": {"saved_jobs": False}}, headers=an["h"])
    assert run(remind_saved_jobs()) == 1 and len(outbox) == 1  # in the app only
    run(db.saved_jobs.update_many({}, {"$unset": {"reminded_for": ""}}))
    _apply(db, company, job, an["id"])
    assert run(remind_saved_jobs()) == 0


def test_applicants_hear_of_a_changed_job(client, db, company, posting, an, make_user, outbox):  # noqa: F811
    from app.routers import job_router
    body = _payload(company["id"], salary={"min_salary": 10_000_000, "max_salary": 15_000_000, "currency": "VND"},
                    location={"province_name": "Hà Nội"})
    jid = client.post(f"{API}/jobs/", json=body, headers=company["h"]).json()["job_id"]
    _apply(db, company, jid, an["id"])
    gone, _ = make_user("applicant", email="gone@example.com")
    _apply(db, company, jid, gone, status="rejected")

    async def features(_company):
        return {"max_job_edits": 5, "max_active_jobs": 50, "max_rescores_per_job": 0, "can_customize_ai_weights": True}
    job_router_features = job_router.get_company_plan_features
    job_router.get_company_plan_features = features
    try:
        r = client.put(f"{API}/jobs/{jid}", json={**body, "description": "Mô tả khác"}, headers=company["h"])
        assert r.status_code == 200 and "Đã báo thay đổi" not in r.json()["message"] and outbox == []
        r = client.put(f"{API}/jobs/{jid}", json={**body, "work_mode": "Remote", "salary": None}, headers=company["h"])
    finally:
        job_router.get_company_plan_features = job_router_features
    assert "Đã báo thay đổi cho 1 ứng viên" in r.json()["message"]
    assert [m["to"] for m in outbox] == ["an@example.com"]
    note = run(db.notifications.find_one({"recipient_user_id": an["id"]}))
    assert "Lương: 10.000.000 - 15.000.000 VND → Thỏa thuận" in note["message"] and "Tại văn phòng → Từ xa" in note["message"]
    assert "Địa điểm" not in note["message"]


# ---------------------------------------------------------------- U8

def _set_password(db, user_id):
    from app.core.security import get_password_hash
    run(db.users.update_one({"_id": ObjectId(user_id)}, {"$set": {"hashed_password": get_password_hash("Abcd@1234")}}))


def test_change_email(client, db, an, make_user, outbox):  # noqa: F811
    _set_password(db, an["id"])
    make_user("applicant", email="taken@example.com")

    def ask(email, password="Abcd@1234"):
        return client.post(f"{API}/auth/me/email", json={"new_email": email, "password": password}, headers=an["h"])
    assert ask("new@example.com", "sai").status_code == 400
    assert ask("taken@example.com").status_code == 409
    assert ask("new@example.com").status_code == 200 and outbox[0]["to"] == "new@example.com"
    assert run(db.users.find_one({"_id": ObjectId(an["id"])}))["email"] == "an@example.com"  # not yet
    token = _token(outbox)
    assert client.post(f"{API}/auth/confirm-email-change", json={"token": token}).status_code == 200
    assert run(db.users.find_one({"_id": ObjectId(an["id"])}))["email"] == "new@example.com"
    assert outbox[-1]["to"] == "an@example.com"  # the old address is told
    assert client.get(f"{API}/auth/me", headers=an["h"]).status_code == 401  # every session ends
    assert client.post(f"{API}/auth/confirm-email-change", json={"token": token}).status_code == 400  # once


def test_download_my_data(client, db, company, job, an, monkeypatch):  # noqa: F811
    from app.services import cv_files

    async def load(url):
        if url == "lost":
            raise RuntimeError("gone")
        return b"%PDF-1.4"
    monkeypatch.setattr(cv_files, "load", load)
    _set_password(db, an["id"])
    for name, url in (("cv một.pdf", "a"), ("../../x.pdf", "lost")):
        run(db.cvs.insert_one({"owner_user_id": an["id"], "filename": name, "file_url": url, "deleted_at": None, "cv_vector_ref": [0.1]}))
    _apply(db, company, job, an["id"], pool_note="ghi chú nội bộ", notes=["kín"], offer_request={"status": "pending"},
           messages=[{"id": "1", "from": "hr", "user_id": company["owner_id"], "text": "Chào", "at": _now()}])
    r = client.get(f"{API}/auth/me/data", headers=an["h"])
    assert r.status_code == 200 and r.headers["content-type"] == "application/zip"
    archive = zipfile.ZipFile(io.BytesIO(r.content))
    assert sorted(archive.namelist()) == ["cv/01_cv một.pdf", "du-lieu.json"]
    text = archive.read("du-lieu.json").decode()
    data = json.loads(text)
    assert data["account"]["email"] == "an@example.com" and data["files_not_included"] == ["cv/02_.._.._x.pdf"]
    assert data["applications"][0]["company_name"] == "Acme" and data["applications"][0]["messages"][0]["from"] == "employer"
    for secret in ("hashed_password", "ghi chú nội bộ", "kín", "offer_request", "cv_vector_ref", company["owner_id"]):
        assert secret not in text


def test_hr_downloads_only_the_account(client, company, member):  # noqa: F811
    r = client.get(f"{API}/auth/me/data", headers=member["h"])
    data = json.loads(zipfile.ZipFile(io.BytesIO(r.content)).read("du-lieu.json"))
    assert data["account"]["email"] == "hr@acme.vn" and "applications" not in data


def test_email_choices(client, db, company, job, an, outbox):  # noqa: F811
    prefs = client.get(f"{API}/auth/profile", headers=an["h"]).json()["email_prefs"]
    assert set(prefs.values()) == {True}
    app_id = _apply(db, company, job, an["id"], status="interview")
    assert client.patch(f"{API}/auth/profile", json={"email_prefs": {"khac": False}}, headers=an["h"]).status_code == 422
    client.patch(f"{API}/auth/profile", json={"email_prefs": {"messages": False}}, headers=an["h"])
    client.post(f"{API}/cv/applications/{app_id}/messages", json={"text": "Chào"}, headers=company["h"])
    assert outbox == [] and _notes(db, an["id"])
    client.patch(f"{API}/cv/applications/{app_id}", json={"status": "rejected", "rejection_reason": "x", "send_email": True}, headers=company["h"])
    assert len(outbox) == 1  # a result is always sent


# ---------------------------------------------------------------- B4

def test_sitemap_and_untracked_job(client, db, company, job):  # noqa: F811
    run(db.jobs.insert_one({"title": "Đóng", "company_id": company["id"], "status": "closed", "deleted_at": None}))
    run(db.blog_posts.insert_many([{"slug": "a", "is_published": True, "deleted_at": None}, {"slug": "b", "is_published": False, "deleted_at": None}]))
    data = client.get(f"{API}/system/sitemap").json()["data"]
    assert [j["id"] for j in data["jobs"]] == [job] and [c["id"] for c in data["companies"]] == [company["id"]]
    assert [p["id"] for p in data["posts"]] == ["a"]
    run(db.jobs.update_one({"_id": ObjectId(job)}, {"$set": _payload(company["id"])}))
    assert client.get(f"{API}/jobs/public/{job}", params={"track": False}).status_code == 200
    assert not run(db.jobs.find_one({"_id": ObjectId(job)})).get("view_count")


# ---------------------------------------------------------------- what the first round left open

def _job(db, job_id):
    return run(db.jobs.find_one({"_id": ObjectId(job_id)}))


@pytest.fixture
def draft(client, db, company, member, posting, an):  # noqa: F811
    """A member's new job, in a company where the Owner posts them; `an` follows the company."""
    run(db.saved_companies.insert_one({"applicant_user_id": an["id"], "company_id": company["id"], "deleted_at": None}))
    rule = f"{API}/companies/workspace/job-approval"
    assert client.put(rule, json={"enabled": True}, headers=member["h"]).status_code == 403
    assert client.put(rule, json={"enabled": True}, headers=company["h"]).status_code == 200
    r = client.post(f"{API}/jobs", json=_payload(company["id"]), headers=member["h"])
    assert r.json()["pending_approval"], r.text
    return r.json()["job_id"]


def test_owner_posts_a_members_job(client, db, company, member, draft, an):  # noqa: F811
    url = f"{API}/jobs/{draft}"
    assert _job(db, draft)["status"] == "draft" and "Tin tuyển dụng chờ duyệt" in _notes(db, company["owner_id"])
    assert _notes(db, an["id"]) == [] and client.get(f"{API}/jobs/public/{draft}").status_code == 404
    assert client.get(f"{API}/jobs/public/list").json()["total"] == 0
    assert client.get(f"{API}/jobs/quota/active", headers=company["h"]).json()["active_jobs"] == 0
    # the member cannot post it by "opening" it, and there is nothing to close
    r = client.patch(f"{url}/status", json={"status": "open"}, headers=member["h"])
    assert r.json()["job_status"] == "draft" and _job(db, draft)["status"] == "draft"
    assert client.patch(f"{url}/status", json={"status": "closed"}, headers=company["h"]).status_code == 409

    assert client.post(f"{url}/return", json={"reason": "Sai"}, headers=member["h"]).status_code == 403
    assert client.post(f"{url}/return", json={"reason": " "}, headers=company["h"]).status_code == 400
    assert client.post(f"{url}/return", json={"reason": "Thiếu mức lương"}, headers=company["h"]).status_code == 200
    assert client.post(f"{url}/return", json={"reason": "Lần nữa"}, headers=company["h"]).status_code == 409
    seen = client.get(f"{url}/ranking", headers=member["h"]).json()["job_info"]["posting_request"]
    assert seen["reason"] == "Thiếu mức lương" and seen["requested_by"] == "Bình"
    assert "Tin tuyển dụng cần sửa lại" in _notes(db, member["id"])

    # correcting it asks again and costs no edit (the plan of this test has none)
    r = client.put(url, json=_payload(company["id"], description="Lương 20 triệu"), headers=member["h"])
    assert r.status_code == 200 and "Owner duyệt" in r.json()["message"], r.text
    assert _job(db, draft)["posting_request"]["status"] == "pending" and not _job(db, draft).get("edit_count")
    assert _notes(db, company["owner_id"]).count("Tin tuyển dụng chờ duyệt") == 2

    before = _job(db, draft)["created_at"]
    assert client.patch(f"{url}/status", json={"status": "open"}, headers=company["h"]).json()["job_status"] == "open"
    posted = _job(db, draft)
    assert posted["status"] == "open" and "posting_request" not in posted and posted["created_at"] >= before
    assert "Tin tuyển dụng đã được đăng" in _notes(db, member["id"]) and "Acme có việc mới" in _notes(db, an["id"])
    # posted once: the member may close and reopen it as before
    for status in ("closed", "open"):
        assert client.patch(f"{url}/status", json={"status": status}, headers=member["h"]).json()["job_status"] == status


def test_only_the_deadline_is_corrected(client, db, company, member, draft):  # noqa: F811
    client.post(f"{API}/jobs/{draft}/return", json={"reason": "Hạn quá gần"}, headers=company["h"])
    r = client.put(f"{API}/jobs/{draft}", json={**_payload(company["id"]), "deadline": _now(days=20).isoformat()}, headers=member["h"])
    assert "Owner duyệt" in r.json()["message"] and _job(db, draft)["posting_request"]["status"] == "pending"


def test_job_approval_edges(client, db, company, member, draft, make_user):  # noqa: F811
    # the Owner's own job needs nobody
    r = client.post(f"{API}/jobs", json=_payload(company["id"], title="Của Owner"), headers=company["h"]).json()
    assert "pending_approval" not in r and _job(db, r["job_id"])["status"] == "open"
    # an administrator's lock does not turn the draft into a closed job that a member could open
    _, admin = make_user("admin", email="admin@verisem.vn")
    from app.services.domain.admin_service import AdminService
    who = type("A", (), {"id": str(ObjectId()), "role": "admin"})()
    run(AdminService.suspend_job(draft, "Tin lừa đảo", who))
    assert _job(db, draft)["status"] == "draft"
    assert client.patch(f"{API}/jobs/{draft}/status", json={"status": "open"}, headers=company["h"]).status_code == 409
    run(AdminService.unlock_job(draft, who))
    # past its deadline it cannot be posted
    run(db.jobs.update_one({"_id": ObjectId(draft)}, {"$set": {"deadline": _now(days=-1)}}))
    assert client.patch(f"{API}/jobs/{draft}/status", json={"status": "open"}, headers=company["h"]).status_code == 400
    run(db.jobs.update_one({"_id": ObjectId(draft)}, {"$set": {"deadline": None}}))
    # the rule is off again: the member posts the draft
    client.put(f"{API}/companies/workspace/job-approval", json={"enabled": False}, headers=company["h"])
    assert client.patch(f"{API}/jobs/{draft}/status", json={"status": "open"}, headers=member["h"]).json()["job_status"] == "open"


def test_saved_lists_go_past_100_newest_first(client, db, company, an):  # noqa: F811
    jobs = [ObjectId() for _ in range(130)]
    run(db.jobs.insert_many([{"_id": j, "title": f"Việc {i}", "company_id": company["id"], "status": "open", "deleted_at": None,
                              "assigned_hr_ids": ["x"]} for i, j in enumerate(jobs)]))
    run(db.saved_jobs.insert_many([{"user_id": an["id"], "job_id": str(j), "deleted_at": None, "created_at": _now(days=-i)}
                                   for i, j in enumerate(jobs)]))
    data = client.get(f"{API}/apply/saved-jobs/list", headers=an["h"]).json()["data"]
    assert [d["title"] for d in data] == [f"Việc {i}" for i in range(130)]
    assert data[0]["company_name"] == "Acme" and "assigned_hr_ids" not in data[0]
    more = [ObjectId() for _ in range(110)]
    run(db.companies.insert_many([{"_id": c, "name": f"Cty {i}", "deleted_at": None} for i, c in enumerate(more)]))
    run(db.saved_companies.insert_many([{"applicant_user_id": an["id"], "company_id": str(c), "deleted_at": None,
                                         "created_at": _now(days=-i)} for i, c in enumerate(more)]))
    data = client.get(f"{API}/apply/saved-companies/list", headers=an["h"]).json()["data"]
    assert [d["name"] for d in data] == [f"Cty {i}" for i in range(110)]


def test_admin_charts_use_the_day_in_vietnam(db, company, job):  # noqa: F811
    from app.repositories.application_repository import ApplicationRepository
    from app.services.analytics_service import VN_TZ, AnalyticsService, _per_vietnam_day
    # 20:00 UTC is already the next day in Vietnam
    at = datetime.now(timezone.utc).replace(hour=20, minute=0, second=0, microsecond=0) - timedelta(days=3)
    run(db.applications.insert_many([{"job_id": job, "deleted_at": None, "status": "new", "applied_at": t}
                                     for t in (at, at + timedelta(hours=1), at - timedelta(hours=8))]))
    counts = run(_per_vietnam_day(ApplicationRepository, "applied_at", at - timedelta(days=5)))
    assert counts == {f"{at.astimezone(VN_TZ):%Y-%m-%d}": 2, f"{at:%Y-%m-%d}": 1}
    chart = run(AnalyticsService.get_admin_system_analytics(14))["charts"]["system_load"]
    assert {d["date"]: d["cv_received"] for d in chart}[f"{at.astimezone(VN_TZ):%d/%m}"] == 2
    assert chart[-1]["date"] == f"{datetime.now(VN_TZ):%d/%m}" and len(chart) == 14
