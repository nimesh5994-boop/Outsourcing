"""What the user sees when a request is refused: a redirect to sign in, or the permission-denied page."""
from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse

from app.web import auth
from app.web.templating import templates


async def unauthenticated_handler(request: Request, exc: auth.Unauthenticated):
    return RedirectResponse(f"/login?next={request.url.path}", status_code=303)


async def forbidden_handler(request: Request, exc: auth.Forbidden):
    user = auth.get_current_user(request)
    return templates.TemplateResponse(
        "error.html", {"request": request, "current_user": user, "message": exc.message}, status_code=403,
    )


def register_error_handlers(app: FastAPI) -> None:
    app.add_exception_handler(auth.Unauthenticated, unauthenticated_handler)
    app.add_exception_handler(auth.Forbidden, forbidden_handler)
