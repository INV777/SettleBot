"""A run's results as an Excel workbook, for the person who keeps the books: one row per line, as the console shows it."""
from __future__ import annotations

import io
import json
import re
from datetime import date
from typing import Any

from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Font
from openpyxl.utils import get_column_letter

_NOT_XML = re.compile("[\ud800-\udfff\ufffe\uffff]")   # one of these makes Excel refuse the whole file
RESULTS = {"paid": "Paid", "paid_elsewhere": "Paid in another run", "verified": "Verified", "released": "Released",
           "held": "Held", "payment_rejected": "Payment rejected", "cannot_verify": "Cannot verify", "paying": "Paying",
           "to_check": "Not checked yet"}
WAITING = {"decide": "A person's approval", "pay": "Approved, not paid yet", "post": "Approved, not posted yet"}
SIMULATED = {"fake": "simulated", "razorpay": "Razorpay test mode"}
COLUMNS = [("Line", 6), ("Date", 12), ("Description", 34), ("Invoice no.", 16), ("Vendor ID", 11), ("Amount (INR)", 14),
           ("Result", 18), ("Waiting for", 22), ("Payee", 32), ("Account", 26), ("In the books", 15), ("Why", 60),
           ("What is missing", 50), ("Decisions", 36), ("Payment", 40), ("Sources", 40)]


def _text(value: Any) -> str:
    """Text a cell can hold: no control characters, and no longer than Excel allows."""
    return _NOT_XML.sub("", ILLEGAL_CHARACTERS_RE.sub("", "" if value is None else str(value)))[:32_000]


def _day(value: Any) -> date | str:
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        return _text(value)


def _amount(value: Any) -> float | str:
    try:
        return round(float(value), 2)
    except (TypeError, ValueError):
        return _text(value)


def _payment(row: dict[str, Any]) -> str:
    p = row["payment"] or row["paid_in"]
    if not p:
        return ""
    state = "Order " + str(p["provider_id"]) if p["status"] == "CREATED" else "Started, not confirmed"
    how = [SIMULATED.get(p["provider"], p["provider"])] + ([] if row["payment"] else ["by another run"])
    return f"{state} ({', '.join(how)})"


def results_workbook(report: dict[str, Any], outcomes: dict[int, tuple[str, str | None]], items: list[Any],
                     facts: list[tuple[str, Any]]) -> bytes:
    """The workbook as bytes. `report` is build_report's, `outcomes` line_outcomes', `items` the run's stored lines, and
    `facts` what to say about the run (where its data came from above all) on a second sheet."""
    raw = {it["line_no"]: json.loads(it["raw_json"]) for it in items}
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Lines"
    ws.append([name for name, _ in COLUMNS])
    for row in report["lines"]:
        outcome, waiting = outcomes[row["line"]]
        own, posted = raw.get(row["line"], {}), row["posted_to"] or {}
        why = " ".join(x for x in (row["vendor_hold"], row["explanation"]) if x)
        decisions = "; ".join(f"{'Approved' if a['decision'] == 'APPROVE' else 'Rejected'} by {a['approver']}"
                              f"{': ' + a['reason'] if a['reason'] else ''}{' (in another run)' if a.get('run_id') else ''}"
                              for a in row["approvals"])
        links = "\n".join(dict.fromkeys(c["source_url"] for c in row["citations"] if c.get("source_url")))
        ws.append([row["line"], _day(row["date"]), _text(row["description"]), _text(own.get("invoice_no")),
                   _text(own.get("vendor_id")), _amount(row["amount_inr"]), RESULTS.get(outcome, outcome),
                   WAITING.get(waiting or "", ""), _text(row["payee"] or posted.get("payee")),
                   _text(row["account"] or posted.get("account")), "Yes" if row["posted_entry"] else "By another run" if row["posted_in"] else "No", _text(why),
                   _text("\n".join(row["missing"])), _text(decisions), _text(_payment(row)), _text(links)])
    for i, (_, width) in enumerate(COLUMNS, start=1):
        ws.column_dimensions[get_column_letter(i)].width = width
    ws.freeze_panes, ws.auto_filter.ref = "D2", ws.dimensions

    about = wb.create_sheet("About this run")
    counts: dict[str, int] = {}
    for outcome, _ in outcomes.values():
        counts[outcome] = counts.get(outcome, 0) + 1
    for name, value in [*facts, *((RESULTS[k], counts[k]) for k in RESULTS if k in counts)]:
        about.append([name, value if isinstance(value, int) else _text(value)])
    about.column_dimensions["A"].width, about.column_dimensions["B"].width = 24, 80

    for sheet in wb.worksheets:
        for cells in sheet.iter_rows():
            for cell in cells:
                if cell.data_type in ("f", "e"):  # text such as =HYPERLINK(...) or #N/A: never a formula or an error
                    cell.data_type = "s"
                cell.alignment = Alignment(vertical="top", wrap_text=True)
                if isinstance(cell.value, float):
                    cell.number_format = "#,##0.00"
                elif isinstance(cell.value, date):
                    cell.number_format = "dd mmm yyyy"
    for cell in [*ws[1], *about["A"]]:
        cell.font = Font(bold=True)
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()
