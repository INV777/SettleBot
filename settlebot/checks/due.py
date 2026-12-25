"""What to pay this week: every open bill by its last day to pay, small enterprises first, against the cash there is.

A micro or small enterprise has a last day fixed by law, whatever the bill says, and being late costs interest. For everyone
else the day comes from your own terms. A vendor whose size nobody has asked about gets the earlier, legal date until someone
asks: the other way round, a missing answer would hide a deadline.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from ..lookalike import core_name
from . import Check, FileInput
from .files import Column, Problem, Row, Table, Upload, paise, read
from .rules import Rules
from .view import (
    BAD,
    GOOD,
    NEUTRAL,
    WARN,
    Bar,
    Bars,
    Cell,
    Grid,
    Group,
    Line,
    Result,
    count,
    day,
    day_text,
    money,
    rupees,
)

BILLS = (Column("vendor", "Vendor", ("vendor", "vendor name", "supplier", "transporter")),
         Column("bill", "Bill number", ("bill no", "bill number", "invoice no", "invoice number")),
         Column("date", "Bill date", ("bill date", "invoice date"), "date"),
         Column("accepted", "Accepted on", ("accepted on", "goods or service accepted on", "received on", "delivered on"), "date", False),
         Column("amount", "Amount to pay", ("amount to pay", "still unpaid", "balance due", "amount"), "money"),
         Column("status", "Status", ("status",), required=False))
VENDORS = (Column("vendor", "Vendor", ("vendor", "vendor name", "supplier", "transporter")),
           Column("size", "Size", ("size", "msme size", "msme category", "enterprise type")),
           Column("activity", "Activity", ("activity", "major activity")),
           Column("udyam", "Udyam number", ("udyam number", "udyam no", "udyam registration number"), required=False),
           Column("days", "Credit days", ("credit days", "payment terms days", "terms"), "number", False),
           Column("written", "Agreed in writing", ("agreed in writing", "written agreement"), "yesno", False))
CASH = (Column("date", "Date", ("date", "on"), "date"), Column("what", "What", ("what", "details", "description")),
        Column("amount", "Amount", ("amount", "money in"), "money"))
_SIZES = {"micro": "micro", "small": "small", "medium": "medium", "large": "large", "not registered": "large", "not msme": "large", "other": "large"}
# A status in anyone's words, SettleBot's own included. One that says a hold is over, or never was, doesn't hold the bill.
_HELD = re.compile(r"\b(hold|held|disput\w*|object\w*|reject\w*|refus\w*|blocked|stop(ped)?|can(no|')t (verify|pay)|(do not|don't) pay)\b")
_FREE = re.compile(r"(the )?(hold|dispute|objection)( has been| is| was)?( now)? (resolved|released|lifted|removed|settled|withdrawn|cleared|over)\b"
                   r"|released\b|(no|not|never|no longer)( in| on| under| any)? (hold|held|disput|object|reject|refus|block|stop)")
_DONE = re.compile(r"(fully |already )?(paid|settled|cancell?ed|void|closed|reversed)\b(?!.*(\bpart|\bof\b|%|balance|remain|pending|half|advance))")
_MAKES = re.compile(r"manufact|servic|\bnon\b|\bnot\b|repair|process|produc|\bmak(er|ing)\b")     # what the law does cover, beside trade


@dataclass
class Open:
    """A bill to pay and its last day."""
    row: Row
    amount: int
    last: date | None = None
    law: bool = False           # the last day is the legal one
    unsure: bool = False        # ... only because the vendor's size isn't known
    interest: int | None = 0
    why: list[str] | None = None
    about: str = ""
    group: str = "later"
    covered: bool | None = None


def run(files: dict[str, Upload], rules: Rules, as_of: date) -> Result:
    bills, vendors = read(files["bills"], "Open bills", BILLS), read(files["vendors"], "Vendor terms", VENDORS)
    cash = read(files["cash"], "Cash", CASH) if "cash" in files else None
    clock = _Clock(rules, as_of)
    known: dict[str, list[Row]] = {}
    for r in vendors.rows:
        size = str(r["size"] or "").lower()
        if size and size not in _SIZES:
            raise Problem(f"Vendor terms: row {r.no} of {vendors.name} has the size '{r['size']}'. Use Micro, Small, Medium or Not registered, "
                          "or leave it empty if you don't know.")
        known.setdefault(_vendor(r["vendor"]), []).append(r)
    opened, seen = [], {}
    for r in bills.rows:
        rows = known.get(_vendor(r["vendor"]), [])
        rows = [v for v in rows if _spelled(v["vendor"]) == _spelled(r["vendor"])] or rows
        # Two rows for one vendor: the one that asks for the money soonest, the law's date first.
        o = min((clock.place(r, v) for v in rows or [None]), key=lambda o: (not o.law, o.last or date.max))
        if o.group not in ("unread", "done") and r["bill"]:
            first = seen.setdefault((_vendor(r["vendor"]), r["bill"].lower(), r["date"], o.amount), r.no)
            if first != r.no:
                o = Open(r, o.amount, why=[f"Row {first} is the same bill: the same vendor, number, date and amount."], group="done")
        opened.append(o)
    return _result(opened, clock, cash, [*bills.notes, *vendors.notes])


def _spelled(name: str | None) -> str:
    return " ".join(unicodedata.normalize("NFKC", name or "").casefold().split())


def _vendor(name: str | None) -> str:
    """A vendor's name without Ltd or Pvt. A name in another script stays whole: core_name keeps Latin letters only, and would
    make every vendor written in Hindi the same one."""
    text = _spelled(name)
    return (core_name(text) if all(ch.isascii() for ch in text if ch.isalpha()) else "") or text


class _Clock:
    """Last days to pay, and what being late costs."""

    def __init__(self, rules: Rules, as_of: date):
        self.rules, self.as_of = rules, as_of
        self.week_end = as_of + timedelta(days=6 - as_of.weekday())
        self.none, self.most = int(rules.number("days_no_agreement")), int(rules.number("days_at_most"))
        self.grown = int(rules.number("grown_years"))
        rates = rules["bank_rate"]
        if not isinstance(rates, dict) or not rates or not all(isinstance(k, date) for k in rates):
            raise Problem("Rule 'bank_rate' in rules/due.yaml must list rates by the date they started.")
        self.rates = sorted(((k, Decimal(str(v))) for k, v in rates.items()), reverse=True)

    def place(self, r: Row, v: Row | None) -> Open:
        amount = r["amount"] or 0
        if r.bad or not r["date"] or amount <= 0 or not r["vendor"]:
            return Open(r, max(0, amount), why=[f"Row {r.no} is a credit note or a negative amount. Take it off the bill it belongs to." if amount < 0
                                                else f"Row {r.no} has no usable {', '.join(r.bad) or 'date, vendor or amount'}."], group="unread")
        status = " ".join(str(r["status"] or "").replace("_", " ").replace("’", "'").lower().split())
        if _DONE.match(status):
            return Open(r, amount, why=[f"Its status says {r['status']}, so it isn't counted."], group="done")
        ahead = next((d for d in (r["accepted"], r["date"]) if d and d > self.as_of), None)
        if ahead:
            return Open(r, amount, why=[f"Row {r.no} has the date {day_text(ahead)}, which hasn't come yet. The last day to pay can't be worked out from it."],
                        group="unread")
        size = _SIZES.get(str((v and v["size"]) or "").lower(), "")
        doubt = ""
        if v is not None and size == "large" and v["udyam"]:       # only a micro, small or medium enterprise has a Udyam number
            doubt = f"It is recorded as {v['size']}, but it has a Udyam number, so it may be a small enterprise. Until you know, use the legal date."
            size = ""
        activity = str((v and v["activity"]) or "").lower()
        trader = any(w in activity for w in self.rules["traders"]) and not _MAKES.search(activity)
        o = Open(r, amount, about=", ".join(x for x in (size.capitalize() if size not in ("", "large") else "", activity) if x))
        if size in ("micro", "small") and not trader:
            o.law = True
        elif not size:
            o.law = o.unsure = True
            o.about = "Size not known"
        o.about = o.about[:1].upper() + o.about[1:]
        if o.law:
            self._legal(o, v)
            if doubt and o.why:
                o.why[0] = doubt
        else:
            self._agreed(o, v, size, trader)
        assert o.last is not None
        if _HELD.search(status) and not _FREE.match(status):
            o.group = "hold"
        elif o.unsure:
            o.group = "ask"
        elif o.last < self.as_of:
            o.group = "late_law" if o.law else "late"
        elif o.last <= self.week_end:
            o.group = "law" if o.law else "week"
        return o

    def _legal(self, o: Open, v: Row | None) -> None:
        r = o.row
        start = r["accepted"] or r["date"]
        basis = "accepted" if r["accepted"] else "billed (no acceptance date given)"
        days = _days(v)
        if v and v["written"] and days is not None:
            agreed, cap = r["date"] + timedelta(days=days), start + timedelta(days=self.most)
            o.last = min(agreed, cap)
            o.why = [f"You agreed {days} days in writing" + (f", which runs to {day_text(agreed)}. The law stops at {self.most} days from the day it was "
                     f"{basis}, {day_text(start)}." if cap < agreed else f": {day_text(agreed)}.")]
        else:
            o.last = start + timedelta(days=self.none)
            o.why = [f"There is no written agreement, so the law gives {self.none} days from {day_text(start)}, the day it was {basis}."]
        if o.unsure:
            o.why.insert(0, "Nobody has recorded whether this vendor is a micro or small enterprise. Until you know, use the legal date.")
        else:
            o.why.insert(0, f"A {o.about.split(',')[0].lower()} enterprise has a last day fixed by law.")
        if o.last < self.as_of:
            o.interest = self.interest(o.amount, o.last + timedelta(days=1))
            late = (self.as_of - o.last).days
            if not o.unsure:
                o.why.append(f"It is {count(late, 'day')} late. " + (f"You owe the vendor about {rupees(o.interest)} of interest so far, and it grows every day."
                             if o.interest is not None else "Interest is due, but the bank rate for those days isn't in the rules file."))
                end = date(start.year + (start.month > 3), 3, 31)       # of the tax year the goods or service came in
                o.why.append(f"It was still unpaid on {day_text(end)}, so it is not an expense of that tax year. It counts in the year you pay it."
                             if end < self.as_of else f"If it is still unpaid on {day_text(end)}, the bill is not an expense for this tax year.")

    def _agreed(self, o: Open, v: Row | None, size: str, trader: bool) -> None:
        days = _days(v)
        usual = int(self.rules.number("usual_days"))
        o.last = o.row["date"] + timedelta(days=days if days is not None else usual)
        o.why = [f"Your terms are {days} days from the bill date." if days is not None else
                 f"No terms are recorded, so {usual} days from the bill date is used."]
        if trader and size in ("micro", "small"):
            o.why.append("It is registered as a trader, and the 45-day law doesn't cover traders.")
        elif size == "medium":
            o.why.append("The 45-day law covers micro and small enterprises, not medium ones. But one that was small and grew keeps the legal date for "
                         f"{'three years' if self.grown == 3 else count(self.grown, 'year')}. Ask when it became medium.")

    def rate(self, d: date) -> Decimal | None:
        return next((r for since, r in self.rates if since <= d), None)

    def interest(self, amount: int, since: date) -> int | None:
        """Interest from the first late day to today, both counted: each day at three times that day's bank rate over 365, added
        to the amount once a month. None when a day has no bank rate."""
        times, owed, month = self.rules.number("interest_times"), Decimal(amount), Decimal(0)
        for n in range((self.as_of - since).days + 1):
            d = since + timedelta(days=n)
            rate = self.rate(d)
            if rate is None:
                return None
            if n and d.day == min(since.day, _last_of_month(d)):
                owed, month = owed + month, Decimal(0)
            month += owed * rate * times / 100 / 365
        return paise((owed + month - amount) / 100)


def _days(v: Row | None) -> int | None:
    """The credit days recorded, or None: a number nobody could have agreed (below 0, over three years) counts as not recorded."""
    days = v["days"] if v else None
    return int(days) if days is not None and 0 <= days <= 1096 else None


def _last_of_month(d: date) -> int:
    return ((d.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)).day


# ---- the page ----------------------------------------------------------------------------------
_PAY = ("late_law", "law", "ask", "late", "week")            # what this week's money goes to, in this order
_STAMPS = {"late_law": "Pay now", "law": "Pay this week", "late": "Overdue", "week": "Due this week", "later": "Later", "hold": "On hold", "ask": "Ask first",
           "unread": "Can't be read", "done": "Not counted"}


def _line(o: Open, clock: _Clock) -> Line:
    r = o.row
    note = {"late_law": "Past the legal date", "law": "Legal date", "late": "Past your terms", "hold": str(r["status"] or ""),
            "ask": "Vendor's size not known"}.get(o.group, "")
    todo = {"late_law": "Pay it first. The law makes the interest due even if the vendor hasn't asked.",
            "law": f"Pay it by {day_text(o.last)}." if o.last else "", "late": "Pay it, or agree a new date with the vendor.", "week": "", "later": "",
            "hold": "Settle the dispute. For a small enterprise, a written objection counts only if you sent it within 15 days of delivery." if o.law else
            "Settle the dispute, then pay.",
            "ask": "Ask the vendor for their Udyam certificate, and record Micro, Small, Medium or Not registered.",
            "unread": "Correct the row and check again.", "done": "Check it, then take the row out of the file."}[o.group]
    if o.covered is False:
        o.why = [*(o.why or []), "This week's cash runs out before this bill."]
    return Line(o.group, [Cell(r["bill"] or f"Row {r.no}", note=f"{day_text(r['date'])}" if r["date"] else ""), Cell(r["vendor"] or "No name", note=o.about),
                          money(o.amount), day(o.last, tone=BAD if o.group == "late_law" else ""),
                          money(o.interest if o.group == "late_law" else None)],
                _STAMPS[o.group], note, o.why or [], todo, None,
                [("Bill date", day(r["date"])), ("Accepted", day(r["accepted"])), ("Last day", day(o.last)),
                 *([("Set by", "Law" if o.law else "Your terms")] if o.last else []), *([("Status", r["status"])] if r["status"] else []),
                 *([("Cash this week", "Enough" if o.covered else "Not enough")] if o.covered is not None else [])])


def _result(opened: list[Open], clock: _Clock, cash: Table | None, notes: list[str]) -> Result:
    order = {g: i for i, g in enumerate(("unread", *_PAY, "later", "hold", "done"))}
    opened.sort(key=lambda o: (order[o.group], o.last or date.max, -o.amount))
    total = lambda *groups: sum(o.amount for o in opened if o.group in groups)  # noqa: E731
    now, law = total(*_PAY), total("late_law", "law")
    late, unread = [o for o in opened if o.group == "late_law"], sum(o.group == "unread" for o in opened)
    interest = sum(o.interest or 0 for o in late)
    headline = f"{rupees(now)} to pay this week" + (f", {rupees(law)} of it by law" if law else "") if now else "Nothing has to be paid this week"
    summary = f"{count(sum(o.group in _PAY for o in opened), 'bill')} due by {day_text(clock.week_end)}."
    if late:
        summary += (f" {count(len(late), 'bill')} to small enterprises {'is' if len(late) == 1 else 'are'} past the legal date, with about {rupees(interest)} of "
                    "interest so far.")
    if unread:
        summary += f" {count(unread, 'row')} can't be read and {'is' if unread == 1 else 'are'} not in the total."
    grids: list[Grid] = []
    skipped = ["TDS to take off first, and bills that aren't in this file. See the TDS check.",
               "Interest on parts you already paid late. The file only has what is still unpaid.",
               "Whether each Udyam registration is real. Look the number up on the government's Udyam website."]
    if cash is None:
        skipped.append("Whether you have the cash. Add your bank balance and expected receipts to see how far it goes.")
    else:
        summary += " " + _cash(opened, clock, cash, now, grids)
    return Result(headline, summary,
                  [Group("late_law", "Past the legal date", BAD, total("late_law"), icon="clock"), Group("law", "Legal date this week", WARN, total("law"), icon="clock"),
                   Group("ask", "Vendor's size not known", WARN, total("ask")), Group("late", "Past your own terms", NEUTRAL, total("late")),
                   Group("week", "Due this week", NEUTRAL, total("week")), Group("later", "Later", GOOD, total("later"), beside=True, icon="calendar"),
                   Group("hold", "On hold", NEUTRAL, total("hold"), beside=True, icon="held"),
                   Group("done", "Paid, cancelled or listed twice", NEUTRAL, total("done"), beside=True), Group("unread", "Can't be read", WARN)],
                  [("Bill", "text"), ("Vendor", "text"), ("To pay", "money"), ("Pay by", "date"), ("Interest so far", "money")],
                  [_line(o, clock) for o in opened], "Open bills", tone=BAD if late else WARN if law else NEUTRAL, bars=_weeks(opened, clock), grids=grids,
                  not_checked=skipped + notes)


def _weeks(opened: list[Open], clock: _Clock) -> Bars:
    due = [(o.last, o) for o in opened if o.last and o.group not in ("hold", "done")]
    late = [o for last, o in due if last < clock.as_of]
    bars, start, end = [Bar("Already late", sum(o.amount for o in late), BAD, _law_note(late))], clock.as_of, clock.week_end
    for n in range(5):
        here = [o for last, o in due if start <= last <= end]
        bars.append(Bar("This week" if n == 0 else "Next week" if n == 1 else f"{start.day} {start:%b} to {end.day} {end:%b}",
                        sum(o.amount for o in here), WARN if n == 0 else NEUTRAL, _law_note(here)))
        start, end = end + timedelta(days=1), end + timedelta(days=7)
    rest = [o for last, o in due if last >= start]
    if rest:
        bars.append(Bar("After that", sum(o.amount for o in rest), NEUTRAL, _law_note(rest)))
    return Bars("When it falls due", bars, "By each bill's last day to pay. Bills on hold are left out.")


def _law_note(bills: list[Open]) -> str:
    n = sum(o.law and not o.unsure for o in bills)
    return f"{count(len(bills), 'bill')}{f', {n} by law' if n else ''}" if bills else ""


def _cash(opened: list[Open], clock: _Clock, cash: Table, now: int, grids: list[Grid]) -> str:
    """Spend this week's cash on the bills in order, and say how far it goes."""
    if any(r.bad or r["date"] is None or r["amount"] is None for r in cash.rows):
        raise Problem(f"Cash: {cash.name} has a row whose date or amount can't be read.")
    # The bank balance is the row that says so, the latest one for each account, or else the first row. The rest is money to come.
    says = {id(r) for r in cash.rows if re.search(r"\bbalance$", str(r["what"] or "").lower())}
    held: dict[str, Row] = {}
    for r in [r for r in cash.rows if id(r) in says and r["date"] <= clock.as_of] or cash.rows[:1]:
        label = _spelled(r["what"])
        if label not in held or r["date"] >= held[label]["date"]:
            held[label] = r
    balances = list(held.values())
    since = max(r["date"] for r in balances)
    if since > clock.as_of:
        raise Problem(f"Cash: {cash.name} has no bank balance on or before {day_text(clock.as_of)}. Put today's balance on the first row.")
    coming = [r for r in cash.rows if id(r) not in says and r not in balances and since <= r["date"] <= clock.week_end]
    have = sum(r["amount"] for r in balances) + sum(r["amount"] for r in coming)
    left, fits, short, tardy = have, 0, False, 0
    for o in opened:
        if o.group in _PAY and o.last:
            by_law = o.law and o.last <= clock.week_end
            o.covered = o.amount <= left and (by_law or not short)       # no money for your own terms while a legal date goes unpaid
            if o.covered:
                left, fits = left - o.amount, fits + 1
                there = have - sum(r["amount"] for r in coming if r["date"] > max(o.last, clock.as_of))
                if by_law and have - left > there:
                    tardy += o.amount
                    o.why = [*(o.why or []), "The money for it comes in after its last day."]
            short = short or (by_law and not o.covered)
    law = sum(o.amount for o in opened if o.group in ("late_law", "law"))
    after = have - now
    grids.append(Grid("Cash this week", [("", "text"), ("Amount", "money"), ("", "text")],
                      [*[[f"In the bank on {day_text(r['date'])}", money(r["amount"]), r["what"]] for r in balances],
                       *[[f"Expected {day_text(r['date'])}", money(r["amount"]), r["what"]] for r in coming],
                       ["To pay by law", money(-law), "Small enterprises, first"], ["Everything else due", money(-(now - law)), ""],
                       ["Left at the end of the week" if after >= 0 else "Short at the end of the week", money(after, tone=GOOD if after >= 0 else BAD), ""]],
                      "Expected receipts are only as good as your file. The law comes first, then the oldest dates."))
    wait = f" But {rupees(tardy)} due by law needs money that comes in after its last day." if tardy else ""
    if after >= 0:
        return f"Your cash covers all of it and leaves {rupees(after)}.{wait}"
    return f"Your cash covers {fits} of them and is {rupees(-after)} short.{wait}"


CHECK = Check(
    id="due", title="What to pay this week", icon="calendar", order=40,
    about="Every open bill by its last day to pay: the date the law sets for small enterprises, what being late costs, and how far your cash goes.",
    files=(FileInput("bills", "Open bills", "Vendor, bill number, bill date, accepted on, amount to pay, and status if it is on hold.", "open_bills.csv"),
           FileInput("vendors", "Vendor terms", "Vendor, size (Micro, Small, Medium or Not registered), activity, credit days, agreed in writing.", "vendor_terms.csv"),
           FileInput("cash", "Cash", "Today's bank balance on the first row, then what you expect to receive: date, what, amount.", "cash.csv", required=False)),
    run=run, sample_as_of=date(2026, 12, 21))
