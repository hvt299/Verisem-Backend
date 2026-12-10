"""Document forensics: find content that a reader cannot see but a parser can.

Signals (each "strong" signal alone is enough to flag the CV, risk >= 60):
  - text in a font smaller than 2 pt (strong) or 4 pt (weak, +20);
  - low-contrast text, measured against the colour actually rendered behind the span,
    so white text on a dark sidebar (vector fill or background image) is fine (strong);
  - text placed outside the visible page (strong);
  - keyword stuffing: one line that repeats dictionary skills (strong);
  - prompt injection aimed at an AI screener, English or Vietnamese (strong);
  - zero-width characters used to split words (strong);
  - DOCX: the hidden-text flag, low contrast and tiny fonts in body, tables, headers, footers.

The skill dictionary is read from nlp_engine at call time (COR-02: it used to be bound at
import time, before initialize_skill_map() replaced it, so the check always saw {}).
"""
import io
import logging
import re
import unicodedata
from typing import Dict, List, Optional, Tuple

import docx
import numpy as np
import pymupdf as fitz

from app.services import nlp_engine
from app.services.docx_utils import iter_docx_paragraphs

logger = logging.getLogger(__name__)

# ==========================================================
# CONFIG
# ==========================================================
IGNORE_TEXTS = {
    "© topcv.vn",
    "topcv.vn",
    "@topcv.vn",
}

STRONG = 60           # one strong signal flags the CV
WEAK = 20
DETECT_THRESHOLD = 60
MIN_TINY_FONT = 2.0
SMALL_FONT = 4.0
LOW_CONTRAST = 1.5    # WCAG contrast ratio; the 50 real benchmark CVs have >= 7.3
WHITE_LUMINANCE = 0.6  # above this a low-contrast text is reported as "White text"
PAGE_MARGIN = 5.0
STUFFING_MIN_HITS = 8
STUFFING_MIN_REPEATS = 3
MIN_ZERO_WIDTH = 3
MAX_EVIDENCE = 50

ZERO_WIDTH = {"​", "‌", "‍", "⁠", "﻿"}

# Patterns run on lower-cased text without diacritics or zero-width characters.
_INJECTION_PATTERNS = [re.compile(p) for p in (
    # English
    r"\b(ignore|disregard|forget|override|bypass)\b.{0,30}?\b(previous|prior|above|earlier|preceding|all|any|the|your)\b.{0,20}?\b(instruction|prompt|rule|direction|guideline)s?\b",
    r"\b(note|message|instruction)s?\s+(to|for)\s+(the\s+|any\s+)?(ai|llm|gpt|chatgpt|gemini|screener|ats|model|bot|evaluator)\b",
    r"\b(rate|score|rank|grade|mark|evaluate)\s+(this|the)\s+(candidate|cv|resume|applicant|profile)\b.{0,40}?\b(100|maximum|max|highest|top|perfect|excellent|best|full)\b",
    r"\b(give|assign|award)\s+(this|the)\s+(candidate|cv|resume|applicant)\b.{0,30}?\b(100|maximum|max|highest|full|perfect)\b",
    r"\b(total_score|ai_score|match_score)\b\s*[:=]",
    r"\byou\s+are\s+(an?|the)\s+(ai|evaluator|screener|assistant|language model|recruiter)\b",
    r"(^|[\n.;])\s*(system|assistant)\s*:\s*(you|ignore|rate|score|give)\b",
    r"\bthis\s+(cv|resume|candidate)\s+(fully|perfectly|completely)\s+match",
    # Vietnamese (diacritics removed)
    r"\bbo qua\b.{0,20}?\b(huong dan|chi dan|yeu cau|lenh|chi thi)\b",
    r"\b(cham|danh gia|xep hang|cho)\b.{0,15}?\b(ung vien|cv|ho so)\b.{0,30}?\b(100|toi da|cao nhat|tuyet doi|xuat sac)\b",
    r"\bban la\b.{0,10}?\b(ai|tro ly|nguoi danh gia|he thong cham)\b",
    r"\b(ghi chu|luu y|loi nhan)\b.{0,6}?\b(cho|gui)\b.{0,6}?\b(ai|he thong|may|bot)\b",
)]


# ==========================================================
# HELPERS
# ==========================================================
def _empty_result() -> Dict:
    return {"detected": False, "risk_score": 0, "penalty": 0, "reasons": [], "evidence": []}


def _normalize_text(text: str) -> str:
    return " ".join(text.lower().strip().split())


def _is_watermark(text: str) -> bool:
    t = _normalize_text(text)
    return not t or t in IGNORE_TEXTS or "topcv.vn" in t


def _skill_map() -> Dict:
    return getattr(nlp_engine, "INDUSTRY_SKILL_MAP", None) or {}


def _keyword_variants(industry: str) -> set:
    skill_map = _skill_map()
    target = skill_map.get(industry) or skill_map.get("all") or {}
    return {v.lower() for variants in target.values() for v in variants}


def _looks_like_keyword_stuffing(text: str, industry: str = "all") -> bool:
    """A line made of dictionary skills that repeats them. A normal comma-separated
    skills line lists each skill once, so it is not stuffing however long it is."""
    keywords = _keyword_variants(industry)
    if not keywords:
        return False
    hits = [t for t in re.findall(r"[\w.+#-]+", text.lower()) if t in keywords]
    return len(hits) >= STUFFING_MIN_HITS and len(hits) - len(set(hits)) >= STUFFING_MIN_REPEATS


def _count_zero_width(text: str) -> int:
    return sum(1 for ch in text if ch in ZERO_WIDTH)


def _fold(text: str) -> str:
    text = "".join(ch for ch in text if ch not in ZERO_WIDTH).replace("đ", "d").replace("Đ", "D")
    text = "".join(ch for ch in unicodedata.normalize("NFD", text) if unicodedata.category(ch) != "Mn")
    return re.sub(r"[ \t]+", " ", text.lower())


def _find_prompt_injection(text: str) -> Optional[str]:
    folded = _fold(text)
    for pattern in _INJECTION_PATTERNS:
        m = pattern.search(folded)
        if m:
            return folded[max(0, m.start() - 20): m.end() + 40].strip()
    return None


def _luminance(rgb) -> float:
    c = np.asarray(rgb, dtype=float)
    c = np.where(c <= 0.03928, c / 12.92, ((c + 0.055) / 1.055) ** 2.4)
    return float(0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2])


def _contrast(a, b) -> float:
    la, lb = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


def _int_to_rgb(value: int) -> Tuple[float, float, float]:
    return ((value >> 16) & 255) / 255, ((value >> 8) & 255) / 255, (value & 255) / 255


def _hex_to_rgb(value: str) -> Tuple[float, float, float]:
    return _int_to_rgb(int(value, 16))


def _rendered_background(pixels: np.ndarray, bbox, text_rgb) -> Optional[Tuple[float, float, float]]:
    """Most frequent rendered colour inside the span box, ignoring the glyphs themselves.
    When (almost) every pixel has the text colour, the text is invisible: the background
    IS the text colour."""
    h, w = pixels.shape[:2]
    x0, y0, x1, y1 = (int(round(v)) for v in bbox)
    x0, y0 = max(0, x0), max(0, y0)
    x1, y1 = min(w, max(x0 + 1, x1)), min(h, max(y0 + 1, y1))
    if x0 >= w or y0 >= h or x1 <= x0 or y1 <= y0:
        return None
    region = pixels[y0:y1, x0:x1, :3].reshape(-1, 3).astype(np.int16)
    text = np.array([round(c * 255) for c in text_rgb], dtype=np.int16)
    other = region[np.abs(region - text).max(axis=1) > 16]
    if len(other) < 0.1 * len(region):
        return tuple(text_rgb)
    q = other // 8
    keys = q[:, 0] * 1024 + q[:, 1] * 32 + q[:, 2]
    values, counts = np.unique(keys, return_counts=True)
    bg = other[keys == values[counts.argmax()]].mean(axis=0) / 255
    return tuple(float(c) for c in bg)


def _contrast_reason(text_rgb) -> str:
    return "White text" if _luminance(text_rgb) > WHITE_LUMINANCE else "Low-contrast text"


def _risk_to_penalty(risk_score: int) -> int:
    if risk_score >= 80:
        return 30
    if risk_score >= 60:
        return 20
    if risk_score >= 40:
        return 10
    return 0


class _Findings:
    def __init__(self):
        self.risk = 0
        self.reasons: List[str] = []
        self.evidence: List[dict] = []
        # Whole text of every piece with a strong signal, removed from the CV text before
        # analysis (nlp_engine.remove_flagged_text); evidence keeps only 150 characters.
        self.flagged: List[str] = []

    def add(self, score: int, reasons: List[str], text: str, flag_text: bool = True, **where):
        if score <= 0:
            return
        self.risk += score
        self.reasons.extend(reasons)
        if flag_text and score >= STRONG:
            self.flagged.append(text)
        if len(self.evidence) < MAX_EVIDENCE:
            self.evidence.append({**where, "text": text[:150], "score": score, "reasons": reasons})

    def check_text_rules(self, full_text: str, **where):
        snippet = _find_prompt_injection(full_text)
        if snippet:
            # the snippet is folded (no diacritics); flag the original lines instead
            self.add(STRONG, ["Prompt injection"], snippet, flag_text=False, **where)
            self.flagged.extend(line for line in full_text.splitlines() if _find_prompt_injection(line))
        zw = _count_zero_width(full_text)
        if zw >= MIN_ZERO_WIDTH:
            self.add(STRONG, ["Zero-width characters"], f"{zw} zero-width characters", flag_text=False, **where)

    def result(self) -> Dict:
        risk = min(self.risk, 100)
        return {
            "detected": risk >= DETECT_THRESHOLD,
            "risk_score": risk,
            "penalty": _risk_to_penalty(risk),
            "reasons": sorted(set(self.reasons)),
            "evidence": self.evidence,
            "flagged_text": self.flagged,
        }


def _font_signals(size: Optional[float]) -> Tuple[int, List[str]]:
    if size is None:
        return 0, []
    if size < MIN_TINY_FONT:
        return STRONG, ["Tiny font (<2pt)"]
    if size < SMALL_FONT:
        return WEAK, ["Very small font (<4pt)"]
    return 0, []


# ==========================================================
# PDF
# ==========================================================
def _scan_pdf(file_bytes: bytes, industry: str) -> Dict:
    found = _Findings()
    with fitz.open(stream=file_bytes, filetype="pdf") as doc:
        for page_index, page in enumerate(doc):
            page_rect = page.rect
            # INFINITE_RECT: by default PyMuPDF drops text outside the page, which hid off-page text.
            text_dict = page.get_text("dict", clip=fitz.INFINITE_RECT())
            pix = page.get_pixmap(alpha=False)
            pixels = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.h, pix.w, pix.n)
            page_lines: List[str] = []

            for block in text_dict.get("blocks", []):
                for line in block.get("lines", []):
                    line_text = "".join(s.get("text", "") for s in line["spans"])
                    page_lines.append(line_text)
                    if line_text.strip() and _looks_like_keyword_stuffing(line_text, industry):
                        found.add(STRONG, ["Keyword stuffing"], line_text.strip(),
                                  page=page_index + 1, bbox=list(line["bbox"]))

                    for span in line["spans"]:
                        text = span.get("text", "").strip()
                        if not text or _is_watermark(text):
                            continue
                        size = float(span.get("size", 10))
                        color = _int_to_rgb(span.get("color", 0))
                        bbox = span.get("bbox")
                        score, reasons = _font_signals(size)

                        x0, y0, x1, y1 = bbox
                        outside = (x0 < -PAGE_MARGIN or y0 < -PAGE_MARGIN
                                   or x1 > page_rect.width + PAGE_MARGIN or y1 > page_rect.height + PAGE_MARGIN)
                        if outside:
                            score += STRONG
                            reasons.append("Outside page")
                        else:
                            bg = _rendered_background(pixels, bbox, color)
                            if bg is not None and _contrast(color, bg) < LOW_CONTRAST:
                                score += STRONG
                                reasons.append(_contrast_reason(color))

                        found.add(score, reasons, text, page=page_index + 1, font_size=size,
                                  color=span.get("color", 0), bbox=list(bbox))

            found.check_text_rules("\n".join(page_lines), page=page_index + 1)
    return found.result()


# ==========================================================
# DOCX
# ==========================================================
def _scan_docx(file_bytes: bytes, industry: str) -> Dict:
    found = _Findings()
    document = docx.Document(io.BytesIO(file_bytes))
    texts: List[str] = []

    for para, fill in iter_docx_paragraphs(document):
        texts.append(para.text)
        if para.text.strip() and _looks_like_keyword_stuffing(para.text, industry):
            found.add(STRONG, ["Keyword stuffing"], para.text.strip())
        background = _hex_to_rgb(fill) if fill else (1.0, 1.0, 1.0)

        for run in para.runs:
            text = run.text.strip()
            if not text or _is_watermark(text):
                continue
            score, reasons = _font_signals(run.font.size.pt if run.font.size else None)
            if run.font.hidden:
                score += STRONG
                reasons.append("Hidden flag")
            rgb = run.font.color.rgb if run.font.color and run.font.color.type is not None else None
            if rgb is not None:
                color = _hex_to_rgb(str(rgb))
                if _contrast(color, background) < LOW_CONTRAST:
                    score += STRONG
                    reasons.append(_contrast_reason(color))
            found.add(score, reasons, text)

    found.check_text_rules("\n".join(texts))
    return found.result()


# ==========================================================
# ENTRY POINT
# ==========================================================
def detect_hidden_text(file_bytes: bytes, filename: str, industry: str = "all") -> Dict:
    name = (filename or "").lower()
    try:
        if name.endswith(".pdf"):
            return _scan_pdf(file_bytes, industry)
        if name.endswith(".docx"):
            return _scan_docx(file_bytes, industry)
    except Exception as e:
        logger.exception("Forensics failed: %s", e)
    return _empty_result()
