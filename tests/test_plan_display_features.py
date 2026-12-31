"""P3 / COR-22: the pricing cards advertised "Mở khóa AI Sửa lỗi CV chi tiết" (AI Mentor)
while it was only a stub. AI Mentor is now implemented (POST /apply/ai-mentor); the cards
name it with its real price and also list the self-score quota.
scripts/sync_plan_display_features.py copies the card text into an existing DB."""
import importlib.util
from pathlib import Path

from bson import ObjectId

from tests.conftest import run

ROOT = Path(__file__).resolve().parents[1]


def _script():
    spec = importlib.util.spec_from_file_location("sync_plan_display_features",
                                                  ROOT / "scripts" / "sync_plan_display_features.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_ai_mentor_is_advertised_only_on_plans_that_unlock_it_and_at_its_real_price():
    import json
    from app.services.nlp_engine import DEFAULT_SYSTEM_SETTINGS

    cost = DEFAULT_SYSTEM_SETTINGS["action_costs"]["APPLICANT_AI_CV_REVIEW"]
    data = json.loads((ROOT / "data" / "subscription_plans" / "subscription_plans.json").read_text(encoding="utf-8"))
    for plan in data:
        lines = [l for l in plan.get("display_features", []) if "AI Mentor" in l or "Sửa lỗi CV" in l]
        if not plan["features"].get("can_use_ai_cv_review") or plan["plan_code"].endswith("_yearly"):
            assert not lines, plan["plan_code"]  # yearly cards say "Tất cả quyền lợi App ..."
        else:
            assert lines == [f"AI Mentor gợi ý sửa câu văn CV ({cost} Credit/lần)"], plan["plan_code"]


def test_advertised_self_score_quota_matches_the_plan_feature():
    import json

    data = json.loads((ROOT / "data" / "subscription_plans" / "subscription_plans.json").read_text(encoding="utf-8"))
    for plan in data:
        for line in plan.get("display_features", []):
            if line.startswith("Xem điểm số độ khớp"):
                assert f"({plan['features']['max_self_scores_per_day']} lần/ngày)" in line, plan["plan_code"]


def test_sync_is_a_dry_run_by_default_and_only_touches_display_features(db):
    mod = _script()
    oid = ObjectId()
    run(db.subscription_plans.insert_one({"_id": oid, "plan_code": "app_plus_monthly", "price": 49000,
                                          "display_features": ["Mở khóa AI Sửa lỗi CV chi tiết"]}))
    wanted = {"app_plus_monthly": ["Xem điểm số độ khớp (10 lần/ngày)"], "not_in_db": ["x"]}

    report = run(mod.sync(db, wanted, apply=False, log=lambda *_: None))
    assert report["changed"] == ["app_plus_monthly"] and report["missing_in_db"] == ["not_in_db"]
    assert run(db.subscription_plans.find_one({"_id": oid}))["display_features"] == ["Mở khóa AI Sửa lỗi CV chi tiết"]

    run(mod.sync(db, wanted, apply=True, log=lambda *_: None))
    doc = run(db.subscription_plans.find_one({"_id": oid}))
    assert doc["display_features"] == ["Xem điểm số độ khớp (10 lần/ngày)"] and doc["price"] == 49000
    assert run(mod.sync(db, wanted, apply=True, log=lambda *_: None))["unchanged"] == 1


def test_sync_also_brings_the_plan_description_up_to_date(db):
    mod = _script()
    run(db.subscription_plans.insert_one({"plan_code": "app_vip_monthly", "price": 149000, "description": "old",
                                          "display_features": ["x"]}))
    report = run(mod.sync(db, {"app_vip_monthly": ["x"]}, apply=True, log=lambda *_: None,
                          descriptions={"app_vip_monthly": "new"}))
    doc = run(db.subscription_plans.find_one({"plan_code": "app_vip_monthly"}))
    assert report["changed"] == ["app_vip_monthly"]
    assert doc["description"] == "new" and doc["display_features"] == ["x"] and doc["price"] == 149000
