"""Turn a raw bank export or invoice list into SettleBot lines. Offline: no network, no AI.

Rules read the file, find the table, work out which column is which, and clean the values. Nothing
is guessed silently: every choice is reported back (and shown in the console's preview), rows that
can't be read are listed with the reason, and a person confirms before anything runs.

    sheets = read_tables(data, "statement.xlsx")
    result = analyse(sheets, "statement.xlsx")            # automatic choices
    result = analyse(sheets, "statement.xlsx", {"day_first": False, "mapping": {...}})  # person's edits
    result.lines  -> SettleBot's input format, each line tagged with its source row
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import json
import os
import re
import subprocess
import sys
import zipfile
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from functools import partial
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Literal

READ_SECONDS = 20
READ_BYTES = 300 << 20
TOO_MUCH = "This file is too large to read here. Keep only the transactions, or save them as CSV."
MAX_ROWS = 20_000
# A small file can be made to unpack into gigabytes, or to claim a cell in the last column of the last row. These stop it
# early; docs/upload-limits.md says how they were chosen. No bank or accounts export comes near them.
MAX_UNPACKED_BYTES = 100_000_000   # all parts of an Excel file together, once unzipped
MAX_CELLS = 1_000_000              # in the whole file; text counts once more for every 100 characters
MAX_ROWS_SEEN = 3_000_000          # empty rows included: one stray format can put a sheet's last row at 1,048,576
MAX_COLUMNS = 200
MAX_SHEETS = 200
MAX_TEXT = 500                     # characters read from one cell
MAX_NUMBER_COLUMNS = 8             # beyond this, columns with no headings are for a person to name
BILL_SIDES = {"bills_cr": "D", "bills_dr": "C"}   # a person's answer, and the marker of the rows it leaves out

# ---- the fields SettleBot needs, and what files tend to call them -------------------------------
FIELDS: dict[str, list[str]] = {
    "bank_line": ["date", "description", "debit", "credit", "amount", "drcr", "balance", "reference"],
    "invoice": ["invoice_no", "vendor_id", "vendor_name", "gstin", "date", "amount", "sender_email",
                "account_number", "ifsc", "account_name", "drcr"],
}
LABELS = {
    "date": "Date", "description": "Description", "debit": "Money out (withdrawals)",
    "credit": "Money in (deposits)", "amount": "Amount", "drcr": "Debit/credit marker", "balance": "Balance",
    "reference": "Reference", "invoice_no": "Invoice number", "vendor_id": "Vendor ID",
    "vendor_name": "Vendor name", "gstin": "Vendor GSTIN", "sender_email": "Sender email",
    "account_number": "Pay-to account number", "ifsc": "Pay-to IFSC", "account_name": "Pay-to account name",
}
SYNONYMS: dict[str, list[str]] = {
    "date": ["txn date", "transaction date", "tran date", "trans date", "date", "posting date", "booking date",
             "invoice date", "inv date", "bill date", "document date", "value date", "value dt"],
    "description": ["narration", "description", "particulars", "transaction remarks", "remarks", "details",
                    "transaction details", "transaction description", "transaction particulars", "merchant",
                    "beneficiary", "payee"],
    "debit": ["withdrawal amt", "withdrawal amount", "withdrawal", "withdrawals", "debit", "debit amount", "dr",
              "debits", "dr amount", "dr amt", "amount debited", "paid out", "money out", "debit amt"],
    "credit": ["deposit amt", "deposit amount", "deposit", "deposits", "credit", "credit amount", "credits", "cr",
               "cr amount", "cr amt", "amount credited", "paid in", "money in", "credit amt"],
    "amount": ["amount", "transaction amount", "txn amount", "amt", "value", "invoice amount", "bill amount",
               "net amount", "amount payable", "total amount", "invoice value", "grand total", "total"],
    "drcr": ["dr cr", "cr dr", "drcr", "debit credit", "dr or cr", "type", "transaction type", "txn type"],
    "balance": ["balance", "closing balance", "running balance", "available balance", "bal", "balance amt",
                "balance amount"],
    "reference": ["chq ref no", "chq no", "chqno", "cheque no", "cheque number", "ref no", "reference", "reference no",
                  "ref", "utr", "utr no", "transaction id", "txn id"],
    "invoice_no": ["invoice no", "invoice number", "inv no", "invoice", "bill no", "bill number", "invoice id",
                   "document no", "voucher no", "inv number"],
    "vendor_id": ["vendor id", "vendor code", "vendor no", "supplier id", "supplier code", "party code",
                  "creditor code", "vendor"],
    "vendor_name": ["vendor name", "supplier name", "supplier", "party name", "party", "creditor", "payee name",
                    "company", "vendor", "trade legal name", "legal name", "trade name"],
    "gstin": ["gstin", "gstin uin", "gstin of supplier", "supplier gstin", "vendor gstin", "party gstin", "gst no",
              "gst number", "gstin no", "gstin number", "gst registration no", "gst registration number"],
    "sender_email": ["sender email", "email", "e mail", "email id", "from", "sender"],
    "account_number": ["bank account number", "bank account", "account number", "account no", "a c no", "acc no",
                       "bank a c", "beneficiary account", "account"],
    "ifsc": ["ifsc", "ifsc code", "ifsc no"],
    "account_name": ["account name", "beneficiary name", "account holder", "name on account", "account holder name"],
}
# Headings of a bill list that hold money a person might mean by "the amount to pay", and those that hold part of a bill
# (its tax, what was paid already) or no money at all.
_BILL_MONEY = re.compile(r"\b(amount|total|value|payable|due|outstanding|pending|balance|net|gross)\b")
_TAX = re.compile(r"\b([csi]gst|utgst|gst|vat|cess|tax(able)?|round(ing)?( off)?)\b")
_WITH_TAX = re.compile(r"\b(incl\w*|with|after|post)\b")
_NOT_MONEY = re.compile(r"\b(items?|units?|pcs|pieces|nos?|numbers?|qty|quantity|days?|date|words|rate|percent|po|status|"
                        r"currency|discount|weight|kgs?|tds|tcs)\b")
_LESS_TDS = re.compile(r"\b(after|less|net of)( all)? (tds|tcs|discount)\b")
SUMMARY_ROW = re.compile(r"^\s*(opening|closing)\s+balance|^\s*(grand\s+)?total\b|^\s*balance\s+(b/?f|c/?f|brought|carried)"
                         r"|^\s*(b/?f|c/?f)\b|^\s*statement\s+summary|^\s*\**\s*end\s+of\s+statement", re.I)


_TOTAL = re.compile(r"^\s*(grand\s+)?total\b|^\s*(b/?f|c/?f)\b", re.I)
_TOTAL_WORDS = {
    "balance", "amount", "debit", "debits", "credit", "credits", "withdrawal", "withdrawals", "deposit",
    "deposits", "transaction", "transactions", "for", "of", "the", "page", "month", "period", "statement", "and",
    "count", "rs", "inr", "dr", "cr", "no", "brought", "carried", "forward", "payments", "receipts",
    "from", "to", "in", "this", "previous", "next", "last", "as", "on", "upi", "neft", "imps", "rtgs", "cheque", "cash",
    "jan", "january", "feb", "february", "mar", "march", "apr", "april", "may", "jun", "june", "jul", "july", "aug",
    "august", "sep", "sept", "september", "oct", "october", "nov", "november", "dec", "december",
}


def _is_summary(text: str, dated: bool) -> bool:
    """An opening, closing or total row. A dated row that starts with "Total" or "BF" and goes on to a name, such as
    TOTAL ENERGIES or BF UTILITIES, is a payment."""
    if not SUMMARY_ROW.search(text):
        return False
    total = _TOTAL.search(text)
    if not (dated and total):
        return True
    return all(w in _TOTAL_WORDS for w in re.findall(r"[a-z]+", text[total.end():].lower()))


class TooBig(ValueError):
    """The file asks for more work than any bank or accounts export would. Its message is shown to the person."""


def norm_header(h: Any) -> str:
    s = str(h or "").lower().replace("₹", " ").replace("a/c", "a c")
    s = re.sub(r"\((inr|rs\.?|in rs\.?|in inr|₹)\)|\brs\.?\b|\binr\b", " ", s)
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9]+", " ", s)).strip()


# ---- reading files -------------------------------------------------------------------------------
@dataclass
class Sheet:
    name: str
    rows: list[list[Any]]
    cut: bool = False   # the file has more rows than MAX_ROWS
    shortened: int = 0  # cells with more than MAX_TEXT characters, read up to there


class _TableParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tables: list[list[list[str]]] = []
        self._row: list[str] | None = None
        self._cell: list[str] | None = None

    def handle_starttag(self, tag, attrs):
        if tag == "table":
            self.tables.append([])
        elif tag == "tr" and self.tables:
            self._row = []
        elif tag in ("td", "th") and self._row is not None:
            self._cell = []

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self._row is not None and self._cell is not None:
            self._row.append(re.sub(r"\s+", " ", "".join(self._cell)).strip())
            self._cell = None
        elif tag == "tr" and self._row is not None and self.tables:
            self.tables[-1].append(self._row)
            self._row = None

    def handle_data(self, data):
        if self._cell is not None:
            self._cell.append(data)


def decode_text(data: bytes) -> str:
    for bom, enc in ((b"\xef\xbb\xbf", "utf-8-sig"), (b"\xff\xfe", "utf-16"), (b"\xfe\xff", "utf-16")):
        if data.startswith(bom):
            return data.decode(enc, errors="replace")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        pass
    try:
        from charset_normalizer import from_bytes  # installed with requests
        best = from_bytes(data[:200_000]).best()
        if best is not None:
            return data.decode(best.encoding, errors="replace")
    except Exception:  # noqa: BLE001, S110  # pragma: no cover - detection is best effort; cp1252 below
        pass
    return data.decode("cp1252", errors="replace")


def _sniff_delimiter(text: str) -> str:
    lines = [ln for ln in text.splitlines()[:80] if ln.strip()]
    best, best_score = ",", -1.0
    for d in (",", ";", "\t", "|"):
        counts = [len(next(csv.reader([ln], delimiter=d))) for ln in lines]
        wide = [c for c in counts if c > 1]
        if not wide:
            continue
        mode = max(set(wide), key=wide.count)
        score = wide.count(mode) * mode
        if score > best_score:
            best, best_score = d, score
    return best


def _trim(row: list[Any]) -> list[Any]:
    row = ["" if v is None else v for v in row]
    while row and (row[-1] == "" or (isinstance(row[-1], str) and not row[-1].strip())):
        row.pop()
    return row


class _Reader:
    """Turns rows into sheets, counting cells across the whole file and stopping at the limits above."""

    def __init__(self, max_cells: int) -> None:
        self.max_cells = max_cells
        self.cells = self.rows = 0
        self.sheets: list[Sheet] = []

    def sheet(self, name: str, rows: Iterable[Iterable[Any]]) -> None:
        if len(self.sheets) >= MAX_SHEETS:
            raise TooBig(f"This file has more than {MAX_SHEETS} sheets or tables. Save the one to check in a file of its own.")
        sheet = Sheet(name, [])
        for raw in rows:
            row = list(raw)
            self.cells += len(row)            # before trimming: a row of empty cells costs time too
            self.rows += 1                    # openpyxl gives an empty row for each one a file leaves out
            for i, v in enumerate(row):
                if isinstance(v, str) and len(v) > 100:
                    self.cells += min(len(v), MAX_TEXT) // 100
                    if len(v) > MAX_TEXT:
                        row[i] = v[:MAX_TEXT] + "…"   # the mark keeps a cut amount or account from reading as a whole one
                        sheet.shortened += 1
            if self.cells > self.max_cells or self.rows > MAX_ROWS_SEEN:
                raise TooBig(f"This file has more than {self.max_cells:,} cells. Export a shorter date range, or save only the "
                             "sheet to check in a file of its own.")
            row = _trim(row)
            if len(row) > MAX_COLUMNS:
                raise TooBig(f"The sheet '{name[:40]}' has more than {MAX_COLUMNS} columns. Save only the table to check in "
                             "a file of its own.")
            if len(sheet.rows) < MAX_ROWS:
                sheet.rows.append(row)
            elif row:                         # formatted but empty rows below the table don't count
                sheet.cut = True
                break
        if any(any(str(v).strip() for v in r) for r in sheet.rows):
            self.sheets.append(sheet)


def _check_unpacked_size(data: bytes) -> None:
    """Python's zipfile never unpacks a part beyond the size the file declares for it, so the declared sizes are enough."""
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        if sum(part.file_size for part in z.infolist()) > MAX_UNPACKED_BYTES:
            raise TooBig(f"This Excel file unpacks to more than {MAX_UNPACKED_BYTES // 1_000_000} MB. Export a shorter date "
                         "range, or save only the sheet to check in a file of its own.")


def read_tables(data: bytes, filename: str = "", max_cells: int = MAX_CELLS) -> list[Sheet]:
    """Every table in the file, by content rather than extension (bank '.xls' files are often HTML or text)."""
    reader = _Reader(max_cells)
    if data[:2] == b"PK":  # .xlsx / .xlsm
        import openpyxl
        _check_unpacked_size(data)
        wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        if len(wb.worksheets) > MAX_SHEETS:
            wb.close()
            raise TooBig(f"This file has more than {MAX_SHEETS} sheets or tables. Save just one sheet.")
        for ws in wb.worksheets:
            # The size a sheet claims is only a claim: some programs write A1:A1 for a full sheet, and a claim of the whole
            # grid would make every row 16,384 cells wide. Without it, each row is as wide as its own last cell.
            ws.reset_dimensions()
            reader.sheet(ws.title, ws.iter_rows(values_only=True))
        wb.close()
    elif data[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":  # legacy .xls
        import xlrd
        book = xlrd.open_workbook(file_contents=data, ragged_rows=True, on_demand=True)

        def values(sh: Any) -> Iterable[list[Any]]:
            for i in range(sh.nrows):
                yield [xlrd.xldate_as_datetime(c.value, book.datemode) if c.ctype == xlrd.XL_CELL_DATE
                       else "" if c.ctype in (xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK) else c.value for c in sh.row(i)]

        if book.nsheets > MAX_SHEETS:
            book.release_resources()
            raise TooBig(f"This file has more than {MAX_SHEETS} sheets or tables. Save just one sheet.")
        for n in range(book.nsheets):
            sh = book.sheet_by_index(n)
            reader.sheet(sh.name, values(sh))
            book.unload_sheet(n)
    else:
        text = decode_text(data)
        if re.search(r"<table", text[:50_000], re.I):
            p = _TableParser()
            p.feed(text)
            for i, t in enumerate(p.tables):
                if t:
                    reader.sheet(f"Table {i + 1}", t)
        else:
            reader.sheet(filename or "File", csv.reader(io.StringIO(text), delimiter=_sniff_delimiter(text)))
    return reader.sheets


# ---- values ------------------------------------------------------------------------------------
_MONTHS = {m: i + 1 for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct",
                                            "nov", "dec"])}
_NUMERIC_DATE = re.compile(r"^(\d{1,2})[/.\-](\d{1,2})[/.\-](\d{2}|\d{4})$")


def _year(y: str) -> int:
    n = int(y)
    return n + 2000 if len(y) == 2 else n


def _iso(y: int, m: int, d: int) -> str | None:
    try:
        return dt.date(y, m, d).isoformat()
    except ValueError:
        return None


def parse_date(v: Any, day_first: bool = True) -> str | None:
    if v is None or v == "":
        return None
    if isinstance(v, dt.datetime):
        return v.date().isoformat()
    if isinstance(v, dt.date):
        return v.isoformat()
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        if 20000 <= v <= 80000:  # an Excel day number that arrived without its date format
            return (dt.date(1899, 12, 30) + dt.timedelta(days=int(v))).isoformat()
        return None
    s = re.sub(r"[ T]\d{1,2}:\d{2}(:\d{2})?(\.\d+)?\s*(am|pm)?$", "", str(v).strip(), flags=re.I).strip()
    if m := re.fullmatch(r"(\d{4})[/.\-](\d{1,2})[/.\-](\d{1,2})", s):
        return _iso(int(m[1]), int(m[2]), int(m[3]))
    if m := _NUMERIC_DATE.fullmatch(s):
        a, b, y = int(m[1]), int(m[2]), _year(m[3])
        return _iso(y, b, a) if day_first else _iso(y, a, b)
    if m := re.fullmatch(r"(\d{1,2})[\s\-/.]*([A-Za-z]{3,9})[\s\-/.,]*(\d{2}|\d{4})", s):
        mon = _MONTHS.get(m[2][:3].lower())
        return _iso(_year(m[3]), mon, int(m[1])) if mon else None
    if m := re.fullmatch(r"([A-Za-z]{3,9})[\s\-.]*(\d{1,2}),?[\s\-]*(\d{4})", s):
        mon = _MONTHS.get(m[1][:3].lower())
        return _iso(int(m[3]), mon, int(m[2])) if mon else None
    if m := re.fullmatch(r"(\d{4})(\d{2})(\d{2})", s):
        return _iso(int(m[1]), int(m[2]), int(m[3]))
    return None


def date_order(values: list[Any]) -> tuple[bool, bool]:
    """(day_first, certain). Dates like 25/10 prove day first; 10/25 proves month first."""
    day, month = False, False
    for v in values:
        m = _NUMERIC_DATE.fullmatch(str(v).strip().split(" ")[0]) if isinstance(v, str) else None
        if m:
            day |= int(m[1]) > 12
            month |= int(m[2]) > 12
    if day and not month:
        return True, True
    if month and not day:
        return False, True
    has_numeric = any(isinstance(v, str) and _NUMERIC_DATE.fullmatch(v.strip().split(" ")[0]) for v in values)
    return True, not has_numeric  # Indian files default to day first; unclear only if such dates exist


def parse_amount(v: Any) -> tuple[float | None, str | None]:
    """(value, "DR"/"CR" marker if the cell carried one). Handles ₹/Rs/INR, Indian digit grouping,
    (brackets) and trailing minus for negatives, and '500.00 Dr' / 'Cr' suffixes."""
    if v is None or isinstance(v, bool):
        return None, None
    if isinstance(v, (int, float)):
        return float(v), None
    s = str(v).strip().upper().replace(" ", " ")
    if not s or s in {"-", "--", "—", "NA", "N/A", "NIL"}:
        return None, None
    marker = None
    # 500.00 Dr, 500.00Dr or 500.00(Dr). What stands before the marker is checked apart from it: one pattern for both took
    # minutes on a cell of spaces.
    if (m := re.search(r"\(?(DR|CR)\.?\)?$", s)) and re.search(r"[\d.)\s]$", s[:m.start()]):
        marker, s = m[1], s[:m.start()].strip()
    neg = False
    if s.startswith("(") and s.endswith(")"):
        neg, s = True, s[1:-1]
    s = re.sub(r"₹|\bRS\.?|\bINR\b", "", s).replace(",", "").replace(" ", "")
    if s.endswith("-"):
        neg, s = not neg, s[:-1]
    if s.startswith("-"):
        neg, s = not neg, s[1:]
    s = s.lstrip("+")
    if not re.fullmatch(r"\d+(\.\d+)?|\.\d+", s):
        return None, None
    val = float(s)
    return (-val if neg else val), marker


def _text(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    if isinstance(v, (dt.date, dt.datetime)):
        return v.isoformat()[:10]
    return re.sub(r"\s+", " ", str(v)).strip()


# ---- finding the table and the columns -----------------------------------------------------------
def _field_scores(header: Any) -> dict[str, int]:
    h = norm_header(header)
    if not h or len(h) > 200:   # a sentence, not a heading
        return {}
    words = f" {h} "
    out = {}
    for f, syns in SYNONYMS.items():
        best = 0
        for rank, syn in enumerate(syns):
            if h == syn:
                best = max(best, 100 - rank)
            elif len(syn) > 2 and f" {syn} " in words:
                best = max(best, 50 - rank)
        if best:
            out[f] = best
    return out


def find_header(rows: list[list[Any]]) -> int | None:
    """Index of the header row (0-based), or None if the table has no header."""
    best, best_score = None, 1
    for i, row in enumerate(rows[:60]):
        matched = {f for cell in row for f in _field_scores(cell)}
        cells = [c for c in row if _text(c)]
        if len(matched) < 2 or len(cells) < 2:
            continue
        data_like = sum(1 for r in rows[i + 1:i + 8] if _data_like(r))
        score = len(matched) * 2 + data_like
        if score > best_score:
            best, best_score = i, score
    return best


def _data_like(row: list[Any]) -> bool:
    return any(parse_date(c) for c in row) and any(parse_amount(c)[0] is not None for c in row if not parse_date(c))


def _two_header_rows(top: list[Any], bottom: list[Any]) -> bool:
    """True when two rows are one header: group names above, such as "Invoice Details" over "Invoice number",
    "Invoice type" and "Invoice Date" (merged cells, as in a GSTR-2B download), with a column such as "GSTIN of
    supplier" named only on the upper row. Each row names some column the other leaves empty, and neither is data."""
    width = max(len(top), len(bottom))
    t = [_text(top[i]) if i < len(top) else "" for i in range(width)]
    b = [_text(bottom[i]) if i < len(bottom) else "" for i in range(width)]
    return (sum(map(bool, t)) >= 2 and sum(map(bool, b)) >= 2 and not _data_like(top) and not _data_like(bottom)
            and any(x and not y for x, y in zip(t, b)) and any(y and not x for x, y in zip(t, b)))


def header_names(rows: list[list[Any]], h: int | None) -> tuple[list[Any], int, int | None]:
    """The column names for the header found on row h (0-based), the row the table body starts on, and the other
    header row when the names take two rows (else None). With two rows, a column's name is the one on the lower row,
    else the one above it."""
    width = max((len(r) for r in rows), default=0)
    if h is None:
        return [""] * width, 0, None
    for top, bottom in ((h, h + 1), (h - 1, h)):
        if 0 <= top and bottom < len(rows) and _two_header_rows(rows[top], rows[bottom]):
            up, low = rows[top], rows[bottom]
            names = [(low[i] if i < len(low) and _text(low[i]) else up[i] if i < len(up) else "") for i in range(width)]
            return names, bottom + 1, top if top != h else bottom
    return [(rows[h][i] if i < len(rows[h]) else "") for i in range(width)], h + 1, None


def _col_letter(i: int) -> str:
    s = ""
    i += 1
    while i:
        i, r = divmod(i - 1, 26)
        s = chr(65 + r) + s
    return s


def _share(vals: list[Any], test) -> float:
    vals = [v for v in vals if _text(v)]
    return sum(1 for v in vals if test(v)) / len(vals) if vals else 0.0


def _balance_fits(bal: list[float | None], out: list[float | None], inn: list[float | None]) -> bool:
    """True when the balance moves by exactly money in minus money out, in either row order."""
    fwd = back = n = 0
    for i in range(1, len(bal)):
        b0, b1 = bal[i - 1], bal[i]
        if b1 is None or b0 is None:
            continue
        n += 1
        o, c = out[i] or 0.0, inn[i] or 0.0
        o0, c0 = out[i - 1] or 0.0, inn[i - 1] or 0.0
        fwd += abs(b0 - o + c - b1) < 0.011
        back += abs(b1 - o0 + c0 - b0) < 0.011
    return n >= 2 and max(fwd, back) >= 0.8 * n


def _assign(headers: list[Any], kind: str) -> dict[str, int]:
    """Header names to fields: each field and each column used once, strongest match first. A column is
    only offered to fields that fit it about as well as its best field ("Value Dt" is a date, not an amount)."""
    cands = []
    for i, h in enumerate(headers):
        scores = {f: sc for f, sc in _field_scores(h).items() if f in FIELDS[kind]}
        if scores:
            top = max(scores.values())
            cands += [(sc, f, i) for f, sc in scores.items() if sc >= top - 10]
    used_cols, mapping = set(), {}
    for score, f, i in sorted(cands, key=lambda t: (-t[0], t[2])):
        if f not in mapping and i not in used_cols:
            mapping[f] = i
            used_cols.add(i)
    return mapping


def _gst_invoice_sheet(sheets: list[Sheet]) -> Sheet | None:
    """The B2B sheet of a GSTR-2B download, which holds the month's supplier invoices. The workbook has 29 sheets, and
    others look more like a list of bills than B2B does: B2BA (amended invoices) and B2B(Rejected) also have a Remarks
    column. So it is chosen by name, when a sheet that only a GST return has stands beside it."""
    names = {s.name.strip().upper(): s for s in sheets}
    return names.get("B2B") if {"B2BA", "B2B-CDNR", "ITC AVAILABLE"} & names.keys() else None


def _own_columns(rows: list[list[Any]], names: list[Any], top: int) -> list[Any]:
    """The column names to choose from. On a sheet of amendments, a row above the names says "Original Details" over
    the first columns and "Revised Details" over the rest. The original invoice's number and date are blanked, so they
    are never read next to the revised invoice's value."""
    above = [norm_header(c) for c in rows[top - 1]] if top > 0 else []
    if "original details" in above and "revised details" in above:
        first = above.index("revised details")
        return ["" if i < first else n for i, n in enumerate(names)]
    return names


@dataclass
class ImportResult:
    filename: str
    sheets: list[dict[str, Any]]
    sheet: str
    kind: str
    header_row: int | None              # 1-based row number of the header, as a spreadsheet shows it
    columns: list[dict[str, Any]]       # [{index, letter, header, sample}]
    mapping: dict[str, int | None]
    amount_mode: str | None             # bank lines: debit_column | drcr | signed | signed_card | unsigned | ask_out
    day_first: bool
    day_first_certain: bool
    lines: list[dict[str, Any]] = field(default_factory=list)
    skipped: list[dict[str, Any]] = field(default_factory=list)
    money_in: int = 0
    notes: list[str] = field(default_factory=list)
    unmarked_out: bool = False                      # drcr: only money in is marked, so a row with no marker is money out
    problems: list[str] = field(default_factory=list)  # a run cannot start until these are fixed

    def to_dict(self, preview: int = 12) -> dict[str, Any]:
        d = asdict(self)
        d["line_count"] = len(self.lines)
        d["lines"] = d["lines"][:preview]  # asdict's copies: masking a preview must not change the lines themselves
        reasons: dict[str, int] = {}
        for s in self.skipped:
            reasons[s["reason"]] = reasons.get(s["reason"], 0) + 1
        d["skipped_by_reason"] = reasons
        d["skipped"] = self.skipped[:15]
        d["fields"] = [{"field": f, "label": LABELS[f]} for f in FIELDS[self.kind]]
        return d


def analyse(sheets: list[Sheet], filename: str, choices: dict[str, Any] | None = None,
            known_vendors: dict[str, str] | None = None) -> ImportResult:
    """Pick (or apply the person's choice of) sheet, header row, kind, column mapping and date order,
    then convert. `known_vendors` maps a vendor's core name to its ID, for invoice lists without IDs."""
    if not sheets:
        raise ValueError("No table found in this file.")
    choices = choices or {}
    notes: list[str] = []

    # sheet: the person's choice, else the one whose header looks most like a transaction table
    by_name = {s.name: s for s in sheets}
    gst = _gst_invoice_sheet(sheets)
    if choices.get("sheet") in by_name:
        sheet = by_name[choices["sheet"]]
    else:
        def sheet_score(s: Sheet) -> tuple[int, int]:
            h = find_header(s.rows)
            matched = len({f for c in header_names(s.rows, h)[0] for f in _field_scores(c)}) if h is not None else 0
            return matched, len(s.rows)
        sheet = gst or max(sheets, key=sheet_score)
        if gst:
            notes.append(f"This looks like a GST return: '{sheet.name}' lists the supplier invoices. Amended and rejected "
                         "invoices and credit notes are on other sheets and were not read.")
        elif len(sheets) > 1:
            notes.append(f"The file has {len(sheets)} sheets; '{sheet.name}' looks like the transaction table.")
    rows = sheet.rows

    # header row
    if choices.get("header_row") is not None:
        h = int(choices["header_row"]) - 1 if int(choices["header_row"]) > 0 else None
        if h is not None and not 0 <= h < len(rows):
            raise ValueError(f"Row {choices['header_row']} is outside the sheet (it has {len(rows)} rows).")
    else:
        h = find_header(rows)
    width = max((len(r) for r in rows), default=0)
    headers, body_start, other = header_names(rows, h)
    choosable = _own_columns(rows, headers, min(h, h if other is None else other)) if h is not None else headers
    if h is not None and other is not None:
        first, last = sorted((h, other))
        notes.append(f"The column names take two rows ({first + 1} and {last + 1}): a name on row {last + 1} is "
                     f"used, else the one above it on row {first + 1}.")
        h = last
    body = rows[body_start:]
    columns = []
    not_totals = [r for r in body if not SUMMARY_ROW.search(" ".join(_text(c) for c in r))]
    for i in range(width):
        sample = next((_text(r[i]) for r in not_totals if i < len(r) and _text(r[i])), "")
        columns.append({"index": i, "letter": _col_letter(i), "header": _text(headers[i]) or f"Column {_col_letter(i)}",
                        "sample": sample[:40]})
    col = lambda i: [r[i] if i < len(r) else "" for r in body]  # noqa: E731

    # kind
    kind = choices.get("kind")
    if kind not in FIELDS:
        inv = _assign(choosable, "invoice")
        kind = "invoice" if ("invoice_no" in inv and ("vendor_id" in inv or "vendor_name" in inv)) else "bank_line"

    # column mapping: the person's choice, else headers, then the data itself
    if isinstance(choices.get("mapping"), dict):
        mapping = {f: (int(v) if v is not None and str(v) != "" else None) for f, v in choices["mapping"].items()
                   if f in FIELDS[kind]}
    else:
        mapping = _assign(choosable, kind)
        date_cols = [i for i in range(width) if i not in mapping.values() and _share(col(i), parse_date) >= 0.6]
        if "date" not in mapping and date_cols:
            mapping["date"] = date_cols[0]
            notes.append(f"No date heading found; column {_col_letter(date_cols[0])} holds dates.")
        if kind == "bank_line":
            _infer_bank_columns(mapping, col, width, notes)
        if "description" not in mapping and kind == "bank_line":
            text_cols = [i for i in range(width) if i not in mapping.values()
                         and _share(col(i), lambda v: parse_amount(v)[0] is None and not parse_date(v)) >= 0.6]
            if text_cols:
                best = max(text_cols, key=lambda i: sum(len(_text(v)) for v in col(i)))
                mapping["description"] = best
                notes.append(f"No description heading found; column {_col_letter(best)} has the longest text.")
    # every field of the kind, None for one no column holds
    mapping = {**mapping, **{f: None for f in FIELDS[kind] if f not in mapping}}

    # how money out is shown (bank lines)
    amount_mode = None
    # date order
    if choices.get("day_first") is not None:
        day_first, certain = bool(choices["day_first"]), True
    else:
        day_first, certain = date_order(col(mapping["date"])) if mapping.get("date") is not None else (True, True)

    question, unmarked_out = None, False
    if kind == "bank_line":
        amount_mode, question, unmarked_out = _money_mode(mapping, headers, body, notes,
                                                           isinstance(choices.get("mapping"), dict), day_first)
        if choices.get("amount_mode") in ("debit_column", "drcr", "signed", "signed_card", "unsigned"):
            amount_mode, question = choices["amount_mode"], None
            if amount_mode != "drcr":
                notes[:] = [n for n in notes if n not in (_ONLY_CR_MARKED, _MINUS_IS_OUT)]

    res = ImportResult(filename=filename, sheets=[{"name": s.name, "rows": len(s.rows)} for s in sheets],
                       sheet=sheet.name, kind=kind, header_row=(h + 1) if h is not None else None, columns=columns,
                       mapping=mapping, amount_mode=amount_mode, day_first=day_first, day_first_certain=certain,
                       notes=notes, unmarked_out=unmarked_out)
    if question:
        res.problems.append(question)
    if kind == "invoice":
        chosen = isinstance(choices.get("mapping"), dict)
        if not chosen and mapping["drcr"] is not None and _share(col(mapping["drcr"]), _side) < 0.6:
            res.mapping["drcr"] = None  # a "Type" column that says something else
        bills = _bill_rows(res, body)
        _check_bill_amount(res, headers, bills, chosen)
        _check_bill_side(res, bills, choices.get("amount_mode"))
    rate = next((i for i, name in enumerate(headers) if norm_header(name) == "rate"), None) if sheet is gst else None
    _convert(res, body, body_start, known_vendors or {}, rate)
    if sheet.shortened:
        res.notes.append(f"{_n(sheet.shortened, 'cell is', 'cells are')} longer than {MAX_TEXT:,} characters and read only up "
                         "to there.")
    if sheet.cut:
        res.problems.append(f"This sheet has more than {MAX_ROWS:,} rows. SettleBot would leave the rest out, so split the "
                            "file and check each part.")
    return res


_OUT_WORDS = re.compile(r"(?<![a-z])(dr|drw|db|deb|debits?|debited|wdl?|withdraw|withdrawn|withdrawals?)(?![a-z])", re.I)
_IN_WORDS = re.compile(r"(?<![a-z])(cr|cred|credits?|credited|dep|deposits?|deposited)(?![a-z])", re.I)
_CARD_CREDIT = re.compile(r"\bpayment\b|thank\s*you|auto\s*pay|\brefund|\breversal|cash\s*back", re.I)
_ONLY_CR_MARKED = "Only money coming in is marked (Cr) in this file, so every other amount is read as money going out."
_MINUS_IS_OUT = ("Amounts with a minus are read as money going out, as on a bank statement. If this is a credit card statement, "
                 "change how money going out is shown.")


def _flag(v: Any) -> str:
    """'D' when a cell of a bank statement says money out, 'C' for money in, else '' (UPI, CARD, CHEQUE)."""
    s = _text(v)
    if s.strip(" .()").upper() in ("D", "W", "C"):
        return "C" if s.strip(" .()").upper() == "C" else "D"
    out, inn = bool(_OUT_WORDS.search(s)), bool(_IN_WORDS.search(s))
    return "" if out == inn else "D" if out else "C"


def _money_mode(mapping: dict[str, Any], headers: list[Any], body: list[list[Any]], notes: list[str],
                chosen: bool, day_first: bool) -> tuple[str | None, str | None, bool]:
    """How a bank file shows money going out: (mode, a question for the person or None, whether unmarked rows are out).

    A wrong guess leaves payments out, or checks a deposit as one. So a mode is taken only when every dated row agrees
    with it, and anything else is asked. Also moves two columns their headings misplace, unless a person placed them
    (`chosen`): one column for both sides ("Withdrawal/Deposit"), and a "Type" column when another holds the Dr/Cr."""
    days = mapping.get("date")
    rows = [r for r in body if days is None or (days < len(r) and parse_date(r[days], day_first))] or body
    cells = lambda i: [r[i] if i is not None and i < len(r) else "" for r in rows]  # noqa: E731
    both_sides = False
    debit = mapping.get("debit")
    if debit is not None and mapping.get("credit") is None:
        head = re.sub(r"[^a-z]+", " ", _text(headers[debit]).lower())
        both_sides = bool(_OUT_WORDS.search(head) and _IN_WORDS.search(head))
        if both_sides or any(parse_amount(v)[1] == "CR" for v in cells(debit)) or (
                mapping.get("drcr") is not None and not chosen):
            mapping["amount"], mapping["debit"] = debit, None
    if not chosen and mapping.get("debit") is None and mapping.get("amount") is not None:
        named = [i for i, h in enumerate(headers) if re.search(r"\b(dr|cr|debit|credit|indicator|type|flag)\b", norm_header(h))
                 and i not in (mapping["amount"], mapping.get("date"), mapping.get("description"), mapping.get("balance"))]
        sure = [i for i in named if (texts := [t for v in cells(i) if (t := _text(v))]) and all(map(_flag, texts))
                and not all("card" in t.lower() for t in texts)]
        if sure and mapping.get("drcr") not in sure:
            mapping["drcr"] = sure[0]
    if mapping.get("debit") is not None:
        return "debit_column", None, False
    if mapping.get("amount") is None:
        return None, None, False

    parsed = [parse_amount(v) for v in cells(mapping["amount"])]
    kinds = cells(mapping.get("drcr"))
    data = [(v, m, _text(k)) for (v, m), k in zip(parsed, kinds) if v]
    signs = {v > 0 for v, _, _ in data}
    ask = ("Choose how money going out is shown. {} If you are not sure, check two or three rows against the bank's own "
           "statement.")
    unhelpful = False
    if mapping.get("drcr") is not None:
        # "Credit Card" alone is a way to pay, not money coming in.
        flags = [_flag(k) if k.strip().lower() != "credit card" else "" for _, _, k in data]
        if all(flags):
            return "drcr", None, False
        if any(f and "card" not in k.lower() for f, (_, _, k) in zip(flags, data)):
            return "ask_out", ask.format("Only some rows say debit or credit."), False
        mapping["drcr"], unhelpful = mapping["drcr"] if chosen else None, True       # payment methods, such as UPI, CARD or DEBIT CARD
    markers = [m for _, m, _ in data]
    if any(markers):
        if all(markers):
            return "drcr", None, False
        if "DR" in markers:
            return "ask_out", ask.format("Some amounts are marked Dr or Cr and some are not."), False
        notes.append(_ONLY_CR_MARKED)
        return "drcr", None, True
    if signs == {True, False}:
        texts = cells(mapping.get("description"))
        outstanding = mapping.get("balance") is not None and "outstanding" in norm_header(headers[mapping["balance"]])
        card = outstanding or any(v is not None and v < 0 and _CARD_CREDIT.search(_text(t)) for (v, _), t in zip(parsed, texts))
        if mapping.get("balance") is None or card:
            return "ask_out", ask.format("Some amounts have a minus: that is money out on a bank statement, and money in (a bill "
                                         "payment or refund) on a credit card statement."), False
        notes.append(_MINUS_IS_OUT)
        return "signed", None, False
    if signs == {False}:
        return "signed", None, False
    balance = [parse_amount(v)[0] for v in cells(mapping.get("balance"))]
    values = [v for v, _ in parsed]
    if unhelpful or both_sides or (_balance_moves_by(balance, values) and not _balance_fits(balance, values, [None] * len(values))):
        return "ask_out", ask.format("Nothing in this file marks which amounts came in."), False
    return "unsigned", None, False


def _balance_moves_by(balance: list[float | None], values: list[float | None]) -> bool:
    """Whether each step of the balance is the size of a row's amount, whichever way it went."""
    steps = [(abs(abs(b - a) - abs(v or 0)) < 0.011, abs(abs(b - a) - abs(u or 0)) < 0.011)
             for a, b, u, v in zip(balance, balance[1:], values, values[1:]) if a is not None and b is not None]
    return bool(steps) and (all(x for x, _ in steps) or all(y for _, y in steps))


def _side(v: Any) -> str:
    """'D' or 'C' for a debit or credit marker, else ''."""
    s = _text(v).upper().strip(" .")
    return s[0] if s in {"D", "C", "DR", "CR", "DEBIT", "CREDIT"} else ""


def _is_total_of_bills(r: list[Any], get, dated: bool, vendors: list[list[str]]) -> bool | str:
    """A total row in a list of bills: True, or the name when it could also be a vendor's. A dated, numbered bill from a
    vendor called Total Environment is not one, unless the rest of its name is another vendor's (Total Sharma)."""
    number, name = _text(get(r, "invoice_no")), _text(get(r, "vendor_name")) or _text(get(r, "vendor_id"))
    if not (SUMMARY_ROW.search(" ".join(_text(c) for c in r if _text(c))) or SUMMARY_ROW.search(name)):
        return False
    start = _TOTAL.search(name)
    if not dated or not number or SUMMARY_ROW.search(number) or not name or (SUMMARY_ROW.search(name) and not start):
        return True
    rest = re.findall(r"[a-z]+", name[start.end():].lower()) if start else ["-"]
    if all(w in _TOTAL_WORDS | _BILL_TOTAL_WORDS for w in rest):
        return True
    while rest[0] in ("for", "of", "from", "to"):
        rest = rest[1:]
    return name if any(rest[:len(v)] == v or v[:len(rest)] == rest for v in vendors) else False


_BILL_TOTAL_WORDS = {"payable", "outstanding", "due", "dues", "invoice", "invoices", "bill", "bills", "vendor", "vendors",
                     "supplier", "suppliers", "party", "all", "net", "gross"}


def _vendor_words(names: list[str]) -> list[list[str]]:
    """Each vendor's name as words, leaving out names that start like a total."""
    return [w for n in dict.fromkeys(names) if not SUMMARY_ROW.search(n) and (w := re.findall(r"[a-z]+", n.lower()))]


def _cell(m: dict[str, int | None], r: list[Any], f: str) -> Any:
    """Row r's cell in the column of field f: "" when no column holds f, or the row stops before it."""
    i = m.get(f)
    return r[i] if i is not None and i < len(r) else ""


def _bill_rows(res: ImportResult, body: list[list[Any]]) -> list[list[Any]]:
    """The rows that will be read as bills: dated, numbered and not a total."""
    m = res.mapping
    cell = partial(_cell, m)
    vendors = _vendor_words([_text(cell(r, "vendor_name")) or _text(cell(r, "vendor_id")) for r in body])
    return [r for r in body if parse_date(cell(r, "date"), res.day_first) and _text(cell(r, "invoice_no"))
            and not _is_total_of_bills(r, cell, True, vendors)]


def _check_bill_amount(res: ImportResult, headers: list[Any], rows: list[list[Any]], chosen: bool) -> None:
    """Which amount to pay, when a list of bills has several that differ ("Amount", CGST, SGST and "Total").

    One is taken only when the arithmetic proves it is the whole bill: on every row it equals another amount plus the
    tax columns. Any other difference (TDS, part payments, two currencies) is for a person to settle, because a wrong
    guess pays the wrong amount. A person's own choice (`chosen`) stands, with a note."""
    m = res.mapping
    own = m.get("amount")
    if own is None or not rows:
        return
    names = [norm_header(h).replace("amt", "amount") for h in headers]
    nums = {i: [parse_amount(r[i])[0] if i < len(r) else None for r in rows] for i in range(len(headers))}
    is_tax = lambda i: bool(_TAX.search(names[i])) and not _WITH_TAX.search(names[i])  # noqa: E731
    if not chosen and is_tax(own):
        m["amount"] = None
        res.problems.append(f"The only amount in this file, '{_text(headers[own])}', is before tax or is the tax. Choose the "
                            "amount column if that is what to pay.")
        return
    others = []
    for i, name in enumerate(names):
        if i == own or i in m.values() or is_tax(i) or _NOT_MONEY.search(_LESS_TDS.sub("", name)):
            continue
        paid = "paid" in name.split()
        if not (paid or _BILL_MONEY.search(name)):
            continue
        # A paid amount matters only when something was paid. Any other amount matters when it differs, or is missing.
        differs = [bool(b) if paid else b is not None and a != b and abs((a or 0) - b) >= 0.005
                   for a, b in zip(nums[own], nums[i])]
        if any(differs):
            others.append((i, sum(differs)))
    if not others:
        return
    if chosen:
        for i, n in others:
            res.notes.append(f"The amount to pay is read from '{_text(headers[own])}'. '{_text(headers[i])}' is different on "
                             f"{_n(n, 'row', 'rows')}.")
        return
    taxes = [i for i in range(len(headers)) if is_tax(i) and "taxable" not in names[i] and "total" not in names[i]
             and any(nums[i])]
    group = [own, *(i for i, _ in others)]
    for whole in group:
        rest = [i for i in group if i != whole]
        if len(rest) == 1 and taxes and all(
                total is not None and part is not None
                and abs(part + sum(nums[t][k] or 0 for t in taxes) - total) < 0.011
                for k, (total, part) in enumerate(zip(nums[whole], nums[rest[0]], strict=True))):
            m["amount"] = whole
            res.notes.append(f"The amount to pay is '{_text(headers[whole])}': on every row it is '{_text(headers[rest[0]])}' "
                             "plus the tax.")
            return
    m["amount"] = None
    res.problems.append("The file has more than one amount that could be the one to pay: "
                        + ", ".join(f"'{_text(headers[i])}'" for i in group) + ". Choose the amount column.")


def _infer_bank_columns(mapping: dict[str, int], col, width: int, notes: list[str]) -> None:
    """Fill debit / credit / balance from the numbers when headings didn't settle them."""
    nums = {i: [parse_amount(v)[0] for v in col(i)] for i in range(width)
            if i not in (mapping.get("date"), mapping.get("description"))
            and _share(col(i), lambda v: parse_amount(v)[0] is not None) >= 0.6}
    if len(nums) > MAX_NUMBER_COLUMNS:
        if mapping.get("debit") is None and mapping.get("amount") is None:
            notes.append(f"This table has {len(nums)} columns of numbers and no heading that says which one is the "
                         "money going out, so none was chosen.")
        return  # every pairing of columns would be tried on every row
    if mapping.get("balance") is None and mapping.get("debit") is not None:
        for b, vals in nums.items():
            if b not in mapping.values() and _balance_fits(vals, nums.get(mapping["debit"], []),
                                                         nums.get(mapping.get("credit"), [None] * len(vals))):
                mapping["balance"] = b
                break
    if mapping.get("debit") is None and mapping.get("amount") is None:
        free = [i for i in nums if i not in mapping.values()]
        bals = [mapping["balance"]] if mapping.get("balance") in nums else free
        for b in bals:  # one signed column: the balance moves by exactly that amount
            for s in free:
                if s != b and any(v is not None and v < 0 for v in nums[s]) and \
                        _balance_fits(nums[b], [None] * len(nums[b]), nums[s]):
                    mapping.update({"balance": b, "amount": s})
                    notes.append("Amounts and balance were found from the numbers: the balance moves by exactly "
                                 "each amount, and negative amounts are money going out.")
                    return
        for b in bals:
            for o in free:
                for c in free + [None]:
                    if len({b, o, c}) < (3 if c is not None else 2):
                        continue
                    inn = nums[c] if c is not None else [None] * len(nums[b])
                    if _balance_fits(nums[b], nums[o], inn):
                        mapping.update({"balance": b, "debit": o})
                        if c is not None:
                            mapping["credit"] = c
                        notes.append("Money out, money in and balance were found from the numbers: the balance "
                                     "moves by exactly those amounts.")
                        return


def _convert(res: ImportResult, body: list[list[Any]], body_start: int, known_vendors: dict[str, str],
             rate_col: int | None = None) -> None:
    """`rate_col` is the tax rate column of a GSTR-2B's B2B sheet, which repeats an invoice, with its whole value, on a row
    for each rate. Those rows are one bill. Anywhere else a repeat stays a line of its own, to be held as a duplicate."""
    m, kind = res.mapping, res.kind
    get = partial(_cell, m)
    need = ["date", "description"] if kind == "bank_line" else ["invoice_no", "amount"]
    if kind == "bank_line" and m.get("debit") is None and m.get("amount") is None:
        res.problems.append("Choose the column with the money going out (withdrawals or amount).")
    if kind == "invoice" and m.get("vendor_id") is None and m.get("vendor_name") is None:
        res.problems.append("Choose the column with the vendor ID or vendor name.")
    for f in need:
        if m.get(f) is None and not (f == "amount" and res.problems):  # the problem already says so
            res.problems.append(f"Choose the column for {LABELS[f].lower()}.")
    if res.problems:
        return
    if kind == "bank_line" and res.amount_mode == "unsigned":
        res.notes.append("Every amount is read as money going out, because the file has no debit/credit marker "
                         "and no negative amounts. Change this if the column also holds deposits.")
    if not res.day_first_certain:
        res.notes.append("The dates could be day-first or month-first (no day above 12). Day first is assumed; "
                         "check the dates below.")

    plus_is_out = _plus_is_out(res, body, get) if kind == "bank_line" else True

    vendors = _vendor_words([_text(get(r, "vendor_name")) or _text(get(r, "vendor_id")) for r in body]) if kind != "bank_line" else []

    rates_of: dict[tuple[str, ...], tuple[int, set[float]]] = {}  # the first row of each invoice, and its rates
    for k, r in enumerate(body):
        row_no = body_start + k + 1
        cells = [_text(c) for c in r]
        if not any(cells):
            continue
        text = " ".join(c for c in cells if c)
        date_raw, desc = get(r, "date"), _text(get(r, "description"))
        date = parse_date(date_raw, res.day_first)
        total = _is_summary(desc or text, bool(date)) if kind == "bank_line" else _is_total_of_bills(r, get, bool(date), vendors)
        if total:
            if isinstance(total, str):
                res.notes.append(f"Row {row_no}, '{total}', was left out as another vendor's total. If it is a bill, change the "
                                 "vendor's name in the file and upload it again.")
            res.skipped.append({"row": row_no, "reason": "Opening, closing or total row", "text": text[:90]})
            continue
        if not date:
            reason = "No date in this row" if not _text(date_raw) else f"Date not readable ({_text(date_raw)[:20]})"
            res.skipped.append({"row": row_no, "reason": reason, "text": text[:90]})
            continue
        src = {"file": res.filename, "sheet": res.sheet, "row": row_no}
        if kind == "bank_line":
            v = _payment(res, r, get)
            out = "in" if v is not None and (v > 0) != plus_is_out else _money_out(res, r, get)
            if out == "in":
                res.money_in += 1
                continue
            if out is None or out <= 0:
                res.skipped.append({"row": row_no, "reason": "No amount going out", "text": text[:90]})
                continue
            if not desc:
                res.skipped.append({"row": row_no, "reason": "No description", "text": text[:90]})
                continue
            line = {"date": date, "description": desc, "amount_inr": round(out, 2), "source": src}
            if _text(get(r, "reference")):
                line["reference"] = _text(get(r, "reference"))
        else:
            amount, _ = parse_amount(get(r, "amount"))
            inv = _text(get(r, "invoice_no"))
            side = _row_side(r, get)
            if side and side == BILL_SIDES.get(res.amount_mode or ""):
                res.skipped.append({"row": row_no, "reason": f"Marked {side.title()}r, so not a bill", "text": text[:90]})
                continue
            if not inv or amount is None or amount <= 0:
                res.skipped.append({"row": row_no, "reason": "No invoice number or amount", "text": text[:90]})
                continue
            vendor_id, name = _text(get(r, "vendor_id")) or None, _text(get(r, "vendor_name"))
            if not vendor_id and name and known_vendors:
                from .lookalike import core_name
                vendor_id = known_vendors.get(core_name(name))
                if vendor_id:
                    src["vendor_id_from_name"] = True
            line = {"kind": "invoice", "invoice_no": inv, "vendor_id": vendor_id, "date": date,
                    "description": name or vendor_id or "", "amount_inr": round(amount, 2), "source": src}
            if _text(get(r, "sender_email")):
                line["sender_email"] = _text(get(r, "sender_email"))
            if _text(get(r, "gstin")):
                line["gstin"] = _text(get(r, "gstin"))
            acct = get(r, "account_number")
            if _text(acct) or _text(get(r, "ifsc")):
                if isinstance(acct, float) and acct >= 1e15:
                    res.notes.append(f"Row {row_no}: the account number has more than 15 digits and was stored as a "
                                     "number, so Excel may have changed its last digits. Save that column as text.")
                line["bank_account"] = {"account_number": re.sub(r"\s", "", _text(acct)),
                                        "ifsc": _text(get(r, "ifsc")).upper() or None,
                                        "name": _text(get(r, "account_name")) or None}
            rate = parse_amount(r[rate_col])[0] if rate_col is not None and rate_col < len(r) else None
            gstin = _text(get(r, "gstin")).upper()
            if rate is not None and gstin:
                first, rates = rates_of.setdefault((gstin, inv.upper(), date, f"{amount:.2f}"), (row_no, set()))
                if rates and rate not in rates:
                    rates.add(rate)
                    res.skipped.append({"row": row_no, "reason": f"Same invoice as row {first}, at another tax rate",
                                        "text": text[:90]})
                    continue
                rates.add(rate)
        res.lines.append(line)
        if len(res.lines) >= MAX_ROWS:
            break
    if res.money_in:
        res.notes.append(f"{_n(res.money_in, 'incoming payment was', 'incoming payments were')} left out: "
                         "SettleBot checks money going out.")
    joined = sum(len(rates) > 1 for _, rates in rates_of.values())
    if joined:
        res.notes.append(f"{_n(joined, 'invoice is', 'invoices are')} listed once per tax rate, each time with the whole invoice "
                         "value. Those rows are read as one bill; the rows left out are listed below.")
    if kind == "invoice":
        rows_of: dict[tuple[str, str], int] = {}
        for ln in res.lines:
            who = (ln.get("gstin") or ln.get("vendor_id") or ln["description"]).upper()
            rows_of[(who, ln["invoice_no"].upper())] = rows_of.get((who, ln["invoice_no"].upper()), 0) + 1
        repeated = sum(1 for n in rows_of.values() if n > 1)
        if repeated:
            res.notes.append(f"{_n(repeated, 'invoice is', 'invoices are')} on more than one row with the same "
                             "supplier and number (a GSTR-2B can list an invoice once per tax rate). The repeats are "
                             "held as possible duplicates for a person, so nothing is paid twice.")
    filled = sum(1 for ln in res.lines if ln.get("source", {}).get("vendor_id_from_name"))
    if filled:
        res.notes.append(f"{_n(filled, 'invoice had', 'invoices had')} no vendor ID; it was filled in from the "
                         "vendor master because the vendor name matched exactly.")
    if not res.lines and not res.problems:
        res.problems.append("No lines could be read with these choices. Check the header row and the columns.")


def _n(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def _row_side(r: list[Any], get) -> str:
    return _side(get(r, "drcr")) or _side(parse_amount(get(r, "amount"))[1])


def _check_bill_side(res: ImportResult, rows: list[list[Any]], choice: Any) -> None:
    """When some rows of a bill list are marked Dr and others Cr (or not at all), one kind is bills and the other debit
    notes, returns or payments. Bills are Cr in a supplier's account and Dr in a purchase register, so the file doesn't
    say which, and a person does (amount_mode). They used to be paid alike."""
    m = res.mapping
    cell = partial(_cell, m)
    if len({_row_side(r, cell) for r in rows}) < 2:
        return
    res.amount_mode = choice if choice in BILL_SIDES else "bills_ask"
    if res.amount_mode == "bills_ask":
        res.problems.append("The rows don't all carry the same Dr or Cr marker, so some may be debit notes, returns or "
                            "payments. Choose which rows are the bills.")


def _plus_is_out(res: ImportResult, body: list[list[Any]], get) -> bool:
    """Whether a money-out amount without a minus is a payment, and one with a minus a reversal. Both kinds in one file
    always get a note, because no rule is certain: a balance that shows money owed (an overdraft) moves the other way.

    Plus is a payment when the balance falls by it. Minus is one when nearly all amounts have it, or when most do and
    the balance agrees. Otherwise plus is."""
    dated = [r for r in body if parse_date(get(r, "date"), res.day_first)]
    rows = [r for r in dated if not _is_summary(_text(get(r, "description")), True)]
    out = [_payment(res, r, get) for r in rows]
    plus, minus = sum(1 for v in out if v and v > 0), sum(1 for v in out if v and v < 0)
    if not plus or not minus:
        return not minus
    into = [parse_amount(get(r, "credit"))[0] if res.amount_mode == "debit_column" else None if v is not None
            else abs(parse_amount(get(r, "amount"))[0] or 0) for r, v in zip(rows, out)]
    balance = [parse_amount(get(r, "balance"))[0] for r in rows]
    for end in (0, -1):      # an opening or closing balance row is one more step to go by
        if dated[end] is not rows[end] and (edge := parse_amount(get(dated[end], "balance"))[0]) is not None:
            at = 0 if end == 0 else len(balance)
            balance.insert(at, edge)
            out.insert(at, None)
            into.insert(at, None)
    if _balance_fits(balance, out, into):
        plus_is_out = True
    elif minus > plus and _balance_fits(balance, [None if v is None else -v for v in out], into):
        plus_is_out = False
    else:
        plus_is_out = minus < 3 * plus
    res.notes.append(f"Money going out is written both ways in this file: {_n(plus, 'amount', 'amounts')} without a minus and "
                     f"{minus} with one. The {'ones with' if plus_is_out else 'ones without'} a minus are read as "
                     "money coming back and left out. Check them below.")
    return plus_is_out


def _payment(res: ImportResult, r: list[Any], get) -> float | None:
    """The number as written, sign and all, on a row the file shows as money out. None for any other row."""
    if res.amount_mode == "debit_column":
        value, marker = parse_amount(get(r, "debit"))
        return None if marker == "CR" else value or None
    if res.amount_mode == "drcr":
        val, marker = parse_amount(get(r, "amount"))
        return val if (_flag(get(r, "drcr") or marker) or ("D" if res.unmarked_out else "")) == "D" else None
    return None


def _money_out(res: ImportResult, r: list[Any], get) -> float | Literal["in"] | None:
    """A positive amount going out, "in" for money coming in, or None."""
    mode = res.amount_mode
    if mode == "debit_column":
        out, _ = parse_amount(get(r, "debit"))
        if out:
            return "in" if parse_amount(get(r, "debit"))[1] == "CR" else abs(out)
        inn, _ = parse_amount(get(r, "credit"))
        return "in" if inn else None
    val, marker = parse_amount(get(r, "amount"))
    if val is None:
        return None
    if mode == "drcr":
        flag = _flag(get(r, "drcr") or marker) or ("D" if res.unmarked_out else "")
        return "in" if flag == "C" else abs(val) if flag == "D" else None
    if marker == "CR":
        return "in"
    if mode == "signed":
        return abs(val) if val < 0 else "in"
    if mode == "signed_card":
        return val if val > 0 else "in"
    return abs(val)  # unsigned: every amount is money out


# ---- reading a stranger's file on a shared site ------------------------------------------------
def read_apart(data: bytes, filename: str, choices: dict[str, Any], known_vendors: dict[str, str],
               max_cells: int = MAX_CELLS) -> ImportResult:
    """read_tables and analyse in a separate process, so an awkward file cannot hold up everybody else's pages. The
    process gets no settings or secrets, only what it needs to start."""
    ask = json.dumps([filename, choices, known_vendors, max_cells]).encode() + b"\n" + data
    env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "PYTHONDONTWRITEBYTECODE") if k in os.environ}
    try:
        done = subprocess.run([sys.executable, "-m", "settlebot.importer"], input=ask, capture_output=True,
                              check=True, timeout=READ_SECONDS, cwd=Path(__file__).resolve().parents[1], env=env)
    except subprocess.TimeoutExpired:
        raise ValueError(TOO_MUCH) from None
    answer = json.loads(done.stdout)
    if "refused" in answer:
        raise ValueError(answer["refused"])
    return ImportResult(**answer)


def _answer(ask: bytes) -> dict[str, Any]:
    head, _, data = ask.partition(b"\n")
    filename, choices, known_vendors, max_cells = json.loads(head)
    try:
        return asdict(analyse(read_tables(data, filename, max_cells), filename, choices, known_vendors))
    except ValueError as e:
        return {"refused": str(e)}
    except MemoryError:
        return {"refused": TOO_MUCH}


if __name__ == "__main__":
    if sys.platform != "win32":
        import resource
        resource.setrlimit(resource.RLIMIT_AS, (READ_BYTES, READ_BYTES))
    sys.stdout.write(json.dumps(_answer(sys.stdin.buffer.read())))
