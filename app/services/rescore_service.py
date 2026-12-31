"""Asynchronous re-scoring of every application of a job (P2-2: COR-01, SEC-09).

rescore_job_applications(job_id) depends on nothing but the job id: it reads the job as stored
in the database, so it can run from a BackgroundTask or from the QStash webhook. Authorisation
is the caller's job (the endpoints check the HR user before queueing).

enqueue_rescore() publishes the job id to Upstash QStash when QSTASH_TOKEN is set; QStash then
calls POST /api/v1/jobs/internal/webhook/rescore. If QStash is not configured or the publish
fails, the work runs in a FastAPI BackgroundTask instead. The job carries rescore_status:
queued -> running -> done | failed, with rescored_count and rescored_at.
"""
from fastapi.concurrency import run_in_threadpool
import asyncio
import logging
import os
import time
from datetime import datetime, timezone

import httpx
from bson import ObjectId
from fastapi import BackgroundTasks

from app.database.config import Collections, db_instance
from app.repositories.application_repository import ApplicationRepository
from app.repositories.cv_repository import CVRepository
from app.repositories.job_repository import JobRepository
from app.services.ai_scoring_service import _skill_names, build_scoring_input
from app.services.data_rights import stopped
from app.services.nlp_engine import remove_flagged_text, score_cv
from app.services.vector_engine import compress_cv_data, compress_jd_data, get_cv_embeddings, get_embedding

logger = logging.getLogger(__name__)

QSTASH_TOKEN = os.getenv("QSTASH_TOKEN", "")
QSTASH_URL = os.getenv("QSTASH_URL", "https://qstash-eu-central-1.upstash.io")
BACKEND_URL = os.getenv("BACKEND_URL", "http://localhost:8000")
WEBHOOK_PATH = "/api/v1/jobs/internal/webhook/rescore"


def webhook_url() -> str:
    return f"{BACKEND_URL.rstrip('/')}{WEBHOOK_PATH}"


def qstash_publish_url() -> str:
    # QStash API: POST {QSTASH_URL}/v2/publish/{destination URL}
    return f"{QSTASH_URL.rstrip('/')}/v2/publish/{webhook_url()}"


async def _set_status(job_id: str, status: str, **extra):
    await JobRepository.update_custom({"_id": ObjectId(job_id)}, {"$set": {"rescore_status": status, **extra}})


async def _missing_job_vector(job: dict) -> None:
    """The job was saved while the embedding service was off: ask for its vector again."""
    if job.get("jd_vector_ref"):
        return
    vector = await get_embedding(compress_jd_data(job))
    if vector:
        job["jd_vector_ref"] = vector
        await JobRepository.update_custom({"_id": ObjectId(job["id"])}, {"$set": {"jd_vector_ref": vector}})


async def _missing_cv_vector(cv: dict) -> None:
    if cv.get("cv_vector_ref") or not cv.get("raw_text"):
        return
    info = cv.get("candidate_info") or {}
    text = remove_flagged_text(cv["raw_text"], info.get("fraud_analysis"))
    vectors = await get_cv_embeddings(compress_cv_data(text, info, _skill_names(cv.get("extracted_skills"))))
    if vectors:
        cv["cv_vector_ref"] = vectors
        await CVRepository.update_custom({"_id": ObjectId(cv["id"])}, {"$set": {"cv_vector_ref": vectors}}, include_deleted=True)


def has_vectors(cv: dict, job: dict) -> bool:
    return bool(cv.get("cv_vector_ref")) and bool(job.get("jd_vector_ref"))


FILL_WAIT_SECONDS = 8      # an applicant is waiting for the score
FILL_RETRY_SECONDS = 120   # leave a service that does not answer alone for a while
_no_fill_before = 0.0
_fills: set = set()        # asyncio keeps only weak references to running tasks


async def fill_missing_vectors(cv: dict, job: dict) -> bool:
    """For a self-score: a CV or a job saved while the embedding service was off gets its vector now.
    Returns whether both have one. What takes too long goes on in the background and is there next time."""
    global _no_fill_before
    if has_vectors(cv, job) or time.monotonic() < _no_fill_before:
        return has_vectors(cv, job)

    async def fill(cv_copy: dict, job_copy: dict):
        await _missing_job_vector(job_copy)
        if job_copy.get("jd_vector_ref"):  # do not wait for a dead service once more
            await _missing_cv_vector(cv_copy)
        return cv_copy, job_copy

    task = asyncio.create_task(fill(dict(cv), dict(job)))
    _fills.add(task)
    task.add_done_callback(_fills.discard)
    done, _ = await asyncio.wait({task}, timeout=FILL_WAIT_SECONDS)
    if done and not task.exception():
        filled_cv, filled_job = task.result()
        cv["cv_vector_ref"], job["jd_vector_ref"] = filled_cv.get("cv_vector_ref"), filled_job.get("jd_vector_ref")
    elif done:
        logger.warning("Filling a missing vector failed: %s", task.exception())
    if not has_vectors(cv, job) and cv.get("raw_text"):  # without text there is nothing to embed
        _no_fill_before = time.monotonic() + FILL_RETRY_SECONDS
    return has_vectors(cv, job)


async def rescore_job_applications(job_id: str) -> int:
    """Re-score all applications of the job with the job as currently stored. Returns the count."""
    job = await JobRepository.get_by_id(job_id)
    if not job:
        logger.warning("Rescore skipped: job %s not found", job_id)
        return 0
    await _set_status(job_id, "running")
    processed = 0
    try:
        await _missing_job_vector(job)
        embedding_on = bool(job.get("jd_vector_ref"))  # do not wait for a dead service once per CV
        cursor = db_instance.db[Collections.APPLICATIONS].find({"job_id": job_id, "deleted_at": None})
        async for app in cursor:  # streamed, not loaded into memory
            cv_id = (app.get("cv_snapshot") or {}).get("cv_document_id") or app.get("cv_id")
            cv_record = await CVRepository.get_by_id(cv_id, include_deleted=True) if cv_id else None  # BUG-08: kept for applications
            if not cv_record or cv_record.get("erased_at"):  # account deleted: keep the last score
                continue
            if app.get("applicant_anonymized_at") or await stopped([cv_record.get("owner_user_id")]):  # consent withdrawn
                continue
            if embedding_on:
                await _missing_cv_vector(cv_record)
            new_score = await run_in_threadpool(score_cv, build_scoring_input(cv_record, job.get("jd_search_text", "")), job)
            await ApplicationRepository.update_by_query({"_id": app["_id"]}, {"$set": {"ai_score": new_score}})
            processed += 1
    except Exception:
        logger.exception("Rescore failed for job %s after %d applications", job_id, processed)
        await _set_status(job_id, "failed", rescored_count=processed, rescored_at=datetime.now(timezone.utc))
        return processed
    await _set_status(job_id, "done", rescored_count=processed, rescored_at=datetime.now(timezone.utc))
    logger.info("Rescored %d applications for job %s", processed, job_id)
    return processed


async def _publish_to_qstash(job_id: str) -> None:
    async with httpx.AsyncClient(timeout=10) as client:
        resp = await client.post(
            qstash_publish_url(),
            headers={"Authorization": f"Bearer {QSTASH_TOKEN}", "Content-Type": "application/json"},
            json={"job_id": job_id},
        )
        resp.raise_for_status()


async def enqueue_rescore(job_id: str, background_tasks: BackgroundTasks) -> str:
    """Queue the re-scoring of a job. Returns "qstash" or "background"."""
    await _set_status(job_id, "queued", rescore_requested_at=datetime.now(timezone.utc))
    from app.core import security  # the webhook only accepts calls when a signing key is configured
    if QSTASH_TOKEN and security.receiver is not None:
        try:
            await _publish_to_qstash(job_id)
            return "qstash"
        except Exception as e:
            logger.warning("QStash publish failed for job %s (%s); falling back to a background task", job_id, e)
    background_tasks.add_task(rescore_job_applications, job_id)
    return "background"
