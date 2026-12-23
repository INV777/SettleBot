"""Whether two invoices are one: the same number from the same supplier, in one file or in two."""
from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Callable
from datetime import date
from functools import lru_cache
from typing import Any, NamedTuple

from .bank_names import account_and_ifsc
from .models import LineItem
from .normalize import invoice_number
from .registry_ids import compact, gstin_problem
from .store import Store


def invoice_number_runs(value: Any) -> str:
    """An invoice number as its runs of letters and of digits, each without leading zeros: 2026-27/045 and 2026-27/45 are
    2026-27-45, while 1/12 and 11/2 stay apart. Empty when there is no letter or digit."""
    if isinstance(value, float) and value.is_integer():  # 101.0, from a file that keeps numbers as decimals
        value = int(value)
    text = "".join(str(unicodedata.digit(ch)) if ch.isdecimal() else ch
                   for ch in unicodedata.normalize("NFKC", "" if value is None else str(value)).upper())
    return "-".join(r.lstrip("0") or "0" if r.isdigit() else r for r in re.findall(r"[^\W\d_]+|[0-9]+", text))


def invoice_number_forms(item: LineItem) -> frozenset[str]:
    """Both ways an invoice's number is compared inside one run (invoice_number and invoice_number_runs): two invoices
    share a number when they share a form. A false match there is held for a person with the reason shown."""
    plain = invoice_number(item)
    return frozenset() if plain is None else frozenset({plain, invoice_number_runs(item.invoice_no)} - {""})


def financial_year(day: Any) -> int | None:
    """The Indian financial year (April to March) a date falls in, by its starting year; None if it isn't a date."""
    try:
        d = date.fromisoformat(str(day)[:10])
    except ValueError:
        return None
    return d.year if d.month >= 4 else d.year - 1


class _Invoice(NamedTuple):
    number: str
    vendor: str
    gstin: str
    account: tuple[str, str]
    amount: Any
    day: date | None


@lru_cache(maxsize=65536)
def _invoice(raw_json: str) -> _Invoice:
    raw = json.loads(raw_json)
    gstin = compact(raw.get("gstin"))
    try:
        day = date.fromisoformat(str(raw.get("date"))[:10])
    except ValueError:
        day = None
    return _Invoice(invoice_number_runs(raw.get("invoice_no")), str(raw.get("vendor_id") or "").strip(),
                    gstin if gstin and not gstin_problem(gstin) else "", account_and_ifsc(raw.get("bank_account")),
                    raw.get("amount_inr", raw.get("amount")), day)


def _same_invoice(a: _Invoice, b: _Invoice) -> bool:
    """Whether two verified invoices in different files are one invoice: the same number from the same supplier. When both
    show a GSTIN, that decides, as two registrations of one company number their invoices apart; otherwise the same
    vendor ID or the same bank account does (a verified invoice's account is the vendor's own). A supplier may start its
    numbers again each financial year, so across years only the same amount within 90 days counts (a copy sent again in
    April). A date that can't be read counts as the same year: a doubt stops a payment rather than sending it twice."""
    if not a.number or a.number != b.number:
        return False
    if a.gstin and b.gstin:
        if a.gstin != b.gstin:
            return False
    elif not ((a.vendor and a.vendor == b.vendor) or (a.account[0] and a.account == b.account)):
        return False
    if a.day is None or b.day is None or financial_year(a.day) == financial_year(b.day):
        return True
    return a.amount == b.amount and abs((a.day - b.day).days) <= 90


# Other runs' payments with their invoices, oldest first. instr() skips invoices whose number can't match before Python
# reads them: a large books database is searched for every line.
_PAID_INVOICES = ("SELECT p.*, i.raw_json AS invoice_json FROM payments p JOIN items i ON i.run_id = p.run_id "
                  "AND i.item_key = p.item_key WHERE p.run_id <> ? AND i.kind = 'invoice' AND instr(i.raw_json, ?) "
                  "ORDER BY p.created_at, p.run_id, i.line_no")


def _payment(row: Any) -> dict:
    return {k: v for k, v in dict(row).items() if k != "invoice_json"}


def other_run_payment(q: Callable[..., Any], run_id: str, item_key: str) -> dict | None:
    """The first payment another run made or started for this line or for the same invoice in another file, the line's
    own first, then the oldest. q runs a query: the store's, or a write transaction's own."""
    row = q("SELECT * FROM payments WHERE item_key=? AND run_id<>? ORDER BY created_at, run_id LIMIT 1",
            (item_key, run_id)).fetchone()
    if row:
        return dict(row)
    mine = q("SELECT raw_json FROM items WHERE run_id=? AND item_key=? AND kind='invoice' AND status='VERIFIED'",
             (run_id, item_key)).fetchone()
    if not mine or not _invoice(mine["raw_json"]).number:
        return None
    this = _invoice(mine["raw_json"])
    digits = max(re.findall(r"[0-9]+", this.number), key=len, default="")
    return next((_payment(r) for r in q(_PAID_INVOICES, (run_id, digits)) if _same_invoice(this, _invoice(r["invoice_json"]))),
                None)


def other_run_payments(store: Store, run_id: str, skip: set[str]) -> dict[str, dict]:
    """other_run_payment for the invoices of a run at once, by item key, leaving out the item keys in skip."""
    out: dict[str, dict] = {}
    paid: dict[str, list[Any]] = {}
    for r in store.q(_PAID_INVOICES, (run_id, "")):
        paid.setdefault(_invoice(r["invoice_json"]).number, []).append(r)
    for it in store.q("SELECT item_key, raw_json FROM items WHERE run_id=? AND kind='invoice' AND status='VERIFIED'",
                      (run_id,)) if paid else []:
        this = _invoice(it["raw_json"])
        if it["item_key"] not in skip:
            same = next((r for r in paid.get(this.number, []) if _same_invoice(this, _invoice(r["invoice_json"]))), None)
            if same:
                out[it["item_key"]] = _payment(same)
    return out
