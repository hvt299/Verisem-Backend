"""P3 / COR-15: GET /jobs/{id}/export returned a fake URL (https://s3.cloud/reports/mock_...).
It now returns the job's ranking as a real CSV file (UTF-8 with BOM so Excel shows Vietnamese)."""
import csv
import io
from datetime import datetime, timezone

from bson import ObjectId

from tests.conftest import run


def _setup(db, make_user, monkeypatch, can_export=True):
    from app.middleware import subscription

    async def features(_company_id):
        return {"can_export_analytics": can_export}

    monkeypatch.setattr(subscription, "get_company_plan_features", features)
    company_id = str(ObjectId())
    _, headers = make_user("hr_owner", company_id=company_id)
    job_id = ObjectId()
    run(db.jobs.insert_one({"_id": job_id, "company_id": company_id, "title": "Backend", "deleted_at": None}))

    def app(name, total, fraud=False, **extra):
        return {"job_id": str(job_id), "company_id": company_id, "status": "new", "source": "applied",
                "deleted_at": None, "applied_at": datetime(2026, 12, 1, 9, 30, tzinfo=timezone.utc),
                "cv_snapshot": {"filename": f"{name}.pdf",
                                "candidate_info": {"full_name": name, "email": f"{name}@example.com",
                                                   "fraud_analysis": {"detected": fraud}}},
                "ai_score": {"total_score": total, "match_tier": "GOOD",
                             "score_breakdown": {"skills_score": 80, "experience_score": 70, "education_score": 100,
                                                 "nlp_score": 60, "penalty_score": 0}},
                **extra}

    run(db.applications.insert_many([
        app("Binh", 55.0), app("An", 81.5), app("Cuong", 70.0, fraud=True),
        app("=HYPERLINK(evil)", 10.0),
        {**app("Deleted", 99.0), "deleted_at": datetime.now(timezone.utc)},
    ]))
    other = app("OtherCompany", 90.0)
    other["company_id"] = str(ObjectId())
    run(db.applications.insert_one(other))
    return str(job_id), headers


def _rows(response):
    text = response.content.decode("utf-8")
    assert text.startswith("﻿")
    return list(csv.reader(io.StringIO(text[1:])))


def test_export_returns_the_ranking_as_csv(client, db, make_user, monkeypatch):
    job_id, headers = _setup(db, make_user, monkeypatch)

    r = client.get(f"/api/v1/jobs/{job_id}/export", headers=headers)

    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("text/csv")
    assert "attachment" in r.headers["content-disposition"]
    rows = _rows(r)
    col = {name: i for i, name in enumerate(rows[0])}
    names = [row[1] for row in rows[1:]]
    assert names == ["An", "Cuong", "Binh", "'=HYPERLINK(evil)"]  # by score, own company, not deleted
    assert rows[1][col["Hạng"]] == "1" and rows[1][col["Tổng điểm"]] == "81.5"
    assert rows[2][col["Cảnh báo gian lận"]] == "Có"
    assert rows[1][col["Trạng thái"]] == "Mới nộp"
    assert rows[1][col["Ngày nộp"]] == "01/12/2026 16:30"  # 09:30 UTC in Vietnam time


def test_formula_like_cells_are_neutralised(client, db, make_user, monkeypatch):
    job_id, headers = _setup(db, make_user, monkeypatch)

    rows = _rows(client.get(f"/api/v1/jobs/{job_id}/export", headers=headers))

    assert all(not cell.startswith(("=", "+", "-", "@")) for row in rows for cell in row)


def test_export_needs_the_plan_feature(client, db, make_user, monkeypatch):
    job_id, headers = _setup(db, make_user, monkeypatch, can_export=False)

    assert client.get(f"/api/v1/jobs/{job_id}/export", headers=headers).status_code == 403


def test_unsupported_format_is_rejected(client, db, make_user, monkeypatch):
    job_id, headers = _setup(db, make_user, monkeypatch)

    assert client.get(f"/api/v1/jobs/{job_id}/export?format=pdf", headers=headers).status_code == 400
