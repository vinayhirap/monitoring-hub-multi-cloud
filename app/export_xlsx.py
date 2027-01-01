"""
Formatted Excel download for the Security Findings and Resources reports. A CSV cannot carry borders, colours or
column widths; this is the same data with a report block on top and a bordered table underneath.
"""
import io

from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

FONT = "Calibri"
_SIDE = Side(style="thin", color="A6B0C0")
BORDER = Border(left=_SIDE, right=_SIDE, top=_SIDE, bottom=_SIDE)
HEADER_FILL = PatternFill("solid", fgColor="D5EFED")
LABEL_FILL = PatternFill("solid", fgColor="EEF2F7")
NAVY = "0B1220"


def _put(ws, row, column, value, *, bold=False, fill=None, size=11, centre=False):
    if isinstance(value, str):
        value = ILLEGAL_CHARACTERS_RE.sub("", value)[:32767]
    cell = ws.cell(row=row, column=column, value=value)
    if isinstance(value, str):
        cell.data_type = "s"          # text that starts with "=" must never run as a formula
        cell.number_format = "@"      # keeps 12-digit account ids out of scientific notation
    cell.font = Font(name=FONT, size=size, bold=bold, color=NAVY)
    cell.alignment = Alignment(vertical="top", horizontal="center" if centre else "left", wrap_text=True)
    cell.border = BORDER
    if fill:
        cell.fill = fill
    return cell


def workbook(*, sheet: str, title: str, details, header, widths, rows, centred=()) -> bytes:
    """details: [(label, value)]. widths: one per header. centred: header names whose values are centred."""
    wb = Workbook()
    ws = wb.active
    ws.title = sheet[:31]
    last = len(header)
    for i, width in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = width

    _put(ws, 1, 1, f"AURIONPRO CloudOps  |  {title}", bold=True, size=14)
    for column in range(2, last + 1):
        _put(ws, 1, column, None)
    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=last)
    ws.row_dimensions[1].height = 22

    at = 2
    for label, value in details:
        _put(ws, at, 1, label, bold=True, fill=LABEL_FILL)
        for column in range(2, min(last, 6) + 1):
            _put(ws, at, column, str(value) if column == 2 else None)
        ws.merge_cells(start_row=at, start_column=2, end_row=at, end_column=min(last, 6))
        ws.row_dimensions[at].height = 15 * (str(value).count("\n") + 1)
        at += 1

    head = at + 1
    for column, name in enumerate(header, 1):
        _put(ws, head, column, name, bold=True, fill=HEADER_FILL, centre=name in centred)
    for r, values in enumerate(rows, head + 1):
        for column, value in enumerate(values, 1):
            _put(ws, r, column, "" if value is None else value, centre=header[column - 1] in centred)

    ws.freeze_panes = ws.cell(row=head + 1, column=1)
    ws.auto_filter.ref = f"A{head}:{get_column_letter(last)}{head + len(rows)}"
    ws.print_title_rows = f"{head}:{head}"
    ws.page_setup.orientation = "landscape"
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.page_setup.fitToWidth, ws.page_setup.fitToHeight = 1, 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True

    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()
