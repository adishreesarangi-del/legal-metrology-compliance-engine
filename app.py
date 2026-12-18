"""
app.py - Automated Legal Metrology Compliance & Surveillance System
Legal Metrology (Packaged Commodities) Rules, 2011  |  run with:  streamlit run app.py

Workflow:  1. Upload / scan product sides  ->  2. Gemini Vision OCR & Rule 6 audit  ->  3. Report, allergens & PDF
"""

import base64
import os
import json
import time
import html
import hashlib
import datetime
import difflib
import re

import pandas as pd
import streamlit as st

from ocr_processor import (
    scan_product_sides, SPEED_PRESETS, DEFAULT_SPEED, DEFAULT_LABEL_WIDTH_MM, MIN_TEXT_HEIGHT_MM,
    LANG_MODES, DEFAULT_LANG_MODE, languages_for_mode, plain_mode_name, MAX_SIDES,
    MODEL_ORDERS, DEFAULT_MODEL_ORDER, GeminiOCRError, gemini_status, SESSION_KEY_FIELD,
)
import ui_theme as ui          # UI / UX + motion layer (presentation only)
from compliance_engine import (
    RULES,
    ALLERGEN_NAMES,
    HISTORY_SORTS,
    get_evidence_bytes,
    get_thumbnail_bytes,
    violation_for,
    init_db,
    check_compliance,
    log_inspection,
    get_all_inspections,
    get_inspection,
    update_inspection_review,
    delete_inspection,
    parse_inspection_checks,
    parse_inspection_ingredients,
    parse_inspection_safety,
    parse_inspection_fssai,
    needs_manual_review,
    save_manual_verification,
    search_scan_history,
    pdf_safe_text,
    submit_complaint,
    get_all_complaints,
    get_complaint_by_id,
    update_complaint_status,
    submit_feedback,
    get_all_feedback,
)

try:
    from fpdf import FPDF
    from fpdf.fonts import FontFace
    HAS_PDF = True
except Exception:          # fpdf2 not installed: app still runs, report falls back to .txt
    HAS_PDF = False

st.set_page_config(
    page_title="Legal Metrology Compliance & Surveillance Portal",
    layout="wide",
    initial_sidebar_state="expanded",
)

init_db()

ROLE_CONSUMER = "Consumer"
ROLE_INSPECTOR = "Inspector"
INSPECTOR_IDS = ("inspector", "admin", "lmo-ka-101")
INSPECTOR_PASSWORD = "lmo2026"

PAGE_HISTORY = "Scan history"

for key, default in {
    "portal_role": None,
    "inspector_authenticated": False,
    "inspector_name": "",
    "last_scan_report": None,
    "last_scan_image": None,
    "active_scan": None,
    "camera_queue": [],
    "cam_counter": 0,
    "session_scan_codes": [],
    "history_selected": "",
    "history_limit": 12,
    "flash": None,
    "dark_mode": False,
}.items():
    if key not in st.session_state:
        st.session_state[key] = default


# ==============================================================================
# STYLING & SMALL UI HELPERS
# ==============================================================================

def _h(s: str) -> str:
    """Collapses an HTML snippet to one line so Streamlit's markdown never treats it as a code block."""
    return "".join(line.strip() for line in s.strip().splitlines())


def md(s: str):
    st.markdown(_h(s), unsafe_allow_html=True)


def esc(value) -> str:
    """HTML-escapes text for the card layouts ('$' is escaped so Streamlit never renders it as LaTeX)."""
    return html.escape(str(value)).replace("$", "&#36;")


_WORD_RE = re.compile(r"[\w\u0900-\u097f\u0c80-\u0cff]+", re.UNICODE)


def _search_terms(query: str) -> list:
    return [t for t in _WORD_RE.findall((query or "").lower()) if len(t) >= 2]


def _term_matches(word: str, term: str) -> bool:
    w, t = word.lower(), term.lower()
    if w == t:
        return True
    if len(t) >= 3 and t in w:
        return True
    if len(w) >= 3 and w in t:
        return True
    if len(t) >= 4 and w.startswith(t):        # palm -> palmolein / palmolien
        return True
    return difflib.SequenceMatcher(None, w, t).ratio() >= 0.62


def _highlight_spans(text: str, query: str) -> list:
    """Find exact and close-match spans so searches such as 'palm oil' also catch 'palm-oil' / 'palmolien'."""
    raw = str(text or "")
    terms = _search_terms(query)
    if not raw or not terms:
        return []
    spans = []
    phrase = re.compile(r"\b" + r"[\s\-]*".join(re.escape(t) for t in terms) + r"\b", re.IGNORECASE | re.UNICODE)
    spans.extend(m.span() for m in phrase.finditer(raw))
    if not spans:                       # fuzzy fallback, one word at a time
        for m in _WORD_RE.finditer(raw):
            word = m.group(0)
            if any(_term_matches(word, t) for t in terms):
                spans.append(m.span())
    if not spans:
        return []
    spans.sort()
    merged = [list(spans[0])]
    for start, end in spans[1:]:
        if start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return [(start, end) for start, end in merged]


def highlight_html(text, query: str) -> str:
    """HTML-escape text and wrap ingredient matches in a yellow <mark>."""
    raw = str(text or "")
    spans = _highlight_spans(raw, query)
    if not spans:
        return esc(raw)
    parts, last = [], 0
    for start, end in spans:
        parts.append(esc(raw[last:start]))
        parts.append(f'<mark class="lm-hit">{esc(raw[start:end])}</mark>')
        last = end
    parts.append(esc(raw[last:]))
    return "".join(parts)


def ingredient_text_matches(text, query: str) -> bool:
    return bool(_highlight_spans(str(text or ""), query))


def ingredient_snippet(text, query: str, width: int = 110) -> str:
    raw = str(text or "")
    spans = _highlight_spans(raw, query)
    if not spans:
        return ""
    start, end = spans[0]
    lo = max(0, start - max(0, (width - (end - start)) // 2))
    hi = min(len(raw), lo + width)
    return ("…" if lo else "") + raw[lo:hi] + ("…" if hi < len(raw) else "")


CSS = """
<style>
@import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&display=swap');
html,body,[class*="css"],.stApp{font-family:Inter,system-ui,-apple-system,"Segoe UI",Roboto,"Noto Sans","Noto Sans Kannada","Noto Sans Devanagari",sans-serif;}
.block-container{padding-top:1.4rem;padding-bottom:3rem;max-width:1280px;}
footer{visibility:hidden;}
#MainMenu{visibility:hidden;}
h1,h2,h3,h4,h5{letter-spacing:-.01em;}

/* ---------- hero ---------- */
.lm-hero{position:relative;overflow:hidden;background:var(--hero-grad,linear-gradient(135deg,#18181B 0%,#27272A 55%,#047857 100%));color:#fff;padding:1.45rem 1.7rem;border-radius:22px;margin-bottom:1.1rem;box-shadow:0 14px 34px var(--hero-shadow,rgba(24,24,27,.28));}
.lm-hero:before{content:"";position:absolute;right:-60px;top:-70px;width:240px;height:240px;border-radius:50%;background:radial-gradient(circle,rgba(255,255,255,.28),rgba(255,255,255,0) 70%);}
.lm-hero h1{color:#fff;font-size:1.65rem;margin:0;padding:0;line-height:1.25;font-weight:800;}
.lm-hero p{color:rgba(255,255,255,.9);margin:.4rem 0 0 0;font-size:.97rem;max-width:62rem;}

/* ---------- glass / elevated cards ---------- */
.lm-card{border:1px solid rgba(128,128,128,.22);border-radius:18px;padding:1rem 1.15rem;background:rgba(128,128,128,.06);-webkit-backdrop-filter:blur(10px);backdrop-filter:blur(10px);box-shadow:0 1px 2px rgba(0,0,0,.04),0 8px 24px rgba(0,0,0,.05);margin-bottom:.8rem;transition:box-shadow .25s ease,transform .25s ease;}
.lm-card:hover{box-shadow:0 12px 30px rgba(0,0,0,.12);transform:translateY(-2px);}
.lm-metric-label{font-size:.74rem;text-transform:uppercase;letter-spacing:.08em;opacity:.7;font-weight:700;}
.lm-metric-value{font-size:1.5rem;font-weight:800;line-height:1.25;margin:.15rem 0;word-break:break-word;}
.lm-metric-sub{font-size:.8rem;opacity:.78;}
.lm-tone-good{border-left:6px solid #16a34a;}
.lm-tone-bad{border-left:6px solid #DC2626;}
.lm-tone-warn{border-left:6px solid #D97706;}
.lm-tone-info{border-left:6px solid var(--brand-accent,#047857);}
.lm-tone-neutral{border-left:6px solid #94a3b8;}

/* ---------- pill badges ---------- */
.lm-badge{display:inline-block;padding:.18rem .75rem;border-radius:999px;font-size:.76rem;font-weight:700;white-space:nowrap;letter-spacing:.01em;}
.lm-good{background:#dcfce7;color:#166534;}
.lm-warn{background:#fef3c7;color:#92400e;}
.lm-bad{background:#fee2e2;color:#991b1b;}
.lm-info{background:var(--brand-accent-light,#D1FAE5);color:var(--accent-text,#065F46);}
.lm-neutral{background:#e5e7eb;color:#374151;}
.lm-chip{display:inline-block;margin:.15rem .3rem .15rem 0;}
.lm-allergen{display:inline-flex;align-items:center;gap:.35rem;margin:.2rem .35rem .2rem 0;padding:.32rem .8rem;border-radius:999px;font-weight:700;font-size:.86rem;background:#fff1f2;color:#9f1239;border:1px solid #fecdd3;box-shadow:0 2px 6px rgba(244,63,94,.12);}
.lm-allergen.cos{background:#faf5ff;color:#6b21a8;border-color:#e9d5ff;box-shadow:0 2px 6px rgba(147,51,234,.10);}
.lm-allergen.trace{background:#fffbeb;color:#92400e;border-color:#fde68a;box-shadow:none;}
.lm-allergen.safe{background:#f0fdf4;color:#166534;border-color:#bbf7d0;box-shadow:0 2px 6px rgba(22,163,74,.12);}
.lm-allergen.none{background:#f1f5f9;color:#334155;border-color:#e2e8f0;box-shadow:none;}

/* ---------- step-by-step workflow ---------- */
.lm-steps{display:flex;gap:.6rem;margin:.2rem 0 1rem 0;flex-wrap:wrap;}
.lm-step{flex:1 1 200px;display:flex;align-items:center;gap:.7rem;padding:.7rem .95rem;border-radius:16px;border:1px solid rgba(128,128,128,.22);background:rgba(128,128,128,.05);transition:all .3s ease;}
.lm-step .n{flex:0 0 auto;width:2rem;height:2rem;border-radius:50%;display:grid;place-items:center;font-weight:800;background:rgba(128,128,128,.22);}
.lm-step .t{font-weight:700;font-size:.9rem;line-height:1.2;}
.lm-step .s{font-size:.74rem;opacity:.7;}
.lm-step.active{border-color:var(--brand-accent,#047857);background:linear-gradient(135deg,rgba(var(--accent-rgb,4,120,87),.14),rgba(var(--accent-rgb,4,120,87),.10));box-shadow:0 6px 18px rgba(var(--accent-rgb,4,120,87),.18);}
.lm-step.active .n{background:linear-gradient(135deg,var(--brand-accent,#047857),var(--brand-accent-hover,#065F46));color:#fff;}
.lm-step.done .n{background:#16a34a;color:#fff;}
.lm-step.done{border-color:rgba(22,163,74,.45);}
.lm-sec{display:flex;align-items:center;gap:.6rem;font-weight:800;font-size:1.08rem;margin:1.1rem 0 .5rem 0;}
.lm-sec .n{width:1.75rem;height:1.75rem;border-radius:50%;display:grid;place-items:center;font-size:.85rem;color:#fff;background:linear-gradient(135deg,var(--brand-accent,#047857),var(--brand-accent-hover,#065F46));}

/* ---------- animated score ring ---------- */
@property --lm-p{syntax:'<number>';inherits:false;initial-value:0;}
.lm-ringwrap{position:relative;width:128px;height:128px;margin:.2rem auto .4rem auto;}
.lm-ring{--lm-p:var(--t);position:absolute;inset:0;border-radius:50%;background:conic-gradient(var(--c) calc(var(--lm-p)*1%),rgba(128,128,128,.22) 0);-webkit-mask:radial-gradient(farthest-side,transparent calc(100% - 13px),#000 calc(100% - 12px));mask:radial-gradient(farthest-side,transparent calc(100% - 13px),#000 calc(100% - 12px));animation:lmRing 1.3s cubic-bezier(.2,.8,.2,1);}
@keyframes lmRing{from{--lm-p:0;}to{--lm-p:var(--t);}}
.lm-ringlabel{position:absolute;inset:0;display:grid;place-content:center;text-align:center;}
.lm-ringlabel .v{font-size:1.65rem;font-weight:800;line-height:1;}
.lm-ringlabel .l{font-size:.68rem;opacity:.7;text-transform:uppercase;letter-spacing:.08em;margin-top:.2rem;}

/* ---------- expiry banner ---------- */
.lm-banner{border-radius:20px;padding:1.15rem 1.5rem;margin:.4rem 0 1.1rem 0;display:flex;gap:1rem;align-items:center;color:#fff;box-shadow:0 10px 26px rgba(0,0,0,.18);}
.lm-banner .ico{font-size:2.4rem;line-height:1;}
.lm-banner .ttl{font-size:1.4rem;font-weight:800;letter-spacing:.01em;line-height:1.2;}
.lm-banner .sub{font-size:.95rem;opacity:.95;margin-top:.15rem;}
.lm-banner.safe{background:linear-gradient(135deg,#15803d,#22c55e);}
.lm-banner.expired{background:linear-gradient(135deg,#991b1b,#ef4444);animation:lmPulse 2s ease-in-out infinite;}
.lm-banner.unknown{background:linear-gradient(135deg,#b45309,#D97706);}
@keyframes lmPulse{0%,100%{box-shadow:0 8px 22px rgba(239,68,68,.30);}50%{box-shadow:0 8px 32px rgba(239,68,68,.65);}}

/* ---------- progress bars, rules, tables ---------- */
.lm-progress{height:10px;border-radius:999px;background:rgba(128,128,128,.25);overflow:hidden;margin-top:.5rem;}
.lm-progress>div{height:100%;border-radius:999px;animation:lmGrow 1s cubic-bezier(.2,.8,.2,1);}
@keyframes lmGrow{from{width:0;}}
.lm-rule{display:flex;align-items:center;gap:.8rem;padding:.7rem .9rem;border-radius:14px;margin-bottom:.5rem;border:1px solid rgba(128,128,128,.22);background:rgba(128,128,128,.05);}
.lm-rule.ok{border-left:5px solid #16a34a;}
.lm-rule.fail{border-left:5px solid #DC2626;background:rgba(220,38,38,.06);}
.lm-rule.review{border-left:5px solid #D97706;background:rgba(217,119,6,.07);}
.lm-rule .ic{font-size:1.25rem;}
.lm-rule .nm{font-weight:700;}
.lm-rule .rf{font-size:.78rem;opacity:.7;}
.lm-rule .main{flex:1.25;min-width:0;}
.lm-rule .val{flex:1.6;font-family:ui-monospace,Menlo,Consolas,"Noto Sans Kannada","Noto Sans Devanagari",monospace;font-size:.88rem;word-break:break-word;}
.lm-rule .side{flex:.8;min-width:5.5rem;}
.lm-kv{width:100%;border-collapse:collapse;}
.lm-kv td{padding:.5rem .6rem;border-bottom:1px solid rgba(128,128,128,.2);vertical-align:top;}
.lm-kv td:first-child{font-weight:700;width:38%;opacity:.85;}
.lm-viol{border-left:5px solid #DC2626;background:rgba(220,38,38,.07);border-radius:12px;padding:.65rem .9rem;margin-bottom:.5rem;}
.lm-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:.8rem;}
.lm-ingtext{font-size:.9rem;line-height:1.55;padding:.7rem .9rem;border-radius:12px;background:rgba(128,128,128,.08);border:1px dashed rgba(128,128,128,.35);word-break:break-word;}
.lm-hit{background:#fde047;color:#422006;border-radius:4px;padding:0 .16rem;font-weight:700;}
.lm-hmatch{font-size:.75rem;line-height:1.4;padding:.4rem .55rem;border-radius:10px;background:rgba(253,224,71,.16);border:1px solid rgba(253,224,71,.55);margin-top:.45rem;word-break:break-word;}
.lm-sidehead{display:flex;align-items:center;gap:.5rem;flex-wrap:wrap;margin-bottom:.3rem;}

/* ---------- scan history cards ---------- */
.lm-hcard{border:1px solid rgba(128,128,128,.22);border-radius:18px;overflow:hidden;background:rgba(128,128,128,.05);box-shadow:0 1px 2px rgba(0,0,0,.04),0 8px 22px rgba(0,0,0,.06);transition:transform .25s ease,box-shadow .25s ease;margin-bottom:.4rem;}
.lm-hcard:hover{transform:translateY(-3px);box-shadow:0 16px 34px rgba(0,0,0,.14);}
.lm-hcard .img{width:100%;aspect-ratio:16/10;object-fit:cover;display:block;background:linear-gradient(135deg,#e2e8f0,#cbd5e1);}
.lm-hcard .ph{width:100%;aspect-ratio:16/10;display:grid;place-items:center;font-size:2.2rem;background:linear-gradient(135deg,rgba(148,163,184,.25),rgba(148,163,184,.1));}
.lm-hcard .body{padding:.8rem .95rem .9rem .95rem;}
.lm-hcard .ttl{font-weight:800;font-size:1.02rem;line-height:1.25;margin-bottom:.15rem;word-break:break-word;}
.lm-hcard .meta{font-size:.76rem;opacity:.7;margin-bottom:.45rem;}

/* ---------- tabs, buttons, sidebar, inputs ---------- */
.stTabs [data-baseweb="tab-list"]{gap:.35rem;flex-wrap:wrap;}
.stTabs [data-baseweb="tab"]{border-radius:12px 12px 0 0;padding:.5rem 1rem;transition:background .2s ease;}
.stTabs [data-baseweb="tab"]:hover{background:rgba(var(--accent-rgb,4,120,87),.10);}
.stTabs [data-baseweb="tab-panel"]{animation:lmFade .35s ease;}
@keyframes lmFade{from{opacity:0;transform:translateY(6px);}to{opacity:1;transform:none;}}
.stButton>button,.stDownloadButton>button,.stFormSubmitButton>button{border-radius:12px;font-weight:700;transition:transform .15s ease,box-shadow .15s ease;}
.stButton>button:hover,.stDownloadButton>button:hover,.stFormSubmitButton>button:hover{transform:translateY(-1px);box-shadow:0 6px 16px rgba(0,0,0,.18);}
.stButton>button[kind="primary"],.stFormSubmitButton>button[kind="primary"]{background:linear-gradient(135deg,var(--brand-accent,#047857),var(--brand-accent-hover,#065F46));border:0;color:#fff;}
[data-testid="stFileUploaderDropzone"]{border-radius:18px;border:2px dashed rgba(var(--accent-rgb,4,120,87),.45);background:rgba(var(--accent-rgb,4,120,87),.05);transition:background .2s ease,border-color .2s ease;}
[data-testid="stFileUploaderDropzone"]:hover{background:rgba(var(--accent-rgb,4,120,87),.10);border-color:var(--brand-accent,#047857);}
[data-testid="stSidebar"] .stRadio label{border-radius:10px;padding:.15rem .3rem;}
[data-testid="stImage"] img{border-radius:14px;}

@media (max-width:640px){
.lm-hero h1{font-size:1.28rem;}
.lm-banner{flex-direction:column;text-align:center;}
.lm-banner .ttl{font-size:1.15rem;}
.lm-rule{flex-wrap:wrap;}
.lm-metric-value{font-size:1.25rem;}
.lm-step{flex:1 1 100%;}
.block-container{padding-left:.8rem;padding-right:.8rem;}
}
</style>
"""
md(CSS)
ui.inject_theme(bool(st.session_state.get("dark_mode", False)))


def hero(title: str, subtitle: str):
    md(f'<div class="lm-hero"><h1>{esc(title)}</h1><p>{esc(subtitle)}</p></div>')


def badge(text: str, tone: str = "neutral") -> str:
    return f'<span class="lm-badge lm-{tone}">{esc(str(text))}</span>'


def progress_html(pct: float) -> str:
    pct = max(0.0, min(100.0, float(pct)))
    color = "#16a34a" if pct >= 85 else ("#D97706" if pct >= 50 else "#DC2626")
    return f'<div class="lm-progress"><div style="width:{pct}%;background:{color}"></div></div>'


def metric_card(label: str, value: str, sub: str = "", tone: str = "neutral", pct=None) -> str:
    bar = progress_html(pct) if pct is not None else ""
    return _h(f'''
        <div class="lm-card lm-tone-{tone}">
        <div class="lm-metric-label">{esc(label)}</div>
        <div class="lm-metric-value">{esc(str(value))}</div>
        <div class="lm-metric-sub">{esc(sub)}</div>{bar}</div>''')


def status_tone(status: str) -> str:
    return {"Compliant": "good", "COMPLIANT": "good", "PASS": "good",
            "Non-Compliant": "bad", "NON_COMPLIANT": "bad", "FAIL": "bad",
            "Needs Review": "warn", "NEEDS_REVIEW": "warn", "INSUFFICIENT_EVIDENCE": "warn",
            "Resolved": "good", "Open": "warn", "Pending Review": "warn",
            "Under Investigation": "info", "Notice Issued": "bad"}.get(status, "neutral")


def expiry_banner(safety: dict):
    msg = str(safety.get("message", ""))
    detail = re.search(r"\((.*)\)", msg)
    sub = detail.group(1) if detail else msg
    status = str(safety.get("status", "")).upper()
    if safety.get("is_safe") is True or status == "SAFE":
        cls, ico, title = "safe", "", "SAFE TO USE"
    elif safety.get("is_safe") is False or status == "EXPIRED":
        cls, ico, title = "expired", "ALERT", "PAST EXPIRY DATE. DO NOT USE."
    elif status == "NEEDS_REVIEW":
        cls, ico, title, sub = "unknown", "REVIEW", "EXPIRY NEEDS MANUAL REVIEW", msg
    else:
        cls, ico, title, sub = "unknown", "REVIEW", "EXPIRY DATE NOT CONFIRMED", msg
    md(f'<div class="lm-banner {cls}"><div class="ico">{ico}</div>'
       f'<div><div class="ttl">{esc(title)}</div><div class="sub">{esc(sub)}</div></div></div>')


def quality_tone(q: dict) -> str:
    return {"good": "good", "warn": "warn", "bad": "bad"}.get(q.get("level"), "neutral")


def height_tone(status: str) -> str:
    return {"PASS": "good", "WARN": "warn", "FAIL": "bad"}.get(status, "neutral")


def show_flash():
    flash = st.session_state.get("flash")
    if flash:
        kind, message = flash
        {"success": st.success, "error": st.error, "info": st.info}.get(kind, st.info)(message)
        st.session_state["flash"] = None


def set_flash(kind: str, message: str):
    st.session_state["flash"] = (kind, message)


def reset_portal():
    """Return to the role picker and clear any inspector session."""
    st.session_state["portal_role"] = None
    st.session_state["inspector_authenticated"] = False
    st.session_state["inspector_name"] = ""
    st.session_state["flash"] = None


def render_role_picker():
    st.title("Legal metrology portal")
    st.subheader("Choose your role")
    st.caption("Select how you want to continue.")

    consumer_col, inspector_col = st.columns(2, gap="large")
    with consumer_col:
        with st.container(border=True):
            st.markdown("### Consumer")
            st.caption("Scan products and check label compliance.")
            if st.button("Consumer", key="entry_consumer_role", type="primary", width="stretch"):
                reset_portal()
                st.session_state["portal_role"] = ROLE_CONSUMER
                st.rerun()
    with inspector_col:
        with st.container(border=True):
            st.markdown("### Inspector")
            st.caption("Sign in with your official inspector ID and password.")
            if st.button("Inspector", key="entry_inspector_role", width="stretch"):
                reset_portal()
                st.session_state["portal_role"] = ROLE_INSPECTOR
                st.rerun()


def render_inspector_login():
    st.title("Inspector sign in")
    st.caption("Enter your official inspector ID and password.")

    with st.container(border=True):
        with st.form("inspector_login_form"):
            inspector_id = st.text_input("Inspector ID", key="inspector_id_input")
            password = st.text_input("Password", type="password", key="inspector_password_input")
            signed_in = st.form_submit_button("Sign in", type="primary", width="stretch")

    if st.button("Back to role selection", key="login_back_to_roles"):
        reset_portal()
        st.rerun()

    if signed_in:
        normalized_id = inspector_id.strip().lower()
        if normalized_id in INSPECTOR_IDS and password.strip() == INSPECTOR_PASSWORD:
            st.session_state["inspector_authenticated"] = True
            st.session_state["inspector_name"] = f"LMO ({inspector_id.strip().upper()})"
            st.rerun()
        st.error("Invalid inspector ID or password.")


if st.session_state["portal_role"] is None:
    render_role_picker()
    st.stop()

if st.session_state["portal_role"] == ROLE_INSPECTOR and not st.session_state["inspector_authenticated"]:
    render_inspector_login()
    st.stop()


def score_ring(pct: float, label: str = "Score", celebrate: bool = False) -> str:
    pct = max(0.0, min(100.0, float(pct)))
    color = "#16a34a" if pct >= 85 else ("#D97706" if pct >= 50 else "#DC2626")
    pop = ""
    return (f'<div class="lm-ringwrap"><div class="lm-ring" style="--t:{pct:g};--c:{color}"></div>'
            f'<div class="lm-ringlabel"><div class="v">{pct:g}%</div><div class="l">{esc(label)}</div></div>{pop}</div>')


def stepper(active: int) -> str:
    steps = [("Upload Product Sides", "Front, back, lid"),
             ("Gemini Vision OCR & Rule Audit", "English \u00b7 Hindi \u00b7 Kannada"),
             ("Report, Allergens & PDF", "Verdict and certificate")]
    out = []
    for i, (title, sub) in enumerate(steps, start=1):
        cls = "done" if i < active else ("active" if i == active else "")
        num = "OK" if i < active else str(i)
        out.append(f'<div class="lm-step {cls}"><div class="n">{num}</div>'
                   f'<div><div class="t">{esc(title)}</div><div class="s">{esc(sub)}</div></div></div>')
    return '<div class="lm-steps">' + "".join(out) + "</div>"


def side_pills_html(label: str, passed: bool) -> str:
    if not passed or not label:
        return ""
    if label.startswith("Side"):
        return "".join(f'<span class="lm-chip">{badge(p.strip(), "info")}</span>' for p in label.split(","))
    return f'<span class="lm-chip">{badge(label, "neutral")}</span>'


def rule_card_html(name: str, ref: str, passed: bool, value: str, found_label: str = "", status: str = "", confidence=None, reason: str = "", i: int = 0) -> str:
    stt = status or ("PASS" if passed else "FAIL")
    if stt == "PASS":
        cls, icon, btxt, btone = "ok", "", "Pass", "good"
    elif stt == "INSUFFICIENT_EVIDENCE":
        cls, icon, btxt, btone = "review", "", "Needs review", "warn"
    else:
        cls, icon, btxt, btone = "fail", "", "Fail", "bad"
    side = side_pills_html(found_label, stt == "PASS")
    conf = (f'<div class="rf">Confidence: {float(confidence):.0%}</div>'
            f'<div class="lm-conf" aria-hidden="true"><i style="width:{max(0.0, min(1.0, float(confidence))) * 100:.0f}%"></i></div>'
            ) if confidence is not None else ''
    why = f'<div class="rf">{esc(reason)}</div>' if reason else ''
    return (f'<div class="lm-rule {cls}" {ui.stagger_style(i)}><div class="ic">{icon}</div>'
            f'<div class="main"><div class="nm">{esc(name)}</div><div class="rf">{esc(ref)}</div>{conf}{why}</div>'
            f'<div class="val">{esc(value)}</div>'
            f'<div class="side">{side}</div>'
            f'<div>{badge(btxt, btone)}</div></div>')


def allergen_chips_html(ing: dict) -> str:
    chips = []
    for a in ing.get("allergens", []):
        cls = "cos" if a.get("group") == "Cosmetic" else ""
        chips.append(f'<span class="lm-allergen {cls}" {ui.stagger_style(len(chips))}>{esc(a["name"])}</span>')
    for t in ing.get("traces", []):
        chips.append(f'<span class="lm-allergen trace" {ui.stagger_style(len(chips))}>May contain traces: {esc(t)}</span>')
    return "".join(chips)


def allergen_summary_card(ing: dict):
    """Ingredients & Allergen Summary Card with highlighted warning badges."""
    level = ing.get("level", "neutral")
    tone = {"warn": "bad", "good": "good"}.get(level, "neutral")
    chips = allergen_chips_html(ing)
    if not chips and level == "good":
        chips = '<span class="lm-allergen safe">No Major Common Allergens Detected</span>'
    where = ""
    if ing.get("found") and ing.get("side"):
        where = badge(f"Ingredient list read from Side {ing['side']}", "info")
    elif ing.get("recorded") is False:
        where = badge("Not recorded for this older scan", "neutral")
    note = f'<div class="lm-metric-sub" style="margin-top:.4rem">{esc(ing["note"])}</div>' if ing.get("note") else ""
    md(f'<div class="lm-card lm-tone-{tone}"><div class="lm-metric-label">Ingredients &amp; Allergen Summary</div>'
       f'<div class="lm-metric-value" style="font-size:1.2rem">{esc(ing.get("summary", ""))}</div>'
       f'<div style="margin-top:.35rem">{chips}</div>'
       f'<div style="margin-top:.35rem">{where}</div>{note}</div>')


def ingredients_detail(ing: dict, query: str | None = None, key_prefix: str = "ing"):
    """Ingredients & allergens panel with an optional ingredient search that highlights close matches."""
    search_key = f"{key_prefix}_search"
    source_key = f"{search_key}_source"
    if query is not None and st.session_state.get(source_key) != query:
        st.session_state[search_key] = query
        st.session_state[source_key] = query
    st.session_state.setdefault(search_key, "")
    search = st.text_input(
        "Search ingredients",
        key=search_key,
        placeholder="e.g. palm oil - matching words turn yellow",
        help="Filters and highlights exact or closely matching ingredients in the OCR text and statements.",
    )
    if (search or "").strip():
        st.caption("Matching and resembling words are highlighted in yellow.")

    allergen_summary_card(ing)
    if ing.get("text"):
        header = ing.get("header") or "Ingredients"
        md(f'<div class="lm-metric-label" style="margin:.2rem 0 .3rem 0">{esc(header)} (as read by OCR)</div>'
           f'<div class="lm-ingtext">{highlight_html(ing["text"], search)}</div>')
    elif ing.get("recorded", True):
        st.info("No Ingredients / Composition block was detected. Scan the back panel that carries the ingredient list "
                "(add it as another side) for a complete allergen check.")
    if ing.get("contains_statement"):
        statement = ing["contains_statement"].replace("`", "'")
        st.markdown("**Declared 'Contains' statement:** " + highlight_html(statement, search), unsafe_allow_html=True)
    if ing.get("may_contain"):
        statement = ing["may_contain"].replace("`", "'")
        st.markdown("**Precautionary statement:** " + highlight_html(statement, search), unsafe_allow_html=True)
    if ing.get("allergens"):
        st.markdown("##### Why each warning was raised")
        rows = [{"Allergen / sensitivity": f"{a['name']}", "Type": a.get("group", ""),
                 "Matched words": ", ".join(a.get("terms") or []) or "-", "Found in": a.get("source", "")}
                for a in ing["allergens"]]
        st.dataframe(pd.DataFrame(rows), hide_index=True)
    st.caption("Keyword-based screening of OCR text (English, Hindi, Kannada) against FSSAI major food allergens and common "
               "cosmetic sensitivities. OCR can miss or misread words: always read the physical pack if you have an allergy.")


def fssai_facility_card(fs):
    """FSSAI Manufacturing Unit Check card (advisory; never affects the Rule 6 score)."""
    if not isinstance(fs, dict) or not fs.get("status"):
        md('<div class="lm-card lm-tone-neutral"><div class="lm-metric-label">FSSAI Manufacturing Unit Check</div>'
           '<div class="lm-metric-sub">Not recorded for this older scan.</div></div>')
        return
    status = fs.get("status")
    tone, title = {
        "SHARED_ALLERGENS": ("warn", "Shared-premises allergens found"),
        "CLEAR": ("good", "No additional shared allergens"),
        "NOT_FOUND": ("info", "License not found in facility database"),
        "NOT_APPLICABLE": ("neutral", "No FSSAI licence number on label"),
    }.get(status, ("neutral", "FSSAI facility check unavailable"))
    rows = []
    for lic in fs.get("licenses") or []:
        head = (badge("FSSAI " + str(lic.get("license_no", "")), "info") + " "
                + badge(f"Side {lic.get('side', '-')}", "neutral"))
        if lic.get("found"):
            head += " " + badge(lic.get("license_type", ""), "neutral")
            shared = lic.get("shared_allergens") or []
            facility_all = lic.get("facility_allergens") or []
            allergen_line = ("".join(f'<span class="lm-allergen trace">{esc(a)}</span>' for a in shared)
                             if shared else badge("None beyond this product's own allergens" if facility_all
                                                  else "No major allergens recorded", "good"))
            rows.append(
                f'<div style="margin-top:.55rem">{head}'
                f'<table class="lm-kv" style="margin-top:.35rem">'
                f'<tr><td>Manufacturing unit</td><td>{esc(lic.get("facility_name", ""))}</td></tr>'
                f'<tr><td>Address</td><td>{esc(lic.get("address", ""))}</td></tr>'
                f'<tr><td>Other products made here</td><td>{esc(", ".join(lic.get("product_lines") or []) or "-")}</td></tr>'
                f'<tr><td>Allergens processed at this unit</td><td>{esc(", ".join(facility_all) or "None recorded")}</td></tr>'
                f'<tr><td>Shared-premises allergens (not on this label)</td><td>{allergen_line}</td></tr>'
                f'</table></div>')
        else:
            rows.append(f'<div style="margin-top:.55rem">{head} {badge("Not in facility database", "warn")}</div>')
    md(f'<div class="lm-card lm-tone-{tone}"><div class="lm-metric-label">FSSAI Manufacturing Unit Check</div>'
       f'<div class="lm-metric-value" style="font-size:1.15rem">{esc(title)}</div>'
       f'<div class="lm-metric-sub">{esc(fs.get("message", ""))}</div>{"".join(rows)}'
       f'<div class="lm-metric-sub" style="margin-top:.5rem">Prototype: facility data comes from a demo registry '
       f'(fssai_registry.py), not from FSSAI. Advisory only; it does not change the Rule 6 score.</div></div>')


@st.cache_data(show_spinner=False, max_entries=200)
def _thumb_uri(path: str, stamp: float) -> str:
    data = get_thumbnail_bytes(path)
    return "data:image/jpeg;base64," + base64.b64encode(data).decode() if data else ""


# ==============================================================================
# OFFICIAL PDF AUDIT CERTIFICATE (fpdf2)
# ==============================================================================

def _pdf_safe(value) -> str:
    """Core PDF fonts are Latin-1 only: Kannada / Hindi are glossed in English or masked, emoji dropped, never raises."""
    return pdf_safe_text(value)


def make_report_id(insp_code: str, timestamp: str) -> str:
    digits = re.sub(r"\D", "", timestamp or "") or datetime.datetime.now().strftime("%Y%m%d%H%M%S")
    num = re.sub(r"\D", "", insp_code or "") or "000"
    return f"LMAR-{digits[:14]}-{num}"


def build_pdf_report(data: dict) -> bytes:
    """Builds the formal Legal Metrology Compliance Audit Certificate (A4 PDF) from a prepared data dict."""
    report_id = data.get("report_id", "LMAR-UNKNOWN")
    NAVY, GOLD = (23, 37, 84), (212, 175, 55)

    class CertPDF(FPDF):
        def header(self):
            self.set_fill_color(*NAVY)
            self.rect(0, 0, 210, 34, "F")
            self.set_fill_color(*GOLD)
            self.rect(0, 34, 210, 1.6, "F")
            self.set_text_color(255, 255, 255)
            self.set_xy(10, 7)
            self.set_font("Helvetica", "B", 13.5)
            self.cell(190, 7, "AUTOMATED LEGAL METROLOGY COMPLIANCE & SURVEILLANCE SYSTEM",
                      align="C", new_x="LMARGIN", new_y="NEXT")
            self.set_x(10)
            self.set_font("Helvetica", "B", 11)
            self.cell(190, 7, "AUDIT REPORT - CERTIFICATE OF LABEL VERIFICATION",
                      align="C", new_x="LMARGIN", new_y="NEXT")
            self.set_x(10)
            self.set_font("Helvetica", "", 8.5)
            self.cell(190, 5, "Legal Metrology Act, 2009  |  Legal Metrology (Packaged Commodities) Rules, 2011",
                      align="C", new_x="LMARGIN", new_y="NEXT")
            self.set_y(41)
            self.set_text_color(0, 0, 0)

        def footer(self):
            self.set_y(-14)
            self.set_draw_color(170, 170, 170)
            self.line(10, self.get_y(), 200, self.get_y())
            self.set_font("Helvetica", "I", 7.5)
            self.set_text_color(110, 110, 110)
            self.cell(140, 6, _pdf_safe(f"Report ID: {report_id}  |  System-generated; valid only with officer sign-off"))
            self.cell(50, 6, f"Page {self.page_no()} / {{nb}}", align="R")

    def section(title):
        if pdf.get_y() > 255:
            pdf.add_page()
        pdf.ln(3)
        pdf.set_font("Helvetica", "B", 10.5)
        pdf.set_text_color(*NAVY)
        pdf.set_draw_color(*GOLD)
        pdf.set_line_width(0.5)
        pdf.cell(0, 7, _pdf_safe(title.upper()), border="B", new_x="LMARGIN", new_y="NEXT")
        pdf.set_line_width(0.2)
        pdf.set_draw_color(150, 160, 180)
        pdf.set_text_color(0, 0, 0)
        pdf.set_font("Helvetica", "", 9.5)
        pdf.ln(1.5)

    def table(headers, rows, widths, aligns, status_col=None, label_cols=()):
        try:
            opts = dict(col_widths=widths, text_align=aligns, line_height=5.5, width=sum(widths))
            if headers:
                opts["headings_style"] = FontFace(emphasis="BOLD", color=(255, 255, 255), fill_color=NAVY)
            else:
                opts["first_row_as_headings"] = False
            with pdf.table(**opts) as tbl:
                if headers:
                    head = tbl.row()
                    for h in headers:
                        head.cell(_pdf_safe(h))
                for r in rows:
                    row = tbl.row()
                    for i, v in enumerate(r):
                        style = None
                        if i == status_col:
                            good = str(v).upper() in ("PASS", "VERIFIED")
                            style = FontFace(emphasis="BOLD", color=(21, 128, 61) if good else (185, 28, 28))
                        elif i in label_cols:
                            style = FontFace(emphasis="BOLD", fill_color=(232, 238, 250))
                        row.cell(_pdf_safe(v), style=style)
        except Exception:                      # very old fpdf2: plain-text fallback
            for r in rows:
                pdf.multi_cell(0, 5, _pdf_safe(" | ".join(str(c) for c in r)), new_x="LMARGIN", new_y="NEXT")

    pdf = CertPDF(orientation="P", unit="mm", format="A4")
    pdf.alias_nb_pages()
    pdf.set_auto_page_break(True, margin=18)
    pdf.set_margins(10, 10, 10)
    pdf.add_page()
    pdf.set_draw_color(150, 160, 180)
    pdf.set_font("Helvetica", "", 9.5)

    # ---- Report metadata -------------------------------------------------------------
    table(None, [
        ("Report ID", report_id, "Report Generated", datetime.datetime.now().strftime("%d %b %Y, %H:%M:%S")),
        ("Role / Inspector", f"{data.get('role', '-')} - {data.get('scanned_by') or '-'}",
         "Inspection ID", data.get("inspection_code") or "-"),
        ("Inspection Time", data.get("inspection_time") or "-", "OCR Mode", data.get("ocr_mode") or "-"),
        ("Product Sides Scanned", str(data.get("image_count") or 1), "Ingredient List",
         (f"Found (Side {data['ingredients']['side']})" if (data.get("ingredients") or {}).get("side") else
          ("Found" if (data.get("ingredients") or {}).get("found") else "Not detected"))),
    ], (30, 65, 30, 65), ("LEFT", "LEFT", "LEFT", "LEFT"), label_cols=(0, 2))

    # ---- Verdict + expiry boxes ----------------------------------------------------------
    pdf.ln(4)
    safety = data["safety"]
    state = safety.get("status")
    compliant = data["overall"] == "COMPLIANT"
    y0 = pdf.get_y()
    boxes = [
        (10, "OVERALL COMPLIANCE VERDICT", data["overall"],
         f"Score {data['score']}%  ({data['passed']} of {data['total']} declarations)",
         (22, 163, 74) if compliant else (220, 38, 38)),
        (107, "EXPIRY SAFETY STATUS",
         {"SAFE": "SAFE TO USE", "EXPIRED": "PAST EXPIRY DATE. DO NOT USE."}.get(state, "EXPIRY NOT CONFIRMED"),
         re.sub(r"^.*?\((.*)\)$", r"\1", safety.get("message", "")),
         {"SAFE": (22, 163, 74), "EXPIRED": (220, 38, 38)}.get(state, (217, 119, 6))),
    ]
    for x, title, headline, sub, colour in boxes:
        pdf.set_fill_color(*colour)
        pdf.rect(x, y0, 93, 26, "F")
        pdf.set_text_color(255, 255, 255)
        pdf.set_xy(x, y0 + 3)
        pdf.set_font("Helvetica", "B", 7.5)
        pdf.cell(93, 4, _pdf_safe(title), align="C")
        pdf.set_xy(x, y0 + 9)
        pdf.set_font("Helvetica", "B", 12.5 if len(headline) < 22 else 10.5)
        pdf.cell(93, 7, _pdf_safe(headline), align="C")
        pdf.set_xy(x + 2, y0 + 18)
        pdf.set_font("Helvetica", "", 8)
        pdf.cell(89, 5, _pdf_safe(sub[:70]), align="C")
    pdf.set_text_color(0, 0, 0)
    pdf.set_fill_color(255, 255, 255)          # stop the verdict-box colour leaking into every later table
    pdf.set_y(y0 + 29)

    rules = data["rules"]
    th = data.get("text_height") or {}
    q = data.get("quality") or {}

    # ---- Product summary ----------------------------------------------------------------------
    section("Product Summary")
    table(None, [
        ("Product / Generic Name", rules[0][2], "Maximum Retail Price", rules[1][2]),
        ("Net Quantity", rules[2][2], "Mfg. / Expiry Date", rules[3][2]),
        ("Country of Origin", rules[4][2], "Visual Quality", q.get("label", "Not recorded")),
    ], (32, 63, 32, 63), ("LEFT",) * 4, label_cols=(0, 2))

    # ---- Visual diagnostics & printed text height ------------------------------------------------
    section("Visual Diagnostics & Printed Text Height")
    if q:
        visual = [("Surface diagnosis", q.get("label", "-"))]
        if "glare_pct" in q:
            visual += [
                ("Glare (clipped white pixels)", f"{q['glare_pct']}%"),
                ("Sharpness (Laplacian variance)", f"{q['sharpness']}   |   Contrast (std. dev.): {q['contrast']}"),
                ("Average OCR confidence", f"{q['avg_confidence']}"),
                ("Baseline tilt / curvature", f"{q['tilt_deg']} deg  /  {q.get('baseline_curvature', 0)}"),
            ]
        table(["Visual Diagnostic", "Result"], visual, (75, 115), ("LEFT", "LEFT"))
        for tip in q.get("tips", []):
            pdf.multi_cell(0, 5, _pdf_safe(f"Advisory: {tip}"), new_x="LMARGIN", new_y="NEXT")
    else:
        pdf.multi_cell(0, 5, "No visual diagnostics were recorded for this inspection.", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(1)
    pdf.multi_cell(0, 5, _pdf_safe(f"Evidence coverage: {data.get('coverage_pct',0)}% auto-decided; {data.get('insufficient_count',0)} item(s) need review. Verdict is evidence-aware (PASS/FAIL/INSUFFICIENT)."), new_x="LMARGIN", new_y="NEXT")
    pdf.ln(2)
    if th.get("count"):
        table(["Printed Text Height (Rule 8)", "Pixels", "Millimetres (est.)"], [
            ("Minimum", f"{th['min_px']} px", f"{th['min_mm']} mm"),
            ("Average", f"{th['avg_px']} px", f"{th['avg_mm']} mm"),
            ("Maximum", f"{th.get('max_px', '-')} px", f"{th.get('max_mm', '-')} mm"),
            ("Required minimum legibility", "-", f"{th.get('min_required_mm', MIN_TEXT_HEIGHT_MM)} mm"),
        ], (75, 50, 65), ("LEFT", "CENTER", "CENTER"))
        pdf.multi_cell(0, 5, _pdf_safe(
            f"Legibility verdict: {th['status']} - {th['message']} Estimate assumes the photographed label is about "
            f"{th.get('assumed_label_width_mm', DEFAULT_LABEL_WIDTH_MM):.0f} mm wide."), new_x="LMARGIN", new_y="NEXT")
    else:
        pdf.multi_cell(0, 5, "Printed text height was not measured for this record.", new_x="LMARGIN", new_y="NEXT")
    pipe = data.get("pipeline")
    if pipe:
        pdf.multi_cell(0, 5, _pdf_safe(
            "OCR engine: Gemini Vision"
            + (f" ({(data.get('gemini') or {}).get('model_used')})" if (data.get('gemini') or {}).get('model_used') else "")
            + f"; {pipe.get('merged_lines', '-')} printed lines read; "
            f"{pipe.get('date_band_rescue_added', 0)} line(s) recovered by the date-band re-read."), new_x="LMARGIN", new_y="NEXT")

    # ---- 7-rule verification table ----------------------------------------------------------------
    section("Rule 6 - Seven Mandatory Declarations")
    shown = [(str(i + 1), r[0].split(". ", 1)[-1], r[1], r[2], r[4] if len(r) > 4 else "-",
              ("NEEDS REVIEW" if r[3] == "INSUFFICIENT_EVIDENCE" else ("VIOLATION" if r[3] == "FAIL" else r[3])))
             for i, r in enumerate(rules)]
    table(["#", "Declaration", "Statutory Rule", "Extracted Detail", "Found On", "Status"], shown,
          (8, 36, 24, 66, 26, 30), ("CENTER", "LEFT", "LEFT", "LEFT", "CENTER", "CENTER"), status_col=5)

    # ---- Ingredients & allergen summary -------------------------------------------------------------------
    section("Ingredients & Allergen Summary")
    ing = data.get("ingredients")
    if ing and ing.get("recorded", True):
        food, cosm = ing.get("food_names") or [], ing.get("cosmetic_names") or []
        pdf.set_font("Helvetica", "B", 10)
        if food:
            pdf.set_text_color(185, 28, 28)
            pdf.cell(0, 6, _pdf_safe("WARNING - CONTAINS: " + ", ".join(food)), new_x="LMARGIN", new_y="NEXT")
        elif ing.get("scope") in ("ingredients", "declared"):
            pdf.set_text_color(21, 128, 61)
            pdf.cell(0, 6, "No major common allergens detected in the ingredient list.", new_x="LMARGIN", new_y="NEXT")
        else:
            pdf.set_text_color(180, 83, 9)
            pdf.cell(0, 6, "Allergen check inconclusive - no ingredient list was detected.", new_x="LMARGIN", new_y="NEXT")
        pdf.set_text_color(0, 0, 0)
        pdf.set_font("Helvetica", "", 9.5)
        rows_i = [("Ingredient list", (f"Detected on Side {ing['side']}" if ing.get("side") else
                                       ("Detected" if ing.get("found") else "Not detected")))]
        if cosm:
            rows_i.append(("Cosmetic sensitivities", ", ".join(cosm)))
        if ing.get("traces"):
            rows_i.append(("May contain traces of", ", ".join(ing["traces"])))
        if ing.get("text"):
            rows_i.append(("Ingredients (as read)", ing["text"][:600] + ("..." if len(ing["text"]) > 600 else "")))
        if ing.get("note"):
            rows_i.append(("Note", ing["note"]))
        table(None, rows_i, (45, 145), ("LEFT", "LEFT"), label_cols=(0,))
    else:
        pdf.multi_cell(0, 5, "Ingredient and allergen analysis was not recorded for this scan.", new_x="LMARGIN", new_y="NEXT")

    # ---- FSSAI manufacturing unit check (advisory, demo registry) --------------------------------------------
    section("FSSAI Manufacturing Unit Check")
    fs = data.get("fssai")
    if isinstance(fs, dict) and fs.get("status"):
        pdf.set_font("Helvetica", "B", 10)
        pdf.set_text_color(*{"SHARED_ALLERGENS": (180, 83, 9), "CLEAR": (21, 128, 61)}.get(fs["status"], (60, 60, 60)))
        pdf.multi_cell(0, 6, _pdf_safe(fs.get("message", "")), new_x="LMARGIN", new_y="NEXT")
        pdf.set_text_color(0, 0, 0)
        pdf.set_font("Helvetica", "", 9.5)
        rows_f = []
        for lic in fs.get("licenses") or []:
            if lic.get("found"):
                rows_f.append((f"{lic.get('license_no', '')} (Side {lic.get('side', '-')})",
                               f"{lic.get('facility_name', '')} - {lic.get('license_type', '')}. "
                               f"Allergens at unit: {', '.join(lic.get('facility_allergens') or []) or 'None recorded'}. "
                               f"Shared (not on label): {', '.join(lic.get('shared_allergens') or []) or 'None'}."))
            else:
                rows_f.append((f"{lic.get('license_no', '')} (Side {lic.get('side', '-')})",
                               "License not found in facility database."))
        if rows_f:
            table(["FSSAI Licence No.", "Facility Lookup Result"], rows_f, (50, 140), ("LEFT", "LEFT"))
        pdf.set_font("Helvetica", "I", 8)
        pdf.multi_cell(0, 4, "Prototype demo registry, not official FSSAI data. Advisory only - does not affect the Rule 6 score.",
                       new_x="LMARGIN", new_y="NEXT")
        pdf.set_font("Helvetica", "", 9.5)
    else:
        pdf.multi_cell(0, 5, "FSSAI facility check was not recorded for this scan.", new_x="LMARGIN", new_y="NEXT")

    # ---- Statutory violation summary ------------------------------------------------------------------
    section("Statutory Violation Summary")
    violations = data.get("violations") or []
    if violations:
        table(["Severity", "Statutory Violation", "Detail"],
              [(v["severity"], v["rule"], v["detail"]) for v in violations], (24, 72, 94), ("CENTER", "LEFT", "LEFT"))
    else:
        pdf.set_text_color(21, 128, 61)
        pdf.set_font("Helvetica", "B", 10)
        pdf.cell(0, 6, "No statutory violations detected under Rule 6.", new_x="LMARGIN", new_y="NEXT")
        pdf.set_text_color(0, 0, 0)
        pdf.set_font("Helvetica", "", 9.5)

    manual = data.get("manual")
    if manual:
        section("Officer Manual Verification")
        pdf.multi_cell(0, 5, _pdf_safe(f"Declarations visually verified by {manual['by']} on {manual['at']}."),
                       new_x="LMARGIN", new_y="NEXT")
        if manual.get("remarks"):
            pdf.multi_cell(0, 5, _pdf_safe(f"Officer remarks: {manual['remarks']}"), new_x="LMARGIN", new_y="NEXT")

    # ---- Officer sign-off ----------------------------------------------------------------------------------
    if pdf.get_y() > 228:
        pdf.add_page()
    pdf.ln(5)
    y = pdf.get_y()
    pdf.set_draw_color(*NAVY)
    pdf.set_line_width(0.4)
    pdf.rect(10, y, 190, 44)
    pdf.set_fill_color(*NAVY)
    pdf.rect(10, y, 190, 7, "F")
    pdf.set_xy(10, y + 1)
    pdf.set_font("Helvetica", "B", 9)
    pdf.set_text_color(255, 255, 255)
    pdf.cell(190, 5, "OFFICER SIGN-OFF", align="C")
    pdf.set_text_color(0, 0, 0)
    pdf.set_font("Helvetica", "", 9)
    for i, label in enumerate(("Name & Designation:", "Signature:", "Date:")):
        yy = y + 14 + i * 10
        pdf.set_xy(14, yy)
        pdf.cell(38, 6, label)
        pdf.line(54, yy + 6, 130, yy + 6)
    pdf.rect(140, y + 11, 54, 28)
    pdf.set_xy(140, y + 23)
    pdf.set_font("Helvetica", "I", 8)
    pdf.set_text_color(120, 120, 120)
    pdf.cell(54, 5, "Official Seal", align="C")
    pdf.set_text_color(0, 0, 0)
    pdf.set_line_width(0.2)
    pdf.set_y(y + 47)
    pdf.set_font("Helvetica", "I", 8)
    pdf.multi_cell(0, 4, _pdf_safe(
        "This report is produced by automated OCR and image analysis. Declarations marked as violations or "
        "unverified should be confirmed by physical inspection of the commodity before enforcement action."),
        new_x="LMARGIN", new_y="NEXT")

    return bytes(pdf.output())


def scan_report_data(report: dict, diag: dict, role: str, ocr_mode: str, insp_code: str) -> dict:
    rec = get_inspection(insp_code) if insp_code else None
    stamp = rec["timestamp"] if rec else datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    verdict = report.get("overall_verdict") or ("COMPLIANT" if report.get("overall_compliant") else "NON_COMPLIANT")
    rules = []
    for n, i in report["checks"].items():
        stt = i.get("status") or ("PASS" if i.get("passed") else "FAIL")
        rules.append((n, i["rule_ref"], i["extracted_value"], stt, i.get("found_label") or "-", f"{float(i.get('confidence',0)):.0%}", i.get("reason","")))
    return {
        "report_id": make_report_id(insp_code, stamp), "inspection_time": stamp,
        "role": "Inspector" if str(role).startswith("LMO") else "Consumer",
        "scanned_by": role, "ocr_mode": ocr_mode, "inspection_code": insp_code,
        "image_count": report.get("side_count", 1), "ingredients": report.get("ingredients"),
        "overall": verdict,
        "score": report["score"], "passed": report["passed_count"], "total": report["total_count"],
        "coverage_pct": report.get("coverage_pct", 0), "insufficient_count": report.get("insufficient_count", 0),
        "safety": report["safety"],
        "rules": rules,
        "violations": report.get("violations", []), "review_items": report.get("review_items", []),
        "text_height": diag["text_height"], "quality": diag["quality"],
        "pipeline": diag.get("pipeline"), "gemini": diag.get("gemini"), "manual": None,
        "fssai": report.get("fssai"),
    }


def _safe_loads(text, default):
    try:
        return json.loads(text) if text else default
    except (ValueError, TypeError):
        return default


def inspection_report_data(insp: dict) -> dict:
    items = parse_inspection_checks(insp)
    saved = bool(insp.get("manual_verified"))
    rules = []
    for it in items:
        if saved and it["manual"] is not None:
            status = "VERIFIED" if it["manual"] else "NOT VERIFIED"
        else:
            status = it.get("status") or ("PASS" if it.get("ocr_passed") else "INSUFFICIENT_EVIDENCE")
        rules.append((it["name"], it["ref"], it["ocr_value"], status, it.get("found_label") or "-", f"{float(it.get('confidence') or 0):.0%}" if it.get("confidence") is not None else "-", it.get("reason","")))
    safety = dict(parse_inspection_safety(insp))
    message = safety.get("message", "")
    if insp.get("manual_expiry"):
        message += " (confirmed visually by officer)"
    safety["message"] = message
    violations = []
    summary = insp.get("violations_summary") or ""
    if summary and summary != "None":
        for part in summary.split("; "):
            if part.startswith("REVIEW:"):
                continue
            rule = next((r for r in RULES if r["ref"] in part), None)
            violations.append(violation_for(rule) if rule else
                              {"rule": part, "severity": "Critical", "detail": "Recorded during inspection."})
    review_items = _safe_loads(insp.get("review_items_json"), [])
    diag = _safe_loads(insp.get("diagnostics_json"), {})
    scanned_by = insp.get("scanned_by") or "-"
    verdict = insp.get("overall_verdict") or {"Compliant":"COMPLIANT","Non-Compliant":"NON_COMPLIANT","Needs Review":"NEEDS_REVIEW"}.get(insp.get("compliance_status"), "NEEDS_REVIEW")
    return {
        "report_id": make_report_id(insp.get("inspection_code"), insp.get("timestamp")),
        "inspection_time": insp.get("timestamp"),
        "role": "Inspector" if str(scanned_by).startswith("LMO") else "Consumer",
        "scanned_by": scanned_by, "ocr_mode": diag.get("ocr_mode") or "Stored inspection record",
        "inspection_code": insp.get("inspection_code"),
        "image_count": insp.get("image_count") or 1, "ingredients": parse_inspection_ingredients(insp),
        "overall": verdict,
        "score": insp.get("score") or 0, "passed": round((insp.get("score") or 0) / 100 * len(RULES)),
        "total": len(RULES), "coverage_pct": insp.get("coverage_pct") or 0, "insufficient_count": insp.get("insufficient_count") or 0,
        "safety": safety, "rules": rules,
        "violations": violations, "review_items": review_items, "text_height": diag.get("text_height"), "quality": diag.get("quality"),
        "pipeline": diag.get("pipeline"), "gemini": diag.get("gemini"),
        "manual": ({"by": insp.get("manual_verified_by"), "at": insp.get("manual_verified_at"),
                    "remarks": insp.get("manual_remarks")} if saved else None),
        "fssai": parse_inspection_fssai(insp),
    }


def pdf_download_button(data: dict, file_stem: str, key: str):
    if HAS_PDF:
        try:
            st.download_button(
                "Download audit certificate (PDF)",
                data=build_pdf_report(data),
                file_name=f"{file_stem}.pdf",
                mime="application/pdf",
                key=key,
            )
            return
        except Exception as exc:
            st.warning(f"PDF generation failed ({exc}). Offering a plain-text copy instead.")
    else:
        st.info("Install `fpdf2` (pip install fpdf2) to enable PDF certificates. A plain-text copy is offered meanwhile.")
    lines = [f"LEGAL METROLOGY COMPLIANCE AUDIT REPORT - {data['overall']} ({data['score']}%)",
             data["safety"].get("message", "")]
    lines += [f"[{r[3]}] {r[0]} ({r[1]}): {r[2]}" for r in data["rules"]]
    st.download_button("Download report (.txt)", "\n".join(lines),
                       file_name=f"{file_stem}.txt", mime="text/plain", key=key + "_txt")


# ==============================================================================
# OFFICER MANUAL VERIFICATION CHECKLIST (shared by Inspection Review & Inspector scan view)
# ==============================================================================

def render_manual_checklist(insp_code: str, key_prefix: str, officer: str):
    insp = get_inspection(insp_code)
    if not insp:
        st.warning("Inspection record not found.")
        return

    items = parse_inspection_checks(insp)
    verified_before = bool(insp.get("manual_verified"))
    version = insp.get("manual_verified_at") or "new"           # fresh widget keys after each save
    missing = [i for i in items if not i["ocr_passed"]]
    quality_label = insp.get("visual_quality") or "Not recorded"

    status_badge = badge(insp["compliance_status"], status_tone(insp["compliance_status"]))
    verified_badge = (badge(f"Manually verified by {insp.get('manual_verified_by')}", "info")
                      if verified_before else badge("Awaiting manual verification", "warn"))
    md(f'<div class="lm-card lm-tone-info"><div class="lm-metric-label">Inspection {esc(insp_code)}</div>'
       f'<div class="lm-metric-value">{esc(insp["product_name"] or "Unidentified product")}</div>'
       f'<div class="lm-metric-sub">Scanned {esc(insp["timestamp"])} by {esc(insp["scanned_by"])}</div>'
       f'<div style="margin-top:.5rem">{status_badge} <span class="lm-chip">{verified_badge}</span> '
       f'<span class="lm-chip">{badge("Visual: " + quality_label, "neutral")}</span></div></div>')

    if missing and not verified_before:
        names = ", ".join(i["ref"] for i in missing)
        st.warning(f"OCR could not confirm {len(missing)} of 7 declarations ({names}). "
                   "Inspect the physical label and tick each declaration you can verify.")
    st.caption("Tick = the declaration is present, correct and legible on the physical label. "
               "Items OCR detected are pre-ticked; untick anything that is wrong, and tick items OCR missed.")

    ticks = {}
    for idx, it in enumerate(items):
        default = it["manual"] if it["manual"] is not None else it["ocr_passed"]
        c1, c2, c3 = st.columns([2.3, 2.2, 1.7])
        with c1:
            ticks[it["name"]] = st.checkbox(
                f"{it['name']}  ({it['ref']})", value=bool(default), key=f"{key_prefix}_{insp_code}_{version}_t{idx}")
        with c2:
            st.markdown("OCR read: `" + str(it['ocr_value']).replace('`', "'") + "`")
        with c3:
            _ticked = bool(ticks[it["name"]])
            _state = "passed" if _ticked else ("review" if it["ocr_passed"] else "violation")
            md((badge("OCR detected", "good") if it["ocr_passed"] else badge("OCR missed", "bad")) + " " + ui.state_pill(_state))

    auto_expiry = insp.get("auto_expiry_status") or insp.get("expiry_status") or "UNKNOWN"
    current_override = insp.get("manual_expiry") or "AUTO"
    options = ["AUTO", "SAFE", "EXPIRED"]
    labels = {"AUTO": f"Keep automated result ({auto_expiry})",
              "SAFE": "Visually confirmed: NOT expired",
              "EXPIRED": "Visually confirmed: EXPIRED"}
    expiry_choice = st.radio(
        "Expiry date (visual check)", options, index=options.index(current_override),
        format_func=lambda o: labels[o], horizontal=True, key=f"{key_prefix}_{insp_code}_{version}_exp")

    remarks = st.text_area("Officer remarks", value=insp.get("manual_remarks") or "",
                           key=f"{key_prefix}_{insp_code}_{version}_rem",
                           placeholder="e.g. MRP printed on lid, partially blurred in photo - verified by eye.")

    # Live projection ------------------------------------------------------------
    n_ok = sum(1 for v in ticks.values() if v)
    projected_expiry = auto_expiry if expiry_choice == "AUTO" else expiry_choice
    projected_ok = n_ok == len(RULES) and projected_expiry != "EXPIRED"
    flash = ui.flash_class(n_ok + (1 if projected_expiry == "EXPIRED" else 0))     # replays the flash on every change
    pcol1, pcol2 = st.columns([2, 1])
    with pcol1:
        md(f'<div class="lm-card lm-spot {flash}"><div class="lm-metric-label">Projected compliance score</div>'
           f'<div class="lm-metric-value">{round(n_ok / len(RULES) * 100, 1)}% &nbsp; ({n_ok} / {len(RULES)} verified)</div>'
           f'{progress_html(n_ok / len(RULES) * 100)}</div>')
    with pcol2:
        md(metric_card("Projected status", "COMPLIANT" if projected_ok else "NON-COMPLIANT",
                       "Expired stock can never be compliant" if projected_expiry == "EXPIRED" else
                       f"Currently: {insp['compliance_status']}", "good" if projected_ok else "bad"
                       ).replace('class="lm-card', f'class="lm-card lm-spot {flash}', 1))

    if st.button("Save manual verification and update compliance", type="primary",
                 key=f"{key_prefix}_{insp_code}_{version}_save"):
        result = save_manual_verification(insp_code, ticks, remarks, officer, expiry_choice)
        change = (f"{result['previous_status']} \u2192 {result['compliance_status']}"
                  if result["previous_status"] != result["compliance_status"] else result["compliance_status"])
        set_flash("success", f"{insp_code} saved by {officer}: {change}, score {result['score']}%. "
                             "Inspector dashboard metrics are updated.")
        st.rerun()

    if verified_before:
        st.caption(f"Last verified by {insp.get('manual_verified_by')} on {insp.get('manual_verified_at')}. "
                   f"Original automated result: {insp.get('auto_compliance_status')} ({insp.get('auto_score')}%).")


# ==============================================================================
# SIDEBAR: ROLE-SPECIFIC NAVIGATION
# ==============================================================================
inspector_mode = (
    st.session_state["portal_role"] == ROLE_INSPECTOR
    and st.session_state["inspector_authenticated"]
)
selected_page = None

with st.sidebar:
    md('<div class="lm-card lm-tone-info" style="margin-bottom:.4rem">'
       '<div style="font-size:1.1rem;font-weight:800">Legal Metrology Portal</div>'
       '<div class="lm-metric-sub">Packaged Commodities Rules, 2011</div></div>')
    ui.render_dark_mode_toggle()
    with st.expander("Gemini OCR model", expanded=not gemini_status()[0]):
        st.selectbox(
            "Model order (primary to fallback)", list(MODEL_ORDERS.keys()),
            index=list(MODEL_ORDERS.keys()).index(DEFAULT_MODEL_ORDER), key="gemini_model_order",
            help="The first model reads the label; if its call fails or returns no text, the second one is used "
                 "automatically. Swap the order if your API key has no quota for the primary model (e.g. a free-tier key).")
        st.text_input("Gemini API key (this session only)", type="password", key=SESSION_KEY_FIELD,
                      placeholder="Paste your key here if it is not set elsewhere",
                      help="Used only for this browser session and never written to disk. You can also set GEMINI_API_KEY "
                           "as an environment variable, in .streamlit/secrets.toml or in a .env file.")
        _g_ok, _g_msg = gemini_status()
        if _g_ok:
            st.success(_g_msg)
        else:
            st.error(_g_msg)

    if inspector_mode:
        st.sidebar.success(f"Logged in: **{st.session_state['inspector_name']}**")
        selected_page = st.sidebar.radio("Inspector console", [
            "Inspector dashboard",
            "Field surveillance scanner",
            "Inspector monitoring",
            PAGE_HISTORY,
            "Guidelines & surveillance SOP",
        ])
        if st.sidebar.button("Log out", key="logout_btn"):
            reset_portal()
            st.rerun()
    else:
        st.sidebar.success("Active role: **Consumer**")
        selected_page = st.sidebar.radio("Navigation", [
            "Product scanner & report",
            PAGE_HISTORY,
            "Consumer complaints & feedback",
            "Legal metrology guidelines",
        ])
        if st.sidebar.button("Change role", key="change_role_btn"):
            reset_portal()
            st.rerun()

_hdr_slot = st.empty()          # redrawn when a scan starts / finishes so the status pill is never stale


def _draw_header(scanning: bool = False):
    act = st.session_state.get("active_scan")
    score = verdict = None
    if act and ((act.get("role") == "Consumer") != inspector_mode):
        rep_ = act.get("report") or {}
        score = rep_.get("score")
        verdict = rep_.get("overall_verdict") or ("COMPLIANT" if rep_.get("overall_compliant") else "NON_COMPLIANT")
    anchors = []
    if selected_page in ("Product scanner & report", "Field surveillance scanner"):
        anchors = [("lm-step-upload", "1 \u00b7 Upload"), ("lm-step-scan", "2 \u00b7 Scan")]
        if score is not None:
            anchors.append(("lm-step-report", "3 \u00b7 Report"))
    ui.render_sticky_header("inspector" if inspector_mode else "consumer", selected_page or "Officer sign-in",
                            score, verdict, anchors, scanning=scanning, target=_hdr_slot)


_draw_header()
show_flash()


# ==============================================================================
# SHARED COMPONENT: MULTI-SIDE PRODUCT SCANNER, TRILINGUAL OCR & COMPLIANCE REPORT
# ==============================================================================

def run_full_scan(sides: list, angles: list, zooms: list, ocr_mode: str, speed_mode: str,
                  label_width_mm: float, role_label: str, sig: str) -> dict:
    """OCR every side, evaluate the product as one unit, log it and return the 'active scan' record."""
    languages = languages_for_mode(ocr_mode)
    plain = plain_mode_name(ocr_mode)
    _draw_header(scanning=True)          # status pill -> 'Scanning...'
    with ui.scanning_overlay():          # instant skeleton + dims the other panels while Gemini works
        with st.status("Reading your product\u2026", expanded=True) as status:
            def _progress(i, n):
                status.write(f"Reading side {i} of {n} with Gemini Vision ({plain})\u2026")

            scan = scan_product_sides([data for _src, data in sides], angles, zooms, languages, speed_mode,
                                      float(label_width_mm), on_progress=_progress,
                                      model_order=st.session_state.get("gemini_model_order", DEFAULT_MODEL_ORDER))
            model_used = scan.get("model_used") or "Gemini"
            ocr_label = f"{plain} | Gemini Vision: {model_used}"
            status.write(f"Read with {model_used}" + (" (fallback model)" if scan.get("fallback_used") else ""))
            status.write("Checking the 7 Rule 6 declarations across all sides\u2026")
            report = check_compliance(scan["lines"], side_lines=scan["side_lines"])
            status.write("Scanning the ingredient list for allergens\u2026")
            diag = scan["diagnostics"]
            insp_code = log_inspection(role_label, report, diag, image_count=len(scan["sides"]),
                                       preview_image=sides[0][1], ocr_mode=ocr_label)
            status.update(label=f"Scan complete \u2014 {len(scan['sides'])} side(s) read", state="complete", expanded=False)

    st.session_state["last_scan_report"] = report
    st.session_state["last_scan_image"] = sides[0][1]          # offered as evidence in Consumer Complaints
    if insp_code not in st.session_state["session_scan_codes"]:
        st.session_state["session_scan_codes"].append(insp_code)
    st.toast(f"Inspection logged under ID: {insp_code}")
    return {"sig": sig, "role": role_label, "ocr_mode": ocr_mode, "ocr_plain": plain, "ocr_label": ocr_label,
            "model_used": model_used, "fallback_used": bool(scan.get("fallback_used")), "sides": scan["sides"],
            "report": report, "diag": diag, "insp_code": insp_code, "elapsed": scan["elapsed"],
            "cached": scan["cached"]}


def render_consumer_scan_results(active: dict):
    """Minimal consumer view: score, pack summary, unmet declarations, ingredients and the full PDF."""
    report, diag, insp_code = active["report"], active["diag"], active["insp_code"]
    safety, ing, checks = report["safety"], report.get("ingredients") or {}, report["checks"]
    verdict = report.get("overall_verdict") or ("COMPLIANT" if report["overall_compliant"] else "NON_COMPLIANT")
    verdict_txt = {"COMPLIANT": "COMPLIANT", "NON_COMPLIANT": "NON-COMPLIANT",
                   "NEEDS_REVIEW": "NEEDS REVIEW"}.get(verdict, verdict)
    ring_tone = "good" if report["score"] >= 85 else ("warn" if report["score"] >= 50 else "bad")
    md(f'<div class="lm-card lm-spot lm-tone-{ring_tone}" style="text-align:center">'
       f'{score_ring(report["score"], "Compliance", celebrate=(verdict == "COMPLIANT" and report["score"] >= 100))}'
       f'<div class="lm-metric-value" style="font-size:1.25rem">{esc(verdict_txt)}</div>'
       f'<div class="lm-metric-sub">{report["passed_count"]} of {report["total_count"]} declarations confirmed</div></div>')
    st.caption("Quick view: compliance score, pack summary and declarations that were not met. "
               "The downloadable audit report contains the full rule, quality and text-height detail.")

    st.markdown("##### Package Summary")
    rows = [
        ("Product", checks[RULES[0]["name"]]["extracted_value"]),
        ("MRP", checks[RULES[1]["name"]]["extracted_value"]),
        ("Net Quantity", checks[RULES[2]["name"]]["extracted_value"]),
        ("Mfg. / Expiry", checks[RULES[3]["name"]]["extracted_value"]),
        ("Country of Origin", checks[RULES[4]["name"]]["extracted_value"]),
        ("Expiry Status", safety["message"]),
        ("Allergens", ", ".join(ing.get("names") or []) or "None detected"),
    ]
    md('<div class="lm-card"><table class="lm-kv">' +
       "".join(f"<tr><td>{esc(k)}</td><td>{esc(str(v))}</td></tr>" for k, v in rows) + "</table></div>")

    st.markdown("##### Declarations not followed")
    unmet = []
    for name, info in checks.items():
        status = info.get("status") or ("PASS" if info.get("passed") else "FAIL")
        if status == "PASS" and info.get("passed"):
            continue
        meta = next((r for r in RULES if r["name"] == name), {})
        label = "Not followed" if status == "FAIL" else "Could not confirm"
        tone = "bad" if status == "FAIL" else "warn"
        detail = info.get("reason") or meta.get("detail") or "Not evidenced on the scanned pack."
        unmet.append((label, tone, meta.get("ref") or info.get("rule_ref") or "", name, detail))
    if unmet:
        for label, tone, ref, name, detail in unmet:
            md(f'<div class="lm-card lm-tone-{tone}"><div class="lm-metric-label">{esc(label)}</div>'
               f'<div class="lm-metric-value" style="font-size:1.05rem">{esc(ref)} - {esc(name)}</div>'
               f'<div class="lm-metric-sub">{esc(detail)}</div></div>')
    else:
        st.success("No declarations were flagged as unmet.")

    st.markdown("##### Ingredients & allergens")
    ingredients_detail(ing, key_prefix="consumer_scan")
    pdf_download_button(scan_report_data(report, diag, active["role"],
                                         active.get("ocr_label") or active["ocr_plain"], insp_code),
                        f"compliance_audit_report_{insp_code or 'scan'}", key="consumer_scan_pdf")


def render_scan_results(active: dict, is_inspector: bool):
    if not is_inspector:
        render_consumer_scan_results(active)
        return
    report, diag, insp_code = active["report"], active["diag"], active["insp_code"]
    sides = active["sides"]
    th, quality, safety = diag["text_height"], diag["quality"], report["safety"]
    ing = report.get("ingredients") or {}
    ok = report["overall_compliant"]
    n_sides = len(sides)

    # ---- Result header: animated score ring + verdict + pills ------------------------------------
    verdict = report.get("overall_verdict") or ("COMPLIANT" if ok else "NON_COMPLIANT")
    coverage = report.get("coverage_pct", 100.0)
    insufficient = report.get("insufficient_count", 0)
    review_items = report.get("review_items", [])
    r1, r2 = st.columns([1, 2.6])
    ring_tone = "good" if report["score"] >= 85 else ("warn" if report["score"] >= 50 else "bad")
    with r1:
        md(f'<div class="lm-card lm-spot lm-tone-{ring_tone}" style="text-align:center">'
           f'{score_ring(report["score"], "Compliance", celebrate=(verdict == "COMPLIANT" and report["score"] >= 100))}'
           f'<div class="lm-metric-sub">{report["passed_count"]} of {report["total_count"]} declarations passed</div>'
           f'<div class="lm-metric-sub">Coverage: {coverage}% auto-decided</div></div>')
    with r2:
        script_boxes = (diag.get("pipeline") or {}).get("script_boxes") or {}
        pills = [badge(f"{n_sides} side{'s' if n_sides != 1 else ''} scanned", "info"),
                 badge(f"{diag['line_count']} text lines read", "neutral"), badge(active["ocr_plain"], "info")]
        if active.get("model_used"):
            pills.append(badge("Model: " + active["model_used"], "warn" if active.get("fallback_used") else "good"))
        for code, label in (("hi", "Hindi"), ("kn", "Kannada")):
            if script_boxes.get(code):
                pills.append(badge(f"{label} text read: {script_boxes[code]}", "good"))
        pills.append(badge(insp_code, "neutral"))
        if verdict == "COMPLIANT":
            verdict_tone, verdict_txt = "good", "COMPLIANT"
        elif verdict == "NON_COMPLIANT":
            verdict_tone, verdict_txt = "bad", "NON-COMPLIANT"
        else:
            verdict_tone, verdict_txt = "warn", "NEEDS REVIEW (Insufficient Evidence)"
        pill_html = "".join(f'<span class="lm-chip">{p}</span>' for p in pills)
        md(f'<div class="lm-card lm-spot lm-tone-{verdict_tone}"><div class="lm-metric-label">Overall verdict (all sides combined)</div>'
           f'<div class="lm-metric-value lm-verdict lm-verdict-{verdict_tone}" style="font-size:1.9rem">{verdict_txt}</div>'
           f'<div class="lm-metric-sub">{len(report.get("violations", []))} violation(s) • {insufficient} insufficient-evidence item(s) • coverage {coverage}%</div>'
           f'<div style="margin-top:.5rem">{pill_html}</div></div>')

    if active.get("model_used"):
        st.caption("Text was read by Gemini Vision model **" + active["model_used"] + "**"
                   + (" \u2014 the primary model failed, so the fallback model was used automatically." if active.get("fallback_used") else "."))
    unavailable = (diag.get("languages") or {}).get("unavailable") or {}
    for code, reason in unavailable.items():
        label = (diag["languages"].get("labels") or {}).get(code, code)
        st.warning(f"The {label} OCR pack could not be loaded, so this scan used English recognition for that script. "
                   "The pack downloads on first use (needs internet once). Details: " + reason[:160])

    m1, m2, m3, m4 = st.columns(4)
    height_value = f"{th['avg_mm']} mm" if th["count"] else "n/a"
    height_sub = (f"min {th['min_mm']} \u00b7 max {th['max_mm']} mm \u00b7 {th['avg_px']} px avg" if th["count"] else th["message"])
    m1.markdown(_h(metric_card("Measured Text Height", height_value, height_sub, height_tone(th["status"]))), unsafe_allow_html=True)
    m2.markdown(_h(metric_card("Surface Quality", quality["label"],
                               "Reliable read" if quality["level"] == "good" else "Retake advised", quality_tone(quality))),
                unsafe_allow_html=True)
    sub = "served from cache" if active.get("cached") else f"{n_sides} side(s) \u00b7 {diag['line_count']} lines"
    m3.markdown(_h(metric_card("Evidence Coverage", f"{coverage}%", f"{report.get('decided_count',0)}/{report.get('total_count',0)} rules auto-decided", "info" if coverage >= 70 else "warn")), unsafe_allow_html=True)
    m4.markdown(_h(metric_card("Needs Review", str(insufficient), "insufficient-evidence items", "warn" if insufficient else "good")), unsafe_allow_html=True)

    expiry_banner(safety)
    if safety.get("found_on"):
        st.caption("Expiry / date evidence found on: " + ", ".join(f"Side {i}" for i in safety["found_on"]))
    if safety.get("date_evidence"):
        with st.expander("Date evidence (MFG vs EXP association)"):
            st.dataframe(pd.DataFrame(safety["date_evidence"]), hide_index=True)
            if safety.get("chosen_date"):
                st.caption("Chosen expiry: " + str(safety["chosen_date"]))
    allergen_summary_card(ing)
    fssai_facility_card(report.get("fssai"))
    pdf_download_button(scan_report_data(report, diag, active["role"], active.get("ocr_label") or active["ocr_plain"], insp_code),
                        f"compliance_audit_report_{insp_code or 'scan'}", key="scan_pdf")

    tab_names = ["7-Rule verification", "Ingredients & allergens", "OCR preview",
                 "Quality & text height", "Violations"]
    if is_inspector:
        tab_names.append("Officer checklist")
    tabs = st.tabs(tab_names)

    # ---- Tab: rules + package summary -----------------------------------------------------------------
    with tabs[0]:
        left, right = st.columns([1.6, 1])
        with left:
            st.markdown("##### 7 Mandatory Declarations \u2014 and the side each was found on")
            for idx, (name, info) in enumerate(report["checks"].items()):
                head = ui.cluster_heading(idx)
                if head:
                    md(head)
                md(rule_card_html(name, info["rule_ref"], info["passed"], info["extracted_value"], info.get("found_label", ""),
                                  status=info.get("status",""), confidence=info.get("confidence"), reason=info.get("reason",""), i=idx))
        with right:
            st.markdown("##### Package Summary")
            checks = report["checks"]
            rows = [
                ("Product", checks[RULES[0]["name"]]["extracted_value"]),
                ("MRP", checks[RULES[1]["name"]]["extracted_value"]),
                ("Net Quantity", checks[RULES[2]["name"]]["extracted_value"]),
                ("Mfg. / Expiry", checks[RULES[3]["name"]]["extracted_value"]),
                ("Country of Origin", checks[RULES[4]["name"]]["extracted_value"]),
                ("Expiry Status", safety["message"]),
                ("Allergens", ", ".join(ing.get("names") or []) or "None detected"),
                ("Measured Text Height", (f"avg {th['avg_mm']} mm \u00b7 min {th['min_mm']} mm \u00b7 max {th['max_mm']} mm "
                                          f"({th['avg_px']} / {th['min_px']} / {th['max_px']} px)") if th["count"] else "Not measured"),
                ("Rule 8 Legibility", f"{th['status']}"),
                ("Visual Quality", quality["label"]),
            ]
            md('<div class="lm-card"><table class="lm-kv">' +
               "".join(f"<tr><td>{esc(k)}</td><td>{esc(str(v))}</td></tr>" for k, v in rows) + "</table></div>")
            if n_sides > 1:
                st.markdown("##### Declarations per side")
                st.dataframe(pd.DataFrame([{"Side": f"Side {s['side']}", "Lines read": s["lines"],
                                            "Declarations found": f"{s['passed_count']} / {s['total_count']}"}
                                           for s in report["side_scores"]]), hide_index=True)

    # ---- Tab: ingredients & allergens -------------------------------------------------------------------
    with tabs[1]:
        ingredients_detail(ing, key_prefix="inspector_scan")

    # ---- Tab: OCR preview, side by side --------------------------------------------------------------
    with tabs[2]:
        st.caption("Green boxes = printed lines read. Orange boxes = print below the minimum legible height.")
        for start in range(0, n_sides, 3):
            chunk = sides[start:start + 3]
            cols = st.columns(len(chunk))
            for col, s in zip(cols, chunk):
                sq = s["diagnostics"]["quality"]
                with col:
                    n_lines = len(s["lines"])
                    md(f'<div class="lm-sidehead"><b>Side {s["index"]}</b> {badge(sq["label"], quality_tone(sq))} '
                       f'{badge(str(n_lines) + " lines", "neutral")} {badge(s.get("model_used") or "Gemini", "info")}</div>')
                    st.image(s["preview"])
                    with st.expander(f"Recognized text \u2014 Side {s['index']}"):
                        if s["lines"]:
                            for idx, line in enumerate(s["lines"], start=1):
                                st.markdown(f"**{idx}.** `{line}`")
                        else:
                            st.write("No readable text recognized on this side. Try a closer photo or the 'Detailed' scan mode.")
        for tip in quality["tips"]:
            st.info(tip)
        gem = diag.get("gemini") or {}
        if gem.get("fallback_used") and gem.get("errors"):
            st.info("The primary Gemini model failed on at least one side, so the fallback model was used. First error: "
                    + str(gem["errors"][0])[:220])
        pipe = diag.get("pipeline", {})
        st.caption(f"{pipe.get('merged_lines', '-')} printed lines reconstructed from {pipe.get('raw_boxes', '-')} text boxes "
                   f"across {n_sides} side(s).")

    # ---- Tab: diagnostics -------------------------------------------------------------------------------
    with tabs[3]:
        d1, d2 = st.columns(2)
        with d1:
            st.markdown("##### Visual Quality & Surface Diagnostics (worst side)")
            md(f'<div class="lm-card lm-tone-{quality_tone(quality)}">'
               f'<div class="lm-metric-value">{esc(quality["label"])}</div>' +
               "".join(f'<span class="lm-chip">{badge(i, quality_tone(quality))}</span>' for i in quality["issues"]) +
               f'<table class="lm-kv" style="margin-top:.6rem">'
               f'<tr><td>Glare (overexposed pixels)</td><td>{quality["glare_pct"]}%</td></tr>'
               f'<tr><td>Sharpness (Laplacian variance)</td><td>{quality["sharpness"]}</td></tr>'
               f'<tr><td>Contrast (std. deviation)</td><td>{quality["contrast"]}</td></tr>'
               f'<tr><td>Average OCR confidence</td><td>{quality["avg_confidence"]}</td></tr>'
               f'<tr><td>Median text-line tilt</td><td>{quality["tilt_deg"]}\u00b0</td></tr>'
               f'<tr><td>Baseline curvature (deviation / text height)</td><td>{quality["baseline_curvature"]}</td></tr>'
               f'<tr><td>Text-block aspect ratio (info)</td><td>{quality["aspect_ratio"]}</td></tr></table></div>')
            for tip in quality["tips"]:
                st.info(tip)
            if not quality["issues"]:
                st.success("Surface is clear: no glare, blur or curvature problems detected.")
        with d2:
            st.markdown("##### Printed Text Height (Rule 8)")
            md(f'<div class="lm-card lm-tone-{height_tone(th["status"])}">'
               f'<div class="lm-metric-value">{badge(th["status"], height_tone(th["status"]))}</div>'
               f'<div class="lm-metric-sub">{esc(th["message"])}</div>'
               f'<table class="lm-kv" style="margin-top:.6rem">'
               f'<tr><td>Text lines measured</td><td>{th["count"]}</td></tr>'
               f'<tr><td>Average height</td><td>{th["avg_px"]} px \u2248 {th["avg_mm"]} mm</td></tr>'
               f'<tr><td>Minimum height</td><td>{th["min_px"]} px \u2248 {th["min_mm"]} mm</td></tr>'
               f'<tr><td>Maximum height</td><td>{th["max_px"]} px \u2248 {th["max_mm"]} mm</td></tr>'
               f'<tr><td>Required minimum</td><td>{th["min_required_mm"]} mm</td></tr></table></div>')
            st.caption(f"Millimetres are estimated assuming the photographed label is about "
                       f"{th['assumed_label_width_mm']:.0f} mm wide (adjust under 'Advanced'). "
                       "Use a ruler-calibrated photo for enforcement-grade measurement.")
        if n_sides > 1:
            st.markdown("##### Per-side surface diagnosis")
            st.dataframe(pd.DataFrame([{
                "Side": f"Side {s['index']}", "Surface": s["diagnostics"]["quality"]["label"],
                "Lines": len(s["lines"]), "OCR confidence": s["diagnostics"]["quality"]["avg_confidence"],
                "Text height": f"{s['diagnostics']['text_height']['avg_mm']} mm ({s['diagnostics']['text_height']['status']})",
                "Model": s.get("model_used", ""), "Scan time (s)": s["elapsed"]} for s in sides]), hide_index=True)

    # ---- Tab: violations ----------------------------------------------------------------------------------
    with tabs[4]:
        if report.get("violations"):
            st.error(f"{len(report['violations'])} violation(s) detected")
            for v in report["violations"]:
                tone = "bad" if v.get("severity") == "Critical" else "warn"
                md(f'<div class="lm-viol">{badge(v.get("severity","Major"), tone)} <b>{esc(v["rule"])}</b>'
                   f'<div class="lm-metric-sub" style="margin-top:.25rem">{esc(v.get("detail",""))}</div></div>')
        if report.get("review_items"):
            st.warning(f"{len(report['review_items'])} item(s) need manual review (insufficient evidence)")
            for v in report["review_items"]:
                md(f'<div class="lm-rule review"><div class="ic"></div>'
                   f'<div class="main"><div class="nm">{esc(v["rule"])}</div><div class="rf">{esc(v.get("detail",""))}</div></div>'
                   f'<div>{badge("Needs review", "warn")}</div></div>')
        if not report.get("violations") and not report.get("review_items"):
            st.success("No violations detected and no evidence gaps flagged.")
        if n_sides == 1:
            st.info("Tip: a declaration may be printed on another side. Add the back / lid photo as another side and scan again.")
        if not is_inspector and report.get("violations"):
            st.info("Open **Consumer complaints & feedback** to report this product to a Legal Metrology Officer.")

    if is_inspector:
        with tabs[5]:
            st.markdown("##### Manual Verification Checklist")
            render_manual_checklist(insp_code, "scan", st.session_state["inspector_name"])


def render_scanner_module(role_label: str, is_inspector: bool):
    hero("Product scanning and legal metrology verification",
         "Photograph every side of a pack. AI reads English, Hindi and Kannada, audits all 7 mandatory declarations, "
         "flags allergens and checks expiry safety.")
    steps_slot = st.empty()

    with st.expander("Scan settings: language, detail, crop and rotation", expanded=False):
        c1, c2, c3, c4 = st.columns([1.5, 1, 1, 1])
        with c1:
            ocr_mode = st.selectbox("OCR Language Mode", list(LANG_MODES.keys()),
                                    index=list(LANG_MODES.keys()).index(DEFAULT_LANG_MODE),
                                    help="Tells Gemini which scripts to expect. Gemini reads every script it sees (English, Hindi, "
                                         "Kannada ...) verbatim, so no language packs are downloaded.")
        with c2:
            speed_mode = st.selectbox("Scan Detail", list(SPEED_PRESETS.keys()),
                                      index=list(SPEED_PRESETS.keys()).index(DEFAULT_SPEED),
                                      help="Sets the image resolution sent to Gemini and how hard it hunts for faint dates. "
                                           "Fast = quickest / cheapest. Detailed = best for tiny print on curved tubs.")
        with c3:
            zoom_percent = st.slider("Crop Background (%)", 0, 40, 0, step=5,
                                     help="Trims the photo edges. Keep at 0 unless background clutter confuses the scan: "
                                          "anything printed near an edge (MRP, product name) is cut off when you crop.")
        with c4:
            manual_angle = st.slider("Rotation (\u00b0)", -90, 90, 0, step=5)

    # ------------------------- Step 1: add every side ---------------------------------------------------------
    md('<div class="lm-sec" id="lm-step-upload"><span class="n">1</span>Add every side of the product</div>')
    tab_upload, tab_camera = st.tabs(["Upload photos", "Scan with camera"])
    with tab_upload:
        uploads = st.file_uploader(
            "Upload one or more photos of the SAME product (Front label, Back label, Side panel / Lid)",
            type=["jpg", "jpeg", "png", "webp"], accept_multiple_files=True, key="side_uploader",
            help="MRP and expiry are often on the front or lid; ingredients, manufacturer and customer care on the back.")
    with tab_camera:
        st.caption("Use your laptop webcam or phone camera (the browser asks for permission). Capture a side, add it, "
                   "then capture the next side. Camera and uploaded photos can be mixed in one scan.")
        photo = st.camera_input("Capture a side, then add it to the product", key=f"cam_{st.session_state['cam_counter']}")
        queue = st.session_state["camera_queue"]
        if photo is not None:
            if st.button(f"Add this photo as camera side {len(queue) + 1}", type="primary", key="cam_add",
                         disabled=len(queue) >= MAX_SIDES):
                queue.append(photo.getvalue())
                st.session_state["cam_counter"] += 1
                st.rerun()
        if queue:
            st.caption(f"{len(queue)} camera photo(s) in this session")
            qcols = st.columns(min(len(queue), 4))
            for i, data in enumerate(queue):
                with qcols[i % len(qcols)]:
                    st.image(data, caption=f"Camera {i + 1}", width=140)
                    if st.button("Remove", key=f"cam_rm_{i}"):
                        queue.pop(i)
                        st.rerun()
            if st.button("Clear camera session", key="cam_clear"):
                st.session_state["camera_queue"] = []
                st.rerun()

    sides = [("upload", f.getvalue()) for f in (uploads or [])] + [("camera", d) for d in st.session_state["camera_queue"]]
    if len(sides) > MAX_SIDES:
        st.warning(f"Only the first {MAX_SIDES} sides are scanned.")
        sides = sides[:MAX_SIDES]
    n = len(sides)

    with st.expander("Advanced: text-size calibration & per-side rotation"):
        label_width_mm = st.slider(
            "Assumed width of the photographed label (mm)", 30, 250, int(DEFAULT_LABEL_WIDTH_MM), step=5,
            help="A photo has no physical scale. Text height in mm is estimated from this width.")
        offsets = []
        if n > 1:
            st.caption("Extra rotation for individual sides (added to the global Rotation slider).")
            ocols = st.columns(min(n, 3))
            for i in range(n):
                with ocols[i % len(ocols)]:
                    offsets.append(st.slider(f"Side {i + 1} extra rotation (\u00b0)", -90, 90, 0, step=5, key=f"rot_off_{i}"))
    angles = [max(-90, min(90, manual_angle + (offsets[i] if i < len(offsets) else 0))) for i in range(n)]
    zooms = [zoom_percent for _src, _d in sides]

    if n:
        pcols = st.columns(min(n, 6))
        for i, (_src, data) in enumerate(sides):
            with pcols[i % len(pcols)]:
                st.image(data, caption=f"Side {i + 1}", width=130)

    sig = hashlib.md5(b"".join(d for _s, d in sides) + repr(
        (ocr_mode, speed_mode, tuple(zooms), tuple(angles), int(label_width_mm), role_label,
         st.session_state.get("gemini_model_order", DEFAULT_MODEL_ORDER))).encode()).hexdigest()
    active = st.session_state.get("active_scan")
    fresh = bool(active) and active["sig"] == sig and active["role"] == role_label

    # ------------------------- Step 2: run ---------------------------------------------------------------------
    md('<div class="lm-sec" id="lm-step-scan"><span class="n">2</span>Run the AI scan</div>')
    b1, b2 = st.columns([1.4, 2.6])
    gemini_ready, gemini_msg = gemini_status()
    if not gemini_ready:
        st.error(gemini_msg)
    run_clicked = b1.button(f"Run AI scan ({n} side{'s' if n != 1 else ''})", type="primary",
                            disabled=(n == 0 or not gemini_ready), key="run_scan_btn")
    if n == 0:
        b2.caption("Add at least one photo to enable the scan.")
    elif fresh:
        b2.caption("This exact set of photos is already scanned. Results are below.")
    else:
        b2.caption(f"Ready: {n} side(s) \u00b7 {plain_mode_name(ocr_mode)} \u00b7 {speed_mode} \u00b7 Gemini Vision")

    if run_clicked and n and not fresh:
        steps_slot.markdown(_h(stepper(2)), unsafe_allow_html=True)       # step 2 is visibly 'active' while scanning
        try:
            active = run_full_scan(sides, angles, zooms, ocr_mode, speed_mode, label_width_mm, role_label, sig)
        except GeminiOCRError as exc:
            st.error("Gemini could not read the photo(s): " + str(exc)[:600]
                     + "  \u2014 check your API key / quota, or swap the model order in the sidebar.")
            active = st.session_state.get("active_scan")
        else:
            st.session_state["active_scan"] = active
            fresh = True
        finally:
            _draw_header()                                                # status pill reflects the new scan (or the failure)

    # ------------------------- Step 3: results -----------------------------------------------------------------
    if active is None:
        steps_slot.markdown(_h(stepper(2 if n else 1)), unsafe_allow_html=True)
        md('<div class="lm-card lm-tone-info"><b>How it works</b><br>1) Add the front, back and side/lid photos of one product '
           '\u2192 2) AI reads every line in English, Hindi and Kannada \u2192 3) The 7 Rule 6 declarations (with the side each '
           'was found on), ingredients & allergens, text size, glare / blur and expiry are checked together \u2192 download a PDF '
           'audit certificate. Every scan is saved in <b>Scan history</b>.</div>')
        return

    steps_slot.markdown(_h(stepper(3 if fresh else 2)), unsafe_allow_html=True)
    md('<div class="lm-sec" id="lm-step-report"><span class="n">3</span>Report, allergens &amp; PDF</div>')
    if n and not fresh:
        st.info("Photos or settings changed since this report. Press **Run AI Scan** to refresh it.")
    elif n == 0:
        cc1, cc2 = st.columns([2.6, 1])
        cc1.caption("Showing your last scan. Add new photos above to scan another product.")
        if cc2.button("Start a new scan", key="new_scan_btn"):
            st.session_state["active_scan"] = None
            st.rerun()
    render_scan_results(active, is_inspector)


# ==============================================================================
# SCAN HISTORY VAULT
# ==============================================================================

def _history_ingredient_text(insp: dict) -> str:
    """Ingredient text for filtering older scans whose flat column is empty but diagnostics are stored."""
    text = str(insp.get("ingredients_text") or "")
    if not text.strip():
        ing = parse_inspection_ingredients(insp)
        parts = [str(ing.get("text") or ""), ", ".join(ing.get("names") or [])]
        text = "; ".join(p for p in parts if p.strip())
    return text


def _history_card(insp: dict, i: int = 0, ingredient_query: str = "") -> str:
    import os
    path = insp.get("preview_image_path") or ""
    uri = ""
    if path and os.path.isfile(path):
        uri = _thumb_uri(path, os.path.getmtime(path))
    img = f'<img class="img" src="{uri}" alt="scan thumbnail"/>' if uri else '<div class="ph"></div>'
    exp = insp.get("expiry_status") or "UNKNOWN"
    exp_badge = badge({"SAFE": "Not expired", "EXPIRED": "EXPIRED"}.get(exp, "Expiry unknown"),
                      {"SAFE": "good", "EXPIRED": "bad"}.get(exp, "warn"))
    allergens = [a.strip() for a in (insp.get("allergens_text") or "").split(",") if a.strip()]
    chips = "".join(
        f'<span class="lm-allergen" style="font-size:.72rem;padding:.12rem .5rem">'
        f'{highlight_html(a, ingredient_query) if ingredient_query else esc(a)}</span>' for a in allergens[:4])
    if len(allergens) > 4:
        chips += f'<span class="lm-allergen none" style="font-size:.72rem;padding:.12rem .5rem">+{len(allergens) - 4}</span>'
    match = ""
    if (ingredient_query or "").strip():
        snippet = ingredient_snippet(_history_ingredient_text(insp), ingredient_query, width=120)
        if snippet:
            match = (f'<div class="lm-hmatch"><b>Ingredient match:</b> '
                     f'{highlight_html(snippet, ingredient_query)}</div>')
    status = insp.get("compliance_status") or "-"
    sides = int(insp.get("image_count") or 1)
    return (f'<div class="lm-hcard" {ui.stagger_style(i)}>{img}<div class="body"><div class="ttl">{esc(insp.get("product_name") or "Unidentified product")}</div>'
            f'<div class="meta">{esc(insp.get("inspection_code"))} \u00b7 {esc(insp.get("timestamp"))} \u00b7 {sides} side{"s" if sides != 1 else ""}</div>'
            f'<div>{badge(status, status_tone(status))} {badge(str(insp.get("score") or 0) + "%", "info")} {exp_badge}</div>'
            f'<div style="margin-top:.4rem">{chips}</div>{match}</div></div>')


def render_history_detail(code: str, is_inspector: bool):
    insp = get_inspection(code)
    if not insp:
        st.warning("That scan could not be found.")
        st.session_state["history_selected"] = ""
        return
    top_a, top_b = st.columns([1.4, 4.6])
    with top_a:
        if st.button("← Back to all scans", key="hist_back"):
            st.session_state["history_selected"] = ""
            st.rerun()
    with top_b:
        if st.button("Delete this scan", key=f"hist_detail_del_{insp['inspection_code']}"):
            st.session_state[f"confirm_detail_del_{insp['inspection_code']}"] = True
    if st.session_state.get(f"confirm_detail_del_{insp['inspection_code']}"):
        st.warning("Delete this scan from history? This cannot be undone.")
        d1, d2, _ = st.columns([1,1,4])
        with d1:
            if st.button("Yes, delete", key=f"hist_detail_del_yes_{insp['inspection_code']}", type="primary"):
                delete_inspection(insp["inspection_code"])
                st.session_state["history_selected"] = ""
                st.session_state.pop(f"confirm_detail_del_{insp['inspection_code']}", None)
                st.toast(f"Deleted {insp['inspection_code']}")
                st.rerun()
        with d2:
            if st.button("Cancel", key=f"hist_detail_del_no_{insp['inspection_code']}"):
                st.session_state[f"confirm_detail_del_{insp['inspection_code']}"] = False
                st.rerun()

    safety, ing = parse_inspection_safety(insp), parse_inspection_ingredients(insp)
    items = parse_inspection_checks(insp)
    diag = _safe_loads(insp.get("diagnostics_json"), {})
    status = insp.get("compliance_status") or "-"

    left, right = st.columns([1, 2])
    with left:
        thumb = get_thumbnail_bytes(insp.get("preview_image_path"))
        if thumb:
            st.image(thumb, caption=f"{insp.get('image_count') or 1} side(s) scanned \u00b7 first photo shown")
        else:
            md('<div class="lm-card" style="text-align:center;font-size:2.4rem"><div class="lm-metric-sub">No thumbnail saved (older scan)</div></div>')
        md(f'<div class="lm-card lm-tone-{status_tone(status)}" style="text-align:center">'
           f'{score_ring(float(insp.get("score") or 0), "Score")}'
           f'<div>{badge(status, status_tone(status))}</div></div>')
    with right:
        md(f'<div class="lm-card lm-tone-info"><div class="lm-metric-label">Inspection {esc(code)}</div>'
           f'<div class="lm-metric-value">{esc(insp.get("product_name") or "Unidentified product")}</div>'
           f'<div class="lm-metric-sub">Scanned {esc(insp.get("timestamp"))} by {esc(insp.get("scanned_by"))}</div>'
           f'<table class="lm-kv" style="margin-top:.5rem"><tr><td>MRP</td><td>{esc(insp.get("mrp"))}</td></tr>'
           f'<tr><td>Net quantity</td><td>{esc(insp.get("net_qty"))}</td></tr>'
           f'<tr><td>Visual quality</td><td>{esc(insp.get("visual_quality") or "Not recorded")}</td></tr>'
           f'<tr><td>OCR mode</td><td>{esc(diag.get("ocr_mode") or "Not recorded")}</td></tr></table></div>')
        expiry_banner(safety)
        pdf_download_button(inspection_report_data(insp), f"compliance_audit_report_{code}", key=f"hist_pdf_{code}")

    t1, t2, t3 = st.tabs(["7-Rule breakdown", "Ingredients & allergens", "Violations & review"])
    with t1:
        for idx, it in enumerate(items):
            passed, value = it["ocr_passed"], it["ocr_value"]
            if insp.get("manual_verified") and it["manual"] is not None:
                passed = bool(it["manual"])
            head = ui.cluster_heading(idx)
            if head:
                md(head)
            md(rule_card_html(it["name"], it["ref"], passed, value, it.get("found_label", ""), i=idx))
        if insp.get("manual_verified"):
            st.caption(f"Manually verified by {insp.get('manual_verified_by')} on {insp.get('manual_verified_at')}.")
    with t2:
        ingredients_detail(ing, query=st.session_state.get("hist_ing_q", ""), key_prefix="history_detail")
        fssai_facility_card(parse_inspection_fssai(insp))
    with t3:
        summary = insp.get("violations_summary") or "None"
        if summary != "None":
            for part in summary.split("; "):
                md(f'<div class="lm-viol"><b>{esc(part)}</b></div>')
        else:
            st.success("No statutory violations were recorded for this scan.")
        if is_inspector:
            st.caption(f"Review status: {insp.get('inspector_status')} \u00b7 Notes: {insp.get('inspector_notes') or '-'}. "
                       "Use Inspector monitoring to verify declarations manually or record an enforcement decision.")


def render_history_page(is_inspector: bool):
    hero("Scan history vault",
         "Every product you have tested, saved with its thumbnail, 7-rule breakdown, ingredients, allergens and expiry status. "
         "Re-download any PDF Audit Certificate in one click.")
    selected = st.session_state.get("history_selected") or ""
    if selected:
        render_history_detail(selected, is_inspector)
        return

    f1, f2, f3, f4 = st.columns([2, 1.1, 1.1, 1.3])
    query = f1.text_input("Search", placeholder="Product, ID, price, date, ingredient, allergen\u2026", key="hist_q")
    compliance = f2.selectbox("Compliance", ["All", "Compliant", "Non-Compliant"], key="hist_c")
    expiry = f3.selectbox("Expiry", ["All", "SAFE", "EXPIRED", "UNKNOWN"], key="hist_e",
                          format_func=lambda v: {"SAFE": "Not expired", "EXPIRED": "Expired", "UNKNOWN": "Unknown"}.get(v, v))
    allergen = f4.selectbox("Allergen", ["All", "Any allergen", "No allergens detected"] + ALLERGEN_NAMES, key="hist_a")
    i1, i2 = st.columns([2.4, 1.6])
    ingredient_query = i1.text_input(
        "Ingredient filter",
        placeholder="e.g. palm oil - filters scans and highlights matching ingredients",
        key="hist_ing_q",
        help="Filters by the saved ingredient list and highlights exact or resembling ingredient words on each card.",
    )
    if (ingredient_query or "").strip():
        i2.caption("Matching words are highlighted in yellow.")
    g1, g2, g3 = st.columns([1.2, 1.2, 2])
    sort = g1.selectbox("Sort by", HISTORY_SORTS, key="hist_s")
    only_session = g2.checkbox("Only this session", value=False, key="hist_sess",
                               help="Show only scans made since you opened the app in this browser tab.")
    use_dates = g3.checkbox("Filter by date", value=False, key="hist_dates")
    date_from = date_to = None
    if use_dates:
        picked = st.date_input("Date range", value=(datetime.date.today() - datetime.timedelta(days=30), datetime.date.today()),
                               key="hist_range")
        if isinstance(picked, (tuple, list)) and len(picked) == 2:
            date_from, date_to = picked[0].isoformat(), picked[1].isoformat()

    everything = search_scan_history(include_inspector=is_inspector)
    _hist_kw = dict(include_inspector=is_inspector,
                    only_codes=st.session_state["session_scan_codes"] if only_session else None, sort=sort)
    rows = search_scan_history(query, compliance, expiry, allergen, date_from=date_from, date_to=date_to, **_hist_kw)
    if not rows and (query or "").strip():
        # Postel's law: if the typed text finds nothing, try the usual alternative spellings of an ID, date or price
        for alt in ui.history_query_fallbacks(query):
            if "date_from" in alt and (date_from or date_to):
                continue                                    # an explicit date filter always wins
            rows = search_scan_history(alt["query"], compliance, expiry, allergen,
                                       date_from=alt.get("date_from", date_from), date_to=alt.get("date_to", date_to),
                                       **_hist_kw)
            if rows:
                st.caption(f"No exact match for \u201c{query}\u201d, so the closest interpretation is shown.")
                break
    if (ingredient_query or "").strip():
        rows = [r for r in rows if ingredient_text_matches(_history_ingredient_text(r), ingredient_query)]

    total = len(everything)
    k1, k2, k3, k4 = st.columns(4)
    k1.markdown(_h(metric_card("Products tested", total, "in your vault", "info")), unsafe_allow_html=True)
    k2.markdown(_h(metric_card("Compliant", sum(1 for r in everything if r["compliance_status"] == "Compliant"), "", "good")),
                unsafe_allow_html=True)
    k3.markdown(_h(metric_card("Non-compliant", sum(1 for r in everything if r["compliance_status"] == "Non-Compliant"), "", "bad")),
                unsafe_allow_html=True)
    k4.markdown(_h(metric_card("With allergens", sum(1 for r in everything if (r.get("allergens_text") or "").strip()), "",
                               "warn")), unsafe_allow_html=True)

    if not total:
        st.info("Your vault is empty. Scan a product and it will appear here automatically.")
        return
    if not rows:
        st.info("No scans match these filters.")
        return
    if not is_inspector:
        st.caption("Showing scans made as a Consumer on this portal.")

    st.caption(f"{len(rows)} scan(s) match")
    limit = st.session_state["history_limit"]
    for start in range(0, min(len(rows), limit), 3):
        chunk = rows[start:min(start + 3, limit)]
        cols = st.columns(3)
        for j, (col, insp) in enumerate(zip(cols, chunk)):
            with col:
                md(_history_card(insp, start + j, ingredient_query))
                b1, b2 = st.columns([2, 1])
                with b1:
                    if st.button("Open report and PDF", key=f"hist_open_{insp['inspection_code']}", width="stretch"):
                        st.session_state["history_selected"] = insp["inspection_code"]
                        st.rerun()
                with b2:
                    confirm = st.session_state.get(f"confirm_del_{insp['inspection_code']}", False)
                    if not confirm:
                        if st.button("Delete", key=f"hist_del_{insp['inspection_code']}", width="stretch"):
                            st.session_state[f"confirm_del_{insp['inspection_code']}"] = True
                            st.rerun()
                    else:
                        if st.button("Confirm", key=f"hist_delc_{insp['inspection_code']}", type="primary", width="stretch"):
                            delete_inspection(insp["inspection_code"])
                            st.session_state.pop(f"confirm_del_{insp['inspection_code']}", None)
                            if st.session_state.get("history_selected") == insp["inspection_code"]:
                                st.session_state["history_selected"] = ""
                            st.toast(f"Deleted {insp['inspection_code']}")
                            st.rerun()
                if st.session_state.get(f"confirm_del_{insp['inspection_code']}", False):
                    if st.button("Cancel delete", key=f"hist_delx_{insp['inspection_code']}", width="stretch"):
                        st.session_state[f"confirm_del_{insp['inspection_code']}"] = False
                        st.rerun()
    if len(rows) > limit and st.button(f"Show more ({len(rows) - limit} remaining)", key="hist_more"):
        st.session_state["history_limit"] += 12
        st.rerun()




# ==============================================================================
# VIEW 1: PRODUCT SCANNER
# ==============================================================================
if selected_page in ("Product scanner & report", "Field surveillance scanner"):
    authed = st.session_state["inspector_authenticated"]
    render_scanner_module(st.session_state["inspector_name"] if authed else "Consumer", is_inspector=authed)


# ==============================================================================
# VIEW 1b: SCAN HISTORY VAULT
# ==============================================================================
elif selected_page == PAGE_HISTORY:
    render_history_page(st.session_state["inspector_authenticated"])


# ==============================================================================
# VIEW 2: CONSUMER COMPLAINTS, TRACKING & FEEDBACK
# ==============================================================================
elif selected_page == "Consumer complaints & feedback":
    hero("Consumer grievance, tracking and feedback",
         "Report non-compliant packaged goods to Legal Metrology Officers and track resolution status.")
    t_submit, t_track, t_feedback = st.tabs(["Submit complaint", "Track complaint status",
                                             "Portal feedback"])

    with t_submit:
        last_rep = st.session_state.get("last_scan_report")
        default_prod = last_rep["checks"][RULES[0]["name"]]["extracted_value"] if last_rep else ""
        if default_prod == "Not Found":
            default_prod = ""
        default_desc = ("; ".join(v["detail"] for v in last_rep["violations"])
                        if (last_rep and last_rep["violations"]) else "")
        if last_rep:
            st.info("Details from your most recent scan have been pre-filled.")
        with st.form("consumer_complaint_form"):
            a, b = st.columns(2)
            with a:
                c_name = st.text_input("Your Full Name *")
                c_contact = st.text_input("Phone Number or Email *")
                prod_name = st.text_input("Product Name *", value=default_prod)
            with b:
                seller_brand = st.text_input("Store / E-Commerce Platform / Brand Name *")
                viol_type = st.selectbox("Primary Violation Category", [
                    "Missing or Overwritten MRP", "Expired Product Sold on Shelf",
                    "Missing Country of Origin (Imported Goods)", "Missing Net Weight / Quantity",
                    "Missing Mfg. / Expiry Date", "Missing Consumer Care Contact",
                    "Other Legal Metrology Violation"])
            desc = st.text_area("Violation Details & Store Location *", value=default_desc)

            st.markdown("##### Photo evidence (recommended)")
            scan_img = st.session_state.get("last_scan_image")
            use_scan = False
            if scan_img:
                ev_a, ev_b = st.columns([1, 2])
                with ev_a:
                    st.image(scan_img, caption="Label you just scanned", width=200)
                with ev_b:
                    use_scan = st.checkbox("Attach the label image I just scanned as evidence", value=True)
            evidence_file = st.file_uploader("Or upload a photo of the non-compliant label (JPG / PNG / WEBP)",
                                             type=["jpg", "jpeg", "png", "webp"], key="complaint_evidence_upload")

            if st.form_submit_button("Submit Official Complaint", type="primary"):
                if c_name and c_contact and prod_name and seller_brand and desc:
                    evidence_bytes = (evidence_file.getvalue() if evidence_file is not None
                                      else (scan_img if use_scan else None))
                    try:
                        comp_id = submit_complaint(c_name, c_contact, prod_name, seller_brand, viol_type, desc,
                                                   evidence_bytes)
                        st.success(f"Complaint registered! Your tracking ID is **{comp_id}**."
                                   + (" Your photo evidence was attached for the inspector." if evidence_bytes else ""))
                        st.info("Save this ID to follow inspector updates in the 'Track Complaint Status' tab.")
                    except ValueError as exc:
                        st.error(f"Could not attach the image: {exc}")
                else:
                    st.error("Please fill in all required fields marked with *.")

    with t_track:
        search_id = st.text_input("Enter Complaint Tracking ID (e.g., CMP-1001)",
                                  placeholder="CMP-1001, cmp 1001 or just 1001 (your phone / e-mail also works)")
        if search_id:
            record = get_complaint_by_id(ui.normalize_complaint_id(search_id)) or get_complaint_by_id(search_id)
            matches = [record] if record else ui.find_complaints_by_contact(search_id, get_all_complaints())[:3]
            for record in matches:
                md(f'<div class="lm-card lm-tone-{status_tone(record["status"])}">'
                   f'<div class="lm-metric-label">Complaint {esc(record["complaint_id"])}</div>'
                   f'<div class="lm-metric-value">{badge(record["status"], status_tone(record["status"]))}</div>'
                   f'<table class="lm-kv" style="margin-top:.5rem">'
                   f'<tr><td>Product</td><td>{esc(record["product_name"])}</td></tr>'
                   f'<tr><td>Seller / Brand</td><td>{esc(record["seller_brand"])}</td></tr>'
                   f'<tr><td>Violation</td><td>{esc(record["violation_type"])}</td></tr>'
                   f'<tr><td>Submitted On</td><td>{esc(record["timestamp"])}</td></tr>'
                   f'<tr><td>Inspector Remarks</td><td>{esc(record["inspector_remarks"])}</td></tr></table></div>')
                own_evidence = get_evidence_bytes(record.get("evidence_path"))
                if own_evidence:
                    st.image(own_evidence, caption="Photo evidence submitted with this complaint", width=320)
            if not matches:
                st.warning("No complaint found with that ID. Please check and try again.")
        st.markdown("##### Recent Public Complaint Registry")
        all_c = get_all_complaints()
        if all_c:
            st.dataframe(pd.DataFrame([{
                "Complaint ID": c["complaint_id"], "Product": c["product_name"], "Violation": c["violation_type"],
                "Status": c["status"], "Inspector Remarks": c["inspector_remarks"]} for c in all_c]),
                hide_index=True)

    with t_feedback:
        with st.form("consumer_feedback_form"):
            f_name = st.text_input("Your Name", value="Consumer")
            f_rating = st.slider("Rate Your Experience (1 = Poor, 5 = Excellent)", 1, 5, 5)
            f_cat = st.selectbox("Feedback Topic", ["Scanner Accuracy", "Ease of Use", "Complaint Process",
                                                    "Feature Suggestion"])
            f_comments = st.text_area("Your Comments")
            if st.form_submit_button("Submit Feedback", type="primary"):
                if f_comments.strip():
                    submit_feedback(f_name, f_rating, f_cat, f_comments)
                    st.success("Thank you! Your feedback has been recorded.")
                else:
                    st.error("Please enter a comment before submitting.")


# ==============================================================================
# VIEW 3: INSPECTOR DASHBOARD
# ==============================================================================
elif selected_page == "Inspector dashboard":
    hero("Legal metrology inspector dashboard",
         "Live surveillance overview of scanned commodities, compliance violations and open consumer grievances.")
    inspections = get_all_inspections()
    complaints = get_all_complaints()

    total = len(inspections)
    non_comp = sum(1 for i in inspections if i["compliance_status"] == "Non-Compliant")
    comp = total - non_comp
    open_complaints = sum(1 for c in complaints if c["status"] != "Resolved")
    verified = sum(1 for i in inspections if i.get("manual_verified"))
    pending_review = sum(1 for i in inspections if needs_manual_review(i))
    rate = round(comp / total * 100, 1) if total else 0.0

    m1, m2, m3, m4 = st.columns(4)
    m1.markdown(metric_card("Total Inspection Count", total, "all scans logged", "info"), unsafe_allow_html=True)
    m2.markdown(metric_card("Non-Compliant Products", non_comp, "action may be required", "bad"), unsafe_allow_html=True)
    m3.markdown(metric_card("Compliant Products", comp, f"{rate}% compliance rate", "good", pct=rate),
                unsafe_allow_html=True)
    m4.markdown(metric_card("Open Complaints", open_complaints, "awaiting resolution", "warn"), unsafe_allow_html=True)
    n1, n2 = st.columns(2)
    n1.markdown(metric_card("Manually Verified Inspections", verified, "officer checklist completed", "info"),
                unsafe_allow_html=True)
    n2.markdown(metric_card("Needs Manual Review", pending_review, "missing fields or poor image quality", "warn"),
                unsafe_allow_html=True)

    col_chart, col_recent = st.columns([1, 1.5])
    with col_chart:
        st.subheader("Compliance Breakdown")
        if total:
            st.bar_chart(pd.DataFrame({"Inspections": [comp, non_comp]}, index=["Compliant", "Non-Compliant"]))
        else:
            st.info("Scan products in the Field surveillance scanner to populate live analytics.")
    with col_recent:
        st.subheader("Recent Non-Compliant Detections")
        recent = [i for i in inspections if i["compliance_status"] == "Non-Compliant"][:5]
        if recent:
            for i in recent:
                md(f'<div class="lm-viol"><b>{esc(i["inspection_code"])}</b> \u00b7 {esc(i["product_name"] or "Unidentified")} '
                   f'{badge(str(i["score"]) + "%", "bad")}'
                   f'<div class="lm-metric-sub" style="margin-top:.25rem">{esc(i["violations_summary"] or "")}</div></div>')
        else:
            st.success("No non-compliant products logged yet.")


# ==============================================================================
# VIEW 4: INSPECTOR MONITORING
# ==============================================================================
elif selected_page == "Inspector monitoring":
    hero("Inspector monitoring and enforcement console",
         "Review scan logs, manually verify label declarations, adjudicate complaints and monitor public feedback.")
    tab_insp, tab_comp, tab_fb = st.tabs(["Inspection review", "Complaint handling",
                                          "Consumer feedback"])

    # ---- Tab 1: Inspection Review -------------------------------------------------
    with tab_insp:
        inspections = get_all_inspections()
        if not inspections:
            st.info("No product inspections recorded yet. Use the Field surveillance scanner to scan a package.")
        else:
            f1, f2, f3 = st.columns([1.2, 1.4, 1.2])
            with f1:
                filter_opt = st.selectbox("Filter", ["All Inspections", "Non-Compliant Only", "Compliant Only"])
            with f2:
                search = st.text_input("Search ID / product / scanner", placeholder="e.g. INSP-101 or cream")
            with f3:
                only_review = st.checkbox("Only records needing manual review", value=False)

            filtered = inspections
            if filter_opt == "Non-Compliant Only":
                filtered = [i for i in filtered if i["compliance_status"] == "Non-Compliant"]
            elif filter_opt == "Compliant Only":
                filtered = [i for i in filtered if i["compliance_status"] == "Compliant"]
            if search.strip():
                needle = search.strip().lower()
                filtered = [i for i in filtered if needle in " ".join(
                    str(i.get(k) or "") for k in ("inspection_code", "product_name", "scanned_by")).lower()]
            if only_review:
                filtered = [i for i in filtered if needs_manual_review(i)]

            st.dataframe(pd.DataFrame([{
                "Inspection ID": i["inspection_code"], "Time": i["timestamp"], "Scanned By": i["scanned_by"],
                "Product": i["product_name"], "Status": i["compliance_status"], "Score": float(i["score"] or 0),
                "Expiry": i["expiry_status"], "Visual Quality": i.get("visual_quality") or "-",
                "Manual Check": ("Verified" if i.get("manual_verified") else
                                 ("Needs review" if needs_manual_review(i) else "\u2014")),
                "Review Status": i["inspector_status"], "Notes": i["inspector_notes"],
            } for i in filtered]), hide_index=True, column_config={
                "Score": st.column_config.ProgressColumn("Score", min_value=0, max_value=100, format="%.0f%%")})

            if filtered:
                st.markdown("---")
                st.markdown("### Manual verification checklist")
                by_code = {i["inspection_code"]: i for i in filtered}

                def _label(code):
                    rec = by_code[code]
                    flag = " \u00b7 needs review" if needs_manual_review(rec) else ""
                    return f"{code} \u00b7 {rec['product_name']} \u00b7 {rec['compliance_status']}{flag}"

                sel_code = st.selectbox("Select inspection to verify", list(by_code.keys()), format_func=_label)
                render_manual_checklist(sel_code, "rev", st.session_state["inspector_name"])
                pdf_download_button(inspection_report_data(get_inspection(sel_code)),
                                    f"compliance_audit_report_{sel_code}", key=f"rev_pdf_{sel_code}")

                st.markdown("---")
                st.markdown("### Enforcement decision")
                all_codes = [i["inspection_code"] for i in inspections]
                with st.form("review_inspection_form"):
                    dec_code = st.selectbox("Select Inspection ID", all_codes,
                                            index=all_codes.index(sel_code) if sel_code in all_codes else 0)
                    new_status = st.selectbox("Enforcement Action", [
                        "Verified Compliant", "Notice Issued to Manufacturer",
                        "Seizure / Market Recall Recommended", "Pending Review"])
                    rev_notes = st.text_input("Officer Review Remarks")
                    if st.form_submit_button("Save Inspection Decision", type="primary"):
                        update_inspection_review(dec_code, new_status, rev_notes)
                        set_flash("success", f"Updated {dec_code} successfully!")
                        st.rerun()
            else:
                st.info("No inspections match the current filters.")

    # ---- Tab 2: Complaint Handling (case review panel with photo evidence) ------------
    with tab_comp:
        complaints = get_all_complaints()
        open_n = sum(1 for c in complaints if c["status"] != "Resolved")
        with_ev = sum(1 for c in complaints if c.get("evidence_path"))
        k1, k2, k3 = st.columns(3)
        k1.markdown(metric_card("Total Complaints", len(complaints), "", "info"), unsafe_allow_html=True)
        k2.markdown(metric_card("Awaiting Resolution", open_n, "", "warn"), unsafe_allow_html=True)
        k3.markdown(metric_card("With Photo Evidence", with_ev, "", "good"), unsafe_allow_html=True)
        st.dataframe(pd.DataFrame([{
            "Complaint ID": c["complaint_id"], "Consumer": c["consumer_name"], "Product": c["product_name"],
            "Seller/Brand": c["seller_brand"], "Violation": c["violation_type"], "Status": c["status"],
            "Evidence": "Photo" if c.get("evidence_path") else "\u2014",
            "Remarks": c["inspector_remarks"]} for c in complaints]), hide_index=True)

        if complaints:
            st.markdown("---")
            st.markdown("### Case review panel")
            by_id = {c["complaint_id"]: c for c in complaints}

            def _complaint_label(cid):
                rec = by_id[cid]
                return f"{cid} \u00b7 {rec['product_name']} \u00b7 {rec['status']}" + (
                    " \u00b7 Photo" if rec.get("evidence_path") else "")

            sel_cid = st.selectbox("Select complaint to review", list(by_id.keys()), format_func=_complaint_label)
            case = by_id[sel_cid]
            left, right = st.columns([1.2, 1])
            with left:
                md(f'<div class="lm-card lm-tone-{status_tone(case["status"])}">'
                   f'<div class="lm-metric-label">Complaint {esc(case["complaint_id"])}</div>'
                   f'<div class="lm-metric-value">{esc(case["product_name"])}</div>'
                   f'<div>{badge(case["status"], status_tone(case["status"]))}</div>'
                   f'<table class="lm-kv" style="margin-top:.6rem">'
                   f'<tr><td>Consumer</td><td>{esc(case["consumer_name"])} ({esc(case["contact"])})</td></tr>'
                   f'<tr><td>Seller / Brand</td><td>{esc(case["seller_brand"])}</td></tr>'
                   f'<tr><td>Violation category</td><td>{esc(case["violation_type"])}</td></tr>'
                   f'<tr><td>Submitted</td><td>{esc(case["timestamp"])}</td></tr>'
                   f'<tr><td>Description</td><td>{esc(case["description"])}</td></tr>'
                   f'<tr><td>Current remarks</td><td>{esc(case["inspector_remarks"])}</td></tr></table></div>')
            with right:
                st.markdown("##### Consumer's photo evidence")
                evidence = get_evidence_bytes(case.get("evidence_path"))
                if evidence:
                    st.image(evidence, caption=f"Evidence for {case['complaint_id']} - inspect the label before deciding")
                elif case.get("evidence_path"):
                    st.warning("An evidence file was recorded but could not be found on disk (evidence_uploads/).")
                else:
                    st.info("The consumer did not attach photo evidence to this complaint.")

            statuses = ["Open", "Under Investigation", "Notice Issued", "Resolved"]
            default_remarks = case["inspector_remarks"] if case["inspector_remarks"] != "Awaiting Legal Metrology Officer review." else ""
            with st.form(f"handle_complaint_form_{sel_cid}"):
                new_cstatus = st.selectbox("Update Case Status", statuses,
                                           index=statuses.index(case["status"]) if case["status"] in statuses else 0)
                remarks = st.text_area("Official Inspector Remarks (Visible to Consumer)", value=default_remarks)
                if st.form_submit_button("Update Complaint Record", type="primary"):
                    update_complaint_status(sel_cid, new_cstatus, remarks)
                    set_flash("success", f"Complaint {sel_cid} updated to '{new_cstatus}'.")
                    st.rerun()

    # ---- Tab 3: Feedback ---------------------------------------------------------------
    with tab_fb:
        fb_list = get_all_feedback()
        if fb_list:
            avg = sum(f["rating"] for f in fb_list) / len(fb_list)
            st.markdown(metric_card("Average Rating", f"{avg:.1f} / 5", f"{len(fb_list)} responses", "info",
                                    pct=avg / 5 * 100), unsafe_allow_html=True)
            st.dataframe(pd.DataFrame([{
                "Date": f["timestamp"], "User": f["user_name"], "Rating": f"{f['rating']} / 5",
                "Category": f["category"], "Comments": f["comments"]} for f in fb_list]), hide_index=True)
        else:
            st.info("No feedback entries submitted yet.")


# ==============================================================================
# VIEW 5: GUIDELINES & SURVEILLANCE SOP
# ==============================================================================
elif selected_page in ("Legal metrology guidelines", "Guidelines & surveillance SOP"):
    hero("Legal metrology guidelines and field surveillance SOP",
         "Statutory framework under the Legal Metrology Act, 2009 & Packaged Commodities Rules, 2011.")
    g1, g2, g3 = st.tabs(["7 mandatory declarations (Rule 6)",
                          "E-commerce and labelling standards",
                          "Field surveillance and penalty SOP"])
    with g1:
        st.subheader("Mandatory Declarations on Every Pre-Packaged Commodity")
        decl = [
            ("Rule 6(1)(a)", "Manufacturer / Packer / Importer", "Complete name and registered address of the manufacturer, packer, or importer."),
            ("Rule 6(1)(b)", "Generic / Common Name", "Clear common or generic name of the commodity contained in the package."),
            ("Rule 6(1)(c)", "Net Quantity", "Exact net weight, volume, or count in standard metric units (g, kg, ml, L, N)."),
            ("Rule 6(1)(d)", "Month & Year of Mfg. / Expiry", "Month and year of manufacture/packing, plus 'Best Before' or 'Use By' date."),
            ("Rule 6(1)(e)", "Maximum Retail Price (MRP)", "Retail sale price in INR formatted as 'MRP Rs./\u20b9 __ (inclusive of all taxes)'."),
            ("Rule 6(2)", "Consumer Care Details", "Name, address, telephone number, and email address for consumer complaints."),
            ("Rule 6(11)", "Country of Origin", "Mandatory declaration of Country of Origin (e.g., 'Made in India') for all goods."),
        ]
        md('<div class="lm-grid">' + "".join(
            f'<div class="lm-card lm-tone-info"><div class="lm-metric-label">{esc(r)}</div>'
            f'<div style="font-weight:800;margin:.2rem 0">{esc(n)}</div>'
            f'<div class="lm-metric-sub">{esc(d)}</div></div>' for r, n, d in decl) + '</div>')
    with g2:
        st.subheader("Display, Language & E-Commerce Compliance Guidelines")
        st.markdown("""
- **Permitted Languages (Rule 9):** All mandatory declarations must be printed in **English** or **Hindi (Devanagari script)**. The scanner can also read Kannada text printed alongside and uses it as supporting evidence.
- **Multi-Side Packs:** Declarations may be split across the front, back and lid. The Product Scanner reads every side you add and judges the pack on the combined text.
- **Allergen Labelling (FSSAI):** The scanner highlights 14 major food allergens (peanuts, tree nuts, milk, soy, wheat / gluten, eggs, fish, crustacean shellfish, sesame, mustard, celery, lupin, molluscs, sulphites) found in the ingredient list as a screening aid, not a substitute for reading the pack.
- **Principal Display Panel (Rule 7):** Declarations must be prominent, legible, and contrast clearly against the packaging background.
- **Legibility / Minimum Size (Rule 8):** Characters must meet the prescribed minimum height; the scanner estimates measured text height as a screening aid.
- **No Over-Stickering of MRP (Rule 18):** No retail dealer or manufacturer may alter, smudge, or paste a higher MRP sticker over the original printed price.
- **E-Commerce Listings (Rule 6(10)):** Every e-commerce marketplace must display all 7 mandatory declarations on the digital product listing page prior to purchase.
""")
    with g3:
        st.subheader("Field Surveillance & Enforcement Protocol")
        st.markdown("""
1. **Retail & Warehouse Audit:** Inspectors conduct periodic and complaint-driven checks across supermarkets, Kirana stores, dark stores, and import warehouses.
2. **Digital Label Verification:** Scan product labels using the **Field surveillance scanner** to document missing declarations or expired stock.
3. **Manual Verification:** For records flagged with missing or blurry fields, open **Inspector monitoring \u2192 Inspection review** and tick each declaration after visual inspection of the physical label.
4. **Notice & Compounding (Section 18 & Section 48):** First-time labelling violations attract compounding fines under the Legal Metrology Act, 2009.
5. **Seizure of Non-Compliant Stock (Section 15):** Unlabelled imported commodities, tampered MRPs, or expired goods on retail shelves are liable for immediate seizure.
""")