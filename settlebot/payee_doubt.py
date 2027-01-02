"""Reasons not to post to a name the sources agree on: a sentence, an echo of the descriptor, or a lookalike."""
from __future__ import annotations

from .entities import corroborates, has_legal_form, reads_as_sentence, tokens
from .lookalike import imitated_word


def payee_doubt(hits: list[dict], merchant: str, written: str = "") -> str | None:
    """Why the one name the sources agree on is still not good enough to post to, or None. Asked after every name has
    been counted (ambiguous), so a doubtful name still counts as a second payee and only ever holds a line. `written` is
    the descriptor as written, before the merchant was put in capitals (lookalike.imitated_word)."""
    names = [h["legal_name"] for h in hits]
    if all(reads_as_sentence(n) for n in names):
        return f"'{names[0]}' reads as part of a sentence, not a company's name, so it is not taken as the payee."
    if not any(has_legal_form(n) for n in names) and set(tokens(names[0])) <= set(tokens(merchant)):
        return f"'{names[0]}' only repeats the descriptor and has no legal form (Limited, LLP), so a person confirms it."
    for h in hits:
        brand = ((h.get("extra") or {}).get("identify") or {}).get("name")
        fake = None if not brand or corroborates(merchant, h["legal_name"], h["passage"]) else imitated_word(
            brand, merchant, h["passage"], written)
        if fake is None:
            return None
    return (f"The descriptor says {fake[0]}, which looks like {fake[1]} but is not the same name, so {names[0]} is not "
            "taken as the payee.")
