"""Platform-owner endpoints guarded by the admin secret: invites and manually creating a user."""
import os
from fastapi import Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from app.web import auth
from app.integrations import mailer
from app import storage
from fastapi import APIRouter
from app.web.templating import templates

router = APIRouter()


def _require_admin_secret(secret: str) -> None:
    """Gates the /admin/invites screens - a single shared secret (env var
    ADMIN_SECRET), not a real user account, since this is an operator-only
    tool with exactly one operator today. 404s rather than 403s on a
    missing/wrong secret so the route's existence isn't confirmed to
    anyone probing it, matching authorize_practice/authorize_client's
    same defensive choice elsewhere in this file. Unset ADMIN_SECRET locks
    the feature out entirely (safe default) rather than falling open."""
    expected = os.getenv("ADMIN_SECRET")
    if not expected or secret != expected:
        raise HTTPException(status_code=404)


@router.get("/admin/invites")
def admin_list_invites(request: Request, secret: str = "", sent: str = ""):
    _require_admin_secret(secret)
    invites = sorted(storage.list_invites(), key=lambda i: i["created_at"], reverse=True)
    return templates.TemplateResponse("admin_invites.html", {
        "request": request, "current_user": None, "secret": secret, "invites": invites,
        "base_url": str(request.base_url).rstrip("/"), "sent": sent,
    })


@router.post("/admin/invites")
def admin_create_invite(request: Request, secret: str = Form(...), email: str = Form(...)):
    _require_admin_secret(secret)
    invite = storage.create_invite(email)
    invite_link = f"{str(request.base_url).rstrip('/')}/practices?invite={invite['id']}"
    emailed = mailer.send_invite_email(invite["email"], invite_link)
    return RedirectResponse(f"/admin/invites?secret={secret}&sent={'1' if emailed else '0'}", status_code=303)


@router.post("/admin/invites/{token}/revoke")
def admin_revoke_invite(token: str, secret: str = Form(...)):
    _require_admin_secret(secret)
    storage.revoke_invite(token)
    return RedirectResponse(f"/admin/invites?secret={secret}", status_code=303)


@router.post("/admin/create-user")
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
