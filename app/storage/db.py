"""The Postgres connection (reconnecting after a dropped one), the schema, and the generic entity primitives every other storage module is built on."""
import functools
import os
import uuid

import psycopg
from psycopg.types.json import Jsonb

SCHEMA_STATEMENTS = [
    """CREATE TABLE IF NOT EXISTS entities (
        kind TEXT NOT NULL,
        id TEXT NOT NULL,
        parent_id TEXT,
        data JSONB NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        PRIMARY KEY (kind, id)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_entities_kind_parent ON entities (kind, parent_id)",
    """CREATE TABLE IF NOT EXISTS files (
        id TEXT PRIMARY KEY,
        job_id TEXT,
        kind TEXT NOT NULL,
        filename TEXT NOT NULL,
        content BYTEA NOT NULL,
        content_type TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )""",
    "CREATE INDEX IF NOT EXISTS idx_files_job ON files (job_id)",
    """CREATE TABLE IF NOT EXISTS mapping_profiles (
        client_id TEXT NOT NULL,
        report_type TEXT NOT NULL,
        platform TEXT NOT NULL,
        mapping JSONB NOT NULL,
        PRIMARY KEY (client_id, report_type, platform)
    )""",
    """CREATE TABLE IF NOT EXISTS users (
        id TEXT PRIMARY KEY,
        practice_id TEXT NOT NULL,
        email TEXT NOT NULL,
        password_hash TEXT NOT NULL,
        name TEXT NOT NULL,
        role TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )""",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_email ON users (lower(email))",
    "CREATE INDEX IF NOT EXISTS idx_users_practice ON users (practice_id)",
    # which specific clients a 'preparer' can see - irrelevant for
    # partner/manager, who see every client in their own practice.
    """CREATE TABLE IF NOT EXISTS client_access (
        user_id TEXT NOT NULL,
        client_id TEXT NOT NULL,
        PRIMARY KEY (user_id, client_id)
    )""",
]


_conn: psycopg.Connection | None = None


def _connect() -> psycopg.Connection:
    dsn = os.environ["DATABASE_URL"]
    conn = psycopg.connect(dsn, autocommit=True)
    with conn.cursor() as cur:
        for stmt in SCHEMA_STATEMENTS:
            cur.execute(stmt)
    return conn


def get_conn() -> psycopg.Connection:
    """Reuses one connection for the life of the process (a serverless
    instance can be reused across several invocations) - reconnects
    transparently if it's been closed or dropped (idle timeout, cold
    start) *before* the next query even runs. That only catches a drop
    psycopg has already noticed locally, though - a connection Neon (or
    the network) closed silently in between invocations still looks open
    here (.closed is still False) and fails on the very next real query
    instead. See with_reconnect below for the case this doesn't catch."""
    global _conn
    if _conn is None or _conn.closed:
        _conn = _connect()
    return _conn


def with_reconnect(fn):
    """Retries a storage function exactly once, against a freshly-opened
    connection, if it fails with psycopg.OperationalError - the failure
    mode get_conn's own .closed check can't see coming: a connection
    Neon's idle timeout (or a serverless cold start resuming a half-dead
    socket) closed silently between invocations still reports .closed as
    False right up until the next real query hits it, which then surfaces
    as a bare "SSL connection has been closed unexpectedly" on an
    otherwise-correct request. Seen live in production - rare (~1 in 150
    requests over a day) but a real, avoidable 500 with no code change
    needed on the caller's side. Only retries this one error class, and
    only once, so a genuine query/data problem still fails immediately
    rather than being masked behind a pointless second attempt."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        global _conn
        try:
            return fn(*args, **kwargs)
        except psycopg.OperationalError:
            if _conn is not None:
                try:
                    _conn.close()
                except Exception:
                    pass
            _conn = None
            return fn(*args, **kwargs)
    return wrapper


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:10]}"


# ---------- generic entity storage (practices/templates/clients/jobs) ----------

@with_reconnect
def get_entity(kind: str, entity_id: str) -> dict | None:
    with get_conn().cursor() as cur:
        cur.execute("SELECT data FROM entities WHERE kind = %s AND id = %s", (kind, entity_id))
        row = cur.fetchone()
        return row[0] if row else None


@with_reconnect
def put_entity(kind: str, entity_id: str, parent_id: str | None, data: dict) -> None:
    with get_conn().cursor() as cur:
        cur.execute(
            """INSERT INTO entities (kind, id, parent_id, data) VALUES (%s, %s, %s, %s)
               ON CONFLICT (kind, id) DO UPDATE SET data = EXCLUDED.data, parent_id = EXCLUDED.parent_id""",
            (kind, entity_id, parent_id, Jsonb(data)),
        )


@with_reconnect
def list_entities(kind: str, parent_id: str | None = None, order_by_id_desc: bool = False) -> list[dict]:
    order = "id DESC" if order_by_id_desc else "id ASC"
    with get_conn().cursor() as cur:
        if parent_id is None:
            cur.execute(f"SELECT data FROM entities WHERE kind = %s ORDER BY {order}", (kind,))
        else:
            cur.execute(f"SELECT data FROM entities WHERE kind = %s AND parent_id = %s ORDER BY {order}", (kind, parent_id))
        return [row[0] for row in cur.fetchall()]
