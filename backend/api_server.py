import base64
import hmac
import json
import math
import os
import secrets
import tomllib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response

import database as db
import live_nlp_engine as nlp
from schemas import ClusterResolve, Decision, GrievanceIn, StageUpdate, strip_exif_metadata

QUEUE = "GENERAL_HUMAN_TRIAGE_QUEUE"
SLA_DAYS = 21
_SECRETS_PATH = Path(__file__).resolve().parent / ".streamlit" / "secrets.toml"

STAGE_LABELS = {
    1: "1. Logged",
    2: "2. Officer Verified",
    3: "3. Department Assigned",
    4: "4. Field Action",
    5: "5. Resolved",
}

db.init()
app = FastAPI(title="CivicTriage AI")
app.add_middleware(
    CORSMiddleware,
    allow_origins=os.getenv("CORS_ORIGINS", "*").split(","),
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type", "X-Officer-Key"],
)


def _evidence_dir() -> Path:
    d = Path(os.getenv("EVIDENCE_DIR", str(Path(__file__).resolve().parent / "evidence_uploads")))
    d.mkdir(parents=True, exist_ok=True)
    return d


def _get_officer_api_key() -> str:
    env_key = os.getenv("OFFICER_API_KEY", "").strip()
    if env_key:
        return env_key
    if _SECRETS_PATH.is_file():
        try:
            with _SECRETS_PATH.open("rb") as f:
                data = tomllib.load(f)
            return str(data.get("OFFICER_API_KEY", "")).strip()
        except Exception:
            pass
    return ""


def compute_sla(created_at_iso: str, status: str) -> dict:
    created = datetime.fromisoformat(created_at_iso)
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    now_dt = datetime.now(timezone.utc)
    deadline = created + timedelta(days=SLA_DAYS)
    elapsed_days = max(0, int((now_dt - created).total_seconds() // 86400))
    rem_seconds = (deadline - now_dt).total_seconds()
    days_remaining = (
        int(math.ceil(rem_seconds / 86400))
        if rem_seconds >= 0
        else -int(math.ceil(abs(rem_seconds) / 86400))
    )
    if status == "RESOLVED":
        sla_status = "RESOLVED"
        badge = "Resolved"
    elif days_remaining <= 0:
        sla_status = "BREACHED"
        badge = f"Overdue {abs(days_remaining)}d"
    elif days_remaining <= 7:
        sla_status = "WARNING"
        badge = f"{days_remaining}d left"
    else:
        sla_status = "ON_TRACK"
        badge = f"{days_remaining}d left"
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
    for r in ledger_rows:
        event_ts.setdefault(r["event"], r["ts"])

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
        2: (
            "A municipal officer has verified your grievance."
            if stage >= 2
            else "Waiting for a municipal officer to review and verify your complaint."
        ),
        3: (
            f"Assigned to the {dept_readable} department for execution."
            if stage >= 3
            else "Department assignment will occur after officer verification."
        ),
        4: (
            f"{dept_readable} field crew has initiated on-ground resolution."
            if stage >= 4
            else "Field action will begin once the assigned department schedules dispatch."
        ),
        5: (
            "Grievance resolved and closed on the municipal audit ledger."
            if stage >= 5
            else "Final confirmation after field work completion."
        ),
    }
    timestamps = {
        1: logged_ts,
        2: verified_ts,
        3: verified_ts,
        4: field_ts or (resolved_ts if stage >= 5 else None),
        5: resolved_ts,
    }

    timeline = []
    for s_num in range(1, 6):
        if s_num < stage or (stage == 5 and s_num == 5):
            state = "completed"
        elif s_num == stage:
            state = "current"
        else:
            state = "pending"
        timeline.append(
            {
                "stage": s_num,
                "label": STAGE_LABELS[s_num],
                "state": state,
                "timestamp": timestamps[s_num],
                "message": descriptions[s_num],
            }
        )
    return stage, timeline


@app.exception_handler(RequestValidationError)
def invalid(_, exc):  # never echo submitted values (they may contain PII)
    return JSONResponse({"detail": [{"field": str(e["loc"][-1]), "msg": e["msg"]} for e in exc.errors()]}, 422)


def officer(x_officer_key: str = Header(default="")):
    key = _get_officer_api_key()
    if not key or not hmac.compare_digest(x_officer_key.encode(), key.encode()):
        raise HTTPException(401, "Officer key required")


@app.post("/api/grievances", status_code=201)
def submit(g: GrievanceIn):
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
        except Exception:
            raise HTTPException(422, "Invalid base64 photo payload")
        try:
            clean_bytes, ext = strip_exif_metadata(raw_bytes)
        except ValueError as ve:
            raise HTTPException(422, str(ve))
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
                tid,
                created_at,
                g.source_channel,
                g.mobile_number,
                g.ward,
                g.complaint_text,
                json.dumps(labels),
                engine,
                conf,
                int(human),
                dept,
                "AWAITING_OFFICER",
                cluster,
                evidence_file,
                photo_sha256,
                json.dumps(triggers),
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


@app.get("/api/track/{tid}")
def track(tid: str):
    clean_tid = tid.strip().upper()
    with db.tx() as c:
        t = c.execute("SELECT * FROM tickets WHERE id=?", (clean_tid,)).fetchone()
        if not t:
            raise HTTPException(404, "Tracking ID not found")
        ledger_rows = c.execute(
            "SELECT event, ts, payload FROM audit_ledger WHERE ticket_id=? ORDER BY seq ASC", (clean_tid,)
        ).fetchall()
    stage, timeline = _build_timeline(t, ledger_rows)
    return {
        "tracking_id": t["id"],
        "status": t["status"],
        "ward": t["ward"],
        "created_at": t["created_at"],
        "department": t["department"] if t["status"] != "AWAITING_OFFICER" else None,
        "stage": stage,
        "stage_label": STAGE_LABELS[stage],
        "timeline": timeline,
        "photo_attached": bool(t["evidence_file"]),
        "sla": compute_sla(t["created_at"], t["status"]),
    }


@app.get("/api/officer/queue", dependencies=[Depends(officer)])
def queue(status_filter: Literal["pending", "triaged", "all"] = Query(default="pending")):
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
    for r in rows:
        item = dict(r)
        item["labels"] = json.loads(item["labels"]) if item["labels"] else []
        item["trigger_keywords"] = json.loads(item["trigger_keywords"]) if item.get("trigger_keywords") else []
        item["photo_attached"] = bool(item.pop("evidence_file", None))
        item["cluster_size"] = cluster_counts.get(item["cluster_id"], 1)
        item["sla"] = compute_sla(item["created_at"], item["status"])
        out.append(item)
    return out


@app.get("/api/officer/tickets/{tid}/evidence", dependencies=[Depends(officer)])
def get_evidence(tid: str):
    with db.tx() as c:
        t = c.execute("SELECT evidence_file FROM tickets WHERE id=?", (tid,)).fetchone()
    if not t or not t["evidence_file"]:
        raise HTTPException(404, "No photo evidence attached")
    path = _evidence_dir() / t["evidence_file"]
    if not path.is_file():
        raise HTTPException(404, "Evidence file missing")
    media_type = "image/png" if path.suffix.lower() == ".png" else "image/jpeg"
    return Response(content=path.read_bytes(), media_type=media_type)


@app.post("/api/officer/tickets/{tid}/decision", dependencies=[Depends(officer)])
def decide(tid: str, d: Decision):
    with db.tx() as c:
        t = c.execute("SELECT * FROM tickets WHERE id=?", (tid,)).fetchone()
        if not t:
            raise HTTPException(404, "Ticket not found")
        if t["status"] != "AWAITING_OFFICER":
            raise HTTPException(409, "Already signed off")
        if d.action == "CONFIRM" and t["department"] == QUEUE:
            raise HTTPException(409, "Human triage ticket: use Override and pick a department")
        dept = d.department or t["department"]
        c.execute("UPDATE tickets SET department=?, status='ROUTED' WHERE id=?", (dept, tid))
        db.append(
            c,
            tid,
            "OFFICER_" + d.action,
            {"officer_id": d.officer_id, "department": dept, "reason": d.reason, "status": "ROUTED"},
        )
    return {"tracking_id": tid, "department": dept, "status": "ROUTED"}


@app.post("/api/officer/tickets/{tid}/stage", dependencies=[Depends(officer)])
def update_stage(tid: str, u: StageUpdate):
    with db.tx() as c:
        t = c.execute("SELECT * FROM tickets WHERE id=?", (tid,)).fetchone()
        if not t:
            raise HTTPException(404, "Ticket not found")
        if t["status"] == "AWAITING_OFFICER":
            raise HTTPException(409, "Ticket must be verified by an officer before advancing field stage")
        if t["status"] == "RESOLVED":
            raise HTTPException(409, "Ticket is already resolved")

        if u.action == "FIELD_ACTION":
            if t["status"] != "ROUTED":
                raise HTTPException(409, "Field action can only start from ROUTED status")
            new_status, event = "FIELD_ACTION", "FIELD_ACTION_STARTED"
        else:
            new_status, event = "RESOLVED", "TICKET_RESOLVED"

        c.execute("UPDATE tickets SET status=? WHERE id=?", (new_status, tid))
        db.append(
            c,
            tid,
            event,
            {"officer_id": u.officer_id, "department": t["department"], "reason": u.reason, "status": new_status},
        )
    return {"tracking_id": tid, "department": t["department"], "status": new_status}


@app.get("/api/officer/clusters", dependencies=[Depends(officer)])
def clusters():
    with db.tx() as c:
        groups = c.execute(
            """SELECT cluster_id, ward, COUNT(*) AS reports,
               MIN(created_at) AS oldest_created_at
               FROM tickets GROUP BY cluster_id, ward HAVING COUNT(*)>1
               ORDER BY reports DESC, oldest_created_at ASC"""
        ).fetchall()
        out = []
        for g in groups:
            children = c.execute(
                "SELECT id, status, department FROM tickets WHERE cluster_id=? ORDER BY created_at ASC",
                (g["cluster_id"],),
            ).fetchall()
            open_reports = sum(1 for ch in children if ch["status"] != "RESOLVED")
            resolved_reports = sum(1 for ch in children if ch["status"] == "RESOLVED")
            concrete_depts = sorted({ch["department"] for ch in children if ch["department"] != QUEUE})
            has_human_triage = any(ch["department"] == QUEUE and ch["status"] != "RESOLVED" for ch in children)
            cluster_status = "RESOLVED" if open_reports == 0 else "OPEN"
            out.append(
                {
                    "cluster_id": g["cluster_id"],
                    "ward": g["ward"],
                    "reports": g["reports"],
                    "open_reports": open_reports,
                    "resolved_reports": resolved_reports,
                    "tickets": ", ".join(ch["id"] for ch in children),
                    "ticket_list": [dict(ch) for ch in children],
                    "departments": concrete_depts,
                    "requires_department_choice": has_human_triage and not concrete_depts,
                    "oldest_created_at": g["oldest_created_at"],
                    "sla": compute_sla(g["oldest_created_at"], cluster_status),
                }
            )
    return out


@app.post("/api/officer/clusters/{cluster_id}/resolve", dependencies=[Depends(officer)])
def resolve_cluster(cluster_id: str, req: ClusterResolve):
    with db.tx() as c:
        rows = c.execute("SELECT * FROM tickets WHERE cluster_id=? ORDER BY created_at ASC", (cluster_id,)).fetchall()
        if not rows:
            raise HTTPException(404, "Cluster not found")
        open_rows = [r for r in rows if r["status"] != "RESOLVED"]
        if not open_rows:
            raise HTTPException(409, "All tickets in this cluster are already resolved")

        fallback_dept = req.department
        if not fallback_dept:
            concrete = [r["department"] for r in rows if r["department"] != QUEUE]
            fallback_dept = concrete[0] if concrete else None

        if any(r["department"] == QUEUE for r in open_rows) and not fallback_dept:
            raise HTTPException(409, "Select a department to resolve human-triage tickets in this cluster")

        updated_ids = []
        for r in open_rows:
            final_dept = req.department or (fallback_dept if r["department"] == QUEUE else r["department"])
            c.execute("UPDATE tickets SET department=?, status='RESOLVED' WHERE id=?", (final_dept, r["id"]))
            db.append(
                c,
                r["id"],
                "CLUSTER_RESOLVED",
                {
                    "officer_id": req.officer_id,
                    "cluster_id": cluster_id,
                    "department": final_dept,
                    "reason": req.reason,
                    "status": "RESOLVED",
                },
            )
            updated_ids.append(r["id"])

    return {
        "cluster_id": cluster_id,
        "updated_count": len(updated_ids),
        "updated_tickets": updated_ids,
        "status": "RESOLVED",
    }


@app.get("/api/officer/analytics", dependencies=[Depends(officer)])
def analytics():
    with db.tx() as c:
        tickets = c.execute("SELECT * FROM tickets ORDER BY created_at DESC").fetchall()
        triage_events = c.execute(
            """SELECT ticket_id, MIN(ts) AS triaged_at
               FROM audit_ledger
               WHERE event IN ('OFFICER_CONFIRM', 'OFFICER_OVERRIDE', 'CLUSTER_RESOLVED')
               GROUP BY ticket_id"""
        ).fetchall()
        cluster_count = c.execute(
            "SELECT COUNT(*) AS cnt FROM (SELECT cluster_id FROM tickets GROUP BY cluster_id HAVING COUNT(*)>1) AS sub"
        ).fetchone()["cnt"]

    triage_map = {r["ticket_id"]: r["triaged_at"] for r in triage_events}
    ward_counts: dict[str, int] = {}
    dept_counts: dict[str, int] = {}
    status_counts: dict[str, int] = {}
    latencies_min: list[float] = []
    sla_breached = 0
    audit_rows = []

    for t in tickets:
        ward_counts[t["ward"]] = ward_counts.get(t["ward"], 0) + 1
        dept_counts[t["department"]] = dept_counts.get(t["department"], 0) + 1
        status_counts[t["status"]] = status_counts.get(t["status"], 0) + 1
        sla = compute_sla(t["created_at"], t["status"])
        if sla["sla_status"] == "BREACHED":
            sla_breached += 1

        triaged_at = triage_map.get(t["id"])
        latency_min = None
        if triaged_at:
            c_dt = datetime.fromisoformat(t["created_at"])
            t_dt = datetime.fromisoformat(triaged_at)
            if c_dt.tzinfo is None:
                c_dt = c_dt.replace(tzinfo=timezone.utc)
            if t_dt.tzinfo is None:
                t_dt = t_dt.replace(tzinfo=timezone.utc)
            latency_min = round(max(0.0, (t_dt - c_dt).total_seconds() / 60.0), 2)
            latencies_min.append(latency_min)

        audit_rows.append(
            {
                "tracking_id": t["id"],
                "created_at": t["created_at"],
                "ward": t["ward"],
                "department": t["department"],
                "status": t["status"],
                "engine": t["engine"],
                "confidence": t["confidence"],
                "requires_human_triage": bool(t["requires_human_triage"]),
                "cluster_id": t["cluster_id"],
                "sla_days_remaining": sla["days_remaining"],
                "sla_status": sla["sla_status"],
                "triaged_at": triaged_at or "",
                "triage_latency_minutes": latency_min if latency_min is not None else "",
            }
        )

    avg_latency = round(sum(latencies_min) / len(latencies_min), 2) if latencies_min else None
    return {
        "total_tickets": len(tickets),
        "pending_triage": status_counts.get("AWAITING_OFFICER", 0),
        "routed_or_active": status_counts.get("ROUTED", 0) + status_counts.get("FIELD_ACTION", 0),
        "resolved": status_counts.get("RESOLVED", 0),
        "sla_breached": sla_breached,
        "cluster_count": cluster_count,
        "avg_triage_latency_minutes": avg_latency,
        "triaged_count": len(latencies_min),
        "ward_distribution": [
            {"ward": w, "count": cnt} for w, cnt in sorted(ward_counts.items(), key=lambda x: (-x[1], x[0]))
        ],
        "department_distribution": [
            {"department": d, "count": cnt} for d, cnt in sorted(dept_counts.items(), key=lambda x: (-x[1], x[0]))
        ],
        "audit_rows": audit_rows,
    }


@app.get("/api/officer/ledger", dependencies=[Depends(officer)])
def ledger():
    with db.tx() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM audit_ledger ORDER BY seq DESC LIMIT 200")]
    return {"verification": db.verify(), "entries": rows}
