"""Signing in and out, and the password reset / first-time set-password flows."""
from datetime import datetime, timedelta
from fastapi import Form, Request
from fastapi.responses import RedirectResponse
from app.web import auth
from app.integrations import mailer
from app import storage
from fastapi import APIRouter
from app.web.templating import templates

router = APIRouter()


@router.get("/login")
def login_form(request: Request, next: str = "/practices", reset: str = "", activated: str = ""):
    user = auth.get_current_user(request)
    if user:
        return RedirectResponse(auth.safe_next_path(next), status_code=303)
    return templates.TemplateResponse("login.html", {
        "request": request, "current_user": None, "next": next, "reset": reset, "activated": activated,
    })


@router.post("/login")
def login_submit(request: Request, email: str = Form(...), password: str = Form(...), next: str = Form("/practices")):
    user = storage.get_user_by_email(email)
    if not user or not auth.verify_password(password, user["password_hash"]):
        return templates.TemplateResponse("login.html", {
            "request": request, "current_user": None, "next": next, "error": "Invalid email or password.",
        }, status_code=400)
    response = RedirectResponse(auth.safe_next_path(next), status_code=303)
    auth.set_session_cookie(response, request, user["id"])
    return response


@router.post("/logout")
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


@router.get("/forgot-password")
def forgot_password_form(request: Request, sent: str = ""):
    return templates.TemplateResponse("forgot_password.html", {"request": request, "current_user": None, "sent": sent})


@router.post("/forgot-password")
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


@router.get("/reset-password")
def reset_password_form(request: Request, token: str = ""):
    valid = _valid_password_reset(token) is not None
    return templates.TemplateResponse("reset_password.html", {
        "request": request, "current_user": None, "token": token, "valid": valid,
    })


@router.post("/reset-password")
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


@router.get("/set-password")
def set_password_form(request: Request, token: str = ""):
    valid = _valid_user_setup(token) is not None
    return templates.TemplateResponse("set_password.html", {
        "request": request, "current_user": None, "token": token, "valid": valid,
    })


@router.post("/set-password")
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
