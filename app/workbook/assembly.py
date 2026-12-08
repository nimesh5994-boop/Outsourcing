"""Builds the final Excel working paper pack from canonical data + recon
results, in the house style observed in the firm's real working paper files:
a CLIENT NAME / PERIOD / SCHEDULE TITLE header block on every sheet, and a
numbered index of schedules with their status and any queries raised.

This module decides which schedules to build and in what order, numbers them, and builds them into a fresh
workbook or into a practice's own template. The individual sheet builders live in app/workbook/sheets/.
"""
import io
from pathlib import Path
import openpyxl
import pandas as pd
from openpyxl import Workbook
from openpyxl.worksheet.worksheet import Worksheet
from app.reconciliation.accruals_prepayments import _find_accounts as _find_prepayment_accrual_accounts
from app.review.compliance_checks import _DLA_PATTERN, _find_accounts, _find_stock_accounts
from app.reconciliation.control_accounts import ControlAccountResult
from app.tax.corporation_tax import CTComputation
from app.workbook.data_sheets import write_data_sheets
from app.reconciliation.interco import find_interco_rows
from app.core.financial_statements import build_bs_statement, build_pl_statement
from app.reconciliation.fixed_assets import AssetRegisterResult, FixedAssetResult, group_fixed_asset_codes
from app.reconciliation.nominal_matrix import MatrixResult
from app.core.results import MATERIALITY_AMOUNT, VARIANCE_PCT_THRESHOLD, ReconResult
from app.reconciliation.tb_tieout import NAME as TB_TIEOUT_NAME

from app.workbook.layout import title_end_row
from app.workbook.sheets.balance_sheet_notes import (
    build_bank_lead_schedule_formulas,
    build_dla_activity_sheet_formulas,
    build_interco_sheet_formulas,
    build_non_current_liabilities_sheet_formulas,
    build_prepayments_accruals_sheet_formulas,
    build_stock_sheet_formulas,
)
from app.workbook.sheets.control_accounts import build_control_account_sheet, build_control_account_sheet_formulas
from app.workbook.sheets.fixed_assets import (
    build_asset_register_sheet,
    build_asset_register_sheet_formulas,
    build_closing_register_sheet,
    build_fixed_asset_category_sheet_formulas,
)
from app.workbook.sheets.index import build_index_sheet
from app.workbook.sheets.nominal_matrix import build_matrix_sheet, build_matrix_sheet_formulas
from app.workbook.sheets.result import build_recon_sheet
from app.workbook.sheets.review import build_compliance_checklist_sheet, build_points_forward_sheet
from app.workbook.sheets.statements import build_bs_statement_sheet_formulas, build_pl_statement_sheet_formulas
from app.workbook.sheets.tax import build_corporation_tax_sheet_formulas
from app.workbook.sheets.trial_balance import (
    JOURNALS_DATA_ROWS,
    build_etb_sheet_formulas,
    build_journals_sheet_formulas,
    build_tb_lead_schedule,
    build_tb_lead_schedule_formulas,
    build_tb_tieout_sheet_formulas,
)

class _RefCounter:
    def __init__(self, start: int = 1):
        self.n = start - 1

    def next(self) -> str:
        self.n += 1
        return str(self.n)


def _generate_schedules(
    wb: Workbook,
    ref: _RefCounter,
    index_ws: Worksheet,
    client_name: str,
    current_label: str,
    comparative_label: str,
    data: dict,
    results: list[ReconResult],
    control_account_results: list[ControlAccountResult],
    matrix_results: list[MatrixResult],
    ct_computation: CTComputation | None,
    fixed_asset_result: FixedAssetResult | None,
    asset_register_result: AssetRegisterResult | None,
    enabled=lambda key: True,
    place=lambda key, call: call(),
    header_cells: dict | None = None,
    materiality: float = MATERIALITY_AMOUNT,
    variance_pct_threshold: float = VARIANCE_PCT_THRESHOLD,
) -> Workbook:
    """The shared core both build_workbook (generic layout, a fresh
    workbook) and build_workbook_into_template (a practice's real
    uploaded template as the base) drive - every schedule this system
    knows how to build, in one place, so the two paths can't quietly drift
    apart on what gets generated.

    `enabled(key)` gates whether a schedule is generated at all (always
    True for the generic path; template config-driven for the template
    path). `place(key, call)` invokes a builder call and hands back its
    return value unchanged - the template path additionally repositions
    whichever new sheet the call created, per that schedule's
    insert_after_sheet config; the generic path just calls straight
    through, since a freshly generated workbook has no fixed layout to
    respect."""
    entries = []

    tb_on = enabled("tb_lead_schedule")
    tb_ref = ref.next() if tb_on else None
    if tb_on:
        entries.append({"ref": tb_ref, "title": "TB Lead Schedule", "status": "ok" if data.get("tb_current") is not None and not data["tb_current"].empty else "n/a", "message": "Current vs comparative, variance flagged"})

    tieout_result = next((r for r in results if r.name == TB_TIEOUT_NAME), None)
    etb_on = enabled("etb") and data.get("tb_current") is not None and not data["tb_current"].empty
    etb_ref = ref.next() if etb_on else None
    if etb_on:
        entries.append({"ref": etb_ref, "title": "Extended Trial Balance (ETB)", "status": "ok", "message": "This year's Trial Balance + Journals, split Profit & Loss / Balance Sheet"})

    journals_on = enabled("journals") and data.get("tb_current") is not None and not data["tb_current"].empty
    journals_ref_number = ref.next() if journals_on else None
    if journals_on:
        entries.append({"ref": journals_ref_number, "title": "Journals", "status": "n/a", "message": "Post narrated adjusting journals here, by account code - see the sheet's own note"})

    pl_statement = build_pl_statement(data.get("pl_current"))
    bs_statement = build_bs_statement(data.get("bs_current"), pl_statement.net_profit, materiality)

    pl_on, bs_on = enabled("profit_and_loss"), enabled("balance_sheet")
    pl_ref = ref.next() if pl_on else None
    bs_ref = ref.next() if bs_on else None
    if pl_on:
        entries.append({"ref": pl_ref, "title": "Profit & Loss", "status": pl_statement.status, "message": pl_statement.message if pl_statement.status != "ok" else ""})
    if bs_on:
        entries.append({"ref": bs_ref, "title": "Balance Sheet", "status": bs_statement.status, "message": bs_statement.message if bs_statement.status != "n/a" else ""})

    ct_ref = None
    if ct_computation is not None and enabled("corporation_tax"):
        ct_ref = ref.next()
        entries.append({"ref": ct_ref, "title": "Corporation Tax Computation", "status": ct_computation.status, "message": ct_computation.message})

    fa_ref = None
    if fixed_asset_result is not None and fixed_asset_result.status != "n/a" and enabled("fixed_asset_category"):
        fa_ref = ref.next()
        entries.append({"ref": fa_ref, "title": fixed_asset_result.name, "status": fixed_asset_result.status, "message": fixed_asset_result.message})

    ar_ref = None
    cr_ref = None
    if asset_register_result is not None and asset_register_result.status != "n/a" and enabled("fixed_asset_register"):
        ar_ref = ref.next()
        entries.append({"ref": ar_ref, "title": "Fixed asset register (asset detail)", "status": asset_register_result.status, "message": asset_register_result.message})
        if not asset_register_result.closing_register.empty:
            cr_ref = ref.next()
            entries.append({"ref": cr_ref, "title": "Fixed asset register (closing - for next year)", "status": "n/a", "message": "Same layout as the prior-year upload - carry this straight into next year's job."})

    # (config key, sheet title) per recon/anomaly result name - None title
    # means "feeds another schedule, no separate tab of its own" (unrelated
    # to enabled()); a name absent from this map falls back to using its
    # own name as both the config key and (truncated) sheet title, so a
    # future new check works out of the box without a config change
    RESULT_SCHEDULE_INFO = {
        "TB self-balance check": ("tb_balance_check", "TB Balance Check"),
        "Trial balance tie-out (opening + movement = closing)": ("tb_tieout", "TB Tie-Out"),
        "Current vs comparative variance analysis": (None, None),
        "P&L variance review (current vs comparative)": ("pl_variance_review", "PL Variance Review"),
        "Debtors control account reconciliation": ("debtors_recon", "Debtors Recon"),
        "Creditors control account reconciliation": ("creditors_recon", "Creditors Recon"),
        "Bank reconciliation": ("bank_recon", "Bank Recon"),
        "VAT return cross-check": ("vat_recon", "VAT Recon"),
        "Nominal activity review (reallocation candidates)": ("nominal_review", "Nominal Review"),
        "Contact coding consistency (possible miscoding)": ("contact_coding_consistency", "Contact Coding Check"),
        "Duplicate transaction check": ("duplicate_check", "Duplicate Check"),
        "Unusual posting date check (weekend manual journals)": ("unusual_posting_dates", "Weekend Journals"),
        "Directors' loan account review (S455 / £10,000 monthly threshold)": ("dla_review", "DLA Review"),
        "Dividend vs distributable reserves review": ("dividend_reserves_review", "Dividend Review"),
        "Petty cash running balance review": ("petty_cash_review", "Petty Cash Review"),
        "Loan facility review (BBL / Hire Purchase / Bank Loan)": ("loan_facility_review", "Loan Facility Review"),
        "Stock/inventory review": ("stock_review", "Stock Review"),
    }
    recon_refs = {}
    recon_sheet_names = {}
    for res in results:
        config_key, sheet_title = RESULT_SCHEDULE_INFO.get(res.name, (res.name, res.name[:31]))
        if sheet_title is None or not enabled(config_key):
            continue
        recon_refs[res.name] = ref.next()
        recon_sheet_names[res.name] = sheet_title
        entries.append({"ref": recon_refs[res.name], "title": res.name, "status": res.status, "message": res.message})

    ca_on = enabled("control_account_rollforward")
    ca_refs = {}
    if ca_on:
        for r in control_account_results:
            ca_refs[r.account_code] = ref.next()
            entries.append({"ref": ca_refs[r.account_code], "title": f"{r.account_name} control account", "status": r.status, "message": r.message})

    mx_on = enabled("nominal_matrix")
    mx_refs = {}
    if mx_on:
        for r in matrix_results:
            mx_refs[r.account_code] = ref.next()
            entries.append({"ref": mx_refs[r.account_code], "title": f"{r.account_name} nominal analysis", "status": r.status, "message": r.message})

    dla_accounts = _find_accounts(data.get("tb_current"), _DLA_PATTERN) if data.get("tb_current") is not None else pd.DataFrame()
    dla_on = enabled("dla_activity") and not dla_accounts.empty
    dla_refs = {}
    if dla_on:
        for _, dla_row in dla_accounts.iterrows():
            code = str(dla_row["account_code"])
            dla_refs[code] = ref.next()
            entries.append({"ref": dla_refs[code], "title": f"{dla_row['account_name']} activity", "status": "n/a", "message": "Every posting for the year, in date order, with a running balance"})

    ncl_accounts = pd.DataFrame()
    if data.get("tb_current") is not None and not data["tb_current"].empty:
        ncl_accounts = data["tb_current"][data["tb_current"]["account_type"].astype(str).str.lower() == "non-current liability"]
    ncl_on = enabled("non_current_liabilities") and not ncl_accounts.empty
    ncl_ref = ref.next() if ncl_on else None
    if ncl_on:
        entries.append({"ref": ncl_ref, "title": "Creditors: amounts falling due after more than one year", "status": "n/a", "message": f"{len(ncl_accounts)} non-current liability account(s)"})

    stock_accounts = _find_stock_accounts(data.get("tb_current"))
    stock_on = enabled("stock") and not stock_accounts.empty
    stock_ref = ref.next() if stock_on else None
    if stock_on:
        entries.append({"ref": stock_ref, "title": "Stock", "status": "n/a", "message": f"{len(stock_accounts)} stock/inventory account(s)"})

    interco_debtor_rows = find_interco_rows(data.get("aged_debtors"), "customer", data.get("related_party_names"))
    interco_debtor_on = enabled("interco_debtor") and not interco_debtor_rows.empty
    interco_debtor_ref = ref.next() if interco_debtor_on else None
    if interco_debtor_on:
        entries.append({"ref": interco_debtor_ref, "title": "Interco (Debtor)", "status": "n/a", "message": f"{len(interco_debtor_rows)} related-party debtor(s), per this client's own related-party name list"})

    interco_creditor_rows = find_interco_rows(data.get("aged_creditors"), "supplier", data.get("related_party_names"))
    interco_creditor_on = enabled("interco_creditor") and not interco_creditor_rows.empty
    interco_creditor_ref = ref.next() if interco_creditor_on else None
    if interco_creditor_on:
        entries.append({"ref": interco_creditor_ref, "title": "Interco (Creditor)", "status": "n/a", "message": f"{len(interco_creditor_rows)} related-party creditor(s), per this client's own related-party name list"})

    cl_on = enabled("compliance_checklist")
    cl_ref = ref.next() if cl_on else None
    if cl_on:
        entries.append({"ref": cl_ref, "title": "Compliance Checklist (manual review points)", "status": "n/a", "message": "To be completed by preparer - see the data-driven checks above for the automatable subset"})

    pf_on = enabled("points_forward")
    pf_ref = ref.next() if pf_on else None
    if pf_on:
        entries.append({"ref": pf_ref, "title": "Points Forward / Open Queries", "status": "n/a", "message": "To be completed by preparer/reviewer"})

    build_index_sheet(index_ws, client_name, current_label, comparative_label, entries)

    # The Journals sheet doesn't exist yet (it's built further down) - but
    # its ref number is already assigned above, and title_end_row can work
    # out exactly which row its data will start on without needing the
    # sheet itself, so DATA_TB_Current's balance formula (and TB Tie-Out's/
    # the ETB sheet's own Adjustment column) can reference its range now,
    # before it's built. See data_sheets.write_data_sheets and
    # build_journals_sheet_formulas.
    journals_ref = None
    if journals_on:
        journals_sheet_name = f"{journals_ref_number} Journals"[:31]
        # build_journals_sheet_formulas' own layout below write_title's
        # return row T: note line (T), header line (T+1), data starting at
        # T+2 - keep these in sync if that layout changes.
        journals_first_row = title_end_row(header_cells) + 2
        journals_last_row = journals_first_row + JOURNALS_DATA_ROWS - 1
        journals_ref = (journals_sheet_name, journals_first_row, journals_last_row)

    # raw-data sheets every formula-linked schedule below references, so the
    # workbook recalculates like a manually-built working paper rather than
    # holding Python-computed literals - see data_sheets.py / xlformulas.py
    refs = write_data_sheets(wb, data, journals_ref=journals_ref)

    variance_result = next((r for r in results if r.name == "Current vs comparative variance analysis"), None)
    if tb_on:
        if refs.tb_current is not None:
            place("tb_lead_schedule", lambda: build_tb_lead_schedule_formulas(wb, client_name, current_label, tb_ref, variance_result.detail if variance_result else pd.DataFrame(), refs, header_cells=header_cells, materiality=materiality, variance_pct_threshold=variance_pct_threshold))
        else:
            place("tb_lead_schedule", lambda: build_tb_lead_schedule(wb, client_name, current_label, tb_ref, variance_result.detail if variance_result else pd.DataFrame(), header_cells=header_cells))

    if etb_on and refs.tb_current is not None:
        place("etb", lambda: build_etb_sheet_formulas(wb, client_name, current_label, comparative_label, etb_ref, data["tb_current"], refs, header_cells=header_cells))

    if journals_on:
        place("journals", lambda: build_journals_sheet_formulas(wb, client_name, current_label, journals_ref_number, journals_first_row, journals_last_row, header_cells=header_cells))

    pl_sheet_name, pl_net_profit_cell = (None, None)
    if pl_on:
        pl_sheet_name, pl_net_profit_cell = place("profit_and_loss", lambda: build_pl_statement_sheet_formulas(wb, client_name, current_label, pl_ref, pl_statement, refs, header_cells=header_cells))
    if bs_on:
        place("balance_sheet", lambda: build_bs_statement_sheet_formulas(wb, client_name, current_label, bs_ref, bs_statement, refs, pl_sheet_name, pl_net_profit_cell, header_cells=header_cells))

    if ct_ref is not None:
        place("corporation_tax", lambda: build_corporation_tax_sheet_formulas(
            wb, client_name, current_label, ct_ref, ct_computation, pl_sheet_name, pl_net_profit_cell, header_cells=header_cells,
            tb_current=data.get("tb_current"), tb_comparative=data.get("tb_comparative"), nominal_current=data.get("nominal_current"),
        ))

    if fa_ref is not None:
        grouped_codes = group_fixed_asset_codes(data.get("tb_current"))
        if grouped_codes and refs.tb_current is not None:
            place("fixed_asset_category", lambda: build_fixed_asset_category_sheet_formulas(wb, client_name, current_label, fa_ref, fixed_asset_result, refs, grouped_codes, header_cells=header_cells, materiality=materiality))
        else:
            place("fixed_asset_category", lambda: build_recon_sheet(wb, client_name, current_label, fa_ref, f"{fa_ref} Fixed Assets", fixed_asset_result, header_cells=header_cells))

    if ar_ref is not None:
        if refs.fixed_asset_register is not None:
            place("fixed_asset_register", lambda: build_asset_register_sheet_formulas(wb, client_name, current_label, ar_ref, asset_register_result, refs, header_cells=header_cells, materiality=materiality))
        else:
            place("fixed_asset_register", lambda: build_asset_register_sheet(wb, client_name, current_label, ar_ref, asset_register_result, header_cells=header_cells))

    if cr_ref is not None:
        place("fixed_asset_register", lambda: build_closing_register_sheet(wb, client_name, current_label, cr_ref, asset_register_result.closing_register, header_cells=header_cells))

    for res in results:
        if res.name not in recon_refs:
            continue
        config_key, _ = RESULT_SCHEDULE_INFO.get(res.name, (res.name, res.name[:31]))
        r = recon_refs[res.name]
        sheet_title = recon_sheet_names[res.name]
        bank_accounts = None
        if res.name == "Bank reconciliation" and refs.tb_current is not None and data.get("tb_current") is not None:
            candidates = data["tb_current"][data["tb_current"]["account_type"].astype(str).str.lower() == "bank"]
            bank_accounts = candidates if not candidates.empty else None

        prepayments_accruals_on = (
            res.name == "Accruals & Prepayments schedule"
            and refs.tb_current is not None and data.get("tb_current") is not None
            and _find_prepayment_accrual_accounts(data["tb_current"])
        )

        if res.name == TB_TIEOUT_NAME and refs.tb_current is not None and data.get("tb_current") is not None:
            place(config_key, lambda r=r, res=res: build_tb_tieout_sheet_formulas(
                wb, client_name, current_label, r, data["tb_current"], res, refs, header_cells=header_cells,
            ))
        elif bank_accounts is not None:
            place(config_key, lambda r=r, res=res, bank_accounts=bank_accounts: build_bank_lead_schedule_formulas(
                wb, client_name, current_label, r, bank_accounts, res, refs, header_cells=header_cells,
            ))
        elif prepayments_accruals_on:
            place(config_key, lambda r=r: build_prepayments_accruals_sheet_formulas(
                wb, client_name, current_label, r, data["tb_current"], refs, header_cells=header_cells,
            ))
        else:
            place(config_key, lambda r=r, sheet_title=sheet_title, res=res: build_recon_sheet(wb, client_name, current_label, r, f"{r} {sheet_title}", res, header_cells=header_cells))

    if ca_on:
        for r in control_account_results:
            if refs.tb_current is not None:
                place("control_account_rollforward", lambda r=r: build_control_account_sheet_formulas(wb, client_name, current_label, ca_refs[r.account_code], r, refs, header_cells=header_cells))
            else:
                place("control_account_rollforward", lambda r=r: build_control_account_sheet(wb, client_name, current_label, ca_refs[r.account_code], r, header_cells=header_cells))

    # The formula-linked matrix sheet needs contra_code/contra_name/
    # contra_needs_review on the raw nominal activity - only present when
    # it came through xero_reports.parse_account_transactions' Xero-
    # native structural parse, never through the generic column-mapping
    # path (nominal_activity's canonical schema has no such fields - see
    # models.py). nominal_matrix.build_matrix already guards on exactly
    # this and returns "n/a" instead of crashing; the formula path needs
    # the same guard, or a non-Xero-native upload takes down the whole
    # workbook build the moment ANY nominal activity was provided at all
    # (found live: a generic-mapped GL crashed with a bare KeyError deep
    # in nominal_matrix._label_rows).
    nominal_current_raw = data.get("nominal_current")
    has_contra_detail = nominal_current_raw is not None and "contra_code" in nominal_current_raw.columns
    if mx_on:
        for r in matrix_results:
            if refs.nominal_current is not None and has_contra_detail:
                place("nominal_matrix", lambda r=r: build_matrix_sheet_formulas(wb, client_name, current_label, mx_refs[r.account_code], r, refs, nominal_current_raw, header_cells=header_cells))
            else:
                place("nominal_matrix", lambda r=r: build_matrix_sheet(wb, client_name, current_label, mx_refs[r.account_code], r, header_cells=header_cells))

    if dla_on:
        for _, dla_row in dla_accounts.iterrows():
            code = str(dla_row["account_code"])
            place("dla_activity", lambda code=code, name=dla_row["account_name"]: build_dla_activity_sheet_formulas(
                wb, client_name, current_label, dla_refs[code], code, name,
                data.get("tb_comparative"), data.get("nominal_current"), refs, header_cells=header_cells,
            ))

    if ncl_on and refs.tb_current is not None:
        place("non_current_liabilities", lambda: build_non_current_liabilities_sheet_formulas(
            wb, client_name, current_label, ncl_ref, ncl_accounts, refs, header_cells=header_cells,
        ))

    if stock_on and refs.tb_current is not None:
        place("stock", lambda: build_stock_sheet_formulas(
            wb, client_name, current_label, stock_ref, stock_accounts, refs, header_cells=header_cells,
        ))

    if interco_debtor_on and refs.aged_debtors is not None:
        place("interco_debtor", lambda: build_interco_sheet_formulas(
            wb, client_name, current_label, interco_debtor_ref, "INTERCO (DEBTOR)",
            interco_debtor_rows, "customer", refs.aged_debtors, header_cells=header_cells,
        ))

    if interco_creditor_on and refs.aged_creditors is not None:
        place("interco_creditor", lambda: build_interco_sheet_formulas(
            wb, client_name, current_label, interco_creditor_ref, "INTERCO (CREDITOR)",
            interco_creditor_rows, "supplier", refs.aged_creditors, header_cells=header_cells,
        ))

    if cl_on:
        place("compliance_checklist", lambda: build_compliance_checklist_sheet(wb, client_name, current_label, cl_ref, header_cells=header_cells))

    if pf_on:
        place("points_forward", lambda: build_points_forward_sheet(wb, client_name, current_label, pf_ref, header_cells=header_cells))

    # Nearly every schedule here is a live formula (SUMPRODUCT/SUM against
    # the DATA_* sheets), and openpyxl never computes them - it writes the
    # formula text with no cached result. Without this flag, some Excel
    # installs (and most non-Excel viewers) display those cells as blank
    # until a manual recalculation, which reads as "the download is empty."
    # This tells Excel to fully recalculate on open regardless of any
    # (missing) cached value.
    wb.calculation.fullCalcOnLoad = True

    return wb


def build_workbook(
    client_name: str,
    current_label: str,
    comparative_label: str,
    data: dict,
    results: list[ReconResult],
    control_account_results: list[ControlAccountResult] | None = None,
    matrix_results: list[MatrixResult] | None = None,
    ct_computation: CTComputation | None = None,
    fixed_asset_result: FixedAssetResult | None = None,
    asset_register_result: AssetRegisterResult | None = None,
    header_cells: dict | None = None,
    materiality: float = MATERIALITY_AMOUNT,
    variance_pct_threshold: float = VARIANCE_PCT_THRESHOLD,
) -> Workbook:
    """Builds the working paper pack in this system's own generic layout -
    a fresh workbook, sequential numbering from 1, everything enabled, the
    house-style A1/A2/A3 header convention unless header_cells overrides it.
    See build_workbook_into_template for generating into a practice's real
    uploaded template instead."""
    wb = Workbook()
    wb.active.title = "Index"
    return _generate_schedules(
        wb, _RefCounter(), wb.active,
        client_name, current_label, comparative_label, data, results,
        control_account_results or [], matrix_results or [],
        ct_computation, fixed_asset_result, asset_register_result,
        header_cells=header_cells, materiality=materiality, variance_pct_threshold=variance_pct_threshold,
    )


def build_workbook_into_template(
    template_source: str | Path | bytes,
    template_config: dict,
    client_name: str,
    current_label: str,
    comparative_label: str,
    data: dict,
    results: list[ReconResult],
    control_account_results: list[ControlAccountResult] | None = None,
    matrix_results: list[MatrixResult] | None = None,
    ct_computation: CTComputation | None = None,
    fixed_asset_result: FixedAssetResult | None = None,
    asset_register_result: AssetRegisterResult | None = None,
    materiality: float | None = None,
    variance_pct_threshold: float | None = None,
) -> Workbook:
    """Same schedules as build_workbook, generated into a copy of a
    practice's real uploaded template file instead of a fresh workbook -
    which schedules get generated, where each one is inserted relative to
    the template's own sheets, where numbering starts, and which cells the
    CLIENT NAME/PERIOD/SCHEDULE TITLE header block lands in on every
    generated sheet, are all driven by the template's customisation config
    (storage.DEFAULT_TEMPLATE_CONFIG documents every key) - real templates
    studied against this system use at least three different header-cell
    conventions (a simple A1/A2/A3 block; a "Client"/"Year End"/"Subject"
    labelled row layout with a separate Ref cell; a "Name of company:"/
    "Start period:"/"End period:" key-value block), so this can't be
    hardcoded the way the generic layout's A1/A2/A3 default is.

    The template's own sheets are never modified or overwritten - every
    generated schedule is a brand new sheet (openpyxl auto-suffixes a name
    that collides with one already in the template, e.g. "Index" ->
    "Index1", rather than erroring or overwriting), positioned via
    insert_after_sheet and otherwise left wherever it's created.

    materiality/variance_pct_threshold default to the template's own
    "materiality" config block (default_amount/variance_pct_threshold - see
    storage.DEFAULT_TEMPLATE_CONFIG) when not passed explicitly by the
    caller, so a practice's chosen materiality reaches every schedule's
    flagging - both the Python-computed status in `results` (materiality
    should already have been threaded through whatever produced those
    upstream, e.g. recon.run_all_recons) and the live Excel formulas this
    function itself writes (the TB Lead Schedule variance flag, the fixed
    asset category diff highlight).
    """
    # template_source is bytes once templates live in Postgres rather than
    # on disk (a local path wouldn't survive between serverless
    # invocations) - openpyxl reads a file-like object just as happily as
    # a path, so wrap bytes in BytesIO rather than requiring a real file
    source = io.BytesIO(template_source) if isinstance(template_source, (bytes, bytearray)) else template_source
    wb = openpyxl.load_workbook(source)
    schedules_cfg = template_config.get("schedules", {})
    numbering_cfg = template_config.get("numbering", {})
    header_cells = template_config.get("header_cells")
    materiality_cfg = template_config.get("materiality", {})
    if materiality is None:
        materiality = float(materiality_cfg.get("default_amount", MATERIALITY_AMOUNT))
    if variance_pct_threshold is None:
        variance_pct_threshold = float(materiality_cfg.get("variance_pct_threshold", VARIANCE_PCT_THRESHOLD))

    def enabled(key: str) -> bool:
        return schedules_cfg.get(key, {}).get("enabled", True)

    def reposition(sheet_name: str, key: str):
        target = schedules_cfg.get(key, {}).get("insert_after_sheet")
        if not target or target not in wb.sheetnames:
            return
        target_idx = wb.sheetnames.index(target)
        current_idx = wb.sheetnames.index(sheet_name)
        wb.move_sheet(sheet_name, offset=(target_idx + 1) - current_idx)

    def place(key: str, call):
        before = list(wb.sheetnames)
        result = call()
        new_names = [n for n in wb.sheetnames if n not in before]
        if new_names:
            reposition(new_names[-1], key)
        return result

    index_ws = wb.create_sheet("Index")
    index_target = schedules_cfg.get("index", {}).get("insert_after_sheet")
    if index_target and index_target in wb.sheetnames:
        reposition(index_ws.title, "index")
    else:
        # no configured position: the index goes first, ahead of every one
        # of the template's own sheets (never destructive - this only
        # shifts the template's existing sheets later, it can't drop them)
        current_idx = wb.sheetnames.index(index_ws.title)
        wb.move_sheet(index_ws.title, offset=-current_idx)

    ref = _RefCounter(start=int(numbering_cfg.get("start_at", 1)))
    return _generate_schedules(
        wb, ref, index_ws,
        client_name, current_label, comparative_label, data, results,
        control_account_results or [], matrix_results or [],
        ct_computation, fixed_asset_result, asset_register_result,
        enabled=enabled, place=place, header_cells=header_cells,
        materiality=materiality, variance_pct_threshold=variance_pct_threshold,
    )
