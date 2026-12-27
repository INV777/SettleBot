"""Find legal-entity names in text, and decide whether a name is backed by the descriptor.

Conservative on purpose: a candidate is kept only when the text ties it to the bank
descriptor, either as a defined term (Amazon Web Services EMEA SARL ("AWS EMEA")) or by
containing every word of the merchant (Swiggy Limited for SWIGGY). A person's name, the
payment processor, or a lookalike never qualifies, so the hard cases end in cannot verify.
"""
from __future__ import annotations

import re
import unicodedata

SUFFIX = (r"(?:Private\s+Limited|Pvt\.?\s+Ltd\.?|Limited|Ltd\.?|LLP|S\.?A\.?R\.?L\.?|LLC|Inc\.?|GmbH|"
          r"B\.V\.|S\.A\.|PLC|Plc|Corporation|Corp\.?|Pte\.?\s+Ltd\.?|Pty\.?\s+Ltd\.?|Sdn\.?\s+Bhd\.?|"
          r"S\.p\.A\.|AG|SE|N\.V\.)")
_WORD = r"[A-Z0-9][\w&.\-']*"
_LEADING_JUNK = {"the", "name", "of", "listed", "entity", "legal", "company", "registered", "for", "read",
                 "by", "and", "from", "to", "is", "a", "an", "our", "with", "about"}
_TOKEN = re.compile(r"[A-Za-z0-9]+")


def tokens(text: str) -> list[str]:
    return [t.upper() for t in _TOKEN.findall(text)]


def words(text: str) -> list[str]:
    """Like tokens, but a letter outside A-Z is part of its word. Used to tie a name to the descriptor, where tokens
    would read "Café" as "CAF" and match the wrong word. canonical and the lookalike check stay on tokens, except for a
    name in another script, of which tokens would keep nothing."""
    kept = "".join(ch if ch.isalnum() or unicodedata.category(ch).startswith("M") else " "
                   for ch in unicodedata.normalize("NFC", text))
    return kept.upper().split()


def _other_script(name: str) -> bool:
    """Has a letter from outside the Latin alphabet, as "शर्मा ट्रेडर्स" does. Accented Latin letters don't count."""
    return any(ch >= "\u0370" and ch.isalpha() and not unicodedata.name(ch, "").startswith("LATIN") for ch in name)


def _trim(name: str) -> str:
    words = name.split()
    while len(words) > 2 and words[0].casefold() in _LEADING_JUNK:
        words.pop(0)
    return " ".join(words).strip(" ,;:-")


def defined_term_names(text: str, merchant: str) -> list[str]:
    """Names introduced as the merchant's defined term: NAME ("MERCHANT") or NAME (MERCHANT)."""
    m = re.escape(merchant)
    pat = re.compile(rf"((?:{_WORD}\s+){{0,7}}?{SUFFIX})\s*\(\s*[\"“”'‘’]?\s*{m}\s*[\"“”'‘’]?\s*\)", re.IGNORECASE)
    return [_trim(x.group(1)) for x in pat.finditer(text)]


def token_names(text: str, merchant: str) -> list[str]:
    """Names that start with the merchant's first word and contain all of its words."""
    mt = words(merchant)
    if not mt:
        return []
    first = re.escape(mt[0])
    pat = re.compile(rf"\b({first}(?:\s+{_WORD}){{0,6}}?\s+{SUFFIX})(?![\w])", re.IGNORECASE)
    out = []
    for x in pat.finditer(text):
        name = _trim(x.group(1))
        nt = set(words(name))
        if all(t in nt for t in mt):
            out.append(name)
    return out


def corroborates(merchant: str, legal_name: str, passage: str) -> bool:
    """True when the passage ties legal_name to the descriptor's merchant."""
    if not merchant or not legal_name or not passage:
        return False
    norm = lambda s: re.sub(r"\s+", " ", s).casefold()  # noqa: E731
    if norm(legal_name) not in norm(passage):
        return False
    if any(norm(n) == norm(legal_name) for n in defined_term_names(passage, merchant)):
        return True
    nt = set(words(legal_name))
    return all(t in nt for t in words(merchant))


_LEGAL_FORM = re.compile(rf"(?:^|\s)(?:{SUFFIX}|Berhad|Bhd\.?|Company|Co\.?|Trust|Society)$", re.IGNORECASE)
# Words that show a "name" is a sentence, at any place but the first (Not Just Dairy). "is" and its like count only in small
# letters or in a name all in capitals, since names use them too (Life Is Good Corporation).
_SENTENCE = {"owned", "owns", "acquired", "acquires", "competes", "rival", "rivals", "sued", "sues", "isn't", "wasn't"}
_TO_BE = {"is", "was", "were"}


def has_legal_form(name: str) -> bool:
    return bool(_LEGAL_FORM.search(name.strip()))


def reads_as_sentence(name: str) -> bool:
    """Whether a "name" is part of a sentence. The patterns above ignore case, because sources print names in any case,
    so "Swiggy is owned by Bundl Technologies Private Limited" fits them whole. Only clear verbs count: small letters
    alone prove nothing (Canva pty ltd, Made with Love Foods), so "Swiggy and Zomato Limited" is not caught."""
    for w in [w.strip(".,;:()\"").replace("’", "'") for w in name.split()][1:]:
        if w.casefold() in _SENTENCE or (w.casefold() in _TO_BE and (w.islower() or name.isupper())):
            return True
    return False


_PLACE_BOUNDARY = re.compile(r"(?<=[.!?;])\s+|\n+")
_DENIALS = {"NOT", "NO", "NOR", "NEVER", "ISN", "UNLIKE", "UNRELATED", "WITHOUT", "EXCEPT", "FORMERLY"}


def states_place(passage: str, legal_name: str, place: str) -> bool:
    """True when one sentence of the passage names the company and, outside its name, the place. A sentence that denies
    something ("not to be confused with ... of Nashik") doesn't count, whatever it denies: the line is then held."""
    text = re.sub(r"[^\S\n]+", " ", passage)
    name = re.compile(re.escape(" ".join(legal_name.split())), re.IGNORECASE)
    for sentence in _PLACE_BOUNDARY.split(name.sub("\0", text)):
        words = set(tokens(sentence))
        if "\0" in sentence and place.upper() in words and not words & _DENIALS:
            return True
    return False


def canonical(name: str) -> str:
    """Comparison key so 'Swiggy Ltd.' and 'SWIGGY LIMITED' count as one payee."""
    s = name.upper()
    s = re.sub(r"\bPVT\.?\s+LTD\.?", "PRIVATE LIMITED", s)
    s = re.sub(r"\bLTD\.?(?=\s|$)", "LIMITED", s)
    s = re.sub(r"\bS\.?A\.?R\.?L\.?(?=\s|$)", "SARL", s)
    # tokens keep A-Z only, which would make every vendor named in Hindi or Tamil the same payee: an empty name.
    return " ".join(words(s) if _other_script(s) else tokens(s))
