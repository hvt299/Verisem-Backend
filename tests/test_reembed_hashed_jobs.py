"""P0-11: 131/211 job vectors in the demo DB are hash projections written by the old
sync_bge_embeddings.py fallback, not BGE-M3. scripts/reembed_hashed_jobs.py replaces
only those, with real BGE-M3 vectors from the Colab service; it never touches a job
that already has a real vector (the 5 benchmark jobs of Chapter 4), never falls back
to a fake vector, and writes nothing unless --apply is given.
"""
import importlib.util
from pathlib import Path

import numpy as np
import pytest
from bson import ObjectId
from mongomock_motor import AsyncMongoMockClient

from tests.conftest import run

ROOT = Path(__file__).resolve().parents[1]


def _module():
    spec = importlib.util.spec_from_file_location("reembed_hashed_jobs", ROOT / "scripts" / "reembed_hashed_jobs.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _dense(seed=0):
    v = np.random.default_rng(seed).normal(size=1024)
    return (v / np.linalg.norm(v)).tolist()


def _hashed():
    v = [0.0] * 1024
    v[3], v[700] = 0.8, 0.6
    return v


def test_hash_vectors_are_detected():
    m = _module()
    assert m.is_hashed(_hashed())
    assert m.is_hashed([]) and m.is_hashed(None)
    assert m.is_hashed(_dense()[:512])  # wrong dimension
    assert not m.is_hashed(_dense())


def test_only_real_embeddings_are_accepted():
    m = _module()
    assert m.is_valid_embedding(_dense())
    for bad in ([], [0.0] * 1024, _hashed(), _dense()[:768], ["x"] * 1024):
        assert not m.is_valid_embedding(bad)


def _db():
    db = AsyncMongoMockClient()["verisem_test"]
    ids = {"bench": ObjectId(), "demo1": ObjectId(), "demo2": ObjectId()}
    run(db.jobs.insert_many([
        {"_id": ids["bench"], "job_key": "job_it_fullstack_fpt", "title": "Fullstack", "jd_vector_ref": _dense(1)},
        {"_id": ids["demo1"], "title": "Kế toán", "industry": "finance", "jd_vector_ref": _hashed()},
        {"_id": ids["demo2"], "title": "Lái xe", "industry": "driver", "jd_vector_ref": _hashed()},
    ]))
    return db, ids


def test_dry_run_writes_nothing():
    m = _module()
    db, ids = _db()
    calls = []

    async def embed(text):
        calls.append(text)
        return _dense(9)

    report = run(m.reembed(db, embed, apply=False))

    assert report["candidates"] == 2 and report["updated"] == 0
    assert calls == []  # a dry run does not even call the model
    assert m.is_hashed(run(db.jobs.find_one({"_id": ids["demo1"]}))["jd_vector_ref"])


def test_apply_replaces_only_hashed_vectors():
    m = _module()
    db, ids = _db()
    bench_before = run(db.jobs.find_one({"_id": ids["bench"]}))["jd_vector_ref"]

    async def embed(text):
        return _dense(9)

    report = run(m.reembed(db, embed, apply=True))

    assert report == {**report, "candidates": 2, "updated": 2, "failed": []}
    assert run(db.jobs.find_one({"_id": ids["bench"]}))["jd_vector_ref"] == bench_before
    for k in ("demo1", "demo2"):
        assert not m.is_hashed(run(db.jobs.find_one({"_id": ids[k]}))["jd_vector_ref"])


def test_failed_embedding_is_reported_not_faked():
    m = _module()
    db, ids = _db()

    async def embed(text):
        return [] if "Lái xe" in text else _dense(9)

    report = run(m.reembed(db, embed, apply=True))

    assert report["updated"] == 1 and report["failed"] == [str(ids["demo2"])]
    assert run(db.jobs.find_one({"_id": ids["demo2"]}))["jd_vector_ref"] == _hashed()


def test_embedding_text_is_the_one_the_app_uses():
    from app.services.vector_engine import compress_jd_data
    m = _module()
    db, ids = _db()
    seen = []

    async def embed(text):
        seen.append(text)
        return _dense(9)

    run(m.reembed(db, embed, apply=True))
    job = run(db.jobs.find_one({"_id": ids["demo1"]}))
    assert compress_jd_data(job) in seen


def test_script_has_no_hash_fallback():
    src = (ROOT / "scripts" / "reembed_hashed_jobs.py").read_text(encoding="utf-8")
    assert "hash(" not in src and "generate_deterministic_embedding" not in src
