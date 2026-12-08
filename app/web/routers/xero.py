"""Connecting a client to Xero and pulling reports into a job."""
import os
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response

from app import storage
from app.integrations.xero import api as xero_api
from app.integrations.xero import pull as xero_pull
from app.web import auth
from app.web.access import authorize_client, authorize_job

router = APIRouter()


def _xero_state_serializer():
    from itsdangerous import URLSafeTimedSerializer
    return URLSafeTimedSerializer(os.environ["SECRET_KEY"], salt="wpa-xero-oauth")


def _xero_redirect_uri(request: Request) -> str:
    configured = os.environ.get("XERO_REDIRECT_URI")
    if configured:
        return configured
    base = str(request.base_url).rstrip("/")
    if base.startswith("http://") and "localhost" not in base and "127.0.0.1" not in base:
        base = "https://" + base[len("http://"):]
    return base + "/xero/callback"


@router.get("/clients/{client_id}/xero/connect")
def xero_connect(request: Request, client_id: str, user: dict = Depends(auth.current_user_dep)):
    authorize_client(user, client_id)
    auth.require_role(user, "partner", "manager")
    if not xero_api.configured():
        return RedirectResponse(f"/clients/{client_id}?xero=not_configured", status_code=303)
    state = _xero_state_serializer().dumps({"client_id": client_id, "user_id": user["id"]})
    return RedirectResponse(xero_api.authorize_url(_xero_redirect_uri(request), state), status_code=303)


@router.get("/xero/callback")
def xero_callback(request: Request, code: str = "", state: str = "", error: str = "", user: dict = Depends(auth.current_user_dep)):
    from itsdangerous import BadSignature
    try:
        payload = _xero_state_serializer().loads(state, max_age=600)
    except BadSignature:
        raise HTTPException(status_code=400, detail="Invalid or expired Xero connection request - start again from the client page.")
    if payload["user_id"] != user["id"]:
        raise HTTPException(status_code=400, detail="This Xero connection request was started by a different user.")
    client_id = payload["client_id"]
    authorize_client(user, client_id)
    auth.require_role(user, "partner", "manager")

    if error or not code:
        return RedirectResponse(f"/clients/{client_id}?xero=denied", status_code=303)
    try:
        tokens = xero_api.exchange_code(code, _xero_redirect_uri(request))
        tenants = xero_api.list_tenants(xero_api.decrypt_token(tokens["access_token_enc"]))
    except xero_api.XeroError:
        return RedirectResponse(f"/clients/{client_id}?xero=failed", status_code=303)
    if not tenants:
        return RedirectResponse(f"/clients/{client_id}?xero=failed", status_code=303)

    connection = {**tokens, "tenants": tenants, "connected_by": user["id"], "connected_at": datetime.now(timezone.utc).isoformat()}
    if len(tenants) == 1:
        connection.update(tenant_id=tenants[0]["tenant_id"], tenant_name=tenants[0]["tenant_name"], connection_id=tenants[0]["connection_id"])
    storage.save_xero_connection(client_id, connection)
    return RedirectResponse(f"/clients/{client_id}?xero={'connected' if len(tenants) == 1 else 'choose'}", status_code=303)


@router.post("/clients/{client_id}/xero/tenant")
def xero_choose_tenant(client_id: str, tenant_id: str = Form(...), user: dict = Depends(auth.current_user_dep)):
    authorize_client(user, client_id)
    auth.require_role(user, "partner", "manager")
    conn = storage.get_xero_connection(client_id)
    chosen = next((t for t in (conn or {}).get("tenants", []) if t["tenant_id"] == tenant_id), None)
    if not chosen:
        raise HTTPException(status_code=400, detail="Unknown organisation.")
    conn.update(tenant_id=chosen["tenant_id"], tenant_name=chosen["tenant_name"], connection_id=chosen["connection_id"])
    storage.save_xero_connection(client_id, conn)
    return RedirectResponse(f"/clients/{client_id}?xero=tenant_set", status_code=303)


@router.post("/clients/{client_id}/xero/disconnect")
def xero_disconnect(client_id: str, user: dict = Depends(auth.current_user_dep)):
    authorize_client(user, client_id)
    auth.require_role(user, "partner", "manager")
    conn = storage.get_xero_connection(client_id)
    if conn and conn.get("connection_id"):
        try:
            client, _ = xero_pull.connected_client(client_id)
            xero_api.disconnect(conn["connection_id"], client._access_token())
        except xero_api.XeroError:
            pass  # revocation is best effort; the stored credentials are removed regardless
    storage.delete_xero_connection(client_id)
    return RedirectResponse(f"/clients/{client_id}?xero=disconnected", status_code=303)


@router.post("/jobs/{job_id}/xero/pull")
def xero_pull_job(job_id: str, user: dict = Depends(auth.current_user_dep)):
    """Pulls the Trial Balance (current + comparative) and account types
    from Xero into this job. The ledger (Journals) is pulled separately,
    in resumable batches - see xero_pull_journals."""
    job, client = authorize_job(user, job_id)
    try:
        xc, conn = xero_pull.connected_client(client["id"])
        xero_pull.pull_core(job, xc, conn["tenant_name"])
        job["xero_message"] = None
    except xero_api.XeroError as exc:
        job = storage.get_job(job_id)
        job["xero_message"] = str(exc)
    storage.save_job(job)
    return RedirectResponse(f"/jobs/{job_id}#xero", status_code=303)


@router.get("/jobs/{job_id}/xero/raw/{name}")
def xero_raw_report(job_id: str, name: str, user: dict = Depends(auth.current_user_dep)):
    """The unmodified JSON Xero returned for one pulled report, kept with the
    pull so a number that looks wrong can be traced to what Xero actually
    sent (and the converters checked against a real organisation)."""
    job, _client = authorize_job(user, job_id)
    auth.require_role(user, "partner", "manager")
    file_id = ((job.get("xero_pull") or {}).get("raw") or {}).get(name)
    content = storage.load_file(file_id) if file_id else None
    if content is None:
        raise HTTPException(status_code=404)
    return Response(content=content, media_type="application/json",
                    headers={"Content-Disposition": f'attachment; filename="xero_{name}.json"'})


@router.post("/jobs/{job_id}/xero/pull-journals")
def xero_pull_journals(job_id: str, user: dict = Depends(auth.current_user_dep)):
    job, client = authorize_job(user, job_id)
    try:
        xc, _conn = xero_pull.connected_client(client["id"])
        state = xero_pull.pull_journals_batch(job, xc)
    except xero_api.XeroError as exc:
        return JSONResponse({"status": "error", "message": str(exc)})
    return JSONResponse({k: v for k, v in state.items() if k != "batch_file_ids"})
