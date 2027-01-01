"""Rebuild settlebot/confusables.py, the letters and digits that look Latin, from Unicode's confusables.txt.

  python scripts/make_confusables.py confusables.txt

confusables.txt is Unicode's list of characters that look alike (UTS #39, https://www.unicode.org/reports/tr39/):
https://www.unicode.org/Public/security/latest/confusables.txt, or ICU's copy at
https://github.com/unicode-org/icu/blob/main/icu4c/source/data/unidata/confusables.txt. It is read here, offline; SettleBot
itself never downloads it. A character is kept when it is outside ASCII, a letter, digit or mark (only those are read
into a name or a domain), unchanged by NFKC (which skeleton() applies first, so a character NFKC changes is never looked
up) and confusable with Latin letters or digits only. It maps to those, in small letters: Greek ο to o, Armenian հ to h,
Latin ɡ to g, Devanagari ० to o.

A small letter whose capital looks like a Latin capital maps to that letter as well (Greek ε, as Ε looks like E), unless
Unicode lists the small letter itself, whatever it looks like (Greek ν looks like v, though Ν looks like N; Greek η
looks like n̩, though Η looks like H): canonical() puts names in capitals and the lookalike checks compare them, and
domains, in small letters, so a capital is often seen as its small letter.

A second, short table holds the characters NFKC changes into something skeleton() doesn't read as what they look like:
Greek ϲ (a lunate sigma, looks like c) becomes ς, its capital Ϲ becomes Σ, Latin ſ (long s, looks like f) becomes
s. lookalike.py reads these before NFKC too, as one more reading, so they count as the letters they look like.
Every other character NFKC changes is already read as what it looks like (full-width ａ is a, a bold 𝟏 is 1, read as l).

Run it with the project's Python (.python-version): what counts as a letter, and NFKC, come from its Unicode data, the
same data the rest of SettleBot reads text with. Characters newer than that data are left out, and the file says how
many: that Python reads them as unassigned, never as part of a name or a domain.
"""
from __future__ import annotations

import argparse
import hashlib
import re
import sys
import unicodedata
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "settlebot" / "confusables.py"
sys.path.insert(0, str(ROOT))
# How skeleton() folds 0, 1, i, rn and the hand-made Cyrillic letters, for the second table. This module doesn't import
# settlebot/confusables.py, so the script can rebuild that file when it is missing or out of date.
from settlebot.lookalike_rules import CYRILLIC, MULTI, SINGLE  # noqa: E402

NOTICE = """\
UNICODE LICENSE V3

COPYRIGHT AND PERMISSION NOTICE

Copyright © 1991-2026 Unicode, Inc.

NOTICE TO USER: Carefully read the following legal agreement. BY
DOWNLOADING, INSTALLING, COPYING OR OTHERWISE USING DATA FILES, AND/OR
SOFTWARE, YOU UNEQUIVOCALLY ACCEPT, AND AGREE TO BE BOUND BY, ALL OF THE
TERMS AND CONDITIONS OF THIS AGREEMENT. IF YOU DO NOT AGREE, DO NOT
DOWNLOAD, INSTALL, COPY, DISTRIBUTE OR USE THE DATA FILES OR SOFTWARE.

Permission is hereby granted, free of charge, to any person obtaining a
copy of data files and any associated documentation (the "Data Files") or
software and any associated documentation (the "Software") to deal in the
Data Files or Software without restriction, including without limitation
the rights to use, copy, modify, merge, publish, distribute, and/or sell
copies of the Data Files or Software, and to permit persons to whom the
Data Files or Software are furnished to do so, provided that either (a)
this copyright and permission notice appear with all copies of the Data
Files or Software, or (b) this copyright and permission notice appear in
associated Documentation.

THE DATA FILES AND SOFTWARE ARE PROVIDED "AS IS", WITHOUT WARRANTY OF ANY
KIND, EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF
MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT OF
THIRD PARTY RIGHTS.

IN NO EVENT SHALL THE COPYRIGHT HOLDER OR HOLDERS INCLUDED IN THIS NOTICE
BE LIABLE FOR ANY CLAIM, OR ANY SPECIAL INDIRECT OR CONSEQUENTIAL DAMAGES,
OR ANY DAMAGES WHATSOEVER RESULTING FROM LOSS OF USE, DATA OR PROFITS,
WHETHER IN AN ACTION OF CONTRACT, NEGLIGENCE OR OTHER TORTIOUS ACTION,
ARISING OUT OF OR IN CONNECTION WITH THE USE OR PERFORMANCE OF THE DATA
FILES OR SOFTWARE.

Except as contained in this notice, the name of a copyright holder shall
not be used in advertising or otherwise to promote the sale, use or other
dealings in these Data Files or Software without prior written
authorization of the copyright holder.

SPDX-License-Identifier: Unicode-3.0"""

_LATIN = re.compile(r"[a-z0-9]+")


def read(path: Path) -> tuple[dict[str, str], dict[str, str], str, int]:
    """(character -> the Latin letters or digits it looks like, in small letters; the same for the characters NFKC
    changes into something not read as that (the second table); the file's version line; how many characters that
    look Latin this Python's Unicode data doesn't know yet)."""
    text = path.read_text(encoding="utf-8-sig")
    version = next((m.group(1) for m in re.finditer(r"^#\s*Version:\s*(\S+)", text, re.M)), "unknown")
    found: dict[str, str] = {}
    changed: dict[str, str] = {}
    listed, unknown = set(), 0
    for line in text.splitlines():
        fields = [f.strip() for f in line.split("#", 1)[0].split(";")]
        if len(fields) < 2 or not fields[0]:
            continue
        source = "".join(chr(int(c, 16)) for c in fields[0].split())
        target = "".join(chr(int(c, 16)) for c in fields[1].split()).lower()
        listed.add(source)
        if len(source) == 1 and _LATIN.fullmatch(target) and not source.isascii():
            if kept(source):
                found[source] = target
            elif kept(source, nfkc_changes=True):
                changed[source] = target
            unknown += unicodedata.category(source) == "Cn"
    for source, target in list(found.items()):  # a small letter whose capital looks Latin, unless listed itself
        small = source.lower()
        if small != source and len(small) == 1 and small not in listed and kept(small):
            found[small] = target
    before = {c: target for c, target in changed.items() if reads_as(c, found) != reads_as(target, found)}
    return found, before, version, unknown


def kept(char: str, nfkc_changes: bool = False) -> bool:
    """A letter, digit or mark outside ASCII that NFKC leaves as it is (or, with nfkc_changes, one it changes)."""
    return not char.isascii() and unicodedata.category(char)[0] in "LNM" and \
        (unicodedata.normalize("NFKC", char) != char) == nfkc_changes


def reads_as(text: str, found: dict[str, str]) -> str:
    """What skeleton() reads `text` as, with `found` as its table: NFKC, the table with the hand-made Cyrillic letters
    over it (capitals, then small letters), then 0, 1 and i as o, l and l, and rn as m. Full-width ａ and a bold 𝟏
    read as they look (a, l); Greek ϲ reads as ς."""
    table = {**str.maketrans(found), **CYRILLIC}
    s = unicodedata.normalize("NFKC", text).translate(table).lower().translate(table).translate(SINGLE)
    for a, b in MULTI:
        s = s.replace(a, b)
    return s


def escaped(chars: str) -> str:
    """Every character as an escape, so no right-to-left letter or combining mark changes how the file reads."""
    return "".join(f"\\u{ord(c):04x}" if ord(c) <= 0xFFFF else f"\\U{ord(c):08x}" for c in chars)


_KIND = {"LETTER", "DIGIT", "SIGN", "SMALL", "CAPITAL", "SYLLABLE", "SYLLABICS", "VOWEL", "LIGATURE", "NUMBER", "MARK"}


def scripts(chars: str) -> str:
    """The alphabets the characters come from, for a comment: 'Greek, Old Italic' (the words before LETTER etc.)."""
    names = set()
    for c in chars:
        words = unicodedata.name(c, "").split(" ")
        cut = next((i for i, w in enumerate(words) if w in _KIND), 1) or 1
        names.add(" ".join(words[:cut]).title())
    return ", ".join(sorted(names - {""}))


def table(found: dict[str, str]) -> list[str]:
    """The body lines of a dict from what the characters look like to the characters, each group with a comment."""
    groups: dict[str, list[str]] = defaultdict(list)
    for source in sorted(found):
        groups[found[source]].append(source)
    out = []
    for target in sorted(groups, key=lambda t: (len(t), t)):
        chars = "".join(groups[target])
        out.append(f"    # {target}: {len(chars)} ({scripts(chars)})")
        body = escaped(chars)
        step = 96  # 16 escapes of 6 characters per line; a 10-character \U escape is never split
        parts, i = [], 0
        while i < len(body):
            j = min(i + step, len(body))
            while j < len(body) and body[j] != "\\":
                j += 1
            parts.append(body[i:j])
            i = j
        if len(parts) == 1:
            out.append(f'    "{target}": "{parts[0]}",')
        else:
            out.append(f'    "{target}": (')
            out += [f'        "{p}"' for p in parts]
            out.append("    ),")
    return out


def render(found: dict[str, str], before: dict[str, str], version: str, digest: str, unknown: int) -> str:
    out = [
        '"""Characters that look like Latin letters or digits, from Unicode\'s confusables (UTS #39).',
        "",
        f"Generated by scripts/make_confusables.py from confusables.txt version {version} (sha256 {digest[:16]}…); don't",
        "edit by hand. Each key is what the characters in its string look like, in small letters. lookalike.skeleton() reads",
        "a character in any of them as that key. Every character is written as an escape. Left out: "
        f"{unknown} characters newer than",
        f"this Python's Unicode data ({unicodedata.unidata_version}), which reads them as unassigned, not as letters.",
        "",
        "The data is Unicode's, under this notice:",
        "",
        *NOTICE.splitlines(),
        '"""',
        "",
        f"UNICODE_VERSION = {version!r}",
        "",
        "LOOKS_LATIN: dict[str, str] = {",
        *table(found),
        "}",
        "",
        "# Characters NFKC changes into something skeleton() doesn't read as what they look like (Greek ϲ becomes ς, Latin ſ",
        "# becomes s). lookalike.py reads these as the key before NFKC too, as one more reading.",
        "LOOKS_LATIN_BEFORE_NFKC: dict[str, str] = {",
        *table(before),
        "}",
    ]
    return "\n".join(out) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("confusables", type=Path, help="Unicode's confusables.txt")
    ap.add_argument("--out", type=Path, default=OUT)
    args = ap.parse_args()
    found, before, version, unknown = read(args.confusables)
    digest = hashlib.sha256(args.confusables.read_bytes()).hexdigest()
    args.out.write_text(render(found, before, version, digest, unknown), encoding="utf-8")
    print(f"{args.out}: {len(found)} characters and {len(before)} read before NFKC, confusables.txt {version}, "
          f"sha256 {digest}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
