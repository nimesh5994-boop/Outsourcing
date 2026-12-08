import io
import json
import os
import secrets
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from app.core.account_types import derive_pl_bs_from_tb
from app.core.results import MATERIALITY_AMOUNT, VARIANCE_PCT_THRESHOLD
from app.reconciliation import (
    accruals_prepayments,
    control_accounts,
    fixed_assets,
    nominal_matrix,
    paye_reconciliation,
    recon,
    tb_tieout,
    vat_reconciliation,
)
from app.review import (
    anomaly_detection,
    compliance_checks,
    going_concern,
    pl_variance,
    reconciliation_agent,
    related_party_transactions,
    statutory_deadlines,
)
from app.web import auth
from app.ingest import (
    brightpay_reports,
    document_detection,
    mapping,
    parsers,
    pdf_extraction,
    vat_periods,
    xero_reports,
)
from app.tax import corporation_tax
from app.core import financial_statements
from app.integrations import mailer
from app import storage
from app.integrations.xero import api as xero_api, pull as xero_pull
from app.workbook.assembly import build_workbook, build_workbook_into_template
from app.core.schemas import (
    PAYE_RECON_TYPES,
    PERIODS,
    PLATFORMS,
    REPORT_LABELS,
    REPORT_SCHEMAS,
    REPORT_TYPES,
    REQUIRED_FIELDS,
    VAT_RECON_TYPES,
)

BASE_DIR = Path(__file__).resolve().parent
app = FastAPI(title="Working Paper Automation")
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))


@app.exception_handler(auth.Unauthenticated)
async def _unauthenticated_handler(request: Request, exc: auth.Unauthenticated):
    return RedirectResponse(f"/login?next={request.url.path}", status_code=303)


@app.exception_handler(auth.Forbidden)
async def _forbidden_handler(request: Request, exc: auth.Forbidden):
    user = auth.get_current_user(request)
    return templates.TemplateResponse(
        "error.html", {"request": request, "current_user": user, "message": exc.message}, status_code=403,
    )


def _authorize_practice(user: dict, practice_id: str) -> dict:
    practice = storage.get_practice(practice_id)
    if not practice or user["practice_id"] != practice_id:
        raise HTTPException(status_code=404)
    return practice


def _authorize_client(user: dict, client_id: str) -> dict:
    client = storage.get_client(client_id)
    if not client or client["practice_id"] != user["practice_id"]:
        raise HTTPException(status_code=404)
    if user["role"] == "preparer" and not storage.has_client_access(user["id"], client_id):
        raise auth.Forbidden("You don't have access to this client.")
    return client


def _authorize_job(user: dict, job_id: str) -> tuple[dict, dict]:
    job = storage.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404)
    client = _authorize_client(user, job["client_id"])
    return job, client

# Canonical field(s) a given (report_type, period) upload feeds into the recon engine under.
DATA_KEY = {
    ("trial_balance", "current"): "tb_current",
    ("trial_balance", "comparative"): "tb_comparative",
    ("nominal_activity", "current"): "nominal_current",
    ("nominal_activity", "comparative"): "nominal_comparative",
    ("aged_debtors", "current"): "aged_debtors",
    ("aged_creditors", "current"): "aged_creditors",
    ("vat_return", "current"): "vat_return",
    ("vat_return", "comparative"): "vat_return_comparative",
    ("bank_statement", "current"): "bank_statement",
    ("profit_and_loss", "current"): "pl_current",
    ("profit_and_loss", "comparative"): "pl_comparative",
    ("balance_sheet", "current"): "bs_current",
    ("balance_sheet", "comparative"): "bs_comparative",
    ("fixed_asset_register", "current"): "fixed_asset_register",
    ("fixed_asset_register", "comparative"): "fixed_asset_register",
    # vat_gl / vat_filed_sales / vat_filed_purchases are handled separately
    # in _load_canonical_data - every confirmed upload of one of those
    # types is concatenated (not just the latest one under a single key),
    # since the VAT Reconciliation workspace expects up to 10 filed-return
    # files combined into one dataset.
}

# section_report_type type_hints accepted on /jobs/{id}/uploads - the
# generic per-report-type sections (REPORT_TYPES) plus the VAT
# Reconciliation workspace's three dedicated upload zones. Kept as a
# separate list rather than folding VAT_RECON_TYPES into REPORT_TYPES so
# the general auto-detect classifier (document_detection.classify_report_type,
# only reached when no type_hint is given) never scores an unclassified
# bulk upload against these VAT-specific schemas.
UPLOADABLE_TYPES = REPORT_TYPES + VAT_RECON_TYPES


@app.get("/")
def home():
    return RedirectResponse("/practices")


@app.get("/practices")
def list_practices(request: Request, invite: str = ""):
    user = auth.get_current_user(request)
    if user:
        return RedirectResponse(f"/practices/{user['practice_id']}", status_code=303)
    # anonymous: not a directory of every practice (that would leak tenant
    # names to the world) - just the log-in / create-a-practice landing page.
    # Signup is invite-only (see /admin/invites) - the create-practice form
    # only renders at all when the link carries a still-unused invite
    # token, so a random visitor never even sees a way to self-register.
    invite_record = storage.get_invite(invite) if invite else None
    if invite_record and invite_record["used"]:
        invite_record = None
    return templates.TemplateResponse("practices.html", {
        "request": request, "current_user": None, "invite_token": invite, "invite": invite_record,
    })


@app.post("/practices")
def create_practice(
    request: Request,
    invite_token: str = Form(...),
    practice_name: str = Form(...), admin_name: str = Form(...),
    admin_email: str = Form(...), admin_password: str = Form(...),
):
    invite = storage.get_invite(invite_token)
    if not invite or invite["used"]:
        return templates.TemplateResponse("practices.html", {
            "request": request, "current_user": None, "invite_token": invite_token, "invite": None,
            "error": "This invitation link is invalid or has already been used - ask for a new one.",
        }, status_code=400)
    if invite["email"] != admin_email.strip().lower():
        return templates.TemplateResponse("practices.html", {
            "request": request, "current_user": None, "invite_token": invite_token, "invite": invite,
            "error": "This invitation was issued to a different email address.",
        }, status_code=400)
    if storage.get_user_by_email(admin_email):
        return templates.TemplateResponse("practices.html", {
            "request": request, "current_user": None, "invite_token": invite_token, "invite": invite,
            "error": "That email is already registered - log in instead.",
        }, status_code=400)

    practice = storage.create_practice(practice_name.strip())
    password_hash = auth.hash_password(admin_password)
    user = storage.create_user(practice["id"], admin_email, password_hash, admin_name.strip(), "partner")
    storage.mark_invite_used(invite_token, practice["id"])

    response = RedirectResponse(f"/practices/{practice['id']}", status_code=303)
    auth.set_session_cookie(response, request, user["id"])
    return response


def _require_admin_secret(secret: str) -> None:
    """Gates the /admin/invites screens - a single shared secret (env var
    ADMIN_SECRET), not a real user account, since this is an operator-only
    tool with exactly one operator today. 404s rather than 403s on a
    missing/wrong secret so the route's existence isn't confirmed to
    anyone probing it, matching _authorize_practice/_authorize_client's
    same defensive choice elsewhere in this file. Unset ADMIN_SECRET locks
    the feature out entirely (safe default) rather than falling open."""
    expected = os.getenv("ADMIN_SECRET")
    if not expected or secret != expected:
        raise HTTPException(status_code=404)


@app.get("/admin/invites")
def admin_list_invites(request: Request, secret: str = "", sent: str = ""):
    _require_admin_secret(secret)
    invites = sorted(storage.list_invites(), key=lambda i: i["created_at"], reverse=True)
    return templates.TemplateResponse("admin_invites.html", {
        "request": request, "current_user": None, "secret": secret, "invites": invites,
        "base_url": str(request.base_url).rstrip("/"), "sent": sent,
    })


@app.post("/admin/invites")
def admin_create_invite(request: Request, secret: str = Form(...), email: str = Form(...)):
    _require_admin_secret(secret)
    invite = storage.create_invite(email)
    invite_link = f"{str(request.base_url).rstrip('/')}/practices?invite={invite['id']}"
    emailed = mailer.send_invite_email(invite["email"], invite_link)
    return RedirectResponse(f"/admin/invites?secret={secret}&sent={'1' if emailed else '0'}", status_code=303)


@app.post("/admin/invites/{token}/revoke")
def admin_revoke_invite(token: str, secret: str = Form(...)):
    _require_admin_secret(secret)
    storage.revoke_invite(token)
    return RedirectResponse(f"/admin/invites?secret={secret}", status_code=303)


@app.post("/admin/create-user")
def admin_create_user(secret: str = Form(...), practice_id: str = Form(...), name: str = Form(...),
                       email: str = Form(...), password: str = Form(...), role: str = Form(...)):
    """Ops escape hatch: provisions a practice user with a real password
    directly, for the case where the person has no real mailbox to receive
    the normal invite-by-email link (see create_user below). Not linked
    from any page - reached only by an operator who already has the admin
    secret, calling it directly."""
    _require_admin_secret(secret)
    if not storage.get_practice(practice_id):
        raise HTTPException(status_code=404, detail="No such practice")
    if role not in auth.ROLES:
        raise HTTPException(status_code=400, detail="Invalid role")
    if storage.get_user_by_email(email):
        raise HTTPException(status_code=400, detail="That email is already registered.")
    password_hash = auth.hash_password(password)
    new_user = storage.create_user(practice_id, email, password_hash, name.strip(), role)
    return {"ok": True, "user_id": new_user["id"], "practice_id": practice_id, "role": role}


@app.get("/login")
def login_form(request: Request, next: str = "/practices", reset: str = "", activated: str = ""):
    user = auth.get_current_user(request)
    if user:
        return RedirectResponse(auth.safe_next_path(next), status_code=303)
    return templates.TemplateResponse("login.html", {
        "request": request, "current_user": None, "next": next, "reset": reset, "activated": activated,
    })


@app.post("/login")
def login_submit(request: Request, email: str = Form(...), password: str = Form(...), next: str = Form("/practices")):
    user = storage.get_user_by_email(email)
    if not user or not auth.verify_password(password, user["password_hash"]):
        return templates.TemplateResponse("login.html", {
            "request": request, "current_user": None, "next": next, "error": "Invalid email or password.",
        }, status_code=400)
    response = RedirectResponse(auth.safe_next_path(next), status_code=303)
    auth.set_session_cookie(response, request, user["id"])
    return response


@app.post("/logout")
def logout():
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie(auth.SESSION_COOKIE)
    return response


PASSWORD_RESET_MAX_AGE = timedelta(hours=1)
USER_SETUP_MAX_AGE = timedelta(days=7)


def _valid_user_token(getter, token: str, max_age: timedelta) -> dict | None:
    """None if the token doesn't exist, was already used, or is older than
    max_age - callers treat all three identically (a generic "invalid or
    expired" message), so there's no need to distinguish them. Shared by
    password-reset (1 hour - a security recovery link) and user-setup
    (7 days - a new hire may not check their invite email right away)."""
    entity = getter(token)
    if not entity or entity["used"]:
        return None
    created_at = datetime.fromisoformat(entity["created_at"])
    if datetime.utcnow() - created_at > max_age:
        return None
    return entity


def _valid_password_reset(token: str) -> dict | None:
    return _valid_user_token(storage.get_password_reset, token, PASSWORD_RESET_MAX_AGE)


def _valid_user_setup(token: str) -> dict | None:
    return _valid_user_token(storage.get_user_setup, token, USER_SETUP_MAX_AGE)


@app.get("/forgot-password")
def forgot_password_form(request: Request, sent: str = ""):
    return templates.TemplateResponse("forgot_password.html", {"request": request, "current_user": None, "sent": sent})


@app.post("/forgot-password")
def forgot_password_submit(request: Request, email: str = Form(...)):
    # Always redirects to the same "check your email" state whether or not
    # the address matches an account - confirming/denying a match here would
    # let this form be used to enumerate registered emails.
    user = storage.get_user_by_email(email)
    if user:
        reset = storage.create_password_reset(user["id"])
        reset_link = f"{str(request.base_url).rstrip('/')}/reset-password?token={reset['id']}"
        mailer.send_password_reset_email(user["email"], reset_link)
    return RedirectResponse("/forgot-password?sent=1", status_code=303)


@app.get("/reset-password")
def reset_password_form(request: Request, token: str = ""):
    valid = _valid_password_reset(token) is not None
    return templates.TemplateResponse("reset_password.html", {
        "request": request, "current_user": None, "token": token, "valid": valid,
    })


@app.post("/reset-password")
def reset_password_submit(request: Request, token: str = Form(...), password: str = Form(...)):
    reset = _valid_password_reset(token)
    if not reset:
        return templates.TemplateResponse("reset_password.html", {
            "request": request, "current_user": None, "token": token, "valid": False,
        }, status_code=400)
    if len(password) < 8:
        return templates.TemplateResponse("reset_password.html", {
            "request": request, "current_user": None, "token": token, "valid": True,
            "error": "Password must be at least 8 characters.",
        }, status_code=400)
    storage.set_user_password(reset["user_id"], auth.hash_password(password))
    storage.mark_password_reset_used(token)
    return RedirectResponse("/login?reset=1", status_code=303)


@app.get("/set-password")
def set_password_form(request: Request, token: str = ""):
    valid = _valid_user_setup(token) is not None
    return templates.TemplateResponse("set_password.html", {
        "request": request, "current_user": None, "token": token, "valid": valid,
    })


@app.post("/set-password")
def set_password_submit(request: Request, token: str = Form(...), password: str = Form(...)):
    setup = _valid_user_setup(token)
    if not setup:
        return templates.TemplateResponse("set_password.html", {
            "request": request, "current_user": None, "token": token, "valid": False,
        }, status_code=400)
    if len(password) < 8:
        return templates.TemplateResponse("set_password.html", {
            "request": request, "current_user": None, "token": token, "valid": True,
            "error": "Password must be at least 8 characters.",
        }, status_code=400)
    storage.set_user_password(setup["user_id"], auth.hash_password(password))
    storage.mark_user_setup_used(token)
    return RedirectResponse("/login?activated=1", status_code=303)


@app.get("/practices/{practice_id}")
def practice_detail(request: Request, practice_id: str, user: dict = Depends(auth.current_user_dep)):
    practice = _authorize_practice(user, practice_id)
    templates_list = storage.list_templates(practice_id)
    return templates.TemplateResponse("practice_detail.html", {
        "request": request, "current_user": user, "practice": practice, "templates_list": templates_list,
        "breadcrumbs": [{"label": practice["name"]}],
    })


@app.get("/practices/{practice_id}/clients")
def practice_clients(request: Request, practice_id: str, user: dict = Depends(auth.current_user_dep)):
    practice = _authorize_practice(user, practice_id)
    templates_list = storage.list_templates(practice_id)
    clients = storage.list_clients(practice_id)
    if user["role"] == "preparer":
        accessible = set(storage.list_client_access(user["id"]))
        clients = [c for c in clients if c["id"] in accessible]
    template_names = {t["id"]: t["name"] for t in templates_list}
    return templates.TemplateResponse("practice_clients.html", {
        "request": request, "current_user": user, "practice": practice, "templates_list": templates_list,
        "clients": clients, "template_names": template_names,
        "breadcrumbs": [{"label": practice["name"], "url": f"/practices/{practice_id}"}, {"label": "Clients"}],
    })


@app.post("/practices/{practice_id}/templates")
async def upload_template(practice_id: str, name: str = Form(...), file: UploadFile = None,
                           user: dict = Depends(auth.current_user_dep)):
    _authorize_practice(user, practice_id)
    auth.require_role(user, "partner", "manager")
    content = await file.read()
    storage.create_template(practice_id, name.strip(), content, file.filename)
    return RedirectResponse(f"/practices/{practice_id}", status_code=303)


@app.get("/practices/{practice_id}/templates/{template_id}")
def template_detail(request: Request, practice_id: str, template_id: str, user: dict = Depends(auth.current_user_dep)):
    import json as _json
    practice = _authorize_practice(user, practice_id)
    auth.require_role(user, "partner", "manager")
    template = storage.get_template(practice_id, template_id)
    return templates.TemplateResponse("template_detail.html", {
        "request": request, "current_user": user, "practice_id": practice_id, "template": template,
        "config_json": _json.dumps(template["config"], indent=2),
        "breadcrumbs": [{"label": practice["name"], "url": f"/practices/{practice_id}"}, {"label": template["name"]}],
    })


@app.post("/practices/{practice_id}/templates/{template_id}/config")
async def save_template_config(request: Request, practice_id: str, template_id: str,
                                user: dict = Depends(auth.current_user_dep)):
    import json as _json
    _authorize_practice(user, practice_id)
    auth.require_role(user, "partner", "manager")
    form = await request.form()
    template = storage.get_template(practice_id, template_id)
    try:
        template["config"] = _json.loads(form.get("config_json"))
    except _json.JSONDecodeError as exc:
        return templates.TemplateResponse("template_detail.html", {
            "request": request, "current_user": user, "practice_id": practice_id, "template": template,
            "config_json": form.get("config_json"), "error": f"Invalid JSON: {exc}",
        })
    storage.save_template(template)
    return RedirectResponse(f"/practices/{practice_id}/templates/{template_id}", status_code=303)


@app.post("/practices/{practice_id}/templates/{template_id}/make-default")
def make_template_default(practice_id: str, template_id: str, user: dict = Depends(auth.current_user_dep)):
    practice = _authorize_practice(user, practice_id)
    auth.require_role(user, "partner", "manager")
    practice["default_template_id"] = template_id
    storage.save_practice(practice)
    return RedirectResponse(f"/practices/{practice_id}", status_code=303)


@app.post("/practices/{practice_id}/clients")
def create_client(practice_id: str, name: str = Form(...), template_id: str = Form(""),
                   user: dict = Depends(auth.current_user_dep)):
    practice = _authorize_practice(user, practice_id)
    auth.require_role(user, "partner", "manager")
    chosen_template = template_id or practice.get("default_template_id")
    client = storage.create_client(practice_id, name.strip(), chosen_template)
    return RedirectResponse(f"/clients/{client['id']}", status_code=303)


@app.get("/practices/{practice_id}/users")
def list_users(request: Request, practice_id: str, user: dict = Depends(auth.current_user_dep)):
    practice = _authorize_practice(user, practice_id)
    auth.require_role(user, "partner")
    practice_users = storage.list_users(practice_id)
    clients = storage.list_clients(practice_id)
    access_by_user = {u["id"]: set(storage.list_client_access(u["id"])) for u in practice_users if u["role"] == "preparer"}
    pending_by_user = {u["id"]: storage.user_setup_pending(u["id"]) for u in practice_users}
    return templates.TemplateResponse("users.html", {
        "request": request, "current_user": user, "practice_id": practice_id,
        "practice_users": practice_users, "clients": clients, "access_by_user": access_by_user,
        "pending_by_user": pending_by_user, "roles": auth.ROLES,
        "breadcrumbs": [{"label": practice["name"], "url": f"/practices/{practice_id}"}, {"label": "Users"}],
    })


@app.post("/practices/{practice_id}/users")
def create_user(request: Request, practice_id: str, name: str = Form(...), email: str = Form(...),
                 role: str = Form(...), user: dict = Depends(auth.current_user_dep)):
    practice = _authorize_practice(user, practice_id)
    auth.require_role(user, "partner")
    if role not in auth.ROLES:
        raise HTTPException(status_code=400, detail="Invalid role")
    if storage.get_user_by_email(email):
        raise auth.Forbidden("That email is already registered.")
    # New users don't get a password from the partner creating them - they
    # get a single-use setup link by email instead (see /set-password) and
    # choose their own. The password_hash they're created with is random
    # and never shared, so the account simply can't log in until then.
    placeholder_hash = auth.hash_password(secrets.token_urlsafe(32))
    new_user = storage.create_user(practice_id, email, placeholder_hash, name.strip(), role)
    setup = storage.create_user_setup(new_user["id"])
    setup_link = f"{str(request.base_url).rstrip('/')}/set-password?token={setup['id']}"
    mailer.send_new_user_email(new_user["email"], practice["name"], role, setup_link)
    return RedirectResponse(f"/practices/{practice_id}/users", status_code=303)


@app.post("/practices/{practice_id}/users/{user_id}/client-access")
async def set_user_client_access(request: Request, practice_id: str, user_id: str,
                                  user: dict = Depends(auth.current_user_dep)):
    _authorize_practice(user, practice_id)
    auth.require_role(user, "partner")
    target = storage.get_user(user_id)
    if not target or target["practice_id"] != practice_id:
        raise HTTPException(status_code=404)
    form = await request.form()
    client_ids = form.getlist("client_ids")
    storage.set_client_access(user_id, client_ids)
    return RedirectResponse(f"/practices/{practice_id}/users", status_code=303)


@app.post("/practices/{practice_id}/users/{user_id}/delete")
def delete_user(practice_id: str, user_id: str, user: dict = Depends(auth.current_user_dep)):
    _authorize_practice(user, practice_id)
    auth.require_role(user, "partner")
    target = storage.get_user(user_id)
    if not target or target["practice_id"] != practice_id:
        raise HTTPException(status_code=404)
    if target["id"] == user["id"]:
        raise auth.Forbidden("You can't remove your own account.")
    storage.delete_user(user_id)
    return RedirectResponse(f"/practices/{practice_id}/users", status_code=303)


@app.get("/clients/{client_id}")
def client_detail(request: Request, client_id: str, user: dict = Depends(auth.current_user_dep)):
    client = _authorize_client(user, client_id)
    jobs = storage.list_jobs(client_id)
    practice = storage.get_practice(client["practice_id"])
    practice_templates = storage.list_templates(client["practice_id"])
    return templates.TemplateResponse("client_detail.html", {
        "request": request, "current_user": user, "client": client, "jobs": jobs,
        "practice_templates": practice_templates,
        "xero": _xero_view(client_id, request.query_params.get("xero")),
        "breadcrumbs": [
            {"label": practice["name"], "url": f"/practices/{client['practice_id']}"},
            {"label": "Clients", "url": f"/practices/{client['practice_id']}/clients"},
            {"label": client["name"]},
        ],
    })


@app.post("/clients/{client_id}/template")
def set_client_template(client_id: str, template_id: str = Form(""), user: dict = Depends(auth.current_user_dep)):
    """Switches which template this client's jobs build into - an empty
    template_id means the system's own generic workbook layout (no custom
    template), the same as a client created without one. Only affects
    jobs generated AFTER this change; an already-generated job's output
    isn't touched."""
    client = _authorize_client(user, client_id)
    auth.require_role(user, "partner", "manager")
    if template_id:
        if not storage.get_template(client["practice_id"], template_id):
            raise HTTPException(status_code=404, detail="Template not found")
        client["template_id"] = template_id
    else:
        client["template_id"] = None
    storage.save_client(client)
    return RedirectResponse(f"/clients/{client_id}", status_code=303)


@app.post("/jobs/{job_id}/delete")
def delete_job(job_id: str, user: dict = Depends(auth.current_user_dep)):
    """Deletes a job and everything that belongs to it (uploads, generated
    output) so a preparer can start it over from scratch - e.g. after a
    template/config change, or to re-run against corrected source files.
    The client itself, its other jobs, and its saved mapping profiles are
    untouched."""
    job, client = _authorize_job(user, job_id)
    auth.require_role(user, "partner", "manager")
    storage.delete_job(job_id)
    return RedirectResponse(f"/clients/{client['id']}", status_code=303)


@app.post("/clients/{client_id}/delete")
def delete_client(client_id: str, user: dict = Depends(auth.current_user_dep)):
    """Deletes a client and everything under it (every job, their uploads
    and generated workbooks, saved GL-mapping profiles, preparer access
    grants) - e.g. a client the practice no longer acts for, or one set up
    by mistake. The practice, its other clients, its templates, and its
    users are untouched. There is no undo."""
    client = _authorize_client(user, client_id)
    auth.require_role(user, "partner", "manager")
    storage.delete_client(client_id)
    return RedirectResponse(f"/practices/{client['practice_id']}/clients", status_code=303)


@app.post("/practices/{practice_id}/delete")
def delete_practice(practice_id: str, user: dict = Depends(auth.current_user_dep)):
    """Deletes the whole practice: every client (and their jobs/uploads),
    every template, and every user account - including the account making
    this request. Partner-only, since it also removes every other
    partner/manager/preparer in the practice, not just the caller's own
    access. There is no undo. Logs the caller out immediately afterwards,
    since their own user row (and its session) no longer exists."""
    practice = _authorize_practice(user, practice_id)
    auth.require_role(user, "partner")
    storage.delete_practice(practice_id)
    response = RedirectResponse("/practices", status_code=303)
    response.delete_cookie(auth.SESSION_COOKIE)
    return response


@app.post("/clients/{client_id}/jobs")
def create_job(
    client_id: str,
    current_period_start: str = Form(...), current_period_end: str = Form(...),
    comparative_period_start: str = Form(""), comparative_period_end: str = Form(""),
    user: dict = Depends(auth.current_user_dep),
):
    client = _authorize_client(user, client_id)
    job = storage.create_job(
        client_id, client["name"],
        current_period_start, current_period_end,
        comparative_period_start or None, comparative_period_end or None,
    )
    return RedirectResponse(f"/jobs/{job['id']}", status_code=303)


def _vat_period_coverage(job: dict) -> dict | None:
    """For a job that's opted into a VAT scheme (see the vat-setup route
    below), works out which of the expected quarterly/monthly filing
    periods are covered by an already-uploaded, confirmed VAT Return and
    which are still missing - so a preparer knows exactly what to chase
    before trusting the combined annual total _load_canonical_data builds
    (see main.py's DATA_KEY handling of report_type "vat_return"). Returns
    None if the job hasn't set a VAT period type at all."""
    vat_period_type = job.get("vat_period_type")
    if not vat_period_type:
        return None

    def _detected_ends(period: str) -> list[date | None]:
        return [
            date.fromisoformat(u["detected_period_end"]) if u.get("detected_period_end") else None
            for u in job["uploads"].values()
            if u["report_type"] == "vat_return" and u["period"] == period and u["confirmed"]
        ]

    current_expected = vat_periods.expected_period_ends(
        job["current_period_start"], job["current_period_end"], vat_period_type,
    )
    result = {
        "vat_period_type": vat_period_type,
        "current": vat_periods.period_coverage(current_expected, _detected_ends("current")),
        "comparative": None,
    }
    if job.get("comparative_period_start") and job.get("comparative_period_end"):
        comparative_expected = vat_periods.expected_period_ends(
            job["comparative_period_start"], job["comparative_period_end"], vat_period_type,
        )
        result["comparative"] = vat_periods.period_coverage(comparative_expected, _detected_ends("comparative"))
    return result


# report types that give a preparer a simple current/comparative "is it
# here yet" checklist (see _simple_period_coverage) - unlike VAT's
# multi-file-per-year quarterly/monthly wizard above, these are always
# exactly one file per period, so there's no scheme to choose and nothing
# to auto-generate; comparative is only ever meaningful for the ones
# DATA_KEY actually feeds a comparative-year figure from (trial_balance -
# used by the TB self-balance check and variance analysis both years;
# aged_debtors/aged_creditors have no comparative-year DATA_KEY entry at
# all, since the debtors/creditors control recon only ever needs the
# current listing against the current TB).
SIMPLE_CHECKLIST_TYPES = {
    "trial_balance": True,
    "aged_debtors": False,
    "aged_creditors": False,
}


def _simple_period_coverage(job: dict, report_type: str, supports_comparative: bool) -> dict:
    def _has_confirmed(period: str) -> bool:
        return any(
            u["report_type"] == report_type and u["period"] == period and u["confirmed"]
            for u in job["uploads"].values()
        )

    has_comparative_period = bool(job.get("comparative_period_start") and job.get("comparative_period_end"))
    return {
        "current": _has_confirmed("current"),
        "comparative": _has_confirmed("comparative") if supports_comparative and has_comparative_period else None,
    }


@app.get("/jobs/{job_id}")
def job_detail(request: Request, job_id: str, user: dict = Depends(auth.current_user_dep)):
    job, client = _authorize_job(user, job_id)
    practice = storage.get_practice(client["practice_id"])
    uploads_by_type = {rt: [] for rt in REPORT_TYPES}
    uploads_by_type.setdefault("", [])  # couldn't be classified at all
    for upload in job["uploads"].values():
        uploads_by_type.setdefault(upload["report_type"], []).append(upload)
    return templates.TemplateResponse("job_detail.html", {
        "request": request, "current_user": user, "job": job, "client": client,
        "report_types": REPORT_TYPES, "report_labels": REPORT_LABELS,
        "platforms": PLATFORMS, "periods": PERIODS,
        "uploads_by_type": uploads_by_type,
        "report_notes": client.get("report_notes", {}),
        "xero_job": _xero_job_view(client["id"], job),
        "progress_summary": _summarize_progress(job.get("progress")),
        "vat_recon_types": VAT_RECON_TYPES,
        "paye_recon_types": PAYE_RECON_TYPES,
        "vat_period_types": vat_periods.VAT_PERIOD_TYPE_LABELS,
        "vat_period_coverage": _vat_period_coverage(job),
        "simple_period_coverage": {
            rt: _simple_period_coverage(job, rt, supports_comparative)
            for rt, supports_comparative in SIMPLE_CHECKLIST_TYPES.items()
        },
        "breadcrumbs": [
            {"label": practice["name"], "url": f"/practices/{client['practice_id']}"},
            {"label": "Clients", "url": f"/practices/{client['practice_id']}/clients"},
            {"label": client["name"], "url": f"/clients/{client['id']}"},
            {"label": job["current_label"]},
        ],
    })


@app.post("/jobs/{job_id}/vat-setup")
def save_vat_setup(job_id: str, vat_period_type: str = Form(""), user: dict = Depends(auth.current_user_dep)):
    """One-time choice of VAT scheme (quarterly/monthly) for this job - once
    set, the VAT Return upload section shows exactly which filing periods
    are still missing (see _vat_period_coverage) instead of a preparer
    having to work that out by hand. An empty value clears it back to no
    checklist at all."""
    job, _client = _authorize_job(user, job_id)
    if vat_period_type and vat_period_type not in vat_periods.VAT_PERIOD_TYPES:
        raise HTTPException(status_code=400, detail="Invalid VAT period type")
    job["vat_period_type"] = vat_period_type or None
    storage.save_job(job)
    return RedirectResponse(f"/jobs/{job_id}", status_code=303)


@app.post("/jobs/{job_id}/tax-inputs")
def save_tax_inputs(
    job_id: str,
    ct_associated_companies: int = Form(0),
    ct_disallowable_additions: float = Form(0.0),
    ct_capital_allowances: float = Form(0.0),
    user: dict = Depends(auth.current_user_dep),
):
    job, _client = _authorize_job(user, job_id)
    job["ct_associated_companies"] = ct_associated_companies
    job["ct_disallowable_additions"] = ct_disallowable_additions
    job["ct_capital_allowances"] = ct_capital_allowances
    storage.save_job(job)
    return RedirectResponse(f"/jobs/{job_id}", status_code=303)


@app.post("/jobs/{job_id}/vat-recon-settings")
def save_vat_recon_settings(
    job_id: str,
    vat_recon_basis: str = Form("accrual"),
    vat_recon_tolerance: float = Form(0.0),
    user: dict = Depends(auth.current_user_dep),
):
    job, _client = _authorize_job(user, job_id)
    job["vat_recon_basis"] = vat_recon_basis if vat_recon_basis in ("accrual", "cash") else "accrual"
    job["vat_recon_tolerance"] = max(0.0, vat_recon_tolerance)
    storage.save_job(job)
    return RedirectResponse(f"/jobs/{job_id}#vat-recon", status_code=303)


def _jsonable(value):
    """A DataFrame cell can hold a pandas Timestamp, a numpy scalar, NaN/NaT,
    or a plain Python value - job["..."] is stored as Postgres JSONB (see
    storage._put_entity), which only accepts the plain kind, same reason
    job["summary"]/job["progress"] are built from plain dicts rather than
    passing DataFrame rows straight through."""
    if value is None:
        return None
    if isinstance(value, pd.Timestamp):
        return value.strftime("%Y-%m-%d") if not pd.isna(value) else None
    if value is pd.NaT:
        # A bare NaT (e.g. a combined-match row's own "date" field left
        # blank because the source row's date genuinely didn't parse) is
        # its own singleton type, NOT a pd.Timestamp subclass - isinstance
        # above never catches it, so a raw NaT reached json.dumps()
        # unconverted and crashed the whole save with a 500, found live
        # when a VAT reconciliation result contained an unmapped/blank
        # date field.
        return None
    if hasattr(value, "item"):  # numpy scalar (float64/int64/bool_)
        value = value.item()
    if isinstance(value, float) and pd.isna(value):
        return None
    return value


def _df_to_records(df: pd.DataFrame) -> list[dict]:
    if df is None or df.empty:
        return []
    return [{col: _jsonable(v) for col, v in row.items()} for row in df.to_dict(orient="records")]


def _df_columns(df: pd.DataFrame) -> list[str]:
    """The DataFrame's own column order, stored alongside its records so
    job_detail.html's results table can render columns in that order
    rather than a stored record's own key order - Postgres jsonb does
    NOT preserve object key insertion order on a save/reload round trip
    (it re-orders keys by length, then lexicographically), so a table
    with several similar-length column names came back visibly scrambled
    (TOTAL/DIFF ahead of Date, contra-account columns out of the rank-by-
    value order build_matrix put them in) even though every row's VALUES
    still lined up correctly under their own (equally scrambled) keys -
    found live via a screenshot of a standalone section's results, not
    caught by any test that only checked cell values, never column order."""
    if df is None or df.empty:
        return []
    return [str(c) for c in df.columns]


def _recon_result_to_dict(result) -> dict:
    return {
        "name": result.name, "status": result.status, "message": result.message,
        "detail": _df_to_records(result.detail), "detail_columns": _df_columns(result.detail),
        "extra_detail": _df_to_records(result.extra_detail), "extra_detail_columns": _df_columns(result.extra_detail),
        "extra_detail_label": result.extra_detail_label,
        "matched_detail": _df_to_records(getattr(result, "matched_detail", None)),
        "matched_detail_columns": _df_columns(getattr(result, "matched_detail", None)),
        "matched_detail_label": getattr(result, "matched_detail_label", ""),
    }


def _control_account_result_to_dict(result) -> dict:
    """Same {name/status/message/detail/extra_detail/matched_detail} shape
    _recon_result_to_dict produces, so job_detail.html's one results-
    rendering macro handles both without knowing the difference - even
    though ControlAccountResult is a different dataclass with its own
    field names (schedule/breakdown/extra_detail, not detail/extra_detail/
    matched_detail). breakdown (the aged-listing tie-out) is preferred for
    the "extra_detail" slot when present; movement_breakdown (the net-
    movement-by-contact view every OTHER control account gets instead)
    fills the same slot when there's no aged listing to show - a control
    account always has one or the other, never both, so nothing is lost
    picking whichever is populated."""
    breakdown, breakdown_label = result.breakdown, result.breakdown_label
    if breakdown is None or breakdown.empty:
        breakdown, breakdown_label = result.movement_breakdown, result.movement_breakdown_label
    return {
        "name": f"{result.account_code} – {result.account_name}", "status": result.status, "message": result.message,
        "detail": _df_to_records(result.schedule), "detail_columns": _df_columns(result.schedule),
        "extra_detail": _df_to_records(breakdown), "extra_detail_columns": _df_columns(breakdown),
        "extra_detail_label": breakdown_label,
        "matched_detail": _df_to_records(result.extra_detail), "matched_detail_columns": _df_columns(result.extra_detail),
        "matched_detail_label": result.extra_detail_label,
    }


def _asset_register_result_to_dict(result) -> dict:
    """AssetRegisterResult (fixed_assets.asset_level_rollforward) has no
    `name` field, unlike FixedAssetResult/ReconResult (it's always exactly
    one register per job, so nothing to name it against), and four data
    tables instead of the generic detail/extra_detail/matched_detail three
    slots this shape carries. Mapped here as: detail = the rolled-forward
    per-asset schedule (the main content), extra_detail = new additions
    found in nominal activity not yet in the register, matched_detail =
    possible disposals. `summary`'s few totals (register NBV vs TB,
    variance) are already stated in `message`, so it isn't duplicated as
    its own table."""
    return {
        "name": "Fixed asset register (asset detail)", "status": result.status, "message": result.message,
        "detail": _df_to_records(result.asset_schedule), "detail_columns": _df_columns(result.asset_schedule),
        "extra_detail": _df_to_records(result.new_additions), "extra_detail_columns": _df_columns(result.new_additions),
        "extra_detail_label": "New additions found in nominal activity, not yet in the register",
        "matched_detail": _df_to_records(result.possible_disposals), "matched_detail_columns": _df_columns(result.possible_disposals),
        "matched_detail_label": "Possible disposals (credit movements on fixed asset cost codes)",
    }


def _matrix_result_to_dict(result) -> dict:
    """MatrixResult (nominal_matrix.build_all_matrices) has no `name`
    field, same reasoning as _control_account_result_to_dict - synthesised
    from account_code/account_name instead. `matrix` (the date/reference/
    description/contact x contra-account pivot) maps to `detail`;
    `extra_detail` (what's actually inside the OTHER column) carries
    straight across. No matched_detail slot - this result never had a
    third table."""
    return {
        "name": f"{result.account_code} – {result.account_name}", "status": result.status, "message": result.message,
        "detail": _df_to_records(result.matrix), "detail_columns": _df_columns(result.matrix),
        "extra_detail": _df_to_records(result.extra_detail), "extra_detail_columns": _df_columns(result.extra_detail),
        "extra_detail_label": result.extra_detail_label,
        "matched_detail": [], "matched_detail_columns": [], "matched_detail_label": "",
    }


@app.post("/jobs/{job_id}/vat-recon/run")
def run_vat_reconciliation(job_id: str, user: dict = Depends(auth.current_user_dep)):
    """Computes the VAT Reconciliation independently of the main Generate
    pipeline - this is its own section, testable and reviewable on its
    own, before a full working paper is even ready to build (see
    app/vat_reconciliation.py for the matching logic itself)."""
    job, _client = _authorize_job(user, job_id)
    data = _load_canonical_data(job)
    settings = vat_reconciliation.VatReconSettings(
        accounting_basis=job.get("vat_recon_basis", "accrual"),
        tolerance=job.get("vat_recon_tolerance", 0.0),
    )
    results = vat_reconciliation.reconcile(data, settings)
    job["vat_recon_results"] = [_recon_result_to_dict(r) for r in results]
    job["vat_recon_computed_at"] = datetime.now(timezone.utc).isoformat()
    storage.save_job(job)
    return RedirectResponse(f"/jobs/{job_id}#vat-recon", status_code=303)


@app.post("/jobs/{job_id}/paye-recon-settings")
def save_paye_recon_settings(
    job_id: str,
    paye_recon_tolerance: float = Form(0.0),
    paye_recon_date_window_days: int = Form(paye_reconciliation.DEFAULT_DATE_WINDOW_DAYS),
    user: dict = Depends(auth.current_user_dep),
):
    job, _client = _authorize_job(user, job_id)
    job["paye_recon_tolerance"] = max(0.0, paye_recon_tolerance)
    job["paye_recon_date_window_days"] = max(0, paye_recon_date_window_days)
    storage.save_job(job)
    return RedirectResponse(f"/jobs/{job_id}#paye-recon", status_code=303)


@app.post("/jobs/{job_id}/paye-recon/run")
def run_paye_reconciliation(job_id: str, user: dict = Depends(auth.current_user_dep)):
    """Computes the PAYE Reconciliation independently of the main Generate
    pipeline, same reasoning as VAT Reconciliation above - reuses the
    job's existing General Ledger upload (nominal_current) rather than
    needing one of its own (see app/paye_reconciliation.py)."""
    job, _client = _authorize_job(user, job_id)
    data = _load_canonical_data(job)
    settings = paye_reconciliation.PayeReconSettings(
        tolerance=job.get("paye_recon_tolerance", 0.0),
        date_window_days=job.get("paye_recon_date_window_days", paye_reconciliation.DEFAULT_DATE_WINDOW_DAYS),
    )
    results = paye_reconciliation.reconcile(data, settings)
    job["paye_recon_results"] = [_recon_result_to_dict(r) for r in results]
    job["paye_recon_computed_at"] = datetime.now(timezone.utc).isoformat()
    storage.save_job(job)
    return RedirectResponse(f"/jobs/{job_id}#paye-recon", status_code=303)


@app.post("/jobs/{job_id}/control-accounts/run")
def run_control_accounts(job_id: str, user: dict = Depends(auth.current_user_dep)):
    """Computes Control Account rollforwards independently of the main
    Generate pipeline, same "test this section on its own" treatment as
    VAT/PAYE Reconciliation above - reuses whatever Trial Balance/Nominal
    Activity/Aged Debtors/Aged Creditors uploads are already confirmed
    for this job rather than needing uploads of its own (see
    app/control_accounts.py)."""
    job, client = _authorize_job(user, job_id)
    data = _load_canonical_data(job)
    template = storage.get_template(client["practice_id"], client["template_id"]) if client.get("template_id") else None
    materiality, _ = _job_materiality(template)
    results = control_accounts.build_all_rollforwards(
        data.get("tb_current"), data.get("tb_comparative"), data.get("nominal_current"),
        data.get("aged_debtors"), data.get("aged_creditors"), materiality,
    )
    miscoding = control_accounts.suggest_control_account_miscoding(
        data.get("tb_current"), data.get("nominal_current"),
        [(r.account_code, r.account_name) for r in results],
        data.get("aged_debtors"), data.get("aged_creditors"), materiality,
    )
    job["control_accounts_results"] = [_control_account_result_to_dict(r) for r in results] + [_recon_result_to_dict(miscoding)]
    job["control_accounts_computed_at"] = datetime.now(timezone.utc).isoformat()
    storage.save_job(job)
    return RedirectResponse(f"/jobs/{job_id}#control-accounts", status_code=303)


@app.post("/jobs/{job_id}/debtors-creditors/run")
def run_debtors_creditors_recon(job_id: str, user: dict = Depends(auth.current_user_dep)):
    """Computes the aged debtors/creditors listing vs Trial Balance
    control-account check independently of the main Generate pipeline,
    same "test this section on its own" treatment as VAT/PAYE
    Reconciliation and Control Accounts above - reuses whatever Aged
    Debtors/Aged Creditors/Trial Balance uploads are already confirmed
    for this job (see recon.debtors_creditors_control_recon)."""
    job, client = _authorize_job(user, job_id)
    data = _load_canonical_data(job)
    template = storage.get_template(client["practice_id"], client["template_id"]) if client.get("template_id") else None
    materiality, _ = _job_materiality(template)
    results = [
        recon.debtors_creditors_control_recon(
            data.get("aged_debtors"), data.get("tb_current"),
            ["debtors control", "trade debtors", "accounts receivable", "sales ledger control"],
            "customer", "Debtors control account reconciliation", materiality,
        ),
        recon.debtors_creditors_control_recon(
            data.get("aged_creditors"), data.get("tb_current"),
            ["creditors control", "trade creditors", "accounts payable", "purchase ledger control"],
            "supplier", "Creditors control account reconciliation", materiality,
        ),
    ]
    job["debtors_creditors_results"] = [_recon_result_to_dict(r) for r in results]
    job["debtors_creditors_computed_at"] = datetime.now(timezone.utc).isoformat()
    storage.save_job(job)
    return RedirectResponse(f"/jobs/{job_id}#debtors-creditors", status_code=303)


@app.post("/jobs/{job_id}/fixed-asset-register/run")
def run_fixed_asset_register(job_id: str, user: dict = Depends(auth.current_user_dep)):
    """Computes the Fixed Asset Register checks independently of the main
    Generate pipeline, same "test this section on its own" treatment as
    VAT/PAYE Reconciliation, Control Accounts and Debtors & Creditors
    above (see app/fixed_assets.py). The category-level rollforward and
    the capex-miscoding suggestion need only the Trial Balance/Nominal
    Activity uploads already used elsewhere; the asset-level rollforward
    additionally needs a prior-year Fixed Asset Register upload - when
    that isn't present yet it comes back "n/a" rather than blocking the
    other two checks from running."""
    job, client = _authorize_job(user, job_id)
    data = _load_canonical_data(job)
    template = storage.get_template(client["practice_id"], client["template_id"]) if client.get("template_id") else None
    materiality, _ = _job_materiality(template)
    category_result = fixed_assets.category_level_rollforward(
        data.get("tb_current"), data.get("tb_comparative"), data.get("nominal_current"),
        period_days=_period_days(job), materiality=materiality, period_start=_period_start(job),
    )
    register_result = fixed_assets.asset_level_rollforward(
        data.get("fixed_asset_register"), data.get("nominal_current"), data.get("tb_current"),
        period_days=_period_days(job), materiality=materiality, period_start=_period_start(job),
    )
    capex_result = fixed_assets.suggest_capital_expenditure_reclassification(
        data.get("tb_current"), data.get("nominal_current"), data.get("fixed_asset_register"), threshold=materiality,
    )
    job["fixed_asset_register_results"] = [
        _recon_result_to_dict(category_result),
        _asset_register_result_to_dict(register_result),
        _recon_result_to_dict(capex_result),
    ]
    job["fixed_asset_register_computed_at"] = datetime.now(timezone.utc).isoformat()
    storage.save_job(job)
    return RedirectResponse(f"/jobs/{job_id}#fixed-asset-register", status_code=303)


@app.post("/jobs/{job_id}/bank-recon/run")
def run_bank_reconciliation(job_id: str, user: dict = Depends(auth.current_user_dep)):
    """Computes Bank Reconciliation independently of the main Generate
    pipeline, same "test this section on its own" treatment as every
    other standalone section above (see recon.bank_reconciliation) -
    reuses whatever Bank Closing Statement/Trial Balance uploads are
    already confirmed for this job rather than needing uploads of its
    own. Last of the four sections built for this phase (VAT/PAYE,
    Control Accounts/Debtors & Creditors, Fixed Asset Register, now
    Bank), so every check on the job page can be run and reviewed on
    its own before a full working paper is even ready to build."""
    job, client = _authorize_job(user, job_id)
    data = _load_canonical_data(job)
    template = storage.get_template(client["practice_id"], client["template_id"]) if client.get("template_id") else None
    materiality, _ = _job_materiality(template)
    result = recon.bank_reconciliation(data.get("bank_statement"), data.get("tb_current"), materiality=materiality)
    job["bank_recon_results"] = [_recon_result_to_dict(result)]
    job["bank_recon_computed_at"] = datetime.now(timezone.utc).isoformat()
    storage.save_job(job)
    return RedirectResponse(f"/jobs/{job_id}#bank-recon", status_code=303)


@app.post("/jobs/{job_id}/nominal-matrix/run")
def run_nominal_matrix(job_id: str, user: dict = Depends(auth.current_user_dep)):
    """Computes the Nominal Analysis Matrix independently of the main
    Generate pipeline, same "test this section on its own" treatment as
    every other standalone section above (see app/nominal_matrix.py).
    Needs a Xero-native Nominal Activity upload specifically - the
    contra_code/contra_name/contra_needs_review detail this schedule is
    built from only comes from Xero's own "Related account" field
    (parsed by xero_reports.py), never from a generic-mapped upload - so
    it comes back empty rather than erroring when that detail isn't
    available yet."""
    job, client = _authorize_job(user, job_id)
    data = _load_canonical_data(job)
    template = storage.get_template(client["practice_id"], client["template_id"]) if client.get("template_id") else None
    materiality, _ = _job_materiality(template)
    mx_results = nominal_matrix.build_all_matrices(data.get("tb_current"), data.get("nominal_current"), materiality=materiality)
    suggestion = nominal_matrix.suggest_unallocated_reallocations(
        data.get("nominal_current"), [r.account_code for r in mx_results] or None,
    )
    job["nominal_matrix_results"] = [_matrix_result_to_dict(r) for r in mx_results] + [_recon_result_to_dict(suggestion)]
    job["nominal_matrix_computed_at"] = datetime.now(timezone.utc).isoformat()
    storage.save_job(job)
    return RedirectResponse(f"/jobs/{job_id}#nominal-matrix", status_code=303)


@app.post("/jobs/{job_id}/accruals-prepayments/run")
def run_accruals_prepayments(job_id: str, user: dict = Depends(auth.current_user_dep)):
    """Computes the Accruals & Prepayments schedule independently of the
    main Generate pipeline, same "test this section on its own" treatment
    as every other standalone section above (see
    accruals_prepayments.build_schedule) - reuses whatever Trial Balance/
    Nominal Activity uploads are already confirmed for this job."""
    job, client = _authorize_job(user, job_id)
    data = _load_canonical_data(job)
    template = storage.get_template(client["practice_id"], client["template_id"]) if client.get("template_id") else None
    materiality, _ = _job_materiality(template)
    result = accruals_prepayments.build_schedule(
        data.get("tb_current"), data.get("tb_comparative"), data.get("nominal_current"), materiality,
    )
    job["accruals_prepayments_results"] = [_recon_result_to_dict(result)]
    job["accruals_prepayments_computed_at"] = datetime.now(timezone.utc).isoformat()
    storage.save_job(job)
    return RedirectResponse(f"/jobs/{job_id}#accruals-prepayments", status_code=303)


def _run_pl_variance(job: dict, client: dict, materiality: float, variance_pct_threshold: float):
    """Shared by the standalone run route and generate() - computes the
    P&L variance review, annotates it against the client's own
    year-on-year history (see pl_variance.annotate_with_history), and
    snapshots this year's own figures into that history for next year's
    run to compare against (pl_variance.snapshot_into_history). Mutates
    client in place; the caller still needs storage.save_client(client)
    (deliberately not done here, so a caller that only wants a preview -
    e.g. the client-facing report route - can skip persisting a snapshot
    for a run nobody asked to record)."""
    data = _load_canonical_data(job)
    result = pl_variance.pl_variance_analysis(
        data.get("pl_current"), data.get("pl_comparative"), data.get("nominal_current"), data.get("nominal_comparative"),
        materiality, variance_pct_threshold,
    )
    if result.detail is not None and not result.detail.empty:
        result.detail = pl_variance.annotate_with_history(result.detail, client.get("pl_history", {}))
    return result


@app.post("/jobs/{job_id}/pl-variance/run")
def run_pl_variance(job_id: str, user: dict = Depends(auth.current_user_dep)):
    """Computes the P&L Variance Review independently of the main Generate
    pipeline, same "test this section on its own" treatment as every
    other standalone section above (see app/pl_variance.py) - reuses
    whatever Profit & Loss (current/comparative, uploaded directly or
    derived from a Trial Balance)/Nominal Activity uploads are already
    confirmed for this job. Also records this year's own P&L figures into
    the client's persistent year-on-year history, so a LATER job for the
    same client can tell whether a flagged account's movement has
    happened before."""
    job, client = _authorize_job(user, job_id)
    template = storage.get_template(client["practice_id"], client["template_id"]) if client.get("template_id") else None
    materiality, variance_pct_threshold = _job_materiality(template)
    result = _run_pl_variance(job, client, materiality, variance_pct_threshold)
    if result.detail is not None and not result.detail.empty:
        pl_variance.snapshot_into_history(client, job.get("current_period_end"), result.detail)
        storage.save_client(client)
    job["pl_variance_results"] = [_recon_result_to_dict(result)]
    job["pl_variance_computed_at"] = datetime.now(timezone.utc).isoformat()
    storage.save_job(job)
    return RedirectResponse(f"/jobs/{job_id}#pl-variance", status_code=303)


@app.get("/jobs/{job_id}/pl-variance/client-report")
def download_pl_variance_client_report(job_id: str, user: dict = Depends(auth.current_user_dep)):
    """A separate, deliberately simpler export of the same P&L variance
    review meant to go straight to the client for their own comment/
    confirmation - plain account names and a one-line plain-English
    comment per line, no internal workpaper language (no "flag"/"ok"
    status codes, no materiality thresholds shown), and none of the
    contact/nominal-code investigation detail the internal review needs
    (see app/pl_variance.py and the P&L Variance Review card on the job
    page for that). Computed fresh on every download rather than reusing
    a stored run, so it always reflects whatever's currently uploaded;
    doesn't touch the client's history snapshot (see _run_pl_variance) -
    only an explicit "Run" on the review itself records one, so merely
    downloading a client copy never silently affects next year's
    comparison."""
    job, client = _authorize_job(user, job_id)
    template = storage.get_template(client["practice_id"], client["template_id"]) if client.get("template_id") else None
    materiality, variance_pct_threshold = _job_materiality(template)
    result = _run_pl_variance(job, client, materiality, variance_pct_threshold)
    workbook_bytes = pl_variance.build_client_report(client["name"], job["current_label"], result.detail)
    filename = f"{client['name']} - P&L Variance Summary - {job['current_label']}.xlsx"
    return Response(
        content=workbook_bytes,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.post("/clients/{client_id}/related-party-names")
def save_related_party_names(client_id: str, names: str = Form(""), user: dict = Depends(auth.current_user_dep)):
    """One name per line - free text the preparer already knows (a parent
    company, a fellow subsidiary, a director's other company), not
    something derivable from the TB/aged report alone. Matched
    case-insensitively, exact (after trimming), against aged report
    customer/supplier names and TB account names to build the Interco
    Debtor/Creditor schedules - see interco.find_interco_rows."""
    client = _authorize_client(user, client_id)
    parsed = [line.strip() for line in names.splitlines() if line.strip()]
    client["related_party_names"] = parsed
    storage.save_client(client)
    return RedirectResponse(f"/clients/{client_id}", status_code=303)


@app.post("/clients/{client_id}/notes/{report_type}")
def save_report_note(client_id: str, report_type: str, note: str = Form(""), next: str = Form(""),
                      user: dict = Depends(auth.current_user_dep)):
    client = _authorize_client(user, client_id)
    if report_type not in REPORT_TYPES:
        raise HTTPException(status_code=400)
    notes = dict(client.get("report_notes") or {})
    if note.strip():
        notes[report_type] = note.strip()
    else:
        notes.pop(report_type, None)
    client["report_notes"] = notes
    storage.save_client(client)
    destination = next if next.startswith("/") and not next.startswith("//") else f"/clients/{client_id}"
    return RedirectResponse(destination, status_code=303)


# ---------- Xero connection + pull ----------

_XERO_MESSAGES = {
    "connected": ("ok", "Xero connected."),
    "choose": ("ok", "Xero connected - choose which organisation belongs to this client."),
    "not_configured": ("error", "Xero isn't set up on this server yet (XERO_CLIENT_ID / XERO_CLIENT_SECRET)."),
    "denied": ("error", "Xero access wasn't granted, so nothing was connected."),
    "failed": ("error", "Connecting to Xero failed - try again."),
    "disconnected": ("ok", "Xero disconnected for this client."),
    "tenant_set": ("ok", "Organisation linked."),
}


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


def _xero_view(client_id: str, message_code: str | None) -> dict:
    conn = storage.get_xero_connection(client_id)
    level, text = _XERO_MESSAGES.get(message_code or "", (None, None))
    return {
        "configured": xero_api.configured(), "connection": conn, "message_level": level, "message": text,
        "journals_granted": bool(conn) and xero_api.JOURNALS_SCOPE in (conn.get("scopes") or "").split(),
    }


def _xero_job_view(client_id: str, job: dict) -> dict:
    conn = storage.get_xero_connection(client_id)
    return {
        "configured": xero_api.configured(), "connection": conn,
        "ready": bool(conn and conn.get("tenant_id")), "pull": job.get("xero_pull"), "message": job.get("xero_message"),
    }


def _xero_client(client_id: str) -> tuple[xero_api.XeroClient, dict]:
    conn = storage.get_xero_connection(client_id)
    if not conn or not conn.get("tenant_id"):
        raise xero_api.XeroError("This client isn't connected to a Xero organisation yet.")
    return xero_api.XeroClient(conn, lambda c: storage.save_xero_connection(client_id, c)), conn


@app.get("/clients/{client_id}/xero/connect")
def xero_connect(request: Request, client_id: str, user: dict = Depends(auth.current_user_dep)):
    _authorize_client(user, client_id)
    auth.require_role(user, "partner", "manager")
    if not xero_api.configured():
        return RedirectResponse(f"/clients/{client_id}?xero=not_configured", status_code=303)
    state = _xero_state_serializer().dumps({"client_id": client_id, "user_id": user["id"]})
    return RedirectResponse(xero_api.authorize_url(_xero_redirect_uri(request), state), status_code=303)


@app.get("/xero/callback")
def xero_callback(request: Request, code: str = "", state: str = "", error: str = "", user: dict = Depends(auth.current_user_dep)):
    from itsdangerous import BadSignature
    try:
        payload = _xero_state_serializer().loads(state, max_age=600)
    except BadSignature:
        raise HTTPException(status_code=400, detail="Invalid or expired Xero connection request - start again from the client page.")
    if payload["user_id"] != user["id"]:
        raise HTTPException(status_code=400, detail="This Xero connection request was started by a different user.")
    client_id = payload["client_id"]
    _authorize_client(user, client_id)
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


@app.post("/clients/{client_id}/xero/tenant")
def xero_choose_tenant(client_id: str, tenant_id: str = Form(...), user: dict = Depends(auth.current_user_dep)):
    _authorize_client(user, client_id)
    auth.require_role(user, "partner", "manager")
    conn = storage.get_xero_connection(client_id)
    chosen = next((t for t in (conn or {}).get("tenants", []) if t["tenant_id"] == tenant_id), None)
    if not chosen:
        raise HTTPException(status_code=400, detail="Unknown organisation.")
    conn.update(tenant_id=chosen["tenant_id"], tenant_name=chosen["tenant_name"], connection_id=chosen["connection_id"])
    storage.save_xero_connection(client_id, conn)
    return RedirectResponse(f"/clients/{client_id}?xero=tenant_set", status_code=303)


@app.post("/clients/{client_id}/xero/disconnect")
def xero_disconnect(client_id: str, user: dict = Depends(auth.current_user_dep)):
    _authorize_client(user, client_id)
    auth.require_role(user, "partner", "manager")
    conn = storage.get_xero_connection(client_id)
    if conn and conn.get("connection_id"):
        try:
            client, _ = _xero_client(client_id)
            xero_api.disconnect(conn["connection_id"], client._access_token())
        except xero_api.XeroError:
            pass  # revocation is best effort; the stored credentials are removed regardless
    storage.delete_xero_connection(client_id)
    return RedirectResponse(f"/clients/{client_id}?xero=disconnected", status_code=303)


@app.post("/jobs/{job_id}/xero/pull")
def xero_pull_job(job_id: str, user: dict = Depends(auth.current_user_dep)):
    """Pulls the Trial Balance (current + comparative) and account types
    from Xero into this job. The ledger (Journals) is pulled separately,
    in resumable batches - see xero_pull_journals."""
    job, client = _authorize_job(user, job_id)
    try:
        xc, conn = _xero_client(client["id"])
        xero_pull.pull_core(job, xc, conn["tenant_name"])
        job["xero_message"] = None
    except xero_api.XeroError as exc:
        job = storage.get_job(job_id)
        job["xero_message"] = str(exc)
    storage.save_job(job)
    return RedirectResponse(f"/jobs/{job_id}#xero", status_code=303)


@app.get("/jobs/{job_id}/xero/raw/{name}")
def xero_raw_report(job_id: str, name: str, user: dict = Depends(auth.current_user_dep)):
    """The unmodified JSON Xero returned for one pulled report, kept with the
    pull so a number that looks wrong can be traced to what Xero actually
    sent (and the converters checked against a real organisation)."""
    job, _client = _authorize_job(user, job_id)
    auth.require_role(user, "partner", "manager")
    file_id = ((job.get("xero_pull") or {}).get("raw") or {}).get(name)
    content = storage.load_file(file_id) if file_id else None
    if content is None:
        raise HTTPException(status_code=404)
    return Response(content=content, media_type="application/json",
                    headers={"Content-Disposition": f'attachment; filename="xero_{name}.json"'})


@app.post("/jobs/{job_id}/xero/pull-journals")
def xero_pull_journals(job_id: str, user: dict = Depends(auth.current_user_dep)):
    job, client = _authorize_job(user, job_id)
    try:
        xc, _conn = _xero_client(client["id"])
        state = xero_pull.pull_journals_batch(job, xc)
    except xero_api.XeroError as exc:
        return JSONResponse({"status": "error", "message": str(exc)})
    return JSONResponse({k: v for k, v in state.items() if k != "batch_file_ids"})


def _add_ai_reconciliation_notes(results: list, client: dict, job: dict) -> None:
    """Mutates each flagged (review/error) result in place, adding a short
    AI-assisted note - see app/reconciliation_agent.py for what it's given
    and the guardrails around it. Called only when the practice has opted
    in for this template (see generate()); any failure here degrades to no
    note per-check, never breaks generation."""
    notes = client.get("report_notes") or {}
    notes_context = "\n".join(f"- {REPORT_LABELS.get(rt, rt)}: {note}" for rt, note in notes.items())
    period_label = job.get("current_label", "")
    for result in results:
        if result.status not in ("review", "error"):
            continue
        try:
            result.ai_note = reconciliation_agent.explain_flagged_result(
                result.name, result.status, result.message,
                result.detail, result.extra_detail, result.extra_detail_label,
                notes_context, job.get("client_name", ""), period_label,
            )
        except Exception:
            result.ai_note = ""


def _summarize_progress(progress: list[dict] | None) -> dict | None:
    """Turns the flat list of persisted generate events (see
    _generate_workbook_steps) into a per-step timing breakdown - a
    step's duration is just the gap between its own "running" and
    "done"/"skipped" timestamps, already there for the reading once
    events are persisted with a timestamp on each one. "retrying"
    events (from _run_step_with_retry, steps 1 and 10 only) don't move
    that gap - they're counted per step instead, so a step that needed
    a couple of attempts still shows its real end-to-end duration plus
    how many times it had to retry."""
    if not progress:
        return None

    by_step: dict[int, dict] = {}
    for evt in progress:
        step = evt.get("step")
        if not isinstance(step, int):
            continue
        entry = by_step.setdefault(step, {"step": step, "label": evt.get("label", ""), "retries": 0})
        if evt["status"] == "retrying":
            entry["retries"] += 1
            entry["last_retry_error"] = evt.get("error")
            continue
        entry[evt["status"]] = evt["at"]
        if "detail" in evt:
            entry["detail"] = evt["detail"]

    rows = []
    for step in sorted(by_step):
        entry = by_step[step]
        running_at, done_at, skipped_at = entry.get("running"), entry.get("done"), entry.get("skipped")
        seconds = None
        if running_at and done_at:
            seconds = (datetime.fromisoformat(done_at) - datetime.fromisoformat(running_at)).total_seconds()
        status = "done" if done_at else ("skipped" if skipped_at else "running")
        rows.append({
            "step": step, "label": entry["label"], "status": status, "seconds": seconds,
            "detail": entry.get("detail"), "retries": entry["retries"],
            "last_retry_error": entry.get("last_retry_error"),
        })

    error_evt = next((e for e in progress if e.get("step") == "error"), None)
    complete_evt = next((e for e in progress if e.get("step") == "complete"), None)
    total_seconds = None
    if complete_evt:
        total_seconds = (datetime.fromisoformat(complete_evt["at"]) - datetime.fromisoformat(progress[0]["at"])).total_seconds()

    return {
        "rows": rows, "total_seconds": total_seconds,
        "finished": complete_evt is not None, "error_message": error_evt["message"] if error_evt else None,
    }


def _first_unconfirmed_upload(job: dict) -> str | None:
    for upload_id, upload in job["uploads"].items():
        if not upload["confirmed"] and not upload.get("parse_error"):
            return upload_id
    return None


async def _ingest_one_upload(job_id: str, job: dict, filename: str, content: bytes,
                              sheet_name: str | None = None, display_name: str | None = None,
                              type_hint: str | None = None) -> None:
    """Classifies and stores a single uploaded file (or, for a multi-sheet
    workbook, a single sheet of it - see upload_files() below, which is
    what passes sheet_name/display_name). A genuine Xero-native match (the
    file's actual layout parses cleanly, not just similar-looking column
    names) auto-confirms immediately, same as before this feature existed
    - that's a structural validation, not a guess, so it wins even over a
    type_hint (uploading into the wrong section shouldn't force a
    misdetection). Anything else (including PDFs, which flow through the
    same DataSource - see parsers.py) gets queued for a quick human confirm
    rather than trusted blind: report type comes from type_hint when the
    file was dropped into a specific document-type section (see
    job_detail.html) rather than guessed, but platform/period are always
    guessed since the section doesn't tell us those."""
    source = parsers.FileDataSource(content, filename=filename, sheet_name=sheet_name)
    display_name = display_name or filename

    xero_report_type = document_detection.try_xero_native(source)
    if xero_report_type:
        period = document_detection.guess_period(source, xero_report_type, job, xero_report_type)
        expected_end = _expected_period_end(job, period)
        period_info = xero_reports.extract_period_info(source)
        period_check = xero_reports.check_period(period_info, expected_end)
        columns = source.raw_columns()
        upload_id = storage.add_upload(job, xero_report_type, period, "xero", filename, content, columns)
        job["uploads"][upload_id]["mapping"] = {}
        job["uploads"][upload_id]["confirmed"] = True
        job["uploads"][upload_id]["xero_native"] = True
        job["uploads"][upload_id]["period_check"] = period_check
        job["uploads"][upload_id]["sheet_name"] = sheet_name
        job["uploads"][upload_id]["display_name"] = display_name
        # The VAT filing-period checklist (see vat_periods.py and the VAT
        # Return section of job_detail.html) needs each upload's own
        # detected period-end date to work out which expected quarter/
        # month it covers - stored as an ISO string since job/upload dicts
        # are serialised straight to JSONB (see storage._put_entity).
        detected_end = period_info.get("end")
        job["uploads"][upload_id]["detected_period_end"] = detected_end.isoformat() if detected_end else None
        storage.save_job(job)
        return

    try:
        xero_reports.parse_vat_box_transactions(source)
    except Exception:
        pass
    else:
        # Xero's "Transactions by VAT Box" export - the box 1/box 4
        # transaction-level detail behind the VAT Return, which is exactly
        # the vat_filed_sales/vat_filed_purchases data the VAT
        # Reconciliation workspace needs. A structural match here is as
        # certain as any other Xero-native report, so it auto-confirms the
        # same way - see xero_reports.parse_vat_box_transactions and
        # _load_canonical_data's own handling of "vat_box_transactions"
        # for how one upload ends up feeding BOTH filed-sales and
        # filed-purchases pools at once.
        columns = source.raw_columns()
        upload_id = storage.add_upload(job, "vat_box_transactions", "current", "xero", filename, content, columns)
        job["uploads"][upload_id]["mapping"] = {}
        job["uploads"][upload_id]["confirmed"] = True
        job["uploads"][upload_id]["xero_native"] = True
        job["uploads"][upload_id]["sheet_name"] = sheet_name
        job["uploads"][upload_id]["display_name"] = display_name
        storage.save_job(job)
        return

    brightpay_report_type = brightpay_reports.try_brightpay_native(source)
    if brightpay_report_type:
        # Same reasoning as the Xero-native branch above: a genuine
        # structural match on BrightPay's fixed export shape is certain
        # enough to skip the confirm-mapping step entirely. BrightPay
        # reports don't have a single current/comparative period the way
        # a Xero TB does (one file spans many tax months), so "period" is
        # just a placeholder here - _load_canonical_data concatenates
        # every confirmed upload of these types together regardless of it.
        columns = source.raw_columns()
        upload_id = storage.add_upload(job, brightpay_report_type, "current", "brightpay", filename, content, columns)
        job["uploads"][upload_id]["mapping"] = {}
        job["uploads"][upload_id]["confirmed"] = True
        job["uploads"][upload_id]["sheet_name"] = sheet_name
        job["uploads"][upload_id]["display_name"] = display_name
        storage.save_job(job)
        return

    try:
        columns = source.raw_columns()
    except ValueError as exc:
        # A PDF that genuinely has no extractable table (a scanned image,
        # or a layout pdf_extraction's strategies both fail on) used to
        # propagate straight out of this route as an unhandled 500,
        # killing the *entire* batch upload - including any other files
        # in the same drop that parsed just fine. Recorded as its own
        # upload instead, clearly marked as failed, so one bad file in a
        # batch doesn't take the rest down with it.
        upload_id = storage.add_upload(job, "", "current", "other", filename, content, [])
        job["uploads"][upload_id]["confirmed"] = False
        job["uploads"][upload_id]["parse_error"] = str(exc)
        job["uploads"][upload_id]["sheet_name"] = sheet_name
        job["uploads"][upload_id]["display_name"] = display_name
        storage.save_job(job)
        return

    if type_hint:
        report_type, confidence = type_hint, 1.0
    else:
        report_type, confidence = document_detection.classify_report_type(columns)
        if report_type in ("profit_and_loss", "balance_sheet"):
            profile_probe = mapping.suggest_mapping(report_type, columns)
            category_col = next((c for c, f in profile_probe.items() if f == "category"), None)
            report_type = document_detection.disambiguate_pl_vs_bs(source.raw_dataframe(), category_col)
        elif report_type in ("aged_debtors", "aged_creditors") and Path(filename).suffix.lower() == ".pdf":
            # An Aged Payables Detail export and an Aged Receivables Detail
            # export are structurally identical once table-extracted (same
            # grouped-by-contact shape, same Current/1 Month/.../Total
            # bucket columns, no "payable"/"receivable" wording anywhere in
            # the columns themselves) - classify_report_type's alias
            # scoring has nothing to prefer one over the other with and can
            # pick the wrong one. The file's own title line (dropped from
            # the extracted table as pre-header noise - see
            # pdf_extraction._pick_header_row) is the one signal that
            # actually distinguishes them, so it's sniffed independently
            # here and overrides the guess when it clearly says otherwise.
            # Same override this codebase already applies for a genuine
            # Xero-native aged report - see xero_reports.parse_aged_report -
            # just reached through the generic (non-Xero-native, e.g. PDF)
            # upload path instead, which has no title-check of its own.
            title_text = pdf_extraction.extract_leading_text(content)
            detected_party = xero_reports.classify_aged_report_party(title_text)
            if detected_party == "customer":
                report_type = "aged_debtors"
            elif detected_party == "supplier":
                report_type = "aged_creditors"
    platform = document_detection.classify_platform(columns, is_xero_native=False)
    period = document_detection.guess_period(source, report_type or "trial_balance", job, None)

    upload_id = storage.add_upload(job, report_type or "", period, platform, filename, content, columns)

    suggestion = {}
    validation_note = ""
    if report_type:
        profile = mapping.load_profile(job["client_id"], report_type, platform)
        suggestion = {col: profile.get(col) for col in columns} if profile else mapping.suggest_mapping(report_type, columns)
        required = REQUIRED_FIELDS.get(report_type, [])
        matched_required = {v for v in suggestion.values() if v} & set(required)
        if required and not matched_required:
            validation_note = (
                f"None of this file's columns look like a {REPORT_LABELS[report_type]} - "
                f"double check the report type below before mapping columns."
            )
    else:
        validation_note = (
            "Couldn't confidently guess what kind of report this is - pick the report type below, "
            "then map its columns."
        )

    job["uploads"][upload_id]["mapping"] = suggestion
    job["uploads"][upload_id]["validation_note"] = validation_note
    job["uploads"][upload_id]["detection_confidence"] = confidence
    job["uploads"][upload_id]["sheet_name"] = sheet_name
    job["uploads"][upload_id]["display_name"] = display_name
    storage.save_job(job)


@app.post("/jobs/{job_id}/uploads")
async def upload_files(job_id: str, files: list[UploadFile] = File(...),
                        section_report_type: str = Form(""),
                        user: dict = Depends(auth.current_user_dep)):
    job, _client = _authorize_job(user, job_id)
    type_hint = section_report_type if section_report_type in UPLOADABLE_TYPES else None

    for file in files:
        content = await file.read()
        if not content:
            continue

        sheet_names = [None]
        if Path(file.filename).suffix.lower() in (".xlsx", ".xls"):
            try:
                found = parsers.excel_sheet_names(content)
            except Exception:
                found = []
            if len(found) > 1:
                # a workbook with several tabs (e.g. a VAT return export
                # with separate Summary and Detail sheets) would otherwise
                # be silently reduced to whichever sheet pandas reads by
                # default - every sheet becomes its own classified
                # sub-upload instead, through the exact same path as any
                # other file in this batch.
                sheet_names = found

        for sheet in sheet_names:
            job = storage.get_job(job_id)  # re-fetch: each ingest may have just saved the job
            display_name = f"{file.filename} ({sheet})" if sheet else file.filename
            await _ingest_one_upload(job_id, job, file.filename, content, sheet_name=sheet,
                                      display_name=display_name, type_hint=type_hint)

    job = storage.get_job(job_id)
    next_upload_id = _first_unconfirmed_upload(job)
    if next_upload_id:
        return RedirectResponse(f"/jobs/{job_id}/uploads/{next_upload_id}/mapping", status_code=303)
    return RedirectResponse(f"/jobs/{job_id}", status_code=303)


def _expected_period_end(job: dict, period: str):
    from datetime import date
    key = "current_period_end" if period == "current" else "comparative_period_end"
    value = job.get(key)
    return date.fromisoformat(value) if value else None


@app.get("/jobs/{job_id}/uploads/{upload_id}/mapping")
def mapping_form(request: Request, job_id: str, upload_id: str, user: dict = Depends(auth.current_user_dep)):
    job, _client = _authorize_job(user, job_id)
    upload = job["uploads"][upload_id]
    canonical_fields = REPORT_SCHEMAS.get(upload["report_type"], {})
    return templates.TemplateResponse("mapping.html", {
        "request": request, "current_user": user, "job": job, "upload": upload,
        "canonical_fields": canonical_fields,
        "report_label": REPORT_LABELS.get(upload["report_type"], "(report type not yet set)"),
        "report_types": REPORT_TYPES, "report_labels": REPORT_LABELS, "platforms": PLATFORMS, "periods": PERIODS,
    })


@app.post("/jobs/{job_id}/uploads/{upload_id}/mapping")
async def save_mapping(request: Request, job_id: str, upload_id: str, user: dict = Depends(auth.current_user_dep)):
    job, _client = _authorize_job(user, job_id)
    form = await request.form()
    upload = job["uploads"][upload_id]

    upload["report_type"] = form.get("report_type") or upload["report_type"]
    upload["platform"] = form.get("platform") or upload["platform"]
    upload["period"] = form.get("period") or upload["period"]

    if form.get("action") == "retype":
        # the report type (or platform) changed - re-suggest the column
        # mapping against the new schema rather than confirming stale
        # selections that were guessed for a different report type.
        profile = mapping.load_profile(job["client_id"], upload["report_type"], upload["platform"])
        upload["mapping"] = (
            {col: profile.get(col) for col in upload["columns"]} if profile
            else mapping.suggest_mapping(upload["report_type"], upload["columns"])
        )
        upload["validation_note"] = ""
        storage.save_job(job)
        return RedirectResponse(f"/jobs/{job_id}/uploads/{upload_id}/mapping", status_code=303)

    if not upload["report_type"]:
        upload["validation_note"] = "Pick a report type before confirming - without one, this file's data can't be mapped to anything."
        storage.save_job(job)
        return RedirectResponse(f"/jobs/{job_id}/uploads/{upload_id}/mapping", status_code=303)

    new_mapping = {}
    for col in upload["columns"]:
        key = f"col__{col}"
        val = form.get(key)
        new_mapping[col] = val if val else None

    upload["mapping"] = new_mapping
    upload["confirmed"] = True
    storage.save_job(job)

    if form.get("save_profile"):
        mapping.save_profile(job["client_id"], upload["report_type"], upload["platform"], new_mapping)

    next_upload_id = _first_unconfirmed_upload(job)
    if next_upload_id and next_upload_id != upload_id:
        return RedirectResponse(f"/jobs/{job_id}/uploads/{next_upload_id}/mapping", status_code=303)

    return RedirectResponse(f"/jobs/{job_id}", status_code=303)


def _load_canonical_data(job: dict) -> dict:
    # A report type in document_detection.XERO_NATIVE_REPORT_TYPES (e.g.
    # vat_return) can also arrive through the generic path - most commonly
    # a multi-sheet workbook dropped into that type's upload section, where
    # the type_hint forces EVERY sheet to carry the same report_type even
    # though only one sheet is a genuine match (see the doc-comment on the
    # generic DATA_KEY branch below). Precomputed here so that branch can
    # refuse to let one of those other, structurally-unrelated sheets
    # silently overwrite the correct data a genuine native match already
    # produced - found live: a real client's VAT Return export workbook
    # had two extra detail sheets that both got auto-confirmed as
    # vat_return with an empty column mapping (nothing in their shape
    # looks like a header row), and whichever of the three sheets got
    # processed last silently became the only "vat_return" data the VAT
    # cross-check ever saw - usually one of the two blank ones, not the
    # real box summary.
    natively_matched_report_types = {
        upload["report_type"] for upload in job["uploads"].values()
        if upload["confirmed"] and upload.get("xero_native")
    }

    # Anything pulled straight from Xero is the base layer; a confirmed file
    # upload of the same report below then replaces it, so a preparer can
    # always correct a pulled report by uploading an export instead.
    data = dict(xero_pull.load_snapshot(job))
    for upload in job["uploads"].values():
        if not upload["confirmed"]:
            continue
        content = storage.load_file(upload["file_id"])
        source = parsers.FileDataSource(content, filename=upload["filename"], sheet_name=upload.get("sheet_name"))
        report_type = upload["report_type"]

        if upload.get("xero_native"):
            if report_type == "trial_balance":
                # A Xero TB export already embeds both years in one file
                # (see parse_trial_balance), so this single upload's own
                # (this_current, this_comparative) pair is a complete
                # current+comparative dataset on its own - but a job can
                # also have TWO separate Xero-native TB uploads (this
                # year's export, plus last year's kept as its own file
                # rather than relying on this year's embedded column), and
                # the two must be told apart by the job's own period tag on
                # each upload, not just whichever gets processed last.
                # Blindly overwriting data["tb_current"] on every trial_
                # balance upload here - the bug this replaced - meant
                # uploading the comparative-year TB *after* the current-
                # year one silently made the whole workbook compute against
                # last year's figures as "current", found live against a
                # real client whose two years came as genuinely separate
                # exports.
                this_current, this_comparative = xero_reports.parse_trial_balance(source)
                if upload["period"] == "current":
                    data["tb_current"] = this_current
                    # Kept unconditionally (regardless of whether it also
                    # becomes data["tb_comparative"] below) so the Trial
                    # Balance Tie-Out's opening-balance cross-check can
                    # compare it against a *separately* uploaded comparative
                    # TB, when both exist - see tb_tieout.build_tieout.
                    data["tb_current_own_comparative"] = this_comparative
                    if "tb_comparative" not in data and not this_comparative.empty:
                        data["tb_comparative"] = this_comparative
                elif not this_current.empty:
                    # this file's own "current" column is what IT calls
                    # current (e.g. FY2024, as at its own upload date) -
                    # which is exactly the job's comparative period; its
                    # own embedded comparative (FY2023) isn't wanted here -
                    # the comparative year is already filed and finalised,
                    # so tb_tieout.build_tieout only ever ties out the
                    # current year, never re-verifies the comparative one.
                    data["tb_comparative"] = this_current
            elif report_type == "nominal_activity":
                key = "nominal_current" if upload["period"] == "current" else "nominal_comparative"
                data[key] = xero_reports.parse_account_transactions(source)
            elif report_type == "aged_debtors":
                data["aged_debtors"] = xero_reports.parse_aged_report(source, "customer")
            elif report_type == "aged_creditors":
                data["aged_creditors"] = xero_reports.parse_aged_report(source, "supplier")
            elif report_type == "vat_return":
                # A client typically files quarterly (or monthly), so a
                # full accounting year's worth of VAT needs several VAT
                # Return uploads combined into one annual figure to cross-
                # check against the TB - each upload's own box1..box9
                # collected here (keyed by which of the job's own two
                # years it falls into, via guess_period's date-range
                # check above) and summed box-by-box below, rather than
                # the single latest upload silently overwriting every
                # earlier one under the same key.
                key = "vat_return" if upload["period"] == "current" else "vat_return_comparative"
                data.setdefault(key, []).append(xero_reports.parse_vat_return_box_summary(source))
            elif report_type == "vat_box_transactions":
                # One upload feeds BOTH filed-detail pools at once - see
                # xero_reports.parse_vat_box_transactions - concatenated
                # the same way VAT_RECON_TYPES uploads are below, so a
                # client's VAT Return export and a separately-sourced
                # filed-detail file can coexist in the same job.
                by_box = xero_reports.parse_vat_box_transactions(source)
                source_file = upload.get("display_name") or upload["filename"]
                if 1 in by_box:
                    df = by_box[1].copy()
                    df["source_file"] = source_file
                    data.setdefault("vat_filed_sales", []).append(df)
                if 4 in by_box:
                    df = by_box[4].copy()
                    df["source_file"] = source_file
                    data.setdefault("vat_filed_purchases", []).append(df)
            continue

        if report_type in VAT_RECON_TYPES:
            # Every confirmed upload of these three types is concatenated,
            # not just the latest one under a single key - the VAT
            # Reconciliation workspace expects up to 10 filed-return files
            # (and a multi-sheet General Ledger) combined into one dataset,
            # each row tagged with the file it came from.
            df = parsers.apply_mapping(source, report_type, upload["mapping"] or {})
            df["source_file"] = upload.get("display_name") or upload["filename"]
            data.setdefault(report_type, []).append(df)
            continue

        if report_type in PAYE_RECON_TYPES:
            # Native BrightPay parse (see brightpay_reports.py), not
            # generic column-mapping - these were auto-confirmed on
            # upload the same way a Xero-native file is. Concatenated
            # across every confirmed upload of the type, same reasoning
            # as VAT_RECON_TYPES above: a client's tax year can span
            # more than one BrightPay export.
            if report_type == "paye_summary":
                df = brightpay_reports.parse_payroll_summary(source)
            elif report_type == "paye_p32":
                df = brightpay_reports.parse_p32(source)
            else:
                df = brightpay_reports.parse_pensions(source)
            data.setdefault(report_type, []).append(df)
            continue

        key = DATA_KEY.get((report_type, upload["period"]))
        if not key:
            continue
        if report_type in natively_matched_report_types:
            # see the doc-comment where natively_matched_report_types is
            # built - this upload shares a report_type with a genuine
            # native match elsewhere on the job, but isn't one itself
            # (e.g. a sibling sheet in the same workbook), so it must not
            # overwrite the good data the native match already produced.
            continue
        df = parsers.apply_mapping(source, report_type, upload["mapping"] or {})
        if report_type == "vat_return":
            # Same reasoning as the native vat_return branch above - a
            # non-Xero client's VAT return can also arrive generically
            # mapped (a flat box1..box9 row), and needs to combine with
            # any other period's VAT return the same way, not just
            # overwrite whatever was there under this key.
            data.setdefault(key, []).append(df)
        else:
            data[key] = df

    for rt in VAT_RECON_TYPES + PAYE_RECON_TYPES:
        frames = data.get(rt)
        data[rt] = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()

    for rt in ("vat_return", "vat_return_comparative"):
        frames = data.get(rt)
        if not frames:
            continue
        combined = pd.concat(frames, ignore_index=True)
        data[rt] = pd.DataFrame([combined.sum(numeric_only=True)])

    # Xero's TB already categorises every account (Sales/Direct Costs/Overhead
    # = P&L, Bank/Current Asset/Current Liability/Equity/etc. = B/S), so P&L
    # and B/S can be derived when they weren't uploaded separately.
    if data.get("tb_current") is not None and not data["tb_current"].empty:
        if data.get("pl_current") is None or data.get("bs_current") is None:
            pl, bs = derive_pl_bs_from_tb(data["tb_current"])
            data.setdefault("pl_current", pl)
            data.setdefault("bs_current", bs)

    return data


def _period_days(job: dict) -> int:
    start, end = job.get("current_period_start"), job.get("current_period_end")
    if start and end:
        return (date.fromisoformat(end) - date.fromisoformat(start)).days + 1
    return 365


def _period_start(job: dict) -> date | None:
    start = job.get("current_period_start")
    return date.fromisoformat(start) if start else None


def _job_materiality(template: dict | None) -> tuple[float, float]:
    """(materiality, variance_pct_threshold) from a template's own config
    (storage.DEFAULT_TEMPLATE_CONFIG's "materiality" block), falling back
    to each check module's own constant when there's no template or no
    override set. Shared by the full Generate pipeline and every
    standalone per-section "Run" route (VAT/PAYE/Control Accounts/
    Debtors & Creditors/...), so a template's chosen threshold reaches a
    section whether it's tested on its own or as part of a full run."""
    materiality_cfg = template["config"].get("materiality", {}) if template else {}
    materiality = float(materiality_cfg.get("default_amount", MATERIALITY_AMOUNT))
    variance_pct_threshold = float(materiality_cfg.get("variance_pct_threshold", VARIANCE_PCT_THRESHOLD))
    return materiality, variance_pct_threshold


def _build_ct_computation(job: dict, data: dict, materiality: float = corporation_tax.MATERIALITY_AMOUNT) -> corporation_tax.CTComputation | None:
    pl = data.get("pl_current")
    if pl is None or pl.empty:
        return None
    accounting_profit = float(pl["amount"].sum())

    booked_tax_charge = None
    tb = data.get("tb_current")
    if tb is not None and not tb.empty:
        mask = tb["account_name"].str.lower().str.contains("corporation tax", na=False)
        if mask.any():
            booked_tax_charge = abs(float(tb.loc[mask, "balance"].sum()))

    return corporation_tax.compute(
        accounting_profit=accounting_profit,
        disallowable_additions=float(job.get("ct_disallowable_additions", 0.0)),
        capital_allowances=float(job.get("ct_capital_allowances", 0.0)),
        associated_companies=int(job.get("ct_associated_companies", 0)),
        period_days=_period_days(job),
        booked_tax_charge=booked_tax_charge,
        materiality=materiality,
    )


# Step labels shown on the live progress page (job_generate.html) - kept
# here as the single source of truth; the JS on that page has its own
# copy for offline rendering (a step's label needs to exist in the DOM
# before its first SSE event arrives), so keep the two in sync if this
# list ever changes.
GENERATE_STEPS = [
    "Loading and re-parsing confirmed uploads",
    "Running reconciliation checks",
    "Running anomaly detection",
    "Running compliance checks",
    "Generating AI-assisted reconciliation notes",
    "Building control account rollforwards",
    "Building the nominal activity matrix",
    "Computing Corporation Tax",
    "Building fixed asset registers",
    "Building the Excel workbook",
]

# Only steps 1 and 10 touch Postgres (loading uploads/template, saving the
# workbook and job) - the other eight run on data already in memory, so a
# retry there would never change a deterministic failure's outcome and
# they're left unwrapped. 3 attempts = 1 try + 2 retries; backoff grows
# with the attempt number so a real outage doesn't get hammered.
STEP_RETRY_ATTEMPTS = 3
STEP_RETRY_BASE_DELAY = 0.4


def _run_step_with_retry(event_fn, n: int, work):
    """Runs one step's work, retrying it with a short backoff before
    giving up. Yields "running" once, then a "retrying" event (attempt
    number + the error) for each failed attempt, then "done" and returns
    work()'s result - or re-raises the last error once every attempt is
    exhausted, exactly as an unwrapped step would (so a real, persistent
    failure still surfaces the same way it always has)."""
    yield event_fn(n, "running")
    attempt = 1
    while True:
        try:
            result = work()
        except Exception as exc:
            if attempt >= STEP_RETRY_ATTEMPTS:
                raise
            yield event_fn(n, "retrying", attempt=attempt, max_attempts=STEP_RETRY_ATTEMPTS, error=str(exc))
            time.sleep(STEP_RETRY_BASE_DELAY * attempt)
            attempt += 1
            continue
        break
    yield event_fn(n, "done")
    return result


def _generate_workbook_steps(job_id: str, job: dict, client: dict):
    """Does the real work of generating a working paper, one step at a
    time, yielding a small progress event before/after each of the ten
    steps in GENERATE_STEPS. This is the one place the generation logic
    lives - the classic POST route below just exhausts this generator
    without looking at the intermediate events (so its behaviour/response
    is unchanged from before this existed), and the SSE route streams
    those same events to the browser as they're produced. A step's real
    work happens between its "running" and "done" yields.

    Every event is also persisted onto job["progress"] (timestamped) as
    it fires, so the last run's step-by-step timing survives past the
    live stream - visible on the job page whether or not anyone watched
    it happen, and still there if the browser was closed mid-run.

    Steps 1 and 10 (the only two that touch Postgres) run through
    _run_step_with_retry, so a transient DB blip self-heals with a
    couple of quick retries instead of failing the whole run - see that
    function for the "retrying" events this can add between a step's
    "running" and "done"."""
    total = len(GENERATE_STEPS)
    job["progress"] = []
    storage.save_job(job)

    def record(evt: dict) -> dict:
        evt = {**evt, "at": datetime.now(timezone.utc).isoformat()}
        job["progress"].append(evt)
        storage.save_job(job)
        return evt

    def event(n: int, status: str, **extra) -> dict:
        return record({"step": n, "total": total, "label": GENERATE_STEPS[n - 1], "status": status, **extra})

    template = storage.get_template(client["practice_id"], client["template_id"]) if client.get("template_id") else None
    materiality, variance_pct_threshold = _job_materiality(template)

    def _step1():
        step_data = _load_canonical_data(job)
        step_pl_current = step_data.get("pl_current")
        step_profit = float(step_pl_current["amount"].sum()) if step_pl_current is not None and not step_pl_current.empty else None
        return step_data, step_pl_current, step_profit

    data, pl_current, current_year_profit = yield from _run_step_with_retry(event, 1, _step1)
    data["related_party_names"] = client.get("related_party_names") or []

    yield event(2, "running")
    results = recon.run_all_recons(data, materiality, variance_pct_threshold)
    results = results + [tb_tieout.build_tieout(
        data.get("tb_current"), data.get("tb_comparative"), data.get("nominal_current"),
        data.get("tb_current_own_comparative"),
    )]
    vat_settings = vat_reconciliation.VatReconSettings(
        accounting_basis=job.get("vat_recon_basis", "accrual"),
        tolerance=job.get("vat_recon_tolerance", 0.0),
    )
    results = results + vat_reconciliation.reconcile(data, vat_settings)
    paye_settings = paye_reconciliation.PayeReconSettings(
        tolerance=job.get("paye_recon_tolerance", 0.0),
        date_window_days=job.get("paye_recon_date_window_days", paye_reconciliation.DEFAULT_DATE_WINDOW_DAYS),
    )
    results = results + paye_reconciliation.reconcile(data, paye_settings)
    yield event(2, "done")

    yield event(3, "running")
    results = results + anomaly_detection.run_all_anomaly_checks(data.get("nominal_current"))
    yield event(3, "done")

    yield event(4, "running")
    results = results + compliance_checks.run_all_compliance_checks(
        data.get("tb_current"), data.get("tb_comparative"), data.get("nominal_current"), current_year_profit,
    )
    period_end_str = job.get("current_period_end")
    results = results + [statutory_deadlines.build_result(date.fromisoformat(period_end_str) if period_end_str else None)]
    bs_statement_result = financial_statements.build_bs_statement(data.get("bs_current"), current_year_profit or 0.0, materiality)
    results = results + [going_concern.assess(bs_statement_result.statement, materiality)]
    results = results + [related_party_transactions.find_related_party_transactions(
        data.get("tb_current"), data.get("nominal_current"), materiality,
    )]
    pl_variance_result = pl_variance.pl_variance_analysis(
        data.get("pl_current"), data.get("pl_comparative"), data.get("nominal_current"), data.get("nominal_comparative"),
        materiality, variance_pct_threshold,
    )
    if pl_variance_result.detail is not None and not pl_variance_result.detail.empty:
        pl_variance_result.detail = pl_variance.annotate_with_history(pl_variance_result.detail, client.get("pl_history", {}))
        pl_variance.snapshot_into_history(client, job.get("current_period_end"), pl_variance_result.detail)
        storage.save_client(client)
    results = results + [pl_variance_result]
    yield event(4, "done")

    if template and template["config"].get("ai_reconciliation_notes", {}).get("enabled"):
        yield event(5, "running")
        _add_ai_reconciliation_notes(results, client, job)
        yield event(5, "done")
    else:
        yield event(5, "skipped", detail="not enabled for this template")

    yield event(6, "running")
    ca_results = control_accounts.build_all_rollforwards(
        data.get("tb_current"), data.get("tb_comparative"), data.get("nominal_current"),
        data.get("aged_debtors"), data.get("aged_creditors"), materiality,
    )
    results = results + [control_accounts.suggest_control_account_miscoding(
        data.get("tb_current"), data.get("nominal_current"),
        [(r.account_code, r.account_name) for r in ca_results],
        data.get("aged_debtors"), data.get("aged_creditors"), materiality,
    )]
    yield event(6, "done")

    yield event(7, "running")
    mx_results = nominal_matrix.build_all_matrices(data.get("tb_current"), data.get("nominal_current"), materiality=materiality)
    results = results + [nominal_matrix.suggest_unallocated_reallocations(
        data.get("nominal_current"), [r.account_code for r in mx_results] or None,
    )]
    yield event(7, "done")

    yield event(8, "running")
    ct_computation = _build_ct_computation(job, data, materiality)
    yield event(8, "done")

    yield event(9, "running")
    fixed_asset_result = fixed_assets.category_level_rollforward(
        data.get("tb_current"), data.get("tb_comparative"), data.get("nominal_current"),
        period_days=_period_days(job), materiality=materiality, period_start=_period_start(job),
    )
    asset_register_result = fixed_assets.asset_level_rollforward(
        data.get("fixed_asset_register"), data.get("nominal_current"), data.get("tb_current"),
        period_days=_period_days(job), materiality=materiality, period_start=_period_start(job),
    )
    results = results + [fixed_assets.suggest_capital_expenditure_reclassification(
        data.get("tb_current"), data.get("nominal_current"), data.get("fixed_asset_register"), threshold=materiality,
    )]
    results = results + [accruals_prepayments.build_schedule(
        data.get("tb_current"), data.get("tb_comparative"), data.get("nominal_current"), materiality,
    )]
    yield event(9, "done")

    def _step10():
        template_bytes = storage.load_file(template["file_id"]) if template else None
        if template_bytes is not None:
            wb = build_workbook_into_template(
                template_bytes, template["config"],
                job["client_name"], job["current_label"], job["comparative_label"], data, results,
                control_account_results=ca_results, matrix_results=mx_results, ct_computation=ct_computation,
                fixed_asset_result=fixed_asset_result, asset_register_result=asset_register_result,
                materiality=materiality, variance_pct_threshold=variance_pct_threshold,
            )
        else:
            wb = build_workbook(
                job["client_name"], job["current_label"], job["comparative_label"], data, results,
                control_account_results=ca_results, matrix_results=mx_results, ct_computation=ct_computation,
                fixed_asset_result=fixed_asset_result, asset_register_result=asset_register_result,
                materiality=materiality, variance_pct_threshold=variance_pct_threshold,
            )

        buffer = io.BytesIO()
        wb.save(buffer)
        output_filename = f"{job['client_name']} - Working Papers - {job['current_label']}.xlsx"
        # If a retry lands here (save_file succeeds, then save_job fails),
        # the prior attempt's file row is left in place, unreferenced -
        # harmless (never read back), and simpler than trying to reuse or
        # clean it up for a failure mode this rare.
        job["output_file_id"] = storage.save_file(
            "output", job_id, output_filename, buffer.getvalue(),
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        job["status"] = "generated"
        job["summary"] = [{"name": r.name, "status": r.status, "message": r.message} for r in results]
        storage.save_job(job)

    yield from _run_step_with_retry(event, 10, _step10)

    yield record({"step": "complete", "redirect": f"/jobs/{job_id}"})


@app.post("/jobs/{job_id}/generate")
def generate(job_id: str, user: dict = Depends(auth.current_user_dep)):
    job, client = _authorize_job(user, job_id)
    for _event in _generate_workbook_steps(job_id, job, client):
        pass
    return RedirectResponse(f"/jobs/{job_id}", status_code=303)


@app.get("/jobs/{job_id}/generate/progress")
def generate_progress(request: Request, job_id: str, user: dict = Depends(auth.current_user_dep)):
    job, _client = _authorize_job(user, job_id)
    return templates.TemplateResponse("job_generate.html", {
        "request": request, "current_user": user, "job": job, "generate_steps": GENERATE_STEPS,
    })


@app.get("/jobs/{job_id}/generate/stream")
def generate_stream(job_id: str, user: dict = Depends(auth.current_user_dep)):
    """Server-Sent Events: the same ten-step generation as the POST route
    above, but each step's progress is pushed to the browser as it
    happens instead of only being visible once the whole thing finishes.
    A GET that triggers real work is unusual REST-wise, but it's what
    SSE/EventSource (the simplest way to stream progress without adding a
    JS framework or a job queue) requires, it's auth-gated the same as
    every other route, and it's only ever reached via the button on
    job_detail.html - never linked or crawlable."""
    job, client = _authorize_job(user, job_id)

    def event_source():
        try:
            for evt in _generate_workbook_steps(job_id, job, client):
                yield f"data: {json.dumps(evt)}\n\n"
        except Exception as exc:
            error_evt = {"step": "error", "message": str(exc), "at": datetime.now(timezone.utc).isoformat()}
            job["progress"].append(error_evt)
            storage.save_job(job)
            yield f"data: {json.dumps(error_evt)}\n\n"

    return StreamingResponse(
        event_source(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/jobs/{job_id}/download")
def download(job_id: str, user: dict = Depends(auth.current_user_dep)):
    job, _client = _authorize_job(user, job_id)
    content = storage.load_file(job["output_file_id"])
    filename = f"{job['client_name']} - Working Papers - {job['current_label']}.xlsx"
    return Response(
        content=content,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
