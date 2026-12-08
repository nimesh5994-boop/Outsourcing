"""Practices (the top-level tenant): landing page, sign-up, the practice page, its client list, and creating or deleting them."""
from fastapi import Depends, Form, Request
from fastapi.responses import RedirectResponse
from app.web import auth
from app import storage
from fastapi import APIRouter
from app.web.templating import templates

from app.web.access import authorize_practice

router = APIRouter()


@router.get("/")
def home():
    return RedirectResponse("/practices")


@router.get("/practices")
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


@router.post("/practices")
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


@router.get("/practices/{practice_id}")
def practice_detail(request: Request, practice_id: str, user: dict = Depends(auth.current_user_dep)):
    practice = authorize_practice(user, practice_id)
    templates_list = storage.list_templates(practice_id)
    return templates.TemplateResponse("practice_detail.html", {
        "request": request, "current_user": user, "practice": practice, "templates_list": templates_list,
        "breadcrumbs": [{"label": practice["name"]}],
    })


@router.get("/practices/{practice_id}/clients")
def practice_clients(request: Request, practice_id: str, user: dict = Depends(auth.current_user_dep)):
    practice = authorize_practice(user, practice_id)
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


@router.post("/practices/{practice_id}/clients")
def create_client(practice_id: str, name: str = Form(...), template_id: str = Form(""),
                   user: dict = Depends(auth.current_user_dep)):
    practice = authorize_practice(user, practice_id)
    auth.require_role(user, "partner", "manager")
    chosen_template = template_id or practice.get("default_template_id")
    client = storage.create_client(practice_id, name.strip(), chosen_template)
    return RedirectResponse(f"/clients/{client['id']}", status_code=303)


@router.post("/practices/{practice_id}/delete")
def delete_practice(practice_id: str, user: dict = Depends(auth.current_user_dep)):
    """Deletes the whole practice: every client (and their jobs/uploads),
    every template, and every user account - including the account making
    this request. Partner-only, since it also removes every other
    partner/manager/preparer in the practice, not just the caller's own
    access. There is no undo. Logs the caller out immediately afterwards,
    since their own user row (and its session) no longer exists."""
    practice = authorize_practice(user, practice_id)
    auth.require_role(user, "partner")
    storage.delete_practice(practice_id)
    response = RedirectResponse("/practices", status_code=303)
    response.delete_cookie(auth.SESSION_COOKIE)
    return response
