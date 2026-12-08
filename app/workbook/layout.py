"""Sheet scaffolding every schedule shares: the CLIENT NAME / PERIOD / SCHEDULE TITLE header block and the plain DataFrame writer."""
import pandas as pd
from openpyxl.styles import Alignment
from openpyxl.utils import get_column_letter
from openpyxl.utils.cell import coordinate_from_string
from openpyxl.worksheet.worksheet import Worksheet

from app.workbook.styles import (
    BORDER,
    CLIENT_FONT,
    CURRENCY_FMT,
    INPUT_FILL,
    PERIOD_FONT,
    SCHEDULE_FONT,
    column_widths,
    style_header_row,
)

DEFAULT_HEADER_CELLS = {"client_name_cell": "A1", "period_cell": "A2", "schedule_title_cell": "A3"}


def title_end_row(header_cells: dict | None = None) -> int:
    """The first free row below the CLIENT NAME / PERIOD / SCHEDULE TITLE
    header block write_title writes - computed from whichever of the
    three configured cells sits lowest, same as write_title itself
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


def write_title(
    ws: Worksheet, client_name: str, period_label: str, schedule_title: str, ref: str = "",
    header_cells: dict | None = None,
) -> int:
    """House-style header block: CLIENT NAME / PERIOD / SCHEDULE TITLE,
    written into whichever cells a template's config specifies
    (storage.DEFAULT_TEMPLATE_CONFIG's header_cells) - defaults to A1/A2/A3
    (the generic-layout convention) when no template config applies.
    Returns the first free row below the header block - see
    title_end_row, which does the same calculation without writing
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

    return title_end_row(header_cells)


def write_dataframe(ws: Worksheet, df: pd.DataFrame, start_row: int, start_col: int = 1) -> int:
    """Writes header + rows starting at start_row, returns the next free row.
    Columns are sized to their content (capped at 60 - wider than that reads
    worse than wrapping), and any cell whose text still doesn't fit is
    wrapped with the row height grown to fit rather than left to truncate."""
    widths = column_widths(df)
    for i, width in enumerate(widths):
        ws.column_dimensions[get_column_letter(start_col + i)].width = width

    for j, col in enumerate(df.columns):
        ws.cell(row=start_row, column=start_col + j, value=str(col))
    style_header_row(ws, start_row, len(df.columns))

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
