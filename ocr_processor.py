"""
ocr_processor.py
----------------
Gemini Vision OCR pipeline for Indian packaged-commodity labels (replaces the local RapidOCR engine).

Features:
  - Uses the official `google-genai` SDK:  from google import genai / from google.genai import types
  - Primary model + automatic fallback model (default: gemini-3.1-flash-lite -> gemini-4-hydrogen).
    The order can be swapped from the app sidebar or with the constants below (useful for free-tier keys).
  - API key comes from the sidebar field, GEMINI_API_KEY / GOOGLE_API_KEY, st.secrets or .env (never hard-coded, never logged)
  - Verbatim transcription of printed / curved / stamped / dot-matrix / multilingual (English, Hindi, Kannada) text
  - One transcribed line + legibility score + tight bounding box per printed line (structured JSON), with a plain-text
    parsing fallback if the model ever replies with unstructured text
  - Date-band rescue: if no date was found, the top and bottom strips of the label are re-read at full resolution
  - Printed text height (min / avg / max in px and estimated mm, Rule 8 check) from the returned boxes
  - Visual quality diagnostics (Surface Glare, Blur, Curved / Tilted Surface) with OpenCV
  - Multi-side scanning: every photo of the same product (front / back / lid) is read separately and the
    diagnostics are merged into one product-level result

Public API used by app.py / compliance_engine.py is unchanged:
    scan_product_sides(...), SPEED_PRESETS, DEFAULT_SPEED, DEFAULT_LABEL_WIDTH_MM, MIN_TEXT_HEIGHT_MM,
    LANG_MODES, DEFAULT_LANG_MODE, languages_for_mode, plain_mode_name, MAX_SIDES
Each entry of scan_product_sides()["sides"] additionally carries:
    full_text, boxes, box_count, avg_confidence, applied_rotation, annotated_image_path, processing_ms, model_used
"""

import hashlib
import io
import json
import os
import re
import tempfile
import threading
import time

import cv2
import numpy as np
import streamlit as st
from PIL import Image, ImageOps

try:                                           # official Google Gen AI SDK
    from google import genai
    from google.genai import types
    _GENAI_IMPORT_ERROR = None
except Exception as _exc:                      # the app still starts; scanning shows a clear install message
    genai = types = None
    _GENAI_IMPORT_ERROR = _exc

try:                                           # pydantic ships with google-genai; used only to describe the JSON schema
    from pydantic import BaseModel, Field
except Exception:                              # pragma: no cover
    BaseModel = Field = None

# ------------------------------------------------------------------------------
# Models  (EASY SWITCH: edit these two constants, or use the sidebar selector in app.py)
# ------------------------------------------------------------------------------

PRIMARY_MODEL = "gemini-3.1-flash-lite"        # tried first
FALLBACK_MODEL = "gemini-4-hydrogen"           # used automatically when the primary call fails / returns nothing

MODEL_ORDERS = {                               # labels are shown verbatim in the sidebar selector
    "Flash-Lite first, Hydrogen fallback (default)": (PRIMARY_MODEL, FALLBACK_MODEL),
    "Hydrogen first, Flash-Lite fallback (swap if your key has no quota for Flash-Lite)": (FALLBACK_MODEL, PRIMARY_MODEL),
}
DEFAULT_MODEL_ORDER = next(iter(MODEL_ORDERS))

REQUEST_TIMEOUT_MS = 90_000                    # per Gemini call
MAX_OUTPUT_TOKENS = 16_384
ATTEMPTS_PER_MODEL = 2                         # a second attempt is made only for transient errors (429 / 5xx / timeout)
MAX_LINES_PER_SIDE = 400

# ------------------------------------------------------------------------------
# Tunable constants
# ------------------------------------------------------------------------------

# "Scan Detail" now controls the longest image side (px) that is sent to Gemini, and how hard the date rescue tries.
SPEED_PRESETS = {
    "Fast": 1280,
    "Balanced": 1792,
    "Detailed (small print)": 2560,
}
DEFAULT_SPEED = "Detailed (small print)"
MAX_SOURCE_SIDE = 3200                         # working copy used for crops (date-band rescue)
JPEG_QUALITY = 92
RESCUE_BUDGET = {"Fast": 0, "Balanced": 1, "Detailed (small print)": 2}   # number of strips re-read when no date is found

DEFAULT_LABEL_WIDTH_MM = 100.0
BOX_TO_GLYPH_RATIO = 0.80
MIN_TEXT_HEIGHT_MM = 1.0
MIN_CONF_FOR_HEIGHT = 0.25
MAX_BOX_HEIGHT_FRACTION = 0.20                 # a "line" box taller than 20% of the photo is a paragraph, not a line

GLARE_PIXEL_PCT = 5.0
BLUR_LAPLACIAN_VAR = 35.0
LOW_CONTRAST_STD = 20.0
LOW_AVG_CONFIDENCE = 0.50

LABEL_CLEAR = "Clear Surface"
LABEL_GLARE = "Glare Detected"
LABEL_BLUR = "Blur / Low Sharpness"
LABEL_CURVED = "Curved / Tilted Surface"

MAX_SIDES = 6
DEFAULT_CONFIDENCE = 0.75                      # used when the model omits a legibility score

_DATE_RE = re.compile(
    r"\b\d{1,2}\s*[\/\-.]\s*\d{2,4}\b"
    r"|\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?\s*[\-\/,]?\s*\d{2,4}\b", re.I)
_PRICE_HINT_RE = re.compile(r"\u20b9|(?<![a-z])rs\.?|(?<![a-z])inr|m\.?\s*r\.?\s*p|maximum\s*retail|\d\s*[\/|]\s*-", re.I)

# ------------------------------------------------------------------------------
# OCR language modes (the labels are shown verbatim in the app's selector).
# With Gemini every script is read regardless of the mode; the mode only tells the model which scripts to expect.
# ------------------------------------------------------------------------------

LANG_MODES = {
    "English Only (Fast)": {"packs": (), "plain": "English only"},
    "Multilingual: English + Hindi (\u0939\u093f\u0928\u094d\u0926\u0940)": {"packs": ("hi",), "plain": "English + Hindi"},
    "Multilingual: English + Kannada (\u0c95\u0ca8\u0ccd\u0ca8\u0ca1)": {"packs": ("kn",), "plain": "English + Kannada"},
    "All Languages: English + Hindi + Kannada": {"packs": ("hi", "kn"), "plain": "English + Hindi + Kannada"},
}
DEFAULT_LANG_MODE = next(iter(LANG_MODES))

SCRIPT_PACKS = {
    "hi": {"label": "Hindi (Devanagari)", "script": re.compile(r"[\u0900-\u097F]")},
    "kn": {"label": "Kannada", "script": re.compile(r"[\u0C80-\u0CFF]")},
}


def languages_for_mode(mode_label: str) -> tuple:
    return tuple(LANG_MODES.get(mode_label, LANG_MODES[DEFAULT_LANG_MODE])["packs"])


def plain_mode_name(mode_label: str) -> str:
    return LANG_MODES.get(mode_label, LANG_MODES[DEFAULT_LANG_MODE])["plain"]


def _plain_from_codes(codes: tuple) -> str:
    names = ["English"] + [{"hi": "Hindi", "kn": "Kannada"}[c] for c in codes if c in SCRIPT_PACKS]
    return " + ".join(names) if len(names) > 1 else "English only"


# ------------------------------------------------------------------------------
# Gemini client, API key and model order
# ------------------------------------------------------------------------------

class GeminiOCRError(RuntimeError):
    """Raised when no configured Gemini model could read the image (message is safe to show to the user)."""


_CLIENTS = {}
_CLIENT_LOCK = threading.Lock()
_KEY_RE = re.compile(r"AIza[0-9A-Za-z_\-]{20,}")


def _redact(text) -> str:
    return _KEY_RE.sub("[redacted-key]", str(text))


_KEY_NAMES = ("GEMINI_API_KEY", "GOOGLE_API_KEY")
SESSION_KEY_FIELD = "gemini_api_key_input"        # st.session_state key of the sidebar field (this session only)


def _clean_key(value) -> str:
    """Strips blanks and the quotes Windows 'set VAR="..."' / .env files often leave around a key."""
    return str(value or "").strip().strip('"').strip("'").strip()


def _dotenv_value(name: str) -> str:
    """Reads NAME=value from a .env file in the working folder or next to this file (no extra package needed)."""
    for folder in (os.getcwd(), os.path.dirname(os.path.abspath(__file__))):
        try:
            with open(os.path.join(folder, ".env"), encoding="utf-8-sig") as fh:
                for line in fh:
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    k = k.strip()
                    if k.lower().startswith("export "):
                        k = k[7:].strip()
                    if k == name and _clean_key(v):
                        return _clean_key(v)
        except OSError:
            continue
    return ""


def get_api_key() -> str:
    """
    Gemini API key, first match wins: key typed in the sidebar (this session only) -> environment variable
    (GEMINI_API_KEY, GOOGLE_API_KEY) -> Streamlit secrets -> .env file. Returns '' when none is configured.
    """
    try:
        typed = _clean_key(st.session_state.get(SESSION_KEY_FIELD, ""))
    except Exception:
        typed = ""
    if typed:
        return typed
    for name in _KEY_NAMES:
        val = _clean_key(os.environ.get(name))
        if val:
            return val
    for name in _KEY_NAMES:
        try:
            val = _clean_key(st.secrets.get(name, ""))
        except Exception:                          # no secrets.toml, or Streamlit not fully initialised
            val = ""
        if val:
            return val
    for name in _KEY_NAMES:
        val = _dotenv_value(name)
        if val:
            return val
    return ""


def gemini_status() -> tuple:
    """(ready, message) for the UI. Never reveals the key itself."""
    if _GENAI_IMPORT_ERROR is not None:
        return False, "The google-genai package is not installed. Run:  pip install -U google-genai"
    if not get_api_key():
        return False, ("No Gemini API key found. Open the sidebar \u2192 \U0001f916 Gemini OCR model and paste your key, "
                       "or set GEMINI_API_KEY (environment variable, .streamlit/secrets.toml or .env) and restart the app.")
    return True, "Gemini API key found."


def resolve_models(model_order=None) -> tuple:
    """model_order = None | a key of MODEL_ORDERS | (primary, fallback). Returns a de-duplicated tuple of model IDs."""
    if model_order is None:
        models = MODEL_ORDERS[DEFAULT_MODEL_ORDER]
    elif isinstance(model_order, str):
        models = MODEL_ORDERS.get(model_order) or (model_order,)
    else:
        models = tuple(model_order)
    return tuple(dict.fromkeys(m for m in models if m)) or MODEL_ORDERS[DEFAULT_MODEL_ORDER]


def _get_client():
    if _GENAI_IMPORT_ERROR is not None:
        raise GeminiOCRError("The google-genai package is not installed. Run:  pip install -U google-genai")
    key = get_api_key()
    if not key:
        raise GeminiOCRError("No Gemini API key found. Paste it in the sidebar (Gemini OCR model) or set GEMINI_API_KEY.")
    with _CLIENT_LOCK:
        client = _CLIENTS.get(key)
        if client is None:
            try:
                client = genai.Client(api_key=key, http_options=types.HttpOptions(timeout=REQUEST_TIMEOUT_MS))
            except Exception:                  # older SDK without HttpOptions timeout
                client = genai.Client(api_key=key)
            _CLIENTS.clear()
            _CLIENTS[key] = client
        return client


# ------------------------------------------------------------------------------
# Prompts and response schema
# ------------------------------------------------------------------------------

SYSTEM_PROMPT = """You are a high-fidelity OCR engine for photographs of Indian retail product labels (Legal Metrology audit). Your only job is to transcribe the text that is physically present on the pack.

WHAT TO READ
- Every piece of printed, embossed, engraved, inkjet, dot-matrix or stamped text, including: text on curved or tilted surfaces, text on coloured or curved headers (white-on-colour, red-on-orange), tightly spaced UPPERCASE blocks, tiny or condensed print, faint or partly smudged date stamps, text printed sideways or upside-down, and text in any script (English, Hindi / Devanagari, Kannada and other Indian scripts).
- Pay special attention to: product / brand / commodity name; net quantity (Net Wt, Net Qty, Net Content, Net Volume with units g, kg, mg, ml, L, litre, pieces, units); MRP and price (₹, Rs., Rs, INR, MRP, M.R.P., "/-", "Inclusive of all taxes", "Incl. of all taxes"); dates and codes (MFD, MFG, Mfg. Date, Packed On, PKD, EXP, Expiry, Best Before, Use By, Use Before, "X months from manufacture", Batch / Lot no.); Country of Origin (Made in India, Product of ...); manufacturer / packer / marketer / importer name and full address including the PIN code; FSSAI licence number; consumer-care details (phone, toll-free number, email, website); ingredients and allergen statements.

HOW TO TRANSCRIBE
- Copy VERBATIM. Never translate, transliterate, summarise, correct spelling, expand abbreviations, reformat dates or numbers, or change currency symbols. Keep ₹, Rs., Rs, /-, %, punctuation, capitalisation, units and every digit exactly as printed.
- Keep Hindi, Kannada and every other script in its ORIGINAL script, exactly as printed.
- If one character is unreadable write ? in its place; if a whole word is unreadable write [?]. NEVER guess or invent digits, dates, prices or phone numbers that are not clearly visible, and never add text that is not on the label.
- One entry per physical printed line, in natural reading order (top to bottom; finish one column of a multi-column block before the next). Do NOT merge separate lines into a paragraph. Keep a label and its value in the same entry when they are printed on the same line (for example "MFD: 12/2025   EXP: 11/2026" is one entry).
- Do not output markdown, bullets, numbering, headings, field names or any commentary of your own.
- Ignore pure logos or pictures that contain no text, and ignore background scenery.

FOR EACH LINE ALSO REPORT
- confidence: your honest 0.0 to 1.0 estimate of how legible and certain the transcription is (below 0.5 when you are unsure because the print is faint, blurred, smudged or tiny).
- box_2d: [ymin, xmin, ymax, xmax] as integers normalised to 0-1000 relative to the image, tightly enclosing that ONE line only (never a whole paragraph).
Set curved_or_tilted to true when much of the text sits on a visibly curved, tilted or perspective-distorted surface."""


def _user_prompt(lang_plain: str, region_hint: str = "") -> str:
    base = (f"Transcribe all text on this product label photo. Expected scripts: {lang_plain}; transcribe any other "
            "script you see as well, verbatim and in its original script.")
    if region_hint:
        base += " " + region_hint
    return base


_RESCUE_HINT = ("This image is a STRIP cut from the {where} of the label. Look very carefully for stamped, inkjet, "
                "dot-matrix or embossed batch numbers, MFD / MFG / EXP / Best Before / Use By dates, MRP / price and "
                "net quantity, even if faint, small or partly cropped. Transcribe every line you can read in this strip.")

if BaseModel is not None:
    class _VisionLine(BaseModel):
        text: str = Field(description="Verbatim text of ONE printed line, in its original script.")
        confidence: float = Field(description="Legibility / certainty from 0.0 to 1.0.")
        box_2d: list[int] = Field(description="[ymin, xmin, ymax, xmax] normalised to 0-1000, one line only.")

    class _VisionRead(BaseModel):
        lines: list[_VisionLine]
        curved_or_tilted: bool
else:                                          # pragma: no cover
    _VisionRead = None


# ------------------------------------------------------------------------------
# Calling Gemini (with retries and automatic model fallback)
# ------------------------------------------------------------------------------

def _thinking_config(model: str):
    """Gemini 4 Hydrogen thinks at HIGH by default; OCR does not need it, so use LOW (faster, cheaper)."""
    if types is None or not model.startswith("gemini-4"):
        return None
    try:
        return types.ThinkingConfig(thinking_level="low")
    except Exception:
        return None


def _is_transient(exc: Exception) -> bool:
    code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
    msg = str(exc).lower()
    return code in (408, 429, 500, 502, 503, 504) or any(
        s in msg for s in ("timed out", "timeout", "unavailable", "overloaded", "connection", "resource_exhausted"))


def _generate(client, model: str, jpeg: bytes, prompt: str) -> str:
    def build(with_thinking: bool):
        kwargs = dict(system_instruction=SYSTEM_PROMPT, temperature=0.0, max_output_tokens=MAX_OUTPUT_TOKENS,
                      response_mime_type="application/json")
        if _VisionRead is not None:
            kwargs["response_schema"] = _VisionRead
        thinking = _thinking_config(model) if with_thinking else None
        if thinking is not None:
            kwargs["thinking_config"] = thinking
        return types.GenerateContentConfig(**kwargs)

    contents = [types.Part.from_bytes(data=jpeg, mime_type="image/jpeg"), prompt]
    try:
        resp = client.models.generate_content(model=model, contents=contents, config=build(True))
    except Exception as exc:
        if "thinking" not in str(exc).lower():
            raise
        resp = client.models.generate_content(model=model, contents=contents, config=build(False))
    text = getattr(resp, "text", None)
    if not text or not str(text).strip():
        raise GeminiOCRError("empty response (the model returned no text)")
    return str(text)


def _strip_fences(text: str) -> str:
    t = text.strip()
    t = re.sub(r"^```[a-zA-Z]*\s*", "", t)
    return re.sub(r"\s*```$", "", t).strip()


def _plain_lines(text: str) -> list:
    """Fallback parser: the model answered with unstructured / multiline text instead of JSON."""
    out = []
    for raw in _strip_fences(text).splitlines():
        t = re.sub(r"^\s*(?:[-*\u2022>]+|\d{1,3}[.)])\s+", "", raw)          # bullets / numbering
        t = t.replace("**", "").replace("`", "").strip()
        if t:
            out.append({"text": t, "confidence": DEFAULT_CONFIDENCE, "box": None})
    return out


def _parse_response(text: str) -> dict:
    """Returns {'lines': [{'text','confidence','box'}], 'curved': bool, 'parse_mode': 'json' | 'text'}."""
    cleaned = _strip_fences(text)
    try:
        data = json.loads(cleaned)
    except Exception:
        return {"lines": _plain_lines(text), "curved": False, "parse_mode": "text"}
    curved = False
    if isinstance(data, dict):
        curved = bool(data.get("curved_or_tilted"))
        data = data.get("lines", data.get("text_lines", []))
    lines = []
    for item in data if isinstance(data, list) else []:
        if isinstance(item, str):
            lines.append({"text": item, "confidence": DEFAULT_CONFIDENCE, "box": None})
        elif isinstance(item, dict):
            t = item.get("text")
            if t is None:
                continue
            try:
                conf = float(item.get("confidence", DEFAULT_CONFIDENCE))
            except Exception:
                conf = DEFAULT_CONFIDENCE
            lines.append({"text": str(t), "confidence": max(0.0, min(1.0, conf)),
                          "box": item.get("box_2d") or item.get("box")})
    return {"lines": lines, "curved": curved, "parse_mode": "json"}


def _read_with_fallback(client, models: tuple, jpeg: bytes, prompt: str, accept_empty: bool = False) -> dict:
    """Primary model first, then the fallback. Raises GeminiOCRError only when every model failed."""
    errors, empty = [], None
    for idx, model in enumerate(models):
        for attempt in range(ATTEMPTS_PER_MODEL):
            try:
                t0 = time.time()
                parsed = _parse_response(_generate(client, model, jpeg, prompt))
                result = {**parsed, "model_used": model, "gemini_ms": int((time.time() - t0) * 1000),
                          "errors": list(errors), "models_tried": list(models[:idx + 1])}
                if not any(l["text"].strip() for l in parsed["lines"]) and not accept_empty:
                    errors.append(f"{model}: returned no text")
                    result["errors"] = list(errors)
                    empty = result
                    break                       # try the next model
                return result
            except Exception as exc:
                errors.append(f"{model}: {_redact(str(exc))[:200]}")
                if attempt + 1 < ATTEMPTS_PER_MODEL and _is_transient(exc):
                    time.sleep(1.2)
                    continue
                break
    if empty is not None:                       # every model ran but saw no text: report an empty (not failed) read
        empty["errors"] = list(errors)
        return empty
    raise GeminiOCRError("Gemini could not read this image. " + " | ".join(errors[-4:]))


# ------------------------------------------------------------------------------
# Geometry helpers
# ------------------------------------------------------------------------------

def _box_height(bbox) -> float:
    p = np.asarray(bbox, dtype=np.float32)
    return (float(np.linalg.norm(p[3] - p[0])) + float(np.linalg.norm(p[2] - p[1]))) / 2.0


def _box_rect(bbox):
    p = np.asarray(bbox, dtype=np.float32)
    return float(p[:, 0].min()), float(p[:, 1].min()), float(p[:, 0].max()), float(p[:, 1].max())


def _norm_box_to_quad(box, w: int, h: int, x_off: float = 0.0, y_off: float = 0.0, sx: float = 1.0, sy: float = 1.0):
    """Gemini box_2d [ymin, xmin, ymax, xmax] (0-1000) -> quad [[x,y]*4] (TL, TR, BR, BL) in pixels, or None if invalid."""
    try:
        ymin, xmin, ymax, xmax = [float(v) for v in list(box)[:4]]
    except Exception:
        return None
    if max(ymin, xmin, ymax, xmax) <= 1.0:      # model answered with 0-1 fractions
        ymin, xmin, ymax, xmax = (v * 1000.0 for v in (ymin, xmin, ymax, xmax))
    ymin, ymax = sorted((min(max(ymin, 0.0), 1000.0), min(max(ymax, 0.0), 1000.0)))
    xmin, xmax = sorted((min(max(xmin, 0.0), 1000.0), min(max(xmax, 0.0), 1000.0)))
    if ymax - ymin < 2 or xmax - xmin < 2:
        return None
    x0, x1 = (xmin / 1000.0 * w) * sx + x_off, (xmax / 1000.0 * w) * sx + x_off
    y0, y1 = (ymin / 1000.0 * h) * sy + y_off, (ymax / 1000.0 * h) * sy + y_off
    return [[x0, y0], [x1, y0], [x1, y1], [x0, y1]]


def _has_content(text: str) -> bool:
    return any(ch.isalnum() for ch in text) or "\u20b9" in text


def _alnum_key(text: str) -> str:
    return "".join(ch for ch in text.lower() if ch.isalnum())


def _lines_to_items(parsed_lines: list, w: int, h: int, x_off: float = 0.0, y_off: float = 0.0,
                    sx: float = 1.0, sy: float = 1.0) -> list:
    """[{'text','confidence','box'}] -> [{'text','conf','pts'|None}], splitting embedded newlines, dropping empty and
    consecutive duplicate lines (a known failure mode of vision models)."""
    items = []
    for ln in parsed_lines:
        text = str(ln["text"]).replace("\r", "")
        parts = [p.strip() for p in text.split("\n")] if "\n" in text else [text.strip()]
        parts = [p for p in parts if p and _has_content(p)]
        if not parts:
            continue
        quad = _norm_box_to_quad(ln.get("box"), w, h, x_off, y_off, sx, sy) if ln.get("box") else None
        for i, part in enumerate(parts):
            pts = quad
            if quad is not None and len(parts) > 1:           # share the original box between the split lines
                (x0, y0), (x1, _), (_, y1), _ = quad
                step = (y1 - y0) / len(parts)
                ya, yb = y0 + i * step, y0 + (i + 1) * step
                pts = [[x0, ya], [x1, ya], [x1, yb], [x0, yb]]
            if items and _alnum_key(items[-1]["text"]) == _alnum_key(part):
                continue
            items.append({"text": part, "conf": float(ln.get("confidence", DEFAULT_CONFIDENCE)), "pts": pts})
    return items[:MAX_LINES_PER_SIDE]


# ------------------------------------------------------------------------------
# Image preparation
# ------------------------------------------------------------------------------

def crop_center(image_pil: Image.Image, zoom_percent: int) -> Image.Image:
    """Trims zoom_percent/2 % off every edge. Anything printed near an edge (MRP, name) is lost, so keep it small."""
    if zoom_percent <= 0:
        return image_pil
    zoom_percent = min(zoom_percent, 40)
    w, h = image_pil.size
    trim_x = int(w * (zoom_percent / 200.0))
    trim_y = int(h * (zoom_percent / 200.0))
    return image_pil.crop((trim_x, trim_y, w - trim_x, h - trim_y))


def _fit_longest_side(img: Image.Image, max_side: int) -> Image.Image:
    if max(img.size) <= max_side:
        return img
    scale = max_side / float(max(img.size))
    return img.resize((max(1, int(img.width * scale)), max(1, int(img.height * scale))), Image.LANCZOS)


def _to_jpeg(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="JPEG", quality=JPEG_QUALITY, optimize=True)
    return buf.getvalue()


def prepare_images(image_pil: Image.Image, manual_angle: int, zoom_percent: int, speed_mode: str):
    """Crop + rotate, then a full-resolution working copy and the (smaller) copy that is sent to Gemini."""
    img = crop_center(image_pil.convert("RGB"), zoom_percent)
    if manual_angle:
        img = img.rotate(manual_angle, expand=True, fillcolor=(255, 255, 255), resample=Image.BICUBIC)
    full = _fit_longest_side(img, MAX_SOURCE_SIDE)
    sent = _fit_longest_side(full, SPEED_PRESETS.get(speed_mode, SPEED_PRESETS[DEFAULT_SPEED]))
    return full, sent


# ------------------------------------------------------------------------------
# Date-band rescue (faint / dot-matrix stamps usually sit in the top or bottom strip)
# ------------------------------------------------------------------------------

def _rescue_dates(client, models: tuple, full: Image.Image, sent_size: tuple, items: list, lang_plain: str, budget: int):
    """Re-reads the top / bottom 30% strips of the full-resolution image. Returns (items, info)."""
    info = {"used": False, "added": 0, "errors": [], "model_used": None}
    if budget <= 0 or _DATE_RE.search(" ".join(i["text"] for i in items)):
        return items, info
    fw, fh = full.size
    band = max(int(fh * 0.30), 80)
    strips = [("top", (0, 0, fw, band)), ("bottom", (0, max(0, fh - band), fw, fh))][:budget]
    sx, sy = sent_size[0] / float(fw), sent_size[1] / float(fh)
    known = [_alnum_key(i["text"]) for i in items]
    out = list(items)
    for where, (x0, y0, x1, y1) in strips:
        try:
            crop = full.crop((x0, y0, x1, y1))
            res = _read_with_fallback(client, models, _to_jpeg(crop),
                                      _user_prompt(lang_plain, _RESCUE_HINT.format(where=where)), accept_empty=True)
        except Exception as exc:
            info["errors"].append(_redact(str(exc))[:160])
            continue
        info["used"] = True
        info["model_used"] = res["model_used"]
        for it in _lines_to_items(res["lines"], x1 - x0, y1 - y0, x_off=x0 * sx, y_off=y0 * sy, sx=sx, sy=sy):
            key = _alnum_key(it["text"])
            if not key or any(key == k or (len(key) > 5 and (key in k or k in key)) for k in known):
                continue
            out.append(it)
            known.append(key)
            info["added"] += 1
        if _DATE_RE.search(" ".join(i["text"] for i in out)):
            break
    return out, info


# ------------------------------------------------------------------------------
# Diagnostics: text height (Rule 8) + visual quality
# ------------------------------------------------------------------------------

def _height_verdict(avg_mm: float, min_mm: float):
    if min_mm >= MIN_TEXT_HEIGHT_MM:
        return "PASS", f"All measured text is at least {MIN_TEXT_HEIGHT_MM:.1f} mm (estimated)."
    if avg_mm >= MIN_TEXT_HEIGHT_MM:
        return "WARN", "Some print is below the minimum legible height; the rest is adequate."
    return "FAIL", f"Average text height is below the {MIN_TEXT_HEIGHT_MM:.1f} mm legibility minimum."


def measure_text_height(results: list, image_width_px: int, assumed_label_width_mm: float, image_height_px: int = 0) -> dict:
    """results = [(pts, text, conf)]. Heights come from Gemini's line boxes, so they are an ESTIMATE."""
    max_h = MAX_BOX_HEIGHT_FRACTION * image_height_px if image_height_px else float("inf")
    usable = [r for r in results
              if r[2] >= MIN_CONF_FOR_HEIGHT and sum(ch.isalnum() for ch in r[1]) >= 2 and _box_height(r[0]) <= max_h]
    mm_per_px = float(assumed_label_width_mm) / max(image_width_px, 1)
    base = {"mm_per_px": round(mm_per_px, 5), "min_required_mm": MIN_TEXT_HEIGHT_MM,
            "assumed_label_width_mm": float(assumed_label_width_mm)}
    if not usable:
        return {**base, "count": 0, "avg_px": 0.0, "min_px": 0.0, "max_px": 0.0,
                "avg_mm": 0.0, "min_mm": 0.0, "max_mm": 0.0, "status": "UNKNOWN",
                "message": "Not enough readable text to measure height."}

    px = np.array([_box_height(r[0]) for r in usable], dtype=np.float32)
    mm = px * mm_per_px * BOX_TO_GLYPH_RATIO
    avg_mm, min_mm, max_mm = float(mm.mean()), float(mm.min()), float(mm.max())
    status, msg = _height_verdict(avg_mm, min_mm)
    return {**base, "count": int(len(usable)),
            "avg_px": round(float(px.mean()), 1), "min_px": round(float(px.min()), 1),
            "max_px": round(float(px.max()), 1),
            "avg_mm": round(avg_mm, 2), "min_mm": round(min_mm, 2), "max_mm": round(max_mm, 2),
            "status": status, "message": msg}


def analyze_visual_quality(image_pil: Image.Image, results: list, groups: list = None, model_curved: bool = False) -> dict:
    """Glare / blur / contrast from the pixels (OpenCV). Curved / tilted = Gemini's own report or low legibility."""
    rgb = np.array(image_pil.convert("RGB"))
    w = rgb.shape[1]
    scale = 640.0 / w if w > 640 else 1.0
    small = cv2.resize(rgb, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA) if scale != 1.0 else rgb
    gray = cv2.cvtColor(small, cv2.COLOR_RGB2GRAY)
    hsv = cv2.cvtColor(small, cv2.COLOR_RGB2HSV)

    glare_pct = float(((gray >= 250) & (hsv[:, :, 1] < 40)).mean() * 100.0)
    sharpness = float(cv2.Laplacian(gray, cv2.CV_64F).var())
    contrast = float(gray.std())

    avg_conf = float(np.mean([r[2] for r in results])) if results else 0.0
    aspect = 0.0
    boxed = [r for r in results if r[0] is not None]
    if boxed:
        rects = np.array([_box_rect(r[0]) for r in boxed])
        aspect = float((rects[:, 2].max() - rects[:, 0].min()) / max(rects[:, 3].max() - rects[:, 1].min(), 1.0))

    glare = glare_pct >= GLARE_PIXEL_PCT
    blur = sharpness < BLUR_LAPLACIAN_VAR or contrast < LOW_CONTRAST_STD
    curved = bool(results) and (bool(model_curved) or avg_conf < LOW_AVG_CONFIDENCE)

    issues, tips = [], []
    if glare:
        issues.append(LABEL_GLARE)
        tips.append("Tilt the pack slightly or move away from direct light to remove the bright reflection.")
    if blur:
        issues.append(LABEL_BLUR)
        tips.append("Hold the camera steady, tap to focus, and capture closer to the label.")
    if curved:
        issues.append(LABEL_CURVED)
        tips.append("Photograph the label straight-on; use the Rotation slider and capture curved tubs in two sections.")

    return {
        "label": issues[0] if issues else LABEL_CLEAR,
        "level": "good" if not issues else ("bad" if len(issues) >= 2 else "warn"),
        "issues": issues, "tips": tips,
        "glare_pct": round(glare_pct, 2), "sharpness": round(sharpness, 1), "contrast": round(contrast, 1),
        "avg_confidence": round(avg_conf, 3), "tilt_deg": 0.0,
        "baseline_curvature": 0.0, "aspect_ratio": round(aspect, 2),
    }


# ------------------------------------------------------------------------------
# Main routine (ONE image = one side of the product)
# ------------------------------------------------------------------------------

def _annotate(sent: Image.Image, boxed: list, text_height: dict) -> np.ndarray:
    annotated = cv2.cvtColor(np.array(sent.convert("RGB")), cv2.COLOR_RGB2BGR)
    min_px = MIN_TEXT_HEIGHT_MM / max(text_height["mm_per_px"] * BOX_TO_GLYPH_RATIO, 1e-9)
    for pts, _t, _c in boxed:
        poly = np.asarray(pts, dtype=np.int32).reshape((-1, 1, 2))
        cv2.polylines(annotated, [poly], True, (0, 140, 255) if _box_height(pts) < min_px else (0, 200, 60), 2)
    return cv2.cvtColor(annotated, cv2.COLOR_BGR2RGB)


def _save_annotated(annotated_rgb: np.ndarray, key: str) -> str:
    try:
        folder = os.path.join(tempfile.gettempdir(), "lm_ocr_annotated")
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, f"{key}.jpg")
        cv2.imwrite(path, cv2.cvtColor(annotated_rgb, cv2.COLOR_RGB2BGR), [cv2.IMWRITE_JPEG_QUALITY, 85])
        return path
    except Exception:
        return ""


def _scan_pil(image_pil: Image.Image, manual_angle: int, zoom_percent: int, languages: tuple, speed_mode: str,
              assumed_label_width_mm: float, models: tuple, cache_key: str = "") -> dict:
    t_start = time.time()
    lang_plain = _plain_from_codes(languages)
    full, sent = prepare_images(image_pil, int(manual_angle), int(zoom_percent), speed_mode)
    client = _get_client()

    main = _read_with_fallback(client, models, _to_jpeg(sent), _user_prompt(lang_plain))
    sw, sh = sent.size
    items = _lines_to_items(main["lines"], sw, sh)

    # models for the rescue: the one that just worked first, then the rest
    rescue_models = tuple(dict.fromkeys((main["model_used"],) + tuple(models)))
    items, rescue = _rescue_dates(client, rescue_models, full, (sw, sh), items, lang_plain,
                                  RESCUE_BUDGET.get(speed_mode, 1))

    lines = [i["text"] for i in items]
    full_text = "\n".join(lines)
    results = [(i["pts"], i["text"], i["conf"]) for i in items]                 # (pts | None, text, confidence)
    boxed = [r for r in results if r[0] is not None]

    text_height = measure_text_height(boxed, sw, assumed_label_width_mm, sh)
    quality = analyze_visual_quality(sent, results, None, main["curved"])
    annotated = _annotate(sent, boxed, text_height)
    avg_conf = quality["avg_confidence"]
    processing_ms = int((time.time() - t_start) * 1000)
    annotated_path = _save_annotated(annotated, cache_key or hashlib.md5(full_text.encode("utf-8")).hexdigest())

    script_boxes = {code: sum(1 for ln in lines if spec["script"].search(ln)) for code, spec in SCRIPT_PACKS.items()}
    script_boxes = {c: n for c, n in script_boxes.items() if n}
    all_errors = list(main["errors"]) + list(rescue["errors"])
    models_used = list(dict.fromkeys([main["model_used"]] + ([rescue["model_used"]] if rescue["model_used"] else [])))

    diagnostics = {
        "text_height": text_height, "quality": quality, "line_count": len(lines),
        "pipeline": {"engine": "gemini", "raw_boxes": len(items), "merged_lines": len(lines),
                     "target_width": int(sw), "recovered_regions": 0, "recovered_boxes": 0,
                     "script_boxes": script_boxes,
                     "date_band_rescue_used": rescue["used"], "date_band_rescue_added": rescue["added"],
                     "ocr_mode": speed_mode, "still_missing_cues": [], "auto_rotated_deg": 0},
        "gemini": {"model_used": main["model_used"], "models_used": models_used, "primary": models[0],
                   "fallback_used": main["model_used"] != models[0], "models_tried": main["models_tried"],
                   "parse_mode": main["parse_mode"], "gemini_ms": main["gemini_ms"], "errors": all_errors[:6]},
    }
    return {
        "lines": lines, "annotated": annotated, "diagnostics": diagnostics,
        "elapsed": round(processing_ms / 1000.0, 2),
        # additive per-side fields
        "full_text": full_text,
        "boxes": [{"text": t, "confidence": round(float(c), 3), "bbox": [[round(x, 1), round(y, 1)] for x, y in p]}
                  for p, t, c in boxed],
        "box_count": len(boxed), "avg_confidence": avg_conf, "applied_rotation": int(manual_angle),
        "annotated_image_path": annotated_path, "processing_ms": processing_ms, "model_used": main["model_used"],
    }


def extract_text_and_annotate(image_pil: Image.Image, manual_angle: int = 0, zoom_percent: int = 0,
                              ready_packs: tuple = (), speed_mode: str = DEFAULT_SPEED,
                              assumed_label_width_mm: float = DEFAULT_LABEL_WIDTH_MM, model_order=None):
    """Legacy entry point: returns (lines, annotated_rgb, diagnostics)."""
    out = _scan_pil(image_pil, manual_angle, zoom_percent, tuple(ready_packs), speed_mode,
                    assumed_label_width_mm, resolve_models(model_order))
    return out["lines"], out["annotated"], out["diagnostics"]


@st.cache_data(show_spinner=False, max_entries=48)
def _cached_side_scan(image_bytes: bytes, manual_angle: int, zoom_percent: int, languages: tuple, speed_mode: str,
                      assumed_label_width_mm: float, models: tuple) -> dict:
    pil_img = ImageOps.exif_transpose(Image.open(io.BytesIO(image_bytes)))
    key = hashlib.md5(image_bytes + repr((manual_angle, zoom_percent, speed_mode, models)).encode()).hexdigest()
    return _scan_pil(pil_img, manual_angle, zoom_percent, languages, speed_mode, assumed_label_width_mm, models, key)


def _scan_side_full(image_bytes: bytes, manual_angle: int, zoom_percent: int, languages: tuple, speed_mode: str,
                    assumed_label_width_mm: float, model_order=None) -> dict:
    requested = tuple(c for c in languages if c in SCRIPT_PACKS)
    out = dict(_cached_side_scan(image_bytes, int(manual_angle), int(zoom_percent), requested, speed_mode,
                                 float(assumed_label_width_mm), resolve_models(model_order)))
    diagnostics = dict(out["diagnostics"])
    diagnostics["languages"] = {                # Gemini reads every script, so nothing is ever "unavailable"
        "requested": list(requested), "ready": list(requested), "unavailable": {},
        "labels": {c: SCRIPT_PACKS[c]["label"] for c in requested},
    }
    out["diagnostics"] = diagnostics
    return out


def scan_side(
    image_bytes: bytes,
    manual_angle: int = 0,
    zoom_percent: int = 0,
    languages: tuple = (),
    speed_mode: str = DEFAULT_SPEED,
    assumed_label_width_mm: float = DEFAULT_LABEL_WIDTH_MM,
    model_order=None,
):
    """OCR one photo with Gemini (cached). Returns (lines, annotated_rgb, diagnostics, elapsed_seconds)."""
    out = _scan_side_full(image_bytes, manual_angle, zoom_percent, languages, speed_mode, assumed_label_width_mm, model_order)
    return out["lines"], out["annotated"], out["diagnostics"], out["elapsed"]


# ------------------------------------------------------------------------------
# Multi-side scanning: one product, several photos
# ------------------------------------------------------------------------------

def encode_preview(annotated_rgb: np.ndarray, quality: int = 85) -> bytes:
    """JPEG bytes of an annotated image (small enough to keep in session state)."""
    ok, buf = cv2.imencode(".jpg", cv2.cvtColor(annotated_rgb, cv2.COLOR_RGB2BGR), [cv2.IMWRITE_JPEG_QUALITY, quality])
    return buf.tobytes() if ok else b""


def _per_item(value, index, default):
    if isinstance(value, (list, tuple)):
        return value[index] if index < len(value) else default
    return value


def merge_side_diagnostics(diags: list) -> dict:
    """Combines per-side diagnostics into one product-level diagnostics dict."""
    diags = [d for d in diags if d]
    if not diags:
        return {}
    gem_models = list(dict.fromkeys(m for d in diags for m in (d.get("gemini") or {}).get("models_used", [])))
    gemini = {
        "model_used": " + ".join(gem_models), "models_used": gem_models,
        "fallback_used": any((d.get("gemini") or {}).get("fallback_used") for d in diags),
        "per_side": [{"side": i + 1, "model_used": (d.get("gemini") or {}).get("model_used", ""),
                      "fallback_used": bool((d.get("gemini") or {}).get("fallback_used"))} for i, d in enumerate(diags)],
        "errors": [e for d in diags for e in (d.get("gemini") or {}).get("errors", [])][:8],
    }
    if len(diags) == 1:
        merged = dict(diags[0])
        merged["quality"] = dict(merged["quality"])
        merged["quality"]["per_side"] = [{"side": 1, "label": merged["quality"]["label"],
                                          "level": merged["quality"]["level"], "issues": merged["quality"]["issues"]}]
        merged["sides"] = 1
        merged["gemini"] = gemini
        return merged

    # ---- text height (weighted by the number of measured lines) --------------------------------
    measured = [d["text_height"] for d in diags if d["text_height"]["count"]]
    if measured:
        n = sum(t["count"] for t in measured)
        wavg = lambda key: sum(t[key] * t["count"] for t in measured) / n
        avg_mm, min_mm = wavg("avg_mm"), min(t["min_mm"] for t in measured)
        status, msg = _height_verdict(avg_mm, min_mm)
        text_height = {
            "mm_per_px": round(float(np.mean([t["mm_per_px"] for t in measured])), 5),
            "min_required_mm": MIN_TEXT_HEIGHT_MM,
            "assumed_label_width_mm": measured[0]["assumed_label_width_mm"], "count": int(n),
            "avg_px": round(wavg("avg_px"), 1), "min_px": round(min(t["min_px"] for t in measured), 1),
            "max_px": round(max(t["max_px"] for t in measured), 1),
            "avg_mm": round(avg_mm, 2), "min_mm": round(min_mm, 2),
            "max_mm": round(max(t["max_mm"] for t in measured), 2),
            "status": status, "message": msg + f" (across {len(diags)} sides)",
        }
    else:
        text_height = dict(diags[0]["text_height"])

    # ---- visual quality: the worst side drives the verdict -----------------------------------------
    qs = [d["quality"] for d in diags]
    issues = list(dict.fromkeys(i for q in qs for i in q["issues"]))
    tips = list(dict.fromkeys(t for q in qs for t in q["tips"]))
    rank = {"good": 0, "warn": 1, "bad": 2}
    level = max((q["level"] for q in qs), key=lambda lv: rank.get(lv, 0))
    if len(issues) >= 2:
        level = "bad"
    quality = {
        "label": issues[0] if issues else LABEL_CLEAR, "level": level, "issues": issues, "tips": tips,
        "glare_pct": round(max(q["glare_pct"] for q in qs), 2),
        "sharpness": round(min(q["sharpness"] for q in qs), 1),
        "contrast": round(min(q["contrast"] for q in qs), 1),
        "avg_confidence": round(float(np.mean([q["avg_confidence"] for q in qs])), 3),
        "tilt_deg": round(max(q["tilt_deg"] for q in qs), 1),
        "baseline_curvature": round(max(q["baseline_curvature"] for q in qs), 2),
        "aspect_ratio": qs[0]["aspect_ratio"],
        "per_side": [{"side": i + 1, "label": q["label"], "level": q["level"], "issues": q["issues"]}
                     for i, q in enumerate(qs)],
    }

    script_boxes = {}
    for d in diags:
        for code, n in (d["pipeline"].get("script_boxes") or {}).items():
            script_boxes[code] = script_boxes.get(code, 0) + n
    languages = {"requested": [], "ready": [], "unavailable": {}, "labels": {}}
    for d in diags:
        lang = d.get("languages") or {}
        for key in ("requested", "ready"):
            languages[key] = list(dict.fromkeys(languages[key] + list(lang.get(key, []))))
        languages["unavailable"].update(lang.get("unavailable", {}))
        languages["labels"].update(lang.get("labels", {}))

    return {
        "text_height": text_height, "quality": quality,
        "line_count": sum(d["line_count"] for d in diags),
        "pipeline": {"engine": "gemini",
                     "raw_boxes": sum(d["pipeline"]["raw_boxes"] for d in diags),
                     "merged_lines": sum(d["pipeline"]["merged_lines"] for d in diags),
                     "target_width": diags[0]["pipeline"]["target_width"],
                     "recovered_regions": 0, "recovered_boxes": 0, "script_boxes": script_boxes},
        "languages": languages, "sides": len(diags), "gemini": gemini,
    }


def scan_product_sides(
    images: list,
    manual_angles=0,
    zoom_percents=0,
    languages: tuple = (),
    speed_mode: str = DEFAULT_SPEED,
    assumed_label_width_mm: float = DEFAULT_LABEL_WIDTH_MM,
    on_progress=None,
    model_order=None,
) -> dict:
    """
    Runs Gemini OCR on every photo of ONE product and merges the results.
    images = list of image bytes (Side 1, Side 2, ...); manual_angles / zoom_percents = a value or one per side.
    model_order = None | key of MODEL_ORDERS | (primary, fallback).
    Returns {sides:[{index, lines, preview(jpeg bytes), diagnostics, elapsed, full_text, boxes, box_count,
                     avg_confidence, applied_rotation, annotated_image_path, processing_ms, model_used}],
             side_lines, lines, diagnostics (merged), elapsed, cached, model_used, models_used, fallback_used}.
    Raises GeminiOCRError when no model could read a photo (missing key, quota, network ...).
    """
    t0 = time.time()
    sides = []
    for i, data in enumerate(images[:MAX_SIDES]):
        if on_progress:
            on_progress(i + 1, min(len(images), MAX_SIDES))
        out = _scan_side_full(data, _per_item(manual_angles, i, 0), _per_item(zoom_percents, i, 0),
                              tuple(languages), speed_mode, assumed_label_width_mm, model_order)
        sides.append({
            "index": i + 1, "lines": out["lines"], "preview": encode_preview(out["annotated"]),
            "diagnostics": out["diagnostics"], "elapsed": out["elapsed"],
            "full_text": out["full_text"], "boxes": out["boxes"], "box_count": out["box_count"],
            "avg_confidence": out["avg_confidence"], "applied_rotation": out["applied_rotation"],
            "annotated_image_path": out["annotated_image_path"], "processing_ms": out["processing_ms"],
            "model_used": out["model_used"],
        })
    wall = round(time.time() - t0, 2)
    spent = round(sum(s["elapsed"] for s in sides), 2)
    merged = merge_side_diagnostics([s["diagnostics"] for s in sides])
    gem = merged.get("gemini") or {}
    return {
        "sides": sides,
        "side_lines": [s["lines"] for s in sides],
        "lines": [ln for s in sides for ln in s["lines"]],
        "diagnostics": merged,
        "elapsed": wall, "cached": bool(sides) and wall < 0.35 * max(len(sides), 1) and spent > wall,
        "model_used": gem.get("model_used", ""), "models_used": gem.get("models_used", []),
        "fallback_used": bool(gem.get("fallback_used")),
    }
