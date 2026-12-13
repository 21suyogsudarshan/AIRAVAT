import hashlib
import json
import os
import sqlite3
import tomllib
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

GENESIS = "0" * 64
_SECRETS_PATH = Path(__file__).resolve().parent / ".streamlit" / "secrets.toml"


def now():
    return datetime.now(timezone.utc).isoformat()


def sha(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def sha_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def get_database_url() -> str:
    """Return PostgreSQL DATABASE_URL from env or .streamlit/secrets.toml; empty means SQLite fallback."""
    env_url = os.getenv("DATABASE_URL", "").strip()
    if env_url:
        return env_url
    if "DB_PATH" in os.environ:
        return ""
    if _SECRETS_PATH.is_file():
        try:
            with _SECRETS_PATH.open("rb") as f:
                data = tomllib.load(f)
            return str(data.get("DATABASE_URL", "")).strip()
        except Exception:
            pass
    return ""


class _PgConn:
    """Thin adapter so psycopg connections support SQLite-style '?' placeholders."""

    is_postgres = True

    def __init__(self, con):
        self._con = con

    def execute(self, sql: str, params=()):
        pg_sql = sql.replace("?", "%s")
        return self._con.execute(pg_sql, params)


@contextmanager
def tx():
    db_url = get_database_url()
    if db_url:
        import psycopg
        from psycopg.rows import dict_row

        con = psycopg.connect(db_url, row_factory=dict_row, connect_timeout=15)
        try:
            yield _PgConn(con)
            con.commit()
        except BaseException:
            con.rollback()
            raise
        finally:
            con.close()
        return

    con = sqlite3.connect(os.getenv("DB_PATH", "civictriage.db"), timeout=15, isolation_level=None)
    con.row_factory = sqlite3.Row
    try:
        con.execute("BEGIN IMMEDIATE")  # serialises ledger appends
        yield con
        con.execute("COMMIT")
    except BaseException:
        if con.in_transaction:
            con.execute("ROLLBACK")
        raise
    finally:
        con.close()


def init():
    with tx() as c:
        if getattr(c, "is_postgres", False):
            c.execute(
                """CREATE TABLE IF NOT EXISTS tickets(
                  id TEXT PRIMARY KEY,
                  created_at TEXT,
                  source_channel TEXT CHECK(source_channel='CITIZEN_APP'),
                  phone_hash TEXT,
                  ward TEXT,
                  text TEXT,
                  labels TEXT,
                  engine TEXT,
                  confidence DOUBLE PRECISION,
                  requires_human_triage INTEGER,
                  department TEXT,
                  status TEXT,
                  cluster_id TEXT,
                  evidence_file TEXT,
                  photo_sha256 TEXT,
                  trigger_keywords TEXT
                )"""
            )
            for col, col_type in (
                ("evidence_file", "TEXT"),
                ("photo_sha256", "TEXT"),
                ("trigger_keywords", "TEXT"),
            ):
                c.execute(f"ALTER TABLE tickets ADD COLUMN IF NOT EXISTS {col} {col_type}")

            c.execute(
                """CREATE TABLE IF NOT EXISTS audit_ledger(
                  seq INTEGER PRIMARY KEY,
                  ts TEXT,
                  ticket_id TEXT,
                  event TEXT,
                  payload TEXT,
                  prev_hash TEXT,
                  hash TEXT
                )"""
            )
            c.execute(
                """CREATE OR REPLACE FUNCTION reject_ledger_mutation() RETURNS trigger AS $$
                BEGIN
                  RAISE EXCEPTION 'ledger is append-only';
                END;
                $$ LANGUAGE plpgsql"""
            )
            for op in ("UPDATE", "DELETE"):
                trig = f"no_{op.lower()}"
                c.execute(
                    f"""DO $$
                    BEGIN
                      IF NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgname = '{trig}') THEN
                        CREATE TRIGGER {trig} BEFORE {op} ON audit_ledger
                        FOR EACH ROW EXECUTE FUNCTION reject_ledger_mutation();
                      END IF;
                    END $$"""
                )
            return

        c.execute(
            """CREATE TABLE IF NOT EXISTS tickets(
              id TEXT PRIMARY KEY,
              created_at TEXT,
              source_channel TEXT CHECK(source_channel='CITIZEN_APP'),
              phone_hash TEXT,
              ward TEXT,
              text TEXT,
              labels TEXT,
              engine TEXT,
              confidence REAL,
              requires_human_triage INTEGER,
              department TEXT,
              status TEXT,
              cluster_id TEXT,
              evidence_file TEXT,
              photo_sha256 TEXT,
              trigger_keywords TEXT
            )"""
        )
        existing_cols = {r["name"] for r in c.execute("PRAGMA table_info(tickets)").fetchall()}
        for col, col_type in (
            ("evidence_file", "TEXT"),
            ("photo_sha256", "TEXT"),
            ("trigger_keywords", "TEXT"),
        ):
            if col not in existing_cols:
                c.execute(f"ALTER TABLE tickets ADD COLUMN {col} {col_type}")

        c.execute(
            """CREATE TABLE IF NOT EXISTS audit_ledger(
              seq INTEGER PRIMARY KEY,
              ts TEXT,
              ticket_id TEXT,
              event TEXT,
              payload TEXT,
              prev_hash TEXT,
              hash TEXT
            )"""
        )
        for op in ("UPDATE", "DELETE"):
            c.execute(
                f"""CREATE TRIGGER IF NOT EXISTS no_{op} BEFORE {op} ON audit_ledger
                BEGIN SELECT RAISE(ABORT,'ledger is append-only'); END"""
            )


def append(c, ticket_id, event, payload) -> str:
    if getattr(c, "is_postgres", False):
        c.execute("LOCK TABLE audit_ledger IN SHARE ROW EXCLUSIVE MODE")
    last = c.execute("SELECT seq,hash FROM audit_ledger ORDER BY seq DESC LIMIT 1").fetchone()
    seq, prev = (last["seq"] + 1, last["hash"]) if last else (1, GENESIS)
    ts, body = now(), json.dumps(payload, sort_keys=True)
    digest = sha(json.dumps([seq, ts, ticket_id, event, body, prev]))
    c.execute(
        "INSERT INTO audit_ledger(seq, ts, ticket_id, event, payload, prev_hash, hash) VALUES(?,?,?,?,?,?,?)",
        (seq, ts, ticket_id, event, body, prev, digest),
    )
    return digest


def verify():
    prev, state, entries = GENESIS, {}, 0
    with tx() as c:
        for i, r in enumerate(c.execute("SELECT * FROM audit_ledger ORDER BY seq").fetchall(), 1):
            expect = sha(json.dumps([r["seq"], r["ts"], r["ticket_id"], r["event"], r["payload"], prev]))
            if r["seq"] != i or r["prev_hash"] != prev or r["hash"] != expect:
                return {"valid": False, "broken_at": i}
            prev = r["hash"]
            entries = i
            state.setdefault(r["ticket_id"], {}).update(json.loads(r["payload"]))
        tickets = c.execute("SELECT * FROM tickets").fetchall()
    for t in tickets:
        s = state.get(t["id"], {})
        if (
            s.get("text_sha256") != sha(t["text"])
            or s.get("department") != t["department"]
            or s.get("status") != t["status"]
            or (t["photo_sha256"] and s.get("photo_sha256") != t["photo_sha256"])
        ):
            return {"valid": False, "tampered_ticket": t["id"]}
    return {"valid": len(state) == len(tickets), "entries": entries, "head": prev}
