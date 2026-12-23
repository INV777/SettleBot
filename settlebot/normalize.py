"""Turn a raw bank descriptor such as 'RAZ*SWIGGY BLR' into a merchant query."""
from __future__ import annotations

import re
import unicodedata
from datetime import date
from typing import Any

from .models import LineItem, sha256

_SPACES = re.compile(r"\s+")
_NON_WORD = re.compile(r"[^A-Z0-9&.\- ]")


def clean(text: str) -> str:
    return _SPACES.sub(" ", text.upper()).strip()


def normalize_descriptor(desc: str, cfg: dict[str, Any]) -> dict[str, Any]:
    dcfg = cfg.get("descriptor", {})
    prefixes: dict[str, str] = dcfg.get("processor_prefixes", {})
    cities = {c.upper() for c in dcfg.get("city_tokens", [])}

    text = clean(desc)
    processor = None
    for prefix, name in sorted(prefixes.items(), key=lambda kv: -len(kv[0])):
        if text.startswith(prefix.upper()):
            processor = name
            text = text[len(prefix):].strip()
            break

    tokens = _NON_WORD.sub(" ", text).split()
    city = None
    while len(tokens) > 1 and tokens[-1] in cities:
        city = tokens.pop()
    merchant = " ".join(tokens).strip()
    return {"merchant": merchant, "processor": processor, "city": city, "descriptor_norm": clean(desc)}


def invoice_number(item: LineItem) -> str | None:
    """The invoice number as duplicates are compared (capitals and digits only), or None for bank lines and invoices
    without a number."""
    if item.kind != "invoice" or not item.invoice_no:
        return None
    inv = re.sub(r"[^A-Z0-9]", "", str(item.invoice_no).upper())
    return re.sub(r"(?<!\d)0+(?=\d)", "", inv)  # INV-0101 == INV-101, but INV-1001 stays distinct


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


def invoice_number_key(item: LineItem) -> str | None:
    """Vendor + normalised invoice number, or None for bank lines and invoices without a number."""
    inv = invoice_number(item)
    return None if inv is None else f"{item.vendor_id}|{inv}"


def financial_year(day: Any) -> int | None:
    """The Indian financial year (April to March) a date falls in, by its starting year; None if it isn't a date."""
    try:
        d = date.fromisoformat(str(day)[:10])
    except ValueError:
        return None
    return d.year if d.month >= 4 else d.year - 1


def fingerprint(item: LineItem, descriptor_norm: str) -> str:
    """Bank lines: same date + descriptor + amount. Invoices: same vendor + invoice number + amount
    (a re-sent invoice often carries a new date, so the date is left out)."""
    key = invoice_number_key(item)
    if key:
        return sha256(f"invoice|{key}|{item.amount_paise}")[:32]
    return sha256(f"{item.kind}|{item.date}|{descriptor_norm}|{item.amount_paise}")[:32]
