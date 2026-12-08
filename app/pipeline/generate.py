"""The ten-step generate pipeline that turns a job's data into the working paper workbook: step list, retry handling, progress summary and the checks that run inside it."""
import io
import time
from datetime import date, datetime, timezone

from app import storage
from app.core import financial_statements
from app.core.schemas import REPORT_LABELS
from app.pipeline.canonical_data import job_materiality, load_canonical_data, period_days, period_start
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
from app.tax import corporation_tax
from app.workbook.assembly import build_workbook, build_workbook_into_template


def run_pl_variance_review(job: dict, client: dict, materiality: float, variance_pct_threshold: float):
    """Shared by the standalone run route and generate() - computes the
    P&L variance review, annotates it against the client's own
    year-on-year history (see pl_variance.annotate_with_history), and
    snapshots this year's own figures into that history for next year's
    run to compare against (pl_variance.snapshot_into_history). Mutates
    client in place; the caller still needs storage.save_client(client)
    (deliberately not done here, so a caller that only wants a preview -
    e.g. the client-facing report route - can skip persisting a snapshot
    for a run nobody asked to record)."""
    data = load_canonical_data(job)
    result = pl_variance.pl_variance_analysis(
        data.get("pl_current"), data.get("pl_comparative"), data.get("nominal_current"), data.get("nominal_comparative"),
        materiality, variance_pct_threshold,
    )
    if result.detail is not None and not result.detail.empty:
        result.detail = pl_variance.annotate_with_history(result.detail, client.get("pl_history", {}))
    return result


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


def summarize_progress(progress: list[dict] | None) -> dict | None:
    """Turns the flat list of persisted generate events (see
    generate_workbook_steps) into a per-step timing breakdown - a
    step's duration is just the gap between its own "running" and
    "done"/"skipped" timestamps, already there for the reading once
    events are persisted with a timestamp on each one. "retrying"
    events (from run_step_with_retry, steps 1 and 10 only) don't move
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


def build_ct_computation(job: dict, data: dict, materiality: float = corporation_tax.MATERIALITY_AMOUNT) -> corporation_tax.CTComputation | None:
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
        period_days=period_days(job),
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


def run_step_with_retry(event_fn, n: int, work):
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


def generate_workbook_steps(job_id: str, job: dict, client: dict):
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
    run_step_with_retry, so a transient DB blip self-heals with a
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
    materiality, variance_pct_threshold = job_materiality(template)

    def _step1():
        step_data = load_canonical_data(job)
        step_pl_current = step_data.get("pl_current")
        step_profit = float(step_pl_current["amount"].sum()) if step_pl_current is not None and not step_pl_current.empty else None
        return step_data, step_pl_current, step_profit

    data, pl_current, current_year_profit = yield from run_step_with_retry(event, 1, _step1)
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
    ct_computation = build_ct_computation(job, data, materiality)
    yield event(8, "done")

    yield event(9, "running")
    fixed_asset_result = fixed_assets.category_level_rollforward(
        data.get("tb_current"), data.get("tb_comparative"), data.get("nominal_current"),
        period_days=period_days(job), materiality=materiality, period_start=period_start(job),
    )
    asset_register_result = fixed_assets.asset_level_rollforward(
        data.get("fixed_asset_register"), data.get("nominal_current"), data.get("tb_current"),
        period_days=period_days(job), materiality=materiality, period_start=period_start(job),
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

    yield from run_step_with_retry(event, 10, _step10)

    yield record({"step": "complete", "redirect": f"/jobs/{job_id}"})
