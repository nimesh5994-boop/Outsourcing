"""Trial balance schedules: the lead schedule, trial balance tie-out, extended trial balance (ETB) and the journals sheet."""
import pandas as pd
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet

from app.core.account_types import PL_ACCOUNT_TYPES
from app.core.results import MATERIALITY_AMOUNT, VARIANCE_PCT_THRESHOLD, ReconResult
from app.workbook.data_sheets import DataRefs
from app.workbook.layout import write_dataframe, write_title
from app.workbook.styles import (
    AMBER,
    BORDER,
    CURRENCY_FMT,
    INPUT_FILL,
    SCHEDULE_FONT,
    autosize,
    status_fill,
    status_font,
    style_header_row,
)
from app.workbook.xlformulas import cell_ref, quote, sumifs_exact


def build_tb_lead_schedule(wb: Workbook, client_name: str, current_label: str, ref: str, variance_detail: pd.DataFrame, header_cells: dict | None = None):
    ws = wb.create_sheet(f"{ref} TB Lead Schedule"[:31])
    row = write_title(ws, client_name, current_label, "TRIAL BALANCE LEAD SCHEDULE", ref, header_cells=header_cells)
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
    next_row = write_dataframe(ws, df, start_row=row)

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
    row = write_title(ws, client_name, current_label, "TRIAL BALANCE LEAD SCHEDULE", ref, header_cells=header_cells)
    if variance_detail is None or variance_detail.empty or refs.tb_current is None:
        ws.cell(row=row, column=1, value="No trial balance data available.")
        return

    headers = ["Account Code", "Account Name", "Current Year", "Comparative Year", "Variance (£)", "Variance (%)", "Flagged?", "Reviewed / reallocation required?"]
    for j, h in enumerate(headers):
        ws.cell(row=row, column=1 + j, value=h)
    style_header_row(ws, row, len(headers))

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


TB_TIEOUT_HEADERS = ["Account Code", "Account Name", "Account Type", "Opening (per comparative TB)",
                     "Movement (current year)", "Adjustment", "Derived Closing",
                     "Reported Closing (per current TB)", "Diff", "Flag"]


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
    row = write_title(ws, client_name, current_label, "TRIAL BALANCE TIE-OUT (OPENING + MOVEMENT = CLOSING)", ref, header_cells=header_cells)

    status_cell = ws.cell(row=row, column=1, value=f"Status: {result.status.upper()} - {result.message}")
    status_cell.font = status_font(result.status)
    status_cell.fill = status_fill(result.status)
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
    style_header_row(ws, header_row, len(TB_TIEOUT_HEADERS))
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
        next_row = write_dataframe(ws, result.matched_detail, start_row=table_start)
        comment_col = list(result.matched_detail.columns).index("Comment") + 1
        for r in range(table_start + 1, next_row - 1):
            ws.cell(row=r, column=comment_col).fill = INPUT_FILL

    autosize(ws, pd.DataFrame(columns=TB_TIEOUT_HEADERS))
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
    row = write_title(ws, client_name, current_label, "EXTENDED TRIAL BALANCE", ref, header_cells=header_cells)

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
    style_header_row(ws, header_row, len(ETB_HEADERS))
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

    autosize(ws, pd.DataFrame(columns=ETB_HEADERS))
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
    where the data actually starts - see workbook.assembly._generate_schedules."""
    sheet_name = f"{ref} Journals"[:31]
    ws = wb.create_sheet(sheet_name)
    row = write_title(ws, client_name, current_label, "JOURNALS", ref, header_cells=header_cells)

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
    style_header_row(ws, header_row, len(JOURNALS_HEADERS))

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

    autosize(ws, pd.DataFrame(columns=JOURNALS_HEADERS))
    ws.column_dimensions["B"].width = 45
    ws.freeze_panes = f"A{first_row}"
    return ws
