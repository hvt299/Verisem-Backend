"""Download the CV files of a job: one file, or a .zip of many, named after the candidate."""
import asyncio
import io
import logging
import os
import re
import tempfile
import zipfile

import unidecode

from app.schemas.common_schema import ApplicationStatus as S
from app.services import storage_service
from app.services.application_workflow import candidate_name

logger = logging.getLogger(__name__)

MAX_FILES = 100
MAX_CV_BYTES = 10 * 1024 * 1024
PARALLEL_DOWNLOADS = 4
PREFIX = {S.REJECTED.value: "TuChoi", S.WITHDRAWN.value: "DaRut"}


async def load(file_url: str) -> bytes:
    if storage_service.is_private_file_url(file_url):
        return await storage_service.fetch_private_file(file_url, MAX_CV_BYTES)
    content, _ = await storage_service.fetch_document_from_url(file_url, MAX_CV_BYTES)  # checks SSRF
    return content


def _slug(name: str) -> str:
    words = re.findall(r"[A-Za-z0-9]+", unidecode.unidecode(name or ""))
    return "".join(w[:1].upper() + w[1:] for w in words)[:60] or "UngVien"


def file_name(application: dict, content: bytes, rank: int | None = None) -> str:
    """01_NguyenVanA_82.pdf: the same rank as in the Excel list."""
    score = (application.get("ai_score") or {}).get("total_score")
    parts = [f"{rank:02d}" if rank else PREFIX.get(application.get("status")), _slug(candidate_name(application)),
             str(round(score)) if isinstance(score, (int, float)) else None]
    ext = storage_service.sniff_general_upload_type(content)
    if not ext:
        original = (application.get("cv_snapshot") or {}).get("filename") or ""
        ext = os.path.splitext(original)[1].lower() if re.search(r"\.(pdf|docx?)$", original, re.I) else ".pdf"
    return "_".join(p for p in parts if p) + ext


async def build_zip(items: list, extra_files: dict) -> tuple[str, int]:
    """Write `items` [(rank, application)] to a temporary .zip; returns (path, files that failed).
    A few files at a time and straight to disk: 100 CVs do not fit in the memory of a small server."""
    fd, path = tempfile.mkstemp(suffix=".zip", prefix="verisem_cv_")
    failed, used = [], set()
    try:
        with os.fdopen(fd, "wb") as raw, zipfile.ZipFile(raw, "w", zipfile.ZIP_STORED) as archive:
            for start in range(0, len(items), PARALLEL_DOWNLOADS):
                batch = items[start:start + PARALLEL_DOWNLOADS]
                urls = [(a.get("cv_snapshot") or {}).get("file_url") for _, a in batch]
                results = await asyncio.gather(*(load(u) if u else _missing() for u in urls), return_exceptions=True)
                for (rank, application), content in zip(batch, results):
                    if isinstance(content, BaseException):
                        if not isinstance(content, Exception):
                            raise content
                        logger.warning("CV of application %s not downloaded: %s", application.get("id"), type(content).__name__)
                        failed.append(f"{rank or '-'}. {candidate_name(application)}")
                        continue
                    name = file_name(application, content, rank)
                    stem, ext = os.path.splitext(name)
                    copy = 2
                    while name in used:
                        name, copy = f"{stem}_{copy}{ext}", copy + 1
                    used.add(name)
                    await asyncio.to_thread(archive.writestr, name, content)
            for name, content in extra_files.items():
                archive.writestr(name, content)
            if failed:
                text = io.StringIO()
                text.write("Không tải được CV của các ứng viên sau (file đã xóa hoặc link không mở được):\r\n")
                text.write("\r\n".join(failed))
                archive.writestr("CV_KHONG_TAI_DUOC.txt", ("\ufeff" + text.getvalue()).encode("utf-8"))
    except BaseException:
        remove(path)
        raise
    return path, len(failed)


async def _missing() -> bytes:
    raise FileNotFoundError("application without a file")


def remove(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        logger.warning("Temporary file not removed: %s", path)
