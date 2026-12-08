"""Builds the final Excel working paper pack from canonical data + recon
results, in the house style observed in the firm's real working paper files:
a CLIENT NAME / PERIOD / SCHEDULE TITLE header block on every sheet, and a
numbered index of schedules with their status and any queries raised.
"""
import io
from datetime import datetime
from pathlib import Path

import openpyxl
import pandas as pd
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.utils.cell import coordinate_from_string
from openpyxl.worksheet.worksheet import Worksheet

from app.reconciliation.accruals_prepayments import _find_accounts as _find_prepayment_accrual_accounts
from app.review.compliance_checks import (
    LOAN_REMINDERS,
    _DLA_PATTERN,
    _LOAN_PATTERNS,
    _find_accounts,
    _find_stock_accounts,
)
from app.reconciliation.control_accounts import (
    ControlAccountResult,
    build_rollforward as build_control_account_rollforward,
)
from app.tax.corporation_tax import CTComputation, find_tax_provision_account
from app.workbook.data_sheets import DataRefs, with_row_ids, write_data_sheets
from app.reconciliation.interco import find_interco_rows
from app.core.financial_statements import (
    _BS_CURRENT_ASSETS,
    _BS_CURRENT_LIABILITIES,
    _BS_EQUITY,
    _BS_FIXED_ASSETS,
    _BS_LONG_TERM_LIABILITIES,
    _PL_DIRECT_COSTS,
    _PL_TURNOVER,
    StatementResult,
    build_bs_statement,
    build_pl_statement,
)
from app.reconciliation.fixed_assets import (
    STRAIGHT_LINE,
    AssetRegisterResult,
    FixedAssetResult,
    group_fixed_asset_codes,
)
from app.reconciliation.nominal_matrix import MatrixResult, build_matrix_row_groups
from app.reconciliation.recon import MATERIALITY_AMOUNT, VARIANCE_PCT_THRESHOLD, ReconResult
from app.reconciliation.tb_tieout import NAME as TB_TIEOUT_NAME
from app.ingest.xero_reports import PL_ACCOUNT_TYPES
from app.workbook.xlformulas import cell_ref, literal, quote, sum_of_values, sumifs_exact

NAVY = "1F3864"
GREEN = "C6EFCE"
GREEN_TEXT = "006100"
AMBER = "FFEB9C"
AMBER_TEXT = "9C6500"
RED = "FFC7CE"
RED_TEXT = "9C0006"
GREY = "F2F2F2"

HEADER_FONT = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
HEADER_FILL = PatternFill("solid", fgColor=NAVY)
CLIENT_FONT = Font(name="Calibri", size=13, bold=True, color=NAVY)
PERIOD_FONT = Font(name="Calibri", size=11, color="595959")
SCHEDULE_FONT = Font(name="Calibri", size=12, bold=True, color="000000")
SUBTITLE_FONT = Font(name="Calibri", size=11, italic=True, color="595959")
BOLD = Font(name="Calibri", size=11, bold=True)
THIN = Side(style="thin", color="BFBFBF")
BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
CURRENCY_FMT = '#,##0.00;[RED](#,##0.00)'


def _style_header_row(ws: Worksheet, row: int, ncols: int):
    for c in range(1, ncols + 1):
        cell = ws.cell(row=row, column=c)
        cell.font = HEADER_FONT
        cell.fill = HEADER_FILL
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = BORDER


def _column_widths(df: pd.DataFrame) -> list[int]:
    widths = []
    for col in df.columns:
        content_max = int(df[col].astype(str).str.len().max()) if len(df) else 0
        width = max(content_max, len(str(col))) + 2
        widths.append(max(12, min(60, width)))
    return widths


def _autosize(ws: Worksheet, df: pd.DataFrame, start_col: int = 1):
    for i, width in enumerate(_column_widths(df)):
        ws.column_dimensions[get_column_letter(start_col + i)].width = width


DEFAULT_HEADER_CELLS = {"client_name_cell": "A1", "period_cell": "A2", "schedule_title_cell": "A3"}


def _title_end_row(header_cells: dict | None = None) -> int:
    """The first free row below the CLIENT NAME / PERIOD / SCHEDULE TITLE
    header block _write_title writes - computed from whichever of the
    three configured cells sits lowest, same as _write_title itself
    returns, but callable before that sheet exists. Needed so
    write_data_sheets can pre-compute exactly where the TB Tie-Out
    sheet's Adjustment column will land (a fixed row per this job's
    header_cells convention, decided once up front) and bake a formula
    reference to it into DATA_TB_Current before that sheet is built."""
    cells = header_cells or DEFAULT_HEADER_CELLS
    client_cell = cells.get("client_name_cell") or DEFAULT_HEADER_CELLS["client_name_cell"]
    period_cell = cells.get("period_cell") or DEFAULT_HEADER_CELLS["period_cell"]
    title_cell = cells.get("schedule_title_cell") or DEFAULT_HEADER_CELLS["schedule_title_cell"]
    return max(coordinate_from_string(c)[1] for c in (client_cell, period_cell, title_cell)) + 2


def _write_title(
    ws: Worksheet, client_name: str, period_label: str, schedule_title: str, ref: str = "",
    header_cells: dict | None = None,
) -> int:
    """House-style header block: CLIENT NAME / PERIOD / SCHEDULE TITLE,
    written into whichever cells a template's config specifies
    (storage.DEFAULT_TEMPLATE_CONFIG's header_cells) - defaults to A1/A2/A3
    (the generic-layout convention) when no template config applies.
    Returns the first free row below the header block - see
    _title_end_row, which does the same calculation without writing
    anything, for callers that need to know this before the sheet exists."""
    cells = header_cells or DEFAULT_HEADER_CELLS
    client_cell = cells.get("client_name_cell") or DEFAULT_HEADER_CELLS["client_name_cell"]
    period_cell = cells.get("period_cell") or DEFAULT_HEADER_CELLS["period_cell"]
    title_cell = cells.get("schedule_title_cell") or DEFAULT_HEADER_CELLS["schedule_title_cell"]

    ws[client_cell] = client_name.upper()
    ws[client_cell].font = CLIENT_FONT
    ws[period_cell] = period_label.upper()
    ws[period_cell].font = PERIOD_FONT
    ws[title_cell] = f"{ref + '  ' if ref else ''}{schedule_title}"
    ws[title_cell].font = SCHEDULE_FONT

    return _title_end_row(header_cells)


def _status_fill(status: str) -> PatternFill:
    return {
        "ok": PatternFill("solid", fgColor=GREEN),
        "review": PatternFill("solid", fgColor=AMBER),
        "error": PatternFill("solid", fgColor=RED),
        "n/a": PatternFill("solid", fgColor=GREY),
    }.get(status, PatternFill("solid", fgColor=GREY))


def _status_font(status: str) -> Font:
    color = {"ok": GREEN_TEXT, "review": AMBER_TEXT, "error": RED_TEXT, "n/a": "595959"}.get(status, "000000")
    return Font(bold=True, color=color)


def _write_dataframe(ws: Worksheet, df: pd.DataFrame, start_row: int, start_col: int = 1) -> int:
    """Writes header + rows starting at start_row, returns the next free row.
    Columns are sized to their content (capped at 60 - wider than that reads
    worse than wrapping), and any cell whose text still doesn't fit is
    wrapped with the row height grown to fit rather than left to truncate."""
    widths = _column_widths(df)
    for i, width in enumerate(widths):
        ws.column_dimensions[get_column_letter(start_col + i)].width = width

    for j, col in enumerate(df.columns):
        ws.cell(row=start_row, column=start_col + j, value=str(col))
    _style_header_row(ws, start_row, len(df.columns))

    r = start_row + 1
    for _, row in df.iterrows():
        max_lines = 1
        for j, col in enumerate(df.columns):
            val = row[col]
            if isinstance(val, pd.Timestamp):
                val = val.date() if not pd.isna(val) else ""
            cell = ws.cell(row=r, column=start_col + j, value=val)
            cell.border = BORDER
            if col == "Comment":
                cell.fill = INPUT_FILL  # the "type here" convention used everywhere a preparer explains an exception
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                cell.number_format = CURRENCY_FMT
            elif isinstance(val, str) and len(val) > widths[j]:
                cell.alignment = Alignment(wrap_text=True, vertical="top")
                max_lines = max(max_lines, -(-len(val) // widths[j]))  # ceil division
        if max_lines > 1:
            ws.row_dimensions[r].height = min(120, 15 * max_lines)
        r += 1
    return r + 1


class _RefCounter:
    def __init__(self, start: int = 1):
        self.n = start - 1

    def next(self) -> str:
        self.n += 1
        return str(self.n)


def build_index_sheet(ws: Worksheet, client_name: str, current_label: str, comparative_label: str, entries: list[dict]):
    """Writes the index onto whatever worksheet the caller hands it -
    build_workbook passes wb.active (a fresh workbook's only sheet, so
    reusing it as "Index" is free), template-based generation passes a
    freshly created sheet instead, since wb.active there is the practice's
    own real first sheet and must not be overwritten."""
    ws["A1"] = client_name.upper()
    ws["A1"].font = CLIENT_FONT
    ws["A2"] = f"WORKING PAPERS - {current_label.upper()}"
    ws["A2"].font = PERIOD_FONT
    ws["A3"] = f"Comparative period: {comparative_label or 'none'}"
    ws["A3"].font = SUBTITLE_FONT
    ws["A4"] = f"Generated: {datetime.now().strftime('%d %b %Y %H:%M')}"
    ws["A4"].font = SUBTITLE_FONT

    headers = ["Ref", "Schedule", "Status", "Comment"]
    start = 6
    for j, h in enumerate(headers):
        ws.cell(row=start, column=1 + j, value=h)
    _style_header_row(ws, start, len(headers))

    r = start + 1
    for e in entries:
        ws.cell(row=r, column=1, value=e["ref"]).border = BORDER
        ws.cell(row=r, column=2, value=e["title"]).border = BORDER
        status_cell = ws.cell(row=r, column=3, value=e["status"].upper())
        status_cell.fill = _status_fill(e["status"])
        status_cell.font = _status_font(e["status"])
        status_cell.alignment = Alignment(horizontal="center")
        status_cell.border = BORDER
        comment_cell = ws.cell(row=r, column=4, value=e["message"])
        comment_cell.border = BORDER
        comment_cell.alignment = Alignment(wrap_text=True)
        r += 1

    ws.column_dimensions["A"].width = 8
    ws.column_dimensions["B"].width = 55
    ws.column_dimensions["C"].width = 14
    ws.column_dimensions["D"].width = 130
    ws.freeze_panes = "A7"


def build_tb_lead_schedule(wb: Workbook, client_name: str, current_label: str, ref: str, variance_detail: pd.DataFrame, header_cells: dict | None = None):
    ws = wb.create_sheet(f"{ref} TB Lead Schedule"[:31])
    row = _write_title(ws, client_name, current_label, "TRIAL BALANCE LEAD SCHEDULE", ref, header_cells=header_cells)
    if variance_detail is None or variance_detail.empty:
        ws.cell(row=row, column=1, value="No trial balance data available.")
        return

    df = variance_detail.copy()
    df["Reviewed / reallocation required?"] = ""
    df = df.rename(columns={
        "account_code": "Account Code", "account_name": "Account Name",
        "current_year": "Current Year", "comparative_year": "Comparative Year",
        "variance_amount": "Variance (£)", "variance_pct": "Variance (%)", "flag": "Flagged?",
    })
    df["Variance (%)"] = df["Variance (%)"].apply(lambda x: round(x * 100, 1))
    next_row = _write_dataframe(ws, df, start_row=row)

    flag_col = list(df.columns).index("Flagged?") + 1
    for r in range(row + 1, next_row - 1):
        if ws.cell(row=r, column=flag_col).value is True:
            for c in range(1, len(df.columns) + 1):
                ws.cell(row=r, column=c).fill = PatternFill("solid", fgColor=AMBER)
    ws.freeze_panes = f"A{row + 1}"


def build_tb_lead_schedule_formulas(
    wb: Workbook, client_name: str, current_label: str, ref: str, variance_detail: pd.DataFrame, refs: DataRefs,
    header_cells: dict | None = None, materiality: float = MATERIALITY_AMOUNT, variance_pct_threshold: float = VARIANCE_PCT_THRESHOLD,
):
    """Same schedule as build_tb_lead_schedule, but every numeric cell is a
    live formula against the DATA_TB_* sheets instead of a Python-computed
    literal - which accounts appear and their sort order still come from
    variance_detail (a listing question, not a value one)."""
    ws = wb.create_sheet(f"{ref} TB Lead Schedule"[:31])
    row = _write_title(ws, client_name, current_label, "TRIAL BALANCE LEAD SCHEDULE", ref, header_cells=header_cells)
    if variance_detail is None or variance_detail.empty or refs.tb_current is None:
        ws.cell(row=row, column=1, value="No trial balance data available.")
        return

    headers = ["Account Code", "Account Name", "Current Year", "Comparative Year", "Variance (£)", "Variance (%)", "Flagged?", "Reviewed / reallocation required?"]
    for j, h in enumerate(headers):
        ws.cell(row=row, column=1 + j, value=h)
    _style_header_row(ws, row, len(headers))

    cur_range = refs.tb_current.col_range("balance")
    cur_code_range = refs.tb_current.col_range("account_code")
    comp_range = refs.tb_comparative.col_range("balance") if refs.tb_comparative else None
    comp_code_range = refs.tb_comparative.col_range("account_code") if refs.tb_comparative else None

    r = row + 1
    for _, acct in variance_detail.iterrows():
        code = str(acct["account_code"])
        ws.cell(row=r, column=1, value=code).border = BORDER
        ws.cell(row=r, column=2, value=acct["account_name"]).border = BORDER

        cur_cell = ws.cell(row=r, column=3, value=sumifs_exact(cur_range, (cur_code_range, quote(code))))
        cur_cell.number_format = CURRENCY_FMT
        cur_cell.border = BORDER

        if comp_range:
            comp_cell = ws.cell(row=r, column=4, value=sumifs_exact(comp_range, (comp_code_range, quote(code))))
        else:
            comp_cell = ws.cell(row=r, column=4, value=0)
        comp_cell.number_format = CURRENCY_FMT
        comp_cell.border = BORDER

        var_cell = ws.cell(row=r, column=5, value=f"=C{r}-D{r}")
        var_cell.number_format = CURRENCY_FMT
        var_cell.border = BORDER

        pct_cell = ws.cell(row=r, column=6, value=f"=IF(D{r}=0,IF(E{r}<>0,1,0),E{r}/ABS(D{r}))")
        pct_cell.number_format = "0.0%"
        pct_cell.border = BORDER

        flag_cell = ws.cell(row=r, column=7, value=f"=AND(ABS(E{r})>={materiality!r},ABS(F{r})>={variance_pct_threshold!r})")
        flag_cell.border = BORDER

        review_cell = ws.cell(row=r, column=8, value="")
        review_cell.border = BORDER
        review_cell.fill = INPUT_FILL
        r += 1

    widths = [14, 40, 14, 16, 14, 12, 10, 40]
    for i, w in enumerate(widths):
        ws.column_dimensions[get_column_letter(1 + i)].width = w
    ws.freeze_panes = f"A{row + 1}"


def build_statement_sheet(wb: Workbook, client_name: str, period_label: str, ref: str, sheet_name: str, title: str, df: pd.DataFrame, statement: StatementResult | None = None, header_cells: dict | None = None):
    ws = wb.create_sheet(sheet_name[:31])
    row = _write_title(ws, client_name, period_label, title, ref, header_cells=header_cells)
    if df is None or df.empty:
        ws.cell(row=row, column=1, value="No data uploaded for this statement.")
        return

    if statement is not None and not statement.statement.empty:
        if statement.status in ("ok", "review"):
            status_cell = ws.cell(row=row, column=1, value=f"Status: {statement.status.upper()} - {statement.message}")
            status_cell.font = _status_font(statement.status)
            status_cell.fill = _status_fill(statement.status)
            status_cell.alignment = Alignment(wrap_text=True)
            ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=6)
            ws.row_dimensions[row].height = 30
            row += 2
        summary = statement.statement.copy()
        bold_lines = {"GROSS PROFIT", "NET PROFIT / (LOSS) FOR THE YEAR", "TOTAL ASSETS", "TOTAL LIABILITIES", "NET ASSETS", "TOTAL EQUITY"}
        next_row = _write_dataframe(ws, summary, start_row=row)
        for r_offset, line in enumerate(summary["Line"]):
            r = row + 1 + r_offset
            if line in bold_lines or line.startswith("CHECK") or line.startswith("NET PROFIT"):
                for c in (1, 2):
                    ws.cell(row=r, column=c).font = BOLD
            if line.startswith("CHECK") and statement.status != "ok":
                for c in (1, 2):
                    ws.cell(row=r, column=c).fill = PatternFill("solid", fgColor=AMBER)
        row = next_row + 1
        ws.cell(row=row, column=1, value="DETAIL BY ACCOUNT").font = SCHEDULE_FONT
        row += 1

    display = df.rename(columns={"account_code": "Account Code", "account_name": "Account Name", "category": "Category", "amount": "Amount"})
    _write_dataframe(ws, display, start_row=row)
    ws.freeze_panes = f"A{row + 1}"


TB_TIEOUT_HEADERS = ["Account Code", "Account Name", "Account Type", "Opening (per comparative TB)",
                     "Movement (current year)", "Adjustment", "Derived Closing",
                     "Reported Closing (per current TB)", "Diff", "Flag"]
INPUT_FILL = PatternFill("solid", fgColor="FFF9C4")  # a pale yellow "type here" input-cell convention


def build_tb_tieout_sheet_formulas(wb: Workbook, client_name: str, current_label: str, ref: str,
                                    tb_current: pd.DataFrame, result: ReconResult, refs: DataRefs,
                                    header_cells: dict | None = None) -> Worksheet:
    """Live-formula rendering of tb_tieout.build_tieout: one row per
    current-year TB account, same order as DATA_TB_Current (so a fixed
    row offset - see data_sheets.write_data_sheets - lines the two up
    without needing a lookup). Adjustment is a formula - that account
    code's net Debit-Credit across the Journals sheet (see
    data_sheets.JournalsRef) - not something typed here directly; posting
    a correcting entry means adding a row to Journals. Movement/Derived
    Closing/Diff/Flag are live formulas that recalculate immediately;
    Reported Closing recomputes debit-credit directly off DATA_TB_Current
    rather than through its balance column, so it keeps showing the
    *original* uploaded figure even once DATA_TB_Current's balance carries
    this same row's own adjustment - otherwise the two would move together
    and Diff would never change no matter what's posted.

    Bank-type accounts and (if no Nominal Activity was uploaded at all)
    every account skip the Movement/Derived Closing/Diff/Flag columns -
    same "n/a" reasoning as tb_tieout._tieout_table - but still show
    whatever's been posted to Journals for that code, since a preparer may
    still want to correct one and have it flow through, even though this
    sheet can't independently verify it."""
    sheet_name = f"{ref} TB Tie-Out"[:31]
    ws = wb.create_sheet(sheet_name)
    row = _write_title(ws, client_name, current_label, "TRIAL BALANCE TIE-OUT (OPENING + MOVEMENT = CLOSING)", ref, header_cells=header_cells)

    status_cell = ws.cell(row=row, column=1, value=f"Status: {result.status.upper()} - {result.message}")
    status_cell.font = _status_font(result.status)
    status_cell.fill = _status_fill(result.status)
    status_cell.alignment = Alignment(wrap_text=True)
    ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=len(TB_TIEOUT_HEADERS))
    ws.row_dimensions[row].height = 45
    row += 1

    note_cell = ws.cell(row=row, column=1, value=(
        "Adjustment is calculated automatically from the Journals sheet - post a narrated adjusting journal there, "
        "by account code, to move it. Diff/Flag on this row update immediately, and the TB Lead Schedule, P&L, "
        "Balance Sheet, Control Accounts, Fixed Asset Register and Corporation Tax computation all recalculate off "
        "the adjusted balance too, automatically. Every other check in this workbook (which runs once, in Python, "
        "when the file is built) needs the working paper regenerated - after posting the equivalent journal in "
        "Xero - to reflect an adjustment made here."
    ))
    note_cell.font = Font(italic=True, color="595959")
    note_cell.alignment = Alignment(wrap_text=True)
    ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=len(TB_TIEOUT_HEADERS))
    ws.row_dimensions[row].height = 30
    row += 1

    header_row = row
    for j, h in enumerate(TB_TIEOUT_HEADERS):
        ws.cell(row=header_row, column=1 + j, value=h)
    _style_header_row(ws, header_row, len(TB_TIEOUT_HEADERS))
    data_start_row = header_row + 1

    has_nominal_upload = refs.nominal_current is not None

    for i in range(len(tb_current)):
        r = data_start_row + i
        r_tb = refs.tb_current.first_row + i
        code = str(tb_current.iloc[i]["account_code"])
        account_type = str(tb_current.iloc[i]["account_type"]).strip()
        is_pl_account = account_type.lower() in PL_ACCOUNT_TYPES
        is_bank = account_type.lower() == "bank"

        tb_col = refs.tb_current.columns
        tb_sheet = refs.tb_current.sheet_name
        code_ref = cell_ref(tb_sheet, f"{tb_col['account_code']}{r_tb}")
        name_ref = cell_ref(tb_sheet, f"{tb_col['account_name']}{r_tb}")
        type_ref = cell_ref(tb_sheet, f"{tb_col['account_type']}{r_tb}")
        debit_ref = cell_ref(tb_sheet, f"{tb_col['debit']}{r_tb}")
        credit_ref = cell_ref(tb_sheet, f"{tb_col['credit']}{r_tb}")
        ws.cell(row=r, column=1, value=f"={code_ref}").border = BORDER
        ws.cell(row=r, column=2, value=f"={name_ref}").border = BORDER
        ws.cell(row=r, column=3, value=f"={type_ref}").border = BORDER

        if is_pl_account:
            opening_formula = "=0"
        elif refs.tb_comparative is not None:
            opening_formula = sumifs_exact(refs.tb_comparative.col_range("balance"), (refs.tb_comparative.col_range("account_code"), quote(code)))
        else:
            opening_formula = "=0"
        ws.cell(row=r, column=4, value=opening_formula).number_format = CURRENCY_FMT

        ws.cell(row=r, column=8, value=f"={debit_ref}-{credit_ref}").number_format = CURRENCY_FMT

        adjustment_formula = refs.journals.net_effect_formula(code) if refs.journals is not None else "=0"
        ws.cell(row=r, column=6, value=adjustment_formula).number_format = CURRENCY_FMT

        if is_bank or not has_nominal_upload:
            for col in (5, 7, 9, 10):
                ws.cell(row=r, column=col, value="n/a").border = BORDER
        else:
            # debit - credit computed directly (not via a "net" column,
            # which a generic-mapped upload isn't guaranteed to have -
            # debit/credit aren't in nominal_activity's own required
            # fields) - same two-part SUMPRODUCT pattern
            # build_control_account_sheet_formulas already uses.
            nominal_code_range = refs.nominal_current.col_range("account_code")
            debit_sum = sumifs_exact(refs.nominal_current.col_range("debit"), (nominal_code_range, quote(code)))
            credit_sum = sumifs_exact(refs.nominal_current.col_range("credit"), (nominal_code_range, quote(code)))
            movement_formula = f"={debit_sum[1:]}-{credit_sum[1:]}"
            ws.cell(row=r, column=5, value=movement_formula).number_format = CURRENCY_FMT
            ws.cell(row=r, column=7, value=f"=D{r}+E{r}+F{r}").number_format = CURRENCY_FMT
            ws.cell(row=r, column=9, value=f"=G{r}-H{r}").number_format = CURRENCY_FMT
            ws.cell(row=r, column=10, value=f'=IF(ABS(I{r})>0.01,"REVIEW","OK")')

        for col in (1, 2, 3, 4, 6, 7, 8, 9, 10):
            ws.cell(row=r, column=col).border = BORDER

    data_end_row = data_start_row + len(tb_current) - 1

    if result.matched_detail is not None and not result.matched_detail.empty:
        label_row = data_end_row + 2
        ws.cell(row=label_row, column=1, value=result.matched_detail_label.upper()).font = SCHEDULE_FONT
        table_start = label_row + 1
        next_row = _write_dataframe(ws, result.matched_detail, start_row=table_start)
        comment_col = list(result.matched_detail.columns).index("Comment") + 1
        for r in range(table_start + 1, next_row - 1):
            ws.cell(row=r, column=comment_col).fill = INPUT_FILL

    _autosize(ws, pd.DataFrame(columns=TB_TIEOUT_HEADERS))
    ws.freeze_panes = f"A{data_start_row}"
    return ws


ETB_HEADERS = ["Account Code", "Account Name", "Account Type",
               "Xero PTB Dr", "Xero PTB Cr",
               "Journals Dr", "Journals Cr",
               "P&L Dr", "P&L Cr",
               "Balance Sheet Dr", "Balance Sheet Cr",
               "Comparative Dr", "Comparative Cr", "Notes"]


def build_etb_sheet_formulas(wb: Workbook, client_name: str, current_label: str, comparative_label: str, ref: str,
                              tb_current: pd.DataFrame, refs: DataRefs,
                              header_cells: dict | None = None) -> Worksheet:
    """The Extended Trial Balance, built the way a real one actually is -
    this year's Trial Balance exactly as extracted from Xero/the client's
    software (the original, unadjusted debit/credit) plus whatever's been
    posted to the Journals sheet, summed and split into Profit & Loss or
    Balance Sheet by account type. Deliberately NOT a tie-out against the
    nominal ledger - that identity (opening + this year's ledger movement
    = reported closing) is TB Tie-Out's job; an earlier version of this
    sheet duplicated it here just because both sheets are about the same
    Trial Balance, which produced a sheet that neither matched a real
    ETB's actual structure nor added anything TB Tie-Out didn't already
    check.

    One row per current-year account, same order as DATA_TB_Current, so
    every figure traces straight back: Xero PTB Dr/Cr is the raw,
    original debit/credit DATA_TB_Current itself holds (never the
    Journals-adjusted balance - the two are kept separate here rather
    than pre-summed, the same double-entry shape as the real thing being
    matched); Journals Dr/Cr is that account's total debit and total
    credit across the Journals sheet, kept apart rather than netted, for
    the same reason. P&L/Balance Sheet is the two added together and
    split by account type; Comparative Dr/Cr is the raw debit/credit per
    the comparative Trial Balance, shown for reference only - that year
    is already filed and finalised, not re-verified here."""
    sheet_name = f"{ref} ETB"[:31]
    ws = wb.create_sheet(sheet_name)
    row = _write_title(ws, client_name, current_label, "EXTENDED TRIAL BALANCE", ref, header_cells=header_cells)

    note_cell = ws.cell(row=row, column=1, value=(
        "Xero PTB is this year's Trial Balance exactly as uploaded - the original debit/credit, never adjusted. "
        "Journals is that account's total debit and total credit across the Journals sheet - post a narrated "
        "adjusting journal there, by account code, and it flows through here (and to the TB Lead Schedule, P&L, "
        "Balance Sheet, Control Accounts, Fixed Asset Register and Corporation Tax computation) automatically. "
        f"Comparative is the account's debit/credit per the comparative Trial Balance ({comparative_label}) - shown "
        "for reference only, since that year is already filed and finalised and isn't re-verified here. Notes is "
        "for your own commentary."
    ))
    note_cell.font = Font(italic=True, color="595959")
    note_cell.alignment = Alignment(wrap_text=True)
    ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=len(ETB_HEADERS))
    ws.row_dimensions[row].height = 45
    row += 1

    header_row = row
    for j, h in enumerate(ETB_HEADERS):
        ws.cell(row=header_row, column=1 + j, value=h)
    _style_header_row(ws, header_row, len(ETB_HEADERS))
    data_start_row = header_row + 1

    for i in range(len(tb_current)):
        r = data_start_row + i
        r_tb = refs.tb_current.first_row + i
        code = str(tb_current.iloc[i]["account_code"])
        account_type = str(tb_current.iloc[i]["account_type"]).strip()
        is_pl_account = account_type.lower() in PL_ACCOUNT_TYPES

        tb_col = refs.tb_current.columns
        tb_sheet = refs.tb_current.sheet_name
        code_ref = cell_ref(tb_sheet, f"{tb_col['account_code']}{r_tb}")
        name_ref = cell_ref(tb_sheet, f"{tb_col['account_name']}{r_tb}")
        type_ref = cell_ref(tb_sheet, f"{tb_col['account_type']}{r_tb}")
        debit_ref = cell_ref(tb_sheet, f"{tb_col['debit']}{r_tb}")
        credit_ref = cell_ref(tb_sheet, f"{tb_col['credit']}{r_tb}")

        ws.cell(row=r, column=1, value=f"={code_ref}").border = BORDER
        ws.cell(row=r, column=2, value=f"={name_ref}").border = BORDER
        ws.cell(row=r, column=3, value=f"={type_ref}").border = BORDER
        ws.cell(row=r, column=4, value=f"={debit_ref}").number_format = CURRENCY_FMT
        ws.cell(row=r, column=5, value=f"={credit_ref}").number_format = CURRENCY_FMT

        if refs.journals is not None:
            journal_debit_formula = refs.journals.debit_sum_formula(code)
            journal_credit_formula = refs.journals.credit_sum_formula(code)
        else:
            journal_debit_formula, journal_credit_formula = "=0", "=0"
        ws.cell(row=r, column=6, value=journal_debit_formula).number_format = CURRENCY_FMT
        ws.cell(row=r, column=7, value=journal_credit_formula).number_format = CURRENCY_FMT

        net_expr = f"D{r}-E{r}+F{r}-G{r}"
        if is_pl_account:
            ws.cell(row=r, column=8, value=f"=MAX({net_expr},0)").number_format = CURRENCY_FMT
            ws.cell(row=r, column=9, value=f"=MAX(-({net_expr}),0)").number_format = CURRENCY_FMT
            ws.cell(row=r, column=10, value="=0").number_format = CURRENCY_FMT
            ws.cell(row=r, column=11, value="=0").number_format = CURRENCY_FMT
        else:
            ws.cell(row=r, column=8, value="=0").number_format = CURRENCY_FMT
            ws.cell(row=r, column=9, value="=0").number_format = CURRENCY_FMT
            ws.cell(row=r, column=10, value=f"=MAX({net_expr},0)").number_format = CURRENCY_FMT
            ws.cell(row=r, column=11, value=f"=MAX(-({net_expr}),0)").number_format = CURRENCY_FMT

        if refs.tb_comparative is not None:
            comp_code_range = refs.tb_comparative.col_range("account_code")
            comp_debit_formula = sumifs_exact(refs.tb_comparative.col_range("debit"), (comp_code_range, quote(code)))
            comp_credit_formula = sumifs_exact(refs.tb_comparative.col_range("credit"), (comp_code_range, quote(code)))
        else:
            comp_debit_formula, comp_credit_formula = "=0", "=0"
        ws.cell(row=r, column=12, value=comp_debit_formula).number_format = CURRENCY_FMT
        ws.cell(row=r, column=13, value=comp_credit_formula).number_format = CURRENCY_FMT

        notes_cell = ws.cell(row=r, column=14)
        notes_cell.fill = INPUT_FILL
        notes_cell.alignment = Alignment(wrap_text=True)

        for col in range(1, len(ETB_HEADERS) + 1):
            ws.cell(row=r, column=col).border = BORDER

    data_end_row = data_start_row + len(tb_current) - 1
    total_row = data_end_row + 1
    ws.cell(row=total_row, column=2, value="TOTAL").font = Font(bold=True)
    for col in range(4, 14):
        letter = get_column_letter(col)
        cell = ws.cell(row=total_row, column=col, value=f"=SUM({letter}{data_start_row}:{letter}{data_end_row})")
        cell.number_format = CURRENCY_FMT
        cell.font = Font(bold=True)
        cell.border = BORDER

    check_row = total_row + 1
    checks = [
        ("Xero PTB ties (Dr = Cr)?", f"D{total_row}", f"E{total_row}"),
        ("Journals balance (Dr = Cr)?", f"F{total_row}", f"G{total_row}"),
        ("P&L + Balance Sheet ties (Dr = Cr)?", f"H{total_row}+J{total_row}", f"I{total_row}+K{total_row}"),
    ]
    for i, (label, dr, cr) in enumerate(checks):
        c = check_row + i
        ws.cell(row=c, column=2, value=label).font = Font(italic=True, color="595959")
        ws.cell(row=c, column=4, value=f'=IF(ABS(({dr})-({cr}))>0.01,"REVIEW","OK")')

    _autosize(ws, pd.DataFrame(columns=ETB_HEADERS))
    ws.column_dimensions["N"].width = 40  # Notes needs more room than autosize gives an empty column
    ws.freeze_panes = f"A{data_start_row}"
    return ws


JOURNALS_HEADERS = ["No.", "Narration", "Account Code", "Debit", "Credit"]
JOURNALS_DATA_ROWS = 200  # generous headroom for typed entries - unused rows just don't match any SUMPRODUCT lookup


def build_journals_sheet_formulas(wb: Workbook, client_name: str, current_label: str, ref: str,
                                   first_row: int, last_row: int,
                                   header_cells: dict | None = None) -> Worksheet:
    """A blank, preparer-typed adjusting-journal register - the single
    place a correcting entry is actually posted, replacing what used to be
    a flat unnamed Adjustment cell per account with nowhere to record why.
    One row per account a journal touches (share the same No. across a
    multi-line entry's rows); TB Tie-Out, the ETB sheet and
    DATA_TB_Current's own balance column (see data_sheets.JournalsRef) all
    sum this sheet's Debit/Credit for a given Account Code, so there is
    exactly one place to type an adjustment and everything else reads it.

    first_row/last_row must match what the caller already told
    data_sheets.write_data_sheets (its journals_ref) before this sheet was
    built, so every formula elsewhere that reads this range lines up with
    where the data actually starts - see excel_builder._generate_schedules."""
    sheet_name = f"{ref} Journals"[:31]
    ws = wb.create_sheet(sheet_name)
    row = _write_title(ws, client_name, current_label, "JOURNALS", ref, header_cells=header_cells)

    note_cell = ws.cell(row=row, column=1, value=(
        "Type each adjusting journal here, one row per account it touches - e.g. two rows sharing the same No. for "
        "a simple debit/credit pair, or several rows for a multi-line entry. Debit and Credit, by Account Code, "
        "feed straight into that account's balance everywhere in this workbook (TB Tie-Out, the ETB sheet, TB Lead "
        "Schedule, P&L, Balance Sheet, Control Accounts, Fixed Asset Register, Corporation Tax computation) - the "
        "equivalent journal still needs posting in Xero afterwards, and the working paper regenerated, for every "
        "other check (which runs once, in Python, when the file is built) to reflect it."
    ))
    note_cell.font = Font(italic=True, color="595959")
    note_cell.alignment = Alignment(wrap_text=True)
    ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=len(JOURNALS_HEADERS))
    ws.row_dimensions[row].height = 45
    row += 1

    header_row = row
    for j, h in enumerate(JOURNALS_HEADERS):
        ws.cell(row=header_row, column=1 + j, value=h)
    _style_header_row(ws, header_row, len(JOURNALS_HEADERS))

    assert header_row + 1 == first_row, "Journals sheet layout drifted from what write_data_sheets was told"

    for r in range(first_row, last_row + 1):
        for col in range(1, len(JOURNALS_HEADERS) + 1):
            cell = ws.cell(row=r, column=col)
            cell.fill = INPUT_FILL
            cell.border = BORDER
            if col in (4, 5):
                cell.number_format = CURRENCY_FMT

    total_row = last_row + 1
    ws.cell(row=total_row, column=2, value="Total").font = Font(bold=True)
    total_debit_cell = ws.cell(row=total_row, column=4, value=f"=SUM(D{first_row}:D{last_row})")
    total_debit_cell.number_format = CURRENCY_FMT
    total_debit_cell.font = Font(bold=True)
    total_credit_cell = ws.cell(row=total_row, column=5, value=f"=SUM(E{first_row}:E{last_row})")
    total_credit_cell.number_format = CURRENCY_FMT
    total_credit_cell.font = Font(bold=True)

    check_row = total_row + 1
    ws.cell(row=check_row, column=2, value="Every journal should balance:").font = Font(italic=True, color="595959")
    ws.cell(row=check_row, column=4, value=(
        f'=IF(ABS(D{total_row}-E{total_row})>0.01,"OUT OF BALANCE - CHECK ENTRIES","BALANCED")'
    ))

    _autosize(ws, pd.DataFrame(columns=JOURNALS_HEADERS))
    ws.column_dimensions["B"].width = 45
    ws.freeze_panes = f"A{first_row}"
    return ws


_PL_NOTES_DETAIL_COLUMNS = ["Contact", "Current Period Description", "Previous Period Description",
                            "Current Year", "Previous Year", "Duplicate Name"]


def _write_pl_notes_sections(ws: Worksheet, df: pd.DataFrame, start_row: int) -> int:
    """Renders pl_variance._pl_notes_detail's output as a proper set of
    accounting notes - one titled block per account (current/comparative
    £, variance %, and the main driver called out directly in the header)
    with its supplier/customer breakdown underneath - rather than one long
    flat table repeating the account name on every row. Reads the way a
    reviewer or client actually reads "Note 12: Repairs and maintenance"
    in a real set of accounts, rather than a database export."""
    widths = _column_widths(df[_PL_NOTES_DETAIL_COLUMNS])
    for i, width in enumerate(widths):
        ws.column_dimensions[get_column_letter(1 + i)].width = width
    ncols = len(_PL_NOTES_DETAIL_COLUMNS)

    row = start_row
    for account, group in df.groupby("Account", sort=False):
        total_rows = group[group["Contact"] == "TOTAL"]
        if total_rows.empty:
            continue
        total = total_rows.iloc[0]
        contacts = group[group["Contact"] != "TOTAL"]

        header_parts = [
            str(account),
            f"Current year: £{total['Current Year']:,.2f}",
            f"Previous year: £{total['Previous Year']:,.2f}",
            f"Variance: {total['Variance %']:.1f}%",
        ]
        if total.get("Main Variance Driver"):
            header_parts.append(f"Main driver: {total['Main Variance Driver']}")
        header_cell = ws.cell(row=row, column=1, value="   |   ".join(header_parts))
        header_cell.font = SCHEDULE_FONT
        header_cell.fill = PatternFill("solid", fgColor=GREY)
        ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=ncols)
        row += 1

        if contacts.empty:
            note_cell = ws.cell(row=row, column=1, value="No individual supplier/customer detail (single posting, or no contact recorded on the source data).")
            note_cell.font = Font(italic=True, color="595959")
            row += 2
            continue

        for j, col in enumerate(_PL_NOTES_DETAIL_COLUMNS):
            ws.cell(row=row, column=1 + j, value=col)
        _style_header_row(ws, row, ncols)
        row += 1

        for _, r in contacts.iterrows():
            max_lines = 1
            for j, col in enumerate(_PL_NOTES_DETAIL_COLUMNS):
                val = r[col]
                cell = ws.cell(row=row, column=1 + j, value=val if val not in (None, "") else None)
                cell.border = BORDER
                if col in ("Current Year", "Previous Year") and isinstance(val, (int, float)):
                    cell.number_format = CURRENCY_FMT
                elif isinstance(val, str) and len(val) > widths[j]:
                    cell.alignment = Alignment(wrap_text=True, vertical="top")
                    max_lines = max(max_lines, -(-len(val) // widths[j]))
            if max_lines > 1:
                ws.row_dimensions[row].height = min(120, 15 * max_lines)
            row += 1
        row += 1  # blank separator row between notes

    return row


def build_recon_sheet(wb: Workbook, client_name: str, period_label: str, ref: str, sheet_name: str, result: ReconResult, header_cells: dict | None = None):
    ws = wb.create_sheet(sheet_name[:31])
    row = _write_title(ws, client_name, period_label, result.name, ref, header_cells=header_cells)
    status_cell = ws.cell(row=row, column=1, value=f"Status: {result.status.upper()} - {result.message}")
    status_cell.font = _status_font(result.status)
    status_cell.fill = _status_fill(result.status)
    status_cell.alignment = Alignment(wrap_text=True)
    ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=8)
    ws.row_dimensions[row].height = 30

    detail_row = row + 2
    next_row = detail_row
    if result.detail is None or result.detail.empty:
        ws.cell(row=detail_row, column=1, value="No supporting detail available.")
        next_row = detail_row + 2
    else:
        next_row = _write_dataframe(ws, result.detail, start_row=detail_row)
        ws.freeze_panes = f"A{detail_row + 1}"

    if result.extra_detail is not None and not result.extra_detail.empty:
        label_row = next_row + 1
        ws.cell(row=label_row, column=1, value=result.extra_detail_label.upper()).font = SCHEDULE_FONT
        next_row = _write_dataframe(ws, result.extra_detail, start_row=label_row + 1)

    if getattr(result, "matched_detail", None) is not None and not result.matched_detail.empty:
        label_row = next_row + 1
        ws.cell(row=label_row, column=1, value=result.matched_detail_label.upper()).font = SCHEDULE_FONT
        if result.matched_detail_label.startswith("P&L Notes"):
            next_row = _write_pl_notes_sections(ws, result.matched_detail, start_row=label_row + 1)
        else:
            next_row = _write_dataframe(ws, result.matched_detail, start_row=label_row + 1)

    if getattr(result, "ai_note", ""):
        note_row = next_row + 1
        note_cell = ws.cell(row=note_row, column=1, value=f"\U0001F916 AI-ASSISTED NOTE (not a finding - verify before relying on it): {result.ai_note}")
        note_cell.font = Font(italic=True, color="5B4B8A", size=10)
        note_cell.fill = PatternFill("solid", fgColor="F1EDFB")
        note_cell.alignment = Alignment(wrap_text=True, vertical="top")
        ws.merge_cells(start_row=note_row, start_column=1, end_row=note_row, end_column=8)
        ws.row_dimensions[note_row].height = 45


def build_control_account_sheet(wb: Workbook, client_name: str, current_label: str, ref: str, result: ControlAccountResult, header_cells: dict | None = None):
    sheet_name = f"{ref} {result.account_name}"[:31]
    ws = wb.create_sheet(sheet_name)
    suffix = "" if "control account" in result.account_name.lower() else " CONTROL ACCOUNT"
    title = f"{result.account_name.upper()}{suffix} (nominal {result.account_code})"
    row = _write_title(ws, client_name, current_label, title, ref, header_cells=header_cells)

    status_cell = ws.cell(row=row, column=1, value=f"Status: {result.status.upper()} - {result.message}")
    status_cell.font = _status_font(result.status)
    status_cell.fill = _status_fill(result.status)
    status_cell.alignment = Alignment(wrap_text=True)
    ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=4)
    ws.row_dimensions[row].height = 30

    table_row = row + 2
    if result.schedule.empty and result.breakdown.empty:
        ws.cell(row=table_row, column=1, value="No data available.")
        return

    next_row = table_row
    if not result.schedule.empty:
        next_row = _write_dataframe(ws, result.schedule, start_row=table_row)
        diff_row = next_row - 2
        if str(ws.cell(row=diff_row, column=1).value or "").startswith("DIFFERENCE"):
            for c in range(1, 5):
                ws.cell(row=diff_row, column=c).font = BOLD
                if result.status != "ok":
                    ws.cell(row=diff_row, column=c).fill = PatternFill("solid", fgColor=AMBER)

    if not result.breakdown.empty:
        header_row = next_row
        ws.cell(row=header_row, column=1, value=f"BREAKDOWN OF CLOSING BALANCE ({result.breakdown_label})").font = SCHEDULE_FONT
        breakdown_start = header_row + 1
        end_row = _write_dataframe(ws, result.breakdown, start_row=breakdown_start)
        # bold + flag the three summary rows appended at the bottom (total / TB balance / unexplained diff)
        for offset in range(1, 4):
            r = end_row - 1 - offset
            for c in range(1, 3):
                ws.cell(row=r, column=c).font = BOLD
        diff_row = end_row - 2
        if result.status != "ok" and str(ws.cell(row=diff_row, column=1).value or "").startswith("UNEXPLAINED"):
            for c in range(1, 3):
                ws.cell(row=diff_row, column=c).fill = PatternFill("solid", fgColor=AMBER)
        next_row = end_row + 1

    if not result.movement_breakdown.empty:
        ws.cell(row=next_row, column=1, value=result.movement_breakdown_label).font = SCHEDULE_FONT
        ws.cell(row=next_row, column=1).alignment = Alignment(wrap_text=True)
        ws.merge_cells(start_row=next_row, start_column=1, end_row=next_row, end_column=4)
        next_row = _write_dataframe(ws, result.movement_breakdown, start_row=next_row + 1)

    if not result.extra_detail.empty:
        ws.cell(row=next_row, column=1, value=result.extra_detail_label.upper()).font = SCHEDULE_FONT
        _write_dataframe(ws, result.extra_detail, start_row=next_row + 1)

    ws.freeze_panes = f"A{table_row + 1}"


def build_control_account_sheet_formulas(wb: Workbook, client_name: str, current_label: str, ref: str, result: ControlAccountResult, refs: DataRefs, header_cells: dict | None = None):
    """Same schedule as build_control_account_sheet, but every Dr/Cr cell is
    a live formula against the DATA sheets. A hidden helper column (F)
    holds each row's raw signed balance so the Debit/Credit split (and the
    DIFFERENCE row's own arithmetic) can reference it without repeating the
    same SUMPRODUCT twice per row."""
    sheet_name = f"{ref} {result.account_name}"[:31]
    ws = wb.create_sheet(sheet_name)
    suffix = "" if "control account" in result.account_name.lower() else " CONTROL ACCOUNT"
    title = f"{result.account_name.upper()}{suffix} (nominal {result.account_code})"
    row = _write_title(ws, client_name, current_label, title, ref, header_cells=header_cells)

    status_cell = ws.cell(row=row, column=1, value=f"Status: {result.status.upper()} - {result.message}")
    status_cell.font = _status_font(result.status)
    status_cell.fill = _status_fill(result.status)
    status_cell.alignment = Alignment(wrap_text=True)
    ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=4)
    ws.row_dimensions[row].height = 30

    code = result.account_code
    has_movement = refs.nominal_current is not None and len(result.schedule) >= 4

    table_row = row + 2
    headers = ["Item", "Reference", "Debit £", "Credit £"]
    for j, h in enumerate(headers):
        ws.cell(row=table_row, column=1 + j, value=h)
    _style_header_row(ws, table_row, len(headers))

    def dr_cr_from_helper(r: int):
        ws.cell(row=r, column=3, value=f"=IF(F{r}>=0,F{r},0)").number_format = CURRENCY_FMT
        ws.cell(row=r, column=4, value=f"=IF(F{r}<0,-F{r},0)").number_format = CURRENCY_FMT

    r = table_row + 1
    bfwd_row = r
    ws.cell(row=r, column=1, value="BALANCE B/FWD").border = BORDER
    ws.cell(row=r, column=2, value="Comparative year TB").border = BORDER
    bfwd_formula = sumifs_exact(refs.tb_comparative.col_range("balance"), (refs.tb_comparative.col_range("account_code"), quote(code))) if refs.tb_comparative else "=0"
    ws.cell(row=r, column=6, value=bfwd_formula)
    dr_cr_from_helper(r)
    r += 1

    move_row = None
    if has_movement:
        move_row = r
        ws.cell(row=r, column=1, value="MOVEMENTS DURING YEAR").border = BORDER
        ws.cell(row=r, column=2, value="Nominal activity detail").border = BORDER
        ws.cell(row=r, column=3, value=sumifs_exact(refs.nominal_current.col_range("debit"), (refs.nominal_current.col_range("account_code"), quote(code)))).number_format = CURRENCY_FMT
        ws.cell(row=r, column=4, value=sumifs_exact(refs.nominal_current.col_range("credit"), (refs.nominal_current.col_range("account_code"), quote(code)))).number_format = CURRENCY_FMT
    else:
        ws.cell(row=r, column=1, value="MOVEMENTS DURING YEAR").border = BORDER
        ws.cell(row=r, column=2, value="No nominal activity detail available").border = BORDER
    r += 1

    cfwd_row = r
    ws.cell(row=r, column=1, value="BALANCE C/FWD (per TB)").border = BORDER
    ws.cell(row=r, column=2, value="Current year TB").border = BORDER
    cfwd_formula = sumifs_exact(refs.tb_current.col_range("balance"), (refs.tb_current.col_range("account_code"), quote(code))) if refs.tb_current else "=0"
    ws.cell(row=r, column=6, value=cfwd_formula)
    dr_cr_from_helper(r)
    r += 1

    if move_row is not None:
        diff_row = r
        ws.cell(row=r, column=1, value="DIFFERENCE (computed c/fwd vs per TB)").font = BOLD
        ws.cell(row=r, column=2, value="").border = BORDER
        ws.cell(row=r, column=6, value=f"=F{cfwd_row}-(F{bfwd_row}+C{move_row}-D{move_row})")
        dr_cr_from_helper(r)
        for c in (1, 2, 3, 4):
            ws.cell(row=r, column=c).font = BOLD
            if result.status != "ok":
                ws.cell(row=r, column=c).fill = PatternFill("solid", fgColor=AMBER)
        ws.cell(row=r, column=1).border = BORDER
        r += 1

    ws.column_dimensions["F"].hidden = True
    next_row = r + 1

    if not result.breakdown.empty:
        aged_refs = refs.aged_debtors if "debtor" in result.breakdown_label.lower() else refs.aged_creditors
        party_col = "customer" if "debtor" in result.breakdown_label.lower() else "supplier"
        if aged_refs is not None:
            ws.cell(row=next_row, column=1, value=f"BREAKDOWN OF CLOSING BALANCE ({result.breakdown_label})").font = SCHEDULE_FONT
            b_row = next_row + 1
            for j, h in enumerate(["Party", "Amount £"]):
                ws.cell(row=b_row, column=1 + j, value=h)
            _style_header_row(ws, b_row, 2)

            n_parties = aged_refs.last_row - aged_refs.first_row + 1
            first_party_row = b_row + 1
            for i in range(n_parties):
                src_row = aged_refs.first_row + i
                dest_row = first_party_row + i
                ws.cell(row=dest_row, column=1, value="=" + cell_ref(aged_refs.sheet_name, f"{aged_refs.columns[party_col]}{src_row}")).border = BORDER
                amt_cell = ws.cell(row=dest_row, column=2, value="=" + cell_ref(aged_refs.sheet_name, f"{aged_refs.columns['total']}{src_row}"))
                amt_cell.number_format = CURRENCY_FMT
                amt_cell.border = BORDER

            total_row = first_party_row + n_parties
            ws.cell(row=total_row, column=1, value="TOTAL PER BREAKDOWN").font = BOLD
            total_cell = ws.cell(row=total_row, column=2, value=f"=SUM(B{first_party_row}:B{total_row - 1})")
            total_cell.number_format = CURRENCY_FMT
            total_cell.font = BOLD

            tb_row = total_row + 1
            ws.cell(row=tb_row, column=1, value="BALANCE PER TB").font = BOLD
            tb_formula = f"=ABS({sumifs_exact(refs.tb_current.col_range('balance'), (refs.tb_current.col_range('account_code'), quote(code)))[1:]})"
            tb_cell = ws.cell(row=tb_row, column=2, value=tb_formula)
            tb_cell.number_format = CURRENCY_FMT
            tb_cell.font = BOLD

            diff_bd_row = tb_row + 1
            ws.cell(row=diff_bd_row, column=1, value="UNEXPLAINED DIFFERENCE (for preparer to review)").font = BOLD
            diff_bd_cell = ws.cell(row=diff_bd_row, column=2, value=f"=B{total_row}-B{tb_row}")
            diff_bd_cell.number_format = CURRENCY_FMT
            diff_bd_cell.font = BOLD
            if result.status != "ok":
                for c in (1, 2):
                    ws.cell(row=diff_bd_row, column=c).fill = PatternFill("solid", fgColor=AMBER)
            next_row = diff_bd_row + 2

    # Movement-by-contact breakdown and the underlying transaction detail
    # are Python-side supplementary tables (not raw-data recalculations),
    # so - like the fixed asset category sheet's own extra_detail block -
    # they're written as plain values below the formula-linked schedule
    # rather than as further SUMPRODUCT formulas.
    if not result.movement_breakdown.empty:
        ws.cell(row=next_row, column=1, value=result.movement_breakdown_label).font = SCHEDULE_FONT
        ws.cell(row=next_row, column=1).alignment = Alignment(wrap_text=True)
        ws.merge_cells(start_row=next_row, start_column=1, end_row=next_row, end_column=4)
        next_row = _write_dataframe(ws, result.movement_breakdown, start_row=next_row + 1)

    if not result.extra_detail.empty:
        ws.cell(row=next_row, column=1, value=result.extra_detail_label.upper()).font = SCHEDULE_FONT
        _write_dataframe(ws, result.extra_detail, start_row=next_row + 1)

    ws.freeze_panes = f"A{table_row + 1}"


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
    row = _write_title(ws, client_name, current_label, "BANK AND CASH", ref, header_cells=header_cells)

    status_cell = ws.cell(row=row, column=1, value=f"Status: {bank_result.status.upper()} - {bank_result.message}")
    status_cell.font = _status_font(bank_result.status)
    status_cell.fill = _status_fill(bank_result.status)
    status_cell.alignment = Alignment(wrap_text=True)
    ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=len(BANK_LEAD_HEADERS))
    ws.row_dimensions[row].height = 30
    row += 2

    header_row = row
    for j, h in enumerate(BANK_LEAD_HEADERS):
        ws.cell(row=header_row, column=1 + j, value=h)
    _style_header_row(ws, header_row, len(BANK_LEAD_HEADERS))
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

    _autosize(ws, pd.DataFrame(columns=BANK_LEAD_HEADERS))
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
    row = _write_title(ws, client_name, current_label, f"DIRECTORS' LOAN ACCOUNT ACTIVITY ({account_name})", ref, header_cells=header_cells)
    row += 1

    header_row = row
    for j, h in enumerate(DLA_ACTIVITY_HEADERS):
        ws.cell(row=header_row, column=1 + j, value=h)
    _style_header_row(ws, header_row, len(DLA_ACTIVITY_HEADERS))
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

    _autosize(ws, pd.DataFrame(columns=DLA_ACTIVITY_HEADERS))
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
    row = _write_title(ws, client_name, current_label, "CREDITORS: AMOUNTS FALLING DUE AFTER MORE THAN ONE YEAR", ref, header_cells=header_cells)
    row += 1

    header_row = row
    for j, h in enumerate(NON_CURRENT_LIABILITY_HEADERS):
        ws.cell(row=header_row, column=1 + j, value=h)
    _style_header_row(ws, header_row, len(NON_CURRENT_LIABILITY_HEADERS))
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

    _autosize(ws, pd.DataFrame(columns=NON_CURRENT_LIABILITY_HEADERS))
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
    row = _write_title(ws, client_name, current_label, "STOCK", ref, header_cells=header_cells)
    row += 1

    header_row = row
    for j, h in enumerate(STOCK_HEADERS):
        ws.cell(row=header_row, column=1 + j, value=h)
    _style_header_row(ws, header_row, len(STOCK_HEADERS))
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

    _autosize(ws, pd.DataFrame(columns=STOCK_HEADERS))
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
    row = _write_title(ws, client_name, current_label, title, ref, header_cells=header_cells)
    row += 1

    header_row = row
    for j, h in enumerate(INTERCO_HEADERS):
        ws.cell(row=header_row, column=1 + j, value=h)
    _style_header_row(ws, header_row, len(INTERCO_HEADERS))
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

    _autosize(ws, pd.DataFrame(columns=INTERCO_HEADERS))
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
    row = _write_title(ws, client_name, current_label, "PREPAYMENTS AND ACCRUED INCOME", ref, header_cells=header_cells)
    row += 1

    header_row = row
    for j, h in enumerate(PREPAYMENTS_ACCRUALS_HEADERS):
        ws.cell(row=header_row, column=1 + j, value=h)
    _style_header_row(ws, header_row, len(PREPAYMENTS_ACCRUALS_HEADERS))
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

    _autosize(ws, pd.DataFrame(columns=PREPAYMENTS_ACCRUALS_HEADERS))
    ws.freeze_panes = f"A{data_start_row}"
    return ws


def build_pl_statement_sheet_formulas(wb: Workbook, client_name: str, period_label: str, ref: str, pl_result: StatementResult, refs: DataRefs, header_cells: dict | None = None) -> tuple[str, str | None]:
    """Same summary lines as build_statement_sheet's P&L, but every summary
    figure is a live SUMPRODUCT-by-category formula against DATA_PL, and the
    detail table is a row-for-row cell reference into DATA_PL rather than a
    duplicated literal table. Returns (sheet_name, net-profit cell ref) so
    the Balance Sheet formula sheet can bridge the current year's profit in
    with a real cross-sheet reference instead of a re-computed literal."""
    sheet_name = f"{ref} Profit and Loss"[:31]
    ws = wb.create_sheet(sheet_name)
    row = _write_title(ws, client_name, period_label, "PROFIT AND LOSS ACCOUNT", ref, header_cells=header_cells)

    status_cell = ws.cell(row=row, column=1, value=f"Status: {pl_result.status.upper()} - {pl_result.message}")
    status_cell.font = _status_font(pl_result.status)
    status_cell.fill = _status_fill(pl_result.status)
    status_cell.alignment = Alignment(wrap_text=True)
    ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=6)
    ws.row_dimensions[row].height = 30

    if refs.pl_current is None or refs.pl_current.is_empty():
        ws.cell(row=row + 2, column=1, value="No P&L data uploaded.")
        return sheet_name, None

    table_row = row + 2
    for j, h in enumerate(["Line", "Amount"]):
        ws.cell(row=table_row, column=1 + j, value=h)
    _style_header_row(ws, table_row, 2)

    amount_range = refs.pl_current.col_range("amount")
    category_range = refs.pl_current.col_range("category")

    r = table_row + 1
    turnover_row = r
    ws.cell(row=r, column=1, value="Turnover").border = BORDER
    ws.cell(row=r, column=2, value=sum_of_values(amount_range, category_range, [quote(v) for v in sorted(_PL_TURNOVER)])).number_format = CURRENCY_FMT
    r += 1

    direct_row = r
    ws.cell(row=r, column=1, value="Direct costs").border = BORDER
    ws.cell(row=r, column=2, value=sum_of_values(amount_range, category_range, [quote(v) for v in sorted(_PL_DIRECT_COSTS)])).number_format = CURRENCY_FMT
    r += 1

    gross_row = r
    ws.cell(row=r, column=1, value="GROSS PROFIT").font = BOLD
    gp_cell = ws.cell(row=r, column=2, value=f"=B{turnover_row}+B{direct_row}")
    gp_cell.number_format = CURRENCY_FMT
    gp_cell.font = BOLD
    r += 1

    overheads_row = r
    ws.cell(row=r, column=1, value="Overheads & other expenses").border = BORDER
    oh_cell = ws.cell(row=r, column=2, value=f"=SUM({amount_range})-B{turnover_row}-B{direct_row}")
    oh_cell.number_format = CURRENCY_FMT
    r += 1

    net_row = r
    ws.cell(row=r, column=1, value="NET PROFIT / (LOSS) FOR THE YEAR").font = BOLD
    net_cell = ws.cell(row=r, column=2, value=f"=B{gross_row}+B{overheads_row}")
    net_cell.number_format = CURRENCY_FMT
    net_cell.font = BOLD
    r += 2

    ws.cell(row=r, column=1, value="DETAIL BY ACCOUNT").font = SCHEDULE_FONT
    r += 1
    detail_headers = ["Account Code", "Account Name", "Category", "Amount"]
    for j, h in enumerate(detail_headers):
        ws.cell(row=r, column=1 + j, value=h)
    _style_header_row(ws, r, len(detail_headers))
    first_detail = r + 1
    n = refs.pl_current.last_row - refs.pl_current.first_row + 1
    for i in range(n):
        src = refs.pl_current.first_row + i
        dest = first_detail + i
        for col_idx, field in enumerate(["account_code", "account_name", "category"]):
            ws.cell(row=dest, column=1 + col_idx, value="=" + cell_ref(refs.pl_current.sheet_name, f"{refs.pl_current.columns[field]}{src}")).border = BORDER
        amt_cell = ws.cell(row=dest, column=4, value="=" + cell_ref(refs.pl_current.sheet_name, f"{refs.pl_current.columns['amount']}{src}"))
        amt_cell.number_format = CURRENCY_FMT
        amt_cell.border = BORDER

    ws.freeze_panes = f"A{table_row + 1}"
    return sheet_name, f"B{net_row}"


def build_bs_statement_sheet_formulas(
    wb: Workbook, client_name: str, period_label: str, ref: str, bs_result: StatementResult, refs: DataRefs,
    pl_sheet_name: str | None, pl_net_profit_cell: str | None, header_cells: dict | None = None,
) -> str:
    """Same lines as build_statement_sheet's Balance Sheet, including the
    explicit CHECK row, but computed via live formulas against DATA_BS - and
    the current year's profit is bridged in via a real cross-sheet reference
    to the P&L formula sheet's own NET PROFIT cell, not a re-typed number.
    Hidden column F holds each row's raw (unflipped) signed value, since the
    net-assets/total-equity/CHECK arithmetic needs the raw figures while the
    visible Amount column shows liabilities/equity the conventional way
    round (credits displayed positive)."""
    sheet_name = f"{ref} Balance Sheet"[:31]
    ws = wb.create_sheet(sheet_name)
    row = _write_title(ws, client_name, period_label, "BALANCE SHEET", ref, header_cells=header_cells)

    status_cell = ws.cell(row=row, column=1, value=f"Status: {bs_result.status.upper()} - {bs_result.message}")
    status_cell.font = _status_font(bs_result.status)
    status_cell.fill = _status_fill(bs_result.status)
    status_cell.alignment = Alignment(wrap_text=True)
    ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=6)
    ws.row_dimensions[row].height = 30

    if refs.bs_current is None or refs.bs_current.is_empty():
        ws.cell(row=row + 2, column=1, value="No Balance Sheet data uploaded.")
        return sheet_name

    table_row = row + 2
    for j, h in enumerate(["Line", "Amount"]):
        ws.cell(row=table_row, column=1 + j, value=h)
    _style_header_row(ws, table_row, 2)
    ws.column_dimensions["F"].hidden = True

    amount_range = refs.bs_current.col_range("amount")
    category_range = refs.bs_current.col_range("category")

    def raw_sum(values: set[str]) -> str:
        return sum_of_values(amount_range, category_range, [quote(v) for v in sorted(values)])

    r = table_row + 1
    fixed_row = r
    ws.cell(row=r, column=1, value="Fixed assets").border = BORDER
    ws.cell(row=r, column=6, value=raw_sum(_BS_FIXED_ASSETS))
    ws.cell(row=r, column=2, value=f"=F{r}").number_format = CURRENCY_FMT
    r += 1

    current_assets_row = r
    ws.cell(row=r, column=1, value="Current assets").border = BORDER
    ws.cell(row=r, column=6, value=raw_sum(_BS_CURRENT_ASSETS))
    ws.cell(row=r, column=2, value=f"=F{r}").number_format = CURRENCY_FMT
    r += 1

    total_assets_row = r
    ws.cell(row=r, column=1, value="TOTAL ASSETS").font = BOLD
    ta_cell = ws.cell(row=r, column=2, value=f"=B{fixed_row}+B{current_assets_row}")
    ta_cell.number_format = CURRENCY_FMT
    ta_cell.font = BOLD
    r += 1

    current_liab_row = r
    ws.cell(row=r, column=1, value="Current liabilities").border = BORDER
    ws.cell(row=r, column=6, value=raw_sum(_BS_CURRENT_LIABILITIES))
    ws.cell(row=r, column=2, value=f"=-F{r}").number_format = CURRENCY_FMT
    r += 1

    long_term_row = r
    ws.cell(row=r, column=1, value="Long-term liabilities").border = BORDER
    ws.cell(row=r, column=6, value=raw_sum(_BS_LONG_TERM_LIABILITIES))
    ws.cell(row=r, column=2, value=f"=-F{r}").number_format = CURRENCY_FMT
    r += 1

    total_liab_row = r
    ws.cell(row=r, column=1, value="TOTAL LIABILITIES").font = BOLD
    tl_cell = ws.cell(row=r, column=2, value=f"=-(F{current_liab_row}+F{long_term_row})")
    tl_cell.number_format = CURRENCY_FMT
    tl_cell.font = BOLD
    r += 1

    net_assets_row = r
    ws.cell(row=r, column=1, value="NET ASSETS").font = BOLD
    na_cell = ws.cell(row=r, column=2, value=f"=B{total_assets_row}+F{current_liab_row}+F{long_term_row}")
    na_cell.number_format = CURRENCY_FMT
    na_cell.font = BOLD
    r += 1

    equity_bfwd_row = r
    ws.cell(row=r, column=1, value="Equity brought forward").border = BORDER
    ws.cell(row=r, column=6, value=raw_sum(_BS_EQUITY))
    ws.cell(row=r, column=2, value=f"=-F{r}").number_format = CURRENCY_FMT
    r += 1

    profit_row = r
    ws.cell(row=r, column=1, value="Profit/(loss) for the year (per P&L, not yet closed in the TB)").border = BORDER
    net_profit_ref = ("=" + cell_ref(pl_sheet_name, pl_net_profit_cell)) if (pl_sheet_name and pl_net_profit_cell) else "=0"
    ws.cell(row=r, column=6, value=f"=-({net_profit_ref[1:]})")  # raw equity_current_year: a profit increases (credit) equity, negative in this convention
    profit_cell = ws.cell(row=r, column=2, value=net_profit_ref)
    profit_cell.number_format = CURRENCY_FMT
    r += 1

    total_equity_row = r
    ws.cell(row=r, column=1, value="TOTAL EQUITY").font = BOLD
    ws.cell(row=r, column=6, value=f"=F{equity_bfwd_row}+F{profit_row}")
    te_cell = ws.cell(row=r, column=2, value=f"=-F{r}")
    te_cell.number_format = CURRENCY_FMT
    te_cell.font = BOLD
    r += 1

    check_row = r
    ws.cell(row=r, column=1, value="CHECK: Net Assets - Total Equity (should be £0)").font = BOLD
    check_cell = ws.cell(row=r, column=2, value=f"=B{net_assets_row}+F{total_equity_row}")
    check_cell.number_format = CURRENCY_FMT
    check_cell.font = BOLD
    if bs_result.status != "ok":
        for c in (1, 2):
            ws.cell(row=r, column=c).fill = PatternFill("solid", fgColor=AMBER)

    r += 2
    if bs_result.unrecognized_detail is not None and not bs_result.unrecognized_detail.empty:
        # Points straight at the account(s) most likely causing the gap
        # above, instead of leaving a preparer to scan every row of
        # DETAIL BY ACCOUNT for an unrecognised Category value.
        note_cell = ws.cell(row=r, column=1, value="ACCOUNTS WITH AN UNRECOGNISED ACCOUNT TYPE (excluded from every total above)")
        note_cell.font = SCHEDULE_FONT
        note_cell.fill = PatternFill("solid", fgColor=AMBER)
        ws.merge_cells(start_row=r, start_column=1, end_row=r, end_column=4)
        r = _write_dataframe(ws, bs_result.unrecognized_detail, start_row=r + 1) + 1

    ws.cell(row=r, column=1, value="DETAIL BY ACCOUNT").font = SCHEDULE_FONT
    r += 1
    detail_headers = ["Account Code", "Account Name", "Category", "Amount"]
    for j, h in enumerate(detail_headers):
        ws.cell(row=r, column=1 + j, value=h)
    _style_header_row(ws, r, len(detail_headers))
    first_detail = r + 1
    n = refs.bs_current.last_row - refs.bs_current.first_row + 1
    for i in range(n):
        src = refs.bs_current.first_row + i
        dest = first_detail + i
        for col_idx, field in enumerate(["account_code", "account_name", "category"]):
            ws.cell(row=dest, column=1 + col_idx, value="=" + cell_ref(refs.bs_current.sheet_name, f"{refs.bs_current.columns[field]}{src}")).border = BORDER
        amt_cell = ws.cell(row=dest, column=4, value="=" + cell_ref(refs.bs_current.sheet_name, f"{refs.bs_current.columns['amount']}{src}"))
        amt_cell.number_format = CURRENCY_FMT
        amt_cell.border = BORDER

    ws.freeze_panes = f"A{table_row + 1}"
    return sheet_name


def build_fixed_asset_category_sheet_formulas(
    wb: Workbook, client_name: str, period_label: str, ref: str, result: FixedAssetResult, refs: DataRefs,
    grouped_codes: dict[str, dict[str, list[str]]], header_cells: dict | None = None, materiality: float = MATERIALITY_AMOUNT,
):
    """Formula-linked version of the category-level fixed asset rollforward:
    same cost/depreciation/NBV columns as the Python-computed sheet, but
    every b/fwd, c/fwd, additions and depreciation figure is a live
    SUMPRODUCT formula against DATA_TB_Current/DATA_TB_Comparative/
    DATA_Nominal, OR'd across every account code Python grouped into that
    category (grouped_codes - see fixed_assets.group_fixed_asset_codes).
    Python still decides the category grouping itself (a text-parsing
    problem, not something an Excel formula should attempt), but every
    number in the rollforward recalculates from the raw data."""
    sheet_name = f"{ref} Fixed Asset Register (Category)"[:31]
    ws = wb.create_sheet(sheet_name)
    row = _write_title(ws, client_name, period_label, "FIXED ASSET REGISTER (CATEGORY SUMMARY)", ref, header_cells=header_cells)

    status_cell = ws.cell(row=row, column=1, value=f"Status: {result.status.upper()} - {result.message}")
    status_cell.font = _status_font(result.status)
    status_cell.fill = _status_fill(result.status)
    status_cell.alignment = Alignment(wrap_text=True)
    ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=8)
    ws.row_dimensions[row].height = 30

    if result.detail.empty or refs.tb_current is None:
        ws.cell(row=row + 2, column=1, value="No Fixed Asset accounts found in the trial balance.")
        return sheet_name

    table_row = row + 2
    headers = [
        "Category", "Cost b/fwd", "Additions", "Disposals (cost)", "Cost c/fwd (per TB)", "Cost diff",
        "Acc. depreciation b/fwd", "Depreciation charge", "Depreciation on disposals", "Acc. depreciation c/fwd (per TB)",
        "Depreciation diff", "NBV b/fwd", "NBV c/fwd",
        "System est. method", "System est. rate %", "System est. depreciation", "Booked vs system est. (diff)",
    ]
    for j, h in enumerate(headers):
        ws.cell(row=table_row, column=1 + j, value=h)
    _style_header_row(ws, table_row, len(headers))

    tb_c_bal, tb_c_code = refs.tb_current.col_range("balance"), refs.tb_current.col_range("account_code")
    tb_p_bal, tb_p_code = (refs.tb_comparative.col_range("balance"), refs.tb_comparative.col_range("account_code")) if refs.tb_comparative else (None, None)
    nom_debit, nom_credit, nom_code = (
        (refs.nominal_current.col_range("debit"), refs.nominal_current.col_range("credit"), refs.nominal_current.col_range("account_code"))
        if refs.nominal_current else (None, None, None)
    )

    def or_sum(sum_range, criteria_range, codes: list[str]) -> str:
        if sum_range is None or not codes:
            return "=0"
        return sum_of_values(sum_range, criteria_range, [quote(c) for c in codes])

    r = table_row + 1
    for category in result.detail["Category"]:
        codes = grouped_codes.get(category, {"cost": [], "depreciation": []})
        cost_codes, dep_codes = codes["cost"], codes["depreciation"]
        row_data = result.detail[result.detail["Category"] == category].iloc[0]

        ws.cell(row=r, column=1, value=category).border = BORDER

        b_fwd_cell = ws.cell(row=r, column=2, value=or_sum(tb_p_bal, tb_p_code, cost_codes))
        b_fwd_cell.number_format = CURRENCY_FMT
        add_cell = ws.cell(row=r, column=3, value=or_sum(nom_debit, nom_code, cost_codes))
        add_cell.number_format = CURRENCY_FMT
        disp_cell = ws.cell(row=r, column=4, value=or_sum(nom_credit, nom_code, cost_codes))
        disp_cell.number_format = CURRENCY_FMT
        c_fwd_cell = ws.cell(row=r, column=5, value=or_sum(tb_c_bal, tb_c_code, cost_codes))
        c_fwd_cell.number_format = CURRENCY_FMT
        diff_cell = ws.cell(row=r, column=6, value=f"=(B{r}+C{r}-D{r})-E{r}")
        diff_cell.number_format = CURRENCY_FMT

        dep_b_fwd_raw = or_sum(tb_p_bal, tb_p_code, dep_codes)
        dep_b_fwd_cell = ws.cell(row=r, column=7, value=f"=-({dep_b_fwd_raw[1:]})")
        dep_b_fwd_cell.number_format = CURRENCY_FMT
        dep_charge_cell = ws.cell(row=r, column=8, value=or_sum(nom_credit, nom_code, dep_codes))
        dep_charge_cell.number_format = CURRENCY_FMT
        dep_disp_cell = ws.cell(row=r, column=9, value=or_sum(nom_debit, nom_code, dep_codes))
        dep_disp_cell.number_format = CURRENCY_FMT
        dep_c_fwd_raw = or_sum(tb_c_bal, tb_c_code, dep_codes)
        dep_c_fwd_cell = ws.cell(row=r, column=10, value=f"=-({dep_c_fwd_raw[1:]})")
        dep_c_fwd_cell.number_format = CURRENCY_FMT
        dep_diff_cell = ws.cell(row=r, column=11, value=f"=(G{r}+H{r}-I{r})-J{r}")
        dep_diff_cell.number_format = CURRENCY_FMT

        nbv_b_fwd_cell = ws.cell(row=r, column=12, value=f"=B{r}-G{r}")
        nbv_b_fwd_cell.number_format = CURRENCY_FMT
        nbv_c_fwd_cell = ws.cell(row=r, column=13, value=f"=E{r}-J{r}")
        nbv_c_fwd_cell.number_format = CURRENCY_FMT

        # System-estimate columns are Python-side heuristic values (a
        # default rate inferred from the category name - see
        # fixed_assets.DEFAULT_CATEGORY_DEPRECIATION), not raw-data
        # recalculations, so unlike every other column here they're
        # written as plain values rather than SUMPRODUCT formulas.
        ws.cell(row=r, column=14, value=row_data["System est. method"]).border = BORDER
        rate_cell = ws.cell(row=r, column=15, value=row_data["System est. rate %"])
        rate_cell.border = BORDER
        est_dep_cell = ws.cell(row=r, column=16, value=row_data["System est. depreciation"])
        est_dep_cell.number_format = CURRENCY_FMT
        est_diff_cell = ws.cell(row=r, column=17, value=row_data["Booked vs system est. (diff)"])
        est_diff_cell.number_format = CURRENCY_FMT

        flagged = abs(row_data["Cost diff"]) > materiality or abs(row_data["Depreciation diff"]) > materiality
        if flagged:
            for c in (6, 11):
                ws.cell(row=r, column=c).fill = PatternFill("solid", fgColor=AMBER)
        r += 1

    next_row = table_row + len(result.detail) + 2
    if result.extra_detail is not None and not result.extra_detail.empty:
        ws.cell(row=next_row, column=1, value=result.extra_detail_label.upper()).font = SCHEDULE_FONT
        _write_dataframe(ws, result.extra_detail, start_row=next_row + 1)

    ws.freeze_panes = f"A{table_row + 1}"
    return sheet_name


def build_matrix_sheet(wb: Workbook, client_name: str, current_label: str, ref: str, result: MatrixResult, header_cells: dict | None = None):
    sheet_name = f"{ref} {result.account_name} Analysis"[:31]
    ws = wb.create_sheet(sheet_name)
    title = f"NOMINAL ACTIVITY ANALYSIS - {result.account_name} ({result.account_code})"
    row = _write_title(ws, client_name, current_label, title, ref, header_cells=header_cells)

    status_cell = ws.cell(row=row, column=1, value=f"Status: {result.status.upper()} - {result.message}")
    status_cell.font = _status_font(result.status)
    status_cell.fill = _status_fill(result.status)
    status_cell.alignment = Alignment(wrap_text=True)
    ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=8)
    ws.row_dimensions[row].height = 30

    table_row = row + 2
    if result.matrix is None or result.matrix.empty:
        ws.cell(row=table_row, column=1, value="No data available.")
        return
    df = result.matrix.rename(columns={"date": "Date", "reference": "Reference", "description": "Description", "contact": "Contact"})
    next_row = _write_dataframe(ws, df, start_row=table_row)

    if not result.extra_detail.empty:
        ws.cell(row=next_row + 1, column=1, value=result.extra_detail_label.upper()).font = SCHEDULE_FONT
        _write_dataframe(ws, result.extra_detail, start_row=next_row + 2)

    ws.freeze_panes = f"A{table_row + 1}"


def build_matrix_sheet_formulas(
    wb: Workbook, client_name: str, current_label: str, ref: str, result: MatrixResult, refs: DataRefs,
    nominal_current: pd.DataFrame, header_cells: dict | None = None,
):
    """Formula-linked version of the nominal activity matrix: same
    (date/reference/description/contact) x contra-account pivot, but every
    cell is a live SUMPRODUCT re-summing the DATA_Nominal 'net' column for
    exactly the row_ids Python bucketed into that cell - see
    nominal_matrix.build_matrix_row_groups(). Python still decides the
    bucketing itself (which contra account each transaction belongs to, and
    which accounts make the top-N-by-value cut vs fold into OTHER - a
    text/ranking decision, not something an Excel formula should attempt),
    but the amount in every cell recalculates from the raw data, and the
    row/column totals and the DIFF self-check are formulas too."""
    sheet_name = f"{ref} {result.account_name} Analysis"[:31]
    ws = wb.create_sheet(sheet_name)
    title = f"NOMINAL ACTIVITY ANALYSIS - {result.account_name} ({result.account_code})"
    row = _write_title(ws, client_name, current_label, title, ref, header_cells=header_cells)

    status_cell = ws.cell(row=row, column=1, value=f"Status: {result.status.upper()} - {result.message}")
    status_cell.font = _status_font(result.status)
    status_cell.fill = _status_fill(result.status)
    status_cell.alignment = Alignment(wrap_text=True)
    ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=8)
    ws.row_dimensions[row].height = 30

    table_row = row + 2
    if refs.nominal_current is None:
        ws.cell(row=table_row, column=1, value="No data available.")
        return sheet_name

    pivot_rows, col_names = build_matrix_row_groups(result.account_code, with_row_ids(nominal_current))
    if not pivot_rows:
        ws.cell(row=table_row, column=1, value="No data available.")
        return sheet_name

    headers = ["Date", "Reference", "Description", "Contact", *col_names, "TOTAL", "DIFF"]
    for j, h in enumerate(headers):
        ws.cell(row=table_row, column=1 + j, value=h)
    _style_header_row(ws, table_row, len(headers))

    net_range = refs.nominal_current.col_range("net")
    row_id_range = refs.nominal_current.col_range("row_id")
    first_col = 5  # after Date/Reference/Description/Contact
    total_col = first_col + len(col_names)
    diff_col = total_col + 1

    r = table_row + 1
    for pivot_row in pivot_rows:
        ws.cell(row=r, column=1, value=pivot_row["date"]).border = BORDER
        ws.cell(row=r, column=2, value=pivot_row["reference"]).border = BORDER
        ws.cell(row=r, column=3, value=pivot_row["description"]).border = BORDER
        ws.cell(row=r, column=4, value=pivot_row["contact"]).border = BORDER

        all_row_ids: list = []
        for j, col in enumerate(col_names):
            row_ids = pivot_row["row_ids_by_column"].get(col, [])
            all_row_ids.extend(row_ids)
            formula = sum_of_values(net_range, row_id_range, [literal(rid) for rid in row_ids]) if row_ids else "=0"
            cell = ws.cell(row=r, column=first_col + j, value=formula)
            cell.number_format = CURRENCY_FMT
            cell.border = BORDER

        total_col_letters = get_column_letter(first_col), get_column_letter(total_col - 1)
        total_cell = ws.cell(row=r, column=total_col, value=f"=SUM({total_col_letters[0]}{r}:{total_col_letters[1]}{r})")
        total_cell.number_format = CURRENCY_FMT
        total_cell.font = BOLD

        actual_formula = sum_of_values(net_range, row_id_range, [literal(rid) for rid in all_row_ids]) if all_row_ids else "=0"
        diff_cell = ws.cell(row=r, column=diff_col, value=f"={get_column_letter(total_col)}{r}-({actual_formula[1:]})")
        diff_cell.number_format = CURRENCY_FMT
        r += 1

    if not result.extra_detail.empty:
        ws.cell(row=r + 1, column=1, value=result.extra_detail_label.upper()).font = SCHEDULE_FONT
        _write_dataframe(ws, result.extra_detail, start_row=r + 2)

    ws.freeze_panes = f"A{table_row + 1}"
    return sheet_name


def build_asset_register_sheet_formulas(
    wb: Workbook, client_name: str, current_label: str, ref: str, result: AssetRegisterResult, refs: DataRefs,
    header_cells: dict | None = None, materiality: float = MATERIALITY_AMOUNT,
):
    """Formula-linked version of the asset-level fixed asset register: each
    still-held asset's cost, brought-forward accumulated depreciation and
    depreciation rate are live SUMPRODUCT lookups against
    DATA_FixedAssetRegister keyed on the asset's own Asset ID (unique per
    row, same assumption a rollforward already has to make for the ID to
    mean anything), and every downstream figure - this year's depreciation
    charge, accumulated depreciation c/fwd, NBV b/fwd and c/fwd, and the
    register-vs-TB total/variance in the summary block - recalculates from
    those looked-up cells and from DATA_TB_Current rather than a
    Python-computed literal.

    Python still decides which assets are still held (parsing the
    register's own free-text "Disposed?" column - see
    _parse_disposed_flag - is exactly the kind of text decision this
    codebase always keeps in Python, same as category grouping and contra
    bucketing elsewhere) and which depreciation method applies
    (straight_line vs reducing_balance, written as a plain value, same
    treatment as the category-level sheet's "System est. method" column) -
    the IF() branch on that Python-decided method is the only place this
    sheet's formulas make a choice at all; the depreciation maths itself is
    fully live, prorated by the same period_fraction Python used (embedded
    as a literal - a per-job constant fixed for the whole generate() run,
    not row data, so there's nothing for a formula to look up).

    New additions and possible disposals (including the disposal asset-ID
    suggestion) stay Python-computed values, same as the category-level
    sheet's system-estimate columns - they're either not yet real register
    entries (additions) or free-text advisory content (disposal
    suggestions), neither is a number an Excel formula should derive."""
    ws = wb.create_sheet(f"{ref} Fixed Asset Register"[:31])
    row = _write_title(ws, client_name, current_label, "FIXED ASSET REGISTER (ASSET DETAIL)", ref, header_cells=header_cells)

    status_cell = ws.cell(row=row, column=1, value=f"Status: {result.status.upper()} - {result.message}")
    status_cell.font = _status_font(result.status)
    status_cell.fill = _status_fill(result.status)
    status_cell.alignment = Alignment(wrap_text=True)
    ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=8)
    ws.row_dimensions[row].height = 30

    r = row + 2
    if result.asset_schedule.empty or refs.fixed_asset_register is None:
        if not result.summary.empty:
            r = _write_dataframe(ws, result.summary, start_row=r)
        if not result.asset_schedule.empty:
            ws.cell(row=r, column=1, value="ASSET SCHEDULE").font = SCHEDULE_FONT
            r = _write_dataframe(ws, result.asset_schedule, start_row=r + 1)
        if result.summary.empty and result.asset_schedule.empty:
            ws.cell(row=r, column=1, value="No data available.")
        ws.freeze_panes = f"A{row + 1}"
        return

    fa_id = refs.fixed_asset_register.col_range("asset_id")
    fa_cost = refs.fixed_asset_register.col_range("cost")
    fa_rate = refs.fixed_asset_register.col_range("depreciation_rate")
    fa_acc_dep = refs.fixed_asset_register.col_range("accumulated_depreciation_b_fwd")

    def lookup(value_range: str, asset_id) -> str:
        return sumifs_exact(value_range, (fa_id, quote(asset_id)))

    table_row = r + 2
    headers = [
        "Asset ID", "Description", "Category", "Date Acquired", "Cost", "Method", "Rate %",
        "Acc. Dep. b/fwd", "Depreciation Charge", "Acc. Dep. c/fwd", "NBV b/fwd", "NBV c/fwd",
    ]
    for j, h in enumerate(headers):
        ws.cell(row=table_row, column=1 + j, value=h)
    _style_header_row(ws, table_row, len(headers))

    first_data_row = table_row + 1
    rr = first_data_row
    for _, asset in result.asset_schedule.iterrows():
        asset_id = asset["Asset ID"]
        ws.cell(row=rr, column=1, value=asset_id).border = BORDER
        ws.cell(row=rr, column=2, value=asset["Description"]).border = BORDER
        ws.cell(row=rr, column=3, value=asset["Category"]).border = BORDER
        ws.cell(row=rr, column=4, value=asset["Date Acquired"]).border = BORDER

        cost_cell = ws.cell(row=rr, column=5, value=lookup(fa_cost, asset_id))
        cost_cell.number_format = CURRENCY_FMT
        cost_cell.border = BORDER
        ws.cell(row=rr, column=6, value=asset["Method"]).border = BORDER
        rate_cell = ws.cell(row=rr, column=7, value=lookup(fa_rate, asset_id))
        rate_cell.border = BORDER
        acc_dep_b_cell = ws.cell(row=rr, column=8, value=lookup(fa_acc_dep, asset_id))
        acc_dep_b_cell.number_format = CURRENCY_FMT
        acc_dep_b_cell.border = BORDER

        cost_ref, method_ref, rate_ref, acc_dep_b_ref = f"E{rr}", f"F{rr}", f"G{rr}", f"H{rr}"
        base = f"IF({method_ref}={quote(STRAIGHT_LINE)},{cost_ref},{cost_ref}-{acc_dep_b_ref})"
        charge_cell = ws.cell(row=rr, column=9, value=f"=ROUND(MAX({base},0)*({rate_ref}/100)*{literal(result.period_fraction)},2)")
        charge_cell.number_format = CURRENCY_FMT
        charge_cell.border = BORDER

        charge_ref = f"I{rr}"
        acc_dep_c_cell = ws.cell(row=rr, column=10, value=f"=MIN({cost_ref},{acc_dep_b_ref}+{charge_ref})")
        acc_dep_c_cell.number_format = CURRENCY_FMT
        acc_dep_c_cell.border = BORDER

        nbv_b_cell = ws.cell(row=rr, column=11, value=f"={cost_ref}-{acc_dep_b_ref}")
        nbv_b_cell.number_format = CURRENCY_FMT
        nbv_b_cell.border = BORDER
        acc_dep_c_ref = f"J{rr}"
        nbv_c_cell = ws.cell(row=rr, column=12, value=f"={cost_ref}-{acc_dep_c_ref}")
        nbv_c_cell.number_format = CURRENCY_FMT
        nbv_c_cell.border = BORDER
        rr += 1
    last_data_row = rr - 1

    r = last_data_row + 2
    additions_total_formula = "0"
    if not result.new_additions.empty:
        ws.cell(row=r, column=1, value="NEW ADDITIONS FOUND IN NOMINAL ACTIVITY - NOT YET IN REGISTER").font = SCHEDULE_FONT
        additions_header_row = r + 1
        r = _write_dataframe(ws, result.new_additions, start_row=additions_header_row)
        cost_col_idx = list(result.new_additions.columns).index("Cost") + 1
        cost_col_letter = get_column_letter(cost_col_idx)
        additions_cost_range = f"{cost_col_letter}{additions_header_row + 1}:{cost_col_letter}{additions_header_row + len(result.new_additions)}"
        additions_total_formula = f"SUM({additions_cost_range})"

    if not result.possible_disposals.empty:
        ws.cell(row=r, column=1, value="POSSIBLE DISPOSALS (CREDIT MOVEMENTS ON FIXED ASSET COST CODES)").font = SCHEDULE_FONT
        r = _write_dataframe(ws, result.possible_disposals, start_row=r + 1)

    # Summary block, written last (below the detail it references) so
    # every total is a live formula against the schedule/additions ranges
    # above and DATA_TB_Current, rather than the Python-computed figures
    # already carried in result.summary.
    if not result.summary.empty:
        r += 1
        ws.cell(row=r, column=1, value="SUMMARY").font = SCHEDULE_FONT
        r += 1
        summary_headers = ["Total cost (register + unrecorded additions)", "Total accumulated depreciation", "Total NBV (register)", "TB fixed asset net balance", "Variance"]
        for j, h in enumerate(summary_headers):
            ws.cell(row=r, column=1 + j, value=h)
        _style_header_row(ws, r, len(summary_headers))
        r += 1
        cost_range = f"E{first_data_row}:E{last_data_row}"
        acc_dep_c_range = f"J{first_data_row}:J{last_data_row}"
        total_cost_cell = ws.cell(row=r, column=1, value=f"=SUM({cost_range})+{additions_total_formula}")
        total_cost_cell.number_format = CURRENCY_FMT
        total_acc_dep_cell = ws.cell(row=r, column=2, value=f"=SUM({acc_dep_c_range})")
        total_acc_dep_cell.number_format = CURRENCY_FMT
        total_nbv_cell = ws.cell(row=r, column=3, value=f"=A{r}-B{r}")
        total_nbv_cell.number_format = CURRENCY_FMT
        if refs.tb_current is not None:
            tb_fa_formula = sumifs_exact(refs.tb_current.col_range("balance"), (refs.tb_current.col_range("account_type"), quote("Fixed Asset")))
            tb_nbv_cell = ws.cell(row=r, column=4, value=tb_fa_formula)
            tb_nbv_cell.number_format = CURRENCY_FMT
            variance_cell = ws.cell(row=r, column=5, value=f"=C{r}-D{r}")
            variance_cell.number_format = CURRENCY_FMT
            if abs(result.summary.iloc[0]["Variance"] or 0) > materiality:
                variance_cell.fill = PatternFill("solid", fgColor=AMBER)
        for c in range(1, 6):
            ws.cell(row=r, column=c).border = BORDER

    ws.freeze_panes = f"A{table_row + 1}"


def build_asset_register_sheet(wb: Workbook, client_name: str, current_label: str, ref: str, result: AssetRegisterResult, header_cells: dict | None = None):
    ws = wb.create_sheet(f"{ref} Fixed Asset Register"[:31])
    row = _write_title(ws, client_name, current_label, "FIXED ASSET REGISTER (ASSET DETAIL)", ref, header_cells=header_cells)

    status_cell = ws.cell(row=row, column=1, value=f"Status: {result.status.upper()} - {result.message}")
    status_cell.font = _status_font(result.status)
    status_cell.fill = _status_fill(result.status)
    status_cell.alignment = Alignment(wrap_text=True)
    ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=8)
    ws.row_dimensions[row].height = 30

    r = row + 2
    if not result.summary.empty:
        r = _write_dataframe(ws, result.summary, start_row=r)

    if not result.asset_schedule.empty:
        ws.cell(row=r, column=1, value="ASSET SCHEDULE").font = SCHEDULE_FONT
        r = _write_dataframe(ws, result.asset_schedule, start_row=r + 1)

    if not result.new_additions.empty:
        ws.cell(row=r, column=1, value="NEW ADDITIONS FOUND IN NOMINAL ACTIVITY - NOT YET IN REGISTER").font = SCHEDULE_FONT
        r = _write_dataframe(ws, result.new_additions, start_row=r + 1)

    if not result.possible_disposals.empty:
        ws.cell(row=r, column=1, value="POSSIBLE DISPOSALS (CREDIT MOVEMENTS ON FIXED ASSET COST CODES)").font = SCHEDULE_FONT
        r = _write_dataframe(ws, result.possible_disposals, start_row=r + 1)

    if result.summary.empty and result.asset_schedule.empty:
        ws.cell(row=r, column=1, value="No data available.")
    ws.freeze_panes = f"A{row + 1}"


def build_closing_register_sheet(wb: Workbook, client_name: str, current_label: str, ref: str, closing_register: pd.DataFrame, header_cells: dict | None = None):
    """Same presentation/column layout as the prior-year register upload,
    so this sheet's contents can be taken straight into next year's job as
    its opening register - no reformatting needed."""
    ws = wb.create_sheet(f"{ref} FA Register (closing)"[:31])
    row = _write_title(ws, client_name, current_label, "FIXED ASSET REGISTER - CLOSING POSITION (FOR NEXT YEAR'S OPENING UPLOAD)", ref, header_cells=header_cells)
    if closing_register.empty:
        ws.cell(row=row, column=1, value="No data available.")
        return
    _write_dataframe(ws, closing_register, start_row=row)
    ws.freeze_panes = f"A{row + 1}"


def build_corporation_tax_sheet(wb: Workbook, client_name: str, current_label: str, ref: str, ct: CTComputation, header_cells: dict | None = None):
    ws = wb.create_sheet(f"{ref} Corporation Tax"[:31])
    row = _write_title(ws, client_name, current_label, "CORPORATION TAX COMPUTATION", ref, header_cells=header_cells)

    status_cell = ws.cell(row=row, column=1, value=f"Status: {ct.status.upper()} - {ct.message}")
    status_cell.font = _status_font(ct.status)
    status_cell.fill = _status_fill(ct.status)
    status_cell.alignment = Alignment(wrap_text=True)
    ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=4)
    ws.row_dimensions[row].height = 30

    r = row + 2
    rates = ct.rates_used
    lines = [
        ("Profit per accounts", ct.accounting_profit, False),
        ("Add: disallowable expenses (preparer input)", ct.disallowable_additions, False),
        ("Less: capital allowances (preparer input)", -ct.capital_allowances, False),
        ("TAXABLE TOTAL PROFITS", ct.taxable_profit, True),
        ("Augmented profits (for rate banding)", ct.augmented_profits, False),
        ("Associated companies", ct.associated_companies, False),
        ("Accounting period (days)", ct.period_days, False),
        ("Small profits rate threshold (scaled)", ct.lower_limit, False),
        ("Main rate threshold (scaled)", ct.upper_limit, False),
        ("Rate band applied", ct.band, False),
        ("Marginal relief", ct.marginal_relief, False),
        ("CORPORATION TAX CHARGE (computed)", ct.tax_charge, True),
        ("Tax charge per accounts (TB)", ct.booked_tax_charge if ct.booked_tax_charge is not None else "not found in TB", False),
        ("Variance", ct.variance if ct.variance is not None else "", False),
    ]
    for label, value, bold in lines:
        c1 = ws.cell(row=r, column=1, value=label)
        c2 = ws.cell(row=r, column=2, value=value)
        c1.border = BORDER
        c2.border = BORDER
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            c2.number_format = CURRENCY_FMT
        if bold:
            c1.font = BOLD
            c2.font = BOLD
        r += 1

    r += 1
    ws.cell(row=r, column=1, value=f"Rates used: small profits {rates.small_profits_rate:.0%}, main rate {rates.main_rate:.0%}, "
                                    f"thresholds £{rates.lower_limit:,.0f}/£{rates.upper_limit:,.0f}, marginal relief fraction {rates.marginal_relief_fraction:.4f}").font = SUBTITLE_FONT
    r += 1
    ws.cell(row=r, column=1, value=f"Rates last verified {rates.as_at} against {rates.source} - confirm current before relying on this for a filing.").font = SUBTITLE_FONT

    ws.column_dimensions["A"].width = 42
    ws.column_dimensions["B"].width = 20


PERCENT_FMT = "0.00%"


def build_corporation_tax_sheet_formulas(
    wb: Workbook, client_name: str, current_label: str, ref: str, ct: CTComputation,
    pl_sheet_name: str | None = None, pl_net_profit_cell: str | None = None, header_cells: dict | None = None,
    tb_current: pd.DataFrame | None = None, tb_comparative: pd.DataFrame | None = None, nominal_current: pd.DataFrame | None = None,
) -> str:
    """Same proforma as build_corporation_tax_sheet, but every computed line
    (taxable profit, the scaled thresholds, the rate band, marginal relief,
    the tax charge, the variance) is a live formula, and the rates that
    drive them (small profits rate, main rate, thresholds, marginal relief
    fraction) are written as their own cells lower on the sheet and
    referenced by formula rather than baked into the computation as
    literals - so re-pointing this sheet at next year's rates is a matter
    of editing those cells, not regenerating the workbook.

    "Profit per accounts" is a live cross-sheet reference to the P&L
    formula sheet's own NET PROFIT cell when one is supplied, continuing
    the same cross-sheet linking used for the Balance Sheet.

    Simplification: "Augmented profits" always formula-links to the taxable
    profit cell on this sheet (the common case - no associated companies'
    profits to add in). Overriding augmented profits separately from
    taxable profit is a rarely-used HMRC provision not yet surfaced in the
    app's inputs (see README known limitations), so it isn't represented
    as an independent formula-editable cell here."""
    sheet_name = f"{ref} Corporation Tax"[:31]
    ws = wb.create_sheet(sheet_name)
    row = _write_title(ws, client_name, current_label, "CORPORATION TAX COMPUTATION", ref, header_cells=header_cells)

    status_cell = ws.cell(row=row, column=1, value=f"Status: {ct.status.upper()} - {ct.message}")
    status_cell.font = _status_font(ct.status)
    status_cell.fill = _status_fill(ct.status)
    status_cell.alignment = Alignment(wrap_text=True)
    ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=4)
    ws.row_dimensions[row].height = 30

    rates = ct.rates_used
    r = row + 2

    profit_row = r
    ws.cell(row=r, column=1, value="Profit per accounts").border = BORDER
    if pl_sheet_name and pl_net_profit_cell:
        profit_cell = ws.cell(row=r, column=2, value="=" + cell_ref(pl_sheet_name, pl_net_profit_cell))
    else:
        profit_cell = ws.cell(row=r, column=2, value=ct.accounting_profit)
    profit_cell.number_format = CURRENCY_FMT
    profit_cell.border = BORDER
    r += 1

    disallow_row = r
    ws.cell(row=r, column=1, value="Add: disallowable expenses (preparer input)").border = BORDER
    disallow_cell = ws.cell(row=r, column=2, value=ct.disallowable_additions)
    disallow_cell.number_format = CURRENCY_FMT
    disallow_cell.border = BORDER
    r += 1

    capex_row = r
    ws.cell(row=r, column=1, value="Less: capital allowances (preparer input)").border = BORDER
    ws.cell(row=r, column=6, value=ct.capital_allowances)  # hidden raw (positive) figure
    capex_cell = ws.cell(row=r, column=2, value=f"=-F{r}")
    capex_cell.number_format = CURRENCY_FMT
    capex_cell.border = BORDER
    r += 1

    taxable_row = r
    ws.cell(row=r, column=1, value="TAXABLE TOTAL PROFITS").font = BOLD
    taxable_cell = ws.cell(row=r, column=2, value=f"=B{profit_row}+B{disallow_row}+B{capex_row}")
    taxable_cell.number_format = CURRENCY_FMT
    taxable_cell.font = BOLD
    r += 1

    augmented_row = r
    ws.cell(row=r, column=1, value="Augmented profits (for rate banding)").border = BORDER
    augmented_cell = ws.cell(row=r, column=2, value=f"=B{taxable_row}")
    augmented_cell.number_format = CURRENCY_FMT
    augmented_cell.border = BORDER
    r += 1

    assoc_row = r
    ws.cell(row=r, column=1, value="Associated companies").border = BORDER
    ws.cell(row=r, column=2, value=ct.associated_companies).border = BORDER
    r += 1

    period_row = r
    ws.cell(row=r, column=1, value="Accounting period (days)").border = BORDER
    ws.cell(row=r, column=2, value=ct.period_days).border = BORDER
    r += 1

    lower_row = r
    ws.cell(row=r, column=1, value="Small profits rate threshold (scaled)").border = BORDER
    r += 1

    upper_row = r
    ws.cell(row=r, column=1, value="Main rate threshold (scaled)").border = BORDER
    r += 1

    band_row = r
    ws.cell(row=r, column=1, value="Rate band applied").border = BORDER
    r += 1

    relief_row = r
    ws.cell(row=r, column=1, value="Marginal relief").border = BORDER
    r += 1

    charge_row = r
    ws.cell(row=r, column=1, value="CORPORATION TAX CHARGE (computed)").font = BOLD
    r += 1

    booked_row = r
    ws.cell(row=r, column=1, value="Tax charge per accounts (TB)").border = BORDER
    if ct.booked_tax_charge is not None:
        booked_cell = ws.cell(row=r, column=2, value=ct.booked_tax_charge)
        booked_cell.number_format = CURRENCY_FMT
    else:
        ws.cell(row=r, column=2, value="not found in TB")
    ws.cell(row=r, column=2).border = BORDER
    r += 1

    variance_row = r
    ws.cell(row=r, column=1, value="Variance").border = BORDER
    r += 2

    ws.cell(row=r, column=1, value="RATES USED (edit here to re-point this sheet at a future year's rates)").font = SCHEDULE_FONT
    r += 1
    small_rate_row = r
    ws.cell(row=r, column=1, value="Small profits rate").border = BORDER
    small_rate_cell = ws.cell(row=r, column=2, value=rates.small_profits_rate)
    small_rate_cell.number_format = PERCENT_FMT
    small_rate_cell.border = BORDER
    r += 1
    main_rate_row = r
    ws.cell(row=r, column=1, value="Main rate").border = BORDER
    main_rate_cell = ws.cell(row=r, column=2, value=rates.main_rate)
    main_rate_cell.number_format = PERCENT_FMT
    main_rate_cell.border = BORDER
    r += 1
    lower_const_row = r
    ws.cell(row=r, column=1, value="Small profits rate threshold (unscaled)").border = BORDER
    lower_const_cell = ws.cell(row=r, column=2, value=rates.lower_limit)
    lower_const_cell.number_format = CURRENCY_FMT
    lower_const_cell.border = BORDER
    r += 1
    upper_const_row = r
    ws.cell(row=r, column=1, value="Main rate threshold (unscaled)").border = BORDER
    upper_const_cell = ws.cell(row=r, column=2, value=rates.upper_limit)
    upper_const_cell.number_format = CURRENCY_FMT
    upper_const_cell.border = BORDER
    r += 1
    fraction_row = r
    ws.cell(row=r, column=1, value="Marginal relief fraction").border = BORDER
    fraction_cell = ws.cell(row=r, column=2, value=rates.marginal_relief_fraction)
    fraction_cell.border = BORDER
    r += 1
    ws.cell(row=r, column=1, value=f"Rates last verified {rates.as_at} against {rates.source} - confirm current before relying on this for a filing.").font = SUBTITLE_FONT

    scale = f"(1+B{assoc_row})"
    period_fraction = f"MIN(1,MAX(0,B{period_row}/365))"
    lower_cell = ws.cell(row=lower_row, column=2, value=f"=ROUND(B{lower_const_row}/{scale}*{period_fraction},2)")
    lower_cell.number_format = CURRENCY_FMT
    lower_cell.border = BORDER
    upper_cell = ws.cell(row=upper_row, column=2, value=f"=ROUND(B{upper_const_row}/{scale}*{period_fraction},2)")
    upper_cell.number_format = CURRENCY_FMT
    upper_cell.border = BORDER

    taxable, augmented, lower, upper = f"B{taxable_row}", f"B{augmented_row}", f"B{lower_row}", f"B{upper_row}"
    small_rate, main_rate, fraction = f"B{small_rate_row}", f"B{main_rate_row}", f"B{fraction_row}"

    band_cell = ws.cell(row=band_row, column=2, value=(
        f'=IF({taxable}<=0,"no tax due (loss/nil profit)",'
        f'IF({augmented}<={lower},"small profits rate",'
        f'IF({augmented}>={upper},"main rate","marginal relief")))'
    ))
    band_cell.border = BORDER

    relief_cell = ws.cell(row=relief_row, column=2, value=(
        f'=IF(AND({taxable}>0,{augmented}>{lower},{augmented}<{upper}),'
        f'({upper}-{augmented})*({taxable}/{augmented})*{fraction},0)'
    ))
    relief_cell.number_format = CURRENCY_FMT
    relief_cell.border = BORDER

    charge_cell = ws.cell(row=charge_row, column=2, value=(
        f'=ROUND(IF({taxable}<=0,0,'
        f'IF({augmented}<={lower},{taxable}*{small_rate},'
        f'IF({augmented}>={upper},{taxable}*{main_rate},'
        f'{taxable}*{main_rate}-B{relief_row}))),2)'
    ))
    charge_cell.number_format = CURRENCY_FMT
    charge_cell.font = BOLD

    if ct.booked_tax_charge is not None:
        variance_cell = ws.cell(row=variance_row, column=2, value=f"=B{charge_row}-B{booked_row}")
        variance_cell.number_format = CURRENCY_FMT
        variance_cell.border = BORDER
        if ct.status != "ok":
            for c in (1, 2):
                ws.cell(row=variance_row, column=c).fill = PatternFill("solid", fgColor=AMBER)
    else:
        ws.cell(row=variance_row, column=2, value="").border = BORDER

    ws.column_dimensions["A"].width = 55
    ws.column_dimensions["B"].width = 20
    ws.column_dimensions["F"].hidden = True

    # Tax control account tie-out: the computation above checks the
    # *charge* against whatever's booked; this checks the balance-sheet
    # *provision* account itself actually reconciles (b/fwd + this year's
    # charge posted - payments made = c/fwd per the TB) - the same
    # control-account rollforward every other balance-sheet account gets
    # (control_accounts.py), reused rather than reimplemented here.
    provision_account = find_tax_provision_account(tb_current)
    if provision_account is not None:
        code, account_name = provision_account
        rollforward = build_control_account_rollforward(code, account_name, tb_current, tb_comparative, nominal_current)
        cta_row = r + 3
        ws.cell(row=cta_row, column=1, value=f"TAX CONTROL ACCOUNT ({account_name}, {code})").font = SCHEDULE_FONT
        status_row = cta_row + 1
        cta_status_cell = ws.cell(row=status_row, column=1, value=f"Status: {rollforward.status.upper()} - {rollforward.message}")
        cta_status_cell.font = _status_font(rollforward.status)
        cta_status_cell.fill = _status_fill(rollforward.status)
        cta_status_cell.alignment = Alignment(wrap_text=True)
        ws.merge_cells(start_row=status_row, start_column=1, end_row=status_row, end_column=4)
        if not rollforward.schedule.empty:
            _write_dataframe(ws, rollforward.schedule, start_row=status_row + 2)

    return sheet_name


def build_points_forward_sheet(wb: Workbook, client_name: str, period_label: str, ref: str, header_cells: dict | None = None):
    ws = wb.create_sheet(f"{ref} Points Forward"[:31])
    row = _write_title(ws, client_name, period_label, "POINTS FORWARD / OPEN QUERIES", ref, header_cells=header_cells)
    headers = ["#", "Area", "Query", "Raised by", "Date raised", "Response / Resolution", "Status"]
    for j, h in enumerate(headers):
        ws.cell(row=row, column=1 + j, value=h)
    _style_header_row(ws, row, len(headers))
    for r in range(row + 1, row + 21):
        ws.cell(row=r, column=1, value=r - row)
        for c in range(1, len(headers) + 1):
            ws.cell(row=r, column=c).border = BORDER
    widths = [4, 18, 45, 14, 14, 45, 14]
    for i, w in enumerate(widths):
        ws.column_dimensions[get_column_letter(1 + i)].width = w
    ws.freeze_panes = f"A{row + 1}"


# The confirmation-only half of a real manual-job review checklist: items
# that need a preparer to check something outside the data this system
# ingests (an agreement, a bank statement, an HMRC login) rather than
# something a data-driven check can flag on its own - see
# compliance_checks.py for the automatable subset (DLA monthly threshold +
# S455, dividends vs reserves, petty cash running balance, loan/BBL/HP
# presence), which is deliberately NOT repeated here to avoid the same
# point appearing twice in different places in the pack.
COMPLIANCE_CHECKLIST_ITEMS = [
    ("Fixed Assets", "Depreciation method and rate applied consistently with last year for brought-forward assets."),
    ("Fixed Assets", "Current year additions have a depreciation method/rate assigned (see the Fixed Asset Register schedule for additions found in nominal activity but not yet in the register)."),
    ("Fixed Assets", "Any disposals in the year identified and the resulting profit/loss on disposal calculated."),
    ("Bank", "Statement received and matches the closing balance for every bank account held during the year, including any account opened or closed mid-year."),
    ("Bank", "Any unrecorded bank receipts or payments (per statement but not per the books) identified and posted."),
    ("Stock", "Closing stock figure confirmed - by count, or by an estimation basis (e.g. GP ratio) agreed and documented."),
    ("Trade Debtors", "Sales invoices for the year agree to sales per the VAT working; any missing sales journal identified."),
    ("Trade Debtors", "Unmatched sales (invoiced but not receipted) agreed as the closing debtors figure; opening debtors traced to receipt."),
    ("Trade Debtors", "For Xero jobs: outstanding debtor receipts after the year end checked for correct allocation to P&L vs balance sheet, with the receipt date noted on the debtors schedule."),
    ("Prepayments", "Prepayment basis confirmed (per invoice or per last year), and any accountancy fee prepayment correctly reversed/re-booked for the current year."),
    ("Other Debtors", "Opening balance (if any) traced and cleared; s455 note prepared if any balance relates to a director."),
    ("Petty Cash", "Closing petty cash balance agreed to the count/last year's basis; any deficit covered through the DLA rather than left as a negative cash balance."),
    ("Trade Creditors", "Purchases per the VAT working agree to purchase invoices; unmatched purchases agreed as the closing creditors figure."),
    ("Trade Creditors", "Any expense assumed paid in cash, or paid through the DLA, checked against last year's treatment."),
    ("Accruals", "Opening accruals reversed and the current year's accountancy/other accrual booked and reconciled to the source ledger."),
    ("VAT", "VAT scheme confirmed (standard/cash/flat rate; registered or deregistered in year) and consistent with the return filed."),
    ("VAT", "Input VAT correctly claimed/reversed on expenses where relevant (e.g. entertainment, personal use)."),
    ("PAYE / Wages", "Payroll figures received for the year and agreed to the PAYE control/wages control account; employment allowance claimed correctly if more than one director."),
    ("PAYE / Wages", "Any subcontractor payments (CIS) identified, suffered CIS reconciled to HMRC."),
    ("Pension", "Pension contributions for the year received and the closing liability agreed to the pension provider/payment made after the year end."),
    ("Loans / HP / Credit Card", "Agreement or statement received for every loan/HP/credit card facility; closing balance split between amounts due within one year and after one year."),
    ("Loans / HP / Credit Card", "Interest for the year booked correctly (per statement, or per calculator where no statement is available)."),
    ("Directors' Loan Account", "DLA transaction-by-transaction detail agrees to the movements schedule; any capital introduced or drawings for the year identified."),
    ("Directors' Loan Account", "Use-of-home-as-office and any other expenses due to be booked through the DLA (per last year's treatment) have been included."),
    ("Dividends", "Dividend minutes/vouchers in place; dividend correctly apportioned to the tax year and rounded appropriately; split according to shareholdings."),
    ("Government Grants", "Any government grant (e.g. SEISS for a sole trader) shown correctly - in the capital account for a sole trader, separately (and in the CT600) for a limited company."),
    ("Corporation Tax", "CT liability agreed to the HMRC online account; loss brought forward/carried back correctly offset or claimed; refund due tracked to the correct bank account."),
    ("Corporation Tax", "CT600 box 775 (expenditure on machinery/plant not a long-life asset or integral feature, excluding anything in box 760) reviewed and completed where relevant."),
]


def build_compliance_checklist_sheet(wb: Workbook, client_name: str, period_label: str, ref: str, header_cells: dict | None = None):
    """A static, editable pro-forma of the confirmation-only checklist
    items - not computed from data (there's nothing in a TB or nominal
    activity export that answers "was the HP agreement received?"), so
    this is a structured place for the preparer to work through and tick
    off, the same role the real firm's own manual-job checklist plays."""
    ws = wb.create_sheet(f"{ref} Compliance Checklist"[:31])
    row = _write_title(ws, client_name, period_label, "COMPLIANCE CHECKLIST (MANUAL REVIEW POINTS)", ref, header_cells=header_cells)
    ws.cell(row=row, column=1, value=(
        "Confirmation-only items that need a document, statement, or external check rather than something "
        "the uploaded data can answer on its own. Data-driven checks for DLA/S455, dividends vs reserves, "
        "petty cash, and loan/BBL/HP presence are on their own schedules - see the Index."
    )).font = SUBTITLE_FONT
    ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=4)
    ws.row_dimensions[row].height = 30

    table_row = row + 2
    headers = ["Area", "Checklist item", "Status (Yes / No / N/A)", "Notes"]
    for j, h in enumerate(headers):
        ws.cell(row=table_row, column=1 + j, value=h)
    _style_header_row(ws, table_row, len(headers))

    r = table_row + 1
    for area, item in COMPLIANCE_CHECKLIST_ITEMS:
        ws.cell(row=r, column=1, value=area).border = BORDER
        ws.cell(row=r, column=2, value=item).border = BORDER
        ws.cell(row=r, column=2).alignment = Alignment(wrap_text=True)
        ws.cell(row=r, column=3).border = BORDER
        ws.cell(row=r, column=4).border = BORDER
        ws.cell(row=r, column=4).alignment = Alignment(wrap_text=True)
        r += 1

    ws.column_dimensions["A"].width = 22
    ws.column_dimensions["B"].width = 75
    ws.column_dimensions["C"].width = 20
    ws.column_dimensions["D"].width = 45
    ws.freeze_panes = f"A{table_row + 1}"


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
    # its ref number is already assigned above, and _title_end_row can work
    # out exactly which row its data will start on without needing the
    # sheet itself, so DATA_TB_Current's balance formula (and TB Tie-Out's/
    # the ETB sheet's own Adjustment column) can reference its range now,
    # before it's built. See data_sheets.write_data_sheets and
    # build_journals_sheet_formulas.
    journals_ref = None
    if journals_on:
        journals_sheet_name = f"{journals_ref_number} Journals"[:31]
        # build_journals_sheet_formulas' own layout below _write_title's
        # return row T: note line (T), header line (T+1), data starting at
        # T+2 - keep these in sync if that layout changes.
        journals_first_row = _title_end_row(header_cells) + 2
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
