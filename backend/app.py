import base64
import csv
import hashlib
import hmac
import html
import io
import json
import os
import re
import socket
import sys
import threading
import time
import tomllib
from pathlib import Path
from typing import get_args

import pandas as pd
import requests
import streamlit as st
import uvicorn

_BACKEND_DIR = Path(__file__).resolve().parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from schemas import WARDS, Department, strip_exif_metadata

API = os.getenv("API_URL", "http://127.0.0.1:8000")
_LOCAL_SECRETS_PATH = _BACKEND_DIR / ".streamlit" / "secrets.toml"

st.set_page_config(page_title="CivicTriage AI", page_icon="🏛️", layout="wide")


def _sync_secrets_to_env() -> None:
    """Copy st.secrets (and backend/.streamlit/secrets.toml) scalar keys into os.environ if missing."""
    sources: list[dict] = []
    try:
        sources.append(dict(st.secrets))
    except Exception:
        pass
    if _LOCAL_SECRETS_PATH.is_file():
        try:
            with _LOCAL_SECRETS_PATH.open("rb") as f:
                sources.append(tomllib.load(f))
        except Exception:
            pass

    for src in sources:
        for k, v in src.items():
            if isinstance(v, (str, int, float, bool)):
                key_name = str(k)
                val_str = str(v).strip()
                if val_str and not os.environ.get(key_name, "").strip():
                    os.environ[key_name] = val_str

    if os.environ.get("OFFICER_KEY") and not os.environ.get("OFFICER_API_KEY"):
        os.environ["OFFICER_API_KEY"] = os.environ["OFFICER_KEY"]
    elif os.environ.get("OFFICER_API_KEY") and not os.environ.get("OFFICER_KEY"):
        os.environ["OFFICER_KEY"] = os.environ["OFFICER_API_KEY"]


def _port_open(host: str = "127.0.0.1", port: int = 8000) -> bool:
    try:
        with socket.create_connection((host, port), timeout=0.3):
            return True
    except OSError:
        return False


@st.cache_resource
def ensure_api_server() -> bool:
    """Start embedded FastAPI backend on 127.0.0.1:8000 if nothing is listening yet."""
    _sync_secrets_to_env()
    if _port_open("127.0.0.1", 8000):
        return True

    def _run_uvicorn():
        uvicorn.run("api_server:app", host="127.0.0.1", port=8000, log_level="warning")

    threading.Thread(target=_run_uvicorn, daemon=True).start()
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        try:
            r = requests.get("http://127.0.0.1:8000/health", timeout=0.4)
            if r.ok:
                return True
        except requests.RequestException:
            pass
        if _port_open("127.0.0.1", 8000):
            return True
        time.sleep(0.1)
    return _port_open("127.0.0.1", 8000)


_sync_secrets_to_env()
ensure_api_server()

st.markdown(
    """
    <style>
      .ct-hero {
        background: linear-gradient(135deg, #0b3c49 0%, #146375 100%);
        color: #ffffff;
        padding: 1.1rem 1.4rem;
        border-radius: 12px;
        margin-bottom: 1rem;
      }
      .ct-hero h1 { margin: 0; font-size: 1.85rem; letter-spacing: -0.02em; }
      .ct-hero p { margin: 0.25rem 0 0 0; opacity: 0.9; font-size: 0.95rem; }
      .ct-receipt {
        background: #f6fbfc;
        color: #0f172a;
        border: 1.5px solid #0d6e82;
        border-radius: 12px;
        padding: 1.15rem 1.3rem;
        margin-bottom: 1rem;
      }
      .ct-receipt code {
        color: #0b3c49;
        background: #e6f2f5;
        padding: 0.1rem 0.35rem;
        border-radius: 4px;
      }
      .ct-receipt-title {
        font-weight: 700;
        color: #0b3c49;
        font-size: 1.08rem;
        margin-bottom: 0.55rem;
      }
      .ct-hash {
        font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
        font-size: 0.82rem;
        background: #e6f2f5;
        color: #0b3c49;
        padding: 0.25rem 0.45rem;
        border-radius: 6px;
        word-break: break-all;
      }
      .ct-badge {
        display: inline-block;
        padding: 0.18rem 0.55rem;
        border-radius: 999px;
        font-size: 0.78rem;
        font-weight: 600;
        margin-right: 0.35rem;
      }
      .sla-on_track { background: #e6f6ec; color: #166534; border: 1px solid #86efac; }
      .sla-warning { background: #fef3c7; color: #92400e; border: 1px solid #fcd34d; }
      .sla-breached { background: #fee2e2; color: #991b1b; border: 1px solid #fca5a5; }
      .sla-resolved { background: #e0f2fe; color: #075985; border: 1px solid #7dd3fc; }
      .eng-gemini { background: #ede9fe; color: #5b21b6; border: 1px solid #c4b5fd; }
      .eng-fallback { background: #f1f5f9; color: #334155; border: 1px solid #cbd5e1; }
      .kw-chip {
        display: inline-block;
        background: #fef9c3;
        color: #713f12;
        border: 1px solid #fde047;
        border-radius: 6px;
        padding: 0.1rem 0.45rem;
        font-size: 0.78rem;
        font-weight: 600;
        margin: 0.1rem 0.25rem 0.1rem 0;
      }
      mark.ct-hl {
        background: #fef08a;
        color: #1e293b;
        padding: 0.05rem 0.2rem;
        border-radius: 4px;
        font-weight: 600;
      }
      .ct-stepper {
        display: flex;
        gap: 0.5rem;
        margin: 0.9rem 0 1.1rem 0;
        flex-wrap: wrap;
      }
      .ct-step {
        flex: 1;
        min-width: 135px;
        border-radius: 10px;
        padding: 0.7rem 0.75rem;
        border: 1px solid #cbd5e1;
        background: #f8fafc;
      }
      .ct-step-completed {
        background: #ecfdf5;
        border-color: #10b981;
      }
      .ct-step-current {
        background: #eff6ff;
        border: 2px solid #0284c7;
      }
      .ct-step-title { font-weight: 700; font-size: 0.86rem; color: #0f172a; }
      .ct-step-state { font-size: 0.74rem; color: #475569; margin-top: 0.15rem; }
      .ct-step-msg { font-size: 0.8rem; color: #334155; margin-top: 0.35rem; }
    </style>
    """,
    unsafe_allow_html=True,
)


def _get_secret(key: str, default: str = "") -> str:
    val = os.getenv(key, "").strip()
    if val:
        return val
    try:
        sval = str(st.secrets.get(key, "")).strip()
        if sval:
            return sval
    except Exception:
        pass
    if _LOCAL_SECRETS_PATH.is_file():
        try:
            with _LOCAL_SECRETS_PATH.open("rb") as f:
                data = tomllib.load(f)
            tval = str(data.get(key, "")).strip()
            if tval:
                return tval
        except Exception:
            pass
    return default


def _load_officer_hashes() -> dict[str, str]:
    """Load officer_id -> 'salt$sha256' from environment variables, st.secrets, or local secrets.toml."""
    records: dict[str, str] = {}
    env_json = os.getenv("OFFICER_CREDENTIALS_JSON", "").strip()
    if env_json:
        try:
            parsed = json.loads(env_json)
            if isinstance(parsed, dict):
                records.update({str(k): str(v) for k, v in parsed.items()})
        except Exception:
            pass
    env_hash = os.getenv("OFFICER_PASSWORD_HASH", "").strip()
    env_id = os.getenv("OFFICER_ID", "").strip()
    if env_id and env_hash:
        salt = os.getenv("OFFICER_PASSWORD_SALT", "").strip()
        records[env_id] = f"{salt}${env_hash}" if "$" not in env_hash and salt else env_hash
    try:
        if "officers" in st.secrets:
            for k, v in dict(st.secrets["officers"]).items():
                records[str(k)] = str(v)
    except Exception:
        pass
    if _LOCAL_SECRETS_PATH.is_file():
        try:
            with _LOCAL_SECRETS_PATH.open("rb") as f:
                data = tomllib.load(f)
            if isinstance(data.get("officers"), dict):
                for k, v in data["officers"].items():
                    records.setdefault(str(k), str(v))
        except Exception:
            pass
    return records


def verify_officer_credentials(officer_id: str, password_or_key: str) -> bool:
    clean_id = officer_id.strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{3,30}", clean_id) or not password_or_key:
        return False
    records = _load_officer_hashes()
    stored = records.get(clean_id)
    if stored and "$" in stored:
        salt, expected_hash = stored.split("$", 1)
        computed = hashlib.sha256((salt + password_or_key).encode("utf-8")).hexdigest()
        if hmac.compare_digest(computed, expected_hash.strip().lower()):
            return True
    api_key = _get_secret("OFFICER_API_KEY")
    if api_key and hmac.compare_digest(password_or_key.strip().encode("utf-8"), api_key.encode("utf-8")):
        return True
    return False


def call(method, path, **kw):
    try:
        r = requests.request(method, API + path, timeout=30, **kw)
        if r.ok:
            return r.json()
        d = r.json().get("detail")
        st.error("; ".join(x["msg"] for x in d) if isinstance(d, list) else d)
    except (requests.RequestException, ValueError):
        st.error("Cannot reach the API. Check that api_server is running.")
    return None


def call_bytes(path, **kw):
    try:
        r = requests.get(API + path, timeout=20, **kw)
        if r.ok:
            return r.content
    except requests.RequestException:
        pass
    return None


def highlight_keywords(text: str, keywords: list[str]) -> str:
    escaped = html.escape(text)
    clean_kws = sorted({k.strip() for k in keywords if k and k.strip()}, key=len, reverse=True)
    if not clean_kws:
        return escaped
    pattern = re.compile(r"\b(" + "|".join(re.escape(html.escape(k)) for k in clean_kws) + r")\b", re.I)
    return pattern.sub(lambda m: f"<mark class='ct-hl'>{m.group(0)}</mark>", escaped)


def build_receipt_txt(receipt: dict) -> str:
    lines = [
        "==========================================",
        "       CIVICTRIAGE AI - GRIEVANCE RECEIPT ",
        "==========================================",
        f"Tracking ID          : {receipt['tracking_id']}",
        f"Ward                 : {receipt['ward']}",
        f"Timestamp (UTC)      : {receipt['created_at']}",
        f"Status               : {receipt['status']}",
        f"Ledger Receipt Hash  : {receipt['ledger_hash']}",
    ]
    if receipt.get("photo_attached"):
        lines.append(f"Photo Evidence SHA256: {receipt.get('photo_sha256', '')} (EXIF stripped)")
    lines.append("==========================================")
    return "\n".join(lines) + "\n"


# Session state defaults for strict RBAC
st.session_state.setdefault("officer_authenticated", False)
st.session_state.setdefault("officer_id", "")
st.session_state.setdefault("show_officer_login", False)

st.markdown(
    """
    <div class="ct-hero">
      <h1>CivicTriage AI</h1>
      <p>Tamper-Evident Municipal Grievance Intake, AI Decision Support &amp; SLA Governance</p>
    </div>
    """,
    unsafe_allow_html=True,
)

# Sidebar: Strict Role-Based Access Control (zero pre-filled keys or credentials)
with st.sidebar:
    st.subheader("Municipal Portal")
    if st.session_state.officer_authenticated:
        st.success(f"Officer Authenticated: **{st.session_state.officer_id}**")
        if st.button("Logout", use_container_width=True):
            st.session_state.officer_authenticated = False
            st.session_state.officer_id = ""
            st.session_state.show_officer_login = False
            st.rerun()
    else:
        st.caption("Public Citizen Portal is active. Municipal staff can sign in below.")
        if not st.session_state.show_officer_login:
            if st.button("Officer Portal Login", use_container_width=True):
                st.session_state.show_officer_login = True
                st.rerun()
        else:
            with st.form("officer_login_form", clear_on_submit=False):
                login_id = st.text_input("Officer ID", value="", placeholder="Enter Officer ID")
                login_pw = st.text_input(
                    "Officer Key / Password", value="", type="password", placeholder="Enter officer key or password"
                )
                c1, c2 = st.columns(2)
                submitted = c1.form_submit_button("Sign In", type="primary", use_container_width=True)
                cancelled = c2.form_submit_button("Cancel", use_container_width=True)
            if cancelled:
                st.session_state.show_officer_login = False
                st.rerun()
            if submitted:
                if not _load_officer_hashes() and not _get_secret("OFFICER_API_KEY"):
                    st.error("Officer credentials are not configured on the server.")
                elif verify_officer_credentials(login_id, login_pw):
                    st.session_state.officer_authenticated = True
                    st.session_state.officer_id = login_id.strip()
                    st.session_state.show_officer_login = False
                    st.rerun()
                else:
                    st.error("Invalid Officer ID or officer key / password.")

# Role-separated navigation: Public sees ONLY 2 tabs; Officers unlock 4 governance tabs
if st.session_state.officer_authenticated:
    tab_submit, tab_track, tab_queue, tab_clusters, tab_analytics, tab_ledger = st.tabs(
        [
            "Submit Grievance",
            "Track Status",
            "Officer Queue",
            "Spatial Clusters",
            "Executive Analytics",
            "SHA-256 Audit Ledger",
        ]
    )
else:
    tab_submit, tab_track = st.tabs(["Submit Grievance", "Track Status"])
    tab_queue = tab_clusters = tab_analytics = tab_ledger = None


# ---------------------------------------------------------------------------
# Tab 1: Citizen Submit Grievance
# ---------------------------------------------------------------------------
with tab_submit:
    n = st.session_state.setdefault("n", 0)

    if "last_receipt" in st.session_state and st.session_state.last_receipt:
        rc = st.session_state.last_receipt
        photo_note = (
            "<div style='margin-top:0.4rem;font-size:0.85rem;color:#166534;'>"
            "Photo evidence attached (EXIF GPS/device metadata stripped).</div>"
            if rc.get("photo_attached")
            else ""
        )
        st.markdown(
            f"<div class='ct-receipt'>"
            f"<div class='ct-receipt-title'>Digital Grievance Receipt</div>"
            f"<div><strong>Tracking ID:</strong> <code>{html.escape(rc['tracking_id'])}</code> &nbsp;|&nbsp; "
            f"<strong>Ward:</strong> {html.escape(rc['ward'])} &nbsp;|&nbsp; "
            f"<strong>Timestamp (UTC):</strong> {html.escape(rc['created_at'])}</div>"
            f"<div style='margin-top:0.45rem;'><strong>SHA-256 Ledger Receipt Hash:</strong><br>"
            f"<span class='ct-hash'>{html.escape(rc['ledger_hash'])}</span></div>"
            f"{photo_note}</div>",
            unsafe_allow_html=True,
        )
        d1, d2, _ = st.columns([1, 1, 2])
        d1.download_button(
            "Download Receipt (.txt)",
            data=build_receipt_txt(rc),
            file_name=f"{rc['tracking_id']}_receipt.txt",
            mime="text/plain",
            use_container_width=True,
        )
        d2.download_button(
            "Download Receipt (.json)",
            data=json.dumps(rc, indent=2),
            file_name=f"{rc['tracking_id']}_receipt.json",
            mime="application/json",
            use_container_width=True,
        )

    st.subheader("Lodge a Municipal Grievance")
    text = st.text_area(
        "Complaint",
        value="",
        key=f"t{n}",
        placeholder="Describe the civic issue and nearest landmark...",
        height=130,
    )
    col_p, col_w = st.columns(2)
    phone = col_p.text_input("Mobile Number", value="", key=f"p{n}", placeholder="10-digit mobile number")
    ward = col_w.selectbox("Ward", WARDS, index=None, key=f"w{n}", placeholder="Select your ward")

    photo = st.file_uploader(
        "Optional Photo Evidence (JPG/PNG — EXIF GPS & device metadata automatically stripped)",
        type=["jpg", "jpeg", "png"],
        key=f"img{n}",
    )

    if st.button("Submit Grievance", type="primary"):
        payload = {
            "source_channel": "CITIZEN_APP",
            "complaint_text": text,
            "mobile_number": phone,
            "ward": ward or "",
        }
        photo_ok = True
        if photo is not None:
            try:
                clean_bytes, _ = strip_exif_metadata(photo.getvalue())
                payload["photo_base64"] = base64.b64encode(clean_bytes).decode("ascii")
                payload["photo_filename"] = photo.name
            except ValueError as ve:
                st.error(str(ve))
                photo_ok = False

        if photo_ok:
            res = call("POST", "/api/grievances", json=payload)
            if res:
                st.session_state.last_receipt = res
                st.session_state.n += 1  # Reset all widgets cleanly to blank
                st.rerun()


# ---------------------------------------------------------------------------
# Tab 2: Citizen Track Status (5-Stage Progress Timeline)
# ---------------------------------------------------------------------------
with tab_track:
    st.subheader("Track Grievance Status")
    with st.form("track_form", clear_on_submit=True):
        tid_input = st.text_input("Tracking ID", value="", placeholder="CT-XXXXXXXXXX")
        go = st.form_submit_button("Check Status", type="primary")
    if go and tid_input.strip():
        res = call("GET", f"/api/track/{requests.utils.quote(tid_input.strip(), safe='')}")
        if res:
            st.session_state.last_track = res

    if st.session_state.get("last_track"):
        tr = st.session_state.last_track
        sla = tr.get("sla", {})
        dept_txt = tr["department"].replace("_", " ") if tr.get("department") else "Pending Officer Verification"
        st.markdown(
            f"**Tracking ID:** `{tr['tracking_id']}` &nbsp;|&nbsp; **Ward:** {tr['ward']} &nbsp;|&nbsp; "
            f"**Department:** {dept_txt} &nbsp;|&nbsp; **Current Stage:** {tr['stage_label']}"
        )
        if sla:
            st.caption(f"21-Day Municipal SLA Status: {sla.get('badge', '')} (Deadline: {sla.get('deadline', '')[:10]})")

        step_cards = []
        for stp in tr.get("timeline", []):
            css_cls = (
                "ct-step-completed"
                if stp["state"] == "completed"
                else ("ct-step-current" if stp["state"] == "current" else "")
            )
            icon = "✅" if stp["state"] == "completed" else ("🔵" if stp["state"] == "current" else "⚪")
            ts_str = stp["timestamp"][:19].replace("T", " ") + " UTC" if stp.get("timestamp") else "Pending"
            step_cards.append(
                f"<div class='ct-step {css_cls}'>"
                f"<div class='ct-step-title'>{icon} {html.escape(stp['label'])}</div>"
                f"<div class='ct-step-state'>{html.escape(ts_str)}</div>"
                f"<div class='ct-step-msg'>{html.escape(stp['message'])}</div>"
                f"</div>"
            )
        st.markdown(f"<div class='ct-stepper'>{''.join(step_cards)}</div>", unsafe_allow_html=True)


# ---------------------------------------------------------------------------
# Authenticated Officer Tabs (Unlocked ONLY after Login)
# ---------------------------------------------------------------------------
if st.session_state.officer_authenticated:
    api_key = _get_secret("OFFICER_API_KEY")
    H = {"X-Officer-Key": api_key}
    officer_id = st.session_state.officer_id
    depts = list(get_args(Department))

    # Tab 3: Officer Queue
    with tab_queue:
        col_f, col_r = st.columns([4, 1])
        filter_choice = col_f.radio(
            "Status Filter",
            ["Pending Triage", "Confirmed/Overridden", "All"],
            horizontal=True,
        )
        col_r.button("Refresh Queue", use_container_width=True)

        filter_param = {
            "Pending Triage": "pending",
            "Confirmed/Overridden": "triaged",
            "All": "all",
        }[filter_choice]

        if not api_key:
            st.error("OFFICER_API_KEY is not configured on the server.")
            items = None
        else:
            items = call("GET", f"/api/officer/queue?status_filter={filter_param}", headers=H)

        if items == []:
            st.info(f"No tickets matching '{filter_choice}'.")

        for t in items or []:
            sla = t.get("sla", {})
            sla_cls = f"sla-{sla.get('sla_status', 'ON_TRACK').lower()}"
            eng = t.get("engine", "hybrid_fallback")
            eng_cls = "eng-gemini" if "gemini" in eng else "eng-fallback"
            triggers = t.get("trigger_keywords") or []

            with st.container(border=True):
                top_left, top_right = st.columns([3, 2])
                top_left.markdown(
                    f"### {html.escape(t['id'])} &nbsp;|&nbsp; {html.escape(t['ward'])} &nbsp;|&nbsp; `{html.escape(t['status'])}`"
                )
                top_right.markdown(
                    f"<div style='text-align:right;'>"
                    f"<span class='ct-badge {sla_cls}'>SLA: {html.escape(sla.get('badge', '21d'))}</span>"
                    f"<span class='ct-badge {eng_cls}'>Engine: {html.escape(eng)}</span>"
                    f"</div>",
                    unsafe_allow_html=True,
                )

                # Complaint text with highlighted trigger keywords (HTML-escaped first)
                hl_html = highlight_keywords(t["text"], triggers)
                st.markdown(
                    f"<div style='padding:0.55rem 0.75rem;background:#f8fafc;color:#0f172a;"
                    f"border-radius:8px;border:1px solid #e2e8f0;margin-bottom:0.5rem;'>{hl_html}</div>",
                    unsafe_allow_html=True,
                )

                if triggers:
                    chips = "".join(f"<span class='kw-chip'>{html.escape(k)}</span>" for k in triggers)
                    st.markdown(f"**Trigger Keywords:** {chips}", unsafe_allow_html=True)

                cluster_info = (
                    f" | Cluster `{t['cluster_id']}` ({t['cluster_size']} linked reports)"
                    if t.get("cluster_size", 1) > 1
                    else ""
                )
                st.write(
                    f"**Department:** `{t['department']}` | **Confidence:** `{t['confidence']:.2f}`{cluster_info}"
                )
                st.caption(
                    "Model Breakdown: "
                    + (", ".join(f"{l['department']} ({l['confidence']:.2f})" for l in t["labels"]) or "No domain match")
                )

                if t.get("photo_attached"):
                    with st.expander("View Sanitized Photo Evidence (EXIF Stripped)"):
                        img_bytes = call_bytes(f"/api/officer/tickets/{t['id']}/evidence", headers=H)
                        if img_bytes:
                            st.image(img_bytes, width=380)

                if t["status"] == "AWAITING_OFFICER":
                    c_dept, c_why = st.columns(2)
                    dept = c_dept.selectbox(
                        "Override to Department",
                        depts,
                        index=None,
                        key="d_" + t["id"],
                        placeholder="Select department for override",
                    )
                    why = c_why.text_input(
                        "Override Reason",
                        value="",
                        key="r_" + t["id"],
                        placeholder="Required if overriding (min 5 chars)",
                    )
                    a, b = st.columns(2)
                    body = None
                    if a.button(
                        "Confirm Suggested Department",
                        key="c_" + t["id"],
                        disabled=bool(t["requires_human_triage"]),
                        use_container_width=True,
                    ):
                        body = {"action": "CONFIRM", "officer_id": officer_id}
                    if b.button("Override Department", key="o_" + t["id"], use_container_width=True):
                        body = {"action": "OVERRIDE", "officer_id": officer_id, "department": dept, "reason": why}
                    if body and call("POST", f"/api/officer/tickets/{t['id']}/decision", json=body, headers=H):
                        st.rerun()
                elif t["status"] in ("ROUTED", "FIELD_ACTION"):
                    s_note = st.text_input(
                        "Field Action / Resolution Note",
                        value="",
                        key="sn_" + t["id"],
                        placeholder="Optional field dispatch or resolution note",
                    )
                    b1, b2 = st.columns(2)
                    if t["status"] == "ROUTED" and b1.button(
                        "Start Field Action", key="fa_" + t["id"], use_container_width=True
                    ):
                        if call(
                            "POST",
                            f"/api/officer/tickets/{t['id']}/stage",
                            json={"action": "FIELD_ACTION", "officer_id": officer_id, "reason": s_note},
                            headers=H,
                        ):
                            st.rerun()
                    if b2.button("Mark Resolved", key="rs_" + t["id"], type="primary", use_container_width=True):
                        if call(
                            "POST",
                            f"/api/officer/tickets/{t['id']}/stage",
                            json={"action": "RESOLVE", "officer_id": officer_id, "reason": s_note},
                            headers=H,
                        ):
                            st.rerun()

    # Tab 4: Spatial Clusters (with Resolve Entire Cluster)
    with tab_clusters:
        st.subheader("Spatial Duplicate Clusters")
        cluster_rows = call("GET", "/api/officer/clusters", headers=H) if api_key else None
        if not cluster_rows:
            st.info("No duplicate clusters detected yet.")
        else:
            summary_table = [
                {
                    "Cluster ID": c["cluster_id"],
                    "Ward": c["ward"],
                    "Total Reports": c["reports"],
                    "Open": c["open_reports"],
                    "Resolved": c["resolved_reports"],
                    "SLA": c["sla"]["badge"],
                    "Linked Tickets": c["tickets"],
                }
                for c in cluster_rows
            ]
            st.dataframe(summary_table, use_container_width=True)

            for c in cluster_rows:
                sla = c["sla"]
                sla_cls = f"sla-{sla['sla_status'].lower()}"
                with st.container(border=True):
                    st.markdown(
                        f"**Cluster `{html.escape(c['cluster_id'])}`** &nbsp;|&nbsp; {html.escape(c['ward'])} &nbsp;|&nbsp; "
                        f"{c['reports']} linked reports ({c['open_reports']} open, {c['resolved_reports']} resolved) "
                        f"<span class='ct-badge {sla_cls}'>SLA: {html.escape(sla['badge'])}</span>",
                        unsafe_allow_html=True,
                    )
                    st.caption(f"Tickets: {c['tickets']}")
                    if c["open_reports"] > 0:
                        col1, col2 = st.columns([1, 2])
                        c_dept = col1.selectbox(
                            "Department (optional unless human-triage)",
                            depts,
                            index=None,
                            key="cd_" + c["cluster_id"],
                            placeholder="Use ticket dept or override",
                        )
                        c_reason = col2.text_input(
                            "Cluster Resolution Summary",
                            value="",
                            key="cr_" + c["cluster_id"],
                            placeholder="Field resolution note for parent & child tickets (min 5 chars)",
                        )
                        if st.button(
                            f"Resolve Entire Cluster ({c['open_reports']} open tickets)",
                            key="cre_" + c["cluster_id"],
                            type="primary",
                        ):
                            payload = {"officer_id": officer_id, "reason": c_reason}
                            if c_dept:
                                payload["department"] = c_dept
                            res = call(
                                "POST",
                                f"/api/officer/clusters/{c['cluster_id']}/resolve",
                                json=payload,
                                headers=H,
                            )
                            if res:
                                st.success(f"Resolved {res['updated_count']} tickets in cluster {c['cluster_id']}.")
                                st.rerun()

    # Tab 5: Executive Analytics
    with tab_analytics:
        st.subheader("Executive Commissioner Analytics")
        ana = call("GET", "/api/officer/analytics", headers=H) if api_key else None
        if ana:
            k1, k2, k3, k4, k5 = st.columns(5)
            k1.metric("Total Grievances", ana["total_tickets"])
            k2.metric("Pending Triage", ana["pending_triage"])
            k3.metric("Active / Routed", ana["routed_or_active"])
            k4.metric("Resolved", ana["resolved"])
            lat = ana["avg_triage_latency_minutes"]
            k5.metric("Avg Triage Latency", f"{lat:.1f} min" if lat is not None else "N/A")

            ch1, ch2 = st.columns(2)
            with ch1:
                st.markdown("**Ward-Wise Complaint Counts**")
                if ana["ward_distribution"]:
                    ward_df = pd.DataFrame(ana["ward_distribution"]).set_index("ward")
                    st.bar_chart(ward_df["count"])
                    st.dataframe(ana["ward_distribution"], use_container_width=True)
                else:
                    st.info("No ward data yet.")
            with ch2:
                st.markdown("**Department Distribution**")
                if ana["department_distribution"]:
                    dept_df = pd.DataFrame(ana["department_distribution"]).set_index("department")
                    st.bar_chart(dept_df["count"])
                    st.dataframe(ana["department_distribution"], use_container_width=True)
                else:
                    st.info("No department data yet.")

            # CSV Audit Report export
            csv_buf = io.StringIO()
            fieldnames = [
                "tracking_id",
                "created_at",
                "ward",
                "department",
                "status",
                "engine",
                "confidence",
                "requires_human_triage",
                "cluster_id",
                "sla_days_remaining",
                "sla_status",
                "triaged_at",
                "triage_latency_minutes",
            ]
            writer = csv.DictWriter(csv_buf, fieldnames=fieldnames)
            writer.writeheader()
            for row in ana.get("audit_rows", []):
                writer.writerow(row)

            st.download_button(
                "Download Audit Report (CSV)",
                data=csv_buf.getvalue(),
                file_name="civictriage_audit_report.csv",
                mime="text/csv",
                type="primary",
            )

    # Tab 6: SHA-256 Audit Ledger
    with tab_ledger:
        st.subheader("Tamper-Evident SHA-256 Audit Ledger")
        if api_key and (res := call("GET", "/api/officer/ledger", headers=H)):
            v = res["verification"]
            if v["valid"]:
                st.success(f"Chain verified ({v['entries']} entries). Head: {v['head']}")
            else:
                st.error(f"Tampering detected: {v}")
            st.dataframe(res["entries"], use_container_width=True)
