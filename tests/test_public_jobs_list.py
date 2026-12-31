"""P3-1d: GET /jobs/public/list is paged and filtered on the server.

Before: without `page` the endpoint returned up to 1,000 jobs as a bare list, and every public
page filtered them in the browser. It also listed jobs of companies that are not verified
(the detail page already hid them, BUG-25 promised they were hidden) and accepted any
`status`, so ?status=draft exposed drafts.
"""
from datetime import datetime, timedelta, timezone

from bson import ObjectId

from tests.conftest import run

URL = "/api/v1/jobs/public/list"


def _company(db, name="Co A", status="verified"):
    cid = ObjectId()
    run(db.companies.insert_one({"_id": cid, "name": name, "status": status, "logo_url": f"https://x/{name}.png",
                                 "deleted_at": None}))
    return str(cid)


_T0 = datetime(2026, 11, 1, tzinfo=timezone.utc)
_seq = iter(range(10_000))


def _job(db, company_id, **fields):
    jid = ObjectId()
    doc = {"_id": jid, "title": "Job", "company_id": company_id, "company_name": "stored name", "status": "open",
           "industry": "it", "job_level": "Middle", "work_mode": "Office", "employment_type": "Full-time",
           "is_hot": False, "min_yoe": 2.0, "salary": {"min_salary": 10_000_000, "max_salary": 20_000_000},
           "location": {"province_code": "01"}, "required_skills": [{"name": "python"}],
           "description": "desc", "created_at": _T0 + timedelta(minutes=next(_seq)),
           "assigned_hr_ids": ["hr1"], "created_by_user_id": "hr1", "jd_vector_ref": [0.1], "jd_search_text": "x",
           **fields}
    run(db.jobs.insert_one(doc))
    return str(jid)


def _titles(client, **params):
    res = client.get(URL, params=params)
    assert res.status_code == 200, res.text
    return sorted(j["title"] for j in res.json()["items"])


def test_list_is_always_paged(client, db):
    cid = _company(db)
    for i in range(25):
        _job(db, cid, title=f"J{i:02d}")

    body = client.get(URL).json()
    assert isinstance(body, dict)
    assert (body["total"], body["page"], body["page_size"], body["total_pages"]) == (25, 1, 20, 2)
    assert [j["title"] for j in body["items"]][:2] == ["J24", "J23"]  # newest first
    assert len(body["items"]) == 20

    page2 = client.get(URL, params={"page": 2}).json()
    assert [j["title"] for j in page2["items"]] == [f"J{i:02d}" for i in range(4, -1, -1)]

    assert client.get(URL, params={"page_size": 101}).status_code == 422
    assert client.get(URL, params={"page": 0}).status_code == 422


def test_only_public_jobs_of_verified_companies(client, db):
    ok = _company(db, "Verified")
    pending = _company(db, "Pending", status="pending_verification")
    _job(db, ok, title="visible")
    _job(db, ok, title="closed", status="closed")
    _job(db, ok, title="draft", status="draft")
    _job(db, ok, title="deleted", deleted_at=_T0)
    _job(db, pending, title="pending company")

    assert _titles(client) == ["closed", "visible"]
    assert _titles(client, status="open") == ["visible"]
    assert _titles(client, status="draft") == []


def test_items_carry_company_and_no_internal_fields(client, db):
    cid = _company(db, "Acme")
    _job(db, cid)

    item = client.get(URL).json()["items"][0]
    assert item["company_name"] == "Acme"
    assert item["company_logo"] == "https://x/Acme.png"
    assert {"assigned_hr_ids", "created_by_user_id", "jd_vector_ref", "jd_search_text", "_id"}.isdisjoint(item)


def test_select_filters_accept_lists(client, db):
    cid = _company(db)
    _job(db, cid, title="senior-it", job_level="Senior", industry="it", work_mode="Hybrid")
    _job(db, cid, title="lead-sales", job_level="Lead", industry="sales", work_mode="Remote", employment_type="Part-time")
    _job(db, cid, title="middle-it", job_level="Middle", industry="it")

    assert _titles(client, industry="it") == ["middle-it", "senior-it"]
    assert _titles(client, industry="sales,marketing") == ["lead-sales"]
    assert _titles(client, job_level="senior,LEAD") == ["lead-sales", "senior-it"]
    assert _titles(client, work_mode="Hybrid,Remote") == ["lead-sales", "senior-it"]
    assert _titles(client, employment_type="Part-time") == ["lead-sales"]
    assert _titles(client, industry="it", job_level="Senior") == ["senior-it"]


def test_hot_company_location_and_skills(client, db):
    a = _company(db, "Alpha")
    b = _company(db, "Beta")
    _job(db, a, title="hot-hn", is_hot=True, location={"province_code": "01"})
    _job(db, a, title="hcm", location={"province_code": "79", "district_code": "760"})
    _job(db, b, title="abroad", location={"country": "Japan", "street_address": "Shibuya, Tokyo"},
         required_skills=[{"name": "React"}])

    assert _titles(client, is_hot="true") == ["hot-hn"]
    assert _titles(client, is_hot="false") == ["abroad", "hcm"]
    assert _titles(client, company="Alpha") == ["hcm", "hot-hn"]
    assert _titles(client, company_id=b) == ["abroad"]
    assert _titles(client, company="Nobody") == []
    assert _titles(client, provinces="79") == ["hcm"]
    assert _titles(client, districts="760", provinces="01") == ["hcm", "hot-hn"]
    assert _titles(client, foreign="tokyo") == ["abroad"]
    assert _titles(client, skills="react") == ["abroad"]
    assert _titles(client, skills="python,go") == ["hcm", "hot-hn"]


def test_salary_and_experience(client, db):
    cid = _company(db)
    _job(db, cid, title="low", salary={"min_salary": 8_000_000, "max_salary": 12_000_000}, min_yoe=0.0)
    _job(db, cid, title="high", salary={"min_salary": 40_000_000, "max_salary": 60_000_000}, min_yoe=5.0)
    _job(db, cid, title="deal", salary={"min_salary": None, "max_salary": None}, min_yoe=1.0, job_level="Fresher")
    _job(db, cid, title="no-yoe", salary={"min_salary": 15_000_000, "max_salary": 25_000_000}, min_yoe=None)

    assert _titles(client, salary="negotiable") == ["deal"]
    assert _titles(client, salary="10000000-30000000") == ["low", "no-yoe"]
    assert _titles(client, salary="50000000-") == ["high"]
    assert _titles(client, experience="none") == ["low", "no-yoe"]
    assert _titles(client, experience="3-") == ["high"]
    assert _titles(client, experience="0-1") == ["deal", "low", "no-yoe"]
    assert _titles(client, experience="fresher") == ["deal"]
    assert client.get(URL, params={"salary": "abc"}).status_code == 422
    assert client.get(URL, params={"experience": "5-1"}).status_code == 422


def test_keyword_and_sort(client, db):
    cid = _company(db, "Acme")
    _job(db, cid, title="Python Developer", salary={"min_salary": 20_000_000, "max_salary": 30_000_000})
    _job(db, cid, title="Accountant", description="Kế toán tổng hợp, dùng Excel",
         salary={"min_salary": 5_000_000, "max_salary": 50_000_000})
    _job(db, cid, title="Sales (B2B)", location={"province_code": "01", "street_address": "Cầu Giấy, Hà Nội"},
         salary={"min_salary": 30_000_000, "max_salary": 40_000_000})

    assert _titles(client, q="python") == ["Python Developer"]
    assert _titles(client, q="EXCEL") == ["Accountant"]
    assert _titles(client, q="cầu giấy") == ["Sales (B2B)"]
    assert _titles(client, q="(B2B") == ["Sales (B2B)"]  # regex characters are literal

    by = lambda s: [j["title"] for j in client.get(URL, params={"sort": s}).json()["items"]]
    assert by("salary_high") == ["Accountant", "Sales (B2B)", "Python Developer"]
    assert by("salary_low") == ["Accountant", "Python Developer", "Sales (B2B)"]
    assert by("oldest") == ["Python Developer", "Accountant", "Sales (B2B)"]
    assert client.get(URL, params={"sort": "random"}).status_code == 422


def test_related_jobs(client, db):
    a = _company(db, "Alpha")
    b = _company(db, "Beta")
    base = _job(db, a, title="base", industry="it")
    _job(db, a, title="same-company", industry="sales")
    _job(db, b, title="same-industry", industry="it")
    _job(db, b, title="unrelated", industry="sales")

    assert _titles(client, related_to=base) == ["same-company", "same-industry"]
    assert client.get(URL, params={"related_to": str(ObjectId())}).status_code == 404
    assert client.get(URL, params={"related_to": "not-an-id"}).status_code == 404


def _pages(client, size=3, **params):
    """Every title, page after page, in the order a visitor sees them."""
    first = client.get(URL, params={**params, "page_size": size}).json()
    items = list(first["items"])
    for n in range(2, first["total_pages"] + 1):
        items += client.get(URL, params={**params, "page_size": size, "page": n}).json()["items"]
    assert len({j["id"] for j in items}) == len(items) == first["total"]
    return [j["title"] for j in items]


def test_featured_order_open_then_hot_then_newest(client, db):
    cid = _company(db)
    for n, (status, hot) in enumerate([("closed", True), ("open", False), ("expired", True), ("open", True),
                                       ("open", False), ("closed", False), ("open", True), ("expired", False)]):
        _job(db, cid, title=f"{status}-{'hot' if hot else 'plain'}-{n}", status=status, is_hot=hot)

    expected = ["open-hot-6", "open-hot-3", "open-plain-4", "open-plain-1",
                "expired-hot-2", "expired-plain-7", "closed-hot-0", "closed-plain-5"]
    assert _pages(client) == expected                      # the default
    assert _pages(client, sort="featured") == expected


def test_paging_never_repeats_or_skips_a_job(client, db):
    """Jobs with the same status, the same mark and the same time: only the id tells them apart."""
    cid = _company(db)
    deadline = datetime.now(timezone.utc) + timedelta(days=5)
    for n in range(11):
        _job(db, cid, title=f"J{n}", created_at=_T0, deadline=deadline)
    for sort in ("featured", "newest", "oldest", "deadline_soon", "salary_high", "salary_low"):
        assert len(_pages(client, sort=sort)) == 11


def test_closing_soon(client, db):
    cid = _company(db)
    now = datetime.now(timezone.utc)
    _job(db, cid, title="in 20 days", deadline=now + timedelta(days=20))
    _job(db, cid, title="in 2 days", deadline=now + timedelta(days=2))
    _job(db, cid, title="in 13 days", deadline=now + timedelta(days=13))
    _job(db, cid, title="passed", deadline=now - timedelta(hours=1))
    _job(db, cid, title="closed", status="closed", deadline=now + timedelta(days=3))
    _job(db, cid, title="no deadline", deadline=None)

    assert _pages(client, sort="deadline_soon") == ["in 2 days", "in 13 days", "in 20 days"]
    assert _pages(client, sort="deadline_soon", deadline_within=14) == ["in 2 days", "in 13 days"]
    assert _titles(client, deadline_within=14) == ["in 13 days", "in 2 days"]
    assert _titles(client, deadline_within=14, status="closed") == []
    assert client.get(URL, params={"deadline_within": 0}).status_code == 422
    assert client.get(URL, params={"sort": "nope"}).status_code == 422


def test_company_picker_searches_part_of_a_name(client, db):
    for name in ("Công ty VNG", "Công ty VNPAY", "FPT Software", "A+B (Việt Nam)"):
        _company(db, name)
    _company(db, "VNG chờ duyệt", status="pending_verification")

    def names(**params):
        res = client.get("/api/v1/companies/public/list", params={"page": 1, "page_size": 20, **params})
        assert res.status_code == 200, res.text
        return sorted(c["name"] for c in res.json()["items"])

    assert names(name="vn") == ["Công ty VNG", "Công ty VNPAY"]
    assert names(name="soft") == ["FPT Software"]
    assert names(name="A+B (") == ["A+B (Việt Nam)"]
    assert len(names(name="  ")) == 4
