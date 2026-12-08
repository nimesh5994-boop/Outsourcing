"""Practices: the top-level tenant that owns users, templates and clients."""
from datetime import datetime

from app.storage.clients import delete_client, list_clients
from app.storage.db import get_conn, get_entity, list_entities, new_id, put_entity, with_reconnect

# ---------- practices ----------

def create_practice(name: str) -> dict:
    practice_id = new_id("practice")
    practice = {"id": practice_id, "name": name, "created_at": datetime.utcnow().isoformat(), "default_template_id": None}
    put_entity("practice", practice_id, None, practice)
    return practice


def get_practice(practice_id: str) -> dict | None:
    return get_entity("practice", practice_id)


def save_practice(practice: dict) -> None:
    put_entity("practice", practice["id"], None, practice)


def list_practices() -> list[dict]:
    return list_entities("practice")


# ---------- practice teardown ----------

@with_reconnect
def delete_practice(practice_id: str) -> None:
    """Removes a practice and everything under it: every client (via
    delete_client, so each client's jobs/uploads/mapping profiles/access
    grants go too), every template and its stored file, and every user
    account in the practice (nobody can log into a deleted practice
    afterwards). This is the top-level teardown - nothing about this
    practice survives it, and there is no undo."""
    for client in list_clients(practice_id):
        delete_client(client["id"])

    with get_conn().cursor() as cur:
        cur.execute("SELECT data FROM entities WHERE kind = %s AND parent_id = %s", ("template", practice_id))
        template_file_ids = [row[0]["file_id"] for row in cur.fetchall() if row[0].get("file_id")]
        if template_file_ids:
            cur.execute("DELETE FROM files WHERE id = ANY(%s)", (template_file_ids,))
        cur.execute("DELETE FROM entities WHERE kind = %s AND parent_id = %s", ("template", practice_id))

        cur.execute("SELECT id FROM users WHERE practice_id = %s", (practice_id,))
        user_ids = [row[0] for row in cur.fetchall()]
        if user_ids:
            cur.execute("DELETE FROM client_access WHERE user_id = ANY(%s)", (user_ids,))
        cur.execute("DELETE FROM users WHERE practice_id = %s", (practice_id,))

        cur.execute("DELETE FROM entities WHERE kind = %s AND id = %s", ("practice", practice_id))
