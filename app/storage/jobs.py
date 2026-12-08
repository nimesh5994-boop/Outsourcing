"""Jobs (one client, one period) and the uploads that belong to them."""
from datetime import datetime

from app.storage.db import get_conn, get_entity, list_entities, new_id, put_entity, with_reconnect
from app.storage.files import save_file

# ---------- jobs ----------

def create_job(
    client_id: str, client_name: str,
    current_period_start: str, current_period_end: str,
    comparative_period_start: str | None, comparative_period_end: str | None,
) -> dict:
    job_id = new_id("job")
    job = {
        "id": job_id,
        "client_id": client_id,
        "client_name": client_name,
        "current_period_start": current_period_start,
        "current_period_end": current_period_end,
        "comparative_period_start": comparative_period_start,
        "comparative_period_end": comparative_period_end,
        "current_label": _period_label(current_period_start, current_period_end),
        "comparative_label": _period_label(comparative_period_start, comparative_period_end) if comparative_period_end else "",
        "created_at": datetime.utcnow().isoformat(),
        "status": "draft",
        "uploads": {},
    }
    put_entity("job", job_id, client_id, job)
    return job


def _period_label(start: str, end: str) -> str:
    start_d, end_d = datetime.fromisoformat(start), datetime.fromisoformat(end)
    if (start_d.month, start_d.day) == (1, 1) and (end_d.month, end_d.day) == (12, 31):
        return f"Year ended {end_d:%d %B %Y}"
    return f"{start_d:%d %b %Y} to {end_d:%d %b %Y}"


def get_job(job_id: str) -> dict | None:
    return get_entity("job", job_id)


def save_job(job: dict) -> None:
    put_entity("job", job["id"], job["client_id"], job)


def list_jobs(client_id: str | None = None) -> list[dict]:
    return list_entities("job", client_id, order_by_id_desc=True)


@with_reconnect
def delete_job(job_id: str) -> None:
    """Removes a job and every file that belongs to it - every confirmed
    upload plus the generated output workbook, if one exists (files.job_id
    is set on both, from save_file()'s job_id argument). Leaves the client
    and every other job untouched, so a preparer can start this job over
    (re-upload, re-confirm, re-generate) without losing anything else."""
    with get_conn().cursor() as cur:
        cur.execute("DELETE FROM files WHERE job_id = %s", (job_id,))
        cur.execute("DELETE FROM entities WHERE kind = %s AND id = %s", ("job", job_id))


def add_upload(job: dict, report_type: str, period: str, platform: str, filename: str, content: bytes, columns: list[str]) -> str:
    file_id = save_file("upload", job["id"], filename, content)
    upload_id = new_id("upload")
    job["uploads"][upload_id] = {
        "id": upload_id,
        "report_type": report_type,
        "period": period,
        "platform": platform,
        "filename": filename,
        "file_id": file_id,
        "columns": columns,
        "mapping": None,
        "confirmed": False,
    }
    save_job(job)
    return upload_id
