import base64
import csv
import hashlib
import hmac
import html
import io
import json
import math
import secrets
import os
import re
import sys
import tomllib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import get_args

import pandas as pd
import streamlit as st

_BACKEND_DIR = Path(__file__).resolve().parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

import database as db
import live_nlp_engine as nlp
from schemas import (
    WARDS,
    ClusterResolve,
    Decision,
    Department,
    GrievanceIn,
    StageUpdate,
    strip_exif_metadata,
)

_LOCAL_SECRETS_PATH = _BACKEND_DIR / ".streamlit" / "secrets.toml"
QUEUE = "GENERAL_HUMAN_TRIAGE_QUEUE"
SLA_DAYS = 21
STAGE_LABELS = {
    1: "1. Logged",
    2: "2. Officer Verified",
    3: "3. Department Assigned",
    4: "4. Field Action",
    5: "5. Resolved",
}
db.init()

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


_sync_secrets_to_env()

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


def _evidence_dir() -> Path:
    d = Path(os.getenv("EVIDENCE_DIR", str(_BACKEND_DIR / "evidence_uploads")))
    d.mkdir(parents=True, exist_ok=True)
    return d


def _direct_error(message: str) -> None:
    st.error(str(message))


def submit_grievance(payload: dict):
    try:
        g = GrievanceIn.model_validate(payload)
    except Exception as exc:
        errors = getattr(exc, "errors", lambda: [])()
        _direct_error("; ".join(str(e.get("msg", "Invalid input")) for e in errors) if errors else str(exc))
        return None

    labels, engine = nlp.classify(g.complaint_text)
    conf = labels[0]["confidence"] if labels else 0.0
    human = conf < 0.60
    dept = QUEUE if human else labels[0]["department"]
    triggers: list[str] = []
    for lbl in labels:
        for kw in lbl.get("trigger_keywords", []):
            if kw not in triggers:
                triggers.append(kw)

    tid = "CT-" + secrets.token_hex(5).upper()
    created_at = db.now()
    evidence_file = None
    photo_sha256 = None
    if g.photo_base64:
        b64_payload = g.photo_base64.split(",", 1)[-1]
        try:
            raw_bytes = base64.b64decode(b64_payload, validate=True)
            clean_bytes, ext = strip_exif_metadata(raw_bytes)
        except Exception as exc:
            _direct_error(str(exc) if isinstance(exc, ValueError) else "Invalid base64 photo payload")
            return None
        photo_sha256 = db.sha_bytes(clean_bytes)
        evidence_file = f"{tid}.{ext}"
        (_evidence_dir() / evidence_file).write_bytes(clean_bytes)

    with db.tx() as c:
        peers = c.execute("SELECT text,cluster_id FROM tickets WHERE ward=?", (g.ward,)).fetchall()
        cluster = nlp.find_duplicate(g.complaint_text, [tuple(p) for p in peers]) or tid
        c.execute(
            """INSERT INTO tickets(
                id, created_at, source_channel, phone_hash, ward, text, labels, engine,
                confidence, requires_human_triage, department, status, cluster_id,
                evidence_file, photo_sha256, trigger_keywords
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                tid, created_at, g.source_channel, g.mobile_number, g.ward, g.complaint_text,
                json.dumps(labels), engine, conf, int(human), dept, "AWAITING_OFFICER", cluster,
                evidence_file, photo_sha256, json.dumps(triggers),
            ),
        )
        ledger_payload = {
            "text_sha256": db.sha(g.complaint_text),
            "labels": labels,
            "engine": engine,
            "department": dept,
            "status": "AWAITING_OFFICER",
        }
        if photo_sha256:
            ledger_payload["photo_sha256"] = photo_sha256
        ledger_hash = db.append(c, tid, "TICKET_INGESTED", ledger_payload)

    return {
        "tracking_id": tid,
        "status": "AWAITING_OFFICER",
        "requires_human_triage": human,
        "ward": g.ward,
        "created_at": created_at,
        "ledger_hash": ledger_hash,
        "photo_attached": bool(evidence_file),
        "photo_sha256": photo_sha256,
    }


def compute_sla(created_at_iso: str, status: str) -> dict:
    created = datetime.fromisoformat(created_at_iso)
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    now_dt = datetime.now(timezone.utc)
    deadline = created + timedelta(days=SLA_DAYS)
    elapsed_days = max(0, int((now_dt - created).total_seconds() // 86400))
    rem_seconds = (deadline - now_dt).total_seconds()
    days_remaining = int(math.ceil(rem_seconds / 86400)) if rem_seconds >= 0 else -int(math.ceil(abs(rem_seconds) / 86400))
    if status == "RESOLVED":
        sla_status, badge = "RESOLVED", "Resolved"
    elif days_remaining <= 0:
        sla_status, badge = "BREACHED", f"Overdue {abs(days_remaining)}d"
    elif days_remaining <= 7:
        sla_status, badge = "WARNING", f"{days_remaining}d left"
    else:
        sla_status, badge = "ON_TRACK", f"{days_remaining}d left"
    return {
        "sla_days": SLA_DAYS,
        "deadline": deadline.isoformat(),
        "days_elapsed": elapsed_days,
        "days_remaining": days_remaining,
        "sla_status": sla_status,
        "badge": badge,
    }


def _build_timeline(ticket_row, ledger_rows: list) -> tuple[int, list[dict]]:
    status = ticket_row["status"]
    dept = ticket_row["department"]
    event_ts: dict[str, str] = {}
    for row in ledger_rows:
        event_ts.setdefault(row["event"], row["ts"])
    logged_ts = event_ts.get("TICKET_INGESTED") or ticket_row["created_at"]
    verified_ts = event_ts.get("OFFICER_CONFIRM") or event_ts.get("OFFICER_OVERRIDE") or event_ts.get("CLUSTER_RESOLVED")
    field_ts = event_ts.get("FIELD_ACTION_STARTED")
    resolved_ts = event_ts.get("TICKET_RESOLVED") or event_ts.get("CLUSTER_RESOLVED")
    if status == "AWAITING_OFFICER":
        stage = 1
    elif status == "ROUTED":
        stage = 3
    elif status == "FIELD_ACTION":
        stage = 4
    elif status == "RESOLVED":
        stage = 5
    else:
        stage = 1
    dept_readable = (dept or "").replace("_", " ").title()
    descriptions = {
        1: "Your grievance is logged on the tamper-evident municipal ledger and queued for officer review.",
        2: "A municipal officer has verified your grievance." if stage >= 2 else "Waiting for a municipal officer to review and verify your complaint.",
        3: f"Assigned to the {dept_readable} department for execution." if stage >= 3 else "Department assignment will occur after officer verification.",
        4: f"{dept_readable} field crew has initiated on-ground resolution." if stage >= 4 else "Field action will begin once the assigned department schedules dispatch.",
        5: "Grievance resolved and closed on the municipal audit ledger." if stage >= 5 else "Final confirmation after field work completion.",
    }
    timestamps = {
        1: logged_ts, 2: verified_ts, 3: verified_ts,
        4: field_ts or (resolved_ts if stage >= 5 else None), 5: resolved_ts,
    }
    timeline = []
    for stage_num in range(1, 6):
        state = "completed" if stage_num < stage or (stage == 5 and stage_num == 5) else ("current" if stage_num == stage else "pending")
        timeline.append({"stage": stage_num, "label": STAGE_LABELS[stage_num], "state": state, "timestamp": timestamps[stage_num], "message": descriptions[stage_num]})
    return stage, timeline


def track_grievance(tid: str):
    clean_tid = tid.strip().upper()
    with db.tx() as c:
        ticket = c.execute("SELECT * FROM tickets WHERE id=?", (clean_tid,)).fetchone()
        if not ticket:
            _direct_error("Tracking ID not found")
            return None
        ledger_rows = c.execute(
            "SELECT event, ts, payload FROM audit_ledger WHERE ticket_id=? ORDER BY seq ASC", (clean_tid,)
        ).fetchall()
    stage, timeline = _build_timeline(ticket, ledger_rows)
    return {
        "tracking_id": ticket["id"],
        "status": ticket["status"],
        "ward": ticket["ward"],
        "created_at": ticket["created_at"],
        "department": ticket["department"] if ticket["status"] != "AWAITING_OFFICER" else None,
        "stage": stage,
        "stage_label": STAGE_LABELS[stage],
        "timeline": timeline,
        "photo_attached": bool(ticket["evidence_file"]),
        "sla": compute_sla(ticket["created_at"], ticket["status"]),
    }


def get_officer_queue(status_filter: str = "pending"):
    where_clause = ""
    if status_filter == "pending":
        where_clause = "WHERE status='AWAITING_OFFICER'"
    elif status_filter == "triaged":
        where_clause = "WHERE status IN ('ROUTED', 'FIELD_ACTION', 'RESOLVED')"
    with db.tx() as c:
        rows = c.execute(
            f"""SELECT id, created_at, ward, text, labels, engine, confidence, requires_human_triage,
                department, status, cluster_id, evidence_file, photo_sha256, trigger_keywords
                FROM tickets {where_clause} ORDER BY created_at ASC"""
        ).fetchall()
        cluster_counts = {
            r["cluster_id"]: r["cnt"]
            for r in c.execute("SELECT cluster_id, COUNT(*) AS cnt FROM tickets GROUP BY cluster_id").fetchall()
        }
    out = []
    for row in rows:
        item = dict(row)
        item["labels"] = json.loads(item["labels"]) if item["labels"] else []
        item["trigger_keywords"] = json.loads(item["trigger_keywords"]) if item.get("trigger_keywords") else []
        item["photo_attached"] = bool(item.pop("evidence_file", None))
        item["cluster_size"] = cluster_counts.get(item["cluster_id"], 1)
        item["sla"] = compute_sla(item["created_at"], item["status"])
        out.append(item)
    return out


def get_evidence(tid: str):
    with db.tx() as c:
        ticket = c.execute("SELECT evidence_file FROM tickets WHERE id=?", (tid,)).fetchone()
    if not ticket or not ticket["evidence_file"]:
        return None
    path = _evidence_dir() / ticket["evidence_file"]
    return path.read_bytes() if path.is_file() else None


def decide_ticket(tid: str, payload: dict):
    try:
        decision = Decision.model_validate(payload)
    except Exception as exc:
        errors = getattr(exc, "errors", lambda: [])()
        _direct_error("; ".join(str(e.get("msg", "Invalid input")) for e in errors) if errors else str(exc))
        return None
    with db.tx() as c:
        ticket = c.execute("SELECT * FROM tickets WHERE id=?", (tid,)).fetchone()
        if not ticket:
            _direct_error("Ticket not found")
            return None
        if ticket["status"] != "AWAITING_OFFICER":
            _direct_error("Already signed off")
            return None
        if decision.action == "CONFIRM" and ticket["department"] == QUEUE:
            _direct_error("Human triage ticket: use Override and pick a department")
            return None
        dept = decision.department or ticket["department"]
        c.execute("UPDATE tickets SET department=?, status='ROUTED' WHERE id=?", (dept, tid))
        db.append(c, tid, "OFFICER_" + decision.action, {
            "officer_id": decision.officer_id, "department": dept,
            "reason": decision.reason, "status": "ROUTED",
        })
    return {"tracking_id": tid, "department": dept, "status": "ROUTED"}


def update_ticket_stage(tid: str, payload: dict):
    try:
        update = StageUpdate.model_validate(payload)
    except Exception as exc:
        errors = getattr(exc, "errors", lambda: [])()
        _direct_error("; ".join(str(e.get("msg", "Invalid input")) for e in errors) if errors else str(exc))
        return None
    with db.tx() as c:
        ticket = c.execute("SELECT * FROM tickets WHERE id=?", (tid,)).fetchone()
        if not ticket:
            _direct_error("Ticket not found")
            return None
        if ticket["status"] == "AWAITING_OFFICER":
            _direct_error("Ticket must be verified by an officer before advancing field stage")
            return None
        if ticket["status"] == "RESOLVED":
            _direct_error("Ticket is already resolved")
            return None
        if update.action == "FIELD_ACTION":
            if ticket["status"] != "ROUTED":
                _direct_error("Field action can only start from ROUTED status")
                return None
            new_status, event = "FIELD_ACTION", "FIELD_ACTION_STARTED"
        else:
            new_status, event = "RESOLVED", "TICKET_RESOLVED"
        c.execute("UPDATE tickets SET status=? WHERE id=?", (new_status, tid))
        db.append(c, tid, event, {
            "officer_id": update.officer_id, "department": ticket["department"],
            "reason": update.reason, "status": new_status,
        })
    return {"tracking_id": tid, "department": ticket["department"], "status": new_status}


def get_clusters():
    with db.tx() as c:
        groups = c.execute(
            """SELECT cluster_id, ward, COUNT(*) AS reports, MIN(created_at) AS oldest_created_at
               FROM tickets GROUP BY cluster_id, ward HAVING COUNT(*)>1
               ORDER BY reports DESC, oldest_created_at ASC"""
        ).fetchall()
        out = []
        for group in groups:
            children = c.execute(
                "SELECT id, status, department FROM tickets WHERE cluster_id=? ORDER BY created_at ASC",
                (group["cluster_id"],),
            ).fetchall()
            open_reports = sum(1 for child in children if child["status"] != "RESOLVED")
            resolved_reports = sum(1 for child in children if child["status"] == "RESOLVED")
            concrete_depts = sorted({child["department"] for child in children if child["department"] != QUEUE})
            has_human_triage = any(child["department"] == QUEUE and child["status"] != "RESOLVED" for child in children)
            cluster_status = "RESOLVED" if open_reports == 0 else "OPEN"
            out.append({
                "cluster_id": group["cluster_id"],
                "ward": group["ward"],
                "reports": group["reports"],
                "open_reports": open_reports,
                "resolved_reports": resolved_reports,
                "tickets": ", ".join(child["id"] for child in children),
                "ticket_list": [dict(child) for child in children],
                "departments": concrete_depts,
                "requires_department_choice": has_human_triage and not concrete_depts,
                "oldest_created_at": group["oldest_created_at"],
                "sla": compute_sla(group["oldest_created_at"], cluster_status),
            })
    return out


def resolve_cluster(cluster_id: str, payload: dict):
    try:
        request = ClusterResolve.model_validate(payload)
    except Exception as exc:
        errors = getattr(exc, "errors", lambda: [])()
        _direct_error("; ".join(str(e.get("msg", "Invalid input")) for e in errors) if errors else str(exc))
        return None
    with db.tx() as c:
        rows = c.execute("SELECT * FROM tickets WHERE cluster_id=? ORDER BY created_at ASC", (cluster_id,)).fetchall()
        if not rows:
            _direct_error("Cluster not found")
            return None
        open_rows = [row for row in rows if row["status"] != "RESOLVED"]
        if not open_rows:
            _direct_error("All tickets in this cluster are already resolved")
            return None
        fallback_dept = request.department
        if not fallback_dept:
            concrete = [row["department"] for row in rows if row["department"] != QUEUE]
            fallback_dept = concrete[0] if concrete else None
        if any(row["department"] == QUEUE for row in open_rows) and not fallback_dept:
            _direct_error("Select a department to resolve human-triage tickets in this cluster")
            return None
        updated_ids = []
        for row in open_rows:
            final_dept = request.department or (fallback_dept if row["department"] == QUEUE else row["department"])
            c.execute("UPDATE tickets SET department=?, status='RESOLVED' WHERE id=?", (final_dept, row["id"]))
            db.append(c, row["id"], "CLUSTER_RESOLVED", {
                "officer_id": request.officer_id, "cluster_id": cluster_id,
                "department": final_dept, "reason": request.reason, "status": "RESOLVED",
            })
            updated_ids.append(row["id"])
    return {"cluster_id": cluster_id, "updated_count": len(updated_ids), "updated_tickets": updated_ids, "status": "RESOLVED"}


def get_analytics():
    with db.tx() as c:
        tickets = c.execute("SELECT * FROM tickets ORDER BY created_at DESC").fetchall()
        triage_events = c.execute(
            """SELECT ticket_id, MIN(ts) AS triaged_at FROM audit_ledger
               WHERE event IN ('OFFICER_CONFIRM', 'OFFICER_OVERRIDE', 'CLUSTER_RESOLVED')
               GROUP BY ticket_id"""
        ).fetchall()
        cluster_count = c.execute(
            "SELECT COUNT(*) AS cnt FROM (SELECT cluster_id FROM tickets GROUP BY cluster_id HAVING COUNT(*)>1) AS sub"
        ).fetchone()["cnt"]
    triage_map = {row["ticket_id"]: row["triaged_at"] for row in triage_events}
    ward_counts, dept_counts, status_counts, latencies, audit_rows = {}, {}, {}, [], []
    sla_breached = 0
    for ticket in tickets:
        ward_counts[ticket["ward"]] = ward_counts.get(ticket["ward"], 0) + 1
        dept_counts[ticket["department"]] = dept_counts.get(ticket["department"], 0) + 1
        status_counts[ticket["status"]] = status_counts.get(ticket["status"], 0) + 1
        sla = compute_sla(ticket["created_at"], ticket["status"])
        if sla["sla_status"] == "BREACHED":
            sla_breached += 1
        triaged_at = triage_map.get(ticket["id"])
        latency_min = None
        if triaged_at:
            created = datetime.fromisoformat(ticket["created_at"])
            triaged = datetime.fromisoformat(triaged_at)
            if created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
            if triaged.tzinfo is None:
                triaged = triaged.replace(tzinfo=timezone.utc)
            latency_min = round(max(0.0, (triaged - created).total_seconds() / 60.0), 2)
            latencies.append(latency_min)
        audit_rows.append({
            "tracking_id": ticket["id"], "created_at": ticket["created_at"], "ward": ticket["ward"],
            "department": ticket["department"], "status": ticket["status"], "engine": ticket["engine"],
            "confidence": ticket["confidence"], "requires_human_triage": bool(ticket["requires_human_triage"]),
            "cluster_id": ticket["cluster_id"], "sla_days_remaining": sla["days_remaining"],
            "sla_status": sla["sla_status"], "triaged_at": triaged_at or "",
            "triage_latency_minutes": latency_min if latency_min is not None else "",
        })
    avg_latency = round(sum(latencies) / len(latencies), 2) if latencies else None
    return {
        "total_tickets": len(tickets),
        "pending_triage": status_counts.get("AWAITING_OFFICER", 0),
        "routed_or_active": status_counts.get("ROUTED", 0) + status_counts.get("FIELD_ACTION", 0),
        "resolved": status_counts.get("RESOLVED", 0),
        "sla_breached": sla_breached,
        "cluster_count": cluster_count,
        "avg_triage_latency_minutes": avg_latency,
        "triaged_count": len(latencies),
        "ward_distribution": [{"ward": ward, "count": count} for ward, count in sorted(ward_counts.items(), key=lambda item: (-item[1], item[0]))],
        "department_distribution": [{"department": dept, "count": count} for dept, count in sorted(dept_counts.items(), key=lambda item: (-item[1], item[0]))],
        "audit_rows": audit_rows,
    }


def get_ledger():
    with db.tx() as c:
        rows = [dict(row) for row in c.execute("SELECT * FROM audit_ledger ORDER BY seq DESC LIMIT 200")]
    return {"verification": db.verify(), "entries": rows}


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
            res = submit_grievance(payload)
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
        res = track_grievance(tid_input.strip())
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
            items = get_officer_queue(filter_param)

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
                        img_bytes = get_evidence(t["id"])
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
                    if body and decide_ticket(t["id"], body):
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
                        if update_ticket_stage(
                            t["id"],
                            {"action": "FIELD_ACTION", "officer_id": officer_id, "reason": s_note},
                        ):
                            st.rerun()
                    if b2.button("Mark Resolved", key="rs_" + t["id"], type="primary", use_container_width=True):
                        if update_ticket_stage(
                            t["id"],
                            {"action": "RESOLVE", "officer_id": officer_id, "reason": s_note},
                        ):
                            st.rerun()

    # Tab 4: Spatial Clusters (with Resolve Entire Cluster)
    with tab_clusters:
        st.subheader("Spatial Duplicate Clusters")
        cluster_rows = get_clusters() if api_key else None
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
                            res = resolve_cluster(c["cluster_id"], payload)
                            if res:
                                st.success(f"Resolved {res['updated_count']} tickets in cluster {c['cluster_id']}.")
                                st.rerun()

    # Tab 5: Executive Analytics
    with tab_analytics:
        st.subheader("Executive Commissioner Analytics")
        ana = get_analytics() if api_key else None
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
        if api_key and (res := get_ledger()):
            v = res["verification"]
            if v["valid"]:
                st.success(f"Chain verified ({v['entries']} entries). Head: {v['head']}")
            else:
                st.error(f"Tampering detected: {v}")
            st.dataframe(res["entries"], use_container_width=True)
