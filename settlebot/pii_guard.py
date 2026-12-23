"""Mask Indian personal and financial identifiers before text leaves the machine or hits a log."""
from __future__ import annotations

import re

from phonenumbers import Leniency, PhoneNumberMatcher

_RULES: list[tuple[str, re.Pattern, str]] = [
    ("email", re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b"), "[EMAIL]"),
    # A GSTIN is the state code, the holder's PAN, an entity number, Z and a check character. A proprietor's GSTIN
    # carries their personal PAN, so the whole GSTIN is masked, in any case.
    ("gstin", re.compile(r"(?<![0-9A-Za-z])[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][0-9A-Z]{3}(?![0-9A-Za-z])", re.I), "[GSTIN]"),
    # The same with spaces or hyphens inside it, as people type it. Its Z is required, so ordinary words and numbers
    # that happen to alternate are left alone.
    ("gstin", re.compile(r"(?<![0-9A-Za-z])(?:[0-9][\s-]?){2}(?:[A-Z][\s-]?){5}(?:[0-9][\s-]?){4}[A-Z][\s-]?[0-9A-Z][\s-]?Z"
                         r"[\s-]?[0-9A-Z](?![0-9A-Za-z])", re.I), "[GSTIN]"),
    # A PAN is masked wherever it stands between non-letters, in any case, so the PAN inside a GSTIN that the rule
    # above doesn't take whole (run into other text, mistyped or cut short) is masked as well.
    ("pan", re.compile(r"(?<![A-Za-z])[A-Z]{5}[0-9]{4}[A-Z](?![A-Za-z])", re.I), "[PAN]"),
    # Run into letters ("PANAAEPT4821K"), it is masked when its fourth letter is a real PAN holder type.
    ("pan", re.compile(r"[A-Z]{3}[ABCFGHJLPT][A-Z][0-9]{4}[A-Z]", re.I), "[PAN]"),
    ("aadhaar", re.compile(r"\b[2-9][0-9]{3}\s?[0-9]{4}\s?[0-9]{4}\b"), "[AADHAAR]"),
    ("ifsc", re.compile(r"\b[A-Z]{4}0[A-Z0-9]{6}\b"), "[IFSC]"),
    ("phone", re.compile(r"(?<!\d)(?:\+?91[\s-]?)?[6-9]\d{9}(?!\d)"), "[PHONE]"),
    ("account", re.compile(r"(?<!\d)\d{9,18}(?!\d)"), "[ACCOUNT]"),
    ("upi", re.compile(r"\b[\w.-]{2,}@(?:ok\w+|ybl|ibl|axl|upi|paytm|apl|icici|sbi|hdfcbank)\b", re.I), "[UPI]"),
]


def mask(text: str) -> str:
    if not text:
        return text
    for _, pat, repl in _RULES:
        text = pat.sub(repl, text)
    return _mask_phones(text)


def _mask_phones(text: str) -> str:
    """Phone numbers written with spaces, hyphens or brackets, landlines included, which the phone rule above misses.
    Only numbers that are valid in India (or carry another country's + code) count. A toll-free number is one too."""
    for m in reversed(list(PhoneNumberMatcher(text, "IN", leniency=Leniency.VALID))):
        text = f"{text[:m.start]}[PHONE]{text[m.end:]}"
    return text


def mask_account(number: str | None) -> str | None:
    """Show only the last 4 digits, the way a bank statement does."""
    if not number:
        return number
    digits = re.sub(r"\D", "", str(number))
    return ("X" * max(0, len(digits) - 4)) + digits[-4:] if digits else number
