"""A client: its page, template choice, jobs, related parties and per-report notes."""
from fastapi import Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from app.web import auth
from app import storage
from app.core.schemas import REPORT_TYPES
from fastapi import APIRouter
from app.web.templating import templates

from app.web.access import authorize_client
from app.web.views import xero_view

router = APIRouter()


@router.get("/clients/{client_id}")
def client_detail(request: Request, client_id: str, user: dict = Depends(auth.current_user_dep)):
    client = authorize_client(user, client_id)
    jobs = storage.list_jobs(client_id)
    practice = storage.get_practice(client["practice_id"])
    practice_templates = storage.list_templates(client["practice_id"])
    return templates.TemplateResponse("client_detail.html", {
        "request": request, "current_user": user, "client": client, "jobs": jobs,
        "practice_templates": practice_templates,
        "xero": xero_view(client_id, request.query_params.get("xero")),
        "breadcrumbs": [
            {"label": practice["name"], "url": f"/practices/{client['practice_id']}"},
            {"label": "Clients", "url": f"/practices/{client['practice_id']}/clients"},
            {"label": client["name"]},
        ],
    })


@router.post("/clients/{client_id}/template")
def set_client_template(client_id: str, template_id: str = Form(""), user: dict = Depends(auth.current_user_dep)):
    """Switches which template this client's jobs build into - an empty
    template_id means the system's own generic workbook layout (no custom
    template), the same as a client created without one. Only affects
    jobs generated AFTER this change; an already-generated job's output
    isn't touched."""
    client = authorize_client(user, client_id)
    auth.require_role(user, "partner", "manager")
    if template_id:
        if not storage.get_template(client["practice_id"], template_id):
            raise HTTPException(status_code=404, detail="Template not found")
        client["template_id"] = template_id
    else:
        client["template_id"] = None
    storage.save_client(client)
    return RedirectResponse(f"/clients/{client_id}", status_code=303)


@router.post("/clients/{client_id}/delete")
def delete_client(client_id: str, user: dict = Depends(auth.current_user_dep)):
    """Deletes a client and everything under it (every job, their uploads
    and generated workbooks, saved GL-mapping profiles, preparer access
    grants) - e.g. a client the practice no longer acts for, or one set up
    by mistake. The practice, its other clients, its templates, and its
    users are untouched. There is no undo."""
    client = authorize_client(user, client_id)
    auth.require_role(user, "partner", "manager")
    storage.delete_client(client_id)
    return RedirectResponse(f"/practices/{client['practice_id']}/clients", status_code=303)


@router.post("/clients/{client_id}/jobs")
def create_job(
    client_id: str,
    current_period_start: str = Form(...), current_period_end: str = Form(...),
    comparative_period_start: str = Form(""), comparative_period_end: str = Form(""),
    user: dict = Depends(auth.current_user_dep),
):
    client = authorize_client(user, client_id)
    job = storage.create_job(
        client_id, client["name"],
        current_period_start, current_period_end,
        comparative_period_start or None, comparative_period_end or None,
    )
    return RedirectResponse(f"/jobs/{job['id']}", status_code=303)


@router.post("/clients/{client_id}/related-party-names")
def save_related_party_names(client_id: str, names: str = Form(""), user: dict = Depends(auth.current_user_dep)):
    """One name per line - free text the preparer already knows (a parent
    company, a fellow subsidiary, a director's other company), not
    something derivable from the TB/aged report alone. Matched
    case-insensitively, exact (after trimming), against aged report
    customer/supplier names and TB account names to build the Interco
    Debtor/Creditor schedules - see interco.find_interco_rows."""
    client = authorize_client(user, client_id)
    parsed = [line.strip() for line in names.splitlines() if line.strip()]
    client["related_party_names"] = parsed
    storage.save_client(client)
    return RedirectResponse(f"/clients/{client_id}", status_code=303)


@router.post("/clients/{client_id}/notes/{report_type}")
def save_report_note(client_id: str, report_type: str, note: str = Form(""), next: str = Form(""),
                      user: dict = Depends(auth.current_user_dep)):
    client = authorize_client(user, client_id)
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
