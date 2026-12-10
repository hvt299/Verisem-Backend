"""P3 / COR-22: AI Mentor, POST /apply/ai-mentor. It replaces the stub that showed the same
fixed advice for every CV. It suggests rewrites of CV sentences for one job. It needs the plan flag
can_use_ai_cv_review and costs APPLICANT_AI_CV_REVIEW credits. The cache and the refund follow the same
rules as the interview questions (COR-11): pay once per (CV, job version), refund on failure,
never charge a double click twice."""
from datetime import datetime, timezone

import pytest
from bson import ObjectId

from tests.conftest import run

CV_TEXT = """Nguyen Van A
KINH NGHIEM
• Tham gia phát triển   website bán hàng cho công ty
- Làm việc với Python và Django để xây dựng API
KY NANG: Python, Django, Git"""

GOOD = {"original": "Tham gia phát triển website bán hàng cho công ty", "issue": "Chung chung",
        "rewrite": "Phát triển website bán hàng bằng Django, phục vụ [X] khách hàng mỗi tháng",
        "jd_keywords": ["Django"]}
INVENTED = {"original": "Lãnh đạo đội 20 kỹ sư AWS tại Google", "issue": "x", "rewrite": "y", "jd_keywords": []}


# ---------- pure helpers ----------

def test_suggestions_must_quote_the_cv():
    from app.services.ai_mentor_service import keep_grounded_suggestions

    kept = keep_grounded_suggestions([GOOD, INVENTED, dict(GOOD), {"original": "Python", "rewrite": "z"}], CV_TEXT)

    assert [s["original"] for s in kept] == [GOOD["original"]]  # invented, duplicate and too-short quotes dropped


def test_quote_matching_ignores_bullets_spacing_and_case():
    from app.services.ai_mentor_service import keep_grounded_suggestions

    s = {**GOOD, "original": "• tham gia phát triển website bán hàng cho CÔNG TY"}
    assert len(keep_grounded_suggestions([s], CV_TEXT)) == 1


def test_a_rewrite_identical_to_the_original_is_dropped():
    from app.services.ai_mentor_service import keep_grounded_suggestions

    assert keep_grounded_suggestions([{**GOOD, "rewrite": GOOD["original"]}], CV_TEXT) == []


def test_missing_skills_are_computed_by_code():
    from app.services.ai_mentor_service import missing_skills

    job = {"required_skills": [{"name": "Python"}, {"name": "Docker"}], "preferred_skills": [{"name": "Git"}, {"name": "AWS"}]}
    cv = {"raw_text": CV_TEXT, "extracted_skills": ["Python"]}

    assert missing_skills(job, cv) == ["Docker", "AWS"]


# ---------- endpoint ----------

@pytest.fixture
def mentor(client, db, make_user, monkeypatch):
    from app.routers import applicant_router
    from app.services import ai_mentor_service, nlp_engine
    from app.services.domain.subscription_service import SubscriptionService

    state = {"features": {"can_use_ai_cv_review": True}, "balance_ok": True, "llm": {"summary": "Khá ổn",
             "suggestions": [GOOD, INVENTED]}, "llm_calls": 0, "charged": [], "refunded": []}

    async def features(_uid):
        return state["features"]

    async def llm(cv_text, jd_text, title, missing):
        state["llm_calls"] += 1
        state["last_missing"] = missing
        return None if state["llm"] is None else {**state["llm"], "llm_model": "fake"}

    async def consume(owner_type, owner_id, actor_id, cost, reason):
        if not state["balance_ok"]:
            return None
        state["charged"].append((owner_type, owner_id, cost, reason))
        return [{"grant_id": "g1", "amount": cost}]

    async def refund(owner_type, owner_id, actor_id, parts, reason="REFUND", amount=None):
        state["refunded"].append((owner_type, parts, reason))

    monkeypatch.setattr(applicant_router, "get_applicant_plan_features", features)
    monkeypatch.setattr(ai_mentor_service, "generate_cv_mentor_review", llm)
    monkeypatch.setattr(SubscriptionService, "consume_credits", consume)
    monkeypatch.setattr(SubscriptionService, "refund_credits", refund)
    monkeypatch.setitem(nlp_engine.GLOBAL_SYSTEM_SETTINGS, "action_costs", {"APPLICANT_AI_CV_REVIEW": 1})

    uid, headers = make_user("applicant")
    job_id, cv_id = ObjectId(), ObjectId()
    run(db.jobs.insert_one({"_id": job_id, "title": "Backend Developer", "status": "open", "deleted_at": None,
                            "jd_search_text": "Python Django Docker", "required_skills": [{"name": "Docker"}],
                            "updated_at": datetime(2026, 12, 1, tzinfo=timezone.utc)}))
    run(db.cvs.insert_one({"_id": cv_id, "owner_user_id": uid, "raw_text": CV_TEXT, "extracted_skills": ["Python"],
                           "candidate_info": {}, "deleted_at": None}))
    state.update(uid=uid, headers=headers, job_id=job_id, cv_id=cv_id,
                 payload={"job_id": str(job_id), "cv_document_id": str(cv_id)})

    def call(**override):
        return client.post("/api/v1/apply/ai-mentor", json={**state["payload"], **override}, headers=state["headers"])

    state["call"] = call
    return state


def test_review_is_generated_charged_once_and_grounded(mentor, db):
    r = mentor["call"]()

    assert r.status_code == 200, r.text
    body = r.json()
    assert body["cached"] is False and body["credits_charged"] == 1
    assert [s["original"] for s in body["data"]["suggestions"]] == [GOOD["original"]]
    assert body["data"]["missing_skills"] == ["Docker"] and mentor["last_missing"] == ["Docker"]
    assert mentor["charged"] == [("applicant", mentor["uid"], 1, "APPLICANT_AI_CV_REVIEW")]
    cv = run(db.cvs.find_one({"_id": mentor["cv_id"]}))
    assert cv["ai_mentor_reviews"][str(mentor["job_id"])]["suggestions"][0]["rewrite"] == GOOD["rewrite"]
    assert not (cv.get("ai_mentor_generating") or {}).get(str(mentor["job_id"]))


def test_second_call_is_served_from_cache_for_free(mentor):
    assert mentor["call"]().status_code == 200

    r = mentor["call"]()

    assert r.status_code == 200 and r.json()["cached"] is True and r.json()["credits_charged"] == 0
    assert mentor["llm_calls"] == 1 and len(mentor["charged"]) == 1


def test_editing_the_job_makes_a_new_review(mentor, db):
    assert mentor["call"]().status_code == 200
    run(db.jobs.update_one({"_id": mentor["job_id"]}, {"$set": {"updated_at": datetime(2026, 12, 5, tzinfo=timezone.utc)}}))

    r = mentor["call"]()

    assert r.json()["cached"] is False and mentor["llm_calls"] == 2 and len(mentor["charged"]) == 2


def test_plan_without_the_feature_is_refused_without_charge(mentor):
    mentor["features"] = {"can_use_ai_cv_review": False}

    assert mentor["call"]().status_code == 403
    assert mentor["charged"] == [] and mentor["llm_calls"] == 0


def test_not_enough_credits_is_402_and_the_llm_is_not_called(mentor):
    mentor["balance_ok"] = False

    assert mentor["call"]().status_code == 402
    assert mentor["llm_calls"] == 0
    mentor["balance_ok"] = True
    assert mentor["call"]().status_code == 200  # claim was released


@pytest.mark.parametrize("llm", [None, {"summary": "x", "suggestions": [INVENTED]}])
def test_no_usable_answer_refunds_and_releases_the_claim(mentor, llm):
    mentor["llm"] = llm

    r = mentor["call"]()

    assert r.status_code == 502 and "hoàn lại" in r.json()["detail"]
    assert mentor["refunded"] == [("applicant", [{"grant_id": "g1", "amount": 1}], "REFUND_APPLICANT_AI_CV_REVIEW")]
    mentor["llm"] = {"summary": "ok", "suggestions": [GOOD]}
    assert mentor["call"]().status_code == 200


def test_a_running_review_blocks_a_double_click_without_charge(mentor, db):
    run(db.cvs.update_one({"_id": mentor["cv_id"]},
                          {"$set": {f"ai_mentor_generating.{mentor['job_id']}": datetime.now(timezone.utc)}}))

    assert mentor["call"]().status_code == 409
    assert mentor["charged"] == []


def test_another_users_cv_is_not_found(mentor, make_user, db):
    other_cv = ObjectId()
    run(db.cvs.insert_one({"_id": other_cv, "owner_user_id": "someone-else", "raw_text": CV_TEXT, "deleted_at": None}))

    assert mentor["call"](cv_document_id=str(other_cv)).status_code == 404
    assert mentor["charged"] == []


def test_reviews_are_not_returned_in_the_cv_library_list(mentor, client):
    assert mentor["call"]().status_code == 200

    cvs = client.get("/api/v1/apply/library", headers=mentor["headers"]).json()

    assert cvs and all("ai_mentor_reviews" not in cv for cv in cvs)
