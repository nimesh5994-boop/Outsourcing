"""A job (one client, one period): the job page and its settings."""
from fastapi import Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from app.reconciliation import paye_reconciliation
from app.web import auth
from app.ingest import vat_periods
from app import storage
from app.core.schemas import PAYE_RECON_TYPES, PERIODS, PLATFORMS, REPORT_LABELS, REPORT_TYPES, VAT_RECON_TYPES
from fastapi import APIRouter
from app.web.templating import templates

from app.pipeline.generate import summarize_progress
from app.web.access import authorize_job
from app.web.views import SIMPLE_CHECKLIST_TYPES, simple_period_coverage, vat_period_coverage, xero_job_view

router = APIRouter()


@router.post("/jobs/{job_id}/delete")
def delete_job(job_id: str, user: dict = Depends(auth.current_user_dep)):
    """Deletes a job and everything that belongs to it (uploads, generated
    output) so a preparer can start it over from scratch - e.g. after a
    template/config change, or to re-run against corrected source files.
    The client itself, its other jobs, and its saved mapping profiles are
    untouched."""
    job, client = authorize_job(user, job_id)
    auth.require_role(user, "partner", "manager")
    storage.delete_job(job_id)
    return RedirectResponse(f"/clients/{client['id']}", status_code=303)


@router.get("/jobs/{job_id}")
def job_detail(request: Request, job_id: str, user: dict = Depends(auth.current_user_dep)):
    job, client = authorize_job(user, job_id)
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
        "xero_job": xero_job_view(client["id"], job),
        "progress_summary": summarize_progress(job.get("progress")),
        "vat_recon_types": VAT_RECON_TYPES,
        "paye_recon_types": PAYE_RECON_TYPES,
        "vat_period_types": vat_periods.VAT_PERIOD_TYPE_LABELS,
        "vat_period_coverage": vat_period_coverage(job),
        "simple_period_coverage": {
            rt: simple_period_coverage(job, rt, supports_comparative)
            for rt, supports_comparative in SIMPLE_CHECKLIST_TYPES.items()
        },
        "breadcrumbs": [
            {"label": practice["name"], "url": f"/practices/{client['practice_id']}"},
            {"label": "Clients", "url": f"/practices/{client['practice_id']}/clients"},
            {"label": client["name"], "url": f"/clients/{client['id']}"},
            {"label": job["current_label"]},
        ],
    })


@router.post("/jobs/{job_id}/vat-setup")
def save_vat_setup(job_id: str, vat_period_type: str = Form(""), user: dict = Depends(auth.current_user_dep)):
    """One-time choice of VAT scheme (quarterly/monthly) for this job - once
    set, the VAT Return upload section shows exactly which filing periods
    are still missing (see vat_period_coverage) instead of a preparer
    having to work that out by hand. An empty value clears it back to no
    checklist at all."""
    job, _client = authorize_job(user, job_id)
    if vat_period_type and vat_period_type not in vat_periods.VAT_PERIOD_TYPES:
        raise HTTPException(status_code=400, detail="Invalid VAT period type")
    job["vat_period_type"] = vat_period_type or None
    storage.save_job(job)
    return RedirectResponse(f"/jobs/{job_id}", status_code=303)


@router.post("/jobs/{job_id}/tax-inputs")
def save_tax_inputs(
    job_id: str,
    ct_associated_companies: int = Form(0),
    ct_disallowable_additions: float = Form(0.0),
    ct_capital_allowances: float = Form(0.0),
    user: dict = Depends(auth.current_user_dep),
):
    job, _client = authorize_job(user, job_id)
    job["ct_associated_companies"] = ct_associated_companies
    job["ct_disallowable_additions"] = ct_disallowable_additions
    job["ct_capital_allowances"] = ct_capital_allowances
    storage.save_job(job)
    return RedirectResponse(f"/jobs/{job_id}", status_code=303)


@router.post("/jobs/{job_id}/vat-recon-settings")
def save_vat_recon_settings(
    job_id: str,
    vat_recon_basis: str = Form("accrual"),
    vat_recon_tolerance: float = Form(0.0),
    user: dict = Depends(auth.current_user_dep),
):
    job, _client = authorize_job(user, job_id)
    job["vat_recon_basis"] = vat_recon_basis if vat_recon_basis in ("accrual", "cash") else "accrual"
    job["vat_recon_tolerance"] = max(0.0, vat_recon_tolerance)
    storage.save_job(job)
    return RedirectResponse(f"/jobs/{job_id}#vat-recon", status_code=303)


@router.post("/jobs/{job_id}/paye-recon-settings")
def save_paye_recon_settings(
    job_id: str,
    paye_recon_tolerance: float = Form(0.0),
    paye_recon_date_window_days: int = Form(paye_reconciliation.DEFAULT_DATE_WINDOW_DAYS),
    user: dict = Depends(auth.current_user_dep),
):
    job, _client = authorize_job(user, job_id)
    job["paye_recon_tolerance"] = max(0.0, paye_recon_tolerance)
    job["paye_recon_date_window_days"] = max(0, paye_recon_date_window_days)
    storage.save_job(job)
    return RedirectResponse(f"/jobs/{job_id}#paye-recon", status_code=303)
