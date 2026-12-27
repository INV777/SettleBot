"""Turn a raw bank descriptor such as 'RAZ*SWIGGY BLR' into a merchant query."""
from __future__ import annotations

import re
import unicodedata
from typing import Any

from .models import LineItem, sha256

_SPACES = re.compile(r"\s+")


def clean(text: str) -> str:
    return _SPACES.sub(" ", text.upper()).strip()


def _words_only(text: str) -> str:
    """Letters and digits of any script, with their accents and vowel signs, and & . - as they are. The rest becomes
    spaces. An accented letter is kept, not turned into the plain one: "SWÍGGY" is not Swiggy, and must not become it."""
    return "".join(ch if ch.isalnum() or ch in "&.- " or unicodedata.category(ch).startswith("M") else " " for ch in text)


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

    tokens = _words_only(unicodedata.normalize("NFC", text)).split()
    city = None
    while len(tokens) > 1 and tokens[-1] in cities:
        city = tokens.pop()
    merchant = " ".join(tokens).strip()
    return {"merchant": merchant, "processor": processor, "city": city, "descriptor_norm": clean(desc)}


def split_place(merchant: str, cfg: dict[str, Any]) -> tuple[str, str] | None:
    """('PARVATI FUELS', 'NASHIK') for a merchant that ends in a listed place, else None. A suggestion to look up, never
    a match: the word may be part of the name, so the runner accepts it only when a source states the place too."""
    name, _, last = merchant.rpartition(" ")
    places = {str(p).upper() for p in cfg.get("descriptor", {}).get("place_names", [])}
    return (name, last) if name and last in places else None


def invoice_number(item: LineItem) -> str | None:
    """The invoice number as duplicates are compared (capitals and digits only), or None for bank lines and invoices
    without a number."""
    if item.kind != "invoice" or not item.invoice_no:
        return None
    inv = re.sub(r"[^A-Z0-9]", "", str(item.invoice_no).upper())
    return re.sub(r"(?<!\d)0+(?=\d)", "", inv)  # INV-0101 == INV-101, but INV-1001 stays distinct


def invoice_number_key(item: LineItem) -> str | None:
    """Vendor + normalised invoice number, or None for bank lines and invoices without a number."""
    inv = invoice_number(item)
    return None if inv is None else f"{item.vendor_id}|{inv}"


def fingerprint(item: LineItem, descriptor_norm: str) -> str:
    """Bank lines: same date + descriptor + amount. Invoices: same vendor + invoice number + amount
    (a re-sent invoice often carries a new date, so the date is left out)."""
    key = invoice_number_key(item)
    if key:
        return sha256(f"invoice|{key}|{item.amount_paise}")[:32]
    return sha256(f"{item.kind}|{item.date}|{descriptor_norm}|{item.amount_paise}")[:32]
