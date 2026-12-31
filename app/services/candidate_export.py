"""The candidate list of one job as a file for HR (Excel, or CSV for other software).

Status, tier and source are written in Vietnamese and dates in Vietnam time. People who withdrew
or were rejected are not ranked: in Excel they are on a second sheet.
"""
import csv
import io
import os
from datetime import datetime, timezone

from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from app.schemas.common_schema import ApplicationSource, ApplicationStatus as S
from app.services.application_workflow import STATUS_LABELS, VN_TZ, as_utc

XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
UNRANKED = {S.REJECTED.value, S.WITHDRAWN.value}
SOURCE_LABELS = {ApplicationSource.APPLICANT_APPLY.value: "Ứng viên tự nộp",
                 ApplicationSource.HR_SOURCED.value: "HR đưa vào"}
TIER_LABELS = {"STRONG_MATCH": "Rất phù hợp", "POTENTIAL_MATCH": "Có tiềm năng", "NOT_RECOMMENDED": "Chưa phù hợp"}
ROUND_LABELS = {"scheduled": "sắp diễn ra", "completed": "đã xong", "cancelled": "đã hủy", "no_show": "vắng mặt"}

# (header, width in Excel)
COLUMNS = [
    ("Hạng", 7), ("Họ tên", 26), ("Số điện thoại", 16), ("Email", 30), ("Trạng thái", 14), ("Nhận việc", 13),
    ("Ngày đi làm", 13), ("Thử việc", 18), ("Giấy tờ", 11),
    ("Tổng điểm", 11), ("Xếp loại", 15), ("Kỹ năng", 10), ("Kinh nghiệm", 13), ("Học vấn", 10),
    ("Ngữ nghĩa", 11), ("Điểm phạt", 11), ("Cảnh báo gian lận", 18), ("Số năm KN", 11),
    ("Vị trí gần nhất", 24), ("Kỹ năng khớp", 36), ("Kỹ năng còn thiếu", 36), ("Phỏng vấn", 40),
    ("Câu trả lời khi nộp đơn", 44),    ("Ghi chú", 40), ("Lý do từ chối", 30), ("Nguồn", 17), ("Ngày nộp", 17), ("File CV", 28),
]
HEADERS = [name for name, _ in COLUMNS]
WRAPPED = {"Kỹ năng khớp", "Kỹ năng còn thiếu", "Phỏng vấn", "Câu trả lời khi nộp đơn", "Ghi chú", "Lý do từ chối"}
HEADER_ROW = 4


def _date(value) -> datetime | None:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:  # stored dates are UTC (as_utc() reads a naive date as Vietnam time)
        value = value.replace(tzinfo=timezone.utc)
    return as_utc(value).astimezone(VN_TZ)


def _date_text(value) -> str:
    local = _date(value)
    return f"{local:%d/%m/%Y %H:%M}" if local else ""


def _note_text(note) -> str:
    if isinstance(note, dict):
        return str(note.get("content") or note.get("note") or note.get("text") or "")
    return str(note or "")


def _day_text(value) -> str | None:
    return _date_text(value).split(" ")[0] if value else None


def _answers_text(app: dict) -> str:
    said = {"yes": "Có", "no": "Không"}
    return "\n".join(f"{a.get('question')}: {said.get(a.get('answer'), a.get('answer')) if a.get('kind') == 'yes_no' else a.get('answer')}"
                     for a in app.get("screening_answers") or [] if isinstance(a, dict))


def _row(rank, app: dict, rounds: list) -> list:
    snap = app.get("cv_snapshot") or {}
    info = snap.get("candidate_info") or {}
    score = app.get("ai_score") or {}
    parts = score.get("score_breakdown") or {}
    details = [d for d in score.get("skill_details") or [] if isinstance(d, dict) and d.get("skill")]
    status = app.get("status") or S.NEW.value
    work = app.get("onboarding") or {}
    papers = work.get("documents") or []
    interviews = "; ".join(
        f"{r.get('round_name') or 'Phỏng vấn'}: {_date_text(r.get('scheduled_time'))}"
        f" ({ROUND_LABELS.get(r.get('status'), r.get('status') or '')})" for r in rounds)
    return [
        rank,
        info.get("full_name") or snap.get("display_name") or snap.get("filename"),
        info.get("phone"), info.get("email"),
        STATUS_LABELS.get(status, status),
        {"started": "Đã đi làm", "no_show": "Không đến"}.get(work.get("result")),
        _day_text(work.get("start_date")),
        {"passed": "Đạt", "failed": "Không đạt"}.get(work.get("probation_result"))
        or (f"{'Gia hạn đến' if work.get('probation_result') == 'extended' else 'Đến'} {_day_text(work['probation_end'])}" if work.get("probation_end")
            else "Gia hạn" if work.get("probation_result") == "extended" else None),
        f"Đủ {len(papers)}" if papers and all(p.get("done") for p in papers) else f"Thiếu {sum(not p.get('done') for p in papers)}" if papers else None,
        score.get("total_score"), TIER_LABELS.get(score.get("match_tier"), score.get("match_tier")),
        parts.get("skills_score"), parts.get("experience_score"), parts.get("education_score"),
        parts.get("nlp_score"), parts.get("penalty_score"),
        "Có" if (info.get("fraud_analysis") or {}).get("detected") else "",
        info.get("years_of_experience"), info.get("current_job_title"),
        ", ".join(d["skill"] for d in details if d.get("matched")),
        ", ".join(d["skill"] for d in details if not d.get("matched")),
        interviews,
        _answers_text(app),
        "\n".join(filter(None, (_note_text(n) for n in app.get("notes") or []))),
        app.get("rejection_reason") if status == S.REJECTED.value else None,
        SOURCE_LABELS.get(app.get("source"), app.get("source")),
        _date_text(app.get("applied_at")),
        snap.get("filename"),
    ]


def build_rows(applications: list, rounds_by_application: dict) -> tuple[list, list]:
    """(ranked rows, rows of rejected and withdrawn people); `applications` are sorted by score."""
    ranked, others = [], []
    for app in applications:
        rounds = rounds_by_application.get(str(app.get("_id") or app.get("id")), [])
        if app.get("status") in UNRANKED:
            others.append(_row(None, app, rounds))
        else:
            ranked.append(_row(len(ranked) + 1, app, rounds))
    return ranked, others


def _csv_safe(value) -> str:
    # A cell starting with = + - @ is run as a formula by Excel (CSV injection).
    text = "" if value is None else str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@") else text


def to_csv(ranked: list, others: list) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(HEADERS)
    for row in ranked + others:
        writer.writerow([_csv_safe(v) for v in row])
    return ("\ufeff" + buf.getvalue()).encode("utf-8")  # BOM so Excel reads UTF-8 correctly


def _write(ws, row: int, column: int, value):
    cell = ws.cell(row=row, column=column)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        cell.value = value
    elif value not in (None, ""):
        cell.value = ILLEGAL_CHARACTERS_RE.sub("", str(value))
        cell.data_type = "s"  # always text: "=..." is never a formula, "0912..." keeps its 0
        cell.number_format = "@"
    return cell


def _fill_sheet(ws, job_title: str, subtitle: str, rows: list, columns: list = COLUMNS):
    _write(ws, 1, 1, job_title).font = Font(bold=True, size=14)
    _write(ws, 2, 1, subtitle)
    for column, (name, width) in enumerate(columns, start=1):
        cell = _write(ws, HEADER_ROW, column, name)
        cell.font = Font(bold=True)
        cell.fill = PatternFill("solid", fgColor="E5E7EB")
        cell.alignment = Alignment(vertical="center", wrap_text=True)
        ws.column_dimensions[get_column_letter(column)].width = width
    for r, row in enumerate(rows, start=HEADER_ROW + 1):
        for column, value in enumerate(row, start=1):
            cell = _write(ws, r, column, value)
            cell.alignment = Alignment(vertical="top", wrap_text=columns[column - 1][0] in WRAPPED)
    ws.freeze_panes = ws.cell(row=HEADER_ROW + 1, column=3)  # headers, rank and name stay visible
    ws.auto_filter.ref = f"A{HEADER_ROW}:{get_column_letter(len(columns))}{HEADER_ROW + len(rows)}"


def company_xlsx(company_name: str, jobs: dict, applications: list, rounds_by_application: dict) -> bytes:
    """All applications of a company in one sheet: the job first, no rank across jobs."""
    book = Workbook()
    ws = book.active
    ws.title = "Tất cả ứng viên"
    columns = [("Tin tuyển dụng", 32)] + COLUMNS[1:]
    rows = [[(jobs.get(a.get("job_id")) or {}).get("title") or "Tin đã xóa",
             *_row(None, a, rounds_by_application.get(str(a.get("_id") or a.get("id")), []))[1:]] for a in applications]
    _fill_sheet(ws, company_name, f"Xuất lúc {_date_text(datetime.now(timezone.utc))} · {len(rows)} hồ sơ", rows, columns)
    buf = io.BytesIO()
    book.save(buf)
    return buf.getvalue()


def to_xlsx(job: dict, ranked: list, others: list, now: datetime | None = None) -> bytes:
    title = job.get("title") or "Tin tuyển dụng"
    exported = f"Xuất lúc {_date_text(now or datetime.now(timezone.utc))}"
    # The page asks for a login, unlike a link to the CV file itself.
    page = f"{os.getenv('FRONTEND_URL', '').rstrip('/') or 'http://localhost:3000'}/hr/jobs/{job.get('id')}"
    book = Workbook()
    main = book.active
    main.title = "Xếp hạng"
    _fill_sheet(main, title, f"{exported} · {len(ranked)} ứng viên · Xem hồ sơ: {page}", ranked)
    if others:
        _fill_sheet(book.create_sheet("Từ chối, đã rút"), title,
                    f"{exported} · {len(others)} ứng viên bị từ chối hoặc đã rút đơn", others)
    buf = io.BytesIO()
    book.save(buf)
    return buf.getvalue()
