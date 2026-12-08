"""House style for the working paper: colours, fonts, borders, number formats and the small helpers that apply them."""
import pandas as pd
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet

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


def style_header_row(ws: Worksheet, row: int, ncols: int):
    for c in range(1, ncols + 1):
        cell = ws.cell(row=row, column=c)
        cell.font = HEADER_FONT
        cell.fill = HEADER_FILL
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = BORDER


def column_widths(df: pd.DataFrame) -> list[int]:
    widths = []
    for col in df.columns:
        content_max = int(df[col].astype(str).str.len().max()) if len(df) else 0
        width = max(content_max, len(str(col))) + 2
        widths.append(max(12, min(60, width)))
    return widths


def autosize(ws: Worksheet, df: pd.DataFrame, start_col: int = 1):
    for i, width in enumerate(column_widths(df)):
        ws.column_dimensions[get_column_letter(start_col + i)].width = width


def status_fill(status: str) -> PatternFill:
    return {
        "ok": PatternFill("solid", fgColor=GREEN),
        "review": PatternFill("solid", fgColor=AMBER),
        "error": PatternFill("solid", fgColor=RED),
        "n/a": PatternFill("solid", fgColor=GREY),
    }.get(status, PatternFill("solid", fgColor=GREY))


def status_font(status: str) -> Font:
    color = {"ok": GREEN_TEXT, "review": AMBER_TEXT, "error": RED_TEXT, "n/a": "595959"}.get(status, "000000")
    return Font(bold=True, color=color)


INPUT_FILL = PatternFill("solid", fgColor="FFF9C4")  # a pale yellow "type here" input-cell convention


PERCENT_FMT = "0.00%"
