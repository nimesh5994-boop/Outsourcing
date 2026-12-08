"""Authorisation helpers every route uses to load a practice, client or job and check the signed-in user may see it."""
from fastapi import HTTPException

from app import storage
from app.web import auth


def authorize_practice(user: dict, practice_id: str) -> dict:
    practice = storage.get_practice(practice_id)
    if not practice or user["practice_id"] != practice_id:
        raise HTTPException(status_code=404)
    return practice


def authorize_client(user: dict, client_id: str) -> dict:
    client = storage.get_client(client_id)
    if not client or client["practice_id"] != user["practice_id"]:
        raise HTTPException(status_code=404)
    if user["role"] == "preparer" and not storage.has_client_access(user["id"], client_id):
        raise auth.Forbidden("You don't have access to this client.")
    return client


def authorize_job(user: dict, job_id: str) -> tuple[dict, dict]:
    job = storage.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404)
    client = authorize_client(user, job["client_id"])
    return job, client
