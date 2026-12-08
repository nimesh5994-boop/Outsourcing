"""The numbered index sheet listing every schedule with its status and any queries raised."""
from datetime import datetime

from openpyxl.styles import Alignment
from openpyxl.worksheet.worksheet import Worksheet

from app.workbook.styles import (
    BORDER,
    CLIENT_FONT,
    PERIOD_FONT,
    SUBTITLE_FONT,
    status_fill,
    status_font,
    style_header_row,
)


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
    style_header_row(ws, start, len(headers))

    r = start + 1
    for e in entries:
        ws.cell(row=r, column=1, value=e["ref"]).border = BORDER
        ws.cell(row=r, column=2, value=e["title"]).border = BORDER
        status_cell = ws.cell(row=r, column=3, value=e["status"].upper())
        status_cell.fill = status_fill(e["status"])
        status_cell.font = status_font(e["status"])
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
