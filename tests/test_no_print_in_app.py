"""P3-1d: the application logs through `logging`, never `print`.

print() bypassed the log level and format, and the ghost-profile merge printed the user's
e-mail address. This test fails if a print() call comes back anywhere under app/.
"""
import ast
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent / "app"


def test_no_print_calls_under_app():
    offenders = []
    for path in sorted(APP_DIR.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "print":
                offenders.append(f"{path.relative_to(APP_DIR.parent)}:{node.lineno}")
    assert offenders == []


def test_ghost_merge_logs_user_id_not_email(db, caplog):
    import logging
    from bson import ObjectId
    from app.services.domain.auth_service import AuthService
    from tests.conftest import run

    run(db.cvs.insert_one({"_id": ObjectId(), "candidate_info": {"email": "ghost@example.com"}, "owner_user_id": None}))
    with caplog.at_level(logging.INFO):
        run(AuthService.merge_ghost_profiles("user-123", "ghost@example.com"))

    assert "user-123" in caplog.text
    assert "ghost@example.com" not in caplog.text
