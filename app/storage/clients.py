"""Clients, their Xero connection, and the saved column mappings for their report formats."""
from datetime import datetime

from psycopg.types.json import Jsonb

from app.storage.db import get_conn, get_entity, list_entities, new_id, put_entity, with_reconnect

# ---------- clients (scoped to a practice) ----------

def create_client(practice_id: str, name: str, template_id: str | None = None) -> dict:
    client_id = new_id("client")
    client = {
        "id": client_id, "practice_id": practice_id, "name": name,
        "template_id": template_id, "created_at": datetime.utcnow().isoformat(),
        # {report_type: note text} - how this client's exports of that type
        # should be read/treated (e.g. "VAT export has a Detail tab, use it
        # to reconcile against nominal activity"). Persists per client
        # across jobs, and is shown alongside that section's uploads.
        "report_notes": {},
    }
    put_entity("client", client_id, practice_id, client)
    return client


def get_client(client_id: str) -> dict | None:
    return get_entity("client", client_id)


def save_client(client: dict) -> None:
    put_entity("client", client["id"], client["practice_id"], client)


def list_clients(practice_id: str | None = None) -> list[dict]:
    return list_entities("client", practice_id)


# ---------- Xero connection (one per client; holds encrypted OAuth tokens) ----------

def get_xero_connection(client_id: str) -> dict | None:
    return get_entity("xero_connection", client_id)


def save_xero_connection(client_id: str, connection: dict) -> None:
    put_entity("xero_connection", client_id, client_id, connection)


@with_reconnect
def delete_xero_connection(client_id: str) -> None:
    with get_conn().cursor() as cur:
        cur.execute("DELETE FROM entities WHERE kind = %s AND id = %s", ("xero_connection", client_id))


@with_reconnect
def delete_client(client_id: str) -> None:
    """Removes a client and everything scoped to it: every job under it
    (and each job's own uploads/generated workbook, same as delete_job),
    its saved GL-mapping profiles, and any preparer access grants pointing
    at it. Leaves the practice, its other clients, its templates, and its
    users untouched - this cannot be undone."""
    with get_conn().cursor() as cur:
        cur.execute("SELECT id FROM entities WHERE kind = %s AND parent_id = %s", ("job", client_id))
        job_ids = [row[0] for row in cur.fetchall()]
        if job_ids:
            cur.execute("DELETE FROM files WHERE job_id = ANY(%s)", (job_ids,))
            cur.execute("DELETE FROM entities WHERE kind = %s AND id = ANY(%s)", ("job", job_ids))
        cur.execute("DELETE FROM mapping_profiles WHERE client_id = %s", (client_id,))
        cur.execute("DELETE FROM client_access WHERE client_id = %s", (client_id,))
        cur.execute("DELETE FROM entities WHERE kind = %s AND id = %s", ("xero_connection", client_id))
        cur.execute("DELETE FROM entities WHERE kind = %s AND id = %s", ("client", client_id))


# ---------- reusable client mapping profiles ----------

@with_reconnect
def load_mapping_profile(client_id: str, report_type: str, platform: str) -> dict | None:
    with get_conn().cursor() as cur:
        cur.execute(
            "SELECT mapping FROM mapping_profiles WHERE client_id = %s AND report_type = %s AND platform = %s",
            (client_id, report_type, platform),
        )
        row = cur.fetchone()
        return row[0] if row else None


@with_reconnect
def save_mapping_profile(client_id: str, report_type: str, platform: str, mapping: dict) -> None:
    with get_conn().cursor() as cur:
        cur.execute(
            """INSERT INTO mapping_profiles (client_id, report_type, platform, mapping) VALUES (%s, %s, %s, %s)
               ON CONFLICT (client_id, report_type, platform) DO UPDATE SET mapping = EXCLUDED.mapping""",
            (client_id, report_type, platform, Jsonb(mapping)),
        )
