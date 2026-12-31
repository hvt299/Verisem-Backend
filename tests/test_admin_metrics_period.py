"""The figures above the admin charts count the period the page asks for, not always 30 days."""
from datetime import datetime, timedelta, timezone

from tests.conftest import run


def test_new_users_and_jobs_follow_the_chosen_period(client, db, make_user):
    _, admin = make_user("admin", created_at=datetime(2020, 1, 1, tzinfo=timezone.utc))
    now = datetime.now(timezone.utc)
    for age in (3, 20, 60):
        make_user(created_at=now - timedelta(days=age))
        run(db.jobs.insert_one({"title": "x", "status": "open", "deleted_at": None, "created_at": now - timedelta(days=age)}))

    def new(query=""):
        r = client.get(f"/api/v1/admin/dashboard/metrics{query}", headers=admin)
        assert r.status_code == 200, r.text
        stats = r.json()["data"]["overview_stats"]
        assert stats["active_jobs"]["value"] == 3 and stats["total_users"]["value"] == 4
        return stats["total_users"]["trend"], stats["active_jobs"]["trend"]

    assert [new(f"?days={d}") for d in (7, 30, 90)] == [(1, 1), (2, 2), (3, 3)]
    assert new() == (2, 2)  # the overview page asks for no period: 30 days
    assert new("?days=9999") == (4, 3)
    assert client.get("/api/v1/admin/dashboard/metrics?days=0", headers=admin).status_code == 422
