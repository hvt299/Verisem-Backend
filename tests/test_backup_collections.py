"""The backup must mirror the database: every collection (including system_settings,
skills, ...) is written to backups/, with a manifest of document counts.
"""
import importlib.util
import json
from pathlib import Path

from bson import ObjectId
from mongomock_motor import AsyncMongoMockClient

from tests.conftest import run

ROOT = Path(__file__).resolve().parents[1]


def _module():
    spec = importlib.util.spec_from_file_location("backup_collections", ROOT / "scripts" / "backup_collections.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_backup_contains_every_collection_with_counts(tmp_path):
    db = AsyncMongoMockClient()["verisem_test"]
    run(db.users.insert_many([{"email": "a@example.com"}, {"email": "b@example.com"}]))
    run(db.system_settings.insert_one({"setting_type": "global_config", "industry_weights": {"it": [0.5, 0.2, 0.25, 0.05, 0.35]}}))
    run(db.skills.insert_one({"canonical_name": "Python", "ref": ObjectId()}))

    out = Path(run(_module().backup_database(db, str(tmp_path))))

    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["collections"].keys() == {"users", "system_settings", "skills"}
    assert {k: v["count"] for k, v in manifest["collections"].items()} == {"users": 2, "system_settings": 1, "skills": 1}
    settings = json.loads((out / "system_settings.json").read_text(encoding="utf-8"))
    assert settings[0]["industry_weights"]["it"] == [0.5, 0.2, 0.25, 0.05, 0.35]
    assert isinstance(json.loads((out / "skills.json").read_text(encoding="utf-8"))[0]["_id"], str)
