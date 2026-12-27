"""Whether two invoices are one: the same number from the same supplier, in one file or in two."""
from __future__ import annotations

import json
import re
import unicodedata
from datetime import date, datetime
from functools import lru_cache
from typing import Any, NamedTuple
from weakref import WeakKeyDictionary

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
    joined: str
    vendor: str
    gstin: str
    account: tuple[str, str]
    paise: int | None
    day: date | None


def _day(value: Any) -> date | None:
    for form in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y"):
        try:
            return datetime.strptime(str(value).strip()[:10], form).date()
        except ValueError:
            continue
    return None


@lru_cache(maxsize=65536)
def _invoice(raw_json: str) -> _Invoice:
    raw = json.loads(raw_json)
    gstin = compact(raw.get("gstin"))
    try:
        paise = round(float(raw.get("amount_inr", raw.get("amount"))) * 100)
    except (TypeError, ValueError, OverflowError):
        paise = None
    runs = invoice_number_runs(raw.get("invoice_no"))
    return _Invoice(runs, runs.replace("-", ""), str(raw.get("vendor_id") or "").strip(),
                    gstin if gstin and not gstin_problem(gstin) else "", account_and_ifsc(raw.get("bank_account")),
                    paise, _day(raw.get("date")))


def _same_invoice(a: _Invoice, b: _Invoice) -> bool:
    """Whether two verified invoices in different files are one invoice: the same number from the same supplier.
    A number split differently (TF/26-27/101 and TF/2627/101) counts only with the same amount, since 1/12 and 11/2 are two
    invoices. When both
    show a GSTIN, that decides, as two registrations of one company number their invoices apart; otherwise the same
    vendor ID or the same bank account does (a verified invoice's account is the vendor's own). A supplier may start its
    numbers again each financial year, so across years only the same amount within 90 days counts (a copy sent again in
    April). A date that can't be read counts as the same year: a doubt stops a payment rather than sending it twice."""
    same_amount = a.paise is not None and a.paise == b.paise
    if not a.number or not (a.number == b.number or (same_amount and a.joined == b.joined)):
        return False
    if a.gstin and b.gstin:
        if a.gstin != b.gstin:
            return False
    elif not ((a.vendor and a.vendor == b.vendor) or (a.account[0] and a.account == b.account)):
        return False
    if a.day is None or b.day is None or financial_year(a.day) == financial_year(b.day):
        return True
    return same_amount and abs((a.day - b.day).days) <= 90


def invoice_key(raw_json: str) -> str:
    """What two copies of one invoice always share, to look up the few that same_invoice has to compare."""
    return _invoice(raw_json).joined


def same_invoice(a_json: str, b_json: str) -> bool:
    """_same_invoice for two items rows' raw_json."""
    return _same_invoice(_invoice(a_json), _invoice(b_json))


_PAID: WeakKeyDictionary[Store, tuple[tuple[int, int], dict[str, list[Any]]]] = WeakKeyDictionary()


def _paid(store: Store) -> dict[str, list[Any]]:
    """Every run's invoice payments, oldest first, by number. Kept until the database changes in any way: SQLite counts
    this connection's changes (total_changes) and says when another one has committed (data_version). So it is never out
    of date, also inside the transaction that records a payment, while a page that asks for every line reads it once."""
    seen = (store.conn.execute("PRAGMA data_version").fetchone()[0], store.conn.total_changes)
    kept = _PAID.get(store)
    if kept is None or kept[0] != seen:
        by_number: dict[str, list[Any]] = {}
        for r in store.q("SELECT p.*, i.raw_json AS invoice_json FROM payments p JOIN items i ON i.run_id = p.run_id AND "
                         "i.item_key = p.item_key WHERE i.kind = 'invoice' ORDER BY p.created_at, p.run_id, i.line_no"):
            by_number.setdefault(_invoice(r["invoice_json"]).joined, []).append(r)
        kept = _PAID[store] = (seen, by_number)
    return kept[1]


def _elsewhere(store: Store, run_id: str, raw_json: str) -> dict | None:
    if store.separate_runs:
        return None
    return _match_payment(_paid(store), run_id, raw_json)


def _match_payment(paid: dict[str, list[Any]], run_id: str, raw_json: str) -> dict | None:
    this = _invoice(raw_json)
    for r in paid.get(this.joined, []):
        if r["run_id"] != run_id and _same_invoice(this, _invoice(r["invoice_json"])):
            return {k: v for k, v in dict(r).items() if k != "invoice_json"}
    return None


def other_run_payment(store: Store, run_id: str, item_key: str) -> dict | None:
    """The first payment another run made or started for this line or for the same invoice in another file, the line's
    own first, then the oldest."""
    row = store.one("SELECT * FROM payments WHERE item_key=? AND run_id<>? ORDER BY created_at, run_id LIMIT 1",
                    (item_key, run_id))
    if row:
        return dict(row)
    mine = store.one("SELECT raw_json FROM items WHERE run_id=? AND item_key=? AND kind='invoice' AND status='VERIFIED'",
                     (run_id, item_key))
    return _elsewhere(store, run_id, mine["raw_json"]) if mine else None


def other_run_payments(store: Store, run_id: str, skip: set[str]) -> dict[str, dict]:
    """The same invoice's payment in another file for each invoice of a run, by item key, leaving out those in skip."""
    if store.separate_runs:
        return {}
    # Check SQLite's data version once per report, not again for each verified invoice.
    paid = _paid(store)
    rows = store.q("SELECT item_key, raw_json FROM items WHERE run_id=? AND kind='invoice' AND status='VERIFIED'", (run_id,))
    found = {r["item_key"]: _match_payment(paid, run_id, r["raw_json"]) for r in rows if r["item_key"] not in skip}
    return {key: row for key, row in found.items() if row}
