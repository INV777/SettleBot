"""Lookalike detection for vendor names and email/web domains.

Inspired by dnstwist (github.com/elceef/dnstwist, Apache-2.0), which generates typo
permutations of a known domain. This module works the other way round: given a known
value and a candidate, it names the edit that turns one into the other, so the hold
reason can say exactly what is wrong ("one letter dropped", "0 used for o"). No dnstwist
code is copied; the fuzzer categories and the homoglyph idea are what we borrowed.
"""
from __future__ import annotations

import re
import unicodedata
from collections import Counter
from difflib import SequenceMatcher

import tldextract

from .confusables import LOOKS_LATIN, LOOKS_LATIN_BEFORE_NFKC
from .entities import canonical
from .lookalike_rules import CYRILLIC as _CYRILLIC
from .lookalike_rules import MULTI as _MULTI
from .lookalike_rules import SINGLE as _SINGLE

# Every other letter, digit or mark that looks Latin, from Unicode's confusables (settlebot/confusables.py): Greek ο,
# Armenian հ, Latin ɡ and ı, Cherokee Ꭺ, Devanagari ०. The Cyrillic letters in lookalike_rules keep their own readings.
_TO_LATIN = {**str.maketrans({c: latin for latin, chars in LOOKS_LATIN.items() for c in chars}), **_CYRILLIC}
# The few that NFKC turns into something else first, from the same list: Greek ϲ and Ϲ (look like c) become ς and Σ,
# Latin ſ (looks like f) becomes s. They are read as what they look like before NFKC, in one more reading.
_BEFORE_NFKC = str.maketrans({c: latin for latin, chars in LOOKS_LATIN_BEFORE_NFKC.items() for c in chars})
# A combining dot above (U+0307) on an i or j, or on a dotless ı or ȷ, is hidden by the letter's own dot or gives it
# one: 'ı̇' renders as i (UTS #39 section 5.4). That reading drops it too. A capital İ is i with that dot in small letters.
_DOT_ABOVE = "\u0307"
_HIDDEN_DOT = re.compile(f"(?<=[ij]){_DOT_ABOVE}+")
_SECOND_READING = set(_BEFORE_NFKC) | {ord(_DOT_ABOVE), 0x0130}
_VOWELS = set("aeiou")
_LEGAL_FORMS = {"LIMITED", "PRIVATE", "LLP", "SARL", "LLC", "INC", "GMBH", "PLC", "CORPORATION", "CORP",
                "PTE", "PTY", "SDN", "BHD", "AG", "SE", "OPC", "COMPANY", "CO"}


def _latin(text: str, before_nfkc: bool = False) -> str:
    """Each letter that looks Latin as that letter, in small letters: a capital as written (Greek Η is H), then the
    small letters (Greek ο), so 'VRLGRΟUP' and 'vrlgrουp' both read 'vrlgroup'. With before_nfkc, the letters NFKC
    would turn into something else are read first (Greek ϲ as c, not ς), and a dot above hidden by an i's own dot is
    dropped ('tcı̇express' reads 'tciexpress')."""
    if not before_nfkc:
        return unicodedata.normalize("NFKC", text).translate(_TO_LATIN).lower().translate(_TO_LATIN)
    s = unicodedata.normalize("NFKC", text.translate(_BEFORE_NFKC)).translate(_TO_LATIN).lower().translate(_TO_LATIN)
    return _HIDDEN_DOT.sub("", s)


def skeleton(text: str, before_nfkc: bool = False) -> str:
    """Fold a string to how it looks: lowercase, letters of other alphabets that look Latin to Latin, single look-alikes
    (0 for o, i and 1 for l), then pairs that look like one letter (rn for m). Single letters come first because
    Unicode reads every letter like I as l (Greek Ι, Cyrillic І), which the pairs merge ('lc' is k): read after the
    pairs, as it was, an i was l only where no pair could take it, so 'LΟGΙSΤΙCS' and 'Logistics' read apart. With
    before_nfkc, Greek ϲ reads c and Latin ſ reads f, as they look, not ς and s as NFKC makes them, and a dotless ı with
    a dot above reads i."""
    s = _latin(text, before_nfkc).translate(_SINGLE)
    for a, b in _MULTI:
        s = s.replace(a, b)
    return s


def _skeleton_before(text: str) -> str:
    """skeleton() as it was before Unicode's list: lowercase, the hand-made Cyrillic letters, confusables merged. Still one
    of the readings, so nothing it found alike passes now ('iηdiηgo' and 'lηdlηgo' are alike here, as η stays η)."""
    s = unicodedata.normalize("NFKC", text).lower().translate(_CYRILLIC)
    for a, b in _MULTI:
        s = s.replace(a, b)
    return s.translate(_SINGLE)


def looks_alike(a: str, b: str) -> bool:
    """Whether two strings look the same, read as written, in small letters or in capitals (or as skeleton() read them
    before Unicode's list). Each reading counts because names are compared in capitals (canonical) and domains in small
    letters, and a few letters change their look with their case: a Greek ν looks like v, its capital Ν like N; a Greek
    υ like u, Υ like Y. A letter NFKC changes (Greek ϲ, Latin ſ), or a dot above on an i, is read both ways, as
    written and as it looks, so 'tϲiεxpress' and 'tcı̇express' look like 'tciexpress' and nothing alike before passes."""
    readings = (False, True) if _SECOND_READING & {ord(c) for c in a + b} else (False,)
    return any(skeleton(x, early) == skeleton(y, early) for early in readings
               for x, y in ((a, b), (a.lower(), b.lower()), (a.upper(), b.upper()))) \
        or _skeleton_before(a) == _skeleton_before(b)


def _dl_edit(a: str, b: str) -> tuple[int, str]:
    """Damerau-Levenshtein distance, plus the kind of the single edit when distance is 1."""
    n, m = len(a), len(b)
    d = [[0] * (m + 1) for _ in range(n + 1)]
    for i in range(n + 1):
        d[i][0] = i
    for j in range(m + 1):
        d[0][j] = j
    for i in range(1, n + 1):
        for j in range(1, m + 1):
            cost = 0 if a[i - 1] == b[j - 1] else 1
            d[i][j] = min(d[i - 1][j] + 1, d[i][j - 1] + 1, d[i - 1][j - 1] + cost)
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                d[i][j] = min(d[i][j], d[i - 2][j - 2] + 1)
    dist = d[n][m]
    kind = ""
    if dist == 1:
        if n == m:
            diff = [i for i in range(n) if a[i] != b[i]]
            if len(diff) == 2 and a[diff[0]] == b[diff[1]] and a[diff[1]] == b[diff[0]]:
                kind = "two letters swapped"
            elif len(diff) == 1:
                x, y = a[diff[0]], b[diff[0]]
                kind = "one vowel changed" if x in _VOWELS and y in _VOWELS else _change(x, y)
        elif m == n - 1:
            kind = "one letter dropped"
        elif m == n + 1:
            extra = next((b[i] for i in range(m) if i >= n or a[i] != b[i]), "")
            kind = "hyphen added" if extra == "-" else "one letter added"
    return dist, kind


# The Public Suffix List as tldextract ships it, read offline: nothing is downloaded and nothing is cached on disk. Its
# private part counts, so a vendor's 'acme.github.io' is registered as 'acme.github.io', not as GitHub's 'github.io'.
_SUFFIXES = tldextract.TLDExtract(suffix_list_urls=(), cache_dir=None, include_psl_private_domains=True)


def registered_domain(domain: str) -> str:
    """The domain that `domain` is registered under, by the Public Suffix List: 'mail.vrlgroup.in' -> 'vrlgroup.in',
    'in.bosch.com' -> 'bosch.com', 'mail.tci.co.in' -> 'tci.co.in'. "" for an ending alone ('co.in') or no ending, and
    if the list can't be read, so domains are then compared as written only, as before the list was used."""
    try:
        return _SUFFIXES(domain).top_domain_under_public_suffix
    except Exception:  # noqa: BLE001 - a broken install: never stop a run over the list, nor pass what main held
        return ""


def compare_domains(known: str, candidate: str) -> str | None:
    """Return why `candidate` imitates `known`, or None if it is the same or unrelated. A subdomain on either side doesn't
    hide an imitation: both are first compared as the domains they are registered under, so 'vrlgr0up.in' imitates
    'mail.vrlgroup.in' (on file) and 'mail.tc5.com' imitates 'tcs.com'. Then as written, as before, so nothing held
    before passes: a subdomain in front of the sender's domain is dropped there only when a name of 5 letters or more is
    left, since without the list shorter parts are mostly endings and server names (.ne.jp, .co.in, ap., ads.) that a
    short vendor name would match by chance."""
    k, c = known.lower().strip().rstrip("."), candidate.lower().strip().rstrip(".")
    k_reg, c_reg = (registered_domain(k), registered_domain(c)) if k and c else ("", "")
    if k_reg and c_reg and (k_reg, c_reg) != (k, c):
        why = _compare_domains(k_reg, c_reg)
        if why:
            return why
    return _compare_as_written(known, candidate)


def _compare_as_written(known: str, candidate: str) -> str | None:
    why = _compare_domains(known, candidate)
    known, labels = known.lower().strip().rstrip("."), candidate.lower().strip().rstrip(".").split(".")
    if why or len(known.partition(".")[0]) < 5 or ".".join(labels).endswith("." + known):
        return why
    for i in range(max(1, len(labels) - 5), len(labels) - 1):
        why = _compare_domains(known, ".".join(labels[i:])) if len(labels[i]) >= 5 else None
        if why:
            return why
    return None


def _compare_domains(known: str, candidate: str) -> str | None:
    known, candidate = known.lower().strip().rstrip("."), candidate.lower().strip().rstrip(".")
    if not known or not candidate or known == candidate or candidate.endswith("." + known):
        return None
    k_label, _, k_tld = known.partition(".")
    c_label, _, c_tld = candidate.partition(".")
    if c_label == k_label and c_tld != k_tld:
        return f"same name with a different ending (.{c_tld} instead of .{k_tld})"
    if c_label.replace("-", "") == k_label.replace("-", "") and c_label != k_label:
        return "hyphen added or removed"
    if looks_alike(c_label, k_label) and c_label != k_label:
        return changed_characters(k_label, c_label) or "look-alike characters"
    dist, kind = _dl_edit(k_label, c_label)
    if dist == 1:
        return kind or "one character different"
    if len(k_label) >= 5 and k_label in c_label and c_label != k_label:
        return f"the real name with extra words ('{c_label}')"
    return None


def changed_characters(known: str, candidate: str) -> str:
    """Which characters turn `known` into `candidate`, for a hold reason: "'o' changed to '0'", "'m' changed to 'rn'",
    "'a' changed to Cyrillic 'а'" (a letter from another alphabet is named, since it looks the same). The two are lined
    up by the look-alike rules skeleton() uses, so 'bharti' to '8lharti' reads "'b' changed to '8' and 'h' changed to
    'lh'"; failing that, letter by letter when both are as long and each changed letter looks like the one it
    replaced, then by difflib, and then by the span from the first change to the last. "" if equal. Lined up, a letter
    that only changed case is no change, and a letter replaced by a capital of another alphabet is shown as a capital
    ("'O' changed to Greek 'Ο'" for 'Logistics' and 'LΟGISTICS'). The same change made again is counted ("… twice").
    A combining dot above goes with the letter before it ("'i' changed to 'ı̇'"), not shown as a change of its own."""
    if _DOT_ABOVE in known + candidate:
        return _changed_units(_with_dots(known), _with_dots(candidate))
    a, b = _glyphs(known), _glyphs(candidate)
    pairs = [(x, y) for (x, _), (y, _) in zip(a, b)] if [f for _, f in a] == [f for _, f in b] else []
    pairs = [p for x, y in pairs for p in (zip(x, y) if len(x) == len(y) > 1 else [(x, y)])]  # 'ic' to 'ΙC': I to Ι
    if not pairs and len(known) == len(candidate):
        pairs = list(zip(known, candidate))
        if not all(looks_alike(x, y) for x, y in pairs if x.lower() != y.lower()):
            pairs = []
    if pairs:
        ops = [(x.upper() if len(x) == 1 and y.isupper() and not y.isascii() else x, y) for x, y in pairs
               if x.lower() != y.lower()]
    else:
        ops = [(known[i1:i2], candidate[j1:j2]) for op, i1, i2, j1, j2 in
               SequenceMatcher(None, known, candidate, autojunk=False).get_opcodes() if op != "equal"]
        if not all(x and y for x, y in ops):
            start = 0
            while start < min(len(known), len(candidate)) and known[start] == candidate[start]:
                start += 1
            end = 0
            while end < min(len(known), len(candidate)) - start and known[-end - 1] == candidate[-end - 1]:
                end += 1
            ops = [(known[start:len(known) - end], candidate[start:len(candidate) - end])] if known != candidate else []
    return _said(ops)


def _said(ops: list[tuple[str, str]]) -> str:
    if not ops:
        return ""
    parts = [_change(x, y) + ("" if n == 1 else " twice" if n == 2 else f" {n} times") for (x, y), n in Counter(ops).items()]
    if len(parts) > 3:
        parts = parts[:3] + [f"{len(parts) - 3} more"]
    return parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]


def _with_dots(text: str) -> list[str]:
    """The text letter by letter, each combining dot above kept with the letter before it: 'tcı̇' -> t, c, ı̇."""
    out: list[str] = []
    for ch in text:
        if ch == _DOT_ABOVE and out:
            out[-1] += ch
        else:
            out.append(ch)
    return out


def _changed_units(a: list[str], b: list[str]) -> str:
    """changed_characters() for text with a dot above, by letters with their dots: letter by letter when both are as
    long and each changed letter looks like the one it replaced, else by difflib, else the span that changed."""
    pairs = list(zip(a, b)) if len(a) == len(b) else []
    if pairs and all(looks_alike(x, y) for x, y in pairs if x.lower() != y.lower()):
        return _said([(x.upper() if len(x) == 1 and y.isupper() and not y.isascii() else x, y) for x, y in pairs
                      if x.lower() != y.lower()])
    ops = [("".join(a[i1:i2]), "".join(b[j1:j2])) for op, i1, i2, j1, j2 in
           SequenceMatcher(None, a, b, autojunk=False).get_opcodes() if op != "equal"]
    if ops and not all(x and y for x, y in ops):
        start = next((i for i, (x, y) in enumerate(zip(a, b)) if x != y), min(len(a), len(b)))
        end = next((i for i, (x, y) in enumerate(zip(reversed(a[start:]), reversed(b[start:]))) if x != y),
                   min(len(a), len(b)) - start)
        ops = [("".join(a[start:len(a) - end]), "".join(b[start:len(b) - end]))]
    return _said(ops)


def _glyphs(text: str) -> list[tuple[str, str]]:
    """The text as the units skeleton() folds, each with what it folds to: 'arnazon' -> a, rn (m), a, z, o, n. A letter
    that looks like two (Armenian ՠ, like rn) folds as they do."""
    multi, out, i = dict(_MULTI), [], 0
    while i < len(text):
        pair = _latin(text[i:i + 2]).translate(_SINGLE) if i + 1 < len(text) else ""
        if pair in multi:
            out.append((text[i:i + 2], multi[pair]))
            i += 2
        else:
            one = _latin(text[i]).translate(_SINGLE)
            out.append((text[i], multi.get(one, one)))
            i += 1
    return out


def _change(was: str, now: str) -> str:
    """"'o' changed to Cyrillic 'о'": a side's alphabet is named when the two sides' alphabets differ. A Latin letter
    that looks like another is named too, as nothing else tells them apart: "'g' changed to 'ɡ' (Latin small letter
    script g)"."""
    sa, sb = _scripts(was), _scripts(now)
    show = (lambda s, chars: " ".join([*s, f"'{chars}'"])) if sa != sb else (lambda s, chars: f"'{chars}'")
    same = [c for c in dict.fromkeys(was + now)
            if not c.isascii() and not _scripts(c) and (_latin(c).isascii() or unicodedata.combining(c))]
    named = f" ({', '.join(unicodedata.name(c, '?').capitalize() for c in same)})" if same and sa == sb else ""
    return f"{show(sa, was)} changed to {show(sb, now)}{named}"


def _scripts(chars: str) -> list[str]:
    """The alphabets of the letters in `chars` that aren't Latin: ['Cyrillic'] for 'а'."""
    return sorted({unicodedata.name(c, "").split(" ")[0].capitalize() for c in chars if not c.isascii()}
                  - {"", "Latin", "Combining"})


# Dots that IDNA reads as dots in a domain: the ideographic and full-width full stops.
_IDN_DOTS = str.maketrans({"\u3002": ".", "\uff0e": ".", "\uff61": "."})
# What ends an address in a sender field, besides white space: the brackets, quotes and separators put around or
# between addresses, and a slash, as a web address's path starts with one.
_ADDRESS_ENDS = frozenset("<>()[]{},;:\"'`/\\@")
# Unicode's Default_Ignorable_Code_Point (DerivedCoreProperties.txt, 15.0): characters that show nothing, such as a zero
# width space, a soft hyphen, a combining grapheme joiner, a variation selector or a Hangul filler. UTS #46 drops them
# from a domain; some are marks or letters, so _in_domain alone would keep them.
_IGNORABLE = ((0x00AD, 0x00AD), (0x034F, 0x034F), (0x061C, 0x061C), (0x115F, 0x1160), (0x17B4, 0x17B5), (0x180B, 0x180F),
              (0x200B, 0x200F), (0x202A, 0x202E), (0x2060, 0x206F), (0x3164, 0x3164), (0xFE00, 0xFE0F), (0xFEFF, 0xFEFF),
              (0xFFA0, 0xFFA0), (0xFFF0, 0xFFF8), (0x1BCA0, 0x1BCA3), (0x1D173, 0x1D17A), (0xE0000, 0xE0FFF))

# The ones UTS #46 (IdnaMappingTable.txt, 15.0) drops from a domain, so mail can come from the domain without them: a
# soft hyphen, a combining grapheme joiner, Mongolian variation selectors, a zero width space, a word joiner, an
# invisible plus, variation selectors, a byte order mark, shorthand format controls. The joiners too, which its
# transitional reading drops. The other ignorable characters (a Hangul filler, a bidi mark) it refuses outright.
_DROPPED_BY_IDNA = ((0x00AD, 0x00AD), (0x034F, 0x034F), (0x180B, 0x180D), (0x180F, 0x180F), (0x200B, 0x200D),
                    (0x2060, 0x2060), (0x2064, 0x2064), (0xFE00, 0xFE0F), (0xFEFF, 0xFEFF), (0x1BCA0, 0x1BCA3),
                    (0xE0100, 0xE01EF))


def dropped_by_idna(ch: str) -> bool:
    """A character UTS #46 drops from a domain: 'tciexpress.in', a zero width space, 'fo' is tciexpress.info."""
    return any(lo <= ord(ch) <= hi for lo, hi in _DROPPED_BY_IDNA)


def ignorable(ch: str) -> bool:
    """A character that shows nothing (Unicode's Default_Ignorable_Code_Point): a zero width space, a soft hyphen."""
    return any(lo <= ord(ch) <= hi for lo, hi in _IGNORABLE)


def shows_nothing(ch: str) -> bool:
    """A character that doesn't show as itself: an ignorable one, a format, control, private-use or unassigned one, or
    a space or other separator."""
    return ignorable(ch) or unicodedata.category(ch)[0] in "CZ"


def _in_domain(ch: str) -> bool:
    """A character a domain can hold: a letter, digit or mark of any alphabet, a hyphen or a dot."""
    return ch in ".-" or unicodedata.category(ch)[0] in "LNM"


def _domain_at(text: str) -> str | None:
    """The domain at the start of `text`: letters, digits and marks of any alphabet, hyphens and dots, ending in a
    label of 2 or more letters (any alphabet) or a punycode label (xn--…); None when there is none."""
    end = 0
    while end < len(text) and _in_domain(text[end]):
        end += 1
    domain = text[:end].rstrip(".").lower()
    labels = domain.split(".")
    ok = len(labels) > 1 and all(labels) and (labels[-1].startswith("xn--") or (
        len(labels[-1]) >= 2 and all(unicodedata.category(c)[0] in "LM" for c in labels[-1])))
    return domain if ok else None


def sender_domains(value: str | None) -> list[tuple[str, str]]:
    """The domain of every address in a sender field, as (domain, as written), for what email_domain misses: it reads
    the first address in Latin letters only, so 'billing@vrlgrоup.in' (a Cyrillic о) gives no domain, and a second
    address, or a real one quoted in the display name, hides the one that imitates. Here every address is read in any
    alphabet, and a punycode domain ('xn--vrlgrup-ejg.in', the coded form a mail header carries) also as the letters
    it stands for ('vrlgrоup.in'). A field with no @ is read as a bare domain."""
    if not value:
        return []
    text = value.translate(_IDN_DOTS)
    found = [d for d in ([_domain_at(p) for p in text.split("@")[1:]] if "@" in text else [_domain_at(text.strip())]) if d]
    return list(dict.fromkeys([(d, d) for d in found] + [(from_punycode(d), d) for d in found]))


def unreadable_domains(value: str | None) -> list[tuple[str, list[str], str]]:
    """Every address in a sender field with a character inside its domain that no domain can hold, as (the domain as
    written, those characters, the domain as UTS #46 reads it, or "" when it refuses one of them): ('tc।еxpress.in',
    ['।'], '') for 'billing@tc।еxpress.in', a Devanagari danda. email_domain and sender_domains stop reading at such a
    character, so that domain gave none and nothing was compared with the vendor's; after the vendor's own domain the
    rest was dropped, and the domain read as the vendor's: 'tciexpress.in', a zero width space, 'fo' is delivered as
    tciexpress.info, as UTS #46 drops the space. Inside a domain that isn't whole without it, any such character
    counts. After a whole domain, only one UTS #46 drops or reads as a dot ('․', one dot leader) counts: anything else
    there ('…in!', '…in?subject=…', '…in|accounts@…', '&gt;', a thin space, a bidi mark) makes an address no mail can
    come from, and is read as before."""
    if not value:
        return []
    text = value.translate(_IDN_DOTS)
    found: list[tuple[str, list[str], str]] = []
    for part in text.split("@")[1:] if "@" in text else [text.strip()]:
        end = 0
        while end < len(part) and not part[end].isspace() and part[end] not in _ADDRESS_ENDS:
            end += 1
        run = part[:end]
        holds = [_in_domain(ch) and not ignorable(ch) for ch in run]
        if all(holds):
            continue
        whole = _domain_at(run[:holds.index(False)]) is not None
        inside = [i for i, ch in enumerate(run) if not holds[i] and any(holds[i + 1:]) and (
            dropped_by_idna(ch) or reads_as_dot(ch) or (not whole and (any(holds[:i]) or shows_nothing(ch))))]
        if not inside or not _domain_at("".join(ch if holds[i] else "." if reads_as_dot(ch) else ""
                                                for i, ch in enumerate(run))):
            continue
        last = max(i for i, ok in enumerate(holds) if ok and run[i] != ".")
        domain = run[:last + 1]
        found.append((domain, list(dict.fromkeys(run[i] for i in inside)), idna_reading(domain)))
    return found


def idna_reading(domain: str) -> str:
    """The domain as UTS #46 reads it, when it refuses none of its characters: each it drops taken out, each it reads
    as a dot made one ('vrlgro\u00adup.in', a soft hyphen from a PDF, is 'vrlgroup.in'); "" when it refuses one ('।')."""
    out = []
    for ch in domain:
        if _in_domain(ch) and not ignorable(ch):
            out.append(ch)
        elif reads_as_dot(ch):
            out.append(".")
        elif not dropped_by_idna(ch):
            return ""
    return _domain_at("".join(out)) or ""


def reads_as_dot(ch: str) -> bool:
    """A character NFKC reads as a dot: '․' (one dot leader), '﹒' (small full stop)."""
    return ch != "." and unicodedata.normalize("NFKC", ch) == "."


def from_punycode(domain: str, lenient: bool = True) -> str:
    """'xn--vrlgrup-ejg.in' -> 'vrlgrоup.in': each punycode label as the letters it stands for. A label that isn't
    valid punycode stays as written. With lenient=False, only what Python's IDNA codec decodes, as before: a domain on
    file is read that way, so a sender that reads as the vendor's is the same one as before."""
    def label(part: str) -> str:
        if not part.startswith("xn--"):
            return part
        try:
            return part.encode("ascii").decode("idna").lower()
        except UnicodeError:
            if not lenient:
                return part
        # Python's codec is IDNA2003's, which refuses a label with a letter its mapping would change, such as Greek ϲ
        # (to σ) or Latin ſ (to s): 'xn--tixpress-gbg22d' is still what a mail header carries for 'tϲiεxpress'. Read as
        # plain punycode, a label counts only when it gives letters, digits or marks that show (one outside ASCII), and
        # codes back to itself.
        try:
            code = part[4:].encode("ascii")
            letters = code.decode("punycode")
            if letters and not letters.isascii() and all(_in_domain(c) and c != "." and not ignorable(c) for c in letters) \
                    and letters.encode("punycode").lower() == code.lower():
                return letters.lower()
        except (UnicodeError, ValueError):
            pass
        return part
    return ".".join(label(p) for p in domain.split("."))


def imitated_word(brand: str, descriptor_words: str, passage: str, written: str = "") -> tuple[str, str] | None:
    """A descriptor word that looks like the brand's first word and isn't it (SW1GGY for Swiggy), with that word; None when
    there is none, or when the source itself uses the descriptor's spelling. A word cut short, as banks do (MICROSOF),
    and a plural are not imitations. The descriptor's words are also read as written (`written`, the line's description
    before it was put in capitals, else descriptor_words): capitals turn a long ſ (looks like f) into S and split a
    dotless ı with a dot above (looks like i) off its word, so 'ſLIPKΑRT' and 'SWı̇GGY' passed."""
    ours, theirs, said = canonical(descriptor_words).split(), canonical(brand).split(), set(canonical(passage).split())
    if not theirs or theirs[0] in ours:
        return None
    b = theirs[0]
    for w in ours:
        if w in theirs or w in said or w.startswith(b) or b.startswith(w) or len(b) < 3:
            continue
        if looks_alike(w, b) or (len(b) >= 5 and _dl_edit(w.lower(), b.lower())[0] == 1):
            return w, b
    for w in _written_words(written or descriptor_words):
        up = w.upper()
        if up in theirs or up in said or up.startswith(b) or b.startswith(up) or len(b) < 3:
            continue
        if looks_alike(w, b):
            return w, b
    return None


def _written_words(text: str) -> list[str]:
    """The words as written, in NFC: letters, digits and marks of any alphabet ('ſLIPKΑRT', 'SWı̇GGY'), without the
    characters that show nothing (a variation selector or a combining grapheme joiner inside 'SWı̇GGY' hides nothing)."""
    kept = "".join("" if ignorable(ch) else ch if ch.isalnum() or unicodedata.category(ch).startswith("M") else " "
                   for ch in unicodedata.normalize("NFC", text))
    return kept.split()


def core_name(name: str) -> str:
    """The name without legal forms: 'Tarangini Freight Private Limited' -> 'TARANGINI FREIGHT'."""
    return " ".join(t for t in canonical(name).split() if t not in _LEGAL_FORMS)


def _written_core(name: str) -> str:
    """The name's words as written, run together, without legal forms: 'TCl Express Pvt. Ltd.' -> 'TClExpress'."""
    kept = "".join(ch if ch.isalnum() or unicodedata.category(ch).startswith("M") else " "
                   for ch in unicodedata.normalize("NFC", name))
    return "".join(w for w in kept.split() if w.upper() not in _LEGAL_FORMS | {"PVT", "LTD"})


def _alike_name(changed: str) -> str:
    """"look-alike characters in the name: 'o' changed to '0'"."""
    return "look-alike characters in the name" + (f": {changed}" if changed else "")


def compare_names(known: str, candidate: str) -> str | None:
    """Return why a vendor name imitates a known vendor, or None if same or unrelated."""
    ck, cc = canonical(known), canonical(candidate)
    if not ck or not cc or ck == cc:
        return None
    k_core = [t for t in ck.split() if t not in _LEGAL_FORMS]
    c_core = [t for t in cc.split() if t not in _LEGAL_FORMS]
    if k_core and k_core == c_core:
        k_form = [t for t in ck.split() if t in _LEGAL_FORMS]
        c_form = [t for t in cc.split() if t in _LEGAL_FORMS]
        if k_form and c_form and k_form != c_form:
            return "same name, different legal form (a different legal entity)"
        return None  # same name; one side just omits the legal form
    k_join, c_join = "".join(k_core).lower(), "".join(c_core).lower()
    if len(k_join) < 4:
        return None
    # As written first: canonical() puts names in capitals, so a Greek ν (looks like v) and Ν (like N) read the same.
    k_written, c_written = _written_core(known), _written_core(candidate)
    if k_written != c_written and looks_alike(c_written, k_written):
        return _alike_name(changed_characters(k_written, c_written))
    if looks_alike(c_join, k_join):
        return _alike_name(changed_characters(k_join, c_join))
    dist, kind = _dl_edit(k_join, c_join)
    limit = 1 if len(k_join) < 8 else 2
    if 1 <= dist <= limit:
        return kind or f"{dist} letters different"
    return None


def email_domain(value: str | None) -> str | None:
    if not value:
        return None
    m = re.search(r"@([A-Za-z0-9.\-]+\.[A-Za-z]{2,})", value)
    if m:
        return m.group(1).lower()
    return value.lower().strip() if "." in value and " " not in value else None
