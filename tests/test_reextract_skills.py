"""scripts/reextract_skills.py: the stored CVs get the skill list of the new rules (07/12).
See tests/test_skill_extraction_guard.py for the rules themselves."""
import pytest
from bson import ObjectId

from tests.conftest import run

SKILLS = [
    {"industry": "it", "canonical_name": "python", "aliases": [], "deleted_at": None},
    {"industry": "it", "canonical_name": "pytorch", "aliases": [], "deleted_at": None},
    {"industry": "it", "canonical_name": "docker", "aliases": [], "deleted_at": None},
    {"industry": "it", "canonical_name": "illustrator", "aliases": ["adobe illustrator", "ai"], "deleted_at": None},
    {"industry": "media_publishing", "canonical_name": "người mẫu", "aliases": ["model"], "deleted_at": None},
]
ML_TEXT = "AI engineer. Trained a PyTorch model in Python, shipped with Docker."


@pytest.fixture(autouse=True)
def keep_skill_map(monkeypatch):
    from app.services import nlp_engine
    monkeypatch.setattr(nlp_engine, "INDUSTRY_SKILL_MAP", {})


def _seed(db):
    run(db.skills.insert_many([dict(s) for s in SKILLS]))
    cv = ObjectId()
    run(db.cvs.insert_one({"_id": cv, "filename": "cv.pdf", "raw_text": ML_TEXT,
                           "extracted_skills": ["docker", "illustrator", "người mẫu", "python", "pytorch"]}))
    run(db.applications.insert_one({"cv_snapshot": {"cv_document_id": str(cv),
                                                    "extracted_skills": ["docker", "illustrator", "người mẫu", "python", "pytorch"]},
                                    "ai_score": {"total_score": 71.0}}))
    return cv


def test_dry_run_reports_and_writes_nothing(db):
    from scripts import reextract_skills as script

    cv = _seed(db)

    report = run(script.reextract(db, apply=False))

    assert report["cvs"] == 1 and report["changed"][0]["removed"] == ["illustrator", "người mẫu"]
    assert run(db.cvs.find_one({"_id": cv}))["extracted_skills"][1] == "illustrator"
    assert "ai" in run(db.skills.find_one({"canonical_name": "illustrator"}))["aliases"]
    assert run(db.config_versions.count_documents({})) == 0


def test_apply_updates_cvs_snapshots_and_the_dictionary(db):
    from scripts import reextract_skills as script

    cv = _seed(db)

    report = run(script.reextract(db, apply=True))

    assert run(db.cvs.find_one({"_id": cv}))["extracted_skills"] == ["docker", "python", "pytorch"]
    app = run(db.applications.find_one({}))
    assert app["cv_snapshot"]["extracted_skills"] == ["docker", "python", "pytorch"]
    assert app["ai_score"]["total_score"] == 71.0  # scores are left to the rescore
    assert run(db.skills.find_one({"canonical_name": "illustrator"}))["aliases"] == ["adobe illustrator"]
    assert run(db.config_versions.find_one({"_id": "versions"}))["skills"] == 1  # running servers reload
    assert report["applications"] == 1 and report["aliases_removed"] == 1
    assert run(script.reextract(db, apply=True))["changed"] == []  # running it again changes nothing
