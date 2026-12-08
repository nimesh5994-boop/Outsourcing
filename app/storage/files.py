"""Uploaded reports, template workbooks and generated workbooks, stored as bytes alongside the job they belong to."""
from app.storage.db import get_conn, new_id, with_reconnect

# ---------- file storage (uploads, templates, generated output) ----------

@with_reconnect
def save_file(kind: str, job_id: str | None, filename: str, content: bytes, content_type: str | None = None) -> str:
    file_id = new_id("file")
    with get_conn().cursor() as cur:
        cur.execute(
            "INSERT INTO files (id, job_id, kind, filename, content, content_type) VALUES (%s, %s, %s, %s, %s, %s)",
            (file_id, job_id, kind, filename, content, content_type),
        )
    return file_id


@with_reconnect
def delete_file(file_id: str) -> None:
    with get_conn().cursor() as cur:
        cur.execute("DELETE FROM files WHERE id = %s", (file_id,))


@with_reconnect
def load_file(file_id: str) -> bytes | None:
    with get_conn().cursor() as cur:
        cur.execute("SELECT content FROM files WHERE id = %s", (file_id,))
        row = cur.fetchone()
        return bytes(row[0]) if row else None
