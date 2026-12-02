"""Indian tax IDs on invoices and in the vendor master: GSTIN and PAN, checked offline.

A GSTIN has 15 characters: a 2-digit state code, the holder's 10-character PAN, an entity number
(1-9, then A-Z: one per registration the same PAN holds in that state), the letter Z, and a check
character computed with the Luhn mod 36 algorithm. A PAN is 5 letters, 4 digits and a letter; its 4th
letter says what kind of holder it is (C company, F firm or LLP, P individual, ...).

These checks catch typing mistakes and made-up numbers. They cannot tell whether a registration is
active or whose it is; that needs a live registry lookup, which this module never makes.
"""
from __future__ import annotations

import re

ALPHABET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"

# GST state codes. 25 (Daman and Diu before the 2020 merger into 26) and 28 (Andhra Pradesh before
# its 2014 division) are kept so an old record reads as "old", not as "made up".
STATE_CODES = {
    "01": "Jammu and Kashmir", "02": "Himachal Pradesh", "03": "Punjab", "04": "Chandigarh",
    "05": "Uttarakhand", "06": "Haryana", "07": "Delhi", "08": "Rajasthan", "09": "Uttar Pradesh",
    "10": "Bihar", "11": "Sikkim", "12": "Arunachal Pradesh", "13": "Nagaland", "14": "Manipur",
    "15": "Mizoram", "16": "Tripura", "17": "Meghalaya", "18": "Assam", "19": "West Bengal",
    "20": "Jharkhand", "21": "Odisha", "22": "Chhattisgarh", "23": "Madhya Pradesh", "24": "Gujarat",
    "25": "Daman and Diu (before 2020)", "26": "Dadra and Nagar Haveli and Daman and Diu",
    "27": "Maharashtra", "28": "Andhra Pradesh (before 2014)", "29": "Karnataka", "30": "Goa",
    "31": "Lakshadweep", "32": "Kerala", "33": "Tamil Nadu", "34": "Puducherry",
    "35": "Andaman and Nicobar Islands", "36": "Telangana", "37": "Andhra Pradesh", "38": "Ladakh",
    "97": "Other Territory", "99": "Centre Jurisdiction",
}

# The 4th letter of a PAN, as the Income Tax Department lists it.
PAN_HOLDER_TYPES = {
    "A": "association of persons", "B": "body of individuals", "C": "company",
    "F": "firm or limited liability partnership", "G": "government agency",
    "H": "Hindu undivided family", "J": "artificial juridical person", "L": "local authority",
    "P": "individual", "T": "trust",
}

_PAN_SHAPE = re.compile(r"^[A-Z]{5}[0-9]{4}[A-Z]$")


def compact(value: object) -> str:
    """The ID as people type it, without spaces, hyphens or dots, in capitals ('' for nothing)."""
    if value is None:
        return ""
    return re.sub(r"[\s.\-]", "", str(value)).upper()


def mask_pan(pan: str) -> str:
    """Hide the PAN's serial number (AAPFU0939F -> AAPFUXXXXF). A PAN can belong to a person."""
    pan = compact(pan)
    return pan[:5] + "XXXX" + pan[9:] if len(pan) == 10 else "X" * len(pan)


def gstin_check_char(first14: str) -> str:
    """The 15th character of a GSTIN, from its first 14 (Luhn mod 36)."""
    total = 0
    for i, ch in enumerate(compact(first14)):
        product = ALPHABET.index(ch) * (2 if i % 2 else 1)
        total += product // 36 + product % 36
    return ALPHABET[(36 - total % 36) % 36]


def pan_problem(pan: object) -> str | None:
    """What is wrong with a PAN's shape, in plain words, or None when it is well formed."""
    p = compact(pan)
    if len(p) != 10:
        return f"has {len(p)} characters; a PAN has 10"
    if not _PAN_SHAPE.match(p):
        return "is not in PAN format (5 letters, 4 digits, 1 letter)"
    if p[3] not in PAN_HOLDER_TYPES:
        return (f"has '{p[3]}' as its 4th letter, which is not a PAN holder type "
                f"({', '.join(sorted(PAN_HOLDER_TYPES))})")
    if p[5:9] == "0000":
        return "has serial number 0000; PAN serial numbers run from 0001 to 9999"
    return None


def gstin_problem(gstin: object) -> str | None:
    """What is wrong with a GSTIN, in plain words, or None when it is well formed and its check
    character is right."""
    g = compact(gstin)
    if len(g) != 15:
        return f"has {len(g)} characters; a GSTIN has 15"
    if not all(ch in ALPHABET for ch in g):
        return "contains characters other than letters and digits"
    if g[:2] not in STATE_CODES:
        return f"starts with '{g[:2]}', which is not a GST state code"
    pan_issue = pan_problem(g[2:12])
    if pan_issue:
        return f"does not carry a valid PAN in characters 3 to 12: that PAN {pan_issue}"
    if g[12] == "0":
        return "has 0 as its 13th character (the entity number runs 1-9, then A-Z)"
    if g[13] != "Z":
        return (f"has '{g[13]}' as its 14th character instead of the Z every regular taxpayer's GSTIN has; "
                "a person should confirm what kind of registration this is")
    if gstin_check_char(g[:14]) != g[14]:
        return "fails the GSTIN check character, so a character is mistyped or the number is not a real GSTIN"
    return None


def pan_of_gstin(gstin: object) -> str:
    """The PAN inside a GSTIN (characters 3 to 12). Only meaningful when gstin_problem() is None."""
    return compact(gstin)[2:12]


def state_of_gstin(gstin: object) -> str:
    g = compact(gstin)
    return f"{g[:2]} {STATE_CODES.get(g[:2], 'unknown state')}"
