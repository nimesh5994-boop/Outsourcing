"""Balance sheet note schedules built from the trial balance plus journals: bank, directors' loan activity, creditors over one year, stock, intercompany, prepayments and accruals."""
import pandas as pd
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.worksheet.worksheet import Worksheet
from app.reconciliation.accruals_prepayments import _find_accounts as _find_prepayment_accrual_accounts
from app.review.compliance_checks import LOAN_REMINDERS, _LOAN_PATTERNS
from app.workbook.data_sheets import DataRefs
from app.core.results import ReconResult
from app.workbook.xlformulas import quote, sumifs_exact

from app.workbook.layout import write_title
from app.workbook.styles import AMBER, BOLD, BORDER, CURRENCY_FMT, autosize, status_fill, status_font, style_header_row

BANK_LEAD_HEADERS = ["Account Code", "Account Name", "Draft (per Xero PTB)", "Adjustment", "Total (per WP)",
                     "Comparative", "Statement Closing Balance", "Variance vs Statement"]


def build_bank_lead_schedule_formulas(
    wb: Workbook, client_name: str, current_label: str, ref: str,
    bank_accounts: pd.DataFrame, bank_result: ReconResult, refs: DataRefs,
    header_cells: dict | None = None,
) -> Worksheet:
    """One row per bank-type account in the current TB - Xero's own
    "Account Transactions" export structurally never includes these (same
    reasoning as tb_tieout.py's own bank exclusion), so there's no
    nominal-ledger movement to roll forward the way control_account_sheet
    does for a real control account; this is a straight build-up instead,
    the same Draft + Adjustment = Total shape every balance-sheet note
    schedule in a real working paper uses. Draft is the account's raw
    current-TB balance (debit-credit, unadjusted); Adjustment is that
    code's own net effect on the Journals sheet - the one place a
    correcting entry is posted, same as everywhere else in this workbook;
    Total is the two added together (matching DATA_TB_Current's own
    adjusted balance); Comparative is the prior year's raw balance.

    Where a Bank Closing Statement was uploaded and matched to this
    account (see recon.bank_reconciliation - name-matched, exact then
    fuzzy-if-unique), its statement balance and variance are shown
    alongside: Python-computed once at generation time, the same
    already-computed cross-check simply displayed here rather than
    silently sitting on a separate, disconnected sheet."""
    sheet_name = f"{ref} Bank"[:31]
    ws = wb.create_sheet(sheet_name)
    row = write_title(ws, client_name, current_label, "BANK AND CASH", ref, header_cells=header_cells)

    status_cell = ws.cell(row=row, column=1, value=f"Status: {bank_result.status.upper()} - {bank_result.message}")
    status_cell.font = status_font(bank_result.status)
    status_cell.fill = status_fill(bank_result.status)
    status_cell.alignment = Alignment(wrap_text=True)
    ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=len(BANK_LEAD_HEADERS))
    ws.row_dimensions[row].height = 30
    row += 2

    header_row = row
    for j, h in enumerate(BANK_LEAD_HEADERS):
        ws.cell(row=header_row, column=1 + j, value=h)
    style_header_row(ws, header_row, len(BANK_LEAD_HEADERS))
    data_start_row = header_row + 1

    statement_by_name = {}
    if bank_result.detail is not None and not bank_result.detail.empty:
        for _, srow in bank_result.detail.iterrows():
            statement_by_name[str(srow["Bank account"]).strip().lower()] = srow

    tb_col = refs.tb_current.columns
    tb_sheet = refs.tb_current.sheet_name
    tb_code_range = refs.tb_current.col_range("account_code")

    for i in range(len(bank_accounts)):
        r = data_start_row + i
        code = str(bank_accounts.iloc[i]["account_code"])
        name = str(bank_accounts.iloc[i]["account_name"])

        ws.cell(row=r, column=1, value=code).border = BORDER
        ws.cell(row=r, column=2, value=name).border = BORDER

        debit_sum = sumifs_exact(refs.tb_current.col_range("debit"), (tb_code_range, quote(code)))
        credit_sum = sumifs_exact(refs.tb_current.col_range("credit"), (tb_code_range, quote(code)))
        draft_formula = f"={debit_sum[1:]}-{credit_sum[1:]}"
        ws.cell(row=r, column=3, value=draft_formula).number_format = CURRENCY_FMT

        adjustment_formula = refs.journals.net_effect_formula(code) if refs.journals is not None else "=0"
        ws.cell(row=r, column=4, value=adjustment_formula).number_format = CURRENCY_FMT

        ws.cell(row=r, column=5, value=f"=C{r}+D{r}").number_format = CURRENCY_FMT

        if refs.tb_comparative is not None:
            comparative_formula = sumifs_exact(refs.tb_comparative.col_range("balance"), (refs.tb_comparative.col_range("account_code"), quote(code)))
        else:
            comparative_formula = "=0"
        ws.cell(row=r, column=6, value=comparative_formula).number_format = CURRENCY_FMT

        matched = statement_by_name.get(name.strip().lower())
        if matched is not None:
            stmt_cell = ws.cell(row=r, column=7, value=float(matched["Statement closing balance"]))
            stmt_cell.number_format = CURRENCY_FMT
            var_cell = ws.cell(row=r, column=8, value=float(matched["Unreconciled variance"]))
            var_cell.number_format = CURRENCY_FMT
            if abs(matched["Unreconciled variance"]) > 0.01:
                var_cell.fill = PatternFill("solid", fgColor=AMBER)
        else:
            ws.cell(row=r, column=7, value="No statement uploaded")

        for col in range(1, len(BANK_LEAD_HEADERS) + 1):
            ws.cell(row=r, column=col).border = BORDER

    autosize(ws, pd.DataFrame(columns=BANK_LEAD_HEADERS))
    ws.freeze_panes = f"A{data_start_row}"
    return ws


DLA_ACTIVITY_HEADERS = ["Date", "Source", "Contact", "Description", "Debit", "Credit", "Balance"]


def build_dla_activity_sheet_formulas(
    wb: Workbook, client_name: str, current_label: str, ref: str,
    account_code: str, account_name: str,
    tb_comparative: pd.DataFrame | None, nominal_current: pd.DataFrame | None,
    refs: DataRefs, header_cells: dict | None = None,
) -> Worksheet:
    """A running-balance ledger for one Directors' Loan/Current Account -
    every posting for the year, in date order, with a live running
    balance - the transaction-by-transaction detail a DLA schedule
    actually needs (this is typically the one account a preparer reviews
    line by line, since it drives the S455/close-company points
    compliance_checks.directors_loan_account_review already flags),
    rather than just the aggregate movement Control Accounts already
    shows for every other balance-sheet account.

    Date/Source/Contact/Description/Debit/Credit are Python-computed
    literals (this needs the individual postings in date order, not an
    aggregate a SUMPRODUCT can give) but the running Balance column is a
    live formula, so editing a figure by hand still recalculates
    correctly. Ends with the ledger's own closing balance checked against
    DATA_TB_Current for the same code - should be nil if every posting
    for the year is genuinely accounted for here."""
    sheet_name = f"{ref} DLA Activity"[:31]
    ws = wb.create_sheet(sheet_name)
    row = write_title(ws, client_name, current_label, f"DIRECTORS' LOAN ACCOUNT ACTIVITY ({account_name})", ref, header_cells=header_cells)
    row += 1

    header_row = row
    for j, h in enumerate(DLA_ACTIVITY_HEADERS):
        ws.cell(row=header_row, column=1 + j, value=h)
    style_header_row(ws, header_row, len(DLA_ACTIVITY_HEADERS))
    data_start_row = header_row + 1

    opening_row = data_start_row
    ws.cell(row=opening_row, column=4, value="Opening balance").border = BORDER
    if tb_comparative is not None and refs.tb_comparative is not None:
        opening_formula = sumifs_exact(refs.tb_comparative.col_range("balance"), (refs.tb_comparative.col_range("account_code"), quote(account_code)))
    else:
        opening_formula = "=0"
    opening_cell = ws.cell(row=opening_row, column=7, value=opening_formula)
    opening_cell.number_format = CURRENCY_FMT
    for c in range(1, len(DLA_ACTIVITY_HEADERS) + 1):
        ws.cell(row=opening_row, column=c).border = BORDER

    movement = pd.DataFrame()
    if nominal_current is not None and not nominal_current.empty:
        movement = nominal_current[nominal_current["account_code"].astype(str) == account_code].copy()
        if not movement.empty:
            movement["date"] = pd.to_datetime(movement["date"], errors="coerce")
            movement = movement.sort_values("date")

    prev_row = opening_row
    r = opening_row + 1
    for _, txn in movement.iterrows():
        date_val = txn["date"].date() if pd.notna(txn["date"]) else None
        ws.cell(row=r, column=1, value=date_val).border = BORDER
        ws.cell(row=r, column=2, value=str(txn.get("source_type", "") or "")).border = BORDER
        ws.cell(row=r, column=3, value=str(txn.get("contact", "") or "")).border = BORDER
        ws.cell(row=r, column=4, value=str(txn.get("description", "") or "")).border = BORDER
        debit_cell = ws.cell(row=r, column=5, value=float(txn.get("debit", 0.0) or 0.0))
        debit_cell.number_format = CURRENCY_FMT
        debit_cell.border = BORDER
        credit_cell = ws.cell(row=r, column=6, value=float(txn.get("credit", 0.0) or 0.0))
        credit_cell.number_format = CURRENCY_FMT
        credit_cell.border = BORDER
        balance_cell = ws.cell(row=r, column=7, value=f"=G{prev_row}+E{r}-F{r}")
        balance_cell.number_format = CURRENCY_FMT
        balance_cell.border = BORDER
        prev_row = r
        r += 1

    closing_row = r
    ws.cell(row=closing_row, column=4, value="Closing balance per this ledger").font = BOLD
    closing_cell = ws.cell(row=closing_row, column=7, value=f"=G{prev_row}")
    closing_cell.number_format = CURRENCY_FMT
    closing_cell.font = BOLD
    r += 1

    tb_row = r
    ws.cell(row=tb_row, column=4, value="Balance per current TB").font = Font(italic=True, color="595959")
    if refs.tb_current is not None:
        tb_formula = sumifs_exact(refs.tb_current.col_range("balance"), (refs.tb_current.col_range("account_code"), quote(account_code)))
    else:
        tb_formula = "=0"
    tb_cell = ws.cell(row=tb_row, column=7, value=tb_formula)
    tb_cell.number_format = CURRENCY_FMT
    r += 1

    diff_row = r
    ws.cell(row=diff_row, column=4, value="Diff (should be nil)").font = Font(italic=True, color="595959")
    diff_cell = ws.cell(row=diff_row, column=7, value=f"=G{closing_row}-G{tb_row}")
    diff_cell.number_format = CURRENCY_FMT

    autosize(ws, pd.DataFrame(columns=DLA_ACTIVITY_HEADERS))
    ws.freeze_panes = f"A{data_start_row}"
    return ws


NON_CURRENT_LIABILITY_HEADERS = ["Account Code", "Account Name", "Draft (per Xero PTB)", "Adjustment",
                                  "Total (per WP)", "Comparative", "Reminder"]


def build_non_current_liabilities_sheet_formulas(
    wb: Workbook, client_name: str, current_label: str, ref: str,
    accounts: pd.DataFrame, refs: DataRefs, header_cells: dict | None = None,
) -> Worksheet:
    """Creditors: amounts falling due after more than one year - every
    account the current TB itself types Non-current Liability, whatever
    a client's own chart of accounts happens to call it, not just the
    ones matching a recognised name (Bounce Back Loan / Hire Purchase /
    Bank Loan / CBILS - compliance_checks.loan_facility_review's own
    presence-detection check still runs separately and flags those by
    name, but a genuinely different-named long-term creditor - a
    directors' loan classified long-term, a deferred consideration
    balance, anything else - previously got no schedule here at all).
    Same Draft + Adjustment = Total build-up as every other balance-sheet
    note schedule in this workbook (see build_bank_lead_schedule_formulas);
    a matched account still gets its compliance reminder shown alongside,
    reusing compliance_checks.LOAN_REMINDERS' own wording rather than a
    second copy of it drifting out of sync."""
    sheet_name = f"{ref} Creditors gt 1yr"[:31]
    ws = wb.create_sheet(sheet_name)
    row = write_title(ws, client_name, current_label, "CREDITORS: AMOUNTS FALLING DUE AFTER MORE THAN ONE YEAR", ref, header_cells=header_cells)
    row += 1

    header_row = row
    for j, h in enumerate(NON_CURRENT_LIABILITY_HEADERS):
        ws.cell(row=header_row, column=1 + j, value=h)
    style_header_row(ws, header_row, len(NON_CURRENT_LIABILITY_HEADERS))
    data_start_row = header_row + 1

    tb_code_range = refs.tb_current.col_range("account_code")

    for i in range(len(accounts)):
        r = data_start_row + i
        code = str(accounts.iloc[i]["account_code"])
        name = str(accounts.iloc[i]["account_name"])

        ws.cell(row=r, column=1, value=code).border = BORDER
        ws.cell(row=r, column=2, value=name).border = BORDER

        debit_sum = sumifs_exact(refs.tb_current.col_range("debit"), (tb_code_range, quote(code)))
        credit_sum = sumifs_exact(refs.tb_current.col_range("credit"), (tb_code_range, quote(code)))
        draft_formula = f"={debit_sum[1:]}-{credit_sum[1:]}"
        ws.cell(row=r, column=3, value=draft_formula).number_format = CURRENCY_FMT

        adjustment_formula = refs.journals.net_effect_formula(code) if refs.journals is not None else "=0"
        ws.cell(row=r, column=4, value=adjustment_formula).number_format = CURRENCY_FMT

        ws.cell(row=r, column=5, value=f"=C{r}+D{r}").number_format = CURRENCY_FMT

        if refs.tb_comparative is not None:
            comparative_formula = sumifs_exact(refs.tb_comparative.col_range("balance"), (refs.tb_comparative.col_range("account_code"), quote(code)))
        else:
            comparative_formula = "=0"
        ws.cell(row=r, column=6, value=comparative_formula).number_format = CURRENCY_FMT

        reminder = ""
        for label, pattern in _LOAN_PATTERNS.items():
            if pattern.search(name):
                reminder = LOAN_REMINDERS[label]
                break
        reminder_cell = ws.cell(row=r, column=7, value=reminder)
        reminder_cell.alignment = Alignment(wrap_text=True)

        for col in range(1, len(NON_CURRENT_LIABILITY_HEADERS) + 1):
            ws.cell(row=r, column=col).border = BORDER

    autosize(ws, pd.DataFrame(columns=NON_CURRENT_LIABILITY_HEADERS))
    ws.column_dimensions["G"].width = 50
    ws.freeze_panes = f"A{data_start_row}"
    return ws


STOCK_HEADERS = ["Account Code", "Account Name", "Draft (per Xero PTB)", "Adjustment", "Total (per WP)", "Comparative"]


def build_stock_sheet_formulas(
    wb: Workbook, client_name: str, current_label: str, ref: str,
    accounts: pd.DataFrame, refs: DataRefs, header_cells: dict | None = None,
) -> Worksheet:
    """Stock/Inventory/WIP - every account the current TB types Inventory,
    or whose name reads as stock (_find_stock_accounts, shared with
    compliance_checks.stock_review's own presence-detection check). Same
    Draft + Adjustment = Total build-up as every other balance-sheet note
    schedule here (see build_bank_lead_schedule_formulas); the split into
    raw materials/WIP/finished goods a real firm template shows isn't
    derivable from a TB balance alone - that stays a manual breakdown once
    printed, this schedule gets the total right and ties it to the TB."""
    sheet_name = f"{ref} Stock"[:31]
    ws = wb.create_sheet(sheet_name)
    row = write_title(ws, client_name, current_label, "STOCK", ref, header_cells=header_cells)
    row += 1

    header_row = row
    for j, h in enumerate(STOCK_HEADERS):
        ws.cell(row=header_row, column=1 + j, value=h)
    style_header_row(ws, header_row, len(STOCK_HEADERS))
    data_start_row = header_row + 1

    tb_code_range = refs.tb_current.col_range("account_code")

    for i in range(len(accounts)):
        r = data_start_row + i
        code = str(accounts.iloc[i]["account_code"])
        name = str(accounts.iloc[i]["account_name"])

        ws.cell(row=r, column=1, value=code).border = BORDER
        ws.cell(row=r, column=2, value=name).border = BORDER

        debit_sum = sumifs_exact(refs.tb_current.col_range("debit"), (tb_code_range, quote(code)))
        credit_sum = sumifs_exact(refs.tb_current.col_range("credit"), (tb_code_range, quote(code)))
        draft_formula = f"={debit_sum[1:]}-{credit_sum[1:]}"
        ws.cell(row=r, column=3, value=draft_formula).number_format = CURRENCY_FMT

        adjustment_formula = refs.journals.net_effect_formula(code) if refs.journals is not None else "=0"
        ws.cell(row=r, column=4, value=adjustment_formula).number_format = CURRENCY_FMT

        ws.cell(row=r, column=5, value=f"=C{r}+D{r}").number_format = CURRENCY_FMT

        if refs.tb_comparative is not None:
            comparative_formula = sumifs_exact(refs.tb_comparative.col_range("balance"), (refs.tb_comparative.col_range("account_code"), quote(code)))
        else:
            comparative_formula = "=0"
        ws.cell(row=r, column=6, value=comparative_formula).number_format = CURRENCY_FMT

        for col in range(1, len(STOCK_HEADERS) + 1):
            ws.cell(row=r, column=col).border = BORDER

    autosize(ws, pd.DataFrame(columns=STOCK_HEADERS))
    ws.freeze_panes = f"A{data_start_row}"
    return ws


INTERCO_HEADERS = ["Contact", "Total (per Aged Report)"]


def build_interco_sheet_formulas(
    wb: Workbook, client_name: str, current_label: str, ref: str, title: str,
    rows: pd.DataFrame, party_field: str, aged_refs, header_cells: dict | None = None,
) -> Worksheet:
    """One row per Aged Debtors/Creditors contact the client has flagged
    as a related party (see interco.find_interco_rows) - Total is a live
    SUMIFS-equivalent pull of that exact contact's own Total from the
    aged report DATA sheet, not a second copy of the figure. No
    Adjustment/Comparative columns: an aged report is a point-in-time
    listing, not a TB account with its own Journals-sheet adjustment, and
    this system doesn't carry a comparative aged report (see the
    Aged Debtors/Creditors upload checklist's own note on that)."""
    sheet_name = f"{ref} Interco ({'Debtor' if party_field == 'customer' else 'Creditor'})"[:31]
    ws = wb.create_sheet(sheet_name)
    row = write_title(ws, client_name, current_label, title, ref, header_cells=header_cells)
    row += 1

    header_row = row
    for j, h in enumerate(INTERCO_HEADERS):
        ws.cell(row=header_row, column=1 + j, value=h)
    style_header_row(ws, header_row, len(INTERCO_HEADERS))
    data_start_row = header_row + 1

    party_range = aged_refs.col_range(party_field)
    total_range = aged_refs.col_range("total")

    for i in range(len(rows)):
        r = data_start_row + i
        name = str(rows.iloc[i][party_field])
        ws.cell(row=r, column=1, value=name).border = BORDER

        total_formula = sumifs_exact(total_range, (party_range, quote(name)))
        ws.cell(row=r, column=2, value=total_formula).number_format = CURRENCY_FMT
        ws.cell(row=r, column=2).border = BORDER

    autosize(ws, pd.DataFrame(columns=INTERCO_HEADERS))
    ws.freeze_panes = f"A{data_start_row}"
    return ws


PREPAYMENTS_ACCRUALS_HEADERS = ["Type", "Account Code", "Account Name", "Draft (per Xero PTB)", "Adjustment",
                                "Total (per WP)", "Comparative"]


def build_prepayments_accruals_sheet_formulas(
    wb: Workbook, client_name: str, current_label: str, ref: str,
    tb_current: pd.DataFrame, refs: DataRefs, header_cells: dict | None = None,
) -> Worksheet:
    """Prepayments and accrued income, one row per line item - not a
    single aggregate total, the same individual-account listing every
    other balance-sheet note schedule in this workbook now uses (see
    build_bank_lead_schedule_formulas). Reuses accruals_prepayments.
    _find_accounts for detection (Xero's own "Prepayment" account type,
    plus Current Liability accounts whose name reads as an accrual) -
    the same two categories accruals_prepayments.build_schedule already
    identifies, not a second copy of that logic. Same Draft + Adjustment
    = Total build-up as every other schedule here - the account's raw
    current-TB balance, plus that code's own net effect on the Journals
    sheet, replacing the movement-vs-TB tie-out the plain version of this
    check still runs independently (recon result "Accruals & Prepayments
    schedule" - unchanged, still available for its own review status)."""
    sheet_name = f"{ref} Prepayments"[:31]
    ws = wb.create_sheet(sheet_name)
    row = write_title(ws, client_name, current_label, "PREPAYMENTS AND ACCRUED INCOME", ref, header_cells=header_cells)
    row += 1

    header_row = row
    for j, h in enumerate(PREPAYMENTS_ACCRUALS_HEADERS):
        ws.cell(row=header_row, column=1 + j, value=h)
    style_header_row(ws, header_row, len(PREPAYMENTS_ACCRUALS_HEADERS))
    data_start_row = header_row + 1

    accounts = _find_prepayment_accrual_accounts(tb_current)
    tb_code_range = refs.tb_current.col_range("account_code")

    for i, (code, name, kind) in enumerate(accounts):
        r = data_start_row + i
        ws.cell(row=r, column=1, value=kind).border = BORDER
        ws.cell(row=r, column=2, value=code).border = BORDER
        ws.cell(row=r, column=3, value=name).border = BORDER

        debit_sum = sumifs_exact(refs.tb_current.col_range("debit"), (tb_code_range, quote(code)))
        credit_sum = sumifs_exact(refs.tb_current.col_range("credit"), (tb_code_range, quote(code)))
        draft_formula = f"={debit_sum[1:]}-{credit_sum[1:]}"
        ws.cell(row=r, column=4, value=draft_formula).number_format = CURRENCY_FMT

        adjustment_formula = refs.journals.net_effect_formula(code) if refs.journals is not None else "=0"
        ws.cell(row=r, column=5, value=adjustment_formula).number_format = CURRENCY_FMT

        ws.cell(row=r, column=6, value=f"=D{r}+E{r}").number_format = CURRENCY_FMT

        if refs.tb_comparative is not None:
            comparative_formula = sumifs_exact(refs.tb_comparative.col_range("balance"), (refs.tb_comparative.col_range("account_code"), quote(code)))
        else:
            comparative_formula = "=0"
        ws.cell(row=r, column=7, value=comparative_formula).number_format = CURRENCY_FMT

        for col in range(1, len(PREPAYMENTS_ACCRUALS_HEADERS) + 1):
            ws.cell(row=r, column=col).border = BORDER

    autosize(ws, pd.DataFrame(columns=PREPAYMENTS_ACCRUALS_HEADERS))
    ws.freeze_panes = f"A{data_start_row}"
    return ws
