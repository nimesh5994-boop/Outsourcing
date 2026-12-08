"""The checks that can be run on their own from the job page, each without a full generate."""
from datetime import datetime, timezone
from fastapi import Depends
from fastapi.responses import RedirectResponse, Response
from app.reconciliation import (
    accruals_prepayments,
    control_accounts,
    fixed_assets,
    nominal_matrix,
    paye_reconciliation,
    recon,
    vat_reconciliation,
)
from app.review import pl_variance
from app.web import auth
from app import storage
from fastapi import APIRouter

from app.pipeline.canonical_data import job_materiality, load_canonical_data, period_days, period_start
from app.pipeline.generate import run_pl_variance_review
from app.pipeline.serialization import (
    asset_register_result_to_dict,
    control_account_result_to_dict,
    matrix_result_to_dict,
    recon_result_to_dict,
)
from app.web.access import authorize_job

router = APIRouter()


@router.post("/jobs/{job_id}/vat-recon/run")
def run_vat_reconciliation(job_id: str, user: dict = Depends(auth.current_user_dep)):
    """Computes the VAT Reconciliation independently of the main Generate
    pipeline - this is its own section, testable and reviewable on its
    own, before a full working paper is even ready to build (see
    app/vat_reconciliation.py for the matching logic itself)."""
    job, _client = authorize_job(user, job_id)
    data = load_canonical_data(job)
    settings = vat_reconciliation.VatReconSettings(
        accounting_basis=job.get("vat_recon_basis", "accrual"),
        tolerance=job.get("vat_recon_tolerance", 0.0),
    )
    results = vat_reconciliation.reconcile(data, settings)
    job["vat_recon_results"] = [recon_result_to_dict(r) for r in results]
    job["vat_recon_computed_at"] = datetime.now(timezone.utc).isoformat()
    storage.save_job(job)
    return RedirectResponse(f"/jobs/{job_id}#vat-recon", status_code=303)


@router.post("/jobs/{job_id}/paye-recon/run")
def run_paye_reconciliation(job_id: str, user: dict = Depends(auth.current_user_dep)):
    """Computes the PAYE Reconciliation independently of the main Generate
    pipeline, same reasoning as VAT Reconciliation above - reuses the
    job's existing General Ledger upload (nominal_current) rather than
    needing one of its own (see app/paye_reconciliation.py)."""
    job, _client = authorize_job(user, job_id)
    data = load_canonical_data(job)
    settings = paye_reconciliation.PayeReconSettings(
        tolerance=job.get("paye_recon_tolerance", 0.0),
        date_window_days=job.get("paye_recon_date_window_days", paye_reconciliation.DEFAULT_DATE_WINDOW_DAYS),
    )
    results = paye_reconciliation.reconcile(data, settings)
    job["paye_recon_results"] = [recon_result_to_dict(r) for r in results]
    job["paye_recon_computed_at"] = datetime.now(timezone.utc).isoformat()
    storage.save_job(job)
    return RedirectResponse(f"/jobs/{job_id}#paye-recon", status_code=303)


@router.post("/jobs/{job_id}/control-accounts/run")
def run_control_accounts(job_id: str, user: dict = Depends(auth.current_user_dep)):
    """Computes Control Account rollforwards independently of the main
    Generate pipeline, same "test this section on its own" treatment as
    VAT/PAYE Reconciliation above - reuses whatever Trial Balance/Nominal
    Activity/Aged Debtors/Aged Creditors uploads are already confirmed
    for this job rather than needing uploads of its own (see
    app/control_accounts.py)."""
    job, client = authorize_job(user, job_id)
    data = load_canonical_data(job)
    template = storage.get_template(client["practice_id"], client["template_id"]) if client.get("template_id") else None
    materiality, _ = job_materiality(template)
    results = control_accounts.build_all_rollforwards(
        data.get("tb_current"), data.get("tb_comparative"), data.get("nominal_current"),
        data.get("aged_debtors"), data.get("aged_creditors"), materiality,
    )
    miscoding = control_accounts.suggest_control_account_miscoding(
        data.get("tb_current"), data.get("nominal_current"),
        [(r.account_code, r.account_name) for r in results],
        data.get("aged_debtors"), data.get("aged_creditors"), materiality,
    )
    job["control_accounts_results"] = [control_account_result_to_dict(r) for r in results] + [recon_result_to_dict(miscoding)]
    job["control_accounts_computed_at"] = datetime.now(timezone.utc).isoformat()
    storage.save_job(job)
    return RedirectResponse(f"/jobs/{job_id}#control-accounts", status_code=303)


@router.post("/jobs/{job_id}/debtors-creditors/run")
def run_debtors_creditors_recon(job_id: str, user: dict = Depends(auth.current_user_dep)):
    """Computes the aged debtors/creditors listing vs Trial Balance
    control-account check independently of the main Generate pipeline,
    same "test this section on its own" treatment as VAT/PAYE
    Reconciliation and Control Accounts above - reuses whatever Aged
    Debtors/Aged Creditors/Trial Balance uploads are already confirmed
    for this job (see recon.debtors_creditors_control_recon)."""
    job, client = authorize_job(user, job_id)
    data = load_canonical_data(job)
    template = storage.get_template(client["practice_id"], client["template_id"]) if client.get("template_id") else None
    materiality, _ = job_materiality(template)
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
    job["debtors_creditors_results"] = [recon_result_to_dict(r) for r in results]
    job["debtors_creditors_computed_at"] = datetime.now(timezone.utc).isoformat()
    storage.save_job(job)
    return RedirectResponse(f"/jobs/{job_id}#debtors-creditors", status_code=303)


@router.post("/jobs/{job_id}/fixed-asset-register/run")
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
    job, client = authorize_job(user, job_id)
    data = load_canonical_data(job)
    template = storage.get_template(client["practice_id"], client["template_id"]) if client.get("template_id") else None
    materiality, _ = job_materiality(template)
    category_result = fixed_assets.category_level_rollforward(
        data.get("tb_current"), data.get("tb_comparative"), data.get("nominal_current"),
        period_days=period_days(job), materiality=materiality, period_start=period_start(job),
    )
    register_result = fixed_assets.asset_level_rollforward(
        data.get("fixed_asset_register"), data.get("nominal_current"), data.get("tb_current"),
        period_days=period_days(job), materiality=materiality, period_start=period_start(job),
    )
    capex_result = fixed_assets.suggest_capital_expenditure_reclassification(
        data.get("tb_current"), data.get("nominal_current"), data.get("fixed_asset_register"), threshold=materiality,
    )
    job["fixed_asset_register_results"] = [
        recon_result_to_dict(category_result),
        asset_register_result_to_dict(register_result),
        recon_result_to_dict(capex_result),
    ]
    job["fixed_asset_register_computed_at"] = datetime.now(timezone.utc).isoformat()
    storage.save_job(job)
    return RedirectResponse(f"/jobs/{job_id}#fixed-asset-register", status_code=303)


@router.post("/jobs/{job_id}/bank-recon/run")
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
    job, client = authorize_job(user, job_id)
    data = load_canonical_data(job)
    template = storage.get_template(client["practice_id"], client["template_id"]) if client.get("template_id") else None
    materiality, _ = job_materiality(template)
    result = recon.bank_reconciliation(data.get("bank_statement"), data.get("tb_current"), materiality=materiality)
    job["bank_recon_results"] = [recon_result_to_dict(result)]
    job["bank_recon_computed_at"] = datetime.now(timezone.utc).isoformat()
    storage.save_job(job)
    return RedirectResponse(f"/jobs/{job_id}#bank-recon", status_code=303)


@router.post("/jobs/{job_id}/nominal-matrix/run")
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
    job, client = authorize_job(user, job_id)
    data = load_canonical_data(job)
    template = storage.get_template(client["practice_id"], client["template_id"]) if client.get("template_id") else None
    materiality, _ = job_materiality(template)
    mx_results = nominal_matrix.build_all_matrices(data.get("tb_current"), data.get("nominal_current"), materiality=materiality)
    suggestion = nominal_matrix.suggest_unallocated_reallocations(
        data.get("nominal_current"), [r.account_code for r in mx_results] or None,
    )
    job["nominal_matrix_results"] = [matrix_result_to_dict(r) for r in mx_results] + [recon_result_to_dict(suggestion)]
    job["nominal_matrix_computed_at"] = datetime.now(timezone.utc).isoformat()
    storage.save_job(job)
    return RedirectResponse(f"/jobs/{job_id}#nominal-matrix", status_code=303)


@router.post("/jobs/{job_id}/accruals-prepayments/run")
def run_accruals_prepayments(job_id: str, user: dict = Depends(auth.current_user_dep)):
    """Computes the Accruals & Prepayments schedule independently of the
    main Generate pipeline, same "test this section on its own" treatment
    as every other standalone section above (see
    accruals_prepayments.build_schedule) - reuses whatever Trial Balance/
    Nominal Activity uploads are already confirmed for this job."""
    job, client = authorize_job(user, job_id)
    data = load_canonical_data(job)
    template = storage.get_template(client["practice_id"], client["template_id"]) if client.get("template_id") else None
    materiality, _ = job_materiality(template)
    result = accruals_prepayments.build_schedule(
        data.get("tb_current"), data.get("tb_comparative"), data.get("nominal_current"), materiality,
    )
    job["accruals_prepayments_results"] = [recon_result_to_dict(result)]
    job["accruals_prepayments_computed_at"] = datetime.now(timezone.utc).isoformat()
    storage.save_job(job)
    return RedirectResponse(f"/jobs/{job_id}#accruals-prepayments", status_code=303)


@router.post("/jobs/{job_id}/pl-variance/run")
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
    job, client = authorize_job(user, job_id)
    template = storage.get_template(client["practice_id"], client["template_id"]) if client.get("template_id") else None
    materiality, variance_pct_threshold = job_materiality(template)
    result = run_pl_variance_review(job, client, materiality, variance_pct_threshold)
    if result.detail is not None and not result.detail.empty:
        pl_variance.snapshot_into_history(client, job.get("current_period_end"), result.detail)
        storage.save_client(client)
    job["pl_variance_results"] = [recon_result_to_dict(result)]
    job["pl_variance_computed_at"] = datetime.now(timezone.utc).isoformat()
    storage.save_job(job)
    return RedirectResponse(f"/jobs/{job_id}#pl-variance", status_code=303)


@router.get("/jobs/{job_id}/pl-variance/client-report")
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
    doesn't touch the client's history snapshot (see run_pl_variance_review) -
    only an explicit "Run" on the review itself records one, so merely
    downloading a client copy never silently affects next year's
    comparison."""
    job, client = authorize_job(user, job_id)
    template = storage.get_template(client["practice_id"], client["template_id"]) if client.get("template_id") else None
    materiality, variance_pct_threshold = job_materiality(template)
    result = run_pl_variance_review(job, client, materiality, variance_pct_threshold)
    workbook_bytes = pl_variance.build_client_report(client["name"], job["current_label"], result.detail)
    filename = f"{client['name']} - P&L Variance Summary - {job['current_label']}.xlsx"
    return Response(
        content=workbook_bytes,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
