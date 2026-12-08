"""Fixed asset sheets: category-level rollforward, asset-level register and the closing register."""
import pandas as pd
from openpyxl import Workbook
from openpyxl.styles import Alignment, PatternFill
from openpyxl.utils import get_column_letter

from app.core.results import MATERIALITY_AMOUNT
from app.reconciliation.fixed_assets import STRAIGHT_LINE, AssetRegisterResult, FixedAssetResult
from app.workbook.data_sheets import DataRefs
from app.workbook.layout import write_dataframe, write_title
from app.workbook.styles import AMBER, BORDER, CURRENCY_FMT, SCHEDULE_FONT, status_fill, status_font, style_header_row
from app.workbook.xlformulas import literal, quote, sum_of_values, sumifs_exact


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
    row = write_title(ws, client_name, period_label, "FIXED ASSET REGISTER (CATEGORY SUMMARY)", ref, header_cells=header_cells)

    status_cell = ws.cell(row=row, column=1, value=f"Status: {result.status.upper()} - {result.message}")
    status_cell.font = status_font(result.status)
    status_cell.fill = status_fill(result.status)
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
    style_header_row(ws, table_row, len(headers))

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
        write_dataframe(ws, result.extra_detail, start_row=next_row + 1)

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
    row = write_title(ws, client_name, current_label, "FIXED ASSET REGISTER (ASSET DETAIL)", ref, header_cells=header_cells)

    status_cell = ws.cell(row=row, column=1, value=f"Status: {result.status.upper()} - {result.message}")
    status_cell.font = status_font(result.status)
    status_cell.fill = status_fill(result.status)
    status_cell.alignment = Alignment(wrap_text=True)
    ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=8)
    ws.row_dimensions[row].height = 30

    r = row + 2
    if result.asset_schedule.empty or refs.fixed_asset_register is None:
        if not result.summary.empty:
            r = write_dataframe(ws, result.summary, start_row=r)
        if not result.asset_schedule.empty:
            ws.cell(row=r, column=1, value="ASSET SCHEDULE").font = SCHEDULE_FONT
            r = write_dataframe(ws, result.asset_schedule, start_row=r + 1)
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
    style_header_row(ws, table_row, len(headers))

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
        r = write_dataframe(ws, result.new_additions, start_row=additions_header_row)
        cost_col_idx = list(result.new_additions.columns).index("Cost") + 1
        cost_col_letter = get_column_letter(cost_col_idx)
        additions_cost_range = f"{cost_col_letter}{additions_header_row + 1}:{cost_col_letter}{additions_header_row + len(result.new_additions)}"
        additions_total_formula = f"SUM({additions_cost_range})"

    if not result.possible_disposals.empty:
        ws.cell(row=r, column=1, value="POSSIBLE DISPOSALS (CREDIT MOVEMENTS ON FIXED ASSET COST CODES)").font = SCHEDULE_FONT
        r = write_dataframe(ws, result.possible_disposals, start_row=r + 1)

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
        style_header_row(ws, r, len(summary_headers))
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
    row = write_title(ws, client_name, current_label, "FIXED ASSET REGISTER (ASSET DETAIL)", ref, header_cells=header_cells)

    status_cell = ws.cell(row=row, column=1, value=f"Status: {result.status.upper()} - {result.message}")
    status_cell.font = status_font(result.status)
    status_cell.fill = status_fill(result.status)
    status_cell.alignment = Alignment(wrap_text=True)
    ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=8)
    ws.row_dimensions[row].height = 30

    r = row + 2
    if not result.summary.empty:
        r = write_dataframe(ws, result.summary, start_row=r)

    if not result.asset_schedule.empty:
        ws.cell(row=r, column=1, value="ASSET SCHEDULE").font = SCHEDULE_FONT
        r = write_dataframe(ws, result.asset_schedule, start_row=r + 1)

    if not result.new_additions.empty:
        ws.cell(row=r, column=1, value="NEW ADDITIONS FOUND IN NOMINAL ACTIVITY - NOT YET IN REGISTER").font = SCHEDULE_FONT
        r = write_dataframe(ws, result.new_additions, start_row=r + 1)

    if not result.possible_disposals.empty:
        ws.cell(row=r, column=1, value="POSSIBLE DISPOSALS (CREDIT MOVEMENTS ON FIXED ASSET COST CODES)").font = SCHEDULE_FONT
        r = write_dataframe(ws, result.possible_disposals, start_row=r + 1)

    if result.summary.empty and result.asset_schedule.empty:
        ws.cell(row=r, column=1, value="No data available.")
    ws.freeze_panes = f"A{row + 1}"


def build_closing_register_sheet(wb: Workbook, client_name: str, current_label: str, ref: str, closing_register: pd.DataFrame, header_cells: dict | None = None):
    """Same presentation/column layout as the prior-year register upload,
    so this sheet's contents can be taken straight into next year's job as
    its opening register - no reformatting needed."""
    ws = wb.create_sheet(f"{ref} FA Register (closing)"[:31])
    row = write_title(ws, client_name, current_label, "FIXED ASSET REGISTER - CLOSING POSITION (FOR NEXT YEAR'S OPENING UPLOAD)", ref, header_cells=header_cells)
    if closing_register.empty:
        ws.cell(row=row, column=1, value="No data available.")
        return
    write_dataframe(ws, closing_register, start_row=row)
    ws.freeze_panes = f"A{row + 1}"
