"""Loads a job's confirmed uploads and pulled Xero data into the canonical DataFrames every check and the workbook read, plus the job-level period and materiality helpers."""
from datetime import date

import pandas as pd

from app import storage
from app.core.account_types import derive_pl_bs_from_tb
from app.core.results import MATERIALITY_AMOUNT, VARIANCE_PCT_THRESHOLD
from app.core.schemas import PAYE_RECON_TYPES, VAT_RECON_TYPES
from app.ingest import brightpay_reports, parsers, xero_reports
from app.integrations.xero import pull as xero_pull

# Canonical field(s) a given (report_type, period) upload feeds into the recon engine under.
DATA_KEY = {
    ("trial_balance", "current"): "tb_current",
    ("trial_balance", "comparative"): "tb_comparative",
    ("nominal_activity", "current"): "nominal_current",
    ("nominal_activity", "comparative"): "nominal_comparative",
    ("aged_debtors", "current"): "aged_debtors",
    ("aged_creditors", "current"): "aged_creditors",
    ("vat_return", "current"): "vat_return",
    ("vat_return", "comparative"): "vat_return_comparative",
    ("bank_statement", "current"): "bank_statement",
    ("profit_and_loss", "current"): "pl_current",
    ("profit_and_loss", "comparative"): "pl_comparative",
    ("balance_sheet", "current"): "bs_current",
    ("balance_sheet", "comparative"): "bs_comparative",
    ("fixed_asset_register", "current"): "fixed_asset_register",
    ("fixed_asset_register", "comparative"): "fixed_asset_register",
    # vat_gl / vat_filed_sales / vat_filed_purchases are handled separately
    # in load_canonical_data - every confirmed upload of one of those
    # types is concatenated (not just the latest one under a single key),
    # since the VAT Reconciliation workspace expects up to 10 filed-return
    # files combined into one dataset.
}


def load_canonical_data(job: dict) -> dict:
    # A report type in document_detection.XERO_NATIVE_REPORT_TYPES (e.g.
    # vat_return) can also arrive through the generic path - most commonly
    # a multi-sheet workbook dropped into that type's upload section, where
    # the type_hint forces EVERY sheet to carry the same report_type even
    # though only one sheet is a genuine match (see the doc-comment on the
    # generic DATA_KEY branch below). Precomputed here so that branch can
    # refuse to let one of those other, structurally-unrelated sheets
    # silently overwrite the correct data a genuine native match already
    # produced - found live: a real client's VAT Return export workbook
    # had two extra detail sheets that both got auto-confirmed as
    # vat_return with an empty column mapping (nothing in their shape
    # looks like a header row), and whichever of the three sheets got
    # processed last silently became the only "vat_return" data the VAT
    # cross-check ever saw - usually one of the two blank ones, not the
    # real box summary.
    natively_matched_report_types = {
        upload["report_type"] for upload in job["uploads"].values()
        if upload["confirmed"] and upload.get("xero_native")
    }

    # Anything pulled straight from Xero is the base layer; a confirmed file
    # upload of the same report below then replaces it, so a preparer can
    # always correct a pulled report by uploading an export instead.
    data = dict(xero_pull.load_snapshot(job))
    for upload in job["uploads"].values():
        if not upload["confirmed"]:
            continue
        content = storage.load_file(upload["file_id"])
        source = parsers.FileDataSource(content, filename=upload["filename"], sheet_name=upload.get("sheet_name"))
        report_type = upload["report_type"]

        if upload.get("xero_native"):
            if report_type == "trial_balance":
                # A Xero TB export already embeds both years in one file
                # (see parse_trial_balance), so this single upload's own
                # (this_current, this_comparative) pair is a complete
                # current+comparative dataset on its own - but a job can
                # also have TWO separate Xero-native TB uploads (this
                # year's export, plus last year's kept as its own file
                # rather than relying on this year's embedded column), and
                # the two must be told apart by the job's own period tag on
                # each upload, not just whichever gets processed last.
                # Blindly overwriting data["tb_current"] on every trial_
                # balance upload here - the bug this replaced - meant
                # uploading the comparative-year TB *after* the current-
                # year one silently made the whole workbook compute against
                # last year's figures as "current", found live against a
                # real client whose two years came as genuinely separate
                # exports.
                this_current, this_comparative = xero_reports.parse_trial_balance(source)
                if upload["period"] == "current":
                    data["tb_current"] = this_current
                    # Kept unconditionally (regardless of whether it also
                    # becomes data["tb_comparative"] below) so the Trial
                    # Balance Tie-Out's opening-balance cross-check can
                    # compare it against a *separately* uploaded comparative
                    # TB, when both exist - see tb_tieout.build_tieout.
                    data["tb_current_own_comparative"] = this_comparative
                    if "tb_comparative" not in data and not this_comparative.empty:
                        data["tb_comparative"] = this_comparative
                elif not this_current.empty:
                    # this file's own "current" column is what IT calls
                    # current (e.g. FY2024, as at its own upload date) -
                    # which is exactly the job's comparative period; its
                    # own embedded comparative (FY2023) isn't wanted here -
                    # the comparative year is already filed and finalised,
                    # so tb_tieout.build_tieout only ever ties out the
                    # current year, never re-verifies the comparative one.
                    data["tb_comparative"] = this_current
            elif report_type == "nominal_activity":
                key = "nominal_current" if upload["period"] == "current" else "nominal_comparative"
                data[key] = xero_reports.parse_account_transactions(source)
            elif report_type == "aged_debtors":
                data["aged_debtors"] = xero_reports.parse_aged_report(source, "customer")
            elif report_type == "aged_creditors":
                data["aged_creditors"] = xero_reports.parse_aged_report(source, "supplier")
            elif report_type == "vat_return":
                # A client typically files quarterly (or monthly), so a
                # full accounting year's worth of VAT needs several VAT
                # Return uploads combined into one annual figure to cross-
                # check against the TB - each upload's own box1..box9
                # collected here (keyed by which of the job's own two
                # years it falls into, via guess_period's date-range
                # check above) and summed box-by-box below, rather than
                # the single latest upload silently overwriting every
                # earlier one under the same key.
                key = "vat_return" if upload["period"] == "current" else "vat_return_comparative"
                data.setdefault(key, []).append(xero_reports.parse_vat_return_box_summary(source))
            elif report_type == "vat_box_transactions":
                # One upload feeds BOTH filed-detail pools at once - see
                # xero_reports.parse_vat_box_transactions - concatenated
                # the same way VAT_RECON_TYPES uploads are below, so a
                # client's VAT Return export and a separately-sourced
                # filed-detail file can coexist in the same job.
                by_box = xero_reports.parse_vat_box_transactions(source)
                source_file = upload.get("display_name") or upload["filename"]
                if 1 in by_box:
                    df = by_box[1].copy()
                    df["source_file"] = source_file
                    data.setdefault("vat_filed_sales", []).append(df)
                if 4 in by_box:
                    df = by_box[4].copy()
                    df["source_file"] = source_file
                    data.setdefault("vat_filed_purchases", []).append(df)
            continue

        if report_type in VAT_RECON_TYPES:
            # Every confirmed upload of these three types is concatenated,
            # not just the latest one under a single key - the VAT
            # Reconciliation workspace expects up to 10 filed-return files
            # (and a multi-sheet General Ledger) combined into one dataset,
            # each row tagged with the file it came from.
            df = parsers.apply_mapping(source, report_type, upload["mapping"] or {})
            df["source_file"] = upload.get("display_name") or upload["filename"]
            data.setdefault(report_type, []).append(df)
            continue

        if report_type in PAYE_RECON_TYPES:
            # Native BrightPay parse (see brightpay_reports.py), not
            # generic column-mapping - these were auto-confirmed on
            # upload the same way a Xero-native file is. Concatenated
            # across every confirmed upload of the type, same reasoning
            # as VAT_RECON_TYPES above: a client's tax year can span
            # more than one BrightPay export.
            if report_type == "paye_summary":
                df = brightpay_reports.parse_payroll_summary(source)
            elif report_type == "paye_p32":
                df = brightpay_reports.parse_p32(source)
            else:
                df = brightpay_reports.parse_pensions(source)
            data.setdefault(report_type, []).append(df)
            continue

        key = DATA_KEY.get((report_type, upload["period"]))
        if not key:
            continue
        if report_type in natively_matched_report_types:
            # see the doc-comment where natively_matched_report_types is
            # built - this upload shares a report_type with a genuine
            # native match elsewhere on the job, but isn't one itself
            # (e.g. a sibling sheet in the same workbook), so it must not
            # overwrite the good data the native match already produced.
            continue
        df = parsers.apply_mapping(source, report_type, upload["mapping"] or {})
        if report_type == "vat_return":
            # Same reasoning as the native vat_return branch above - a
            # non-Xero client's VAT return can also arrive generically
            # mapped (a flat box1..box9 row), and needs to combine with
            # any other period's VAT return the same way, not just
            # overwrite whatever was there under this key.
            data.setdefault(key, []).append(df)
        else:
            data[key] = df

    for rt in VAT_RECON_TYPES + PAYE_RECON_TYPES:
        frames = data.get(rt)
        data[rt] = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()

    for rt in ("vat_return", "vat_return_comparative"):
        frames = data.get(rt)
        if not frames:
            continue
        combined = pd.concat(frames, ignore_index=True)
        data[rt] = pd.DataFrame([combined.sum(numeric_only=True)])

    # Xero's TB already categorises every account (Sales/Direct Costs/Overhead
    # = P&L, Bank/Current Asset/Current Liability/Equity/etc. = B/S), so P&L
    # and B/S can be derived when they weren't uploaded separately.
    if data.get("tb_current") is not None and not data["tb_current"].empty:
        if data.get("pl_current") is None or data.get("bs_current") is None:
            pl, bs = derive_pl_bs_from_tb(data["tb_current"])
            data.setdefault("pl_current", pl)
            data.setdefault("bs_current", bs)

    return data


def period_days(job: dict) -> int:
    start, end = job.get("current_period_start"), job.get("current_period_end")
    if start and end:
        return (date.fromisoformat(end) - date.fromisoformat(start)).days + 1
    return 365


def period_start(job: dict) -> date | None:
    start = job.get("current_period_start")
    return date.fromisoformat(start) if start else None


def job_materiality(template: dict | None) -> tuple[float, float]:
    """(materiality, variance_pct_threshold) from a template's own config
    (storage.DEFAULT_TEMPLATE_CONFIG's "materiality" block), falling back
    to each check module's own constant when there's no template or no
    override set. Shared by the full Generate pipeline and every
    standalone per-section "Run" route (VAT/PAYE/Control Accounts/
    Debtors & Creditors/...), so a template's chosen threshold reaches a
    section whether it's tested on its own or as part of a full run."""
    materiality_cfg = template["config"].get("materiality", {}) if template else {}
    materiality = float(materiality_cfg.get("default_amount", MATERIALITY_AMOUNT))
    variance_pct_threshold = float(materiality_cfg.get("variance_pct_threshold", VARIANCE_PCT_THRESHOLD))
    return materiality, variance_pct_threshold
