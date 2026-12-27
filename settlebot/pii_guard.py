"""Mask Indian personal and financial identifiers before text leaves the machine or hits a log."""
from __future__ import annotations

import re
from typing import overload

from phonenumbers import Leniency, PhoneNumberMatcher

_RULES: list[tuple[str, re.Pattern, str]] = [
    ("email", re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b"), "[EMAIL]"),
    # Whatever stands before the @, a phone number included, so no part of the ID is left behind. Any bank's name counts:
    # new ones appear too often for a list. After the email rule, which takes an address with a domain.
    ("upi", re.compile(r"\b[\w.-]{2,}@[a-z][a-z0-9]+\b", re.I), "[UPI]"),
    # A GSTIN is the state code, the holder's PAN, an entity number, Z and a check character. A proprietor's GSTIN
    # carries their personal PAN, so the whole GSTIN is masked, in any case.
    ("gstin", re.compile(r"(?<![0-9A-Za-z])[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][0-9A-Z]{3}(?![0-9A-Za-z])", re.I), "[GSTIN]"),
    # The same with spaces, hyphens or dots inside it, as people type it. Its Z is required, so ordinary words and
    # numbers that happen to alternate are left alone.
    ("gstin", re.compile(r"(?<!\d)(?![0-9A-Z]{15})" + r"[\s.\-–]{0,2}".join(["[0-9]"] * 2 + ["[A-Z]"] * 5 + ["[0-9]"] * 4
                                                            + ["[A-Z]", "[0-9A-Z]", "Z", "[0-9A-Z]"])
                         + r"(?![0-9A-Za-z])", re.I), "[GSTIN]"),
    # A PAN is masked wherever it stands between non-letters, in any case, so the PAN inside a GSTIN that the rule
    # above doesn't take whole (run into other text, mistyped or cut short) is masked as well.
    ("pan", re.compile(r"(?<![A-Za-z])[A-Z]{5}[0-9]{4}[A-Z](?![A-Za-z])", re.I), "[PAN]"),
    ("aadhaar", re.compile(r"\b[2-9][0-9]{3}\s?[0-9]{4}\s?[0-9]{4}\b"), "[AADHAAR]"),
    ("ifsc", re.compile(r"\b[A-Z]{4}0[A-Z0-9]{6}\b"), "[IFSC]"),
    ("phone", re.compile(r"(?<!\d)(?:\+?91[\s-]?)?[6-9]\d{9}(?!\d)"), "[PHONE]"),
    ("account", re.compile(r"(?<!\d)\d{9,18}(?!\d)"), "[ACCOUNT]"),
    # Run into letters ("PANAAEPT4821K"), it is masked when its fourth letter is a real PAN holder type.
    ("pan", re.compile(r"[A-Z]{3}[ABCFGHJLPT][A-Z][0-9]{4}[A-Z]", re.I), "[PAN]"),
    # A mobile number in two groups. The library below gives up on one that stands next to another number, such as a PIN
    # code, a date or an amount.
    ("phone", re.compile(r"(?<!\d)(?:\+?91[\s-]?|0)?[6-9]\d{4}[\s-]\d{5}(?!\d)"), "[PHONE]"),
]

# What mask() puts in. Other text in square brackets is the bank's own.
TAG = re.compile(rf"\[({'|'.join(sorted({repl.strip('[]') for _, _, repl in _RULES}))})\]")


def mask(text: str) -> str:
    if not text:
        return text
    for _, pat, repl in _RULES:
        text = pat.sub(repl, text)
    return _mask_phones(text)


def _mask_phones(text: str) -> str:
    """Phone numbers written with spaces, hyphens or brackets, landlines included, which the phone rules above miss.
    Only numbers that are valid in India (or carry another country's + code) count. A toll-free number is one too."""
    for m in reversed(list(PhoneNumberMatcher(text, "IN", leniency=Leniency.VALID, max_tries=65535 + len(text)))):
        text = f"{text[:m.start]}[PHONE]{text[m.end:]}"
    return text


@overload
def mask_account(number: str) -> str: ...
@overload
def mask_account(number: str | None) -> str | None: ...
def mask_account(number: str | None) -> str | None:
    """Show only the last 4 digits, the way a bank statement does. Text in, text out: only None stays None."""
    if not number:
        return number
    digits = re.sub(r"\D", "", str(number))
    return ("X" * max(0, len(digits) - 4)) + digits[-4:] if digits else number
