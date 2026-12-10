"""P3-1c, SEC-10: user text in HTML emails is escaped.

Before the fix names, job titles, HR notes, ticket replies and the interview meeting link
were pasted into the HTML as is, so anyone who controls one of them (a candidate's name,
an HR note, a `javascript:` meeting link) could inject markup or a phishing link into a
Verisem-branded email. The ticket reply email also showed the literal text
"{ticket_id}" instead of the ticket number.
"""
from app.services import email_service as es

EVIL = '<a href="https://evil.example/login">Đăng nhập lại</a><script>x()</script>'


class _Tasks:
    def __init__(self):
        self.calls = []

    def add_task(self, fn, *args):
        self.calls.append(args)

    @property
    def html(self):
        return self.calls[-1][2]


def _assert_inert(html):
    assert "evil.example/login\">" not in html
    assert "<script>" not in html
    assert "&lt;script&gt;" in html


def test_status_notification_escapes_name_title_and_message():
    t = _Tasks()
    es.send_notification_email(t, "a@example.com", EVIL, EVIL, "Phỏng vấn", EVIL, "app1")
    _assert_inert(t.html)


def test_interview_email_escapes_note_location_and_names():
    t = _Tasks()
    es.send_interview_email(t, "a@example.com", EVIL, "Dev", EVIL, "10:00 05/12/2026", EVIL,
                            meeting_link="https://meet.google.com/abc-defg-hij", custom_message=EVIL)
    _assert_inert(t.html)
    assert 'href="https://meet.google.com/abc-defg-hij"' in t.html


def test_interview_email_never_links_a_non_http_meeting_url():
    t = _Tasks()
    es.send_interview_email(t, "a@example.com", "An", "Dev", "Acme", "10:00", "Online",
                            meeting_link='javascript:alert(1)" onclick="x', custom_message=None)
    assert 'href="javascript:' not in t.html
    assert 'onclick="x' not in t.html


def test_meeting_link_with_quotes_cannot_break_out_of_href():
    t = _Tasks()
    es.send_interview_email(t, "a@example.com", "An", "Dev", "Acme", "10:00", "Online",
                            meeting_link='https://meet.example/a" onmouseover="steal()', custom_message=None)
    assert 'onmouseover="steal()' not in t.html


def test_invite_email_escapes_inviter_and_company():
    t = _Tasks()
    es.send_hr_invite_email(t, "m@example.com", EVIL, EVIL, "tok")
    _assert_inert(t.html)


def test_ticket_reply_escapes_reply_and_shows_the_ticket_id():
    t = _Tasks()
    es.send_ticket_reply_email(t, "a@example.com", "An", "Lỗi", "T-42", EVIL)
    _assert_inert(t.html)
    assert "#T-42" in t.html
    assert "{ticket_id}" not in t.html


def test_verification_and_reset_emails_escape_the_name():
    for send in (es.send_verification_email, es.send_reset_password_email):
        t = _Tasks()
        send(t, "a@example.com", EVIL, "tok")
        _assert_inert(t.html)
