"""Repository hygiene: no secrets in git or in the Docker image, and every
environment variable the code reads is documented in .env.example.
backups/ (hand-made demo data, used by experiments/) is versioned on purpose.
"""
import os
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENV_EXAMPLE = ROOT / ".env.example"
FORBIDDEN = re.compile(r"(^|/)(\.env(\..*)?|venv/.*|node_modules/.*)$")
ENV_READ = re.compile(r"""os\.(?:getenv|environ\.get|environ\[)\(?\s*['"]([A-Z][A-Z0-9_]*)['"]""")


def _git(*args):
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True)


def _example_keys():
    keys = {}
    for line in ENV_EXAMPLE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            k, _, v = line.partition("=")
            keys[k.strip()] = v.strip()
    return keys


def test_no_secret_files_tracked():
    tracked = _git("ls-files").stdout.splitlines()
    bad = [f for f in tracked if FORBIDDEN.search(f) and not f.endswith(".env.example")]
    assert bad == [], f"{len(bad)} forbidden tracked files, e.g. {bad[:3]}"


def test_gitignore_covers_secrets_but_not_example_or_backups():
    for p in (".env", ".env.local", "venv/x"):
        assert _git("check-ignore", "-q", "--no-index", p).returncode == 0, f"{p} not ignored"
    for p in (".env.example", "backups/backup_x/jobs.json"):
        assert _git("check-ignore", "-q", "--no-index", p).returncode == 1, f"{p} must not be ignored"


def test_dockerignore_excludes_secrets_and_backups():
    lines = {l.strip() for l in (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()}
    assert {".env*", "backups/"} <= lines
    assert "!.env.example" not in lines or ".env*" in lines


def test_env_example_lists_every_variable_with_empty_values():
    used = set()
    for py in list((ROOT / "app").rglob("*.py")) + list((ROOT / "scripts").rglob("*.py")):
        used |= set(ENV_READ.findall(py.read_text(encoding="utf-8", errors="ignore")))
    keys = _example_keys()
    assert used - keys.keys() == set(), f"missing in .env.example: {sorted(used - keys.keys())}"
    assert {k: v for k, v in keys.items() if v} == {}, "values must be empty in .env.example"


def test_every_app_module_is_used():
    """Dead modules (never imported anywhere) must not accumulate in app/."""
    import re
    root = Path(__file__).resolve().parents[1]
    sources = {p: p.read_text(encoding="utf-8") for p in root.glob("app/**/*.py")}
    sources.update({p: p.read_text(encoding="utf-8") for p in root.glob("scripts/*.py")})
    unused = []
    for path in sources:
        rel = path.relative_to(root).as_posix()
        if path.name in ("__init__.py", "main.py") or not rel.startswith("app/"):
            continue
        word = re.compile(rf"\b{re.escape(path.stem)}\b")
        if not any(word.search(text) for other, text in sources.items() if other != path):
            unused.append(rel)
    assert unused == []


def test_tests_never_see_real_secrets():
    """conftest must neutralise .env / .env.local (env.py loads .env.local with override=True)."""
    import app.core.env  # noqa: F401  (runs the loaders)
    from app.services import llm_service

    assert llm_service.client is None and not os.environ.get("GEMINI_API_KEY")
    assert os.environ["MONGO_URL"].startswith("mongodb://127.0.0.1:1/")
