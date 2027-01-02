"""Vendor master checks for invoices: the payee must be a known vendor, the live legal name
must match the master record, the bank details must not have changed, and the tax IDs (GSTIN and
PAN) must be well formed and belong to the vendor on file. The vendor is found by its vendor ID, or,
when an invoice has none, by its GSTIN."""
from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .entities import canonical
from .lookalike import (
    compare_domains,
    compare_names,
    core_name,
    email_domain,
    from_punycode,
    sender_domains,
    shows_nothing,
    unreadable_domains,
)
from .models import Decision, LineItem, Status
from .pii_guard import mask_account
from .registry_ids import compact, gstin_problem, mask_pan, pan_of_gstin, pan_problem, state_of_gstin


def load_vendor_master(cfg: dict[str, Any]) -> dict[str, dict[str, Any]]:
    path = cfg.get("vendor_master")
    if not path or not Path(path).exists():
        return {}
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    rows = data.get("vendors", data) if isinstance(data, dict) else data
    return {str(v["vendor_id"]): v for v in rows}


def vendors_by_name(master: dict[str, dict[str, Any]]) -> dict[str, str]:
    """Vendor IDs by core name, for invoice lists that give no ID. A name that two vendors share is left out: such an
    invoice waits for a person instead of going to one of them."""
    ids: dict[str, set[str]] = {}
    for vid, v in master.items():
        ids.setdefault(core_name(v["legal_name"]), set()).add(vid)
    return {name: vid for name, (vid, *others) in ids.items() if name and not others}


def _acct(a: dict[str, Any] | None) -> tuple[str, str]:
    a = a if isinstance(a, dict) else {}
    return re.sub(r"\D", "", str(a.get("account_number", ""))), str(a.get("ifsc") or "").upper().strip()


def _no_bank_details(a: Any) -> bool:
    """True when the bill gives none. Details that are given but can't be read are not "none": those stay a fraud hold."""
    return not (any(str(a.get(f) or "").strip() for f in ("account_number", "ifsc")) if isinstance(a, dict) else a)


def _hold_fraud(decision: Decision, explanation: str, **extra) -> Decision:
    decision.status = Status.HELD_FRAUD
    decision.missing = []
    decision.extra.update(extra)
    decision.explanation = explanation
    return decision


def unreadable_sender(found: tuple[str, list[str], str], vendor_id: str, domains: list[str]) -> str:
    """What's missing for an invoice whose sender's domain holds a character no domain can hold, as the runner shows it:
    the domain as written, each character that doesn't show (a zero width space, a control or direction character)
    written as its code point, so the reason never carries one, and what the characters are."""
    domain, chars, _ = found
    shown = "".join(f"<U+{ord(c):04X}>" if shows_nothing(c) else c for c in domain)
    said = [_character(c) for c in chars[:3]] + ([f"{len(chars) - 3} more"] if len(chars) > 3 else [])
    held = said[0] if len(said) == 1 else ", ".join(said[:-1]) + " and " + said[-1]
    kept = " and ".join(f"'{d}'" for d in domains)
    return (f"The sender's domain '{shown}' holds {held}, which no domain can hold, so it was not compared with "
            f"{vendor_id}'s domain{'s' if len(domains) > 1 else ''} on file {kept}. Check who sent this invoice through a "
            "contact on file before paying.")


def _coded(domain: str) -> str:
    """The domain with each label outside ASCII in punycode, as a domain on file may be written: 'क्\u200cष.भारत' ->
    'xn--11b2ezcs70k.xn--h2brj9c'. A label punycode can't code stays as written."""
    def label(part: str) -> str:
        try:
            return part if part.isascii() else "xn--" + unicodedata.normalize("NFC", part).encode("punycode").decode("ascii")
        except UnicodeError:
            return part
    return ".".join(label(p) for p in domain.split("."))


def _character(ch: str) -> str:
    """"'।' (U+0964, Devanagari danda)", or for one that doesn't show, "U+200B (zero width space)"."""
    name = unicodedata.name(ch, "").lower() or {"Cc": "a control character", "Co": "a private-use character",
                                                "Cn": "an unassigned character"}.get(unicodedata.category(ch), "no name")
    return f"U+{ord(ch):04X} ({name})" if shows_nothing(ch) else f"'{ch}' (U+{ord(ch):04X}, {name.capitalize()})"


def lookalike_vendor(name: str | None, master: dict[str, dict[str, Any]], exclude: str | None = None):
    """First master vendor that `name` imitates, as (vendor, reason)."""
    if not name:
        return None
    for v in master.values():
        if v["vendor_id"] == exclude:
            continue
        why = compare_names(v["legal_name"], name)
        if why:
            return v, why
    return None


def pan_on_file(vendor: dict[str, Any]) -> str | None:
    """The vendor's PAN from its record (its GSTIN or its `pan` field), or None when the record gives none,
    or gives a malformed or contradictory one."""
    g, p = compact(vendor.get("gstin")), compact(vendor.get("pan"))
    pans = set()
    if g and not gstin_problem(g):
        pans.add(pan_of_gstin(g))
    if p and not pan_problem(p):
        pans.add(p)
    return pans.pop() if len(pans) == 1 else None


def vendors_for_gstin(gstin: str, master: dict[str, dict[str, Any]]) -> tuple[list[dict[str, Any]], str]:
    """Vendor records for a valid GSTIN: those with exactly this GSTIN, otherwise those with its PAN (the same
    legal entity registered in another state). Returns (records, "GSTIN" or "PAN")."""
    g = compact(gstin)
    exact = [v for v in master.values() if compact(v.get("gstin")) == g]
    if exact:
        return exact, "GSTIN"
    pan = pan_of_gstin(g)
    return [v for v in master.values() if pan_on_file(v) == pan], "PAN"


def _names(vendors: list[dict[str, Any]]) -> str:
    return ", ".join(f"{v['vendor_id']} '{v['legal_name']}'" for v in vendors)


def _has_vendor_id(item: LineItem) -> bool:
    return bool(str(item.vendor_id or "").strip())


def invoice_gstins(item: LineItem, master: dict[str, dict[str, Any]]) -> tuple[str | None, str | None]:
    """An invoice's GSTINs for telling the same invoice entered twice: (the one on the invoice, the one on file for its
    vendor ID), each only when well formed. A supplier uses an invoice number once per GSTIN in a financial year (CGST
    Rules, rule 46(b)), so the same GSTIN and number is the same invoice, whichever vendor record it was entered under."""
    if item.kind != "invoice":
        return None, None
    on_file = (master.get(str(item.vendor_id)) or {}).get("gstin") if _has_vendor_id(item) else None
    own, kept = compact(item.raw.get("gstin")), compact(on_file)
    return (own if own and not gstin_problem(own) else None), (kept if kept and not gstin_problem(kept) else None)


def shared_gstin(a: tuple[str | None, str | None], b: tuple[str | None, str | None]) -> str | None:
    """The GSTIN two invoices (invoice_gstins of each) were both issued under, or None. When both carry their own, those
    decide: two registrations of one company number their invoices apart. When either carries none, its vendor's GSTIN
    on file stands in, and any GSTIN of one that is the other's counts, so a doubt holds rather than pays."""
    if a[0] and b[0]:
        return a[0] if a[0] == b[0] else None
    common = {g for g in a if g} & {g for g in b if g}
    return min(common) if common else None


def find_vendor(item: LineItem, master: dict[str, dict[str, Any]]) -> tuple[dict[str, Any] | None, str | None]:
    """The invoice's vendor record and how it was found. By vendor ID; for an invoice with no vendor ID, by a
    valid GSTIN that fits exactly one vendor record. Returns (vendor or None, a sentence saying how or why not)."""
    if _has_vendor_id(item):
        return master.get(str(item.vendor_id)), None
    g = compact(item.raw.get("gstin"))
    if not g or gstin_problem(g):
        return None, None
    hits, by = vendors_for_gstin(g, master)
    if len(hits) == 1:
        v = hits[0]
        how = "is the GSTIN on file for" if by == "GSTIN" else "carries the PAN on file for"
        return v, f"The invoice has no vendor ID; its GSTIN {g} {how} vendor {v['vendor_id']}."
    if hits:
        return None, (f"The invoice has no vendor ID, and its GSTIN {g} fits more than one vendor record "
                      f"({_names(hits)}). A person picks the right one.")
    return None, None


@dataclass
class TaxIdFindings:
    """What the GSTIN on an invoice and the IDs on its vendor record say, checked offline."""
    problems: list[str] = field(default_factory=list)  # malformed or contradictory IDs: a person fixes them
    other_entity: str | None = None                     # the invoice's GSTIN belongs to another legal entity
    notes: list[str] = field(default_factory=list)      # worth saying on a line that passes
    known_as: str | None = None                         # unknown vendor ID, but the GSTIN fits a vendor on file
    extra: dict[str, Any] = field(default_factory=dict)


def check_tax_ids(item: LineItem, vendor: dict[str, Any] | None,
                  master: dict[str, dict[str, Any]] | None = None) -> TaxIdFindings:
    """Check the invoice's GSTIN and the vendor master's GSTIN and PAN, and compare the PAN inside the
    invoice's GSTIN with the vendor's PAN on file. IDs that are missing are not checked. With the whole
    vendor master, also say which other vendor record the invoice's GSTIN fits."""
    f = TaxIdFindings()
    inv = compact(item.raw.get("gstin"))
    inv_ok = False
    if inv:
        f.extra["invoice_gstin"] = inv
        why = gstin_problem(inv)
        if why:
            f.problems.append(f"The GSTIN on the invoice, {inv}, {why}. Ask the vendor for a corrected invoice.")
        else:
            inv_ok = True
    others: list[dict[str, Any]] = []
    by = ""
    if inv_ok and master:
        others, by = vendors_for_gstin(inv, master)
        others = [v for v in others if vendor is None or v["vendor_id"] != vendor["vendor_id"]]
    if vendor is None:
        if others and _has_vendor_id(item):
            f.known_as = (f"The invoice's GSTIN {inv} fits vendor {_names(others)} in the vendor master (same {by}); "
                          "check whether this is the same vendor under a new ID before paying.")
        return f

    vid = vendor["vendor_id"]
    m_gstin, m_pan = compact(vendor.get("gstin")), compact(vendor.get("pan"))
    pans: dict[str, str] = {}  # where the vendor's PAN on file comes from -> that PAN
    if m_gstin:
        why = gstin_problem(m_gstin)
        if why:
            f.problems.append(f"Vendor {vid}'s GSTIN in the vendor master, {m_gstin}, {why}. "
                              "Correct the vendor master.")
        else:
            pans["gstin"] = pan_of_gstin(m_gstin)
    if m_pan:
        why = pan_problem(m_pan)
        if why:
            f.problems.append(f"Vendor {vid}'s PAN in the vendor master ({mask_pan(m_pan)}) {why}. "
                              "Correct the vendor master.")
        else:
            pans["pan"] = m_pan
    if len(set(pans.values())) > 1:
        f.problems.append(f"The vendor master contradicts itself for {vid}: its GSTIN {m_gstin} carries PAN "
                          f"{mask_pan(pans['gstin'])}, but the PAN on file is {mask_pan(pans['pan'])}. "
                          "Correct the vendor master.")
        return f
    if not inv_ok:
        return f
    if not pans:
        # The vendor has no usable tax ID on file, but the invoice's GSTIN may be on file for another vendor.
        other_names = [v for v in others if canonical(v["legal_name"]) != canonical(vendor["legal_name"])]
        if other_names:
            f.extra["gstin_fits_vendor"] = [v["vendor_id"] for v in other_names]
            f.other_entity = (f"The GSTIN on the invoice, {inv}, is on file for vendor {_names(other_names)}, a "
                              f"different company from vendor {vid} '{vendor['legal_name']}', which has no GSTIN or "
                              "PAN on file. Payment blocked; check whether the vendor ID on the invoice was keyed "
                              "wrongly, and confirm with the vendor through a contact on file.")
        elif others:
            f.problems.append(f"The invoice's GSTIN {inv} is on file for vendor {_names(others)}, another record "
                              f"with the same name as {vid}. Check which vendor record is right before paying.")
        elif not (m_gstin or m_pan):
            f.notes.append(f"Vendor {vid} has no GSTIN or PAN on file, so the invoice's GSTIN {inv} was checked "
                           "for format only.")
        return f

    want, got = next(iter(pans.values())), pan_of_gstin(inv)
    if got != want:
        f.extra.update(invoice_pan=mask_pan(got), pan_on_file=mask_pan(want))
        f.other_entity = (f"The GSTIN on the invoice, {inv}, carries PAN {mask_pan(got)}: a different legal entity "
                          f"from vendor {vid} '{vendor['legal_name']}', whose PAN on file is {mask_pan(want)}. "
                          "Payment blocked; confirm with the vendor through a contact on file.")
        if others:
            f.other_entity += (f" The GSTIN fits vendor {_names(others)} in the vendor master: check whether the "
                               "vendor ID on the invoice was keyed wrongly.")
            f.extra["gstin_fits_vendor"] = [v["vendor_id"] for v in others]
    elif m_gstin and inv != m_gstin:
        f.notes.append(f"The invoice's GSTIN {inv} ({state_of_gstin(inv)}) is another registration of the same PAN "
                       f"as the vendor master's {m_gstin} ({state_of_gstin(m_gstin)}).")
    else:
        f.notes.append(f"The invoice's GSTIN {inv} matches the vendor's {'GSTIN' if m_gstin else 'PAN'} on file.")
    return f


def check_invoice(item: LineItem, decision: Decision, master: dict[str, dict[str, Any]]) -> Decision:
    """Return the decision to keep for an invoice line (bank lines pass through unchanged)."""
    if item.kind != "invoice" or decision.status == Status.HELD_DUPLICATE:
        return decision
    by_id = master.get(str(item.vendor_id or ""))
    invoice_name = item.raw.get("vendor_name") or item.description

    # Lookalike of a known vendor under an ID the master doesn't have: classic impersonation.
    if by_id is None:
        hit = lookalike_vendor(invoice_name, master) or lookalike_vendor(decision.payee, master)
        if hit:
            v, why = hit
            return _hold_fraud(decision, (
                f"The invoice names '{invoice_name}' under vendor ID '{item.vendor_id}', which is not in the vendor "
                f"master, and the name imitates vendor {v['vendor_id']} '{v['legal_name']}' ({why}). Payment "
                "blocked; confirm with the real vendor through a contact on file."),
                lookalike_of=v["vendor_id"], lookalike_reason=why,
                # Preserve the pair shown in the explanation even if the master changes later.
                invoice_name=invoice_name, name_on_file=v["legal_name"])

    # No vendor ID on the invoice: its GSTIN can still name the vendor record.
    vendor, found = find_vendor(item, master)
    if vendor is not None and found:
        decision.extra["vendor_found_by"] = "gstin"

    # Sender domain that imitates the vendor's domain on file. email_domain's form comes first and is checked exactly as
    # it always was, against the domains as on file. The others (every address in the field, read in any alphabet, a
    # punycode domain as the letters it stands for, compared with the domains on file read the same way) can only add
    # a hold. A form on file is the vendor's own and is not compared.
    value = item.raw.get("sender_email") or item.raw.get("vendor_email") or item.raw.get("sender_domain")
    first = email_domain(value)
    senders = ([(first, first)] if first else []) + sender_domains(value)
    if vendor is not None and senders:
        raw = [d.lower() for d in vendor.get("domains", [])]
        # Read as before (lenient=False): a sender is the vendor's own only when it was before.
        known = list(dict.fromkeys([(k, k) for k in raw] + [(from_punycode(k, lenient=False), k) for k in raw]))
        for n, (sender, written) in enumerate(senders if raw else []):
            pool = [(k, k) for k in raw] if n == 0 and first else known  # email_domain's form: domains as on file
            if any(sender == k or sender.endswith("." + k) for k, _ in pool) or (written != sender and any(
                    written == k or written.endswith("." + k) for k in raw)):   # the coded form on file: the vendor's
                continue
            for k, k_written in pool:
                why = compare_domains(k, sender)
                if why:
                    shown = f"'{sender}'," if written == sender else f"'{written}', the coded form of '{sender}',"
                    kept = f"'{k}'" if k_written == k else f"'{k_written}' ('{k}')"
                    return _hold_fraud(decision, (
                        f"The invoice was sent from {shown} which imitates {vendor['vendor_id']}'s domain on file "
                        f"{kept} ({why}). Payment blocked; confirm with the vendor through a contact on file."),
                        lookalike_domain=sender, domain_on_file=k, lookalike_reason=why)
            if n == 0:
                decision.extra["sender_domain_not_on_file"] = sender
    # A character no domain can hold, inside the sender's domain ('tc।еxpress.in'): nothing above could read that domain
    # whole, so it was never compared with the vendor's. The runner holds such an invoice for a person, last, so this
    # never replaces a stronger hold (settlebot/runner.py, step_bank_check).
    # Not when it is the vendor's own: on file as written (or in punycode), or read as UTS #46 reads it, the domain on
    # file or a subdomain of it ('vrlgro\u00adup.in', a soft hyphen from a PDF, is vrlgroup.in). Junk followed by
    # '.vrlgroup.in' is not: UTS #46 refuses the junk, and nothing can be read.
    on_file = [str(d).strip() for d in (vendor.get("domains") or []) if str(d or "").strip()] if vendor is not None else []
    own = {d.lower() for d in on_file} | {from_punycode(d.lower()) for d in on_file}

    def owns(read: str) -> bool:
        return bool(read) and any(x == d or x.endswith("." + d) for x in (read, _coded(read)) for d in own)
    odd = [o for o in unreadable_domains(value) if o[0].lower() not in own and _coded(o[0].lower()) not in own
           and not owns(o[2].lower())] if on_file else []
    if vendor is not None and odd:
        decision.extra["sender_domain_unreadable"] = unreadable_sender(odd[0], vendor["vendor_id"], on_file)

    # Tax IDs. A GSTIN that carries another PAN is another legal entity's invoice: never paid.
    ids = check_tax_ids(item, vendor, master)
    if ids.other_entity:
        return _hold_fraud(decision, ids.other_entity, **ids.extra)
    decision.extra.update(ids.extra)
    hints = [h for h in (found, ids.known_as) if h]  # how the vendor was or wasn't found by tax ID

    if decision.status != Status.VERIFIED:
        decision.missing += ids.problems + hints
        return decision
    if vendor is None:
        names = {core_name(invoice_name or ""), core_name(decision.payee or "")} - {""}
        same = [v for v in master.values() if core_name(v["legal_name"]) in names]
        decision.status = Status.CANNOT_VERIFY
        decision.missing = [f"Vendor '{item.vendor_id}' is not in the vendor master." if _has_vendor_id(item)
                            else "The invoice has no vendor ID."]
        if same:
            decision.missing.append(f"The name matches vendor {same[0]['vendor_id']} '{same[0]['legal_name']}'; "
                                    "check whether this is the same vendor under a new ID before paying.")
        decision.missing += ids.problems + hints
        decision.explanation = "Unknown vendor. Held for a person."
        return decision
    if canonical(vendor["legal_name"]) != canonical(decision.payee or ""):
        why = compare_names(vendor["legal_name"], decision.payee or "")
        decision.status = Status.CANNOT_VERIFY
        decision.missing = [f"Live source names '{decision.payee}', but the vendor master says "
                            f"'{vendor['legal_name']}'" + (f" ({why})." if why else ".")] + ids.problems + hints
        decision.explanation = "The live record does not match the vendor master. Held for a person."
        return decision
    got, want = _acct(item.bank_account), _acct(vendor.get("bank_account"))
    if _no_bank_details(item.bank_account):  # nothing changed, as nothing is given: a GSTR-2B never has bank details
        decision.status = Status.CANNOT_VERIFY
        decision.missing = ["This bill has no bank account or IFSC to compare with the vendor's on file."] + ids.problems
        decision.explanation = ("The bill has no bank details, so there is nothing to check the vendor's account on file "
                                "against. Not paid; held for a person.")
        return decision
    if not got[0] or got != want:
        decision.status = Status.HELD_FRAUD
        decision.missing = []
        decision.extra["bank_change"] = {
            "invoice": {"account": mask_account(got[0]), "ifsc": got[1]},
            "vendor_master": {"account": mask_account(want[0]), "ifsc": want[1]},
        }
        decision.explanation = (f"Bank details on this invoice (account {mask_account(got[0]) or 'missing'}, "
                                f"IFSC {got[1] or 'missing'}) differ from the vendor master "
                                f"(account {mask_account(want[0])}, IFSC {want[1]}). Payment blocked; confirm "
                                "the change with the vendor through a contact on file, not the invoice.")
        return decision
    if ids.problems:
        decision.status = Status.CANNOT_VERIFY
        decision.missing = ids.problems
        decision.explanation = "A GSTIN or PAN on this invoice or in the vendor master is not valid. Held for a person."
        return decision
    decision.extra["vendor_id"] = vendor["vendor_id"]
    if found:
        decision.explanation += " " + found
    decision.explanation += f" Vendor {vendor['vendor_id']} found in the vendor master; bank details match."
    for note in ids.notes:
        decision.explanation += " " + note
    return decision
