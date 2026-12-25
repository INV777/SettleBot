"""TDS on transporter and contractor bills: whether tax has to be deducted, how much, and why, before anyone pays.

Bills are taken in date order for each contractor, because the yearly limit depends on what came before: the bill that
crosses it carries the tax on the earlier ones too. What isn't known is never guessed in the vendor's favour: with no PAN the
rate is the higher one, and with no declaration for this tax year a small transporter is treated like any other.
"""
from __future__ import annotations

import calendar
from dataclasses import dataclass, field, replace
from datetime import date
from decimal import Decimal
from typing import Any

from ..lookalike import core_name
from ..registry_ids import PAN_HOLDER_TYPES, compact, mask_pan, pan_problem
from ..same_invoice import financial_year
from . import Check, FileInput
from .files import Column, Row, Table, Upload, paise, read
from .rules import Rules
from .view import BAD, GOOD, NEUTRAL, WARN, Cell, Grid, Group, Letter, Line, Result, count, day, day_text, money, rupees

BILLS = (Column("vendor", "Contractor", ("contractor", "transporter", "vendor", "vendor name", "supplier")),
         Column("bill", "Bill number", ("bill no", "bill number", "invoice no", "invoice number")),
         Column("date", "Booked on", ("booked on", "booking date", "bill date", "invoice date", "date"), "date"),
         Column("work", "Type of work", ("type of work", "nature", "nature of payment", "work")),
         Column("value", "Value before GST", ("value before gst", "taxable value", "taxable amount"), "money", False),
         Column("total", "Bill total", ("bill total", "total", "invoice value", "amount"), "money"),
         Column("deducted", "TDS deducted", ("tds deducted", "tds"), "money", False))
VENDORS = (Column("vendor", "Contractor", ("contractor", "transporter", "vendor", "vendor name", "supplier")),
           Column("pan", "PAN", ("pan", "pan no", "pan number"), required=True),
           Column("inoperative", "PAN inoperative", ("pan inoperative", "inoperative"), "yesno", False),
           Column("small", "10 or fewer trucks, declared", ("10 or fewer trucks declared", "small transporter declaration", "declaration"), "yesno", False),
           Column("declared_for", "Declaration for tax year", ("declaration for tax year", "declaration year"), required=False),
           Column("lower", "Lower TDS rate (%)", ("lower tds rate", "lower tds rate certificate", "certificate rate"), "number", False),
           Column("lower_limit", "Certificate limit", ("certificate limit",), "money", False),
           Column("lower_from", "Certificate from", ("certificate from",), "date", False),
           Column("lower_to", "Certificate to", ("certificate to",), "date", False))


def tax_year(d: date) -> str:
    start = financial_year(d) or 0
    return f"{start}-{(start + 1) % 100:02d}"


@dataclass
class Payee:
    """A contractor's tax details and running totals for one tax year."""
    name: str
    pan: str = ""
    inoperative: bool = False
    declared_for: str = ""                          # the tax year of a declaration of 10 or fewer goods carriages
    lower: tuple[Decimal, int, date, date] | None = None   # a certificate: rate %, limit, from, to
    billed: int = 0                                 # this tax year, before the bill at hand
    untaxed: int = 0                                # the part of it no tax was due on when it came
    ahead: int = 0                                  # tax already taken on that part
    certified: int = 0                              # billed under the certificate


@dataclass
class Answer:
    due: int
    rate: Decimal = Decimal(0)
    on: int = 0
    why: list[str] = field(default_factory=list)
    todo: str = ""
    covered: bool = True
    exempt: bool = False                            # a small transporter: nothing to deduct, but still to report


class Deductor:
    """The rules, applied to one bill at a time."""

    def __init__(self, rules: Rules):
        self.rules = rules
        self.single, self.year = paise(rules.number("single_limit")), paise(rules.number("year_limit"))
        self.work = [str(w).lower() for w in rules["work_types"]]
        self.since = rules.started("rate_other")

    def rate(self, p: Payee) -> tuple[Decimal, str, str]:
        """(percent, why, what to do) from the PAN. No PAN, a malformed one or an inoperative one takes the higher rate."""
        wrong = "" if p.pan else "No PAN on file"
        if p.pan and (bad := pan_problem(p.pan)):
            wrong = f"The PAN on file {bad}"
        elif p.pan and p.inoperative:
            wrong = f"PAN {mask_pan(p.pan)} is marked inoperative"
        if wrong:
            pct = self.rules.number("rate_no_pan")
            return pct, f"{wrong}, so the rate is {pct}%.", "Get a valid PAN before you pay. The rate then falls to 1% or 2%."
        person = p.pan[3] in "PH"
        pct = self.rules.number("rate_person" if person else "rate_other")
        who = PAN_HOLDER_TYPES[p.pan[3]]
        return pct, f"The PAN is {'an' if who[0] in 'aeiou' else 'a'} {who}'s, so the rate is {pct}%.", ""

    def decide(self, p: Payee, base: int, when: date, work: str) -> Answer:
        """What to deduct from a bill of `base` paise, and moves the contractor's running totals on."""
        if not any(w in work.lower() for w in self.work):
            return Answer(0, why=[f"“{work}” is not transport or contract work. Another TDS rule may apply."], covered=False,
                          todo="Ask your accountant which rule applies.")
        if when < self.since:
            return Answer(0, why=[f"Booked before {day_text(self.since)}, under the old Income-tax Act."], covered=False,
                          todo="Check it under section 194C of the 1961 Act.")
        limit = int(self.rules.number("small_transporter"))
        pct, why, todo = self.rate(p)
        valid = not pan_problem(p.pan) and not p.inoperative
        moves = any(w in work.lower() for w in ("transport", "freight"))
        declared = p.declared_for.replace("/", "-").replace(" ", "") if p.declared_for else ""
        this_year = declared in (tax_year(when), tax_year(when).replace("-", "-20"))
        if declared and moves and this_year and valid:
            return Answer(0, why=[f"The transporter declared {limit} or fewer goods carriages for {tax_year(when)} and gave a PAN, so no tax is deducted."],
                          todo="Report the payment in your quarterly TDS statement all the same.", exempt=True)
        before = p.billed
        p.billed += base
        crossed = p.billed > self.year
        if not crossed and base <= self.single:
            p.untaxed += base
            return Answer(0, pct, 0, [f"{rupees(base)} is not above {rupees(self.single)}, and the year's bills come to {rupees(p.billed)}, not above "
                                      f"{rupees(self.year)}."])
        reasons = [why]
        if declared and moves and not this_year:
            reasons.append(f"The declaration on file is for {p.declared_for}, not {tax_year(when)}, so it doesn't count.")
            todo = todo or f"Ask for this year's declaration if they own {limit} or fewer goods carriages."
        cut_pct = pct
        if p.lower:
            cut, cap, start, end = p.lower
            if start <= when <= end and valid:
                if p.certified + base <= cap:
                    p.certified += base
                    cut_pct = cut
                    reasons.append(f"A lower-deduction certificate sets the rate at {cut}% until {day_text(end)}.")
                else:
                    reasons.append(f"This bill goes past the {rupees(cap)} limit of the lower-deduction certificate, so the normal rate is used.")
        on = base + (p.untaxed if crossed else 0)
        # The certificate is for this bill. Earlier bills that had no tax carry the normal rate.
        due = paise((Decimal(base) * cut_pct + Decimal(on - base) * pct) / 10000)
        if crossed and p.untaxed:
            reasons.append(f"This bill takes the year's total to {rupees(p.billed)}, above {rupees(self.year)}. Tax is now due on the {rupees(p.untaxed)} "
                           "of earlier bills that had none.")
            if p.ahead:
                reasons.append(f"{rupees(p.ahead)} was already deducted on those.")
                due = max(0, due - p.ahead)
            p.untaxed = p.ahead = 0
        elif base > self.single:
            reasons.insert(0, f"The bill is above {rupees(self.single)}.")
        else:
            reasons.insert(0, f"The year's bills already came to {rupees(before)}.")
        return Answer(due, cut_pct, on, reasons, todo)

    def deposit_by(self, d: date) -> date:
        if d.month == 3:
            return date(d.year, 4, 30)
        return date(d.year + d.month // 12, d.month % 12 + 1, int(self.rules.number("deposit_day")))

    def interest(self, tax: int, since: date, until: date) -> int:
        """1% for every calendar month from the one the tax was due in to the one at hand, both counted."""
        months = (until.year - since.year) * 12 + until.month - since.month + 1
        return paise(Decimal(tax) * self.rules.number("late_interest") * max(0, months) / 10000)


def payee(r: Row) -> Payee:
    lower = None
    if r["lower"] is not None and r["lower_limit"] is not None and r["lower_from"] and r["lower_to"]:
        lower = (r["lower"], r["lower_limit"], r["lower_from"], r["lower_to"])
    return Payee(str(r["vendor"]), compact(r["pan"]), r["inoperative"] is True or "inoperative" in r.bad,
                 str(r["declared_for"] or "a year it doesn't name") if r["small"] else "", lower)


@dataclass
class Bill:
    row: Row
    base: int
    payee: Payee
    answer: Answer | None = None
    problem: str = ""


def run(files: dict[str, Upload], rules: Rules, as_of: date) -> Result:
    bills, vendors = read(files["bills"], "Bills", BILLS), read(files["vendors"], "Contractor tax details", VENDORS)
    details: dict[str, Payee] = {}
    notes = [*bills.notes, *vendors.notes]
    for r in vendors.rows:
        key = core_name(r["vendor"] or "")
        if key in details:
            notes.append(f"{r['vendor']} is in the tax details twice. The first row was used.")
        elif key:
            details[key] = payee(r)
    rule = Deductor(rules)
    out, running = [], {}
    for r in sorted(bills.rows, key=lambda r: (r["date"] or date.max, r.no)):
        b = _read_bill(r, bills)
        if not b.problem:
            known = details.get(core_name(r["vendor"]))
            # One contractor under two names is still one PAN, and the yearly limit is per contractor.
            key = (known.pan if known and known.pan else core_name(r["vendor"]), financial_year(r["date"]))
            if key not in running:
                running[key] = replace(known) if known else Payee(r["vendor"])   # a copy: the totals start at nothing each year
            b.payee = running[key]
            b.answer = rule.decide(b.payee, b.base, r["date"], r["work"])
            if b.answer.due == 0 and r["deducted"] and not b.answer.exempt and b.answer.covered:
                b.payee.ahead += r["deducted"]
        elif r["vendor"]:
            notes.append(f"{b.problem} {r['vendor']}'s total for the year may be higher than shown here.")
        out.append(b)
    return _result(out, rule, as_of, notes)


def _read_bill(r: Row, t: Table) -> Bill:
    wrong = [c.label for c in BILLS if c.key in r.bad or (c.required and r[c.key] is None)]
    base = r["value"] if r["value"] is not None else r["total"]
    b = Bill(r, base or 0, Payee(r["vendor"] or "No name"))
    if wrong or not base or base < 0 or (r["total"] is not None and r["value"] is not None and r["value"] > r["total"]):
        b.problem = f"Row {r.no} of {t.name} has no usable {', '.join(wrong) or 'amount'}."
    return b


# ---- the page ----------------------------------------------------------------------------------
_ORDER = ("short", "now", "ask", "done", "none", "other")


def _judge(b: Bill, tolerance: int) -> tuple[str, str, str, int]:
    """(group, verdict, detail, the tax this group counts)."""
    a, had = b.answer, b.row["deducted"]
    if a is None:
        return "ask", "Can't say", "The row can't be read", 0
    if not a.covered:
        return "other", "Not covered", "", 0
    pct = f"{a.rate.normalize():f}%"
    if had is not None:
        if a.due - had > tolerance:
            return "short", "Too little", f"{rupees(a.due - had)} short", a.due - had
        if had - a.due > tolerance and a.exempt:
            return "done", "Not needed", "Declaration on file", had
        if had:
            return "done", "Right", "Deducted", had
    if a.due and had is None:
        return "now", f"Deduct {pct}", "No valid PAN" if a.todo.startswith("Get a valid PAN") else "", a.due
    return "none", "Nothing due", "Small transporter" if a.exempt else "Below the limits", 0


def _line(b: Bill, rule: Deductor, as_of: date, tolerance: int) -> Line:
    r, a = b.row, b.answer
    group, stamp, note, tax = _judge(b, tolerance)
    why = [b.problem] if a is None else list(a.why)
    nxt = "Correct the row and check again." if a is None else a.todo
    facts: list[tuple[str, Any]] = [("Bill", r["bill"]), ("Booked", day(r["date"])), ("Type of work", r["work"]), ("PAN", mask_pan(b.payee.pan) or "None on file")]
    pay = None
    if a is not None and a.covered:
        if r["value"] is None:
            why.append("The bill doesn't show GST separately, so the tax is on the whole bill.")
        facts.append(("Tax on", money(a.on, f"at {a.rate.normalize():f}%")) if a.due else ("Year so far", money(b.payee.billed)))
        if group == "now":
            pay = r["total"] - a.due
            nxt = f"Deduct {rupees(a.due)} and pay {rupees(pay)}. {a.todo}".strip()
        if group in ("now", "short"):
            by = rule.deposit_by(r["date"])
            facts.append(("Pay to the government by", day(by, tone=BAD if by < as_of else "")))
            if by < as_of:
                facts.append(("Interest so far, about", money(rule.interest(tax, r["date"], as_of), "1% a month since it was booked")))
        if group == "short":
            why.append(f"{rupees(a.due)} was due and {rupees(r['deducted'])} was deducted.")
            nxt = f"Recover {rupees(tax)} from the next payment, pay it to the government with interest, and correct your TDS statement."
    return Line(group, [Cell(r["bill"] or f"Row {r.no}", note=f"{r['work'] or ''}{', ' if r['work'] and r['date'] else ''}{day_text(r['date']) if r['date'] else ''}"),
                        r["vendor"], money(b.base or None, "before GST" if r["value"] is not None else ""),
                        money(a.due if a is not None and a.covered else None), money(pay)], stamp, note, why, nxt, None, facts)


def _result(bills: list[Bill], rule: Deductor, as_of: date, notes: list[str]) -> Result:
    tolerance = paise(rule.rules.number("rupee_tolerance"))
    judged = [(b, *_judge(b, tolerance)) for b in bills]
    total = lambda g: sum(tax for _, group, _, _, tax in judged if group == g)  # noqa: E731
    now, short, done = total("now"), total("short"), total("done")
    n = {g: sum(1 for _, group, *_ in judged if group == g) for g in _ORDER}
    if now:
        headline = f"Deduct {rupees(now)} of TDS before you pay"
    elif short:
        headline = f"{rupees(short)} of TDS was missed"
    else:
        headline = "No TDS to deduct on these bills"
    parts = []
    if n["now"]:
        parts.append(f"{count(n['now'], 'open bill')} {'needs' if n['now'] == 1 else 'need'} tax deducted.")
    if short:
        parts.append(f"{rupees(short)} was missed on {count(n['short'], 'earlier bill')}.")
    if n["none"]:
        parts.append(f"{count(n['none'], 'bill')} {'needs' if n['none'] == 1 else 'need'} nothing.")
    if n["ask"] or n["other"]:
        parts.append(f"{n['ask'] + n['other']} can't be judged here.")
    months: dict[tuple[int, int], int] = {}
    for b, group, _, _, tax in judged:
        if group in ("now", "short", "done") and b.row["date"]:
            d = b.row["date"]
            months[d.year, d.month] = months.get((d.year, d.month), 0) + tax + (b.row["deducted"] or 0 if group == "short" else 0)
    due = [[f"{calendar.month_name[m]} {y}", money(tax), day(by := rule.deposit_by(date(y, m, 1)), tone=BAD if by < as_of else ""),
            Cell("Date has passed", tone=WARN) if by < as_of else "Still to come"] for (y, m), tax in sorted(months.items()) if tax]
    grids = [Grid("When to pay the tax to the government", [("Booked in", "text"), ("TDS", "money"), ("Pay by", "date"), ("", "text")], due,
                  "Tax is due when a bill is booked or paid, whichever comes first. Months already paid over are fine; check any that aren't.")] if due else []
    needs = {b.payee.name: b.payee for b, group, *_ in judged if group == "now" and b.answer and b.answer.todo}
    return Result(headline, " ".join(parts),
                  [Group("short", "Missed earlier", BAD, short), Group("now", "Deduct now", WARN, now, icon="receipt"), Group("done", "Already deducted", GOOD, done),
                   Group("none", "Nothing to deduct", GOOD), Group("ask", "Can't say", WARN), Group("other", "Not covered", NEUTRAL)],
                  [("Bill", "text"), ("Contractor", "text"), ("Amount", "money"), ("TDS due", "money"), ("Pay after TDS", "money")],
                  [_line(b, rule, as_of, tolerance) for b, group, *_ in sorted(judged, key=lambda j: (_ORDER.index(j[1]), -j[4], j[0].row.no))],
                  "Bills", tone=WARN if now else BAD if short else GOOD, grids=grids, letters=[_letter(p, rule, as_of) for p in needs.values()],
                  not_checked=["Rent, professional fees, commission and the purchase of goods, which have other TDS rules.",
                               "Whether you must deduct at all: a small business run by one person or family may not have to.",
                               "Bills left out of this file. The yearly limit counts every bill of the tax year, so include them all.", *notes])


def _letter(p: Payee, rule: Deductor, as_of: date) -> Letter:
    limit = int(rule.rules.number("small_transporter"))
    if not p.pan or pan_problem(p.pan) or p.inoperative:
        return Letter(p.name, "Please send your PAN before we pay you", "\n".join([
            "Hello,", "", "We don't have a valid PAN for you. Without one we have to deduct tax at 20% from your payment.", "",
            "Please send a copy of your PAN card. If you are a transporter who owns " + f"{limit} or fewer goods carriages, please also send a signed "
            f"declaration for the tax year {tax_year(as_of)}.", "", "Thank you."]))
    return Letter(p.name, f"Please send your declaration for {tax_year(as_of)}", "\n".join([
        "Hello,", "", f"The declaration we have from you is for {p.declared_for}. We need one for the tax year {tax_year(as_of)} to pay you without "
        "deducting tax.", "", f"If you own {limit} or fewer goods carriages, please send a signed declaration saying so, with your PAN.", "", "Thank you."]))


CHECK = Check(
    id="tds", title="TDS on contractors", icon="receipt", order=30,
    about="See which transporter and contractor bills need tax deducted, how much, and why, before you pay them.",
    files=(FileInput("bills", "Bills", "Every bill of the tax year: contractor, number, booked on, type of work, value before GST, total, and "
                     "TDS deducted if it was paid.", "bills.csv"),
           FileInput("vendors", "Contractor tax details", "Contractor, PAN, and the declaration or lower-TDS certificate if you have one.", "contractors.csv")),
    run=run, sample_as_of=date(2026, 12, 21))
