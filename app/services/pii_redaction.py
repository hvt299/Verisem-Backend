"""Mask contact details before CV text leaves the platform (SEC-12, P3 Group 2).

The CV text sent to Gemini (structured extraction, interview questions, AI Mentor) and to the
BGE-M3 embedding service (vector_engine.compress_cv_data) does not need
the candidate's e-mail address, phone number or profile links: those are extracted by the rule-
based step (nlp_engine.extract_basic_info / extract_social_links) from the original text, which
never leaves the server. They are replaced by placeholders so that the model still sees that the
CV has a contact line. The name is kept: the LLM extracts it (candidate_name).

The phone patterns are deliberately narrow (Vietnamese 0xxxxxxxxx / +84 numbers and numbers
written with a leading "+"), so dates such as "06.2019 - 08.2021", years, scores and amounts
are left untouched.
"""
import re

EMAIL = "[email]"
PHONE = "[phone]"
LINK = "[link]"

_EMAIL = re.compile(r"[\w.+\-]+@[\w\-]+(?:\.[\w\-]+)+")
# PDF extraction can wrap an address inside the domain ("name@gmai\nl.com"): the part before the break
# is not a complete address, so _EMAIL misses it. Mask it with the rest of the domain on the next line.
_BROKEN_EMAIL = re.compile(r"[\w.+\-]+@[\w.\-]+(?:[ \t]*\r?\n[ \t]*[a-z0-9\-]{0,15}\.[a-z]{2,6}(?![\w.]))?")
_URL = re.compile(
    r"(?:https?://|www\.)\S+"
    r"|\b(?:[\w\-]+\.)?(?:linkedin\.com|github\.com|gitlab\.com|facebook\.com|fb\.com|behance\.net|"
    r"dribbble\.com|medium\.com|stackoverflow\.com|topcv\.vn)/\S*",
    re.IGNORECASE,
)
# 0 + 9 digits, or 84 / +84 / (+84) + 9 digits; one optional space, dot or dash between digits.
_VN_PHONE = re.compile(r"(?<![\w+])(?:\(?\+?84\)?|0)(?:[\s.\-]?\d){9}(?!\d)")
# Any number written in international form: "+1 (415) 555-0100", "+44 20 7946 0958".
_INTL_PHONE = re.compile(r"(?<![\w+])\+\d{1,3}[\s.\-]?(?:\(\d{1,4}\)[\s.\-]?)?(?:\d[\s.\-]?){6,12}\d(?!\d)")


def redact_contact_details(text: str, email: str = EMAIL, phone: str = PHONE, link: str = LINK) -> str:
    if not text:
        return text or ""
    text = _EMAIL.sub(email, text)
    text = _BROKEN_EMAIL.sub(email, text)
    text = _URL.sub(link, text)
    text = _VN_PHONE.sub(phone, text)
    return _INTL_PHONE.sub(phone, text)


def remove_contact_details(text: str) -> str:
    """Blank out contact details, e.g. before skill matching: "translator.lan@gmail.com" or
    "github.com/an/react-demo" say nothing about the candidate's skills."""
    return redact_contact_details(text, " ", " ", " ")
