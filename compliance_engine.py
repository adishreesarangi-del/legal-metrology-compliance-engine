"""
compliance_engine.py
--------------------
Rule engine + SQLite persistence for the Legal Metrology (Packaged Commodities)
Rules, 2011 compliance & surveillance portal.

PART 1 - Expiry safety, 7-declaration compliance (English / Hindi / Kannada), multi-side evaluation,
         Ingredients & Allergen scanner
         (accepts the verbatim, multiline text produced by Gemini Vision OCR: markdown / bullets / code fences /
          '[illegible]' markers are stripped by normalize_vision_lines() before any rule runs)
PART 2 - SQLite database (inspections, complaints, feedback) with safe ALTER TABLE migrations,
         Officer Manual Verification workflow and the Scan History vault.
"""

import io
import os
import re
import json
import difflib
import sqlite3
import calendar
import datetime
from contextlib import contextmanager

from PIL import Image, ImageOps

try:                                   # optional: much faster fuzzy matching (pip install rapidfuzz)
    from rapidfuzz import fuzz as _rf_fuzz
except Exception:
    _rf_fuzz = None

try:                                   # FSSAI facility lookup (demo registry in fssai_registry.py)
    from fssai_registry import evaluate_fssai
except Exception as _fssai_exc:        # missing file must never break scanning
    def evaluate_fssai(sides, product_allergens=None, _err=str(_fssai_exc)):
        return {"status": "ERROR", "licenses": [], "message": f"FSSAI facility registry unavailable ({_err})."}

DB_PATH = "metrology_system.db"
EVIDENCE_DIR = "evidence_uploads"
MAX_EVIDENCE_BYTES = 15 * 1024 * 1024
THUMB_DIR = "scan_history_thumbs"
MAX_SIDES = 6

MONTH_MAP = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6,
    "jul": 7, "july": 7, "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
}

# ------------------------------------------------------------------------------
# The 7 mandatory Rule 6 declarations (single source of truth for engine + UI + DB)
# ------------------------------------------------------------------------------
RULES = [
    {"name": "1. Generic / Common Name", "ref": "Rule 6(1)(b)", "severity": "Major",
     "title": "Missing Generic Name",
     "detail": "Common or generic name of the commodity is missing or unreadable."},
    {"name": "2. Maximum Retail Price (MRP)", "ref": "Rule 6(1)(e)", "severity": "Critical",
     "title": "Missing MRP Declaration",
     "detail": "Maximum Retail Price (inclusive of all taxes) is missing."},
    {"name": "3. Net Quantity", "ref": "Rule 6(1)(c)", "severity": "Critical",
     "title": "Missing Net Quantity",
     "detail": "Net quantity (weight / volume / count) is missing or unreadable."},
    {"name": "4. Mfg. / Expiry Date", "ref": "Rule 6(1)(d)", "severity": "Critical",
     "title": "Missing Date Declaration",
     "detail": "Month and year of manufacture, packing, or expiry not declared."},
    {"name": "5. Country of Origin", "ref": "Rule 6(11)", "severity": "Major",
     "title": "Missing Country of Origin",
     "detail": "Country of origin declaration is missing on packaged/imported commodity."},
    {"name": "6. Consumer Care Details", "ref": "Rule 6(2)", "severity": "Major",
     "title": "Missing Consumer Care Contact",
     "detail": "Consumer care phone number, email, or grievance address not found."},
    {"name": "7. Manufacturer / Packer Info", "ref": "Rule 6(1)(a)", "severity": "Critical",
     "title": "Missing Manufacturer / Importer Info",
     "detail": "Name and complete address of manufacturer, packer, or importer missing."},
]
RULE_BY_NAME = {r["name"]: r for r in RULES}


VERDICT_PASS = "PASS"
VERDICT_FAIL = "FAIL"
VERDICT_INSUFFICIENT = "INSUFFICIENT_EVIDENCE"

def violation_for(rule: dict, detail: str = None, status: str = VERDICT_FAIL) -> dict:
    return {
        "rule": f"{rule['ref']} \u2014 {rule['title']}",
        "severity": rule["severity"],
        "detail": detail or rule["detail"],
        "status": status,
    }


# ==============================================================================
# PART 1A: SMALL OCR-TOLERANCE HELPERS
# ==============================================================================

# Characters OCR commonly confuses with digits (I/l/| -> 1, O/o -> 0)
_CONFUSABLE = str.maketrans({"I": "1", "l": "1", "|": "1", "O": "0", "o": "0"})
_NUM_CHARS = set("0123456789IlOo|")


def _normalize_number(token: str, strict_letters: bool = True):
    """
    Turns an OCR token such as '10', 'IO', 'lOO', '1O', '0.5' into a clean number string.
    Returns None if the token is not a believable number.
    - A token with no real digit must be >= 2 chars and use only I / l / | / O
      (so words like 'log' or 'Ig' never become a quantity).
    """
    if not token or any(c not in _NUM_CHARS and c not in ".," for c in token):
        return None
    has_digit = any(c.isdigit() for c in token)
    if not has_digit:
        core = re.sub(r"[.,]\d+$", "", token)
        if len(core) < 2:
            return None
        if strict_letters and any(c == "o" for c in token):
            return None
    norm = token.translate(_CONFUSABLE).replace(",", ".")
    if not re.fullmatch(r"\d{1,5}(\.\d{1,3})?", norm):
        return None
    if re.match(r"0\d", norm):          # '06', '007' -> looks like a date part, not a quantity
        return None
    try:
        if float(norm) <= 0:
            return None
    except ValueError:
        return None
    return norm


def _fix_date_confusables(text: str) -> str:
    """Repairs 'O6/29', '1O/2029', '2O29'-style OCR swaps, only inside date-like contexts."""
    text = re.sub(r"(?<![A-Za-z])[Oo](?=\d\s*[\/\-\.]\s*\d)", "0", text)
    text = re.sub(r"(?<=\d)[Oo](?=\s*[\/\-\.]\s*\d)", "0", text)
    text = re.sub(r"(?<=[\/\-\.])[Oo](?=\d)", "0", text)
    text = re.sub(r"(?<=[\/\-\.])[Il](?=\d)", "1", text)
    text = re.sub(r"(?<![A-Za-z])[Il](?=\d\s*[\/\-\.]\s*\d)", "1", text)
    text = re.sub(r"(?<=\b20)[Oo](?=\d)", "0", text)
    text = re.sub(r"(?<=\b2)[Oo](?=\d\d\b)", "0", text)
    return text


_ZERO_WIDTH = dict.fromkeys(map(ord, "\u200b\u200c\u200d\ufeff\u00ad"), None)
_PUNCT_FIX = str.maketrans({
    "\u2010": "-", "\u2011": "-", "\u2012": "-", "\u2013": "-", "\u2014": "-", "\u2212": "-",
    "\uff0f": "/", "\u2215": "/", "\uff0e": ".", "\uff0c": ",", "\uff1a": ":", "\u00a0": " ",
    "\u3396": "ml", "\u338f": "kg", "\u338e": "mg", "\u2113": "l", "\u20a8": "Rs.",
})
# characters OCR swaps for digits when they sit inside a number-like token
_LOOSE_TR = str.maketrans({"I": "1", "l": "1", "|": "1", "O": "0", "o": "0", "S": "5", "s": "5",
                           "B": "8", "b": "8", "Z": "2", "z": "2"})
_RE_DATE_TOKENS = re.compile(
    r"(?<![A-Za-z0-9])([0-9SBOIlZ]{1,4})(\s*[\/\-.]\s*)([0-9SBOIlZ]{1,4})(?:(\s*[\/\-.]\s*)([0-9SBOIlZ]{2,4}))?(?![A-Za-z0-9])"
)
_DATE_TR = str.maketrans({"S": "5", "B": "8", "O": "0", "I": "1", "l": "1", "Z": "2"})


def _fix_date_tokens(m):
    toks = [t for t in (m.group(1), m.group(3), m.group(5)) if t]
    if not all(any(c.isdigit() for c in t) for t in toks):       # 'ISO/IEC', 'S/B' ... are words, leave them
        return m.group(0)
    return "".join(g.translate(_DATE_TR) if g and re.fullmatch(r"[0-9SBOIlZ]+", g) else (g or "") for g in m.groups())


# ------------------------------------------------------------------------------
# Gemini Vision text normalisation (structured / multiline model output -> clean label lines)
# ------------------------------------------------------------------------------
_RE_VISION_FENCE = re.compile(r"^\s*```[A-Za-z]*\s*$")
_RE_VISION_BULLET = re.compile(r"^\s*(?:[-*\u2022\u25cf\u25aa>]+\s+|\d{1,3}[.)]\s+(?=[A-Za-z\u0900-\u097F\u0C80-\u0CFF]))")
_RE_VISION_EMPH = re.compile(r"\*\*|__|`")
_RE_VISION_PLACEHOLDER = re.compile(r"\[\s*(?:illegible|unreadable|unclear|blurry|blurred|cut\s*off)\s*\]", re.I)
_RE_VISION_BR = re.compile(r"<br\s*/?>", re.I)


def _clean_vision_markup(text: str) -> str:
    """One line: drops markdown emphasis, list bullets / numbering and '[illegible]' markers; collapses blanks."""
    t = _RE_VISION_EMPH.sub("", str(text or ""))
    t = _RE_VISION_PLACEHOLDER.sub(" ", t)
    t = _RE_VISION_BULLET.sub("", t)
    return re.sub(r"[ \t]+", " ", t).strip()


def normalize_vision_lines(value) -> list:
    """
    Accepts ONE multiline string (e.g. Gemini's full_text) or a list of strings (each may itself hold newlines)
    and returns a clean list of non-empty label lines, in reading order.
    """
    if value is None:
        return []
    chunks = [value] if isinstance(value, str) else [str(v) for v in value if v is not None]
    out = []
    for chunk in chunks:
        for part in _RE_VISION_BR.sub("\n", chunk).replace("\r", "\n").split("\n"):
            if _RE_VISION_FENCE.match(part):
                continue
            cleaned = _clean_vision_markup(part)
            if cleaned:
                out.append(cleaned)
    return out


def _repair_ocr_line(text) -> str:
    """
    Conservative, idempotent repairs for classic OCR slips. Applied per line, so every rule (and the date/line
    association logic) sees the same repaired text.
    """
    t = _clean_vision_markup(str(text or "")).translate(_ZERO_WIDTH).translate(_PUNCT_FIX)
    t = re.sub(r"(?<![A-Za-z0-9])[lI1]ndia(?![a-z])", "India", t)                 # 'lndia', '1ndia'
    t = re.sub(r"(?<![A-Za-z0-9])R[5S]\.?(?=\s*[:\-]?\s*\d)", "Rs.", t)           # 'R5 120' -> 'Rs. 120'
    t = re.sub(r"(?<![A-Za-z])M\s*[Rr]\s*[Pp](?=[\u20b9\d])", "MRP ", t)             # 'MRP120', 'MRP\u20b9120'
    t = _RE_DATE_TOKENS.sub(_fix_date_tokens, t)                                   # '2S/O6/2O26' -> '25/06/2026'
    return t


def _word_in(keyword: str, text_lower: str, compact: str) -> bool:
    """Keyword test: short ASCII words need word boundaries; long ones also match fused OCR text."""
    if not keyword.isascii():
        return keyword in text_lower
    if len(keyword) < 6:
        return re.search(r"(?<![a-z])" + re.escape(keyword) + r"(?![a-z])", text_lower) is not None
    return keyword in text_lower or keyword.replace(" ", "") in compact


def _add_months(d: datetime.date, months: int) -> datetime.date:
    total = d.month - 1 + months
    year, month = d.year + total // 12, total % 12 + 1
    return datetime.date(year, month, calendar.monthrange(year, month)[1])


def _alnum(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def _fuzzy_has(phrase: str, alnum_text: str, threshold: float = 86.0) -> bool:
    """
    OCR-typo tolerant phrase search over letters+digits only ('Manufactured by' ~ 'Manufactred bv').
    Uses rapidfuzz when installed, otherwise a trigram-anchored difflib fallback.
    """
    key = _alnum(phrase)
    if len(key) < 6 or not alnum_text:
        return False
    if key in alnum_text:
        return True
    if _rf_fuzz is not None:
        return _rf_fuzz.partial_ratio(key, alnum_text) >= threshold
    grams = {key[i:i + 3] for i in range(len(key) - 2)}
    n = len(key)
    for i in range(len(alnum_text)):
        if alnum_text[i:i + 3] in grams or alnum_text[i + 1:i + 4] in grams:
            for width in (n - 2, n - 1, n, n + 1):
                if difflib.SequenceMatcher(None, key, alnum_text[i:i + width]).ratio() * 100 >= threshold:
                    return True
    return False


def _fuzzy_any(phrases, alnum_text: str, threshold: float = 86.0):
    return next((p for p in phrases if _fuzzy_has(p, alnum_text, threshold)), None)


# ==============================================================================
# PART 1B: DATE DETECTION + EXPIRY SAFETY
# ==============================================================================

_RE_FULL_DATE = re.compile(
    r"(?<![\d\/\-\.])(0?[1-9]|[12]\d|3[01])\s*[\/\-\.]\s*(0?[1-9]|1[0-2])\s*[\/\-\.]\s*(20\d{2}|\d{2})(?!\d)"
)
_RE_MONTH_YEAR = re.compile(
    r"(?<![\d\/\-\.])(0?[1-9]|1[0-2])\s*[\/\-]\s*(20\d{2}|\d{2})(?![\d\/])"
)
_RE_MONTH_YEAR_DOT = re.compile(r"(?<![\d\/\-\.])(0?[1-9]|1[0-2])\.(20\d{2})(?!\d)")
_RE_MONTH_NAME = re.compile(
    r"(?<![a-z])(jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?\s*[\-\/,]?\s*(20\d{2}|\d{2})(?!\d)"
)
_EXP_NATIVE = (r"समाप्ति|एक्सपायरी|इस\s*तिथि\s*से\s*पहले|से\s*पहले\s*उपयोग"
               r"|ಅವಧಿ\s*ಮುಗಿಯುವ|ಅವಧಿ\s*ಮುಕ್ತಾಯ|ಮುಕ್ತಾಯ\s*ದಿನಾಂಕ|ಬಳಸಲು\s*ಅಂತಿಮ|ಬಳಸುವ\s*ಅಂತಿಮ"
               r"|ಈ\s*ದಿನಾಂಕದ\s*ಮೊದಲು")
_MFG_NATIVE = (r"उत्पादन|निर्माण\s*तिथि|पैकिंग|पैक\s*किया"
               r"|ಉತ್ಪಾದನಾ|ಉತ್ಪಾದನೆ|ತಯಾರಿಕಾ\s*ದಿನಾಂಕ|ತಯಾರಿಕೆ\s*ದಿನಾಂಕ|ತಯಾರಿಸಿದ\s*ದಿನಾಂಕ"
               r"|ಪ್ಯಾಕಿಂಗ್|ಪ್ಯಾಕ್\s*ಮಾಡಿದ")
_RE_EXP_KW = re.compile(
    r"(?<![a-z])(expiry\s*date|expires?|expiry|exp|best\s*before|bestbefore|use\s*by|use\s*before|usebefore)(?![a-z])"
    r"|" + _EXP_NATIVE
)
_RE_MFG_KW = re.compile(
    r"(?<![a-z])(mfg|mfd|pkd|pkg|packed|packing|manufactured|manufacture|date\s*of\s*mfg)(?![a-z])"
    r"|" + _MFG_NATIVE
)
# any date keyword (Rule 4 fallback when the month/year digits are unreadable)
_RE_DATE_KW = re.compile(
    r"(?<![a-z])(mfg|mfd|pkd|packed|exp|expiry|best\s*before|use\s*by|use\s*before|usebefore)(?![a-z])"
    r"|" + _MFG_NATIVE + r"|" + _EXP_NATIVE
)
_RE_RELATIVE_SHELF = re.compile(
    r"(?:best\s*before|use\s*(?:by|before|within)|expiry|exp|shelf\s*life)\D{0,30}?(\d{1,3})\s*"
    r"(months?|mths?|years?|yrs?|days?)"
    r"(?:\s*(?:from|of|after|since)\s*(?:the\s*)?(?:date\s*of\s*)?"
    r"(?:mfg|mfd|manufacture|manufacturing|packing|packaging|pkd|packed|production|mfg\.?/pkg\.?)?(?:\s*date)?)?",
    re.I,
)


def _valid_year(y: int) -> bool:
    return 2015 <= y <= 2045


def _find_dates(full_text: str, side_lines=None) -> list:
    """
    Finds numeric/month-name dates and classifies each as 'exp', 'mfg', or 'unlabeled'.
    Uses local keyword-to-date association (same line, then nearby lines, then nearest global
    distance) to avoid misaligned MFG/EXP column mixes. When association is ambiguous, marks
    kind='ambiguous' so callers can abstain instead of guessing.
    Returns hits with debug fields: raw, kind, reason, keyword, side.
    """
    text = _fix_date_confusables(_normalize_native_digits(str(full_text or "")))
    low = text.lower()
    hits = []

    def add(d, fmt, start, raw):
        hits.append({"date": d, "fmt": fmt, "start": start, "end": start + len(raw), "raw": raw.strip()})

    for m in _RE_FULL_DATE.finditer(low):
        y = int(m.group(3)); y = y + 2000 if y < 100 else y
        if _valid_year(y):
            try:
                add(datetime.date(y, int(m.group(2)), int(m.group(1))), "day", m.start(), m.group(0))
            except ValueError:
                pass
    for rx in (_RE_MONTH_YEAR, _RE_MONTH_YEAR_DOT):
        for m in rx.finditer(low):
            y = int(m.group(2)); y = y + 2000 if y < 100 else y
            if _valid_year(y):
                mo = int(m.group(1))
                add(datetime.date(y, mo, calendar.monthrange(y, mo)[1]), "month", m.start(), m.group(0))
    for m in _RE_MONTH_NAME.finditer(low):
        mo = MONTH_MAP.get(m.group(1))
        y = int(m.group(2)); y = y + 2000 if y < 100 else y
        if mo and _valid_year(y):
            add(datetime.date(y, mo, calendar.monthrange(y, mo)[1]), "month", m.start(), m.group(0))

    hits.sort(key=lambda h: (h["start"], -(h["end"] - h["start"])))
    dedup = []
    for h in hits:
        if dedup and h["start"] < dedup[-1]["end"] and h["date"] == dedup[-1]["date"]:
            continue
        dedup.append(h)
    hits = dedup

    anchors = []
    for m in _RE_EXP_KW.finditer(low):
        anchors.append({"kind": "exp", "start": m.start(), "end": m.end(), "text": m.group(0)})
    for m in _RE_MFG_KW.finditer(low):
        anchors.append({"kind": "mfg", "start": m.start(), "end": m.end(), "text": m.group(0)})

    line_contexts = []
    if side_lines:
        cursor = 0
        for si, side in enumerate(side_lines):
            for li, ln in enumerate(side):
                norm_ln = _normalize_native_digits(str(ln))
                norm_low = norm_ln.lower()
                pos = low.find(norm_low, max(0, cursor - 5))
                if pos < 0:
                    pos = low.find(norm_low)
                if pos < 0:
                    pos = cursor
                line_contexts.append({"side": si + 1, "line_idx": li, "text": norm_ln, "low": norm_low,
                                      "start": pos, "end": pos + len(norm_low)})
                cursor = pos + len(norm_low) + 1

    def _line_for_hit(h):
        for ctx in line_contexts:
            if h["start"] >= ctx["start"] - 2 and h["start"] <= ctx["end"] + 2:
                return ctx
        # fallback: nearest line
        best = None
        for ctx in line_contexts:
            dist = min(abs(h["start"] - ctx["start"]), abs(h["start"] - ctx["end"]))
            if best is None or dist < best[0]:
                best = (dist, ctx)
        return best[1] if best and best[0] < 40 else None

    def _nearest_anchor(h, kind, same_line_only=False, line_ctx=None):
        best = None
        for a in anchors:
            if a["kind"] != kind:
                continue
            if same_line_only and line_ctx is not None:
                if not (a["start"] >= line_ctx["start"] - 2 and a["start"] <= line_ctx["end"] + 2):
                    continue
            if a["end"] <= h["start"]:
                dist = h["start"] - a["end"]; bias = 0
            elif h["end"] <= a["start"]:
                dist = a["start"] - h["end"]; bias = 25  # keyword after date is much weaker
            else:
                dist = 0; bias = 0
            score = dist + bias
            if best is None or score < best[0]:
                best = (score, dist, a)
        return best

    for h in hits:
        ctx = _line_for_hit(h)
        exp_same = _nearest_anchor(h, "exp", same_line_only=True, line_ctx=ctx) if ctx else None
        mfg_same = _nearest_anchor(h, "mfg", same_line_only=True, line_ctx=ctx) if ctx else None
        exp_near = exp_same
        mfg_near = mfg_same
        if ctx and not exp_near and not mfg_near:
            for nctx in line_contexts:
                if nctx["side"] == ctx["side"] and abs(nctx["line_idx"] - ctx["line_idx"]) == 1:
                    e = _nearest_anchor(h, "exp", same_line_only=True, line_ctx=nctx)
                    m = _nearest_anchor(h, "mfg", same_line_only=True, line_ctx=nctx)
                    if e and (exp_near is None or e[0] < exp_near[0]):
                        exp_near = (e[0] + 15, e[1], e[2])
                    if m and (mfg_near is None or m[0] < mfg_near[0]):
                        mfg_near = (m[0] + 15, m[1], m[2])
        exp_best = exp_near or _nearest_anchor(h, "exp")
        mfg_best = mfg_near or _nearest_anchor(h, "mfg")

        h["side"] = ctx["side"] if ctx else None
        h["line_text"] = ctx["text"] if ctx else ""
        h["kind"] = "unlabeled"
        h["reason"] = "no nearby MFG/EXP keyword"
        h["keyword"] = ""

        candidates = []
        if exp_best: candidates.append(("exp", exp_best))
        if mfg_best: candidates.append(("mfg", mfg_best))
        if not candidates:
            continue
        candidates.sort(key=lambda x: x[1][0])
        best_kind, best = candidates[0]
        second = candidates[1] if len(candidates) > 1 else None
        if second is not None:
            gap = abs(second[1][0] - best[0])
            # ambiguous only when truly close competitors
            if gap <= 6 and second[0] != best_kind and best[0] <= 25 and second[1][0] <= 25:
                if exp_same and not mfg_same:
                    h["kind"] = "exp"; h["keyword"] = exp_same[2]['text']; h["reason"] = "same-line EXP keyword"; continue
                if mfg_same and not exp_same:
                    h["kind"] = "mfg"; h["keyword"] = mfg_same[2]["text"]; h["reason"] = "same-line MFG keyword"; continue
                h["kind"] = "ambiguous"; h["keyword"] = f"{best[2]['text']} / {second[1][2]['text']}"
                h["reason"] = f"ambiguous: EXP and MFG keywords both nearby (gap={gap})"; continue
        # Layout-aware fallback for misaligned stamped labels:
        # if there is exactly one MFG anchor and one EXP anchor and exactly two dates,
        # prefer chronology ONLY when line/nearest association is not confidently clear.
        exp_anchors = [a for a in anchors if a["kind"] == "exp"]
        mfg_anchors = [a for a in anchors if a["kind"] == "mfg"]
        if len(hits) == 2 and len(exp_anchors) == 1 and len(mfg_anchors) == 1:
            other = hits[1] if h is hits[0] else hits[0]
            # strong same-line evidence wins
            if exp_same and not mfg_same:
                h["kind"] = "exp"; h["keyword"] = exp_same[2]["text"]; h["reason"] = "same-line EXP keyword"; continue
            if mfg_same and not exp_same:
                h["kind"] = "mfg"; h["keyword"] = mfg_same[2]["text"]; h["reason"] = "same-line MFG keyword"; continue
            # if nearest keyword strongly favors one kind, keep it
            if best is not None and second is not None and (best[0] + 8) < second[1][0] and best[0] <= 35:
                h["kind"] = best_kind; h["keyword"] = best[2]["text"]
                h["reason"] = f"nearest {best_kind.upper()} keyword (distance={best[1]})"; continue
            # ambiguous/misaligned stamps: use chronology as tie-breaker
            if h["date"] > other["date"]:
                h["kind"] = "exp"; h["keyword"] = exp_anchors[0]["text"]
                h["reason"] = "inferred EXP by chronology (paired MFG/EXP labels, misaligned stamp)"; continue
            if h["date"] < other["date"]:
                h["kind"] = "mfg"; h["keyword"] = mfg_anchors[0]["text"]
                h["reason"] = "inferred MFG by chronology (paired MFG/EXP labels, misaligned stamp)"; continue
            h["kind"] = "ambiguous"; h["keyword"] = f"{mfg_anchors[0]['text']} / {exp_anchors[0]['text']}"
            h["reason"] = "two identical dates with both MFG and EXP labels present"; continue
        if best[0] > 90:
            # don't guess; but remember nearest kind so we don't treat MFG as expiry
            h["reason"] = f"nearest keyword too far ({best_kind}, distance={best[1]})"
            h["nearest_kind"] = best_kind
            h["keyword"] = best[2]["text"]
            continue
        h["kind"] = best_kind
        h["keyword"] = best[2]["text"]
        h["reason"] = f"nearest {best_kind.upper()} keyword (distance={best[1]})"
    return hits


def _fmt_date(d: datetime.date, fmt: str) -> str:
    return d.strftime("%d %B %Y") if fmt == "day" else d.strftime("%B %Y")


def evaluate_expiry_safety(full_text: str, side_lines=None) -> dict:
    """Checks expiry date with evidence-aware abstention.
    Returns status SAFE/EXPIRED/UNKNOWN/NEEDS_REVIEW plus debug date_evidence."""
    today = datetime.date.today()
    hits = _find_dates(full_text, side_lines=side_lines)

    exp_hits = [h for h in hits if h["kind"] == "exp"]
    mfg_hits = [h for h in hits if h["kind"] == "mfg"]
    amb_hits = [h for h in hits if h["kind"] == "ambiguous"]
    free_hits = [h for h in hits if h["kind"] == "unlabeled"]

    def _mk_debug(hs):
        return [{"raw": h.get("raw"), "date": _fmt_date(h["date"], h["fmt"]), "kind": h.get("kind"),
                 "keyword": h.get("keyword", ""), "reason": h.get("reason", ""), "side": h.get("side")} for h in hs]

    # Two-date rule (packaging reality): when exactly 2 distinct dates are found, assign earlier=MFG and later=EXP
    # unless an explicit EXP/USE BY keyword is directly attached to the earlier date.
    if len(hits) == 2:
        by_date = sorted(hits, key=lambda h: (h["date"], h.get("start", 0)))
        if by_date[0]["date"] == by_date[1]["date"]:
            amb_hits = list(hits)
            exp_hits = []
            mfg_hits = []
            free_hits = []
        else:
            earlier, later = by_date[0], by_date[1]
            earlier_has_direct_exp = (
                earlier.get("kind") == "exp" and
                any(k in str(earlier.get("reason", "")).lower() for k in ("same-line", "nearest exp keyword"))
                and "inferred" not in str(earlier.get("reason", "")).lower()
            )
            # also respect explicit same-line exp evidence from keyword match text
            if not earlier_has_direct_exp:
                # Check raw text proximity: explicit EXP/USE BY attached to earlier date
                pass
            if earlier_has_direct_exp:
                # respect explicit evidence; keep existing classification
                pass
            else:
                earlier["kind"] = "mfg"
                earlier["reason"] = "inferred MFG by 2-date chronology (earlier date; misaligned/missing EXP label)"
                later["kind"] = "exp"
                later["reason"] = "inferred EXP by 2-date chronology (later date; misaligned/missing EXP label)"
                exp_hits = [later]
                mfg_hits = [earlier]
                free_hits = []
                amb_hits = []

    debug = _mk_debug(hits)

    chosen = None
    chosen_reason = ""
    if exp_hits:
        # prefer the expiry date that appears on same side/line as EXP keyword; if multiple, choose latest
        chosen = max(exp_hits, key=lambda h: h["date"])
        chosen_reason = chosen.get("reason", "explicit EXP keyword")
    elif amb_hits:
        # conflicting MFG/EXP association near same date(s) -> abstain
        amb = amb_hits[0]
        return {
            "status": "NEEDS_REVIEW", "is_safe": None,
            "expiry_str": "Ambiguous (MFG/EXP unclear)",
            "message": f"DATE ASSOCIATION AMBIGUOUS ? verify expiry manually (saw {amb.get('raw','')}; {amb.get('reason','')}).",
            "date_evidence": debug, "chosen_date": None,
        }
    else:
        rel = _RE_RELATIVE_SHELF.search(full_text or "")
        base_pool = mfg_hits or free_hits
        if rel and base_pool:
            n = int(rel.group(1))
            unit = rel.group(2).lower()
            base_hit = max(mfg_hits, key=lambda h: h["date"]) if mfg_hits else max(base_pool, key=lambda h: h["date"])
            base = base_hit["date"]
            months = n * 12 if unit.startswith(("year", "yr")) else n
            if unit.startswith("day"):
                exp_date = base + datetime.timedelta(days=n)
            else:
                exp_date = _add_months(base, months)
            chosen = {
                "date": exp_date,
                "fmt": "day" if unit.startswith("day") else "month",
                "raw": rel.group(0),
                "kind": "exp",
                "reason": f"calculated from MFG/base date ({_fmt_date(base, base_hit.get('fmt','month'))}) + {n} {unit.lower()}"
            }
            chosen_reason = "relative shelf life (calculated)"
        elif free_hits and not mfg_hits:
            # Common misaligned stamp case: two dates present, keywords present in text but far/misaligned.
            # Assume first/earlier date is MFG and second/later is EXP (user-confirmed packaging pattern).
            likely_mfg = [h for h in free_hits if h.get("nearest_kind") == "mfg"]
            likely_exp = [h for h in free_hits if h.get("nearest_kind") == "exp"]
            if len(free_hits) == 2:
                ordered = sorted(free_hits, key=lambda h: (h.get("start", 0), h["date"]))
                by_date = sorted(free_hits, key=lambda h: h["date"])
                # if both nearest kinds point to mfg (common when EXP stamp is below), pick later as expiry
                if len(likely_mfg) >= 1 and len(likely_exp) == 0:
                    chosen = dict(by_date[-1]); chosen["kind"] = "exp"
                    chosen["reason"] = "inferred expiry from 2-date layout (first/earlier MFG, second/later EXP; misaligned stamp)"
                    chosen_reason = chosen["reason"]
                    # mark the other as mfg for debug clarity
                    for h in free_hits:
                        if h is not by_date[-1]:
                            h["kind"] = "mfg"; h["reason"] = "inferred MFG from 2-date layout (misaligned stamp)"
                elif len(likely_mfg) == 1 and len(likely_exp) == 1:
                    chosen = dict(max(likely_exp, key=lambda h: h["date"]))
                    chosen["kind"] = "exp"
                    chosen["reason"] = "inferred EXP from nearest MFG/EXP anchors (misaligned stamp)"
                    chosen_reason = chosen["reason"]
                else:
                    # no usable keyword hints: fall back to order/chronology
                    chosen = dict(by_date[-1]); chosen["kind"] = "exp"
                    chosen["reason"] = "inferred expiry by 2-date order (earlier treated as MFG, later as EXP)"
                    chosen_reason = chosen["reason"]
                    for h in free_hits:
                        if h is not by_date[-1]:
                            h["kind"] = "mfg"; h["reason"] = "inferred MFG by 2-date order"
            elif likely_mfg and len(free_hits) == len(likely_mfg):
                return {
                    "status": "NEEDS_REVIEW", "is_safe": None,
                    "expiry_str": "Not confidently readable",
                    "message": "Only a manufacturing-like date was detected (expiry date not read). Please rescan the MFG/EXP area clearly.",
                    "date_evidence": debug, "chosen_date": None,
                }
            elif len(free_hits) > 2 and likely_mfg and not likely_exp:
                mfg_latest = max(likely_mfg, key=lambda h: h["date"])["date"]
                later = [h for h in free_hits if h["date"] > mfg_latest]
                if later:
                    chosen = dict(max(later, key=lambda h: h["date"])); chosen["kind"] = "exp"
                    chosen["reason"] = "inferred expiry (latest date after MFG-like date; EXP label unclear)"
                    chosen_reason = chosen["reason"]
                else:
                    return {
                        "status": "NEEDS_REVIEW", "is_safe": None,
                        "expiry_str": "Not confidently readable",
                        "message": "Multiple dates detected but expiry date not confidently identified. Manual review required.",
                        "date_evidence": debug, "chosen_date": None,
                    }
            else:
                chosen = max(free_hits, key=lambda h: h["date"])
                chosen_reason = "unlabeled date (no MFG/EXP keyword)"
        elif free_hits and mfg_hits:
            # If one date is clearly MFG and the remaining date is unlabeled/later, infer as likely expiry.
            # This handles OCR missing the EXP keyword while still avoiding selecting MFG.
            mfg_latest = max(mfg_hits, key=lambda h: h["date"])["date"]
            later_free = [h for h in free_hits if h["date"] >= mfg_latest]
            if len(mfg_hits) >= 1 and len(later_free) == 1:
                chosen = dict(later_free[0])
                chosen["kind"] = "exp"
                chosen["reason"] = "inferred expiry (other date labeled MFG; EXP keyword missing)"
                chosen_reason = chosen["reason"]
            else:
                return {
                    "status": "NEEDS_REVIEW", "is_safe": None,
                    "expiry_str": "Not confidently readable",
                    "message": "MFG and unlabeled dates found but no clear EXP/Use-By keyword ? manual review required.",
                    "date_evidence": debug, "chosen_date": None,
                }

    if chosen is None:
        only_mfg = bool(mfg_hits)
        return {
            "status": "NEEDS_REVIEW" if only_mfg else "UNKNOWN", "is_safe": None,
            "expiry_str": "Not readable",
            "message": ("ONLY MANUFACTURING DATE READABLE \u2014 expiry not evidenced; manual review required."
                        if only_mfg else "EXPIRY DATE NOT READABLE \u2014 manual review required."),
            "date_evidence": debug, "chosen_date": None,
        }

    expiry_date = chosen["date"]
    expiry_formatted = _fmt_date(expiry_date, chosen["fmt"])
    base = {
        "expiry_str": expiry_formatted,
        "date_evidence": debug,
        "chosen_date": {"raw": chosen.get("raw"), "date": expiry_formatted, "kind": chosen.get("kind", "exp"), "reason": chosen.get("reason", chosen_reason)},
    }
    if expiry_date >= today:
        base.update({"status": "SAFE", "is_safe": True, "message": f"SAFE TO USE (Valid until {expiry_formatted})"})
    else:
        base.update({"status": "EXPIRED", "is_safe": False, "message": f"PAST EXPIRY DATE. DO NOT USE. (Expired on {expiry_formatted})"})
    return base


# ==============================================================================
# PART 1C: RULE KEYWORDS & REGEXES (compiled once)
# ==============================================================================

COMMODITY_KEYWORDS = [
    "perfumed petroleum jelly", "petroleum jelly", "petroleum", "jelly",
    "skin cream", "face cream", "body lotion", "cream", "moisturizer", "moisturiser", "lotion",
    "face wash", "shampoo", "conditioner", "soap", "body wash", "toothpaste", "mouthwash",
    "deodorant", "talcum powder", "biscuits", "biscuit", "cookies", "wafers", "namkeen", "chips",
    "snacks", "protein bar", "instant noodles", "noodles", "pasta", "herbal tea", "green tea", "tea",
    "coffee", "milk", "butter", "ghee", "paneer", "curd", "cheese", "bread", "edible oil",
    "mustard oil", "sunflower oil", "coconut oil", "hair oil", "sugar", "jaggery", "salt", "atta",
    "flour", "maida", "besan", "rice", "dal", "spices", "masala", "chilli powder", "turmeric",
    "juice", "beverage", "soft drink", "energy drink", "drinking water", "mineral water",
    "chocolate", "confectionery", "honey", "jam", "ketchup", "sauce", "pickle", "detergent",
    "dish wash", "handwash", "sanitizer", "powder", "talc", "balm", "ointment", "tablet",
    "capsule", "gel",
    "\u092c\u093f\u0938\u094d\u0915\u093f\u091f", "\u091a\u093e\u092f", "\u0924\u0947\u0932",
    "\u0938\u093e\u092c\u0941\u0928", "\u0915\u094d\u0930\u0940\u092e", "\u092e\u0938\u093e\u0932\u093e",
    "\u0906\u091f\u093e", "\u0928\u092e\u0915",
]

COMMODITY_KEYWORDS.extend([
    "serum", "sunscreen", "face pack", "scrub", "toner", "cleanser", "lip balm", "hair gel", "hair colour",
    "hair color", "hair cream", "hand cream", "foot cream", "kajal", "perfume", "body spray", "room freshener",
    "toothbrush", "razor", "wet wipes", "wipes", "diaper", "sanitary napkin", "soap bar",
    "vermicelli", "poha", "oats", "cornflakes", "corn flakes", "muesli", "cereal", "popcorn", "ice cream",
    "yogurt", "yoghurt", "buttermilk", "lassi", "cola", "squash", "syrup", "vinegar", "oil",
    "protein powder", "multivitamin", "vitamin", "mayonnaise", "peanut butter",
    "almonds", "cashew", "raisins", "dry fruits", "bhujia", "papad", "idli",
    "dosa", "ready to eat", "ready to cook", "soup", "custard", "pudding", "rusk", "toffee", "candy",
    "chewing gum", "lozenge", "pain relief", "antiseptic", "cream cheese", "tea bags",
    "cleaner", "floor cleaner", "bleach", "phenyl", "dishwash", "scouring", "washing powder",
    "agarbatti", "incense", "camphor", "matchbox", 
])

# A label that names the commodity explicitly ("Common name: ...", "Name of commodity: ...", "Product: ...")
_RE_NAME_LABEL = re.compile(
    r"(?:(?:common|generic)\s*name|name\s*of\s*(?:the\s*)?(?:commodity|product)|commodity\s*name|product\s*name"
    r"|product\s*description|product)\s*[:\-\u2013]\s*([A-Za-z][A-Za-z0-9 &'\-]{2,40})", re.I
)

INDIAN_PLACES = [
    "india", "\u092d\u093e\u0930\u0924", "mumbai", "bengaluru", "bangalore", "delhi", "chennai",
    "kolkata", "hyderabad", "pune", "ahmedabad", "silvassa", "dadra", "nagar haveli", "baddi",
    "haridwar", "gujarat", "maharashtra", "karnataka", "tamil nadu", "uttarakhand",
]

MFG_KEYWORDS = [
    "hindustan unilever", "unilever", "pioneer international", "manufactured by", "manufactured & marketed",
    "mfg. by", "mfg by", "mfd. by", "mfd by", "mktd. by", "mktd by", "marketed by", "packed by",
    "imported by", "regd. office", "registered office", "pvt ltd", "pvt. ltd", "ltd", "limited",
    "industries", "laboratories", "industrial estate", "industrialestate", "\u0928\u093f\u0930\u094d\u092e\u093e\u0924\u093e",
]

TAX_PHRASES = [
    "incl. of all taxes", "inclusive of all taxes", "incl of all taxes", "all taxes",
    "incl. of all", "(incl", "taxes)", "ofall)",
    "\u0905\u0927\u093f\u0915\u0924\u092e \u0916\u0941\u0926\u0930\u093e \u092e\u0942\u0932\u094d\u092f",
    "\u0938\u092d\u0940 \u0915\u0930\u094b\u0902 \u0938\u0939\u093f\u0924",
]

CARE_KEYWORDS = [
    "customer care", "consumer care", "helpline", "feedback", "complaints",
    "lever.care", "levercare", "toll free", "tollfree", "400099", "400 099", "\u0917\u094d\u0930\u093e\u0939\u0915 \u0938\u0947\u0935\u093e",
]

# ------------------------------------------------------------------------------
# Hindi + Kannada packaging vocabulary (extends the English / Hindi lists above)
# ------------------------------------------------------------------------------
COMMODITY_KEYWORDS.extend([
    # Kannada (ಕನ್ನಡ)
    "ಬಿಸ್ಕತ್ತು", "ಬಿಸ್ಕೆಟ್", "ಚಹಾ", "ಕಾಫಿ", "ಎಣ್ಣೆ", "ತೆಂಗಿನ ಎಣ್ಣೆ", "ಸೋಪು", "ಸಾಬೂನು", "ಕ್ರೀಮ್",
    "ಲೋಷನ್", "ಶಾಂಪೂ", "ಟೂತ್ಪೇಸ್ಟ್", "ಮಸಾಲೆ", "ಮಸಾಲಾ", "ಹಿಟ್ಟು", "ಉಪ್ಪು", "ಸಕ್ಕರೆ", "ಅಕ್ಕಿ", "ಬೇಳೆ",
    "ತುಪ್ಪ", "ಬೆಣ್ಣೆ", "ಹಾಲು", "ಮೊಸರು", "ಜೇನುತುಪ್ಪ", "ಚಾಕೊಲೇಟ್", "ಜ್ಯೂಸ್", "ಉಪ್ಪಿನಕಾಯಿ", "ನೂಡಲ್ಸ್",
    "ಬ್ರೆಡ್", "ಅರಿಶಿನ", "ಕುಡಿಯುವ ನೀರು", "ಜಾಮ್", "ಸಾಸ್", "ಪುಡಿ", "ಮಾತ್ರೆ", "ಜೆಲ್", "ರವೆ",
    # extra Hindi (हिन्दी)
    "दूध", "घी", "चीनी", "चावल", "दाल", "शहद", "पानी", "शैम्पू", "टूथपेस्ट", "बिस्कुट", "मक्खन", "दही",
    "पनीर", "जूस", "चॉकलेट", "अचार", "नूडल्स", "ब्रेड", "हल्दी", "पाउडर", "लोशन",
])

INDIAN_PLACES.extend([
    "ಭಾರತ", "ಬೆಂಗಳೂರು", "ಮೈಸೂರು", "ಕರ್ನಾಟಕ", "ಮಂಗಳೂರು", "ಹುಬ್ಬಳ್ಳಿ", "ಧಾರವಾಡ", "ತುಮಕೂರು", "ಬೆಳಗಾವಿ",
    "mysuru", "mysore", "mangaluru", "mangalore", "hubballi", "belagavi", "tumakuru", "kochi", "kerala",
    "coimbatore", "jaipur", "lucknow", "noida", "gurgaon", "gurugram", "ghaziabad", "vadodara", "surat",
    "nashik", "nagpur", "indore", "bhiwandi", "taloja", "andhra pradesh", "telangana", "rajasthan",
    "punjab", "haryana", "himachal", "madhya pradesh", "uttar pradesh", "west bengal", "odisha",
])

MFG_KEYWORDS.extend([
    "private limited", "llp", "corporation", "enterprises", "exports", "agro", "dairy", "pharma", "cosmetics",
    "manufacturer", "manufacturing", "mfr", "mktd", "marketer", "packer", "packaged by", "distributed by",
    "sourced by", "foods pvt", "pvt", "co.",
])

_RE_PIN_CONF = re.compile(r"(?<![0-9A-Za-z])[1-9][0-9OIl]{5}(?![0-9A-Za-z])")
_RE_PIN_LABEL = re.compile(r"(?<![a-z])pin\s*(?:code|no\.?)?\s*[:\-]?\s*[1-9][0-9OIl\s]{4,7}", re.I)
_RE_PIN_SPACED = re.compile(r"[,\-]\s*[1-9]\d{2}\s\d{3}(?!\d)")
_RE_ADDR_WORDS = re.compile(
    r"(?<![a-z])(?:floor|building|bldg|block|colony|complex|lane|layout|cross|highway|bypass|tower|opp|opposite|"
    r"near|gali|chowk|mohalla|palya|halli|puram|pura|bazaar|bazar|rd|st)(?![a-z])", re.I)
_RE_URL = re.compile(
    r"(?<![A-Za-z0-9@.])(?:https?:\/\/)?(?:www\s?\.\s?[a-z0-9\-]+(?:\s?\.\s?[a-z0-9\-]+)*\s?\.\s?[a-z]{2,}"
    r"|[a-z0-9\-]{3,}\.(?:com|in|co\.in|net|org|care)(?![a-z]))(?:\/[\w\-./?=&%]*)?", re.I)
_RE_EMAIL_LOOSE = re.compile(
    r"[A-Za-z0-9._%+-]{3,}\s*(?:\(@\)|\(a\)|\[at\]|\(at\)|@|\u24d0)\s*[A-Za-z0-9-]+(?:\s?\.\s?[A-Za-z0-9-]+)*\s?\.\s?[A-Za-z]{2,}")
_RE_CARE_NUM = re.compile(
    r"(?:care|helpline|toll\s*free|call|phone|ph|tel|contact|customer|consumer)\D{0,25}?([0-9OIl][0-9OIl\s\-]{6,14}[0-9OIl])", re.I)


def _find_care_number(full_text: str):
    for m in _RE_CARE_NUM.finditer(full_text):
        digits = re.sub(r"\D", "", m.group(1).translate(_OCR_DIGITS))
        if 8 <= len(digits) <= 13 and len(set(digits)) > 2:
            return " ".join(m.group(1).split())
    return None


MFG_KEYWORDS.extend([
    # Kannada
    "ತಯಾರಕರು", "ತಯಾರಿಸಿದವರು", "ತಯಾರಿಸಿದ ಸಂಸ್ಥೆ", "ಮಾರುಕಟ್ಟೆ ಮಾಡುವವರು", "ಪ್ಯಾಕರ್", "ಪ್ಯಾಕ್ ಮಾಡಿದವರು",
    "ಆಮದುದಾರ", "ನೋಂದಾಯಿತ ಕಚೇರಿ", "ಲಿಮಿಟೆಡ್", "ಇಂಡಸ್ಟ್ರೀಸ್",
    # Hindi
    "निर्मित", "पैकर", "आयातक", "विपणनकर्ता", "पंजीकृत कार्यालय", "लिमिटेड",
])

TAX_PHRASES.extend([
    # Kannada: "inclusive of all taxes"
    "ಎಲ್ಲಾ ತೆರಿಗೆಗಳು ಸೇರಿದಂತೆ", "ಎಲ್ಲಾ ತೆರಿಗೆ ಸೇರಿ", "ಎಲ್ಲಾ ತೆರಿಗೆಗಳನ್ನು ಒಳಗೊಂಡಂತೆ", "ತೆರಿಗೆ ಸೇರಿದಂತೆ",
    "सभी करों सहित", "सभी कर सहित",
])

CARE_KEYWORDS.extend([
    # Kannada
    "ಗ್ರಾಹಕ ಸೇವೆ", "ಗ್ರಾಹಕರ ಸೇವೆ", "ಗ್ರಾಹಕ ಸಹಾಯವಾಣಿ", "ಸಹಾಯವಾಣಿ", "ಟೋಲ್ ಫ್ರೀ", "ದೂರುಗಳಿಗಾಗಿ",
    "ಗ್ರಾಹಕರ ಕುಂದುಕೊರತೆ",
    # Hindi
    "उपभोक्ता सेवा", "हेल्पलाइन", "टोल फ्री", "शिकायत", "ग्राहक सहायता",
])

# Net-quantity labels (used for a clearer message when the label is printed but the amount is unreadable)
NET_QTY_LABELS = [
    "net wt", "net weight", "net qty", "net quantity", "net content", "net contents", "net volume", "net vol",
    "शुद्ध भार", "निवल मात्रा", "शुद्ध मात्रा", "नेट वजन", "निवल भार",
    "ನಿವ್ವಳ ತೂಕ", "ನಿವ್ವಳ ಪ್ರಮಾಣ", "ನಿವ್ವಳ ಪರಿಮಾಣ", "ನಿವ್ವಳ ಪ್ರಮಾಣ", "ನಿವ್ವಳ",
]

_UNIT = (r"(?:kgs?|gms?|grams?|mgs?|mls?|cl|gr|m1|ltrs?|litres?|liters?|g|l|units?|pcs?|pieces?|nos|"
         r"tablets?|capsules?|"
         r"ग्राम|ग्रा|किलो|किग्रा|मिली|मि\.?\s?ली\.?|लीटर|"
         r"ಗ್ರಾಂ|ಕೆ\.?\s?ಜಿ\.?|ಮಿ\.?\s?ಲೀ\.?|ಮಿಲಿ|ಲೀಟರ್|ಲೀ\.?)")
_UNIT_NATIVE = {
    "ಗ್ರಾಂ": "g", "ಕೆಜಿ": "kg", "ಮಿಲಿ": "ml", "ಮಿಲೀ": "ml", "ಲೀಟರ್": "L", "ಲೀ": "L",
    "ग्राम": "g", "ग्रा": "g", "किलो": "kg", "किग्रा": "kg", "मिली": "ml", "मिली": "ml", "लीटर": "L",
}

_RE_QTY = re.compile(r"(?<![A-Za-z0-9.\/])([0-9IlOo|]{1,5}(?:[.,][0-9]{1,3})?)\s*(" + _UNIT + r")(?![A-Za-z])", re.I)
_RE_QTY_TYPO = re.compile(
    r"(?<![0-9A-Za-z.\/])(10|15|20|25|30|40|50|75|100|150|200|250|500)\s?[9q](?![0-9A-Za-z])", re.I
)
_RE_DATE_FULL_STRIP = re.compile(r"(?<!\d)\d{1,2}\s*[\/\-\.]\s*\d{1,2}\s*[\/\-\.]\s*\d{2,4}(?!\d)")
_RE_DATE_PART_STRIP = re.compile(r"(?<![\d\/\-\.])\d{1,2}\s*[\/\-\.]\s*\d{2,4}(?![\d\/])")

_RE_MRP_LABEL = re.compile(
    r"(?<![a-z])(?:[mnw]\.?\s*r\.?\s*p\.?|m\.?\s*r\.?\s*[rb]\.?|m\.?\s*p\.?\s*p\.?"
    r"|max(?:imum)?\.?\s*retai[l1i]\s*pr[il1]ce|retai[l1i]\s*pr[il1]ce)(?![a-z])"
    r"|अधिकतम\s*खुदरा\s*मूल्य|अधिकतम\s*मूल्य"
    r"|ಗರಿಷ್ಠ\s*ಚಿಲ್ಲರೆ\s*ಬೆಲೆ|ಗರಿಷ್ಠ\s*ಮಾರಾಟ\s*ಬೆಲೆ|ಗ\.?\s*ಚಿ\.?\s*ಬೆ\.?|ಎಂ\.?\s*ಆರ್\.?\s*ಪಿ\.?",
    re.I,
)
# amount: '1,250.00' (thousands separators) | '120' | '45.50' | OCR look-alikes (I l O o |) for digits
_AMT = r"([0-9IlOo|]{1,3}(?:,[0-9]{3})+(?:\.[0-9]{1,2})?|[0-9IlOo|]{1,5}(?:[.,][0-9]{1,2})?)"
_UNIT_AHEAD = r"(?!\s*(?:g|gm|gms|kg|kgs|mg|ml|l|ltr|ltrs|litre|litres|pcs?|nos?|units?|%)(?![a-z]))"
_RE_STRONG_PRICE = re.compile(
    r"(?:(?<![a-z])(?:rs\.?|r5\.?|inr)|\u20b9|रु\.?|ರೂ\.?)\s*[:\-]?\s*" + _AMT + r"(?![0-9A-Za-z])(?!\s*[\/\-\.]\s*\d)", re.I
)
_RE_AMOUNT_AFTER_LABEL = re.compile(
    r"(?<![0-9A-Za-z\/])(?<![0-9]\.)" + _AMT + r"(?![0-9A-Za-z])(?!\s*[\/\-\.]\s*\d)" + _UNIT_AHEAD, re.I
)
_RE_SLASH_DASH = re.compile(r"(?<![0-9A-Za-z\/\.\-])" + _AMT + r"\s*[\/|lI]\s*-(?!\s*\d)")
_RE_SLASH_DASH_LOOSE = re.compile(r"(?<![0-9A-Za-z\/\.\-])([0-9]{1,5})\s*[17]\s*-(?!\s*\d)")

_RE_COUNTRY = re.compile(
    r"(country\s*of\s*origin|made\s*in|product\s*of|mfd?\.?\s*in"
    r"|भारत\s*में\s*निर्मित|मेड\s*इन\s*इंडिया|मूल\s*देश"
    r"|ಭಾರತದಲ್ಲಿ\s*ತಯಾರಿಸಲಾಗಿದೆ|ಭಾರತದಲ್ಲಿ\s*ತಯಾರಿಸಿದ|ಭಾರತದಲ್ಲಿ\s*ತಯಾರಾದ|ಮೂಲ\s*ದೇಶ|ಮೇಡ್\s*ಇನ್\s*ಇಂಡಿಯಾ)"
    r"\s*[:\-]?\s*([a-z]{3,}(?:\s[a-z]{3,})?)?",
    re.I,
)
_RE_EMAIL = re.compile(
    r"[a-zA-Z0-9._%+-]+\s?@\s?[a-zA-Z0-9-]+(?:\s?\.\s?[a-zA-Z0-9-]+)*\s?\.\s?[a-zA-Z]{2,}"
)
# 1800 toll-free: tolerates O/0, I/l/1 and B/8 swaps and spaces/dashes between groups
_RE_TOLLFREE = re.compile(
    r"(?<![0-9A-Za-z])[1Il][8B][0O]{2}[\-\s.]?[0-9OIl]{2,4}[\-\s.]?[0-9OIl]{2,4}(?:[\-\s.]?[0-9OIl]{1,4})?(?![0-9A-Za-z])",
    re.I,
)
_RE_MOBILE = re.compile(r"(?<![0-9A-Za-z])(?:\+?91[\-\s]?)?[6-9][0-9OIl]{9}(?![0-9A-Za-z])", re.I)
_RE_LANDLINE = re.compile(r"(?<!\d)0\d{2,4}[\-\s]\d{6,8}(?!\d)")
_RE_POBOX = re.compile(r"p\.?\s*[o0]\.?\s*b[o0]x\s*(?:no\.?)?\s*\d{3,6}|(?<![a-z])p\.\s*[o0]\.\s*\d{4,6}", re.I)
_RE_GRIEVANCE = re.compile(
    r"(grievance|complaints?|feedback|queries|write\s*to|contact\s*us)[^.]{0,80}?"
    r"(\b[1-9]\d{5}\b|p\.?\s*o\.?\s*box|road|street|nagar|marg|plot|sector)",
    re.I,
)
_RE_ADDRESS = re.compile(
    r"\b[1-9]\d{5}\b|(?<![a-z])(plot|road|street|sector|phase|nagar|estate|industrial|village|district|dist|taluka|survey|midc)(?![a-z])"
    r"|ರಸ್ತೆ|ಕೈಗಾರಿಕಾ|ಬಡಾವಣೆ|ನಗರ|ಜಿಲ್ಲೆ|ತಾಲ್ಲೂಕು|ಗ್ರಾಮ|ಪಿನ್|सड़क|मार्ग|औद्योगिक|जिला|गांव",
    re.I,
)
_OCR_DIGITS = str.maketrans({"O": "0", "o": "0", "I": "1", "i": "1", "l": "1", "B": "8", "b": "8"})


def _find_phone(full_text: str):
    """Toll-free 1800 (0/O tolerant) -> mobile -> landline. Returns a cleaned display string or None."""
    for m in _RE_TOLLFREE.finditer(full_text):
        token = m.group(0).translate(_OCR_DIGITS)
        digits = re.sub(r"\D", "", token)
        if 10 <= len(digits) <= 13 and digits.startswith("1800"):
            return " ".join(token.split())
    for m in _RE_MOBILE.finditer(full_text):
        digits = re.sub(r"\D", "", m.group(0).translate(_OCR_DIGITS))
        if len(digits) in (10, 12) and digits[-10] in "6789":
            return digits[-10:]
    m = _RE_LANDLINE.search(full_text)
    return m.group(0) if m else None


def _clean_unit(unit: str) -> str:
    native_key = re.sub(r"[.\s]", "", unit)
    if native_key in _UNIT_NATIVE:
        return _UNIT_NATIVE[native_key]
    u = unit.lower()
    if u in ("g", "gm", "gms", "gram", "grams"):
        return "g"
    if u in ("kg", "kgs"):
        return "kg"
    if u in ("ml", "mls", "m1"):
        return "ml"
    if u in ("l", "ltr", "ltrs", "litre", "litres", "liter", "liters"):
        return "L"
    if u == "gr":
        return "g"
    return unit.lower()


_LOOSE_NUM = r"[0-9IlOoSsBbZz|]"
_RE_QTY_SPACED = re.compile(r"(?<![A-Za-z0-9.\/])((?:\d\s){1,3}\d)\s*(" + _UNIT + r")(?![A-Za-z])", re.I)
_RE_QTY_LOOSE = re.compile(
    r"(?<![A-Za-z0-9.\/])(" + _LOOSE_NUM + r"{2,5}(?:[.,][0-9]{1,3})?)\s*(" + _UNIT + r")(?![A-Za-z])", re.I)
_RE_QTY_LABELLED = re.compile(
    r"net\s*(?:wt|weight|qty|quantity|content|contents|volume|vol)\.?\s*[:\-]?\s*(?:\(?\u212e\)?|\(e\)|e)?\s*("
    + _LOOSE_NUM + r"{1,5}(?:[.,][0-9]{1,3})?)\s*(" + _UNIT + r")(?![A-Za-z])", re.I)


def _qty_loose(token: str):
    """'1S0' -> '150', '5OO' -> '500' (needs at least one real digit so words never turn into numbers)."""
    if not token or not any(c.isdigit() for c in token):
        return None
    t = token.translate(_LOOSE_TR).replace(",", ".")
    if not re.fullmatch(r"\d{1,5}(\.\d{1,3})?", t) or re.match(r"0\d", t):
        return None
    try:
        return t if float(t) > 0 else None
    except ValueError:
        return None


def _extract_net_quantity(full_text: str):
    """Net quantity with I/O/l/|/S/B/Z digit slips, '5 0 g' spacing and 9->g tolerance; date fragments are removed first."""
    text = _RE_DATE_FULL_STRIP.sub(" ", full_text)
    text = _RE_DATE_PART_STRIP.sub(" ", text)

    for m in _RE_QTY.finditer(text):
        token, unit = m.group(1), m.group(2)
        norm = _normalize_number(token)
        if norm:
            return f"{norm}{_clean_unit(unit)}"

    for m in _RE_QTY_LABELLED.finditer(text):                    # 'Net Wt. \u212e 1S0 g' - the label itself is the evidence
        norm = _qty_loose(m.group(1))
        if norm:
            return f"{norm}{_clean_unit(m.group(2))}"

    for m in _RE_QTY_SPACED.finditer(text):                      # dot-matrix / kerned '1 0 0 g'
        norm = _normalize_number(re.sub(r"\s+", "", m.group(1)))
        if norm:
            return f"{norm}{_clean_unit(m.group(2))}"

    for m in _RE_QTY_LOOSE.finditer(text):
        before = text[max(0, m.start() - 10):m.start()].lower()
        if re.search(r"(\u20b9|rs\.?|inr|mrp)\s*[:\-]?\s*$", before):
            continue
        norm = _qty_loose(m.group(1))
        if norm:
            return f"{norm}{_clean_unit(m.group(2))}"

    for m in _RE_QTY_TYPO.finditer(text):
        before = text[max(0, m.start() - 10):m.start()].lower()
        after = text[m.end():m.end() + 4]
        if re.search(r"(\u20b9|rs\.?|inr|mrp)\s*[:\-]?\s*$", before) or re.match(r"\s*[\/\-]", after):
            continue                    # looks like a price (e.g. 'Rs 109' or '109/-'), not 10 g
        return f"{m.group(1)}g"
    return None


def _normalize_price(token: str):
    """_normalize_number plus thousands separators ('1,250.00' -> '1250.00')."""
    if token and re.fullmatch(r"[0-9IlOo|]{1,3}(?:,[0-9]{3})+(?:\.[0-9]{1,2})?", token):
        token = token.replace(",", "")
    return _normalize_number(token)


_LOOSE_AMT = (r"([0-9IlOoSsBbZz|]{2,5}(?:[.,][0-9IlOoSsBbZz]{1,2})?)(?![0-9A-Za-z])(?!\s*[\/\-\.]\s*\d)" + _UNIT_AHEAD)
_RE_STRONG_LOOSE = re.compile(
    r"(?:(?<![a-z])(?:rs\.?|r5\.?|inr)|\u20b9|रु\.?|ರೂ\.?)\s*[:\-]?\s*(?<![A-Za-z0-9])" + _LOOSE_AMT, re.I)
_RE_LABEL_LOOSE = re.compile(r"(?<![0-9A-Za-z\/])" + _LOOSE_AMT, re.I)
_RE_STOP_AFTER_MRP = re.compile(
    r"(?<![a-z])(?:net\s*(?:wt|weight|qty|quantity|content|contents)|mfg|mfd|pkd|exp|best\s*before|batch|b\.?\s*no|lot\b|fssai)", re.I)


def _loose_price(token: str):
    if not token or not any(c.isdigit() for c in token):
        return None
    t = token.translate(_LOOSE_TR).replace(",", ".")
    if not re.fullmatch(r"\d{1,5}(\.\d{1,2})?", t) or re.match(r"0\d", t):
        return None
    try:
        return t if float(t) > 0 else None
    except ValueError:
        return None


def _extract_mrp(full_text: str, low: str):
    """Returns (display_text | None, has_label, tax_inclusive)."""
    alnum_low = _alnum(low)
    tax_inclusive = (any(p in low for p in TAX_PHRASES)
                     or re.search(r"incl\w*\.?\s*of\s*all\s*tax", low) is not None
                     or _fuzzy_has("inclusive of all taxes", alnum_low, 84)
                     or _fuzzy_has("incl of all taxes", alnum_low, 86))
    labels = list(_RE_MRP_LABEL.finditer(full_text))
    has_label = bool(labels) or _fuzzy_has("maximum retail price", alnum_low, 84) or _fuzzy_has("retail price", alnum_low, 90)
    has_currency = re.search(r"\u20b9|(?<![a-z])rs\.?|(?<![a-z])inr|रु|ರೂ", low) is not None

    # a) MRP label followed (even through split boxes / junk glyphs) by an amount
    for m in labels:
        window = _RE_STOP_AFTER_MRP.split(full_text[m.end(): m.end() + 70])[0]
        cands = []
        for am in _RE_AMOUNT_AFTER_LABEL.finditer(window):
            norm = _normalize_price(am.group(1))
            if norm:
                cands.append((am.group(1), norm))
        # OCR often reads the rupee sign as a lone digit ('7', '2', 'T'): 'MRP 7 120' -> ignore the lone glyph
        if len(cands) > 1 and len(cands[0][0]) == 1:
            cands = cands[1:]
        if cands:
            return f"MRP \u20b9 {cands[0][1]}", has_label, tax_inclusive
        for am in _RE_LABEL_LOOSE.finditer(window):                 # 'MRP Rs. 1S0', 'MRP B5'
            norm = _loose_price(am.group(1))
            if norm:
                return f"MRP \u20b9 {norm}", has_label, tax_inclusive

    # b) explicit currency symbol + amount anywhere (e.g. '\u20b9 10/-' in a separate box)
    for m in _RE_STRONG_PRICE.finditer(full_text):
        norm = _normalize_price(m.group(1))
        if norm:
            return f"\u20b9 {norm}", has_label, tax_inclusive
    for m in _RE_STRONG_LOOSE.finditer(full_text):
        norm = _loose_price(m.group(1))
        if norm:
            return f"\u20b9 {norm}", has_label, tax_inclusive

    # c) price tag written as '10/-' (slash may be read as | l I; as 1 or 7 only with MRP/currency context)
    for m in _RE_SLASH_DASH.finditer(full_text):
        norm = _normalize_number(m.group(1))
        if norm:
            return f"Price tag \u20b9 {norm}/-", has_label, tax_inclusive
    if has_label or has_currency:
        m = _RE_SLASH_DASH_LOOSE.search(full_text)
        if m:
            return f"Price tag \u20b9 {m.group(1)}/-", has_label, tax_inclusive

    # d) fused text with every space dropped: 'MRPRs120.00', 'MRP\u20b9120/-', 'MaximumRetailPrice:Rs.45'
    compact = re.sub(r"\s+", "", full_text.lower())
    m = re.search(r"(?:mrp|maximumretailprice|retailprice)(?:\(?incl\w*\.?ofalltaxes?\)?)?[:\-]?"
                  r"(?:rs\.?|r5\.?|inr|\u20b9)?[:\-]?([0-9ilos|bz]{1,5}(?:[.,][0-9]{1,2})?)(?![a-z0-9])", compact)
    if m and not re.match(r"(?:g|gm|kg|ml|mg|ltr|l)(?![a-z])", compact[m.end():m.end() + 3]):
        norm = _normalize_price(m.group(1).upper().replace("L", "l")) or _loose_price(m.group(1))
        if norm:
            return f"MRP \u20b9 {norm}", True, tax_inclusive
    return None, has_label, tax_inclusive


def _describe_dates(full_text: str) -> str:
    hits = _find_dates(full_text)
    parts, seen = [], set()
    for h in sorted(hits, key=lambda x: x["start"]):
        label = {"exp": "Exp", "mfg": "Mfg"}.get(h["kind"], "Date")
        txt = f"{label}: {_fmt_date(h['date'], h['fmt'])}" if h["fmt"] == "day" else f"{label}: {h['date'].strftime('%m/%Y')}"
        if txt not in seen:
            seen.add(txt)
            parts.append(txt)
    return ", ".join(parts)


# ==============================================================================
# PART 1D: THE 7-DECLARATION CHECK
# ==============================================================================

# ==============================================================================
# PART 1E: INGREDIENTS & ALLERGEN SCANNER (FSSAI food allergens + cosmetic sensitivities)
# ==============================================================================

# Each category: terms = English words (word-boundary matched, plural tolerant),
# native = Hindi / Kannada words (substring matched), substring = match inside longer words too.
ALLERGEN_DB = [
    {"id": "peanut", "name": "Peanuts", "group": "Food", "icon": "\U0001f95c",
     "terms": ["peanut", "groundnut", "arachis", "monkey nut"],
     "native": ["मूंगफली", "ಕಡಲೆಕಾಯಿ", "ನೆಲಗಡಲೆ"]},
    {"id": "treenut", "name": "Tree Nuts", "group": "Food", "icon": "\U0001f330",
     "terms": ["almond", "cashew", "walnut", "hazelnut", "pistachio", "pecan", "macadamia", "brazil nut",
               "pine nut", "tree nut", "mixed nut", "nuts"],
     "native": ["बादाम", "काजू", "अखरोट", "पिस्ता", "ಬಾದಾಮಿ", "ಗೋಡಂಬಿ", "ಪಿಸ್ತಾ", "ಅಕ್ರೋಟ್", "ಅಕ್ರೋಡ್"]},
    {"id": "milk", "name": "Milk", "group": "Food", "icon": "\U0001f95b",
     "terms": ["milk", "dairy", "lactose", "whey", "casein", "caseinate", "butter", "ghee", "cream", "cheese",
               "curd", "yogurt", "yoghurt", "paneer", "buttermilk", "milk solids", "milk powder", "skim milk",
               "lactalbumin", "lactoglobulin", "khoya", "khoa", "mawa", "malai", "milkfat", "milk fat"],
     "native": ["दूध", "घी", "मक्खन", "दही", "पनीर", "ಹಾಲು", "ತುಪ್ಪ", "ಬೆಣ್ಣೆ", "ಮೊಸರು", "ಪನೀರ್", "ಚೀಸ್"]},
    {"id": "soy", "name": "Soy", "group": "Food", "icon": "\U0001fad8",
     "terms": ["soy", "soya", "soybean", "soya bean", "soy bean", "lecithin", "tofu", "edamame", "miso", "tempeh"],
     "native": ["सोया", "ಸೋಯಾ"]},
    {"id": "wheat", "name": "Wheat", "group": "Food", "icon": "\U0001f33e",
     "terms": ["wheat", "gluten", "maida", "atta", "semolina", "suji", "sooji", "rava", "durum", "barley", "rye",
               "oat", "oatmeal", "spelt", "malt", "refined flour"],
     "native": ["गेहूं", "गेहूँ", "मैदा", "आटा", "ग्लूटेन", "ಗೋಧಿ", "ಮೈದಾ", "ಗ್ಲುಟನ್", "ಗೋಧಿ ಹಿಟ್ಟು"]},
    {"id": "egg", "name": "Eggs", "group": "Food", "icon": "\U0001f95a",
     "terms": ["egg", "albumen", "ovalbumin", "egg white", "egg yolk", "egg powder"],
     "native": ["अंडा", "अंडे", "ಮೊಟ್ಟೆ"]},
    {"id": "fish", "name": "Fish", "group": "Food", "icon": "\U0001f41f",
     "terms": ["fish", "anchovy", "anchovies", "tuna", "salmon", "cod", "sardine", "mackerel", "surimi",
               "fish oil", "fish gelatin"],
     "native": ["मछली", "ಮೀನು"]},
    {"id": "crustacean", "name": "Crustacean Shellfish", "group": "Food", "icon": "\U0001f990",
     "terms": ["shrimp", "prawn", "crab", "lobster", "crayfish", "crawfish", "krill", "crustacean", "shellfish"],
     "native": ["झींगा", "केकड़ा", "ಸೀಗಡಿ", "ಏಡಿ"]},
    {"id": "sesame", "name": "Sesame", "group": "Food", "icon": "\U0001f33f",
     "terms": ["sesame", "til", "gingelly", "tahini", "benne", "sesamum"],
     "native": ["तिल", "ಎಳ್ಳು"]},
    {"id": "mustard", "name": "Mustard", "group": "Food", "icon": "\U0001f7e1",
     "terms": ["mustard", "sarson", "rai"],
     "native": ["सरसों", "राई", "ಸಾಸಿವೆ"]},
    {"id": "celery", "name": "Celery", "group": "Food", "icon": "\U0001f96c",
     "terms": ["celery", "celeriac", "celery seed", "celery salt"],
     "native": []},
    {"id": "lupin", "name": "Lupin", "group": "Food", "icon": "\U0001f33c",
     "terms": ["lupin", "lupine", "lupini", "lupin flour"],
     "native": []},
    {"id": "mollusc", "name": "Molluscs", "group": "Food", "icon": "\U0001f9aa",
     "terms": ["mollusc", "mollusk", "oyster", "clam", "mussel", "scallop", "squid", "calamari", "octopus",
               "cuttlefish", "abalone", "whelk", "snail", "escargot"],
     "native": []},
    {"id": "sulphite", "name": "Sulphites", "group": "Food", "icon": "\U0001f9ea", "substring": True,
     "terms": ["sulphite", "sulfite", "sulphur dioxide", "sulfur dioxide", "metabisulphite", "metabisulfite",
               "bisulphite", "bisulfite"],
     "regex": r"(?<![a-z0-9])(?:e|ins)\s*-?\s*22[0-8](?!\d)",
     "native": ["सल्फाइट", "ಸಲ್ಫೈಟ್"]},
    {"id": "paraben", "name": "Parabens", "group": "Cosmetic", "icon": "\U0001f9f4", "substring": True,
     "terms": ["paraben"], "native": ["पैराबेन", "ಪ್ಯಾರಬೆನ್"]},
    {"id": "fragrance", "name": "Fragrance", "group": "Cosmetic", "icon": "\U0001f338", "substring": True,
     "terms": ["fragrance", "parfum", "perfume", "aroma"], "native": ["सुगंध", "ಸುಗಂಧ"]},
    {"id": "lanolin", "name": "Lanolin", "group": "Cosmetic", "icon": "\U0001f411", "substring": True,
     "terms": ["lanolin", "wool wax", "wool alcohol"], "native": ["लैनोलिन", "ಲ್ಯಾನೋಲಿನ್"]},
]
ALLERGEN_NAMES = [a["name"] for a in ALLERGEN_DB]
FOOD_ALLERGEN_COUNT = sum(1 for a in ALLERGEN_DB if a["group"] == "Food")      # 14 major food allergens

# Names stored by older scans (before Shellfish was split into Crustacean Shellfish + Molluscs)
_LEGACY_ALLERGEN_IDS = {"Shellfish": "crustacean"}
_LEGACY_FILTER_NAMES = {"Crustacean Shellfish": ["Shellfish"], "Molluscs": ["Shellfish"]}

# Phrases that LOOK like an allergen but are not (or point to a different one) are rewritten before matching.
_ALLERGEN_REWRITES = [
    (re.compile(r"(?:cocoa|cacao|shea|mango|kokum|illipe|sal)\s*butter"), " "),
    (re.compile(r"body\s*butter"), " "),
    (re.compile(r"cream\s*of\s*tartar"), " "),
    (re.compile(r"(?:sunflower|rapeseed|canola)\s*lecithin"), " "),
    (re.compile(r"peanut\s*butter"), " peanut "),
    (re.compile(r"almond\s*(?:butter|milk)"), " almond "),
    (re.compile(r"cashew\s*(?:butter|milk)"), " cashew "),
    (re.compile(r"coconut\s*(?:milk|cream)"), " coconut "),
    (re.compile(r"(?:soy|soya)\s*(?:milk|cream)"), " soy "),
    (re.compile(r"oat\s*milk"), " oat "),
    (re.compile(r"(?:rice|hemp|pea)\s*milk"), " "),
    (re.compile(r"milk\s*of\s*magnesia"), " "),
]


def _compile_allergen(cat: dict):
    alt = "|".join(sorted((re.escape(t).replace(r"\ ", r"\s*") for t in cat["terms"]), key=len, reverse=True))
    if cat.get("substring"):
        pattern = f"(?:{alt})"
    else:
        pattern = rf"(?<![a-z])(?:{alt})(?:es|s)?(?![a-z])"
    rx = re.compile(pattern)
    extra = re.compile(cat["regex"]) if cat.get("regex") else None
    return rx, extra


_ALLERGEN_RX = {cat["id"]: _compile_allergen(cat) for cat in ALLERGEN_DB}


def scan_allergens(text: str) -> dict:
    """Returns {category id: [matched terms]} for every allergen / sensitivity keyword found in text."""
    low = _normalize_native_digits(str(text or "")).lower().replace("\u200c", "").replace("\u200d", "")
    for rx, repl in _ALLERGEN_REWRITES:
        low = rx.sub(repl, low)
    found = {}
    for cat in ALLERGEN_DB:
        rx, extra = _ALLERGEN_RX[cat["id"]]
        hits = [" ".join(m.group(0).split()) for m in rx.finditer(low)]
        if extra:
            hits += [" ".join(m.group(0).upper().split()) for m in extra.finditer(low)]
        hits += [n for n in cat["native"] if n in low]
        if hits:
            seen, uniq = set(), []
            for h in hits:
                if h not in seen:
                    seen.add(h)
                    uniq.append(h)
            found[cat["id"]] = uniq
    return found


_BL = r"\s*[:\-\u2013]?\s*"
_RE_ING_HEADER = re.compile(
    r"(?<![a-z])(?:ingredients?(?:\s*list)?|composition)(?![a-z])" + _BL
    + r"|सामग्री" + _BL + r"|अवयव" + _BL + r"|संघटक" + _BL
    + r"|ಪದಾರ್ಥಗಳು" + _BL + r"|ಪದಾರ್ಥ" + _BL + r"|ಘಟಕಾಂಶಗಳು" + _BL + r"|ಸಂಯೋಜನೆ" + _BL,
    re.I,
)
_RE_CONTAINS_HEADER = re.compile(
    r"(?<![a-z])(?:contains?|allergen\s*(?:information|advice|declaration|info)?)\s*[:\-\u2013]"
    r"|इसमें\s*शामिल\s*[:\-]|एलर्जी\s*[:\-]|ಅಲರ್ಜಿ\s*(?:ಮಾಹಿತಿ)?\s*[:\-]",
    re.I,
)
_RE_ING_STOP = re.compile(
    r"(?<![a-z])(?:nutrition(?:al)?|nutritive|typical\s*values?|per\s*100|energy\s*\(?\s*kcal|storage|store\s*in|"
    r"store\s*at|keep\s*in|directions?|how\s*to\s*use|manufactured|mfd|mfg|marketed|packed|best\s*before|use\s*by|"
    r"net\s*(?:wt|weight|qty|quantity|content|contents|volume)|mrp|m\.\s*r\.\s*p|maximum\s*retail|customer\s*care|"
    r"consumer\s*care|fssai|lic\.?\s*no|allergen|may\s*contain|might\s*contain|traces?\s*of|warning|caution|"
    r"batch|lot\s*no|expiry|exp)(?![a-z])"
    r"|(?<![a-z])contains?\s*[:\-\u2013]"
    r"|पोषण|निर्माता|भंडारण|ಪೌಷ್ಟಿಕ|ತಯಾರಕರು|ಉತ್ಪಾದನಾ|ಶೇಖರಣೆ|ಗರಿಷ್ಠ\s*ಚಿಲ್ಲರೆ|ನಿವ್ವಳ",
    re.I,
)
_RE_MAY_CONTAIN = re.compile(
    r"(?:may\s*contain|might\s*contain|traces?\s*of|processed\s*in\s*a\s*(?:facility|factory|unit)"
    r"|manufactured\s*in\s*a\s*(?:facility|factory|unit))[^.;]{0,150}",
    re.I,
)
_MAX_ING_CHARS = 800


def _cut_block(text: str, start: int, limit: int = _MAX_ING_CHARS) -> str:
    stop = _RE_ING_STOP.search(text, start)
    end = min(stop.start() if stop else len(text), start + limit)
    return " ".join(text[start:end].split()).strip(" ,;:-\u2013")


def _letters(text: str) -> int:
    return sum(1 for ch in text if ch.isalpha())


def extract_ingredients_block(side_lines: list):
    """
    Finds the Ingredients / Composition (or 'Contains:') block. Returns a dict:
    {found, header, side, text, contains_statement, may_contain, contains_side}.
    """
    out = {"found": False, "header": "", "side": None, "text": "", "contains_statement": "",
           "may_contain": "", "contains_side": None}
    texts = [(i + 1, " ".join(_normalize_native_digits(" ".join(s)).split())) for i, s in enumerate(side_lines)]

    for idx, text in texts:                                             # 1) explicit ingredient header
        for m in _RE_ING_HEADER.finditer(text):
            block = _cut_block(text, m.end())
            if _letters(block) >= 4:
                out.update(found=True, header=m.group(0).strip(" :-\u2013").strip(), side=idx, text=block)
                break
        if out["found"]:
            break

    for idx, text in texts:                                             # 2) 'Contains: milk, soy' declaration
        m = _RE_CONTAINS_HEADER.search(text)
        if m:
            block = _cut_block(text, m.end(), 260)
            if _letters(block) >= 3:
                out.update(contains_statement=block, contains_side=idx)
                break

    for idx, text in texts:                                             # 3) 'May contain traces of ...'
        m = _RE_MAY_CONTAIN.search(text)
        if m:
            out["may_contain"] = " ".join(m.group(0).split())
            break

    if not out["found"] and out["contains_statement"]:                  # only a 'Contains:' line exists
        out.update(found=True, header="Contains", side=out["contains_side"], text=out["contains_statement"])
    return out


def _allergen_entry(cat_id: str, terms: list, source: str) -> dict:
    cat = next(c for c in ALLERGEN_DB if c["id"] == cat_id)
    return {"id": cat_id, "name": cat["name"], "group": cat["group"], "icon": cat["icon"],
            "terms": terms, "source": source}


def analyze_ingredients_and_allergens(side_lines: list) -> dict:
    """
    Ingredient-list extraction + allergen / sensitivity scan across every side of the product.

    Scope: the ingredient list (+ any 'Contains:' line) when one is printed; otherwise the 'Contains:' line;
    otherwise the whole label text (flagged as lower-confidence).
    """
    side_lines = [list(s) for s in (side_lines or [])]
    block = extract_ingredients_block(side_lines)
    all_text = " ".join(" ".join(s) for s in side_lines)

    entries = {}
    if block["found"]:
        scope = "ingredients" if block["header"] != "Contains" else "declared"
        for cid, terms in scan_allergens(block["text"]).items():
            entries[cid] = _allergen_entry(cid, terms, "ingredient list" if scope == "ingredients" else "declared")
        if block["contains_statement"]:
            for cid, terms in scan_allergens(block["contains_statement"]).items():
                if cid in entries:
                    entries[cid]["terms"] = list(dict.fromkeys(entries[cid]["terms"] + terms))
                else:
                    entries[cid] = _allergen_entry(cid, terms, "declared 'Contains' line")
    elif all_text.strip():
        scope = "full_text"
        for cid, terms in scan_allergens(all_text).items():
            entries[cid] = _allergen_entry(cid, terms, "label text (no ingredient list found)")
    else:
        scope = "none"

    traces = []
    if block["may_contain"]:
        for cid in scan_allergens(block["may_contain"]):
            if cid not in entries:
                traces.append(next(c["name"] for c in ALLERGEN_DB if c["id"] == cid))

    allergens = [entries[c["id"]] for c in ALLERGEN_DB if c["id"] in entries]
    food = [a["name"] for a in allergens if a["group"] == "Food"]
    cosmetic = [a["name"] for a in allergens if a["group"] == "Cosmetic"]

    parts = []
    if food:
        parts.append("\u26a0\ufe0f Contains: " + ", ".join(food))
    if cosmetic:
        parts.append("\u26a0\ufe0f Sensitivity ingredients: " + ", ".join(cosmetic))
    note = ""
    if parts:
        summary, level = "  |  ".join(parts), "warn"
        if scope == "full_text":
            note = "No ingredient list was detected, so these matches come from other label text. Verify on the pack."
    elif scope in ("ingredients", "declared"):
        summary, level = "\u2705 No Major Common Allergens Detected", "good"
    elif scope == "full_text":
        summary, level = "\u2139\ufe0f No ingredient list detected \u2014 no major allergen words found in the label text", "neutral"
        note = "Scan the back panel that carries the Ingredients list for a complete allergen check."
    else:
        summary, level = "\u2139\ufe0f No label text available for an allergen check", "neutral"

    return {
        "found": block["found"], "header": block["header"], "side": block["side"], "text": block["text"],
        "contains_statement": block["contains_statement"], "may_contain": block["may_contain"],
        "scope": scope, "allergens": allergens, "names": food + cosmetic, "food_names": food,
        "cosmetic_names": cosmetic, "traces": traces, "summary": summary, "level": level, "note": note,
    }


# Kannada (೦-೯) and Devanagari (०-९) digits -> ASCII so dates, prices and quantities parse the same way
_NATIVE_DIGITS = str.maketrans({
    **{chr(0x0CE6 + i): str(i) for i in range(10)},
    **{chr(0x0966 + i): str(i) for i in range(10)},
})


def _normalize_native_digits(text: str) -> str:
    return text.translate(_NATIVE_DIGITS)


_RE_KANNADA = re.compile(r"[\u0C80-\u0CFF]")
_RE_DEVANAGARI = re.compile(r"[\u0900-\u097F]")


def _side_label(sides: list) -> str:
    return ", ".join(f"Side {i}" for i in sides)


def _evaluate_text(lines: list, side_index: int = None):
    """
    Runs the 7-declaration check + expiry safety on ONE body of text.
    Returns (results, safety, full_text). Each result includes status PASS/FAIL/INSUFFICIENT_EVIDENCE,
    confidence (0-1), evidence snippet, and side index.
    """
    lines = [_repair_ocr_line(l) for l in lines]
    full_text = _normalize_native_digits(" ".join(lines))
    low = full_text.lower()
    compact = re.sub(r"\s+", "", low)
    alnum = _alnum(low)
    results = {}

    def record(rule_idx: int, status: str, value: str, confidence: float = 0.0, evidence: str = "", reason: str = ""):
        rule = RULES[rule_idx]
        passed = status == VERDICT_PASS
        results[rule["name"]] = {
            "passed": passed,
            "status": status,
            "extracted_value": value,
            "rule_ref": rule["ref"],
            "confidence": round(float(confidence), 2),
            "evidence": (evidence or value or "")[:180],
            "reason": reason,
            "side": side_index,
        }

    # 1. Generic / Common Name
    name_label = _RE_NAME_LABEL.search(full_text)
    matched = next((k for k in COMMODITY_KEYWORDS if _word_in(k, low, compact)), None)
    if not matched:                                   # plural / singular tolerance: 'shampoos', 'cookie', 'serums'
        words = set(re.findall(r"[a-z]{3,}", low))
        stems = words | {w[:-1] for w in words if w.endswith("s")} | {w[:-2] for w in words if w.endswith("es")}
        matched = next((k for k in COMMODITY_KEYWORDS if k.isascii() and " " not in k and k in stems), None)
    if not matched and _rf_fuzz is not None:
        matched = next((k for k in COMMODITY_KEYWORDS
                        if k.isascii() and len(_alnum(k)) >= 6 and _fuzzy_has(k, alnum, 90)), None)
    if name_label and not matched:
        shown = " ".join(name_label.group(1).split())
        record(0, VERDICT_PASS, shown.title(), 0.85, name_label.group(0).strip(), "Commodity name declared on a labelled line")
    elif matched:
        record(0, VERDICT_PASS, matched.title(), 0.92, matched, "Commodity keyword found")
    elif len(full_text.strip()) < 12:
        record(0, VERDICT_INSUFFICIENT, "Not readable", 0.15, full_text[:80], "Too little readable text to confirm commodity name")
    else:
        record(0, VERDICT_INSUFFICIENT, "Not clearly detected", 0.25, full_text[:80], "Commodity name not confidently detected; manual review needed (not auto-failed)")

    # 2. MRP
    mrp_display, has_label, tax_inclusive = _extract_mrp(full_text, low)
    if mrp_display:
        record(1, VERDICT_PASS, mrp_display, 0.95, mrp_display, "MRP amount evidenced")
    elif has_label and tax_inclusive:
        record(1, VERDICT_INSUFFICIENT, "MRP label found (amount not readable)", 0.45, "MRP/Inclusive of all taxes", "MRP label present but amount unreadable")
    elif has_label:
        record(1, VERDICT_INSUFFICIENT, "MRP label found, amount unreadable", 0.40, "MRP label", "MRP label present but amount unreadable")
    elif tax_inclusive:
        record(1, VERDICT_INSUFFICIENT, "Tax-inclusive price text found, MRP amount not readable", 0.35, "inclusive of all taxes", "Price context found but MRP amount missing")
    else:
        record(1, VERDICT_INSUFFICIENT, "Not detected / not readable", 0.20, "", "MRP not evidenced in OCR; manual review required")

    # 3. Net Quantity
    qty = _extract_net_quantity(full_text)
    if qty:
        record(2, VERDICT_PASS, qty, 0.94, qty, "Net quantity evidenced")
    elif any(k in low for k in NET_QTY_LABELS if not k.isascii()) or \
            re.search(r"net\s*(wt|weight|qty|quantity|content|contents|volume|vol)(?![a-z])", low):
        record(2, VERDICT_INSUFFICIENT, "Net quantity label found, amount unreadable", 0.42, "net quantity label", "Quantity label present but amount/unit unreadable")
    else:
        record(2, VERDICT_INSUFFICIENT, "Not detected / not readable", 0.20, "", "Net quantity not evidenced in OCR; manual review required")

    # 4. Mfg / Packing / Expiry Date
    date_desc = _describe_dates(full_text)
    date_kw = _RE_DATE_KW.search(low)
    safety = evaluate_expiry_safety(full_text, side_lines=[lines])
    if safety.get("status") == "EXPIRED":
        record(3, VERDICT_PASS, f"{date_desc or safety.get('expiry_str','Date found')} (expiry evidenced)", 0.9, date_desc or safety.get('expiry_str',''), "Date declaration found; expiry evaluated separately")
    elif date_desc:
        record(3, VERDICT_PASS, date_desc, 0.9, date_desc, "Date declaration evidenced")
    elif date_kw:
        record(3, VERDICT_INSUFFICIENT, f"{date_kw.group(0).upper()} keyword found, date unreadable", 0.45, date_kw.group(0), "Date keyword present but readable date value missing")
    elif _fuzzy_any(["best before", "use before", "date of manufacture", "date of packing"], alnum, 88):
        record(3, VERDICT_INSUFFICIENT, "Date declaration found (month/year unreadable)", 0.4, "date keyword", "Date text present but value unreadable")
    else:
        record(3, VERDICT_INSUFFICIENT, "Not detected / not readable", 0.2, "", "Date declaration not evidenced in OCR; manual review required")

    # 5. Country of Origin
    explicit = _RE_COUNTRY.search(full_text)
    city = next((c for c in INDIAN_PLACES if _word_in(c, low, compact)), None)
    if explicit:
        shown = " ".join(explicit.group(0).split())
        val = f"India ({shown})" if (_RE_DEVANAGARI.search(shown) or _RE_KANNADA.search(shown)) else shown.title()
        record(4, VERDICT_PASS, val, 0.9, shown, "Country/origin declaration evidenced")
    elif city:
        record(4, VERDICT_PASS, f"India (Mfd. in {city.title()})", 0.75, city, "Indian place/manufacture location evidenced")
    elif re.search(r"(?:madein|productof|countryoforigin|mfdin|manufacturedin|packedin|originindia)(india|[a-z]{4,})", compact):
        record(4, VERDICT_PASS, "India (Made in India)" if "india" in compact else "Country of Origin declared", 0.8,
               "made in", "Origin declaration evidenced in fused text")
    elif _fuzzy_any(["country of origin", "made in india", "product of india", "manufactured in india", "packed in india"], alnum, 85):
        record(4, VERDICT_PASS, "Country of Origin label detected", 0.7, "country of origin", "Origin label detected")
    else:
        record(4, VERDICT_INSUFFICIENT, "Not detected / not readable", 0.2, "", "Country of origin not evidenced in OCR; manual review required")

    # 6. Consumer Care Details
    email = _RE_EMAIL.search(full_text) or _RE_EMAIL_LOOSE.search(full_text)
    phone = _find_phone(full_text)
    url = _RE_URL.search(full_text)
    care_num = _find_care_number(full_text)
    pobox = _RE_POBOX.search(full_text)
    grievance = _RE_GRIEVANCE.search(full_text)
    care_kw = (any(k in low for k in CARE_KEYWORDS)
               or _fuzzy_any(["customer care", "consumer care", "consumer complaints", "customer service", "toll free"], alnum, 86))
    if email:
        record(5, VERDICT_PASS, re.sub(r"\s+", "", email.group(0)), 0.95, email.group(0), "Consumer care email evidenced")
    elif phone:
        record(5, VERDICT_PASS, phone, 0.92, phone, "Consumer care phone evidenced")
    elif care_num:
        record(5, VERDICT_PASS, care_num, 0.8, care_num, "Consumer care number evidenced (label + digits)")
    elif url:
        shown_url = re.sub(r"\s+", "", url.group(0))
        record(5, VERDICT_PASS, shown_url, 0.78, shown_url, "Consumer care web address evidenced")
    elif pobox:
        record(5, VERDICT_PASS, f"Care Postal Address ({' '.join(pobox.group(0).upper().split())})", 0.82, pobox.group(0), "Postal care address evidenced")
    elif grievance:
        record(5, VERDICT_PASS, "Grievance / consumer-care address present", 0.72, grievance.group(0)[:120], "Grievance/address text evidenced")
    elif care_kw:
        record(5, VERDICT_INSUFFICIENT, "Consumer care section found, contact unreadable", 0.45, "consumer care keyword", "Care section present but contact details unreadable")
    else:
        record(5, VERDICT_INSUFFICIENT, "Not detected / not readable", 0.2, "", "Consumer care details not evidenced in OCR; manual review required")

    # 7. Manufacturer / Packer / Importer
    mfg = next((k for k in MFG_KEYWORDS if _word_in(k, low, compact)), None)
    fuzzy_mfg = None
    if not mfg:
        fuzzy_mfg = _fuzzy_any(["manufactured by", "marketed by", "packed by", "imported by", "industrial estate", "registered office",
                                  "distributed by", "packaged by", "manufacturer", "mfd by", "mktd by"], alnum, 84)
    if mfg or fuzzy_mfg:
        idx = low.find(mfg) if mfg else -1
        src = full_text if len(full_text) == len(low) else low
        snippet = " ".join(src[idx: idx + 70].split()) if idx >= 0 else (mfg or fuzzy_mfg).title()
        has_addr = bool(_RE_ADDRESS.search(full_text) or _RE_PIN_CONF.search(full_text) or _RE_PIN_LABEL.search(full_text)
                        or _RE_PIN_SPACED.search(full_text) or _RE_ADDR_WORDS.search(full_text) or city)
        if has_addr:
            record(6, VERDICT_PASS, f"Verified: {snippet}", 0.9, snippet, "Manufacturer/importer and address cues evidenced")
        else:
            record(6, VERDICT_INSUFFICIENT, f"{snippet} (address not fully evidenced)", 0.55, snippet, "Manufacturer/importer name found but complete address not confidently evidenced")
    else:
        record(6, VERDICT_INSUFFICIENT, "Not detected / not readable", 0.2, "", "Manufacturer/importer info not evidenced in OCR; manual review required")

    return results, safety, full_text



def _combine_rule_status(per_side_results, rule_name):
    """Pick best evidence across sides: PASS > INSUFFICIENT (with evidence) > FAIL > INSUFFICIENT."""
    passes = [r for r in per_side_results if r.get("status") == VERDICT_PASS]
    if passes:
        best = max(passes, key=lambda r: (r.get("confidence", 0), len(str(r.get("extracted_value", "")))))
        return best, [r.get("side") for r in passes if r.get("side")]
    insuff = [r for r in per_side_results if r.get("status") == VERDICT_INSUFFICIENT]
    fails = [r for r in per_side_results if r.get("status") == VERDICT_FAIL]
    if insuff:
        best = max(insuff, key=lambda r: (r.get("confidence", 0), len(str(r.get("evidence", "")))))
        return best, [r.get("side") for r in insuff if r.get("side")]
    if fails:
        return fails[0], [r.get("side") for r in fails if r.get("side")]
    return per_side_results[0], []


def check_compliance(extracted_lines, side_lines: list = None) -> dict:
    """
    Evaluates extracted text (a list of lines OR one multiline string, e.g. Gemini's full_text) against the
    7 mandatory Rule 6 declarations.
    Evidence-aware: each rule is PASS / FAIL / INSUFFICIENT_EVIDENCE.
    Overall verdict is COMPLIANT / NON_COMPLIANT / NEEDS_REVIEW.
    """
    # Gemini Vision returns verbatim multiline text: normalise first (a plain string or a list of lines both work)
    sides = [normalize_vision_lines(s) for s in side_lines] if side_lines else [normalize_vision_lines(extracted_lines)]
    if not sides:
        sides = [[]]
    sides = [[_repair_ocr_line(l) for l in s] for s in sides]
    all_lines = [ln for s in sides for ln in s]

    per_side = []
    for i, s in enumerate(sides):
        res, safety, text = _evaluate_text(s, side_index=i + 1)
        per_side.append((res, safety, text))

    combined_lines = []
    for i, s in enumerate(sides):
        combined_lines.extend(s)
        if i < len(sides) - 1:
            combined_lines.append(";")
    comb_results, _comb_safety, full_text = _evaluate_text(combined_lines, side_index=None)
    comb_safety = evaluate_expiry_safety(full_text, side_lines=sides)

    results, violations, review_items = {}, [], []
    for rule in RULES:
        name = rule["name"]
        side_candidates = [per_side[i][0][name] for i in range(len(per_side))]
        comb = dict(comb_results[name])
        best, found_on = _combine_rule_status(side_candidates + [comb], name)
        if best.get("status") == VERDICT_PASS and not found_on:
            found_on = [i + 1 for i in range(len(per_side)) if per_side[i][0][name].get("status") == VERDICT_PASS]
        status = best.get("status", VERDICT_INSUFFICIENT)
        passed = status == VERDICT_PASS
        label = _side_label(found_on) if found_on else ("All sides combined" if passed else "No clear evidence")
        if status == VERDICT_INSUFFICIENT:
            label = _side_label(found_on) if found_on else "Needs manual review"
        results[name] = {
            "passed": passed,
            "status": status,
            "extracted_value": best.get("extracted_value", "Not Found"),
            "rule_ref": rule["ref"],
            "found_on": found_on,
            "found_label": label,
            "confidence": best.get("confidence", 0.0),
            "evidence": best.get("evidence", ""),
            "reason": best.get("reason", ""),
            "source_side": found_on[0] if found_on else best.get("side"),
        }
        if status == VERDICT_FAIL:
            violations.append(violation_for(rule, detail=best.get("reason") or rule["detail"], status=VERDICT_FAIL))
        elif status == VERDICT_INSUFFICIENT:
            review_items.append({"rule": f"{rule['ref']} \u2014 {rule['title']}", "severity": rule["severity"],
                                 "detail": best.get("reason") or "Insufficient evidence; manual review required.", "status": VERDICT_INSUFFICIENT})

    safety = dict(comb_safety)
    safety["found_on"] = [i + 1 for i, (_r, s, _t) in enumerate(per_side) if s.get("status") not in ("UNKNOWN", "NEEDS_REVIEW")]
    if safety.get("status") == "EXPIRED":
        violations.insert(0, {"rule": "Expired Commodity Alert", "severity": "Critical", "detail": safety["message"], "status": VERDICT_FAIL})
    elif safety.get("status") in ("UNKNOWN", "NEEDS_REVIEW"):
        review_items.insert(0, {"rule": "Expiry / Use-by Date Evidence", "severity": "Critical",
                                "detail": safety.get("message", "Expiry date not confidently evidenced."), "status": VERDICT_INSUFFICIENT})

    total = len(results)
    passed_n = sum(1 for r in results.values() if r.get("status") == VERDICT_PASS)
    failed_n = sum(1 for r in results.values() if r.get("status") == VERDICT_FAIL)
    insufficient_n = sum(1 for r in results.values() if r.get("status") == VERDICT_INSUFFICIENT)
    decided_n = passed_n + failed_n
    coverage_pct = round((decided_n / total * 100), 1) if total else 0.0

    if failed_n > 0 or safety.get("is_safe") is False:
        overall_verdict = "NON_COMPLIANT"
    elif insufficient_n > 0 or safety.get("status") in ("UNKNOWN", "NEEDS_REVIEW"):
        overall_verdict = "NEEDS_REVIEW"
    else:
        overall_verdict = "COMPLIANT"

    side_scores = []
    for i, (res, _s, _t) in enumerate(per_side):
        n_ok = sum(1 for r in res.values() if r.get("status") == VERDICT_PASS)
        n_ins = sum(1 for r in res.values() if r.get("status") == VERDICT_INSUFFICIENT)
        side_scores.append({"side": i + 1, "passed_count": n_ok, "insufficient_count": n_ins, "total_count": total, "lines": len(sides[i])})

    ingredients = analyze_ingredients_and_allergens(sides)
    # Advisory only: the FSSAI facility check never changes the Rule 6 score or verdict
    fssai = evaluate_fssai(sides, ingredients.get("food_names") or [])

    return {
        "overall_compliant": overall_verdict == "COMPLIANT",
        "overall_verdict": overall_verdict,
        "score": round(passed_n / total * 100, 1),
        "passed_count": passed_n,
        "failed_count": failed_n,
        "insufficient_count": insufficient_n,
        "decided_count": decided_n,
        "total_count": total,
        "coverage_pct": coverage_pct,
        "selective_accuracy": None,
        "checks": results,
        "violations": violations,
        "review_items": review_items,
        "safety": safety,
        "lines": all_lines,
        "side_lines": sides,
        "side_count": len(sides),
        "side_scores": side_scores,
        "raw_text": full_text,
        "ingredients": ingredients,
        "fssai": fssai,
        "ruleset": {"name": "Legal Metrology (Packaged Commodities) Rules, 2011", "version": "v2-evidence-aware", "reviewed_on": "2026-12-08"},
    }


# ==============================================================================
# PART 2: PERSISTENT SQLITE DATABASE (INSPECTIONS, COMPLAINTS & FEEDBACK)
# ==============================================================================

# Columns added by migration (existing databases keep all their data).
_INSPECTION_MIGRATIONS = [
    ("checks_json", "TEXT DEFAULT ''"),
    ("diagnostics_json", "TEXT DEFAULT ''"),
    ("text_height_mm", "REAL"),
    ("visual_quality", "TEXT DEFAULT ''"),
    ("auto_compliance_status", "TEXT DEFAULT ''"),
    ("auto_score", "REAL"),
    ("auto_expiry_status", "TEXT DEFAULT ''"),
    ("manual_checklist", "TEXT DEFAULT ''"),
    ("manual_remarks", "TEXT DEFAULT ''"),
    ("manual_expiry", "TEXT DEFAULT ''"),
    ("manual_verified", "INTEGER DEFAULT 0"),
    ("manual_verified_by", "TEXT DEFAULT ''"),
    ("manual_verified_at", "TEXT DEFAULT ''"),
    # multi-side scanning, ingredients / allergens and the Scan History vault
    ("ingredients_text", "TEXT DEFAULT ''"),
    ("allergens_text", "TEXT DEFAULT ''"),
    ("image_count", "INTEGER DEFAULT 1"),
    ("preview_image_path", "TEXT DEFAULT ''"),
    # evidence-aware abstention (v2)
    ("overall_verdict", "TEXT DEFAULT ''"),
    ("coverage_pct", "REAL"),
    ("insufficient_count", "INTEGER DEFAULT 0"),
    ("review_items_json", "TEXT DEFAULT ''"),
    ("date_evidence_json", "TEXT DEFAULT ''"),
    ("ruleset_version", "TEXT DEFAULT ''"),
]

# Columns added to the complaints table by migration (existing rows stay intact).
_COMPLAINT_MIGRATIONS = [
    ("evidence_path", "TEXT DEFAULT ''"),
]

_DB_READY = False


@contextmanager
def _connect(row_factory: bool = False):
    conn = sqlite3.connect(DB_PATH, timeout=15)
    if row_factory:
        conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db():
    """Creates tables on first run and applies ALTER TABLE migrations (idempotent, data-safe)."""
    global _DB_READY
    if _DB_READY and os.path.exists(DB_PATH):
        return
    with _connect() as conn:
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS inspections (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                inspection_code TEXT,
                timestamp TEXT,
                scanned_by TEXT,
                product_name TEXT,
                mrp TEXT,
                net_qty TEXT,
                expiry_status TEXT,
                compliance_status TEXT,
                score REAL,
                violations_summary TEXT,
                inspector_status TEXT DEFAULT 'Pending Review',
                inspector_notes TEXT DEFAULT ''
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS complaints (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                complaint_id TEXT UNIQUE,
                timestamp TEXT,
                consumer_name TEXT,
                contact TEXT,
                product_name TEXT,
                seller_brand TEXT,
                violation_type TEXT,
                description TEXT,
                status TEXT DEFAULT 'Open',
                inspector_remarks TEXT DEFAULT 'Awaiting Legal Metrology Officer review.'
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS feedback (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT,
                user_name TEXT,
                rating INTEGER,
                category TEXT,
                comments TEXT
            )
        """)

        # --- migration: add any missing inspection columns -------------------------
        existing = {row[1] for row in cur.execute("PRAGMA table_info(inspections)").fetchall()}
        for col, ddl in _INSPECTION_MIGRATIONS:
            if col not in existing:
                cur.execute(f"ALTER TABLE inspections ADD COLUMN {col} {ddl}")

        existing_c = {row[1] for row in cur.execute("PRAGMA table_info(complaints)").fetchall()}
        for col, ddl in _COMPLAINT_MIGRATIONS:
            if col not in existing_c:
                cur.execute(f"ALTER TABLE complaints ADD COLUMN {col} {ddl}")

        # Seed initial demo records only if database is brand new
        cur.execute("SELECT COUNT(*) FROM complaints")
        if cur.fetchone()[0] == 0:
            now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
            cur.execute("""
                INSERT INTO complaints (complaint_id, timestamp, consumer_name, contact, product_name, seller_brand, violation_type, description, status, inspector_remarks)
                VALUES
                ('CMP-1001', ?, 'Aarav Sharma', 'aarav.s@email.com', 'Imported Protein Bar', 'QuickMart Retail', 'Missing Country of Origin & MRP', 'Sticker covers original label and lacks Indian MRP in INR.', 'Under Investigation', 'Field inspection scheduled at QuickMart Retail.'),
                ('CMP-1002', ?, 'Priya Nair', '9845012345', 'Organic Herbal Tea 250g', 'FreshBasket Store', 'Missing Consumer Care Details', 'No helpline number or grievance email printed on box.', 'Open', 'Awaiting Legal Metrology Officer review.')
            """, (now_str, now_str))

        cur.execute("SELECT COUNT(*) FROM feedback")
        if cur.fetchone()[0] == 0:
            now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
            cur.execute("""
                INSERT INTO feedback (timestamp, user_name, rating, category, comments)
                VALUES (?, 'Rohan Verma', 5, 'Scanner Accuracy', 'Instant expiry date check and 7-rule table make label verification effortless.')
            """, (now_str,))
    _DB_READY = True


def log_inspection(scanned_by: str, report: dict, diagnostics: dict = None, image_count: int = 1,
                   preview_image: bytes = None, ocr_mode: str = "") -> str:
    """Logs a completed product scan into inspections (evidence-aware, backward compatible schema)."""
    init_db()
    diagnostics = diagnostics or {}
    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    checks = report["checks"]
    product_name = checks[RULES[0]["name"]]["extracted_value"]
    mrp = checks[RULES[1]["name"]]["extracted_value"]
    net_qty = checks[RULES[2]["name"]]["extracted_value"]
    expiry_status = report["safety"]["status"]
    verdict = report.get("overall_verdict") or ("COMPLIANT" if report.get("overall_compliant") else "NON_COMPLIANT")
    comp_status = {"COMPLIANT": "Compliant", "NON_COMPLIANT": "Non-Compliant", "NEEDS_REVIEW": "Needs Review"}.get(verdict, verdict)
    viol_summary = "; ".join(v["rule"] for v in report.get("violations", [])) if report.get("violations") else "None"
    review_summary = "; ".join(v["rule"] for v in report.get("review_items", []))
    if review_summary:
        viol_summary = (viol_summary + " | REVIEW: " + review_summary).strip(" |")
    height_mm = (diagnostics.get("text_height") or {}).get("avg_mm")
    quality_label = (diagnostics.get("quality") or {}).get("label", "")

    ing = report.get("ingredients") or {}
    ingredients_text = (ing.get("text") or "")[:2000]
    allergens_text = ", ".join(ing.get("names") or [])

    diag_store = dict(diagnostics)
    diag_store["ingredients"] = ing
    diag_store["fssai"] = report.get("fssai")
    diag_store["safety"] = {k: report["safety"].get(k) for k in ("status", "is_safe", "expiry_str", "message", "found_on", "date_evidence", "chosen_date")}
    diag_store["ocr_mode"] = ocr_mode
    diag_store["image_count"] = int(image_count)
    diag_store["side_scores"] = report.get("side_scores")
    diag_store["coverage_pct"] = report.get("coverage_pct")
    diag_store["overall_verdict"] = verdict

    with _connect() as conn:
        cur = conn.cursor()
        cur.execute("SELECT COALESCE(MAX(id), 0) FROM inspections")
        next_num = cur.fetchone()[0] + 101
        insp_code = f"INSP-{next_num}"
        while cur.execute("SELECT 1 FROM inspections WHERE inspection_code = ?", (insp_code,)).fetchone():
            next_num += 1
            insp_code = f"INSP-{next_num}"
        cur.execute("""
            INSERT INTO inspections (
                inspection_code, timestamp, scanned_by, product_name, mrp, net_qty,
                expiry_status, compliance_status, score, violations_summary,
                checks_json, diagnostics_json, text_height_mm, visual_quality,
                auto_compliance_status, auto_score, auto_expiry_status,
                ingredients_text, allergens_text, image_count, preview_image_path,
                overall_verdict, coverage_pct, insufficient_count, review_items_json, date_evidence_json, ruleset_version
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            insp_code, now_str, scanned_by, product_name, mrp, net_qty,
            expiry_status, comp_status, report["score"], viol_summary,
            json.dumps(checks, ensure_ascii=False),
            json.dumps(diag_store, ensure_ascii=False, default=str),
            height_mm, quality_label, comp_status, report["score"], expiry_status,
            ingredients_text, allergens_text, int(image_count), "",
            verdict, report.get("coverage_pct"), report.get("insufficient_count", 0),
            json.dumps(report.get("review_items", []), ensure_ascii=False),
            json.dumps(report.get("safety", {}).get("date_evidence", []), ensure_ascii=False),
            (report.get("ruleset") or {}).get("version", ""),
        ))
        if preview_image:
            try:
                path = save_scan_thumbnail(insp_code, preview_image)
                cur.execute("UPDATE inspections SET preview_image_path = ? WHERE inspection_code = ?",
                            (path, insp_code))
            except Exception:
                pass
    return insp_code


def get_all_inspections() -> list:
    init_db()
    with _connect(row_factory=True) as conn:
        rows = conn.execute("SELECT * FROM inspections ORDER BY id DESC").fetchall()
        return [dict(r) for r in rows]


def get_inspection(inspection_code: str):
    init_db()
    with _connect(row_factory=True) as conn:
        row = conn.execute("SELECT * FROM inspections WHERE inspection_code = ?", (inspection_code,)).fetchone()
        return dict(row) if row else None


def update_inspection_review(inspection_code: str, inspector_status: str, inspector_notes: str):
    init_db()
    with _connect() as conn:
        conn.execute(
            "UPDATE inspections SET inspector_status = ?, inspector_notes = ? WHERE inspection_code = ?",
            (inspector_status, inspector_notes, inspection_code),
        )


def delete_inspection(inspection_code: str) -> bool:
    """Delete one inspection record and its saved thumbnail. Returns True if a row was deleted."""
    init_db()
    insp = get_inspection(inspection_code)
    if not insp:
        return False
    # remove thumbnail file if present
    path = insp.get("preview_image_path") or ""
    if path:
        root = os.path.realpath(THUMB_DIR)
        full = os.path.realpath(path)
        if full.startswith(root + os.sep) and os.path.isfile(full):
            try:
                os.remove(full)
            except OSError:
                pass
    with _connect() as conn:
        cur = conn.execute("DELETE FROM inspections WHERE inspection_code = ?", (inspection_code,))
        return cur.rowcount > 0


# ------------------------------------------------------------------------------
# Officer Manual Verification Checklist
# ------------------------------------------------------------------------------

def _safe_json(text, default):
    try:
        value = json.loads(text) if text else default
        return value if isinstance(value, type(default)) else default
    except (ValueError, TypeError):
        return default


def parse_inspection_checks(insp: dict) -> list:
    """
    Returns one entry per Rule 6 declaration for the manual checklist/UI.
    Includes evidence-aware status/confidence while remaining backward compatible with legacy rows.
    """
    stored = _safe_json(insp.get("checks_json"), {})
    manual = _safe_json(insp.get("manual_checklist"), {})
    violations_text = insp.get("violations_summary") or ""
    known_values = {
        RULES[0]["name"]: insp.get("product_name"),
        RULES[1]["name"]: insp.get("mrp"),
        RULES[2]["name"]: insp.get("net_qty"),
    }
    items = []
    for rule in RULES:
        name = rule["name"]
        if name in stored:
            raw = stored[name] or {}
            status = raw.get("status") or ("PASS" if raw.get("passed") else "INSUFFICIENT_EVIDENCE")
            passed = status == "PASS" or bool(raw.get("passed"))
            value = raw.get("extracted_value", "Not Found")
            found_label = raw.get("found_label", "")
            confidence = raw.get("confidence")
            reason = raw.get("reason", "")
            evidence = raw.get("evidence", "")
        else:  # legacy record
            passed = rule["ref"] not in violations_text
            status = "PASS" if passed else "INSUFFICIENT_EVIDENCE"
            value = known_values.get(name) or ("Detected (value not stored)" if passed else "Not Found")
            found_label = ""
            confidence = None
            reason = "Legacy row (status inferred)"
            evidence = ""
        items.append({
            "name": name, "ref": rule["ref"], "ocr_passed": passed, "status": status, "ocr_value": value,
            "found_label": found_label, "confidence": confidence, "reason": reason, "evidence": evidence,
            "manual": manual.get(name) if name in manual else None,
        })
    return items


def needs_manual_review(insp: dict) -> bool:
    """Flags records with insufficient evidence, missing/unread declarations, poor image quality, or needs-review verdict."""
    if insp.get("manual_verified"):
        return False
    items = parse_inspection_checks(insp)
    inconclusive = any((not i.get("ocr_passed")) or i.get("status") == VERDICT_INSUFFICIENT for i in items)
    quality = (insp.get("visual_quality") or "")
    poor_quality = bool(quality) and quality != "Clear Surface"
    expiry = str(insp.get("expiry_status") or "").upper()
    verdict = str(insp.get("overall_verdict") or insp.get("compliance_status") or "").upper()
    return inconclusive or poor_quality or expiry in ("UNKNOWN", "NEEDS_REVIEW") or "NEEDS_REVIEW" in verdict or verdict == "NEEDS REVIEW"



def save_manual_verification(inspection_code: str, checklist: dict, remarks: str,
                             officer: str, expiry_override: str = "AUTO") -> dict:
    """
    Saves the officer's per-declaration ticks + remarks, recalculates the compliance score and status,
    and updates violations. expiry_override: 'AUTO' | 'SAFE' | 'EXPIRED'.
    Everything the Inspector Dashboard shows is derived from these columns, so it updates automatically.
    """
    init_db()
    insp = get_inspection(inspection_code)
    if not insp:
        raise ValueError(f"Inspection {inspection_code} not found.")

    verified = [r for r in RULES if checklist.get(r["name"])]
    score = round(len(verified) / len(RULES) * 100, 1)

    auto_expiry = insp.get("auto_expiry_status") or insp.get("expiry_status") or "UNKNOWN"
    expiry_status = auto_expiry if expiry_override in (None, "", "AUTO") else expiry_override

    compliant = len(verified) == len(RULES) and expiry_status != "EXPIRED"
    status = "Compliant" if compliant else "Non-Compliant"

    violations = [violation_for(r)["rule"] for r in RULES if not checklist.get(r["name"])]
    if expiry_status == "EXPIRED":
        violations.insert(0, "Expired Commodity Alert")
    summary = "; ".join(violations) if violations else "None"

    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    auto_status = insp.get("auto_compliance_status") or insp.get("compliance_status")
    auto_score = insp.get("auto_score") if insp.get("auto_score") is not None else insp.get("score")

    with _connect() as conn:
        conn.execute("""
            UPDATE inspections SET
                compliance_status = ?, score = ?, expiry_status = ?, violations_summary = ?,
                manual_checklist = ?, manual_remarks = ?, manual_expiry = ?,
                manual_verified = 1, manual_verified_by = ?, manual_verified_at = ?,
                auto_compliance_status = ?, auto_score = ?, auto_expiry_status = ?
            WHERE inspection_code = ?
        """, (
            status, score, expiry_status, summary,
            json.dumps({r["name"]: bool(checklist.get(r["name"])) for r in RULES}, ensure_ascii=False),
            remarks or "", "" if expiry_override in (None, "", "AUTO") else expiry_override,
            officer, now_str,
            auto_status, auto_score, auto_expiry,
            inspection_code,
        ))
    return {
        "inspection_code": inspection_code, "compliance_status": status, "score": score,
        "verified_count": len(verified), "total_count": len(RULES),
        "previous_status": insp.get("compliance_status"), "previous_score": insp.get("score"),
        "violations_summary": summary, "verified_at": now_str,
    }


# ------------------------------------------------------------------------------
# Complaints & feedback
# ------------------------------------------------------------------------------

def _prepare_evidence(image_bytes: bytes):
    """Validates and normalises an evidence photo (EXIF-rotated, RGB, max 1600 px). Raises ValueError if invalid."""
    if not image_bytes:
        raise ValueError("No image data received.")
    if len(image_bytes) > MAX_EVIDENCE_BYTES:
        raise ValueError("Evidence image is larger than 15 MB.")
    try:
        img = ImageOps.exif_transpose(Image.open(io.BytesIO(image_bytes))).convert("RGB")
    except Exception as exc:
        raise ValueError("The attached file is not a valid image (use JPG or PNG).") from exc
    img.thumbnail((1600, 1600))
    return img


def save_evidence_image(complaint_id: str, img) -> str:
    """Saves a prepared evidence image under evidence_uploads/ and returns its path."""
    os.makedirs(EVIDENCE_DIR, exist_ok=True)
    safe_id = re.sub(r"[^A-Za-z0-9\-]", "", complaint_id) or "complaint"
    stamp = datetime.datetime.now().strftime("%Y%m%d%H%M%S")
    path = os.path.join(EVIDENCE_DIR, f"{safe_id}_{stamp}.jpg")
    img.save(path, "JPEG", quality=88, optimize=True)
    return path


def get_evidence_bytes(path: str):
    """Reads a stored evidence image; refuses paths outside evidence_uploads/. Returns bytes or None."""
    if not path:
        return None
    root = os.path.realpath(EVIDENCE_DIR)
    full = os.path.realpath(path)
    if not full.startswith(root + os.sep) or not os.path.isfile(full):
        return None
    with open(full, "rb") as fh:
        return fh.read()


def submit_complaint(consumer_name: str, contact: str, product_name: str, seller_brand: str,
                     violation_type: str, description: str, evidence_bytes: bytes = None) -> str:
    """Registers a complaint; optional photo evidence is validated, saved to evidence_uploads/ and linked."""
    init_db()
    prepared = _prepare_evidence(evidence_bytes) if evidence_bytes else None   # fail before any DB write
    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    with _connect() as conn:
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) FROM complaints")
        next_id = 1001 + cur.fetchone()[0]
        comp_id = f"CMP-{next_id}"
        while cur.execute("SELECT 1 FROM complaints WHERE complaint_id = ?", (comp_id,)).fetchone():
            next_id += 1
            comp_id = f"CMP-{next_id}"
        evidence_path = save_evidence_image(comp_id, prepared) if prepared is not None else ""
        cur.execute("""
            INSERT INTO complaints (complaint_id, timestamp, consumer_name, contact, product_name, seller_brand,
                                    violation_type, description, evidence_path)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (comp_id, now_str, consumer_name, contact, product_name, seller_brand, violation_type,
              description, evidence_path))
    return comp_id


def get_all_complaints() -> list:
    init_db()
    with _connect(row_factory=True) as conn:
        rows = conn.execute("SELECT * FROM complaints ORDER BY id DESC").fetchall()
        return [dict(r) for r in rows]


def get_complaint_by_id(complaint_id: str):
    init_db()
    with _connect(row_factory=True) as conn:
        row = conn.execute(
            "SELECT * FROM complaints WHERE UPPER(complaint_id) = UPPER(?)", (complaint_id.strip(),)
        ).fetchone()
        return dict(row) if row else None


def update_complaint_status(complaint_id: str, status: str, remarks: str):
    init_db()
    with _connect() as conn:
        conn.execute(
            "UPDATE complaints SET status = ?, inspector_remarks = ? WHERE complaint_id = ?",
            (status, remarks, complaint_id),
        )


def submit_feedback(user_name: str, rating: int, category: str, comments: str):
    init_db()
    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    with _connect() as conn:
        conn.execute(
            "INSERT INTO feedback (timestamp, user_name, rating, category, comments) VALUES (?, ?, ?, ?, ?)",
            (now_str, user_name, rating, category, comments),
        )


def get_all_feedback() -> list:
    init_db()
    with _connect(row_factory=True) as conn:
        rows = conn.execute("SELECT * FROM feedback ORDER BY id DESC").fetchall()
        return [dict(r) for r in rows]


# ------------------------------------------------------------------------------
# Scan History vault (thumbnails, search / filter, stored ingredients & expiry)
# ------------------------------------------------------------------------------

def save_scan_thumbnail(insp_code: str, image_bytes: bytes) -> str:
    """Saves a small JPEG preview for an inspection under scan_history_thumbs/ and returns its path."""
    img = _prepare_evidence(image_bytes)
    img.thumbnail((520, 520))
    os.makedirs(THUMB_DIR, exist_ok=True)
    safe = re.sub(r"[^A-Za-z0-9\-]", "", insp_code) or "scan"
    path = os.path.join(THUMB_DIR, f"{safe}.jpg")
    img.save(path, "JPEG", quality=82, optimize=True)
    return path


def get_thumbnail_bytes(path: str):
    """Reads a stored scan thumbnail; refuses paths outside scan_history_thumbs/. Returns bytes or None."""
    if not path:
        return None
    root = os.path.realpath(THUMB_DIR)
    full = os.path.realpath(path)
    if not full.startswith(root + os.sep) or not os.path.isfile(full):
        return None
    with open(full, "rb") as fh:
        return fh.read()


def parse_inspection_ingredients(insp: dict) -> dict:
    """
    Ingredients & allergen result for a stored inspection. Older records (scanned before this feature)
    come back with recorded=False so the UI can say so instead of claiming 'no allergens'.
    """
    diag = _safe_json(insp.get("diagnostics_json"), {})
    ing = diag.get("ingredients")
    if isinstance(ing, dict) and ing:
        ing = dict(ing)
        ing["recorded"] = True
        return ing
    text = insp.get("ingredients_text") or ""
    names = [n.strip() for n in (insp.get("allergens_text") or "").split(",") if n.strip()]
    if text or names:
        cats = {c["name"]: c for c in ALLERGEN_DB}
        by_id = {c["id"]: c for c in ALLERGEN_DB}
        for old, cid in _LEGACY_ALLERGEN_IDS.items():
            cats.setdefault(old, by_id[cid])
        allergens = [{"id": cats[n]["id"], "name": n, "group": cats[n]["group"], "icon": cats[n]["icon"],
                      "terms": [], "source": "stored"} for n in names if n in cats]
        food = [a["name"] for a in allergens if a["group"] == "Food"]
        cosm = [a["name"] for a in allergens if a["group"] == "Cosmetic"]
        parts = ([f"\u26a0\ufe0f Contains: {', '.join(food)}"] if food else []) + \
                ([f"\u26a0\ufe0f Sensitivity ingredients: {', '.join(cosm)}"] if cosm else [])
        return {"found": bool(text), "header": "", "side": None, "text": text, "contains_statement": "",
                "may_contain": "", "scope": "ingredients", "allergens": allergens, "names": food + cosm,
                "food_names": food, "cosmetic_names": cosm, "traces": [], "recorded": True, "note": "",
                "summary": "  |  ".join(parts) if parts else "\u2705 No Major Common Allergens Detected",
                "level": "warn" if parts else "good"}
    return {"found": False, "header": "", "side": None, "text": "", "contains_statement": "", "may_contain": "",
            "scope": "none", "allergens": [], "names": [], "food_names": [], "cosmetic_names": [], "traces": [],
            "recorded": False, "note": "", "level": "neutral",
            "summary": "\u2139\ufe0f Ingredient scan was not recorded for this scan"}


def parse_inspection_safety(insp: dict) -> dict:
    """Expiry safety dict (status / is_safe / message) rebuilt from a stored inspection."""
    diag = _safe_json(insp.get("diagnostics_json"), {})
    stored = diag.get("safety")
    status = insp.get("expiry_status") or "UNKNOWN"
    if isinstance(stored, dict) and stored.get("status") == status and stored.get("message"):
        return stored
    msg = {"SAFE": "SAFE TO USE", "EXPIRED": "PAST EXPIRY DATE. DO NOT USE."}.get(
        status, "EXPIRY DATE NOT READABLE \u2014 Please verify manually.")
    return {"status": status, "is_safe": {"SAFE": True, "EXPIRED": False}.get(status), "message": msg}


def parse_inspection_fssai(insp: dict):
    """FSSAI facility-check result stored with an inspection, or None for scans made before this feature."""
    fs = _safe_json(insp.get("diagnostics_json"), {}).get("fssai")
    return fs if isinstance(fs, dict) and fs.get("status") else None


HISTORY_SORTS = ["Newest first", "Oldest first", "Highest score", "Lowest score", "Product A\u2013Z"]


def search_scan_history(query: str = "", compliance: str = "All", expiry: str = "All", allergen: str = "All",
                        include_inspector: bool = True, only_codes=None, sort: str = "Newest first",
                        date_from=None, date_to=None) -> list:
    """Browse / search / filter every stored scan. Consumers pass include_inspector=False."""
    rows = get_all_inspections()
    if not include_inspector:
        rows = [r for r in rows if not str(r.get("scanned_by") or "").upper().startswith("LMO")]
    if only_codes is not None:
        wanted = set(only_codes)
        rows = [r for r in rows if r["inspection_code"] in wanted]
    if compliance in ("Compliant", "Non-Compliant"):
        rows = [r for r in rows if r.get("compliance_status") == compliance]
    if expiry in ("SAFE", "EXPIRED", "UNKNOWN"):
        rows = [r for r in rows if (r.get("expiry_status") or "UNKNOWN") == expiry]
    if allergen == "Any allergen":
        rows = [r for r in rows if (r.get("allergens_text") or "").strip()]
    elif allergen == "No allergens detected":
        rows = [r for r in rows if not (r.get("allergens_text") or "").strip()]
    elif allergen and allergen != "All":
        wanted_names = {allergen.lower()} | {n.lower() for n in _LEGACY_FILTER_NAMES.get(allergen, [])}
        rows = [r for r in rows if wanted_names & {a.strip().lower() for a in (r.get("allergens_text") or "").split(",")}]
    if date_from:
        rows = [r for r in rows if (r.get("timestamp") or "")[:10] >= str(date_from)]
    if date_to:
        rows = [r for r in rows if (r.get("timestamp") or "")[:10] <= str(date_to)]
    needle = (query or "").strip().lower()
    if needle:
        keys = ("inspection_code", "product_name", "mrp", "net_qty", "ingredients_text", "allergens_text",
                "violations_summary", "scanned_by")
        rows = [r for r in rows if needle in " ".join(str(r.get(k) or "") for k in keys).lower()]
    if sort == "Oldest first":
        rows = sorted(rows, key=lambda r: r["id"])
    elif sort == "Highest score":
        rows = sorted(rows, key=lambda r: (-(r.get("score") or 0), -r["id"]))
    elif sort == "Lowest score":
        rows = sorted(rows, key=lambda r: ((r.get("score") or 0), -r["id"]))
    elif sort == "Product A\u2013Z":
        rows = sorted(rows, key=lambda r: ((r.get("product_name") or "~").lower(), -r["id"]))
    return rows


# ------------------------------------------------------------------------------
# PDF-safe text (core PDF fonts are Latin-1 only): Hindi / Kannada are glossed or masked, never raise
# ------------------------------------------------------------------------------

_PDF_CHAR_MAP = {
    "\u20b9": "Rs.", "\u2014": "-", "\u2013": "-", "\u2019": "'", "\u2018": "'", "\u201c": '"', "\u201d": '"',
    "\u2022": "-", "\u2265": ">=", "\u2264": "<=", "\u2248": "~", "\u00d7": "x", "\u2192": "->", "\u2026": "...",
    "\u00b7": "-", "\u2713": "", "\u2714": "",
}

# Known packaging phrases -> English gloss, so the certificate stays meaningful instead of showing "[Kannada]"
_NATIVE_GLOSSARY = [
    ("ಗರಿಷ್ಠ ಚಿಲ್ಲರೆ ಬೆಲೆ", "Kannada", "Max Retail Price"),
    ("ನಿವ್ವಳ ತೂಕ", "Kannada", "Net Weight"),
    ("ನಿವ್ವಳ ಪ್ರಮಾಣ", "Kannada", "Net Quantity"),
    ("ಉತ್ಪಾದನಾ ದಿನಾಂಕ", "Kannada", "Mfg Date"),
    ("ಅವಧಿ ಮುಗಿಯುವ ದಿನಾಂಕ", "Kannada", "Expiry Date"),
    ("ಭಾರತದಲ್ಲಿ ತಯಾರಿಸಲಾಗಿದೆ", "Kannada", "Made in India"),
    ("ಗ್ರಾಹಕ ಸೇವೆ", "Kannada", "Consumer Care"),
    ("ತಯಾರಕರು", "Kannada", "Manufacturer"),
    ("ಪದಾರ್ಥಗಳು", "Kannada", "Ingredients"),
    ("अधिकतम खुदरा मूल्य", "Hindi", "Max Retail Price"),
    ("भारत में निर्मित", "Hindi", "Made in India"),
    ("ग्राहक सेवा", "Hindi", "Consumer Care"),
    ("निर्माता", "Hindi", "Manufacturer"),
    ("सामग्री", "Hindi", "Ingredients"),
]
_GLOSSARY_RX = [(re.compile(r"\s*".join(re.escape(w) for w in native.split())), f"[{lang}: {gloss}]")
                for native, lang, gloss in _NATIVE_GLOSSARY]
_RE_EMOJI = re.compile("[\U0001F000-\U0001FFFF\u2600-\u27BF\u2B00-\u2BFF\uFE0F\u200d]")


def pdf_safe_text(value) -> str:
    """Latin-1-safe text for fpdf2 core fonts. Kannada / Hindi runs become English glosses or [Kannada] / [Hindi]."""
    text = str(value)
    text = text.replace("\u200c", "").replace("\u200d", "")                  # joiners split script runs
    for rx, repl in _GLOSSARY_RX:
        text = rx.sub(repl, text)
    text = re.sub(r"[\u0C80-\u0CFF]+", "[Kannada]", text)
    text = re.sub(r"[\u0900-\u097F]+", "[Hindi]", text)
    text = re.sub(r"[\u0980-\u0BFF\u0C00-\u0C7F\u0D00-\u0DFF]+", "[Indic]", text)
    text = re.sub(r"(?:\[(Kannada|Hindi|Indic)\]\s*){2,}", lambda m: f"[{m.group(1)}] ", text)
    for src, dst in _PDF_CHAR_MAP.items():
        text = text.replace(src, dst)
    text = _RE_EMOJI.sub("", text)
    text = text.encode("latin-1", "replace").decode("latin-1")
    return re.sub(r"\?{3,}", "?", text)
