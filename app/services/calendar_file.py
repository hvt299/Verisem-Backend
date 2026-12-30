"""An interview round as an .ics file, so that Google Calendar, Outlook and phones can add it."""
from datetime import datetime, timedelta, timezone

from app.services.application_workflow import as_utc


def _text(value) -> str:
    return (str(value or "").replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")
            .replace("\r\n", "\\n").replace("\n", "\\n").replace("\r", "\\n"))


def _fold(line: str) -> str:
    """RFC 5545: at most 75 bytes per line; continuation lines start with a space."""
    parts, current, size = [], "", 0
    for char in line:
        width = len(char.encode("utf-8"))
        if size + width > (75 if not parts else 74):
            parts.append(current)
            current, size = "", 0
        current += char
        size += width
    parts.append(current)
    return "\r\n ".join(parts)


def _stamp(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return f"{as_utc(value):%Y%m%dT%H%M%SZ}"


def interview_ics(interview: dict, job_title: str, company_name: str) -> bytes:
    start = interview["scheduled_time"]
    end = start + timedelta(minutes=interview.get("duration_minutes") or 60)
    cancelled = interview.get("status") == "cancelled"
    details = [f"Vị trí: {job_title}", f"Công ty: {company_name}"]
    if interview.get("meeting_url"):
        details.append(f"Link tham gia: {interview['meeting_url']}")
    if interview.get("message"):
        details.append(str(interview["message"]))
    lines = [
        "BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Verisem//Interview//VI", "CALSCALE:GREGORIAN",
        f"METHOD:{'CANCEL' if cancelled else 'PUBLISH'}", "BEGIN:VEVENT",
        # The same UID with a higher SEQUENCE replaces the event after a new time or a cancellation.
        f"UID:interview-{interview.get('id') or interview.get('_id')}@verisem",
        f"SEQUENCE:{len(interview.get('reschedule_history') or []) + (1 if cancelled else 0)}",
        f"DTSTAMP:{_stamp(datetime.now(timezone.utc))}",
        f"DTSTART:{_stamp(start)}", f"DTEND:{_stamp(end)}",
        f"SUMMARY:{_text((interview.get('round_name') or 'Phỏng vấn') + ' - ' + job_title + ' - ' + company_name)}",
        f"LOCATION:{_text(interview.get('location') or interview.get('meeting_url') or 'Online')}",
        f"DESCRIPTION:{_text(chr(10).join(details))}",
        f"STATUS:{'CANCELLED' if cancelled else 'CONFIRMED'}",
        "END:VEVENT", "END:VCALENDAR",
    ]
    return ("\r\n".join(_fold(line) for line in lines) + "\r\n").encode("utf-8")
