"""P1-2 / COR-06: an administrator can save the industry weight matrix / credit costs,
the change is persisted, the cache is refreshed and the scoring engine sees it.
"""
import re
from pathlib import Path

import pytest

from tests.conftest import run

URL = "/api/v1/admin/system/settings"
FE_SERVICE = Path(__file__).resolve().parents[2] / "Verisem-Web" / "features" / "admin" / "admin.service.ts"


@pytest.fixture
def engine_settings():
    from app.services import nlp_engine
    saved = {k: v for k, v in nlp_engine.GLOBAL_SYSTEM_SETTINGS.items()}
    yield nlp_engine.GLOBAL_SYSTEM_SETTINGS
    nlp_engine.GLOBAL_SYSTEM_SETTINGS.clear()
    nlp_engine.GLOBAL_SYSTEM_SETTINGS.update(saved)


def _seed(db):
    run(db.system_settings.insert_one({
        "setting_type": "global_config",
        "industry_weights": {"it": [0.4, 0.3, 0.2, 0.1]},
        "action_costs": {"generate_interview_questions": 2},
        "payment_config": {"bank_id": "MB"},
    }))


def test_admin_saves_weights_and_engine_uses_them(client, db, make_user, engine_settings):
    _seed(db)
    _, headers = make_user("admin")
    current = client.get(URL, headers=headers).json()["data"]
    current["industry_weights"]["it"] = [0.5, 0.2, 0.2, 0.1]  # the FE sends the whole object back

    r = client.put(URL, json=current, headers=headers)

    assert r.status_code == 200, r.text
    assert client.get(URL, headers=headers).json()["data"]["industry_weights"]["it"] == [0.5, 0.2, 0.2, 0.1]
    assert engine_settings["industry_weights"]["it"] == [0.5, 0.2, 0.2, 0.1]
    assert run(db.system_settings.count_documents({})) == 1


def test_first_save_creates_the_settings_document(client, db, make_user, engine_settings):
    _, headers = make_user("admin")

    r = client.put(URL, json={"action_costs": {"generate_interview_questions": 3}}, headers=headers)

    assert r.status_code == 200, r.text
    doc = run(db.system_settings.find_one({"setting_type": "global_config"}))
    assert doc["action_costs"] == {"generate_interview_questions": 3}


def test_non_admin_cannot_change_settings(client, db, make_user):
    _seed(db)
    _, headers = make_user("hr_owner")
    assert client.put(URL, json={"action_costs": {}}, headers=headers).status_code == 403


@pytest.mark.skipif(not FE_SERVICE.is_file(), reason="Verisem-Web checkout not next to the backend")
def test_frontend_calls_an_existing_backend_route():
    from app.main import app

    src = FE_SERVICE.read_text(encoding="utf-8")
    m = re.search(r"updateSystemSettings\([^)]*\)\s*{\s*const response = await apiClient\.(\w+)\('([^']+)'", src)
    assert m, "updateSystemSettings call not found"
    method, path = m.group(1).lower(), "/api/v1" + m.group(2)
    paths = app.openapi()["paths"]  # app.routes does not list included routers in this FastAPI version
    assert method in paths.get(path, {}), f"FE calls {method.upper()} {path}, which the backend does not expose"
