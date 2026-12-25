"""Reading the files people give a check: Excel, CSV or text, through the same reader as uploads to a run (importer.py).

Columns are found by their headings. A needed column that is missing stops the check and is named. A cell that can't be
read is kept as unreadable (Row.bad), so a check can say it couldn't check that row; it never counts as zero."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from ..importer import Sheet, _own_columns, date_order, header_names, norm_header, parse_amount, parse_date, read_tables

NOTHING = {"", "-", "--", "—", "–", "na", "n/a", "nil", "none"}
YES, NO = {"yes", "y", "true", "1"}, {"no", "n", "false", "0"}


class Problem(ValueError):
    """Something the person has to fix before the check can run, in their words."""


@dataclass(frozen=True)
class Upload:
    name: str
    data: bytes


@dataclass(frozen=True)
class Column:
    key: str
    label: str                  # what the page calls it when it is missing
    names: tuple[str, ...]      # headings it goes by, as importer.norm_header writes them; the best first
    kind: str = "text"          # text | money | number | date | yesno
    required: bool = True


@dataclass
class Row:
    """One row of a file. row["key"] is the value read, or None when the cell is empty, unreadable or has no column."""
    no: int
    values: dict[str, Any]
    bad: dict[str, str] = field(default_factory=dict)   # key -> the text that couldn't be read

    def __getitem__(self, key: str) -> Any:
        return self.values.get(key)


@dataclass
class Table:
    name: str
    rows: list[Row]
    columns: dict[str, str]     # key -> the heading it was read from
    notes: list[str] = field(default_factory=list)

    def has(self, key: str) -> bool:
        return key in self.columns


def paise(rupees: Any) -> int:
    """Rupees to whole paise, halves up, with no binary rounding on the way."""
    return int((Decimal(str(rupees)) * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def _text(value: Any) -> str:
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return re.sub(r"\s+", " ", "" if value is None else str(value)).strip()


def _value(raw: Any, kind: str, day_first: bool) -> tuple[Any, bool]:
    """(value, readable). An empty cell is (None, True)."""
    text = _text(raw)
    if text.lower() in NOTHING:
        return None, True
    if kind == "text":
        return text, True
    if kind == "date":
        day = parse_date(raw, day_first)
        return (date.fromisoformat(day), True) if day else (None, False)
    if kind == "yesno":
        word = text.lower()
        return (True, True) if word in YES else (False, True) if word in NO else (None, False)
    amount, marker = parse_amount(raw)
    if amount is None or marker or not abs(amount) <= 1e12:   # not a number, or a Dr/Cr mark on it
        return None, False
    return (paise(amount) if kind == "money" else Decimal(str(amount))), True


def _match(headings: list[Any], columns: tuple[Column, ...]) -> dict[str, int]:
    """Which column of the sheet holds each field: the heading that comes first in the field's own list of names."""
    names = [norm_header(h) for h in headings]
    out: dict[str, int] = {}
    for c in columns:
        for want in c.names:
            hit = next((i for i, n in enumerate(names) if n == want and i not in out.values()), None)
            if hit is not None:
                out[c.key] = hit
                break
    return out


def sheets(upload: Upload, what: str) -> list[Sheet]:
    try:
        sheets = read_tables(upload.data, upload.name)
    except Exception as e:  # a corrupt or unusual workbook
        raise Problem(f"{what}: {upload.name} can't be read. Use Excel (.xlsx, .xls), CSV or text. "
                      f"({type(e).__name__})") from e
    if not sheets:
        raise Problem(f"{what}: {upload.name} is empty.")
    return sheets


def read(upload: Upload, what: str, columns: tuple[Column, ...], sheet: str | None = None, empty_ok: bool = False) -> Table:
    """The table in a file: on the named sheet, or on the one whose headings fit best. Rows with nothing in any of the
    columns are skipped, and so is a row that only says "Total". A table with no rows stops the check unless `empty_ok`."""
    needed = [c for c in columns if c.required]
    best: tuple[int, int, Sheet, int, dict[str, int]] | None = None
    for s in sheets(upload, what):
        if sheet is not None and s.name.strip().upper() != sheet.upper():
            continue
        for h in range(min(len(s.rows), 40)):
            headings, start, other = header_names(s.rows, h)
            # On a GST return's sheet of amendments, the first columns are the original invoice's. They are left out.
            found = _match(_own_columns(s.rows, headings, min(h, h if other is None else other)), columns)
            score = (sum(c.key in found for c in needed), len(found))
            if found and (best is None or score > best[:2]):
                best = (*score, s, start, found)
    if best is None or best[0] < len(needed):
        missing = [c.label for c in needed if best is None or c.key not in best[4]]
        raise Problem(f"{what}: {upload.name} has no column for {', '.join(missing)}. Name the columns on one row, "
                      "or start from the sample file.")
    _, _, s, start, found = best
    if s.cut:
        raise Problem(f"{what}: {upload.name} has more than 20,000 rows. Split it and check each part.")
    headings = header_names(s.rows, start - 1)[0]
    table = Table(upload.name, [], {k: _text(headings[i]) for k, i in found.items()})
    dates = [r[i] for c in columns if c.kind == "date" and (i := found.get(c.key)) is not None
             for r in s.rows[start:] if i < len(r)]
    day_first, certain = date_order(dates)
    if dates and not certain:
        table.notes.append(f"Dates in {upload.name} are read as day, month, year.")
    for n, cells in enumerate(s.rows[start:], start=start + 1):
        row = Row(n, {})
        for c in columns:
            if c.key in found:
                raw = cells[found[c.key]] if found[c.key] < len(cells) else None
                value, readable = _value(raw, c.kind, day_first)
                row.values[c.key] = value
                if not readable:
                    row.bad[c.key] = _text(raw)[:60]
        texts = [v for c in columns if c.kind == "text" and (v := row.values.get(c.key))]
        if not row.bad and all(v is None for v in row.values.values()):
            continue
        if len(texts) <= 1 and all(re.fullmatch(r"(grand |sub ?)?total:?", t, re.I) for t in texts) and texts:
            continue
        table.rows.append(row)
    if not table.rows and not empty_ok:
        raise Problem(f"{what}: {upload.name} has column names but no rows under them.")
    return table
