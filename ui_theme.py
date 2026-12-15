"""
ui_theme.py
-----------
Palette: Minimalist Verification (Obsidian Ink & Emerald); semantic statuses #16A34A / #D97706 / #DC2626 are fixed.
UI / UX + motion layer for the Legal Metrology Compliance & Surveillance Portal.

Nothing in here touches OCR, the compliance engine, the database or the PDF export. app.py only calls it for
presentation. Everything is CSS custom properties + GPU-friendly @keyframes (transform / opacity), one tiny
zero-height st.components.v1.html script (back-to-top button, jump anchors, drag-over feedback, native-theme probe),
and a few pure-Python helpers.

Motion principles -> where they live
  1  Squash & Stretch ........ buttons / dropzone / badges  :active, .lm-drag   (lmSquash, scaleX(1.03) scaleY(.96))
  2  Anticipation ............ primary buttons  :active  (lmWindUp, scale(.97) over 90 ms) -> lmLaunch
  3  Staging the focus ....... .lm-scanning (flag) dims panels; .lm-spot cards / banners / violations stay lit
  4  Pose to pose ............ .lm-step states, .lm-rule ok/fail/review, state_pill(): idle | scanning | passed |
                               violation | review
  5  Follow through .......... .lm-rule / .lm-allergen / .lm-hcard / .lm-viol  (lmSettle, --i stagger, overshoot)
  6  Slow in / slow out ...... --ease-out cubic-bezier(.22,1,.36,1), --ease-std cubic-bezier(.4,0,.2,1)
  7  Arcs .................... header pills, toasts, score ring sweep, back-to-top (rotate + translate)
  8  Secondary action ........ scan-button sweep + live pulse, rocket arc, rule-card hover lifts side tag + meter
  9  Snappy timing ........... --t-micro 120ms / --t-fast 180ms / --t-card 320ms / --t-theme 250ms
 10  Exaggerated feedback .... lmShake + lmRipple (expired / violation), lmCheckPop (100%), lmPopA/B score flash
 11  Overall appeal .......... semantic tokens (emerald / amber / crimson), 12-16 px radii, glass borders

prefers-reduced-motion: every animation collapses to an instant end-state; static emphasis (colour, borders, glow)
remains, so the meaning of every state is preserved.

Public API (all used by app.py)
    inject_theme(dark)                  CSS + helper script, call once per run right after the page CSS
    render_dark_mode_toggle()           st.toggle bound to st.session_state["dark_mode"]
    render_sticky_header(...)           sticky status bar (portal badge, scan pill, jump anchors)
    scanning_card_html() / scanning_overlay()   skeleton + "scanning" flag shown while Gemini works
    cluster_heading(idx)                Miller's-law group titles for the 7 Rule 6 cards
    stagger_style(i)                    style="--i:N" helper
    state_pill(state)                   Pose-to-pose state badge
    flash_class(n)                      alternating class that replays the score-flash animation
    normalize_complaint_id / find_complaints_by_contact / history_query_fallbacks   (Postel's law)
"""

import contextlib
import datetime
import html as _html
import re

import streamlit as st
import streamlit.components.v1 as components

# ------------------------------------------------------------------------------
# Design tokens (shared) + per-theme variables
# ------------------------------------------------------------------------------

_TOKENS = """
:root{
--brand:var(--brand-accent);--brand-2:var(--brand-accent-hover);
--emerald:#16A34A;--amber:#D97706;--crimson:#DC2626;
--radius-sm:12px;--radius-md:14px;--radius-lg:16px;
--ease-out:cubic-bezier(0.22,1,0.36,1);--ease-std:cubic-bezier(0.4,0,0.2,1);--ease-spring:cubic-bezier(0.34,1.56,0.64,1);
--t-micro:120ms;--t-fast:180ms;--t-card:320ms;--t-theme:250ms;
}
"""

# Minimalist Verification (Obsidian Ink & Emerald). Light values live on :root, dark values on [data-theme="dark"]
# (the dark block is injected only while dark mode is on). Semantic statuses (#16A34A / #D97706 / #DC2626) never change.
_LIGHT_VARS = (
    ":root{--brand-authority:#18181B;--brand-accent:#047857;--brand-accent-hover:#065F46;--brand-accent-light:#D1FAE5;"
    "--accent-rgb:4,120,87;--accent-text:#065F46;--on-accent:#FFFFFF;--on-accent-hover:#FFFFFF;"
    "--bg-primary:#F8FAFC;--card-bg:#FFFFFF;--bg-card:#FFFFFF;--bg-card-solid:#FFFFFF;--bg-sidebar:#F4F4F5;--bg-input:#FFFFFF;"
    "--text-primary:#09090B;--text-muted:#71717A;--border-color:rgba(113,113,122,.32);"
    "--shadow:0 1px 2px rgba(9,9,11,.05),0 10px 28px rgba(9,9,11,.08);--hdr-bg:rgba(255,255,255,.95);"
    "--skel-base:rgba(113,113,122,.16);--skel-hi:rgba(255,255,255,.7);--dz-bg:rgba(4,120,87,.06);--dz-glow:none;"
    "--hero-grad:linear-gradient(135deg,#18181B 0%,#27272A 55%,#047857 100%);--hero-shadow:rgba(24,24,27,.28);"
    "--hdr-portal-bg:#18181B;--hdr-portal-fg:#FFFFFF;color-scheme:light;}"
)
_DARK_VARS = (
    ':root,[data-theme="dark"]{--brand-authority:#F4F4F5;--brand-accent:#10B981;--brand-accent-hover:#059669;--brand-accent-light:#064E3B;'
    "--accent-rgb:16,185,129;--accent-text:#6EE7B7;--on-accent:#022C22;--on-accent-hover:#000000;"
    "--bg-primary:#09090B;--card-bg:#18181B;--bg-card:#18181B;--bg-card-solid:#18181B;--bg-sidebar:#0F0F11;--bg-input:#1F1F23;"
    "--text-primary:#FAFAFA;--text-muted:#A1A1AA;--border-color:rgba(161,161,170,.28);"
    "--shadow:0 1px 2px rgba(0,0,0,.5),0 14px 34px rgba(0,0,0,.55);--hdr-bg:rgba(9,9,11,.94);"
    "--skel-base:rgba(161,161,170,.16);--skel-hi:rgba(161,161,170,.30);--dz-bg:rgba(16,185,129,.10);"
    "--dz-glow:0 0 0 1px rgba(16,185,129,.25),0 0 24px rgba(16,185,129,.20);"
    "--hero-grad:linear-gradient(135deg,#0F0F11 0%,#18181B 55%,#064E3B 100%);--hero-shadow:rgba(0,0,0,.5);"
    "--hdr-portal-bg:#F4F4F5;--hdr-portal-fg:#09090B;color-scheme:dark;}"
)

# ------------------------------------------------------------------------------
# Base CSS: layout, cards, motion, hit areas, header, back-to-top (theme independent: uses variables only)
# NOTE: every line ends with { } ; or , because the block is collapsed to a single line before injection.
# ------------------------------------------------------------------------------

_BASE_CSS = r"""
/* ============ app shell ============ */
.stApp,[data-testid="stAppViewContainer"],[data-testid="stMain"],section.main{background:var(--bg-primary)!important;transition:background-color var(--t-theme) var(--ease-std);}
.stApp{color:var(--text-primary)!important;}
[data-testid="stHeader"]{background:transparent!important;}
[data-testid="stSidebar"],[data-testid="stSidebar"]>div:first-child{background:var(--bg-sidebar)!important;transition:background-color var(--t-theme) var(--ease-std);}
[data-testid="stSidebar"]{border-right:1px solid var(--border-color);}
.block-container{padding-top:.9rem;}
html{scroll-behavior:smooth;}
.lm-sec,.lm-cluster{scroll-margin-top:5.5rem;}

/* the zero-height helper iframe must never take space or intercept clicks */
.element-container:has(iframe[height="0"]),.element-container:has(iframe[title="st.iframe"]),.element-container:has(iframe[title*="components.v1.html"]),[data-testid="stElementContainer"]:has(iframe[height="0"]),[data-testid="stElementContainer"]:has(iframe[title="st.iframe"]),[data-testid="stElementContainer"]:has(iframe[title*="components.v1.html"]){position:absolute!important;width:0!important;height:0!important;min-height:0!important;margin:0!important;overflow:hidden!important;opacity:0;pointer-events:none;}

/* ============ semantic tones (11) ============ */
[data-testid="stSidebar"]{color:var(--text-primary);}
.lm-card,.lm-hcard,.lm-rule,.lm-viol,.lm-step,.lm-ingtext,.lm-kv{color:var(--text-primary);}
.lm-card.lm-tone-good{border-left-color:var(--emerald);}
.lm-card.lm-tone-warn{border-left-color:var(--amber);}
.lm-card.lm-tone-bad{border-left-color:var(--crimson);}
.lm-card.lm-tone-info{border-left-color:var(--brand);}
.lm-card{border-radius:var(--radius-lg);background:var(--bg-card);border-color:var(--border-color);box-shadow:var(--shadow);transition:background-color var(--t-theme) var(--ease-std),border-color var(--t-theme) var(--ease-std),color var(--t-theme) var(--ease-std),box-shadow var(--t-card) var(--ease-out),transform var(--t-card) var(--ease-out),opacity var(--t-card) var(--ease-std);}
.lm-hero{border-radius:var(--radius-lg);}
.lm-hcard,.lm-step{border-radius:var(--radius-lg);}
.lm-hcard{background:var(--bg-card);border-color:var(--border-color);box-shadow:var(--shadow);transition:background-color var(--t-theme) var(--ease-std),border-color var(--t-theme) var(--ease-std),transform var(--t-card) var(--ease-out),box-shadow var(--t-card) var(--ease-out),opacity var(--t-card) var(--ease-std);}
.lm-rule,.lm-viol,.lm-ingtext{border-radius:var(--radius-sm);}
.lm-rule{border-color:var(--border-color);transition:background-color var(--t-theme) var(--ease-std),border-color var(--t-theme) var(--ease-std),transform var(--t-fast) var(--ease-out),box-shadow var(--t-fast) var(--ease-out),opacity var(--t-card) var(--ease-std);}
.lm-rule.ok{border-left-color:var(--emerald);}
.lm-rule.fail{border-left-color:var(--crimson);}
.lm-rule.review{border-left-color:var(--amber);}
.lm-viol{border-left-color:var(--crimson);}
.lm-step{border-color:var(--border-color);transition:background-color var(--t-theme) var(--ease-std),border-color var(--t-card) var(--ease-out),box-shadow var(--t-card) var(--ease-out),transform var(--t-card) var(--ease-out),opacity var(--t-card) var(--ease-std);}
.lm-badge{display:inline-block;transition:transform var(--t-fast) var(--ease-spring),background-color var(--t-theme) var(--ease-std),color var(--t-theme) var(--ease-std);}
.lm-badge:hover{transform:translateY(-1px) scale(1.05);}
.lm-badge:active{transform:scaleX(1.03) scaleY(.96);transition-duration:var(--t-micro);}

/* ============ cluster headings (Miller) ============ */
.lm-cluster{display:flex;align-items:baseline;gap:.6rem;flex-wrap:wrap;margin:1rem 0 .45rem 0;padding-bottom:.3rem;border-bottom:1px solid var(--border-color);animation:lmSettle var(--t-card) var(--ease-out) backwards;animation-delay:calc(var(--i,0)*45ms);}
.lm-cluster .t{font-weight:800;font-size:.98rem;letter-spacing:.01em;}
.lm-cluster .s{font-size:.78rem;color:var(--text-muted);}

/* ============ rule cards: provenance tag + confidence meter (8) ============ */
.lm-rule .side{transition:transform var(--t-fast) var(--ease-out);}
.lm-rule:hover{transform:translateY(-2px);box-shadow:var(--shadow);}
.lm-rule:hover .side{transform:translateY(-3px);}
.lm-conf{height:5px;border-radius:999px;background:rgba(128,128,128,.25);overflow:hidden;margin-top:.25rem;max-width:9rem;transition:transform var(--t-fast) var(--ease-out);transform-origin:left center;}
.lm-conf>i{display:block;height:100%;border-radius:999px;background:linear-gradient(90deg,var(--brand),var(--brand-2));}
.lm-rule:hover .lm-conf{transform:translateY(-1px) scaleY(1.6);}

/* ============ follow-through entrances (5) ============ */
.lm-rule,.lm-allergen,.lm-hcard{animation:lmSettle var(--t-card) var(--ease-out) backwards;animation-delay:calc(var(--i,0)*45ms);}
.lm-viol{animation:lmSettle var(--t-card) var(--ease-out) backwards,lmShake 520ms var(--ease-out) 140ms 1;animation-delay:calc(var(--i,0)*45ms),calc(var(--i,0)*45ms + 140ms);box-shadow:0 0 0 1px rgba(220,38,38,.25),0 8px 22px rgba(220,38,38,.12);}
.lm-allergen{transition:transform var(--t-fast) var(--ease-spring);}
.lm-allergen:hover{transform:translateY(-2px) scale(1.04);}
.stTabs [data-baseweb="tab-panel"]{animation:lmFade var(--t-card) var(--ease-out);}

/* ============ staging the focus (3) ============ */
.lm-card.lm-spot{--spot-ring:rgba(var(--accent-rgb),.40);--spot-glow:rgba(var(--accent-rgb),.18);box-shadow:0 0 0 1px var(--spot-ring),0 16px 38px var(--spot-glow);}
.lm-card.lm-spot.lm-tone-good{--spot-ring:rgba(22,163,74,.50);--spot-glow:rgba(22,163,74,.22);}
.lm-card.lm-spot.lm-tone-warn{--spot-ring:rgba(217,119,6,.50);--spot-glow:rgba(217,119,6,.22);}
.lm-card.lm-spot.lm-tone-bad{--spot-ring:rgba(220,38,38,.50);--spot-glow:rgba(220,38,38,.24);}
.lm-banner{position:relative;border-radius:var(--radius-lg);box-shadow:0 14px 34px rgba(0,0,0,.22);}
.lm-banner.expired{animation:lmShake 560ms var(--ease-out) 1;box-shadow:0 0 0 2px rgba(255,255,255,.35),0 16px 40px rgba(220,38,38,.45);}
.lm-banner.expired::after{content:"";position:absolute;inset:0;border-radius:inherit;border:3px solid rgba(255,255,255,.8);pointer-events:none;animation:lmRipple 1.8s var(--ease-std) infinite;}
.lm-banner.safe,.lm-banner.unknown{animation:lmPoseIn var(--t-card) var(--ease-out) backwards;}
.stApp:has(.lm-scanning) :is(.lm-card:not(.lm-spot),.lm-rule,.lm-hcard,.lm-hero,.lm-step:not(.active),.lm-banner,.lm-viol){opacity:.5;}

/* ============ pose to pose (4) ============ */
.lm-step.active{animation:lmPoseIn var(--t-card) var(--ease-out) backwards;}
.lm-step.done .n{animation:lmCheckPop var(--t-card) var(--ease-spring) backwards;}
.stApp:has(.lm-scanning) .lm-step.active .n{position:relative;isolation:isolate;}
.stApp:has(.lm-scanning) .lm-step.active .n::after{content:"";position:absolute;inset:0;border-radius:50%;background:var(--brand);z-index:-1;animation:lmRipplePulse 1.1s var(--ease-std) infinite;}
.lm-state{display:inline-flex;align-items:center;gap:.3rem;animation:lmPoseIn var(--t-fast) var(--ease-out) backwards;}
.lm-state.scanning .dot{display:inline-block;width:.5rem;height:.5rem;border-radius:50%;background:currentColor;animation:lmDotPulse 1s var(--ease-std) infinite;}

/* ============ score ring: arc sweep (7) + 100 % celebration (10) ============ */
.lm-ringwrap{animation:lmRingSweep 1.1s var(--ease-out) backwards;}
.lm-ringlabel .v{animation:lmPopIn 700ms var(--ease-spring) 300ms backwards;}
.lm-check-pop{position:absolute;right:-6px;top:-6px;width:2.1rem;height:2.1rem;border-radius:50%;display:grid;place-items:center;font-weight:800;color:#fff;background:linear-gradient(135deg,#059669,#34d399);box-shadow:0 6px 16px rgba(22,163,74,.55);animation:lmCheckPop 640ms var(--ease-spring) 600ms backwards;}
.lm-verdict-bad{animation:lmShake 520ms var(--ease-out) 1;}
.lm-verdict-good{animation:lmPoseIn var(--t-card) var(--ease-out) backwards;}

/* ============ score flash (10): the two names alternate so the animation replays on every change ============ */
.lm-flash-a,.lm-flash-b{position:relative;}
.lm-flash-a::after,.lm-flash-b::after{content:"";position:absolute;inset:0;border-radius:inherit;background:rgba(var(--accent-rgb),.30);opacity:0;pointer-events:none;}
.lm-flash-a{animation:lmPopA 420ms var(--ease-spring) 1;}
.lm-flash-b{animation:lmPopB 420ms var(--ease-spring) 1;}
.lm-flash-a::after{animation:lmFlashA 560ms var(--ease-out) 1;}
.lm-flash-b::after{animation:lmFlashB 560ms var(--ease-out) 1;}

/* ============ buttons: hit areas (13), Fitts (12), squash (1), wind-up (2), secondary action (8) ============ */
.stButton>button,.stDownloadButton>button,.stFormSubmitButton>button,[data-testid="stBaseButton-secondary"],[data-testid="stBaseButton-primary"]{min-height:46px;border-radius:var(--radius-sm);position:relative;overflow:hidden;transition:transform 220ms var(--ease-spring),box-shadow var(--t-fast) var(--ease-out),background-color var(--t-theme) var(--ease-std),color var(--t-theme) var(--ease-std),border-color var(--t-theme) var(--ease-std);}
.stButton>button:hover,.stDownloadButton>button:hover,.stFormSubmitButton>button:hover{transform:translateY(-1px);box-shadow:0 8px 20px rgba(0,0,0,.18);}
.stButton>button:active,.stDownloadButton>button:active,.stFormSubmitButton>button:active{transform:scaleX(1.03) scaleY(.96);transition-duration:90ms;}
.stButton>button[kind="primary"],.stFormSubmitButton>button[kind="primary"],[data-testid="stBaseButton-primary"],.stDownloadButton>button{min-height:3rem;font-size:1rem;background:linear-gradient(135deg,var(--brand-accent),var(--brand-accent-hover));border:0;color:var(--on-accent);}
.stButton>button[kind="primary"] *,.stFormSubmitButton>button[kind="primary"] *,[data-testid="stBaseButton-primary"] *,.stDownloadButton>button *{color:inherit!important;}
.stButton>button[kind="primary"]:hover,.stFormSubmitButton>button[kind="primary"]:hover,[data-testid="stBaseButton-primary"]:hover,.stDownloadButton>button:hover{background:var(--brand-accent-hover);color:var(--on-accent-hover);}
.stDownloadButton>button{width:100%;}
.stButton>button[kind="primary"]:active,.stFormSubmitButton>button[kind="primary"]:active,[data-testid="stBaseButton-primary"]:active,.stDownloadButton>button:active{animation:lmWindUp 200ms var(--ease-out) forwards;}
.stButton>button::after,.stDownloadButton>button::after,.stFormSubmitButton>button::after{content:"";position:absolute;top:0;bottom:0;left:0;width:45%;background:linear-gradient(90deg,transparent,rgba(255,255,255,.45),transparent);transform:translateX(-120%);opacity:0;pointer-events:none;}
.stApp[data-test-script-state="running"] .stButton>button[kind="primary"]:focus,.stApp[data-test-script-state="running"] [data-testid="stBaseButton-primary"]:focus{animation:lmLaunch 420ms var(--ease-out) 1;}
.stApp[data-test-script-state="running"] .stButton>button[kind="primary"]:focus::after,.stApp[data-test-script-state="running"] [data-testid="stBaseButton-primary"]:focus::after{opacity:1;animation:lmSweep 1.1s var(--ease-std) infinite;}
.stButton>button:disabled,.stDownloadButton>button:disabled,.stFormSubmitButton>button:disabled{opacity:.45;filter:grayscale(.45);cursor:not-allowed;transform:none!important;box-shadow:none!important;animation:none!important;}
.stButton+.stButton{margin-top:.5rem;}

/* ============ hit areas: sidebar nav rail, checkboxes, chips, inputs, tabs, upload zone ============ */
[data-testid="stSidebar"] .stRadio label{min-height:46px;display:flex;align-items:center;padding:.4rem .7rem;border-radius:var(--radius-sm);border:1px solid transparent;cursor:pointer;transition:background-color var(--t-fast) var(--ease-std),border-color var(--t-fast) var(--ease-std),transform var(--t-fast) var(--ease-out);}
[data-testid="stSidebar"] .stRadio label:hover{background:rgba(var(--accent-rgb),.10);transform:translateX(2px);}
[data-testid="stSidebar"] .stRadio label:has(input:checked){background:linear-gradient(135deg,rgba(var(--accent-rgb),.18),rgba(6,182,212,.12));border-color:rgba(var(--accent-rgb),.45);box-shadow:inset 3px 0 0 var(--brand);}
.stRadio [role="radiogroup"] label{min-height:44px;align-items:center;}
[data-testid="stCheckbox"] label,[data-testid="stToggle"] label{min-height:44px;align-items:center;}
[data-testid="stSelectbox"] [data-baseweb="select"]>div,[data-testid="stMultiSelect"] [data-baseweb="select"]>div{min-height:46px;}
[data-testid="stTextInput"] input,[data-testid="stNumberInput"] input,[data-testid="stDateInput"] input{min-height:44px;}
[data-testid="stExpander"] summary{min-height:46px;display:flex;align-items:center;}
[data-testid="stFileUploaderDropzone"]{min-height:104px;border-radius:var(--radius-lg);transition:transform var(--t-fast) var(--ease-spring),background-color var(--t-fast) var(--ease-std),border-color var(--t-fast) var(--ease-std);}
[data-testid="stFileUploaderDropzone"]:hover{transform:scaleX(1.01) scaleY(.995);}
[data-testid="stFileUploaderDropzone"]:active,[data-testid="stFileUploaderDropzone"].lm-drag{transform:scaleX(1.03) scaleY(.96);border-color:var(--brand);background:rgba(var(--accent-rgb),.14);transition-duration:var(--t-micro);}

/* ============ sticky header (21) ============ */
[data-testid="stElementContainer"]:has(.lm-hdr),.element-container:has(.lm-hdr){position:sticky;top:0;z-index:999;}
.lm-hdr{display:flex;align-items:center;gap:.55rem;flex-wrap:nowrap;min-height:52px;padding:.4rem clamp(.8rem,10vw,8.2rem) .4rem .9rem;border-radius:var(--radius-lg);border:1px solid var(--border-color);background:var(--hdr-bg);-webkit-backdrop-filter:blur(14px) saturate(1.4);backdrop-filter:blur(14px) saturate(1.4);box-shadow:var(--shadow);margin-bottom:.9rem;animation:lmPoseIn var(--t-card) var(--ease-out) backwards;transition:background-color var(--t-theme) var(--ease-std),border-color var(--t-theme) var(--ease-std);}
[data-testid="stSidebar"][aria-expanded="false"]~[data-testid="stMain"] .lm-hdr,[data-testid="stSidebar"][aria-expanded="false"]~section.main .lm-hdr{padding-left:3.6rem;}
.lm-hdr-portal{flex:0 0 auto;display:inline-flex;align-items:center;gap:.4rem;padding:.3rem .8rem;border-radius:999px;font-weight:800;font-size:.82rem;color:var(--hdr-portal-fg);white-space:nowrap;animation:lmArcIn var(--t-card) var(--ease-out) backwards;}
.lm-hdr-portal.cons{background:var(--hdr-portal-bg);}
.lm-hdr-portal.insp{background:var(--hdr-portal-bg);box-shadow:0 0 0 2px var(--brand-accent);}
.lm-hdr-page{flex:1 1 0;min-width:0;font-weight:700;font-size:.88rem;color:var(--text-muted);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;}
.lm-hdr-pill{flex:0 0 auto;display:inline-flex;align-items:center;gap:.4rem;padding:.3rem .8rem;border-radius:999px;font-weight:700;font-size:.8rem;white-space:nowrap;border:1px solid transparent;animation:lmArcIn var(--t-card) var(--ease-out) 90ms backwards;}
.lm-hdr-pill .dot{width:.5rem;height:.5rem;border-radius:50%;background:currentColor;}
.stApp[data-test-script-state="running"] .lm-hdr-pill .dot{animation:lmDotPulse 1s var(--ease-std) infinite;}
.lm-hdr-good{background:rgba(22,163,74,.16);color:#047857;border-color:rgba(22,163,74,.4);}
.lm-hdr-warn{background:rgba(217,119,6,.18);color:#92400e;border-color:rgba(217,119,6,.45);}
.lm-hdr-bad{background:rgba(220,38,38,.14);color:#B91C1C;border-color:rgba(220,38,38,.4);}
.lm-hdr-info{background:rgba(var(--accent-rgb),.14);color:var(--accent-text);border-color:rgba(var(--accent-rgb),.4);}
.lm-hdr-pill .dot.live{animation:lmDotPulse 1s var(--ease-std) infinite;}
.lm-hdr-idle{background:rgba(148,163,184,.18);color:var(--text-muted);border-color:rgba(148,163,184,.35);}
.lm-hdr-jumps{flex:0 0 auto;display:flex;gap:.3rem;margin-left:auto;}
.lm-jump{display:inline-flex;align-items:center;white-space:nowrap;min-height:44px;padding:0 .8rem;border-radius:999px;font-weight:700;font-size:.8rem;text-decoration:none!important;color:var(--text-primary)!important;border:1px solid var(--border-color);background:rgba(128,128,128,.08);transition:transform var(--t-fast) var(--ease-spring),background-color var(--t-fast) var(--ease-std);animation:lmArcIn var(--t-card) var(--ease-out) 140ms backwards;}
.lm-jump:hover{background:rgba(var(--accent-rgb),.16);transform:translateY(-2px);}
.lm-jump:active{transform:scaleX(1.03) scaleY(.96);transition-duration:var(--t-micro);}

/* ============ back to top (22): created by the helper script ============ */
#lm-top-btn{position:fixed;right:1.4rem;bottom:5.2rem;width:48px;height:48px;border-radius:50%;border:1px solid rgba(255,255,255,.25);background:linear-gradient(135deg,var(--brand-accent),var(--brand-accent-hover));color:var(--on-accent);font-size:1.4rem;font-weight:800;line-height:1;display:grid;place-items:center;cursor:pointer;z-index:1000;box-shadow:0 10px 24px rgba(var(--accent-rgb),.38);opacity:0;pointer-events:none;transform:translate(14px,18px) rotate(90deg) scale(.6);transition:transform var(--t-card) var(--ease-out),opacity var(--t-fast) var(--ease-std);}
#lm-top-btn.lm-show{opacity:1;pointer-events:auto;transform:none;}
#lm-top-btn.lm-show:hover{transform:translate(2px,-6px) rotate(-12deg);}
#lm-top-btn.lm-show:active{transform:translate(0,-2px) scaleX(1.08) scaleY(.92);transition-duration:90ms;}
#lm-top-btn:focus-visible{outline:3px solid rgba(var(--accent-rgb),.6);outline-offset:3px;}

/* ============ toasts: arc entrance (7) ============ */
[data-testid="stToast"],[data-testid="stToastContainer"]>div{animation:lmToastArc var(--t-card) var(--ease-out) backwards;}

/* ============ top progress bar + skeleton (16) ============ */
.stApp::before{content:"";position:fixed;top:0;left:0;width:40%;height:3px;z-index:1000001;background:linear-gradient(90deg,transparent,var(--brand),var(--brand-2),transparent);transform:translateX(-110%);opacity:0;pointer-events:none;}
.stApp[data-test-script-state="running"]::before{opacity:1;animation:lmTopbar 1.05s var(--ease-std) infinite;}
.lm-scan-card{position:relative;overflow:hidden;}
.lm-scan-head{display:flex;align-items:center;gap:.8rem;margin-bottom:.8rem;}
.lm-rocket{display:inline-block;font-size:1.7rem;animation:lmRocketArc 1.6s var(--ease-std) infinite;}
.lm-livepulse{margin-left:auto;width:.8rem;height:.8rem;border-radius:50%;background:var(--brand);position:relative;}
.lm-livepulse::after{content:"";position:absolute;inset:0;border-radius:50%;background:var(--brand);animation:lmRipplePulse 1.2s var(--ease-std) infinite;}
.lm-skel-grid{display:flex;gap:1rem;align-items:center;flex-wrap:wrap;}
.lm-skel{position:relative;overflow:hidden;background:var(--skel-base);border-radius:var(--radius-sm);}
.lm-skel::after{content:"";position:absolute;inset:0;transform:translateX(-100%);background:linear-gradient(90deg,transparent,var(--skel-hi),transparent);animation:lmShimmer 1.2s var(--ease-std) infinite;}
.lm-skel.ring{width:92px;height:92px;border-radius:50%;flex:0 0 auto;}
.lm-skel-lines{flex:1 1 220px;display:grid;gap:.55rem;}
.lm-skel.line{height:16px;}
.lm-skel.row{height:44px;margin-top:.6rem;}
.lm-beam{position:absolute;left:0;right:0;top:0;height:2px;background:linear-gradient(90deg,transparent,var(--brand-2),transparent);animation:lmBeam 1.8s var(--ease-std) infinite;}

/* ============ keyframes (transform / opacity only, except the SVG-free ring fill that already exists) ============ */
@keyframes lmSquash{0%{transform:scale(1);}40%{transform:scaleX(1.03) scaleY(.96);}100%{transform:scale(1);}}
@keyframes lmWindUp{0%{transform:scale(1);}45%{transform:scale(.97);}100%{transform:scaleX(1.03) scaleY(.96);}}
@keyframes lmLaunch{0%{transform:scale(.97);}40%{transform:scaleX(1.05) scaleY(.97);}70%{transform:scaleX(.99) scaleY(1.02);}100%{transform:scale(1);}}
@keyframes lmSweep{from{transform:translateX(-120%);}to{transform:translateX(320%);}}
@keyframes lmSettle{0%{opacity:0;transform:translateY(12px);}60%{opacity:1;transform:translateY(-3px);}100%{opacity:1;transform:translateY(0);}}
@keyframes lmFade{from{opacity:0;transform:translateY(6px);}to{opacity:1;transform:none;}}
@keyframes lmPoseIn{from{opacity:0;transform:scale(.96);}to{opacity:1;transform:none;}}
@keyframes lmPopIn{0%{opacity:0;transform:scale(.6);}70%{opacity:1;transform:scale(1.08);}100%{transform:scale(1);}}
@keyframes lmArcIn{from{opacity:0;transform:translate(-18px,10px) rotate(-8deg);}to{opacity:1;transform:none;}}
@keyframes lmToastArc{from{opacity:0;transform:translate(26px,20px) rotate(6deg);}to{opacity:1;transform:none;}}
@keyframes lmRingSweep{from{opacity:0;transform:rotate(-110deg) scale(.9);}to{opacity:1;transform:none;}}
@keyframes lmRocketArc{0%{transform:translate(0,0) rotate(0deg);}50%{transform:translate(16px,-12px) rotate(14deg);}100%{transform:translate(0,0) rotate(0deg);}}
@keyframes lmShake{0%,100%{transform:translateX(0);}15%{transform:translateX(-7px) rotate(-.4deg);}30%{transform:translateX(6px) rotate(.4deg);}45%{transform:translateX(-5px);}60%{transform:translateX(4px);}75%{transform:translateX(-2px);}}
@keyframes lmRipple{from{transform:scale(1);opacity:.75;}to{transform:scale(1.03,1.14);opacity:0;}}
@keyframes lmRipplePulse{from{transform:scale(1);opacity:.55;}to{transform:scale(2.2);opacity:0;}}
@keyframes lmDotPulse{0%,100%{transform:scale(1);opacity:1;}50%{transform:scale(1.6);opacity:.45;}}
@keyframes lmCheckPop{0%{opacity:0;transform:scale(0) rotate(-40deg);}60%{opacity:1;transform:scale(1.3) rotate(8deg);}100%{opacity:1;transform:scale(1) rotate(0);}}
@keyframes lmPopA{0%{transform:scale(1);}35%{transform:scale(1.035);}100%{transform:scale(1);}}
@keyframes lmPopB{0%{transform:scale(1);}35%{transform:scale(1.035);}100%{transform:scale(1);}}
@keyframes lmFlashA{0%{opacity:.9;}100%{opacity:0;}}
@keyframes lmFlashB{0%{opacity:.9;}100%{opacity:0;}}
@keyframes lmTopbar{from{transform:translateX(-110%);}to{transform:translateX(280%);}}
@keyframes lmShimmer{from{transform:translateX(-100%);}to{transform:translateX(100%);}}
@keyframes lmBeam{0%{transform:translateY(0);opacity:0;}15%{opacity:1;}85%{opacity:1;}100%{transform:translateY(190px);opacity:0;}}

@media (max-width:640px){
.lm-hdr{padding-right:.8rem;flex-wrap:wrap;}
.lm-hdr-page{display:none;}
.lm-hdr-jumps{margin-left:0;}
#lm-top-btn{right:1rem;bottom:4.6rem;}
}

/* ============ Obsidian & Emerald palette ============ */
.lm-hero{background:var(--hero-grad);box-shadow:0 14px 34px var(--hero-shadow);}
.lm-info{background:var(--brand-accent-light);color:var(--accent-text);}
.lm-step.active{border-color:var(--brand-accent);background:linear-gradient(135deg,rgba(var(--accent-rgb),.14),rgba(var(--accent-rgb),.05));box-shadow:0 6px 18px rgba(var(--accent-rgb),.18);}
.lm-step.active .n,.lm-sec .n{background:linear-gradient(135deg,var(--brand-accent),var(--brand-accent-hover));color:var(--on-accent);}
.lm-sec{color:var(--brand-authority);}
.stApp :is(h1,h2,h3):not(.lm-hero *):not(.lm-banner *){color:var(--brand-authority);}
.stApp [role="tab"][aria-selected="true"]{box-shadow:inset 0 -3px 0 var(--brand-accent);border-bottom-color:var(--brand-accent)!important;}
.stApp [data-baseweb="tab-highlight"],.stApp .react-aria-SelectionIndicator,.stApp [role="tablist"] [class*="SelectionIndicator"]{background-color:var(--brand-accent)!important;}
.stApp label[data-testid="stRadioOption"][data-selected="true"]>div>div:first-child{background-color:var(--brand-accent)!important;border-color:var(--brand-accent)!important;}
.stApp label:has(input[role="switch"]:checked)>div:first-of-type{background-color:var(--brand-accent)!important;}
.stApp label:has(input[type="checkbox"]:not([role="switch"]):checked)>div:first-of-type{background-color:var(--brand-accent)!important;border-color:var(--brand-accent)!important;}
.stApp [data-testid="stSlider"] [role="slider"]{background-color:var(--brand-accent)!important;box-shadow:0 0 0 4px rgba(var(--accent-rgb),.22);}
.stApp :is(button,a,[role="tab"],[role="radio"],summary):focus-visible{outline:2px solid var(--brand-accent);outline-offset:2px;}
.stApp [data-testid="stTextInputRootElement"]:focus-within,.stApp [data-testid="stTextAreaRootElement"]:focus-within,.stApp [data-testid="stNumberInputContainer"]:focus-within,.stApp [data-testid="stSelectbox"] [role="group"]:focus-within{border-color:var(--brand-accent)!important;box-shadow:0 0 0 3px rgba(var(--accent-rgb),.28);}
.stApp [data-testid="stFileUploaderDropzone"]{border:2px dashed var(--brand-accent);box-shadow:var(--dz-glow);}
.stApp [data-testid="stFileUploaderDropzone"]:hover{border-color:var(--brand-accent-hover);background:rgba(var(--accent-rgb),.12);}
.stApp a{color:var(--brand-accent);}

/* ============ reduced motion: keep meaning, drop movement ============ */
@media (prefers-reduced-motion: reduce){
html{scroll-behavior:auto;}
*,*::before,*::after{animation-duration:.01ms!important;animation-delay:0ms!important;animation-iteration-count:1!important;transition-duration:.01ms!important;scroll-behavior:auto!important;}
.stApp[data-test-script-state="running"]::before{animation:none;transform:none;width:100%;opacity:.7;}
.lm-skel::after,.lm-beam{display:none;}
.lm-banner.expired::after{display:none;}
}
"""

# ------------------------------------------------------------------------------
# Widget layer (ALWAYS injected, driven only by the theme variables). Streamlit paints its own widgets with its own
# theme, so without this a natively-dark Streamlit under the portal's light theme (or the reverse) is unreadable.
# Selectors cover both the React-Aria widgets of current Streamlit and the BaseWeb ones of older versions.
# ------------------------------------------------------------------------------

_WIDGET_CSS = r"""
.stApp :is(h4,h5,h6,p,li,label,summary,td,th,strong,em):not(.lm-hero *):not(.lm-banner *):not(.lm-hdr-portal):not(.lm-check-pop):not(.stButton *):not(.stDownloadButton *):not(.stFormSubmitButton *):not(.lm-jump):not([role="tab"] *){color:var(--text-primary);}
.stApp [data-testid="stCaptionContainer"],.stApp [data-testid="stCaptionContainer"] *,.stApp small{color:var(--text-muted)!important;}
.stApp [data-testid="stWidgetLabel"] *,.stApp [data-testid="stWidgetLabel"] p{color:var(--text-primary)!important;}
[data-testid="stSidebar"] [data-testid="stMarkdownContainer"] p,[data-testid="stSidebar"] [data-testid="stRadioOption"] p{color:var(--text-primary)!important;}
.stApp [data-testid="stTextInputRootElement"],.stApp [data-testid="stTextAreaRootElement"],.stApp [data-testid="stNumberInputContainer"],.stApp [data-testid="stDateInputField"],.stApp [data-testid="stSelectbox"] [role="group"],.stApp [data-testid="stMultiSelect"] [role="group"],.stApp [data-baseweb="input"],.stApp [data-baseweb="base-input"],.stApp [data-baseweb="textarea"],.stApp [data-baseweb="select"]>div{background-color:var(--bg-input)!important;border-color:var(--border-color)!important;}
.stApp :is(input,textarea){color:var(--text-primary)!important;-webkit-text-fill-color:var(--text-primary);}
.stApp :is(input,textarea)::placeholder{color:var(--text-muted)!important;-webkit-text-fill-color:var(--text-muted);opacity:.85;}
.stApp [data-baseweb="select"] *{color:var(--text-primary);}
[data-baseweb="popover"],[data-baseweb="popover"]>div,[data-baseweb="menu"],[data-baseweb="calendar"],[role="listbox"],[data-testid="stSelectboxVirtualDropdown"]{background:var(--bg-card-solid)!important;color:var(--text-primary)!important;}
[data-baseweb="menu"] li,[role="listbox"] li,[role="option"],[role="option"] *{background:transparent!important;color:var(--text-primary)!important;}
[role="option"]:hover,[role="option"][data-focused="true"],[data-baseweb="menu"] li:hover{background:rgba(var(--accent-rgb),.22)!important;}
.stApp .stButton>button[kind="secondary"],.stApp [data-testid="stBaseButton-secondary"]:not(.stDownloadButton *){background:var(--bg-card-solid);color:var(--text-primary);border:1px solid var(--border-color);}
.stApp .stButton>button[kind="secondary"] *,.stApp [data-testid="stBaseButton-secondary"]:not(.stDownloadButton *) *{color:var(--text-primary);}
.stApp [data-testid="stExpander"] details,.stApp [data-testid="stStatus"] details{background:var(--bg-card);border-color:var(--border-color);}
.stApp [data-testid="stExpander"] summary:hover{background:rgba(var(--accent-rgb),.10);}
.stApp [role="tab"],.stApp [data-baseweb="tab"]{min-height:46px;color:var(--text-muted)!important;}
.stApp [role="tab"] *,.stApp [data-baseweb="tab"] *{color:inherit!important;}
.stApp [role="tab"][aria-selected="true"],.stApp [data-baseweb="tab"][aria-selected="true"]{color:var(--text-primary)!important;}
.stApp [role="tablist"]{border-color:var(--border-color);}
.stApp [data-baseweb="tab-border"]{background-color:var(--border-color);}
.stApp [data-testid="stFileUploaderDropzone"]{background:var(--dz-bg);border-color:var(--brand-accent);}
.stApp [data-testid="stFileUploaderDropzoneInstructions"] *{color:var(--text-muted)!important;}
.stApp [data-testid="stFileUploaderFile"],.stApp [data-testid="stFileChip"]{background:var(--bg-card-solid)!important;border-radius:10px;}
.stApp [data-testid="stFileUploaderFile"] *,.stApp [data-testid="stFileChip"] *{color:var(--text-primary)!important;}
.stApp label[data-testid="stRadioOption"]:not([data-selected="true"])>div>div:first-child{background-color:var(--bg-input)!important;border-color:var(--border-color)!important;}
.stApp label:has(input[role="switch"]):not(:has(input:checked))>div:first-of-type{background-color:rgba(100,116,139,.55)!important;}
.stApp label:has(input[type="checkbox"]:not([role="switch"])):not(:has(input:checked))>div:first-of-type{background-color:var(--bg-input)!important;border-color:var(--border-color)!important;}
[data-testid="stToast"],[data-testid="stToast"]>div{background:var(--bg-card-solid)!important;color:var(--text-primary)!important;}
[data-testid="stToast"]{border:1px solid var(--border-color);}
[data-testid="stToast"] *{color:var(--text-primary)!important;}
.stApp hr{border-color:var(--border-color)!important;}
.lm-kv,.lm-kv td,.lm-kv th,.lm-kv tr{border-color:var(--border-color)!important;}
.stApp [data-testid="stSlider"] [data-testid="stTickBarMin"],.stApp [data-testid="stSlider"] [data-testid="stTickBarMax"]{color:var(--text-muted);}
"""

# Alerts (st.info / success / warning / error) keep Streamlit's semantic colours when the two themes agree. They are
# recoloured as neutral glass cards (icon colour untouched) in dark portal mode, and in light portal mode when
# Streamlit's own theme is dark.
_ALERT_SELECTORS = (
    '.stApp [data-testid="stAlert"]', '.stApp [data-testid="stAlertContainer"]',
)
_ALERT_TEXT = ('.stApp [data-testid="stAlert"] :is(p,li,strong,em,code)',
               '.stApp [data-testid="stAlertContainer"] :is(p,li,strong,em,code)')


def _alert_css(prefix: str) -> str:
    box = ",".join(prefix + sel for sel in _ALERT_SELECTORS)
    txt = ",".join(prefix + sel for sel in _ALERT_TEXT)
    return (box + "{background:var(--bg-card)!important;border:1px solid var(--border-color);border-radius:var(--radius-sm);}\n"
            + txt + "{color:var(--text-primary)!important;}\n")


# Dark-only: the portal's own components and a few Streamlit leftovers
_DARK_PORTAL_CSS = r"""
.stApp code{background:rgba(148,163,184,.18);color:#fbcfe8;}
.stApp [data-testid="stImage"] img{box-shadow:var(--shadow);}
.lm-good{background:rgba(22,163,74,.20);color:#6ee7b7;}
.lm-warn{background:rgba(217,119,6,.20);color:#fcd34d;}
.lm-bad{background:rgba(220,38,38,.22);color:#fda4af;}
.lm-neutral{background:rgba(148,163,184,.22);color:#cbd5e1;}
.lm-allergen{background:rgba(220,38,38,.16);color:#fda4af;border-color:rgba(220,38,38,.38);box-shadow:none;}
.lm-allergen.cos{background:rgba(168,85,247,.18);color:#d8b4fe;border-color:rgba(168,85,247,.4);}
.lm-allergen.trace{background:rgba(217,119,6,.16);color:#fcd34d;border-color:rgba(217,119,6,.4);}
.lm-allergen.safe{background:rgba(22,163,74,.18);color:#6ee7b7;border-color:rgba(22,163,74,.4);}
.lm-allergen.none{background:rgba(148,163,184,.16);color:#cbd5e1;border-color:rgba(148,163,184,.32);}
.lm-hcard .img{background:linear-gradient(135deg,#1e293b,#334155);}
.lm-ingtext{background:rgba(148,163,184,.10);}
.lm-rule.fail{background:rgba(220,38,38,.12);}
.lm-rule.review{background:rgba(217,119,6,.12);}
.lm-viol{background:rgba(220,38,38,.14);}
.lm-hdr-good{color:#6ee7b7;}
.lm-hdr-warn{color:#fcd34d;}
.lm-hdr-bad{color:#fda4af;}
.lm-hdr-info{color:var(--accent-text);}
.lm-flash-a::after,.lm-flash-b::after{background:rgba(var(--accent-rgb),.30);}
"""

# ------------------------------------------------------------------------------
# Native-theme mismatch: canvas / chart widgets cannot be restyled with CSS, so they are colour-inverted when the
# portal theme differs from Streamlit's own theme. The helper script sets html[data-lm-native] by probing it.
# ------------------------------------------------------------------------------

_MISMATCH_FILTER = (
    '{filter:invert(1) hue-rotate(180deg);}'
)
_SELECTORS_INVERTED = (
    '[data-testid="stDataFrame"],[data-testid="stArrowVegaLiteChart"],[data-testid="stVegaLiteChart"]'
)


def _mismatch_css(dark: bool) -> str:
    native_needed = "light" if dark else "dark"       # dark portal on a light native theme (or the reverse) -> invert
    sels = ",".join(f'html[data-lm-native="{native_needed}"] {s}' for s in _SELECTORS_INVERTED.split(","))
    return sels + _MISMATCH_FILTER


# ------------------------------------------------------------------------------
# Helper script (zero-height iframe, constant content so it is NOT reloaded on every rerun)
# ------------------------------------------------------------------------------

_JS = """
<script>
(function () {
  try {
    var P = window.parent, D = P.document;
    if (!D || !D.body) { return; }

    /* ---- 1. probe Streamlit's own (native) theme: body text is light on a dark theme ---- */
    function lum(c) {
      var m = (c || '').match(/[\\d.]+/g);
      if (!m || m.length < 3) { return null; }
      return (0.2126 * m[0] + 0.7152 * m[1] + 0.0722 * m[2]) / 255;
    }
    function probe() {
      var l = lum(P.getComputedStyle(D.body).color);
      var dark = (l === null) ? P.matchMedia('(prefers-color-scheme: dark)').matches : (l > 0.5);
      D.documentElement.setAttribute('data-lm-native', dark ? 'dark' : 'light');
    }
    probe();

    /* ---- 2. clean up handlers from a previous load of this script ---- */
    var old = P.__lmHandlers;
    if (old) {
      D.removeEventListener('scroll', old.scroll, true);
      D.removeEventListener('click', old.click, true);
      ['dragenter', 'dragover'].forEach(function (n) { D.removeEventListener(n, old.dragOn, true); });
      ['dragleave', 'drop'].forEach(function (n) { D.removeEventListener(n, old.dragOff, true); });
      D.removeEventListener('visibilitychange', old.vis, false);
    }

    /* ---- 3. back-to-top button ---- */
    var btn = D.getElementById('lm-top-btn');
    if (!btn) {
      btn = D.createElement('button');
      btn.id = 'lm-top-btn';
      btn.type = 'button';
      btn.title = 'Back to top';
      btn.setAttribute('aria-label', 'Back to top');
      btn.innerHTML = '<span aria-hidden="true">&#8593;</span>';
      D.body.appendChild(btn);
    }
    function reduced() { return P.matchMedia('(prefers-reduced-motion: reduce)').matches; }
    function scrollers() {
      var out = [];
      ['[data-testid="stMain"]', 'section.main', '.main', '[data-testid="stAppViewContainer"]'].forEach(function (s) {
        var el = D.querySelector(s);
        if (el && out.indexOf(el) < 0) { out.push(el); }
      });
      return out;
    }
    function toTop() {
      var behavior = reduced() ? 'auto' : 'smooth';
      scrollers().forEach(function (el) {
        if (el.scrollTop > 0) { try { el.scrollTo({ top: 0, behavior: behavior }); } catch (e) { el.scrollTop = 0; } }
      });
      try { P.scrollTo({ top: 0, behavior: behavior }); } catch (e) { P.scrollTo(0, 0); }
    }
    btn.onclick = toTop;
    function currentTop() {
      var t = 0;
      scrollers().forEach(function (el) { t = Math.max(t, el.scrollTop || 0); });
      var se = D.scrollingElement;
      return Math.max(t, se ? se.scrollTop : 0, P.pageYOffset || 0);
    }
    function onScroll() {
      if (currentTop() > 320) { btn.classList.add('lm-show'); } else { btn.classList.remove('lm-show'); }
    }
    onScroll();

    /* ---- 4. jump anchors in the sticky header ---- */
    function onClick(e) {
      var a = e.target && e.target.closest ? e.target.closest('a.lm-jump') : null;
      if (!a) { return; }
      e.preventDefault();
      var id = (a.getAttribute('href') || '').replace('#', '');
      var target = id ? D.getElementById(id) : null;
      if (target) { target.scrollIntoView({ behavior: reduced() ? 'auto' : 'smooth', block: 'start' }); }
    }

    /* ---- 5. drag-over feedback on the file dropzone ---- */
    function zoneOf(e) {
      return e.target && e.target.closest ? e.target.closest('[data-testid="stFileUploaderDropzone"]') : null;
    }
    function dragOn(e) { var z = zoneOf(e); if (z) { z.classList.add('lm-drag'); } }
    function dragOff() {
      var zs = D.querySelectorAll('[data-testid="stFileUploaderDropzone"].lm-drag');
      for (var i = 0; i < zs.length; i++) { zs[i].classList.remove('lm-drag'); }
    }
    function vis() { if (!D.hidden) { probe(); } }

    D.addEventListener('scroll', onScroll, true);
    D.addEventListener('click', onClick, true);
    ['dragenter', 'dragover'].forEach(function (n) { D.addEventListener(n, dragOn, true); });
    ['dragleave', 'drop'].forEach(function (n) { D.addEventListener(n, dragOff, true); });
    D.addEventListener('visibilitychange', vis, false);
    P.__lmHandlers = { scroll: onScroll, click: onClick, dragOn: dragOn, dragOff: dragOff, vis: vis };
    try { P.matchMedia('(prefers-color-scheme: dark)').addEventListener('change', probe); } catch (e) {}
  } catch (err) { /* never break the app because of cosmetics */ }
})();
</script>
"""


# ------------------------------------------------------------------------------
# Injection
# ------------------------------------------------------------------------------

def _one_line(css: str) -> str:
    """Collapses CSS to a single line so Streamlit's markdown never splits the <style> block on a blank line."""
    return "".join(line.strip() for line in css.strip().splitlines())


def build_css(dark: bool) -> str:
    parts = [_TOKENS, _DARK_VARS if dark else _LIGHT_VARS, _BASE_CSS, _WIDGET_CSS,
             _alert_css("" if dark else 'html[data-lm-native="dark"] ')]
    if dark:
        parts.append(_DARK_PORTAL_CSS)
    parts.append(_mismatch_css(dark))
    return "<style>" + _one_line("\n".join(parts)) + "</style>"


def inject_theme(dark: bool = False) -> None:
    """Injects the theme CSS (after the page's own CSS so it wins ties) and the zero-height helper script."""
    st.markdown(build_css(bool(dark)), unsafe_allow_html=True)
    components.html(_JS, height=0)


def render_dark_mode_toggle() -> bool:
    """Sidebar toggle bound to st.session_state['dark_mode']; the theme switches with a 250 ms colour transition."""
    st.session_state.setdefault("dark_mode", False)
    return st.toggle("\U0001f319 Dark mode", key="dark_mode",
                     help="Switch the whole portal between light and dark theme.")


# ------------------------------------------------------------------------------
# Small HTML helpers
# ------------------------------------------------------------------------------

def _esc(value) -> str:
    return _html.escape(str(value)).replace("$", "&#36;")


def stagger_style(i: int, cap: int = 12) -> str:
    """style attribute that staggers an entrance animation (animation-delay = --i * 45 ms)."""
    return f'style="--i:{max(0, min(int(i), cap))}"'


def flash_class(n: int) -> str:
    """Alternating class name: changing the value restarts the CSS animation (React keeps the node alive)."""
    return "lm-flash-a" if int(n) % 2 == 0 else "lm-flash-b"


_STATES = {
    "idle": ("\u25cb", "Idle", "neutral"),
    "scanning": ("", "Scanning", "info"),
    "passed": ("\u2714", "Passed", "good"),
    "violation": ("\u2716", "Violation", "bad"),
    "review": ("\u26a0", "Needs review", "warn"),
}


def state_pill(state: str, text: str = "") -> str:
    """Pose-to-pose status badge: idle | scanning | passed | violation | review."""
    icon, default, tone = _STATES.get(state, _STATES["idle"])
    dot = '<span class="dot"></span>' if state == "scanning" else (f"<span>{icon}</span>" if icon else "")
    return (f'<span class="lm-badge lm-{tone} lm-state {state}">{dot}<span>{_esc(text or default)}</span></span>')


# ------------------------------------------------------------------------------
# Miller's law: group the 7 Rule 6 cards into 3 clusters
# ------------------------------------------------------------------------------

CLUSTERS = (
    (0, "Product & Pricing", "Generic name \u00b7 MRP \u00b7 Net quantity"),
    (3, "Dates & Origin", "Mfg. / expiry \u00b7 Country of origin"),
    (5, "Accountability", "Consumer care \u00b7 Manufacturer / packer"),
)


def cluster_heading(idx: int) -> str:
    """Heading HTML when rule index `idx` starts a cluster, else ''."""
    for start, title, sub in CLUSTERS:
        if idx == start:
            return (f'<div class="lm-cluster" {stagger_style(idx)}><span class="t">{_esc(title)}</span>'
                    f'<span class="s">{_esc(sub)}</span></div>')
    return ""


# ------------------------------------------------------------------------------
# Sticky header (21)
# ------------------------------------------------------------------------------

def sticky_header_html(portal: str, page_title: str = "", score=None, verdict=None, anchors=(), scanning: bool = False) -> str:
    inspector = portal == "inspector"
    portal_cls = "insp" if inspector else "cons"
    portal_txt = "\U0001f6e1\ufe0f Inspector Portal" if inspector else "\U0001f464 Consumer Portal"
    portal_html = f'<span class="lm-hdr-portal {portal_cls}">{portal_txt}</span>'
    page_html = f'<span class="lm-hdr-page">{_esc(page_title)}</span>' if page_title else ""
    if scanning:
        pill = '<span class="lm-hdr-pill lm-hdr-info"><span class="dot live"></span>Scanning with Gemini Vision\u2026</span>'
    elif score is None:
        pill = '<span class="lm-hdr-pill lm-hdr-idle"><span class="dot"></span>No scan loaded</span>'
    else:
        tone = {"COMPLIANT": "good", "NON_COMPLIANT": "bad"}.get(str(verdict), "warn")
        word = {"COMPLIANT": "Compliant", "NON_COMPLIANT": "Non-compliant"}.get(str(verdict), "Needs review")
        pill = (f'<span class="lm-hdr-pill lm-hdr-{tone}"><span class="dot"></span>'
                f'Last scan {float(score):g}% \u00b7 {word}</span>')
    jumps = "".join(f'<a class="lm-jump" href="#{_esc(aid)}">{_esc(label)}</a>' for aid, label in anchors)
    jump_html = f'<span class="lm-hdr-jumps">{jumps}</span>' if jumps else ""
    return f'<div class="lm-hdr" id="lm-top">{portal_html}{page_html}{pill}{jump_html}</div>'


def render_sticky_header(portal: str, page_title: str = "", score=None, verdict=None, anchors=(),
                         scanning: bool = False, target=None) -> None:
    """Draws the header. `target` may be an st.empty() slot so the app can redraw it when a scan starts / finishes."""
    (target if target is not None else st).markdown(
        sticky_header_html(portal, page_title, score, verdict, anchors, scanning), unsafe_allow_html=True)


# ------------------------------------------------------------------------------
# Doherty threshold: instant skeleton + 'scanning' flag while Gemini Vision works (16, 3, 8)
# ------------------------------------------------------------------------------

def scanning_card_html() -> str:
    html_ = (
        '<div class="lm-scanning" role="status" aria-live="polite">'
        '<div class="lm-card lm-tone-info lm-spot lm-scan-card"><div class="lm-beam"></div>'
        '<div class="lm-scan-head"><span class="lm-rocket">\U0001f680</span>'
        '<div><div class="lm-metric-label">Gemini Vision is reading your product</div>'
        '<div class="lm-metric-sub">Reading text \u00b7 checking the 7 declarations \u00b7 scanning allergens</div></div>'
        '<span class="lm-livepulse"></span></div>'
        '<div class="lm-skel-grid"><div class="lm-skel ring"></div>'
        '<div class="lm-skel-lines"><div class="lm-skel line" style="width:78%"></div>'
        '<div class="lm-skel line" style="width:92%"></div><div class="lm-skel line" style="width:56%"></div></div></div>'
        '<div class="lm-skel row"></div><div class="lm-skel row"></div><div class="lm-skel row"></div>'
        '</div></div>'
    )
    return html_


@contextlib.contextmanager
def scanning_overlay():
    """
    Shows the skeleton card the moment a scan starts (well under 100 ms) and ALWAYS removes it afterwards, also when
    the scan raises. While it is on screen the other panels are dimmed (staging the focus).
    """
    slot = st.empty()
    slot.markdown(scanning_card_html(), unsafe_allow_html=True)
    try:
        yield
    finally:
        slot.empty()


# ------------------------------------------------------------------------------
# Postel's law: be liberal in what you accept (search / lookup inputs)
# ------------------------------------------------------------------------------

def normalize_complaint_id(raw) -> str:
    """'cmp 1001', 'CMP\u20131001', '#1001', '1001' -> 'CMP-1001'. Anything else is returned stripped / upper-cased."""
    text = str(raw or "").strip().upper()
    core = re.sub(r"[^A-Z0-9]", "", text)
    m = re.fullmatch(r"(?:CMP)?(\d{1,12})", core)
    return f"CMP-{m.group(1)}" if m else text


def normalize_inspection_id(raw) -> str:
    """'insp101', 'INSP 101', 'insp\u2013101' -> 'INSP-101'; other text unchanged."""
    text = str(raw or "").strip()
    m = re.fullmatch(r"(?i)\s*insp\W*(\d{1,12})\s*", text)
    return f"INSP-{m.group(1)}" if m else text


def phone_digits(raw) -> str:
    """Last 10 digits of an Indian phone number written any way ('+91 98450-12345', '098450 12345'); '' if not a phone."""
    digits = re.sub(r"\D", "", str(raw or ""))
    return digits[-10:] if len(digits) >= 10 else ""


def find_complaints_by_contact(raw, complaints) -> list:
    """Complaints whose stored contact matches the typed phone number or e-mail (format-insensitive)."""
    text = str(raw or "").strip()
    if not text:
        return []
    phone = phone_digits(text)
    email = text.lower() if re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", text) else ""
    out = []
    for c in complaints or []:
        contact = str(c.get("contact") or "")
        if (phone and phone_digits(contact) == phone) or (email and contact.strip().lower() == email):
            out.append(c)
    return out


_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], start=1)}


def _month_range(year: int, month: int):
    first = datetime.date(year, month, 1)
    nxt = datetime.date(year + (month == 12), (month % 12) + 1, 1)
    return first.isoformat(), (nxt - datetime.timedelta(days=1)).isoformat()


def _year(y: str) -> int:
    n = int(y)
    return n + 2000 if n < 100 else n


def parse_date_query(raw):
    """
    Understands '15/12/2026', '15-12-26', '15.12.2026', '2026-12-15', '2026/12/15', '15 Dec 2026', 'December 15, 2026',
    and month-level '12/2026', '2026-12', 'Dec 2026'. Returns (date_from_iso, date_to_iso) or None. Day-first (Indian).
    """
    q = str(raw or "").strip().lower().replace(",", " ")
    q = re.sub(r"\s+", " ", q)
    if not q:
        return None
    try:
        m = re.fullmatch(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", q)                 # 2026-12-15
        if m:
            d = datetime.date(int(m[1]), int(m[2]), int(m[3]))
            return d.isoformat(), d.isoformat()
        m = re.fullmatch(r"(\d{1,2})[-/. ](\d{1,2})[-/. ](\d{2}|\d{4})", q)         # 15/12/2026
        if m:
            d = datetime.date(_year(m[3]), int(m[2]), int(m[1]))
            return d.isoformat(), d.isoformat()
        m = re.fullmatch(r"(\d{1,2}) ([a-z]{3,9}) (\d{2}|\d{4})", q)               # 15 dec 2026
        if m and m[2][:3] in _MONTHS:
            d = datetime.date(_year(m[3]), _MONTHS[m[2][:3]], int(m[1]))
            return d.isoformat(), d.isoformat()
        m = re.fullmatch(r"([a-z]{3,9}) (\d{1,2}) (\d{2}|\d{4})", q)               # december 15 2026
        if m and m[1][:3] in _MONTHS:
            d = datetime.date(_year(m[3]), _MONTHS[m[1][:3]], int(m[2]))
            return d.isoformat(), d.isoformat()
        m = re.fullmatch(r"(\d{4})[-/.](\d{1,2})", q)                               # 2026-12
        if m:
            return _month_range(int(m[1]), int(m[2]))
        m = re.fullmatch(r"(\d{1,2})[-/.](\d{4})", q)                               # 12/2026
        if m:
            return _month_range(int(m[2]), int(m[1]))
        m = re.fullmatch(r"([a-z]{3,9}) (\d{4})", q)                                # dec 2026
        if m and m[1][:3] in _MONTHS:
            return _month_range(int(m[2]), _MONTHS[m[1][:3]])
    except ValueError:                                                              # e.g. 31/02/2026
        return None
    return None


_PRICE_RE = re.compile(r"(?i)^\s*(?:m\.?\s*r\.?\s*p\.?|rs\.?|inr|\u20b9)?\s*[:\-]?\s*(\d[\d,]*(?:\.\d+)?)\s*(?:/-|only)?\s*$")


def price_variants(raw) -> list:
    """'\u20b9 120/-', 'Rs.120', 'MRP: 1,250.00' -> ['120'], ['120'], ['1250.00', '1250']."""
    m = _PRICE_RE.match(str(raw or ""))
    if not m:
        return []
    num = m.group(1).replace(",", "")
    out = [num]
    if "." in num:
        trimmed = num.rstrip("0").rstrip(".")
        if trimmed and trimmed != num:
            out.append(trimmed)
    return out


def history_query_fallbacks(raw) -> list:
    """
    Ordered alternatives for Scan History search, tried only when the typed text finds nothing. Each item is a dict of
    keyword overrides for search_scan_history: {'query': ...} or {'query': '', 'date_from': ..., 'date_to': ...}.
    """
    q = str(raw or "").strip()
    if not q:
        return []
    out = []
    norm = normalize_inspection_id(q)
    if norm != q:
        out.append({"query": norm})
    rng = parse_date_query(q)
    if rng:
        out.append({"query": "", "date_from": rng[0], "date_to": rng[1]})
    for v in price_variants(q):
        if v != q:
            out.append({"query": v})
    return out
