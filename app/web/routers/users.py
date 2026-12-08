"""A practice's users: list, add, remove and set which clients a preparer may open."""
import secrets
from fastapi import Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from app.web import auth
from app.integrations import mailer
from app import storage
from fastapi import APIRouter
from app.web.templating import templates

from app.web.access import authorize_practice

router = APIRouter()


@router.get("/practices/{practice_id}/users")
def list_users(request: Request, practice_id: str, user: dict = Depends(auth.current_user_dep)):
    practice = authorize_practice(user, practice_id)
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


@router.post("/practices/{practice_id}/users")
def create_user(request: Request, practice_id: str, name: str = Form(...), email: str = Form(...),
                 role: str = Form(...), user: dict = Depends(auth.current_user_dep)):
    practice = authorize_practice(user, practice_id)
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


@router.post("/practices/{practice_id}/users/{user_id}/client-access")
async def set_user_client_access(request: Request, practice_id: str, user_id: str,
                                  user: dict = Depends(auth.current_user_dep)):
    authorize_practice(user, practice_id)
    auth.require_role(user, "partner")
    target = storage.get_user(user_id)
    if not target or target["practice_id"] != practice_id:
        raise HTTPException(status_code=404)
    form = await request.form()
    client_ids = form.getlist("client_ids")
    storage.set_client_access(user_id, client_ids)
    return RedirectResponse(f"/practices/{practice_id}/users", status_code=303)


@router.post("/practices/{practice_id}/users/{user_id}/delete")
def delete_user(practice_id: str, user_id: str, user: dict = Depends(auth.current_user_dep)):
    authorize_practice(user, practice_id)
    auth.require_role(user, "partner")
    target = storage.get_user(user_id)
    if not target or target["practice_id"] != practice_id:
        raise HTTPException(status_code=404)
    if target["id"] == user["id"]:
        raise auth.Forbidden("You can't remove your own account.")
    storage.delete_user(user_id)
    return RedirectResponse(f"/practices/{practice_id}/users", status_code=303)
