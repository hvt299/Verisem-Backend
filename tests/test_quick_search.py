"""Header search (Ctrl+K): each role finds only what it may open."""
from datetime import datetime, timedelta, timezone

import pytest
from bson import ObjectId

from app.services.quick_search import fold, word_regex
from tests.conftest import run

NOW = datetime.now(timezone.utc)


@pytest.fixture
def world(db, make_user):
    """Two companies with the same job title and candidate name, so a leak shows."""
    w = {}

    async def company(name, status="verified"):
        return str((await db.companies.insert_one({"name": name, "status": status, "tax_code": "0101", "deleted_at": None})).inserted_id)

    async def job(company_id, title, status="open", hr=()):
        return str((await db.jobs.insert_one({"title": title, "company_id": company_id, "status": status, "assigned_hr_ids": list(hr),
                                              "created_at": NOW, "deadline": NOW + timedelta(days=9), "deleted_at": None})).inserted_id)

    async def application(company_id, job_id, name, user=None):
        return str((await db.applications.insert_one({
            "company_id": company_id, "job_id": job_id, "applicant_user_id": user, "status": "interview", "applied_at": NOW, "deleted_at": None,
            "cv_snapshot": {"candidate_info": {"full_name": name, "email": "nguyenan@secret.vn", "phone": "0909123456"}}})).inserted_id)

    async def interview(company_id, job_id, application_id, hours, panel=(), status="scheduled"):
        return str((await db.interviews.insert_one({"company_id": company_id, "job_id": job_id, "application_id": application_id, "status": status,
                                                    "round_name": "Vòng kỹ thuật", "interviewers": list(panel),
                                                    "scheduled_time": NOW + timedelta(hours=hours), "deleted_at": None})).inserted_id)

    a, b = run(company("Công ty Đà Nẵng")), run(company("Công ty Khác"))
    hidden = run(company("Công ty Đà Nẵng chờ duyệt", "pending"))
    w["owner"] = make_user("hr_owner", company_id=a)
    w["member"] = make_user("hr_member", company_id=a)
    w["applicant"] = make_user("applicant")
    w["other"] = make_user("applicant")
    w["admin"] = make_user("admin", full_name="Quản trị")
    w["mine"] = run(job(a, "Kỹ sư dữ liệu", hr=[w["member"][0]]))
    w["not_mine"] = run(job(a, "Kỹ sư kiểm thử"))
    w["foreign"] = run(job(b, "Kỹ sư dữ liệu"))
    w["draft"] = run(job(a, "Kỹ sư bản nháp", status="draft"))
    run(job(hidden, "Kỹ sư ẩn"))
    w["app_mine"] = run(application(a, w["mine"], "Nguyễn Văn Ân", w["applicant"][0]))
    w["app_not_mine"] = run(application(a, w["not_mine"], "Nguyễn Thị Ánh", w["other"][0]))
    run(application(b, w["foreign"], "Nguyễn Văn Ân"))
    w["round_mine"] = run(interview(a, w["mine"], w["app_mine"], 24))
    w["round_not_mine"] = run(interview(a, w["not_mine"], w["app_not_mine"], 48))
    run(interview(a, w["mine"], w["app_mine"], -48))
    run(interview(a, w["mine"], w["app_mine"], 72, status="cancelled"))
    run(db.cvs.insert_many([{"owner_user_id": w["applicant"][0], "display_name": "Kỹ sư, bản mới", "deleted_at": None},
                            {"owner_user_id": w["other"][0], "display_name": "Kỹ sư của người khác", "deleted_at": None}]))
    run(db.orders.insert_one({"order_code": "VRS123", "plan_name": "HR Pro", "status": "paid", "created_at": NOW}))
    run(db.support_tickets.insert_one({"ticket_number": "ATS-1", "subject": "Không đăng nhập được", "status": "open", "deleted_at": None}))
    run(db.blog_posts.insert_one({"title": "Viết CV kỹ sư", "slug": "viet-cv", "deleted_at": None}))
    return w


def ask(client, user, q):
    res = client.get("/api/v1/search/quick", params={"q": q}, headers=user[1])
    assert res.status_code == 200, res.text
    return {g["key"]: g["items"] for g in res.json()["groups"]}


def ids(items):
    return {i["id"] for i in items}


def test_accents_and_case_do_not_matter():
    assert fold("ĐÀ NẴNG") == "da nang"
    for stored in ("Đà Nẵng", "da nang", "ĐÀ NẴNG"):
        assert word_regex("đa").search(stored) and word_regex("NANG").search(stored)
    assert word_regex("c++").search("Lập trình C++") and not word_regex("c.d").search("cxd")


def test_owner_sees_the_whole_company_and_nothing_else(client, world):
    found = ask(client, world["owner"], "ky su")
    assert ids(found["hr_jobs"]) == {world["mine"], world["not_mine"], world["draft"]}
    assert ids(found["candidates"]) == {world["app_mine"], world["app_not_mine"]}  # found by position
    assert ids(ask(client, world["owner"], "nguyen")["candidates"]) == {world["app_mine"], world["app_not_mine"]}
    assert set(found) == {"hr_jobs", "candidates", "interviews"}


def test_member_sees_only_the_assigned_jobs(client, world, db):
    found = ask(client, world["member"], "ky su")
    assert ids(found["hr_jobs"]) == {world["mine"]}
    assert ids(found["candidates"]) == {world["app_mine"]}
    assert ids(found["interviews"]) == {world["round_mine"]}
    # On the panel of a round of another job: the round, not the candidate list of that job.
    run(db.interviews.update_one({"_id": ObjectId(world["round_not_mine"])}, {"$set": {"interviewers": [world["member"][0]]}}))
    found = ask(client, world["member"], "anh")
    assert ids(found["interviews"]) == {world["round_not_mine"]} and "candidates" not in found


def test_name_and_position_can_be_mixed(client, world):
    assert ids(ask(client, world["owner"], "ân dữ liệu")["candidates"]) == {world["app_mine"]}


def test_hr_cannot_search_or_read_contact_details(client, world):
    for text in ("secret.vn", "0909123456", "nguyenan@"):
        assert ask(client, world["owner"], text) == {}
    res = client.get("/api/v1/search/quick", params={"q": "nguyen"}, headers=world["owner"][1])
    assert "secret.vn" not in res.text and "0909" not in res.text


def test_only_rounds_ahead_nearest_first(client, world):
    assert [i["id"] for i in ask(client, world["owner"], "vong")["interviews"]] == [world["round_mine"], world["round_not_mine"]]


def test_applicant_sees_public_jobs_and_own_records(client, world):
    found = ask(client, world["applicant"], "ky su")
    assert ids(found["jobs"]) == {world["mine"], world["not_mine"], world["foreign"]}  # no draft, no unverified company
    assert ids(found["applications"]) == {world["app_mine"]}
    assert [c["title"] for c in found["cvs"]] == ["Kỹ sư, bản mới"]
    assert [c["title"] for c in ask(client, world["applicant"], "da nang")["public_companies"]] == ["Công ty Đà Nẵng"]
    assert set(found) <= {"jobs", "applications", "cvs", "public_companies"}


def test_admin_groups(client, world):
    assert ask(client, world["admin"], "vrs123")["orders"][0]["id"] == "VRS123"
    assert ask(client, world["admin"], "dang nhap")["tickets"][0]["subtitle"] == "ATS-1"
    assert ask(client, world["admin"], "viet cv")["posts"][0]["title"] == "Viết CV kỹ sư"
    assert len(ask(client, world["admin"], "cong ty")["companies"]) == 3
    assert ask(client, world["admin"], "quan tri")["users"][0]["status"] == "admin"


def test_limits(client, world, db):
    run(db.jobs.insert_many([{"title": f"Kỹ sư số {n}", "company_id": run(db.jobs.find_one({"_id": ObjectId(world["mine"])}))["company_id"],
                              "status": "open", "created_at": NOW, "deleted_at": None} for n in range(20)]))
    assert len(ask(client, world["owner"], "kỹ sư")["hr_jobs"]) == 5
    assert client.get("/api/v1/search/quick", params={"q": "k"}, headers=world["owner"][1]).status_code == 422
    assert client.get("/api/v1/search/quick", params={"q": "kỹ sư"}).status_code == 401
    assert client.get("/api/v1/search/quick", params={"q": "  "}, headers=world["owner"][1]).json()["groups"] == []
    assert client.get("/api/v1/search/quick", params={"q": ".*"}, headers=world["owner"][1]).json()["groups"] == []
