"""Corporation Tax computation sheets."""
import pandas as pd
from openpyxl import Workbook
from openpyxl.styles import Alignment, PatternFill

from app.reconciliation.control_accounts import build_rollforward as build_control_account_rollforward
from app.tax.corporation_tax import CTComputation, find_tax_provision_account
from app.workbook.layout import write_dataframe, write_title
from app.workbook.styles import (
    AMBER,
    BOLD,
    BORDER,
    CURRENCY_FMT,
    PERCENT_FMT,
    SCHEDULE_FONT,
    SUBTITLE_FONT,
    status_fill,
    status_font,
)
from app.workbook.xlformulas import cell_ref


def build_corporation_tax_sheet(wb: Workbook, client_name: str, current_label: str, ref: str, ct: CTComputation, header_cells: dict | None = None):
    ws = wb.create_sheet(f"{ref} Corporation Tax"[:31])
    row = write_title(ws, client_name, current_label, "CORPORATION TAX COMPUTATION", ref, header_cells=header_cells)

    status_cell = ws.cell(row=row, column=1, value=f"Status: {ct.status.upper()} - {ct.message}")
    status_cell.font = status_font(ct.status)
    status_cell.fill = status_fill(ct.status)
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
    row = write_title(ws, client_name, current_label, "CORPORATION TAX COMPUTATION", ref, header_cells=header_cells)

    status_cell = ws.cell(row=row, column=1, value=f"Status: {ct.status.upper()} - {ct.message}")
    status_cell.font = status_font(ct.status)
    status_cell.fill = status_fill(ct.status)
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
        cta_status_cell.font = status_font(rollforward.status)
        cta_status_cell.fill = status_fill(rollforward.status)
        cta_status_cell.alignment = Alignment(wrap_text=True)
        ws.merge_cells(start_row=status_row, start_column=1, end_row=status_row, end_column=4)
        if not rollforward.schedule.empty:
            write_dataframe(ws, rollforward.schedule, start_row=status_row + 2)

    return sheet_name
