"""P1-1 / COR-09: the applicant self-score endpoint must enforce the plan's daily
limit (Figure 3.7 shows "3 per day"). Before the fix the audit entry used an action
that is not an AuditAction, so it was silently dropped and nothing was counted.
"""
from bson import ObjectId

from tests.conftest import run


def _setup(db, monkeypatch, user_id, limit=3):
    from app.routers import applicant_router

    async def fake_features(_uid):
        return {"max_self_scores_per_day": limit}

    monkeypatch.setattr(applicant_router, "get_applicant_plan_features", fake_features)
    monkeypatch.setattr(applicant_router, "score_cv", lambda cv, job: {"total_score": 42.0})
    job_id, cv_id = ObjectId(), ObjectId()
    run(db.jobs.insert_one({"_id": job_id, "status": "open", "title": "Backend", "deleted_at": None}))
    run(db.cvs.insert_one({"_id": cv_id, "owner_user_id": user_id, "is_primary": True, "raw_text": "Python",
                           "candidate_info": {}, "deleted_at": None}))
    return {"job_id": str(job_id), "cv_document_id": str(cv_id)}


def test_fourth_self_score_in_a_day_is_rejected(client, db, make_user, monkeypatch):
    uid, headers = make_user("applicant")
    payload = _setup(db, monkeypatch, uid, limit=3)

    codes = [client.post("/api/v1/apply/self-score", json=payload, headers=headers).status_code for _ in range(4)]

    assert codes == [200, 200, 200, 403]


def test_each_self_score_is_written_to_the_audit_log(client, db, make_user, monkeypatch):
    uid, headers = make_user("applicant")
    payload = _setup(db, monkeypatch, uid)

    assert client.post("/api/v1/apply/self-score", json=payload, headers=headers).status_code == 200

    assert run(db.audit_logs.count_documents({"actor_id": uid})) == 1


def test_limit_is_per_user(client, db, make_user, monkeypatch):
    uid_a, headers_a = make_user("applicant")
    uid_b, headers_b = make_user("applicant")
    payload = _setup(db, monkeypatch, uid_a, limit=1)
    cv_b = ObjectId()
    run(db.cvs.insert_one({"_id": cv_b, "owner_user_id": uid_b, "is_primary": True, "raw_text": "Java",
                           "candidate_info": {}, "deleted_at": None}))

    assert client.post("/api/v1/apply/self-score", json=payload, headers=headers_a).status_code == 200
    assert client.post("/api/v1/apply/self-score", json=payload, headers=headers_a).status_code == 403
    payload_b = {**payload, "cv_document_id": str(cv_b)}
    assert client.post("/api/v1/apply/self-score", json=payload_b, headers=headers_b).status_code == 200


def test_every_literal_log_action_uses_valid_enum_values():
    """Guard against the same class of bug elsewhere: log_action() swallows validation
    errors, so an invalid action/target_type silently drops the audit entry."""
    import ast
    from pathlib import Path
    from app.schemas.common_schema import AuditAction
    from app.schemas.audit_schema import TargetEntityType

    valid = {"action": {e.value for e in AuditAction}, "target_type": {e.value for e in TargetEntityType}}
    bad = []
    for path in (Path(__file__).resolve().parents[1] / "app").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", "")) == "log_action":
                for kw in node.keywords:
                    if kw.arg in valid and isinstance(kw.value, ast.Constant) and kw.value.value not in valid[kw.arg]:
                        bad.append(f"{path.name}:{node.lineno} {kw.arg}={kw.value.value!r}")
    assert bad == []
