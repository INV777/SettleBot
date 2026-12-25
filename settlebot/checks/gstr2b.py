"""The month's GSTR-2B against the purchase register: which GST credit is safe to claim, which is at risk, and whom to chase.

Credit is counted as safe only when the invoice is in GSTR-2B under the same GSTIN and number, the portal shows it as
available, the time limit hasn't passed and the bill hasn't gone unpaid too long. The amount is the lower of the two papers'.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from functools import cached_property
from itertools import islice
from typing import Any

from ..importer import _data_like
from ..registry_ids import compact, gstin_problem, state_of_gstin
from ..same_invoice import financial_year, invoice_number_runs
from . import Check, FileInput
from .files import NO, YES, Column, Problem, Row, Table, Upload, paise, read, sheets
from .rules import Rules
from .view import BAD, GOOD, NEUTRAL, WARN, Cell, Grid, Group, Letter, Line, Result, count, day, day_text, money, rupees

HEADS = ("igst", "cgst", "sgst", "cess")
_TAX = (Column("igst", "IGST", ("igst", "integrated tax", "igst amount"), "money"),
        Column("cgst", "CGST", ("cgst", "central tax", "cgst amount"), "money"),
        Column("sgst", "SGST", ("sgst", "state ut tax", "sgst utgst", "sgst amount"), "money"),
        Column("cess", "Cess", ("cess", "cess amount"), "money", False))
REGISTER = (Column("vendor", "Vendor", ("vendor", "vendor name", "supplier", "supplier name", "party name")),
            Column("gstin", "Vendor GSTIN", ("gstin", "vendor gstin", "supplier gstin", "gstin of supplier")),
            Column("number", "Invoice number", ("invoice no", "invoice number", "bill no", "bill number")),
            Column("date", "Invoice date", ("invoice date", "bill date", "date"), "date"),
            Column("taxable", "Taxable value", ("taxable value", "taxable amount", "value before gst"), "money"), *_TAX,
            Column("kind", "Document type", ("document type", "type"), required=False),
            Column("rcm", "Reverse charge", ("reverse charge", "rcm"), "yesno", False),
            Column("unpaid", "Still unpaid", ("unpaid", "still unpaid", "unpaid amount", "balance due"), "money", False))
PORTAL = (Column("gstin", "GSTIN of supplier", ("gstin of supplier",)),
          Column("vendor", "Trade/Legal name", ("trade legal name",), required=False),
          Column("number", "Invoice number", ("invoice number",)), Column("date", "Invoice date", ("invoice date",), "date"),
          Column("rcm", "Supply Attract Reverse Charge", ("supply attract reverse charge",), "yesno", False),
          Column("taxable", "Taxable Value", ("taxable value",), "money"), *_TAX,
          Column("available", "ITC Availability", ("itc availability",), "yesno", False),
          Column("reason", "Reason", ("reason",), required=False))
NOTES = (*(c for c in PORTAL if c.key not in ("number", "date")), Column("number", "Note number", ("note number",)),
         Column("date", "Note date", ("note date",), "date"), Column("kind", "Note type", ("note type",)))
_REASONS = {"P": "the supply was in the supplier's state and you are registered in another",
            "C": "the supplier reported it after the last day to take credit"}


@dataclass
class Doc:
    """An invoice or note, from either paper, with its rows added up."""
    gstin: str
    number: str
    vendor: str
    date: date | None
    credit_note: bool
    rcm: bool
    taxable: int
    tax: dict[str, int]
    rows: list[Row] = field(default_factory=list)
    available: bool | None = True     # None when GSTR-2B doesn't say
    reason: str = ""
    unpaid: int | None = None
    amended: bool = False       # it changes an invoice from an earlier month's GSTR-2B
    unreadable: str = ""

    @property
    def total(self) -> int:
        return sum(self.tax.values())

    @cached_property
    def runs(self) -> str:
        return invoice_number_runs(self.number)

    @property
    def key(self) -> tuple[str, str, bool]:
        return self.gstin, self.runs, self.credit_note


@dataclass
class Finding:
    book: Doc | None
    portal: Doc | None
    group: str
    stamp: str
    why: list[str]
    next: str = ""
    safe: int = 0
    risk: int = 0            # credit in your books that you can't take now
    ask: str = ""            # what to ask the vendor for, when it is theirs to fix

    @property
    def docs(self) -> list[Doc]:
        """The document in your books and the one in GSTR-2B: one or both."""
        return [d for d in (self.book, self.portal) if d is not None]


def run(files: dict[str, Upload], rules: Rules, as_of: date) -> Result:
    books, notes = _register(read(files["register"], "Purchase register", REGISTER))
    portal, period, more, unread = _portal(files["gstr2b"])
    m = _Matcher(rules, as_of, period)
    found = m.match(books, portal)
    has_unpaid = any(b.unpaid is not None for b in books)
    return _result(found, period, notes + more, has_unpaid, unread)


# ---- reading the two papers --------------------------------------------------------------------
def _doc(r: Row, credit_note: bool) -> Doc:
    tax = {h: abs(r[h] or 0) for h in HEADS}
    return Doc(compact(r["gstin"]), str(r["number"] or ""), str(r["vendor"] or ""), r["date"], credit_note, bool(r["rcm"]),
               abs(r["taxable"] or 0), tax, [r], unreadable=", ".join(f"{k} '{v}'" for k, v in r.bad.items()))


def _register(t: Table) -> tuple[list[Doc], list[str]]:
    out = []
    for r in t.rows:
        kind = str(r["kind"] or "").lower()
        if kind and not any(w in kind for w in ("invoice", "bill", "credit", "debit", "regular")):
            raise Problem(f"Purchase register: row {r.no} of {t.name} has the document type '{r['kind']}'. Use Invoice, Credit note "
                          "or Debit note.")
        d = _doc(r, "credit" in kind or sum(r[h] or 0 for h in HEADS) < 0)   # tax below zero brings the credit down, whatever its type
        d.unpaid = r["unpaid"] if t.has("unpaid") else None
        out.append(d)
    return out, t.notes


def _portal(up: Upload) -> tuple[list[Doc], str, list[str], bool]:
    """(documents, the return period in words, what was left out, whether that can bring the safe credit down)."""
    if up.data.lstrip(b"\xef\xbb\xbf \t\r\n")[:1] in (b"{", b"["):
        return _portal_json(up)
    names = {s.name.strip().upper(): s for s in sheets(up, "GSTR-2B")}
    if "B2B" not in names:
        if len(names) > 1:
            raise Problem(f"GSTR-2B: {up.name} has no sheet called B2B. Use the Excel or JSON file as the GST portal gives it.")
        return _add_up(read(up, "GSTR-2B", PORTAL).rows), "", ["This GSTR-2B file has one table, so credit notes and amendments were not read."], True
    docs, left = _add_up(read(up, "GSTR-2B", PORTAL, "B2B", empty_ok=True).rows), []
    unread = "B2B-CDNR" not in names
    if unread:
        left.append("This GSTR-2B has no sheet called B2B-CDNR, so credit notes were not read.")
    for name, columns, amended in (("B2BA", PORTAL, True), ("B2B-CDNR", NOTES, False)):
        if name in names and len(names[name].rows) > 4:
            try:
                rows = read(up, "GSTR-2B", columns, name, empty_ok=True).rows
            except Problem as e:
                left.append(f"Sheet {name}: {e}")
                unread = True
                continue
            docs = _amend(docs, _add_up(rows)) if amended else docs + _add_up(rows)
    for name, s in names.items():
        if name not in ("B2B", "B2BA", "B2B-CDNR", "READ ME") and not name.startswith("ITC ") and len(s.rows) > 6:
            left.append(f"Sheet '{s.name}' of the GSTR-2B has entries that this check doesn't read. Look at it yourself.")
            unread |= name == "B2B-CDNRA" and any(map(_data_like, s.rows))      # an amended credit note can be a larger one
    text = " ".join(str(c) for s in list(names.values())[:2] for r in s.rows[:8] for c in r)
    return docs, _period(text), left, unread


_MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December")


def _period(text: str) -> str:
    m = re.search(r"tax period[^A-Za-z]*([A-Za-z]{3})", text, re.I)
    return next((name for name in _MONTHS if m and name[:3].lower() == m[1].lower()), "")


def _amend(docs: list[Doc], revised: list[Doc]) -> list[Doc]:
    """The month's invoices with the amended ones in place of the first versions. One whose first version isn't in this file
    was reported, and could be claimed, in an earlier month."""
    first, new = {d.key for d in docs}, {d.key for d in revised}
    for d in revised:
        d.amended = d.key not in first
    return [d for d in docs if d.key not in new] + revised


def _is_credit(r: Row) -> bool:
    """Whether a row of GSTR-2B is a credit note. A note that is neither kind stops the check: taken for a debit note, it
    would add to the credit instead of bringing it down."""
    if "kind" not in r.values:      # an invoice
        return False
    kind = str(r["kind"] or "").strip().lower()
    if "credit" in kind or kind == "c":
        return True
    if "debit" in kind or kind == "d":
        return False
    raise Problem(f"GSTR-2B: note {r['number']} has the type '{r['kind'] or ''}', so it can't be told whether it is a credit or a debit note.")


def _add_up(rows: list[Row]) -> list[Doc]:
    """One document per GSTIN, number and kind: the portal gives a row per tax rate in some layouts."""
    out: dict[tuple[str, str, bool], Doc] = {}
    for r in rows:
        d = _doc(r, _is_credit(r))
        d.available, d.reason = r["available"], str(r["reason"] or "")
        if d.key in out:
            _merge(out[d.key], d)
        else:
            out[d.key] = d
    return list(out.values())


def _merge(a: Doc, b: Doc) -> None:
    a.taxable += b.taxable
    a.tax = {h: a.tax[h] + b.tax[h] for h in HEADS}
    a.rows += b.rows
    a.available = False if False in (a.available, b.available) else None if None in (a.available, b.available) else True
    a.rcm |= b.rcm
    a.reason = a.reason or b.reason
    a.unreadable = a.unreadable or b.unreadable
    if b.unpaid is not None:
        a.unpaid = max(a.unpaid or 0, b.unpaid)


def _portal_json(up: Upload) -> tuple[list[Doc], str, list[str], bool]:
    """The portal's JSON download: data.docdata.b2b[].inv[], b2ba[].inv[] and cdnr[].nt[]."""
    try:
        whole = json.loads(up.data)
        data = whole.get("data", whole)
        parts = data["docdata"]
        rows: dict[str, list[Row]] = {}
        for part, inner, number in (("b2b", "inv", "inum"), ("b2ba", "inv", "inum"), ("cdnr", "nt", "ntnum")):
            for sup in parts.get(part) or []:
                for x in sup.get(inner) or []:
                    sums = x if "txval" in x else {k: sum(float(i.get(k) or 0) for i in x["items"]) for k in ("txval", *HEADS)}
                    d, m, y = str(x["dt"]).split("-")
                    kind = {"kind": next((x[k] for k in ("typ", "nttyp") if x.get(k) in ("C", "D")), x.get("typ"))} if inner == "nt" else {}
                    bad = {name: str(x[k])[:60] for name, k in (("rcm", "rev"), ("available", "itcavl")) if x.get(k) and _yes(x[k]) is None}
                    rows.setdefault(part, []).append(Row(0, {
                        "gstin": sup["ctin"], "vendor": sup.get("trdnm"), "number": x[number], "date": date(int(y), int(m), int(d)),
                        "rcm": _yes(x.get("rev")), "available": _yes(x.get("itcavl")), "reason": x.get("rsn"),
                        **kind, "taxable": paise(sums["txval"]), **{h: paise(sums.get(h) or 0) for h in HEADS}}, bad))
        month = str(data.get("rtnprd") or "")[:2]
    except (ValueError, KeyError, TypeError, AttributeError, ArithmeticError, RecursionError) as e:
        raise Problem(f"GSTR-2B: {up.name} is not a GSTR-2B as the GST portal gives it ({type(e).__name__}).") from e
    docs = _amend(_add_up(rows.get("b2b", [])), _add_up(rows.get("b2ba", []))) + _add_up(rows.get("cdnr", []))
    other = sorted(k for k, v in parts.items() if v and k not in ("b2b", "b2ba", "cdnr") and isinstance(v, list))
    return (docs, _MONTHS[int(month) - 1] if month.isdigit() and 1 <= int(month) <= 12 else "",
            [f"The GSTR-2B also has {', '.join(other)}, which this check doesn't read."] if other else [], "cdnra" in other)


def _yes(value: Any) -> bool | None:
    word = str(value or "").lower()
    return True if word in YES else False if word in NO else None


# ---- matching ----------------------------------------------------------------------------------
class _Matcher:
    def __init__(self, rules: Rules, as_of: date, period: str):
        self.near_enough = paise(rules.number("rupee_tolerance"))
        self.step = max(100, self.near_enough)
        self.days = int(rules.number("pay_within_days"))
        limit = rules["last_claim"]
        self.limit = (int(limit["month"]), int(limit["day"]))
        self.as_of, self.period = as_of, period

    def last_day(self, d: date) -> date:
        year = financial_year(d)
        assert year is not None
        return date(min(year + 1, 9999), *self.limit)

    def same(self, a: int, b: int) -> bool:
        return abs(a - b) <= self.near_enough

    def match(self, books: list[Doc], portal: list[Doc]) -> list[Finding]:
        there = {d.key: d for d in portal}
        out: list[Finding] = []
        left: list[Doc] = []
        by_key: dict[tuple[str, str, bool, int | None], list[Doc]] = {}     # a supplier may use a number again each year
        for b in books:
            key = b.key if b.number else (b.gstin, f"row {b.rows[0].no}", b.credit_note)
            by_key.setdefault((*key, financial_year(b.date)), []).append(b)
        used: set[int] = set()
        for key, docs in by_key.items():
            p = there.get(key[:3])
            if p is not None and p.credit_note and financial_year(p.date) != key[3]:
                p = None    # another year's credit note: this one is still missing from your books
            one, extra = self._one(docs, p)
            if p is not None:
                used.add(id(p))
                out.append(self.judge(one, p))
            else:
                left.append(one)
            out += [Finding(x, p, "note" if x.credit_note else "risk", "Entered twice", [
                f"Row {x.rows[0].no} of your register repeats {'credit note' if x.credit_note else 'invoice'} {x.number} on row {one.rows[0].no}."],
                            f"Remove one of the two, or {'your credit comes down' if x.credit_note else 'the credit is claimed'} twice.",
                            risk=0 if x.credit_note else x.total) for x in extra]
        free: dict[Any, list[Doc]] = {}     # what is left of GSTR-2B: by supplier and tax in steps of the tolerance, and by number
        for p in portal:
            if id(p) not in used:
                free.setdefault((p.gstin, p.total // self.step), []).append(p)
                free.setdefault(p.runs, []).append(p)
        for b in left:
            p, why = self._close(b, free, used)
            if p is not None:
                used.add(id(p))
                f = self.judge(b, p)
                if f.group == "safe":
                    f.group, f.stamp, f.safe = "check", "Confirm the match", 0
                    f.why, f.next = [], "Compare the paper invoice. If it is the same one, correct your register and claim it."
                elif f.safe:        # only probably this invoice, so none of its credit is safe yet
                    f.safe, f.risk = 0, b.total
                f.why.insert(0, why)
                out.append(f)
            else:
                out.append(self._missing(b))
        return out + [self._extra(p) for p in portal if id(p) not in used]

    def _one(self, docs: list[Doc], p: Doc | None) -> tuple[Doc, list[Doc]]:
        """One invoice from the register's rows for it, and the rows that repeat it. Rows that add up to the portal's tax are
        one invoice split by rate; a row that alone has the whole tax was entered again."""
        first, rest = docs[0], docs[1:]
        if not rest:
            return first, []
        repeated = [d for d in rest if d.total == first.total and d.taxable == first.taxable]
        whole = p.total if p is not None else None
        if len(repeated) == len(rest) and (whole is None or not self.same(sum(d.total for d in docs), whole)):
            return first, rest
        for d in rest:
            _merge(first, d)
        return first, []

    def _close(self, b: Doc, free: dict[Any, list[Doc]], used: set[int]) -> tuple[Doc | None, str]:
        """An unmatched GSTR-2B entry that is probably this invoice, when exactly one is."""
        def like(p: Doc) -> bool:
            return id(p) not in used and p.credit_note == b.credit_note and self.same(p.total, b.total) and self.same(p.taxable, b.taxable)
        step = b.total // self.step
        theirs = [p for n in (-1, 0, 1) for p in free.get((b.gstin, step + n), [])]
        numbered = [p for p in free.get(b.runs, []) if p.gstin != b.gstin] if b.runs else []
        for where, test, why in (
            (theirs, lambda p: p.date and b.date and abs((p.date - b.date).days) <= 31,
             "The supplier's number for it is {p.number}. Your register has {b.number}."),
            (numbered, lambda p: p.gstin[2:12] == b.gstin[2:12],
             "It was filed under the supplier's registration in another state, {p.gstin}. Your register has {b.gstin}."),
            (numbered, lambda p: True,
             "GSTR-2B has this number and tax under another company's GSTIN, {p.gstin} ({p.vendor}). Your register has {b.gstin}.")):
            hits = list(islice((p for p in where if test(p) and like(p)), 2))
            if len(hits) == 1:
                return hits[0], why.format(p=hits[0], b=b)
        return None, ""

    def _unclear(self, b: Doc, p: Doc | None) -> Finding | None:
        """A line that can't be judged, because of what is written in it."""
        if b.unreadable or b.date is None or (p and p.unreadable):
            return Finding(b, p, "check", "Can't be read", [f"Can't read {b.unreadable or (p.unreadable if p and b.date else 'the invoice date')}."],
                           "Correct it in your register and check again." if b.unreadable or b.date is None else
                           "It is in the GSTR-2B. Look the invoice up on the GST portal.", risk=b.total)
        if b.date > self.as_of:
            return Finding(b, p, "check", "Date is ahead", [f"Your register dates it {day_text(b.date)}, which is after {day_text(self.as_of)}."],
                           "Correct the date from the paper invoice and check again.", risk=b.total)
        return None

    def judge(self, b: Doc, p: Doc) -> Finding:
        """An invoice that is in both papers. The strictest problem decides."""
        both = f"{rupees(b.total)} in your books and {rupees(p.total)} in GSTR-2B"
        if b.credit_note and not p.unreadable:      # one your register has no readable tax for counts as not booked
            short = p.total - b.total
            if short <= self.near_enough:
                return Finding(b, p, "note", "Credit note booked", ["This credit note is in both papers, and your credit is reduced by it."])
            return Finding(b, p, "risk", "Credit note too small", [f"The credit note's tax is {both}."],
                           f"Reduce your credit by {rupees(short)} more.", risk=short)
        unclear = self._unclear(b, p)
        if unclear or b.date is None:
            return unclear or self._missing(b)
        if b.rcm or p.rcm:
            why = [f"The supplier marked this as reverse charge: you pay the {rupees(p.total or b.total)} of GST yourself, then take it as credit."
                   if p.rcm else "Your register says reverse charge, but the supplier didn't mark it so."]
            return Finding(b, p, "rcm" if p.rcm else "check", "Reverse charge" if p.rcm else "Reverse charge?", why,
                           "Pay the tax in table 3.1(d) of GSTR-3B. GSTR-2B doesn't show the credit as available, so don't take it." if p.rcm and not p.available
                           else "Pay the tax in table 3.1(d) of GSTR-3B, then take the credit in table 4(A)(3)." if p.rcm else
                           "Ask the supplier which it is. If they charged the GST, correct your register.", risk=0 if p.rcm else b.total)
        last = self.last_day(p.date or b.date)
        if self.as_of > last:
            return Finding(b, p, "risk", "Too late", [f"The last day to take this credit was {day_text(last)}."],
                           "If you didn't take it by then, don't claim it. Ask your accountant.", risk=b.total)
        if p.available is None:
            return Finding(b, p, "check", "Not marked", ["GSTR-2B doesn't say whether this credit is available."],
                           "Look at ITC Availability for this invoice on the GST portal before you claim it.", risk=b.total)
        if not p.available:
            return Finding(b, p, "risk", "Not available", ["GSTR-2B shows this credit as not available" + (
                f": {_REASONS[p.reason.strip()[:1].upper()]}." if p.reason.strip()[:1].upper() in _REASONS and len(p.reason.strip()) < 3
                else f": {p.reason}." if p.reason else ".")], "Don't claim it. Book the GST as part of the cost.", risk=b.total)
        if p.date and financial_year(p.date) != financial_year(b.date):
            return Finding(b, p, "check", "Another year", [f"The number agrees, but it is dated {day_text(b.date)} in your books and {day_text(p.date)} in "
                           "GSTR-2B. A supplier may use a number again each financial year."], "Compare the paper invoice. If it is the same one, "
                           "correct the date in your register.", risk=b.total)
        differs = [] if self.same(b.total, p.total) else [f"The tax is {both}."]
        if p.amended:
            return Finding(b, p, "check", "Amended", ["The supplier amended this invoice, which was first reported in an earlier month. This month's "
                           "credit is only the change.", *differs], "If you took credit on the first version, claim only the change.", risk=b.total)
        # What both papers show, tax by tax: IGST in one is no credit for CGST in the other.
        low = b.total if all(self.same(b.tax[h], p.tax[h]) for h in HEADS) else sum(min(b.tax[h], p.tax[h]) for h in HEADS)
        ask = "" if p.total >= b.total or not differs else (
            f"invoice {b.number}: our copy shows GST of {rupees(b.total)}, your GSTR-1 shows {rupees(p.total)}")
        if b.unpaid and b.unpaid > 0 and b.date + timedelta(days=self.days) < self.as_of:
            gone, bill = (self.as_of - b.date).days, b.taxable + b.total
            safe = low - min(low, round(low * b.unpaid / bill)) if bill else 0
            return Finding(b, p, "risk", "Unpaid too long", [f"{rupees(b.unpaid)} of this bill is unpaid {gone} days after its date. After "
                           f"{self.days} days the credit on the unpaid part has to be given back, with interest.", *differs],
                           "Pay the supplier and take the credit again, or reverse the credit on the unpaid part.", safe, b.total - safe, ask)
        if differs:
            if p.total < b.total:
                heads = [] if low == p.total else ["The split between IGST, CGST and SGST differs too."]
                return Finding(b, p, "risk", "Tax differs", differs + heads, f"Claim {rupees(low)} now. The other "
                               f"{rupees(b.total - low)} needs a correction by the supplier, or in your register.", low, b.total - low, ask)
            return Finding(b, p, "check", "Tax differs", differs, f"Claim no more than the {rupees(b.total)} on your invoice. "
                           "Check whether your register is short.", 0, 0)
        if any(not self.same(b.tax[h], p.tax[h]) for h in HEADS):
            return Finding(b, p, "check", "Wrong tax head", ["The total agrees, but the split between IGST, CGST and SGST doesn't."],
                           "Follow the invoice. Correct your register, or ask the supplier to amend theirs.")
        why = [f"Same GSTIN, number and tax in both papers. Take the credit by {day_text(last)}."]
        if b.unpaid and b.unpaid > 0:
            why.append(f"Pay it by {day_text(b.date + timedelta(days=self.days))}, or the credit has to be given back.")
        return Finding(b, p, "safe", "Safe to claim", why, safe=b.total)

    def _missing(self, b: Doc) -> Finding:
        """In the books, not in GSTR-2B."""
        unclear = self._unclear(b, None)
        if b.credit_note:
            return unclear if unclear and b.unreadable else Finding(b, None, "note", "Credit note booked", ["Your credit is already reduced by this credit note. The supplier hasn't "
                           "reported it yet."])
        if b.rcm:
            return Finding(b, None, "rcm", "Reverse charge", [f"You pay the {rupees(b.total)} of GST yourself. A supplier who isn't registered "
                           "won't show it in GSTR-2B."], "Pay the tax in table 3.1(d) of GSTR-3B, then take the credit in table 4(A)(3).")
        bad = gstin_problem(b.gstin)
        if bad:
            return Finding(b, None, "risk", "GSTIN is wrong", [f"The GSTIN in your register, {b.gstin or 'left empty'}, {bad}."],
                           "Correct it from the paper invoice and check again.", risk=b.total)
        if unclear or b.date is None:
            return unclear or Finding(b, None, "check", "Can't be read", ["Can't read the invoice date."], risk=b.total)
        last = self.last_day(b.date)
        if self.as_of > last:
            return Finding(b, None, "risk", "Too late", [f"It isn't in GSTR-2B, and the last day to take this credit was {day_text(last)}."],
                           "Don't claim it. Ask your accountant.", risk=b.total)
        month = _MONTHS[b.date.month - 1]
        if self.period and self.period != month:
            return Finding(b, None, "check", "Another month", [f"It is dated {month}, and this GSTR-2B is for {self.period}."],
                           f"Look for it in the GSTR-2B for {month}. If it isn't there either, ask the supplier to report it.")
        return Finding(b, None, "risk", "Not in GSTR-2B", ["The supplier hasn't reported this invoice, or it was rejected or kept pending "
                       "on the portal (IMS)."], f"Don't claim it yet. If it isn't in your IMS, ask the supplier to report it in their next GSTR-1. You "
                       f"have until {day_text(last)}.", risk=b.total, ask=f"invoice {b.number} of {day_text(b.date)}, GST {rupees(b.total)}: "
                       "not in your GSTR-1")

    def _extra(self, p: Doc) -> Finding:
        """In GSTR-2B, not in the books."""
        if p.credit_note:
            return Finding(None, p, "risk", "Credit note missed", [f"The supplier issued a credit note, and your books don't have it. Your credit "
                           f"has to come down by {rupees(p.total)}."], "Book the credit note and reduce your credit.", risk=p.total)
        why = ["The supplier reported this invoice against your GSTIN, and it isn't in your register."]
        if p.amended:
            why.append("It amends an invoice from an earlier month: claim only the change.")
        return Finding(None, p, "new", "Not in your books", why, "Find the bill. If it is yours, book it and claim the credit. If you don't know "
                       "the supplier, reject it on the GST portal and don't pay it.")


# ---- the page ----------------------------------------------------------------------------------
_ORDER = ("risk", "check", "new", "rcm", "note", "safe")


def _line(f: Finding) -> Line:
    b, p = f.book, f.portal
    d = f.docs[0]
    rows: list[list[Any]] = [["Invoice number", b.number if b else None, p.number if p else None],
                             ["GSTIN", b.gstin if b else None, p.gstin if p else None],
                             ["Taxable value", money(b.taxable) if b else None, money(p.taxable) if p else None]]
    for h in HEADS:
        x, y = (doc.tax[h] if doc else 0 for doc in (b, p))
        if x or y:
            rows.append([h.upper() if h != "cess" else "Cess", money(x) if b else None,
                         money(y, tone=BAD if b and abs(x - y) > 100 else "") if p else None])
    state = state_of_gstin(d.gstin)[3:] if not gstin_problem(d.gstin) else ""
    at_risk = f.risk if f.group in ("risk", "check") else None
    return Line(f.group, [Cell(d.number or f"Row {d.rows[0].no}", note=f"{'Credit note, ' if d.credit_note else ''}{day_text(d.date) if d.date else 'no date'}"),
                          Cell(d.vendor or "No name", note=state), money(b.total if b else None), money(p.total if p else None),
                          money(at_risk or None)],
                f.stamp, "", f.why, f.next, Grid("", [("", "text"), ("Your books", "text"), ("GSTR-2B", "text")], rows),
                [("Vendor", d.vendor), ("GSTIN", d.gstin), ("Date", day(d.date)),
                 *([("Register row", ", ".join(str(r.no) for r in b.rows))] if b else []),
                 *([("Still unpaid", money(b.unpaid))] if b and b.unpaid else [])])


def _result(found: list[Finding], period: str, notes: list[str], has_unpaid: bool, unread: bool) -> Result:
    found.sort(key=lambda f: (_ORDER.index(f.group), -(f.risk or f.docs[0].total)))
    of = lambda g: [f for f in found if f.group == g]  # noqa: E731
    risk, check = sum(f.risk for f in of("risk")), sum(f.book.total for f in of("check") if f.book and not f.book.credit_note)
    # Credit notes bring the credit down: those already booked, and those the books have missed, which count as at risk.
    safe = sum(f.safe for f in found) - sum(f.book.total for f in found if f.book and f.book.credit_note)
    safe -= sum(f.risk for f in of("risk") if f.docs[-1].credit_note)
    new, rcm = sum(f.portal.total for f in of("new") if f.portal), sum(f.docs[-1].total for f in of("rcm"))
    whole, look = safe + risk + check, len(of("risk")) + len(of("check"))
    headline = (f"{rupees(risk)} of {rupees(whole)} GST credit is at risk" if risk else
                f"{rupees(check)} of {rupees(whole)} GST credit needs a second look" if check else
                f"{count(look, 'line needs', 'lines need')} a second look before you claim {rupees(whole)} of GST credit" if look else
                f"{rupees(whole)} of GST credit matches, but part of the GSTR-2B wasn't read" if unread else
                f"All {rupees(whole)} of GST credit is safe to claim")
    summary = f"{rupees(safe)} is safe to claim{f' for {period}' if period else ''}."
    if check:
        summary += f" {rupees(check)} needs a match confirmed first."
    if new:
        summary += f" Suppliers also reported {rupees(new)} that isn't in your books."
    if unread:
        summary += " Part of the GSTR-2B wasn't read, so less may be safe: see what this did not check."
    chase: dict[tuple[str, str], list[Finding]] = {}
    for f in found:
        if f.ask and f.book:
            chase.setdefault((f.book.gstin, f.book.vendor), []).append(f)
    ranked = sorted(chase.items(), key=lambda x: -sum(f.risk for f in x[1]))
    grids = [Grid("Vendors to chase", [("Vendor", "text"), ("GSTIN", "text"), ("Invoices", "number"), ("Credit at risk", "money")],
                  [[vendor, gstin, len(fs), money(sum(f.risk for f in fs))] for (gstin, vendor), fs in ranked],
                  "Only the supplier can fix these, by reporting the invoice or correcting it in their next GSTR-1.")] if ranked else []
    skipped = ["Whether a supplier has paid the tax. If they haven't filed GSTR-3B by 30 September after the year ends, the credit has to be "
               "given back by 30 November (rule 37A).",
               "Credit that is blocked by law whatever the papers say, such as food, club fees and most cars (section 17(5)).",
               "Whether the goods or services reached you, and whether they were for taxable business (sections 16(2)(b) and 17)."]
    if not has_unpaid:
        skipped.append("Bills unpaid for more than 180 days. Add a Still unpaid column to your register to check them.")
    return Result(headline, summary,
                  [Group("risk", "At risk", BAD, risk), Group("check", "Confirm first", WARN, check), Group("safe", "Safe to claim", GOOD, safe),
                   Group("new", "Not in your books", NEUTRAL, new, beside=True), Group("rcm", "Reverse charge", NEUTRAL, rcm, beside=True),
                   Group("note", "Credit notes booked", NEUTRAL)],
                  [("Invoice", "text"), ("Vendor", "text"), ("Tax in your books", "money"), ("Tax in GSTR-2B", "money"), ("At risk", "money")],
                  [_line(f) for f in found], "Invoices", tone=BAD if risk else WARN if look or unread else GOOD, grids=grids,
                  letters=[_letter(vendor, fs) for (_, vendor), fs in ranked], not_checked=skipped + notes)


def _letter(vendor: str, fs: list[Finding]) -> Letter:
    total = rupees(sum(f.risk for f in fs))
    return Letter(vendor, f"GST credit of {total} is missing from our GSTR-2B", "\n".join([
        "Hello,", "", f"We can't claim {total} of GST on your invoices, because it isn't in our GSTR-2B:", "",
        *(f"- {f.ask[0].upper()}{f.ask[1:]}." for f in fs), "",
        "Please report or correct these in your next GSTR-1 (or GSTR-1A), and tell us when it is filed.", "", "Thank you."]))


CHECK = Check(
    id="gstr2b", title="GST credit", icon="percent", order=20,
    about="Compare your purchase register with GSTR-2B: the GST credit that is safe to claim, what is at risk, and which vendor to chase.",
    files=(FileInput("gstr2b", "GSTR-2B", "The month's Excel or JSON file, as downloaded from the GST portal.", "gstr2b_november.xlsx"),
           FileInput("register", "Purchase register", "One row per invoice: vendor, GSTIN, number, date, taxable value, IGST, CGST, SGST. "
                     "Reverse charge, document type and unpaid amount if you have them.", "purchase_register.csv")),
    run=run, sample_as_of=date(2026, 12, 21))
