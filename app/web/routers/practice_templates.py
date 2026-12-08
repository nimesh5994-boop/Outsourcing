"""A practice's working paper templates: upload, configure and choose the default."""
from fastapi import Depends, Form, Request, UploadFile
from fastapi.responses import RedirectResponse
from app.web import auth
from app import storage
from fastapi import APIRouter
from app.web.templating import templates

from app.web.access import authorize_practice

router = APIRouter()


@router.post("/practices/{practice_id}/templates")
async def upload_template(practice_id: str, name: str = Form(...), file: UploadFile = None,
                           user: dict = Depends(auth.current_user_dep)):
    authorize_practice(user, practice_id)
    auth.require_role(user, "partner", "manager")
    content = await file.read()
    storage.create_template(practice_id, name.strip(), content, file.filename)
    return RedirectResponse(f"/practices/{practice_id}", status_code=303)


@router.get("/practices/{practice_id}/templates/{template_id}")
def template_detail(request: Request, practice_id: str, template_id: str, user: dict = Depends(auth.current_user_dep)):
    import json as _json
    practice = authorize_practice(user, practice_id)
    auth.require_role(user, "partner", "manager")
    template = storage.get_template(practice_id, template_id)
    return templates.TemplateResponse("template_detail.html", {
        "request": request, "current_user": user, "practice_id": practice_id, "template": template,
        "config_json": _json.dumps(template["config"], indent=2),
        "breadcrumbs": [{"label": practice["name"], "url": f"/practices/{practice_id}"}, {"label": template["name"]}],
    })


@router.post("/practices/{practice_id}/templates/{template_id}/config")
async def save_template_config(request: Request, practice_id: str, template_id: str,
                                user: dict = Depends(auth.current_user_dep)):
    import json as _json
    authorize_practice(user, practice_id)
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


@router.post("/practices/{practice_id}/templates/{template_id}/make-default")
def make_template_default(practice_id: str, template_id: str, user: dict = Depends(auth.current_user_dep)):
    practice = authorize_practice(user, practice_id)
    auth.require_role(user, "partner", "manager")
    practice["default_template_id"] = template_id
    storage.save_practice(practice)
    return RedirectResponse(f"/practices/{practice_id}", status_code=303)
