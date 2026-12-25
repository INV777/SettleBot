"""A check's result as an Excel file: the lines first, then each table, then the rules used."""
from __future__ import annotations

import io
import re
from copy import copy
from datetime import date
from decimal import Decimal
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font
from openpyxl.utils import get_column_letter

from ..spreadsheet import _text as safe_text
from .view import Result, cell, day_text, money

_FORMATS = {"money": "#,##0.00", "date": "dd mmm yyyy"}


def _put(ws: Any, r: int, c: int, value: Any, styles: dict[tuple[str, bool], Any], bold: bool = False) -> None:
    v = cell(value)
    raw = v.value
    if v.kind == "money" and raw is not None:
        raw = raw / 100
    elif isinstance(raw, Decimal):
        raw = float(raw)
    elif not isinstance(raw, (int, float, date)):
        raw = safe_text(raw)
    x = ws.cell(r, c, raw)
    if x.data_type in ("f", "e"):   # text such as =HYPERLINK(...): never a formula or an error
        x.data_type = "s"
    look = (v.kind if v.kind in _FORMATS else "date" if isinstance(raw, date) else "", bold)
    if look not in styles:       # one cell of each look is styled; the rest copy it, which is far faster in a long file
        x.number_format = _FORMATS.get(look[0], "General")
        x.alignment = Alignment(vertical="top", wrap_text=True)
        x.font = Font(bold=bold)
        styles[look] = x._style
    else:
        x._style = copy(styles[look])


def _sheet(wb: Any, title: str, headings: list[str], rows: list[list[Any]]) -> None:
    name = re.sub(r"[\[\]:*?/\\]", " ", title)[:28].strip() or "Sheet"
    ws = wb.create_sheet(name if name not in wb.sheetnames else f"{name[:25]} {len(wb.sheetnames)}")
    styles: dict[tuple[str, bool], Any] = {}
    for c, h in enumerate(headings, start=1):
        _put(ws, 1, c, h, styles, bold=True)
    for r, row in enumerate(rows, start=2):
        for c, v in enumerate(row, start=1):
            _put(ws, r, c, v, styles)
    for c in range(1, len(headings) + 1):
        longest = max([len(headings[c - 1]), *(len(cell(row[c - 1]).text()) for row in rows[:300] if len(row) >= c)])
        ws.column_dimensions[get_column_letter(c)].width = min(60, max(11, longest + 3))
    ws.freeze_panes = "A2"


def workbook(res: Result) -> bytes:
    wb = Workbook()
    wb.remove(wb.active)
    words = {g.key: g.label for g in res.groups}
    lines = [[*ln.cells, ln.stamp, ln.stamp_note, words[ln.group], " ".join(ln.why), ln.next] for ln in res.lines]
    _sheet(wb, res.lines_title, [*(c for c, _ in res.columns), "Result", "Detail", "Group", "Why", "What to do next"], lines)
    if res.bars:
        _sheet(wb, res.bars.title, ["", "Amount (₹)", "Note"],
               [[b.label, money(b.paise), b.note] for b in res.bars.bars])
    for g in res.grids:
        _sheet(wb, g.title, [c for c, _ in g.columns], g.rows)
    if res.letters:
        _sheet(wb, "Messages to send", ["To", "Subject", "Message"], [[m.to, m.subject, m.body] for m in res.letters])
    _sheet(wb, "Rules used", ["Rule", "Value", "Basis", "In force from", "Last checked", "Source"],
           [[r["name"], r["value"], r["basis"], r["effective_from"], r["checked_on"], r["source"]] for r in res.rules])
    about = [["Check", res.title], ["Data", "Invented sample data" if res.sample else "Your files"],
             ["As of", day_text(res.as_of) if res.as_of else ""], ["Result", res.headline], ["", res.summary],
             *[["Not checked", t] for t in res.not_checked], ["Note", res.disclaimer]]
    _sheet(wb, "About", ["", ""], about)
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()
