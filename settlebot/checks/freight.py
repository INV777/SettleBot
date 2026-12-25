"""Freight bills against the rate card, the lorry receipt and the proof of delivery.

For each line a transporter bills, this works out what the papers support: the agreed rate on the day of the trip, on the
weight on the lorry receipt (or the least weight agreed), and the detention the delivery dates earn. The rest is billed
too much. A trip with a paper missing, or papers that disagree about which trip it is, is not judged: it waits.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from datetime import date
from decimal import Decimal
from itertools import islice
from typing import Any

from ..lookalike import compare_names, core_name
from ..same_invoice import invoice_number_runs
from . import Check, FileInput
from .files import Column, Problem, Row, Table, Upload, _match, paise, read, sheets
from .rules import Rules
from .view import BAD, GOOD, WARN, Cell, Grid, Group, Letter, Line, Result, cell, count, day, day_text, money, rupees

_LR = Column("lr", "LR number", ("lr no", "lr number", "lorry receipt no", "consignment note no", "bilty no", "gr no", "lr"))
_WHO = Column("who", "Transporter", ("transporter", "transporter name", "vendor", "vendor name"))
_FROM = Column("start", "From", ("from", "origin", "loading point"))
_TO = Column("end", "To", ("to", "destination", "unloading point"))
_TRUCK = Column("truck", "Truck type", ("truck type", "vehicle type", "truck size"))
_VEHICLE = Column("vehicle", "Vehicle number", ("vehicle no", "vehicle number", "truck no", "lorry no"))


def _weight(*names: str) -> tuple[Column, Column]:
    """A weight in kilograms or in tonnes. The heading has to say which: a guess would be out by a thousand."""
    return (Column("kg", "Weight (kg)", tuple(f"{n} kg" for n in names) + tuple(f"{n} kgs" for n in names), "number", False),
            Column("tonnes", "Weight (tonnes)", tuple(f"{n} {u}" for n in names for u in ("mt", "tonnes", "tonne", "tons", "ton", "t")),
                   "number", False))


BILLS = (Column("bill", "Bill number", ("bill no", "bill number", "invoice no", "invoice number")),
         Column("date", "Bill date", ("bill date", "invoice date", "date"), "date"), _WHO, _LR, _VEHICLE,
         *_weight("billed weight", "charged weight", "chargeable weight", "weight"),
         Column("rate", "Rate", ("rate", "freight rate", "billed rate"), "number"),
         Column("freight", "Freight", ("freight", "freight amount", "freight charges"), "money"),
         Column("days", "Detention days", ("detention days", "halting days"), "number", False),
         Column("detention", "Detention", ("detention", "detention charges", "halting charges"), "money", False),
         Column("other", "Other charges", ("other charges", "loading unloading", "extra charges"), "money", False),
         Column("gst", "GST", ("gst amount", "gst amt", "total gst", "gst", "tax amount", "tax"), "number", False),
         *(Column(t, t.upper(), (f"{t} amount", f"{t} amt", t), "number", False) for t in ("cgst", "sgst", "utgst", "igst")),
         Column("total", "Total", ("total", "bill amount", "total amount", "amount"), "money"))
_LEAST = ("minimum weight", "min weight", "guaranteed weight", "minimum chargeable weight", "minimum guaranteed weight")
RATES = (_WHO, _FROM, _TO, _TRUCK, Column("basis", "Rate basis", ("basis", "rate basis", "per")),
         Column("rate", "Rate", ("rate", "agreed rate", "freight rate"), "number"),
         *_weight(*_LEAST), Column("least", "Minimum weight", _LEAST, required=False),   # `least`: one that doesn't say its unit
         Column("floor", "Minimum charge", ("minimum charge", "minimum charges", "minimum freight", "min charge", "min freight"), "money", False),
         Column("other", "Other charges", ("other charges", "loading unloading", "loading charges", "unloading charges", "extra charges"),
                "money", False),
         Column("free", "Free days", ("free days", "free detention days"), "number", False),
         Column("per_day", "Detention per day", ("detention per day", "halting per day"), "money", False),
         Column("since", "Valid from", ("valid from", "from date", "effective from"), "date"),
         Column("until", "Valid to", ("valid to", "to date", "valid until", "valid till", "valid upto", "valid up to", "till date",
                                      "effective to", "effective till", "expiry date", "end date"), "date", False))
TRIPS = (_LR, Column("date", "LR date", ("lr date", "date", "loading date"), "date"), _WHO, _VEHICLE, _FROM, _TO, _TRUCK,
         *_weight("loaded weight", "actual weight", "weight"))
PODS = (_LR, replace(_WHO, required=False), Column("reached", "Reached on", ("reached on", "reporting date", "arrival date"), "date"),
        Column("unloaded", "Unloaded on", ("unloaded on", "unloading date", "delivery date", "delivered on"), "date"),
        *_weight("delivered weight", "received weight", "unloaded weight", "weight"),
        Column("remarks", "Remarks", ("remarks", "pod remarks", "remark", "pod remark", "delivery remarks", "comments", "comment", "notes",
                                      "condition"), required=False),
        Column("damage", "Damage", ("damage", "damages", "damage remarks", "shortage", "damage shortage", "shortage damage"), required=False))
EARLIER = (Column("bill", "Bill number", ("bill no", "bill number", "invoice no", "invoice number")), _WHO, _LR,
           Column("freight", "Freight", ("freight", "freight amount", "freight charges"), "money", False),
           Column("detention", "Detention", ("detention", "detention charges", "halting charges"), "money", False))

_BASIS = {"trip": "trip", "per trip": "trip", "fixed": "trip", "tonne": "tonne", "per tonne": "tonne", "mt": "tonne",
          "per mt": "tonne", "ton": "tonne", "per ton": "tonne", "kg": "kg", "per kg": "kg"}
_KG = {"tonne": Decimal(1000), "kg": Decimal(1)}
_LR_WORDS = re.compile(r"^(?:(?:L-?R|G-?R|C-?N|BILTY)(?:-?(?:NO|NUMBER))?|NO|NUMBER)-(?=.)")   # on an LR number's runs
_FAR = 300              # weights or amounts this many times apart are in different units (kilograms and tonnes), not a mistake
_MOST_KG = 100_000      # more than any lorry carries


def _lr(value: Any) -> str:
    """An LR number to compare: LR-050236, L.R. No. 50236 and 50236 are one. Numbers run per transporter, so it is always
    compared together with the transporter's name."""
    return _LR_WORDS.sub("", invoice_number_runs(value))


def _plain(name: Any) -> str:
    return re.sub(r"^\s*(m\s*/\s*s|messrs)\b\.?\s*", "", str(name or ""), flags=re.I)


def _who(name: Any) -> str:
    """A transporter's name to compare: M/s Namuna Road Lines and Namuna Roadlines Pvt Ltd are one."""
    return core_name(_plain(name)).replace(" ", "")


def _rate(rate: Decimal) -> str:
    """A rate in rupees, with all its decimals: 3.125 a kg is not 3.13."""
    return rupees(int(rate * 100)) if rate * 100 % 1 == 0 else f"₹{rate.normalize():f}"


def _far(a: Any, b: Any) -> bool:
    return min(a, b) > 0 and max(a, b) >= _FAR * min(a, b)


def _lr_text(value: Any) -> str:
    text = str(value or "")
    return text if text.upper().startswith(("LR", "GR", "CN")) else f"LR {text}"


def _key(value: Any) -> str:
    return "".join(ch for ch in str(value or "").upper() if ch.isalnum())


def _kg(row: Row, table: Table, what: str) -> Decimal | None:
    if not (table.has("kg") or table.has("tonnes")):
        raise Problem(f"{what}: {table.name} has no weight column that says its unit. Name it Weight (kg) or Weight (tonnes).")
    if row["kg"] is not None or not table.has("tonnes"):
        return row["kg"]
    return row["tonnes"] * 1000 if row["tonnes"] is not None else None


def _n(x: Decimal) -> str:
    text = f"{x.normalize():f}"
    whole, _, part = text.partition(".")
    return f"{int(whole):,}{'.' + part if part else ''}"


@dataclass
class Bill:
    """One billed line, and what the papers say about it."""
    row: Row
    billed: int
    good: int = 0                                                       # what the papers support, GST included
    over: list[tuple[str, int, str]] = field(default_factory=list)      # (kind, paise, why)
    hold: list[tuple[str, str, str]] = field(default_factory=list)      # (what is wrong in a few words, why, what to do)
    notes: list[str] = field(default_factory=list)
    trip: Row | None = None
    pod: Row | None = None
    rate: Row | None = None
    grid: list[list[Any]] = field(default_factory=list)
    let_go: int = 0                                                     # small differences inside the allowances

    @property
    def too_much(self) -> int:
        return 0 if self.hold else self.billed - self.good


def run(files: dict[str, Upload], rules: Rules, as_of: date) -> Result:
    bills = _open(files["bills"], "Transporter bills", BILLS)
    rates = _open(files["rates"], "Rate card", RATES)
    trips = _open(files["trips"], "Lorry receipts", TRIPS)
    pods = _open(files["pods"], "Proof of delivery", PODS)
    book = _Papers(rules, bills, rates, trips, pods, as_of)
    notes = [*bills.notes, *rates.notes, *trips.notes, *pods.notes]
    if not rates.has("until"):
        notes.append("When a rate ended. The rate card has no Valid to column, so every rate counts as still agreed.")
    if rates.has("per_day") and not rates.has("free"):
        notes.append("Free days. The rate card has no such column, so detention is counted from the first day.")
    if not (pods.has("remarks") or pods.has("damage")):
        notes.append("Damage or other remarks. The proof of delivery has no Remarks column.")
    if "earlier" in files:
        notes += book.add_earlier(_open(files["earlier"], "Bills booked earlier", EARLIER))
    return _result([book.check(r) for r in bills.rows], "earlier" in files, notes)


def _open(upload: Upload, what: str, columns: tuple[Column, ...]) -> Table:
    """The table in a file. Two sheets that both hold one, such as a sheet a month, stop the check: only one would be read."""
    table = read(upload, what, columns)
    needed = tuple(c for c in columns if c.required)
    full = [s.name for s in sheets(upload, what) if any(len(_match(row, needed)) == len(needed) for row in s.rows[:40])]
    if len(full) > 1:
        raise Problem(f"{what}: {upload.name} has a table on {len(full)} sheets ({', '.join(full[:4])}). Put the rows on one sheet, "
                      "so none is left out.")
    return table


class _Papers:
    def __init__(self, rules: Rules, bills: Table, rates: Table, trips: Table, pods: Table, as_of: date):
        self.tolerance = rules.number("weight_tolerance_percent") / 100
        self.round_off = paise(rules.number("rupee_tolerance"))
        self.places = {str(k): str(v) for k, v in dict(rules["same_places"]).items()}
        self.bills, self.rates, self.trips, self.pods, self.as_of = bills, rates, trips, pods, as_of
        self.seen: dict[tuple[str, str, str], str] = {}     # (transporter, LR, what was billed) -> where
        self.names: dict[str, dict[str, str]] = {}          # LR -> the transporters who billed it, as written
        self.trip = self._by_lr(trips, "Lorry receipts")
        self.pod = self._by_lr(pods, "Proof of delivery")
        self.rate: dict[tuple[str, ...], list[Row]] = {}
        for r in rates.rows:
            basis = _BASIS.get(str(r["basis"] or "").lower())
            if basis is None:
                raise Problem(f"Rate card: row {r.no} of {rates.name} has the basis '{r['basis'] or r.bad.get('basis', '')}'. "
                              "Use per trip, per tonne or per kg.")
            bad = {k: text for k, text in r.bad.items() if k != "other"}     # "as per actuals" for other charges is asked about on the line
            if not r["rate"] or r["rate"] < 0 or not r["since"] or bad:
                raise Problem(f"Rate card: row {r.no} of {rates.name} has a rate or a date that can't be read"
                              + (f": '{next(iter(bad.values()))}'." if bad else "."))
            least = _kg(r, rates, "Rate card") if rates.has("kg") or rates.has("tonnes") else None
            if r["least"] and least is None:
                raise Problem(f"Rate card: '{rates.columns['least']}' in {rates.name} doesn't say its unit. Name it Minimum weight (kg) or "
                              "Minimum weight (tonnes).")
            if least and (least > _MOST_KG or (basis == "tonne" and least < 100)):
                raise Problem(f"Rate card: row {r.no} of {rates.name} has a minimum weight of {_n(least)} kg. Check whether it is in "
                              "kilograms or tonnes.")
            r.values["basis"] = basis
            self.rate.setdefault(self._route(r), []).append(r)

    def _by_lr(self, table: Table, what: str) -> dict[str, list[Row]]:
        out: dict[str, list[Row]] = {}
        for r in table.rows:
            if r["lr"]:
                _kg(r, table, what)
                out.setdefault(_lr(r["lr"]), []).append(r)
        return out

    def add_earlier(self, table: Table) -> list[str]:
        """Remember what was billed before. Returns what the file leaves unchecked."""
        lost = 0
        for r in table.rows:
            if not r["lr"] or not r["who"]:
                lost += 1
                continue
            detention = r["detention"] or "detention" in r.bad
            only_detention = detention and table.has("freight") and not r["freight"] and "freight" not in r.bad
            where = f"bill {r['bill']}" if r["bill"] else f"row {r.no} of {table.name}"
            self._remember(r, [k for k, on in (("freight", not only_detention), ("detention", detention)) if on], f"{where}, booked earlier")
        notes = [f"{count(lost, 'row')} of {table.name} with no LR number or no transporter. A trip billed there isn't recognised."] if lost else []
        if not table.has("detention"):
            notes.append(f"Detention billed twice. {table.name} has no Detention column.")
        return notes

    def _remember(self, r: Row, kinds: list[str], where: str) -> None:
        who, lr = _who(r["who"]), _lr(r["lr"])
        self.names.setdefault(lr, {}).setdefault(who, _plain(r["who"]))
        for kind in kinds:
            self.seen.setdefault((who, lr, kind), where)

    def _rows(self, papers: dict[str, list[Row]], who: str, lr: str) -> list[Row]:
        """The papers for an LR: the transporter's own when the file names one, else those that name nobody."""
        rows = papers.get(lr, [])
        return [r for r in rows if r["who"] and _who(r["who"]) == _who(who)] or [r for r in rows if not r["who"]]

    def _route(self, r: Row) -> tuple[str, ...]:
        """What a rate is agreed for: transporter, from, to and truck."""
        places = (" ".join(str(r[k] or "").lower().split()) for k in ("start", "end"))
        return _who(r["who"]), *(self.places.get(p, p) for p in places), _key(r["truck"])

    def _near(self, a: Decimal, b: Decimal) -> bool:
        return abs(a - b) <= b * self.tolerance

    # ---- one billed line -----------------------------------------------------------------------
    def check(self, r: Row) -> Bill:
        b = Bill(r, r["total"] or 0)
        where = f"bill {r['bill']}, row {r.no}" if r["bill"] else f"row {r.no}"
        wrong = [c.label for c in BILLS if c.key in r.bad] + [
            c.label for c in BILLS if c.required and c.key not in r.bad and r[c.key] is None]
        kg = _kg(r, self.bills, "Transporter bills")
        if r["lr"] and not re.search(r"\d", r["lr"]):      # such as #N/A from a lookup
            wrong.append("LR number")
        wrong += [t.upper() for t in ("cgst", "sgst", "utgst", "igst") if (r[t] or 0) < 0]
        if wrong or kg is None or kg < 0 or b.billed <= 0 or any((r[k] or 0) < 0 for k in ("freight", "detention", "other", "gst", "rate")):
            b.hold.append(("Can't be read", f"Row {r.no} of the bill file has no usable {', '.join(wrong) or 'weight or amount'}.",
                           "Correct the row, or ask the transporter for a readable bill."))
            if r["lr"] and r["who"] and (b.billed > 0 or "total" in r.bad):   # it still billed the trip
                self._remember(r, [k for k in ("freight", "detention") if r[k] or k in r.bad], where)
            return b
        who, lr, seen = _who(r["who"]), _lr(r["lr"]), self.seen
        billed = [kind for kind in ("freight", "detention") if r[kind]]
        before = {kind: seen[who, lr, kind] for kind in billed if (who, lr, kind) in seen}
        alike = None if before else next((n for w, n in islice(self.names.get(lr, {}).items(), 50) if w != who and compare_names(n, _plain(r["who"]))
                      and any((w, lr, kind) in seen for kind in billed)), None)
        self._remember(r, billed, where)
        first = before.get(billed[0]) if billed else None
        if "detention" in before and not first:
            b.hold.append(("Detention billed before", f"Detention for {_lr_text(r['lr'])} was already billed on {before['detention']}.",
                           "Pay the detention once. Ask for a bill with the freight alone."))
        if first:
            b.over.append(("Billed twice", b.billed, f"{_lr_text(r['lr'])} was already billed on {first}. A trip is paid once."))
            if r["freight"] and r["detention"]:
                b.notes.append(f"It also bills detention of {rupees(r['detention'])}. If that is new, ask for it on a bill of its own.")
            b.trip = next(iter(self._rows(self.trip, r["who"], lr)), None)
            return b
        if alike:
            b.hold.append(("Maybe billed before", f"{_lr_text(r['lr'])} was already billed by {alike}, almost the same name as {r['who']}.",
                           "Find out whether they are one transporter. A trip is paid once."))
        if self._find_papers(b, lr):
            self._price(b, kg)
        return b

    def _find_papers(self, b: Bill, lr: str) -> bool:
        """The trip, its delivery and the agreed rate. Returns False, with the reason in b.hold, when it can't be priced."""
        r = b.row
        found = self._rows(self.trip, r["who"], lr) or self.trip.get(lr, [])
        if len(found) != 1:
            b.hold.append(("No lorry receipt", f"{_lr_text(r['lr'])} is not in your lorry receipts.", "Ask the transporter for the signed "
                           "lorry receipt, and check that your team booked this trip.") if not found else
                          ("Two lorry receipts", f"{_lr_text(r['lr'])} is on {len(found)} rows of your lorry receipts.",
                           "Find out which one is right before paying."))
            return False
        b.trip = t = found[0]
        loaded = _kg(t, self.trips, "Lorry receipts")
        if t.bad or not loaded or loaded < 0 or loaded > _MOST_KG or not t["date"]:
            b.hold.append(("Lorry receipt can't be read", f"Row {t.no} of your lorry receipts has a date or weight that can't be read"
                           + (f": {_n(loaded)} kg." if loaded is not None and not t.bad and t["date"] else "."),
                           "Correct your lorry receipt record."))
            return False
        if _who(t["who"]) != _who(r["who"]):
            b.hold.append(("Another transporter's trip", f"{_lr_text(r['lr'])} was carried by {t['who'] or 'a transporter not named'}, but {r['who']} billed it.",
                           "Don't pay until both transporters confirm who carried the load."))
        if _key(t["vehicle"]) != _key(r["vehicle"]):
            b.hold.append(("Vehicle doesn't match", f"The bill names vehicle {r['vehicle']}. The lorry receipt names {t['vehicle'] or 'none'}.",
                           "Ask the transporter which vehicle ran, with the e-way bill or a signed lorry receipt."))
        pods = self._rows(self.pod, r["who"], lr)
        if len(pods) != 1 or pods[0].bad or not pods[0]["unloaded"] or not pods[0]["reached"]:
            b.hold.append(("No proof of delivery", f"There is no readable proof of delivery for {_lr_text(r['lr'])}." if len(pods) < 2 else
                           f"{_lr_text(r['lr'])} has {len(pods)} proofs of delivery.", "Ask for the signed and stamped delivery copy. Pay after it arrives."))
        else:
            b.pod = pods[0]
            reached, unloaded = b.pod["reached"], b.pod["unloaded"]
            wrong = (f"unloaded on {day_text(unloaded)}, before the truck reached on {day_text(reached)}" if unloaded < reached else
                     f"reached on {day_text(reached)}, before the lorry receipt's date of {day_text(t['date'])}" if reached < t["date"] else
                     f"unloaded on {day_text(unloaded)}, a day still to come" if (unloaded - self.as_of).days > 1 else "")
            if wrong:
                b.hold.append(("Delivery dates don't fit", f"The delivery copy says {wrong}.", "Correct the dates from the stamped delivery copy, "
                               "and check that it is for this trip."))
        fits = [c for c in self.rate.get(self._route(t), []) if c["since"] <= t["date"] <= (c["until"] or date.max)]
        if len(fits) != 1:
            route = f"{t['who']}, {t['start']} to {t['end']}, {t['truck']}, on {day_text(t['date'])}"
            b.hold.append(("No agreed rate" if not fits else "Two agreed rates",
                           f"The rate card has {'no rate' if not fits else f'{len(fits)} rates'} for {route}.",
                           "Agree the rate in writing and add it to the rate card." if not fits else
                           "End the old rate on the rate card, so one rate applies on each day."))
            return False
        b.rate = fits[0]
        return True

    def _price(self, b: Bill, billed_kg: Decimal) -> None:
        r, t, c = b.row, b.trip, b.rate
        assert t is not None and c is not None
        loaded = _kg(t, self.trips, "Lorry receipts")
        assert loaded is not None
        least = _kg(c, self.rates, "Rate card") if self.rates.has("kg") or self.rates.has("tonnes") else None
        charge_kg = exact_kg = max(loaded, least or Decimal(0))
        # The allowance is for two weighbridges, so a weight above an agreed minimum still has to be near the loaded one.
        if self._near(billed_kg, loaded if billed_kg > charge_kg else charge_kg):
            charge_kg = billed_kg

        def freight(rate: Decimal, kg: Decimal, basis: str) -> int:
            return paise(rate if basis == "trip" else rate * kg / _KG[basis])
        agreed = max(freight(c["rate"], charge_kg, c["basis"]), c["floor"] or 0)
        b.let_go = max(0, min(agreed, r["freight"]) - max(freight(c["rate"], exact_kg, c["basis"]), c["floor"] or 0))
        if _far(r["freight"], agreed) or (r["freight"] - agreed > self.round_off and _far(billed_kg, loaded)):
            b.hold.append(("Units don't fit", f"The bill has {_n(billed_kg)} kg and freight of {rupees(r['freight'])}. The papers have {_n(loaded)} kg "
                           f"and make {rupees(agreed)}. One of them is probably in tonnes where its heading says kilograms, or the other way round.",
                           "Correct the weight, the rate or the heading in the file that is wrong."))
            return
        # The basis the bill itself used: a rate per kg on a bill and per tonne on the rate card may be the same rate.
        own = next((x for x in (c["basis"], "tonne", "kg") if abs(freight(r["rate"], billed_kg, x) - r["freight"]) <= self.round_off), c["basis"])
        over = self._freight(b, c, agreed, freight, own, charge_kg, billed_kg, loaded, least)
        per, own_per = (f" {'a' if x != 'trip' else 'per'} {x}" for x in (c["basis"], own))
        days, allowed, over_detention = self._detention(b, c)
        other, agreed_other = r["other"] or 0, c["other"] or 0
        over_other = max(0, other - agreed_other)
        if other and "other" in c.bad:
            b.hold.append(("Charge to look at", f"{rupees(other)} of other charges is billed. The rate card says: {c.bad['other']}.",
                           "Ask for the receipts, and agree the amount."))
        elif over_other > self.round_off:
            b.over.append(("Charge not agreed", over_other, f"Other charges. The rate card allows {rupees(agreed_other)}." if agreed_other else
                           "Other charges. Nothing on the rate card allows them."))
        else:
            b.let_go += over_other
            over_other = 0
        parts = r["freight"] + (r["detention"] or 0) + other
        tax = self._tax(r, parts, b.billed)
        if tax and abs(b.billed - parts) <= self.round_off:
            b.notes.append(f"GST of {rupees(tax)} is shown but isn't in the total, as when you pay it yourself under reverse charge.")
            tax = 0
        extra = over + over_detention + over_other
        if extra and tax and parts:
            share = paise(Decimal(tax) * extra / parts / 100)
            b.over.append(("GST on that", share, "GST billed on the amounts above."))
            extra += share
        adds_up = b.billed - parts - tax
        if adds_up > self.round_off and not any(self.bills.has(k) for k in ("gst", "cgst", "sgst", "utgst", "igst")):
            b.hold.append(("Total not explained", f"The total is {rupees(adds_up)} more than freight, detention and other charges, and the bill file "
                           "has no GST column.", "Add a GST column to the bill file. If this isn't GST, ask what the amount is for."))
        elif adds_up > self.round_off:
            b.over.append(("Bill adds up wrong", adds_up, f"The parts of this bill add up to {rupees(parts + tax)}, not {rupees(b.billed)}."))
            extra += adds_up
        elif adds_up < -self.round_off:
            short = f"The parts of this bill add up to {rupees(parts + tax)}, more than its total of {rupees(b.billed)}."
            if extra and extra + adds_up <= self.round_off:
                b.hold.append(("Something was taken off", f"{short} {rupees(extra)} of the parts is more than the papers support.",
                               "Ask what was taken off. A discount may settle it. An advance or TDS doesn't: then ask for a corrected bill."))
            elif extra:     # too much even if what was taken off is a discount
                b.notes.append(f"{short} If the {rupees(-adds_up)} taken off is an advance or TDS, all of the {rupees(extra)} above is too much.")
                extra += adds_up
            else:
                b.notes.append(short)
        else:
            b.let_go += max(0, adds_up)
        b.good = b.billed - extra
        if not extra:
            b.over.clear()
        if b.pod is not None:
            self._delivery(b, loaded)
        delivered = _kg(b.pod, self.pods, "Proof of delivery") if b.pod is not None else None
        bad = lambda differs: BAD if differs else ""  # noqa: E731
        b.grid = [
            ["Vehicle", t["vehicle"], cell(r["vehicle"]) if _key(t["vehicle"]) == _key(r["vehicle"]) else Cell(r["vehicle"], tone=BAD)],
            ["Weight", f"{_n(loaded)} kg loaded" + (f", {_n(delivered)} kg delivered" if delivered is not None else ""),
             Cell(f"{_n(billed_kg)} kg", tone=bad(billed_kg > charge_kg and c["basis"] != "trip"))],
            ["Rate", f"{_rate(c['rate'])}{per}", Cell(f"{_rate(r['rate'])}{own_per}", tone=bad(
                freight(r["rate"], charge_kg, own) > freight(c["rate"], charge_kg, c["basis"])))],
            ["Freight", money(agreed), money(r["freight"], tone=bad(over > 0))],
            ["Detention", money(allowed, count(days, "day") if days else ""),
             money(r["detention"] or 0, f"{_n(r['days'])} days" if r["days"] else "", bad(over_detention > 0))],
            ["Other charges", money(agreed_other), money(other, tone=bad(over_other > 0))],
            *([["GST", "", money(tax)]] if tax else []),
            ["Total", money(b.good), money(b.billed, tone=bad(b.billed > b.good))]]

    def _tax(self, r: Row, parts: int, billed: int) -> int:
        """The GST on a line. Under a heading such as "GST %", or when only that makes the total, the figure is a rate."""
        keys = ("gst",) if r["gst"] is not None else ("cgst", "sgst", "utgst", "igst")
        figure = sum((r[k] or Decimal(0) for k in keys), Decimal(0))
        rate = figure * 100 if 0 < figure < 1 else figure     # Excel keeps 5% as 0.05
        shown, as_rate = paise(figure), paise(parts * rate / 10_000)
        percent = any("%" in self.bills.columns.get(k, "") for k in keys)
        fits = rate <= 40 and abs(parts + shown - billed) > self.round_off and abs(parts + as_rate - billed) <= self.round_off
        return as_rate if percent or fits else shown

    def _freight(self, b: Bill, c: Row, agreed: int, freight: Any, own: str, charge_kg: Decimal, billed_kg: Decimal, loaded: Decimal,
                 least: Decimal | None) -> int:
        """How much freight is over the agreed amount, with a reason for each part of it. `own` is the basis the bill used."""
        r, billed = b.row, b.row["freight"]
        over = billed - agreed
        if not billed or over <= self.round_off:
            if billed and over < -self.round_off:
                b.notes.append(f"Freight is {rupees(-over)} less than the agreed {rupees(agreed)}. Nothing to query.")
            b.let_go += max(0, over) if billed else 0
            return 0
        per, own_per = (f" {'a' if x != 'trip' else 'per'} {x}" for x in (c["basis"], own))
        if agreed > freight(c["rate"], charge_kg, c["basis"]):
            b.over.append(("Over the minimum charge", over, f"The rate card's minimum charge of {rupees(agreed)} applies to {_n(charge_kg)} kg."))
            return over
        if c["basis"] == "trip" and own != "trip":
            b.over.append(("Not the agreed way", over, f"Billed at {_rate(r['rate'])}{own_per}. The rate card says {rupees(agreed)} per trip."))
            return over
        if c["basis"] != "trip" and abs(billed - paise(r["rate"])) <= self.round_off:
            b.over.append(("Not the agreed way", over, f"Billed as one price. The rate card says {_rate(c['rate'])}{per}, which on {_n(charge_kg)} kg is "
                           f"{rupees(agreed)}."))
            return over
        at_agreed_weight, by_bill = freight(r["rate"], charge_kg, own), freight(r["rate"], billed_kg, own)
        reasons = []
        if at_agreed_weight != agreed:
            reasons.append(("Wrong rate", at_agreed_weight - agreed, f"Billed at {_rate(r['rate'])}{own_per}. The rate card says "
                            f"{_rate(c['rate'])}{per if per != own_per else ''} from {day_text(c['since'])}."))
        if by_bill != at_agreed_weight:
            basis = (f"the agreed minimum of {_n(charge_kg)} kg" if least and least > loaded else f"the {_n(charge_kg)} kg on the lorry receipt")
            reasons.append(("Wrong weight", by_bill - at_agreed_weight, f"Billed for {_n(billed_kg)} kg, against {basis}."))
        if abs(billed - by_bill) > self.round_off:
            reasons.append(("Wrong arithmetic", billed - by_bill, f"The billed rate and weight make {rupees(by_bill)}, not {rupees(billed)}."))
        # Only parts that add to the bill are listed as over; one that takes away is said in words, so the parts still add up.
        for kind, part, why in reasons:
            b.over.append((kind, part, why if part >= 0 else f"{why} That lowers the bill by {rupees(-part)}."))
        return over

    def _detention(self, b: Bill, c: Row) -> tuple[int, int, int]:
        """(days earned, amount earned, amount over). Days between reaching and unloading, less the free ones."""
        billed = b.row["detention"] or 0
        if b.pod is None or (not billed and not c["per_day"]):
            return 0, 0, 0
        reached, unloaded = b.pod["reached"], b.pod["unloaded"]
        waited, free = (unloaded - reached).days, int(c["free"] or 0)
        days = max(0, waited - free)
        allowed = days * (c["per_day"] or 0)
        over = billed - allowed
        if over <= self.round_off:
            b.let_go += max(0, over)
            return days, allowed, 0
        if not c["per_day"]:
            b.over.append(("Detention not earned", over, "The rate card gives no detention for this route."))
            return days, allowed, over
        why = f"The truck reached on {day_text(reached)} and was unloaded on {day_text(unloaded)}: {count(waited, 'day')}, {free} free. "
        why += (f"{count(days, 'day')} at {rupees(c['per_day'])} is {rupees(allowed)}, not {rupees(billed)}." if allowed else
                f"No detention is due, but {rupees(billed)} is billed.")
        b.over.append(("Detention not earned", over, why))
        return days, allowed, over

    def _delivery(self, b: Bill, loaded: Decimal) -> None:
        assert b.pod is not None
        got, remarks = _kg(b.pod, self.pods, "Proof of delivery"), b.pod["remarks"]
        if got is None:
            b.hold.append(("Delivered weight missing", "The proof of delivery has no delivered weight.", "Get it from the stamped delivery copy."))
        elif _far(got, loaded):
            b.hold.append(("Units don't fit", f"The lorry receipt has {_n(loaded)} kg and the proof of delivery {_n(got)} kg. One is probably in tonnes.",
                           "Correct the weight or the heading in the file that is wrong."))
        elif got > loaded and not self._near(got, loaded):
            b.hold.append(("Delivered more than loaded", f"The delivery copy has {_n(got)} kg and the lorry receipt {_n(loaded)} kg, so one of them is "
                           "wrong.", "Find out the loaded weight before asking the transporter to correct the bill."))
        elif got < loaded and not self._near(got, loaded):
            b.hold.append(("Short delivery", f"{_n(loaded - got)} kg of the {_n(loaded)} kg loaded was not delivered.",
                           "Settle the claim for the missing goods before paying the freight."))
        if remarks and str(remarks).lower() not in ("ok", "good", "good condition", "clean"):
            b.hold.append(("Remark on delivery", f"The delivery copy says: {remarks}.", "Settle this with the transporter before paying."))
        if b.pod["damage"] and str(b.pod["damage"]).lower() not in ("0", "no", "ok"):
            b.hold.append(("Damage on delivery", f"The delivery copy has under {self.pods.columns['damage']}: {b.pod['damage']}.",
                           "Settle this with the transporter before paying."))


# ---- the page ----------------------------------------------------------------------------------
def _group(b: Bill) -> str:
    return "hold" if b.hold else "over" if b.over else "ok"


def _line(b: Bill) -> Line:
    r, t = b.row, b.trip
    group = _group(b)
    route = f"{t['start']} to {t['end']}" if t else ""
    if group == "hold":
        stamp, note = "Wait", b.hold[0][0]
    elif group == "over":
        kinds = [k for k, part, _ in b.over if part > 0 and k != "GST on that"]
        stamp, note = "Query", kinds[0] + (f" and {len(kinds) - 1} more" if len(kinds) > 1 else "")
    else:
        stamp, note = "Matches", ""
    why = [w for _, w, _ in b.hold] + [f"{rupees(p)}: {w}" if p > 0 else w for _, p, w in b.over] + b.notes
    nxt = " ".join(dict.fromkeys(n for _, _, n in b.hold))
    if group == "over":
        nxt = ("Don't pay this line." if b.good == 0 else
               f"Ask for a credit note of {rupees(b.too_much)}, or a corrected bill of {rupees(b.good)}, before you approve it.")
    if group == "ok":
        why = [*(why or ["Rate, weight, detention and delivery all agree."]), "It still needs your usual approval."]
    facts: list[tuple[str, Any]] = [("Bill", r["bill"]), ("Bill date", day(r["date"])), ("LR", r["lr"])]
    if t:
        facts += [("Loaded", day(t["date"])), ("Truck", f"{t['truck']}, {t['vehicle']}")]
    if b.pod:
        facts += [("Reached", day(b.pod["reached"])), ("Unloaded", day(b.pod["unloaded"]))]
    if b.rate:
        facts.append(("Rate card", f"row {b.rate.no}, from {day_text(b.rate['since'])}"))
    grid = Grid("Papers side by side", [("", "text"), ("Your papers", "text"), ("Billed", "text")], b.grid) if b.grid else None
    return Line(group, [cell(r["bill"] or f"Row {r.no}") if not route else Cell(r["bill"], note=f"{_lr_text(r['lr'])}, {route}"),
                        r["who"], money(b.billed), money(b.good if group != "hold" else None),
                        money(b.too_much if group == "over" else None)], stamp, note, why, nxt, grid, facts)


def _result(bills: list[Bill], earlier: bool, notes: list[str]) -> Result:
    billed = sum(b.billed for b in bills)
    over = sum(b.too_much for b in bills)
    held = [b for b in bills if b.hold]
    waiting = sum(b.billed for b in held)
    wrong = [b for b in bills if _group(b) == "over"]
    if over:
        headline = f"{rupees(over)} of {rupees(billed)} is billed too much"
    elif held:
        headline = f"{rupees(waiting)} of {rupees(billed)} can't be paid yet"
    else:
        headline = f"All {rupees(billed)} matches your papers"
    kinds: dict[str, int] = {}
    for b in wrong:
        for k in dict.fromkeys(k for k, part, _ in b.over if part > 0 and k != "GST on that"):
            kinds[k] = kinds.get(k, 0) + 1
    summary = f"{count(len(bills), 'billed trip')} checked."
    if wrong:
        summary += f" Query {len(wrong)}: " + ", ".join(f"{k.lower()} ({n})" for k, n in sorted(kinds.items(), key=lambda x: -x[1])) + "."
    if held:
        summary += f" {len(held)} more, {rupees(waiting)}, {'waits' if len(held) == 1 else 'wait'} for papers."
    who: dict[str, list[Bill]] = {}
    for b in bills:
        who.setdefault(b.row["who"] or "No transporter named", []).append(b)
    per = Grid("By transporter", [("Transporter", "text"), ("Lines", "number"), ("Billed", "money"), ("Too much", "money"), ("Waiting for papers", "money")],
               [[w, len(bs), money(sum(b.billed for b in bs)), money(sum(b.too_much for b in bs)),
                 money(sum(b.billed for b in bs if b.hold))]
                for w, bs in sorted(who.items(), key=lambda x: (-sum(b.too_much for b in x[1]), x[0]))])
    skipped = ["The goods themselves, e-way bills, and whether each GST rate is right.",
               "Whether the rate card is the one both sides signed."]
    small = [b.let_go for b in bills if b.let_go and not b.hold]
    if small:
        skipped.append(f"Small differences inside the allowances: {rupees(sum(small))} in all, on {count(len(small), 'line')}.")
    if not earlier:
        skipped.append("Trips billed before this file. Add your earlier bills to catch a trip billed again this month.")
    return Result(headline, summary,
                  [Group("over", "Billed too much", BAD, over), Group("hold", "Waiting for papers", WARN, waiting),
                   Group("ok", "Supported by the papers", GOOD, billed - over - waiting)],
                  [("Bill", "text"), ("Transporter", "text"), ("Billed", "money"), ("Supported", "money"), ("Too much", "money")],
                  [_line(b) for b in sorted(bills, key=lambda b: ({"over": 0, "hold": 1, "ok": 2}[_group(b)], -b.too_much, b.row.no))],
                  "Billed trips", tone=BAD if over else WARN if held else GOOD, grids=[per], letters=[_letter(w, bs) for w, bs in who.items() if any(_group(b) != "ok" for b in bs)],
                  not_checked=skipped + notes)


def _letter(who: str, bills: list[Bill]) -> Letter:
    over, held = [b for b in bills if _group(b) == "over"], [b for b in bills if b.hold]
    text = ["Hello,", "", "We checked your freight bills against the rate card, lorry receipts and delivery copies."]
    if over:
        text += ["", f"Please send a credit note for {rupees(sum(b.too_much for b in over))}:"]
        text += [f"- Bill {b.row['bill']}, {_lr_text(b.row['lr'])}: {rupees(b.too_much)}. " + " ".join(w for _, _, w in b.over) for b in over]
    if held:
        text += ["", "We can't process these until you send what is missing:"]
        text += [f"- Bill {b.row['bill'] or f'on row {b.row.no}'}, {_lr_text(b.row['lr']) if b.row['lr'] else 'no LR number'}: " + " ".join(w for _, w, _ in b.hold) for b in held]
    subject = f"Freight bills: {rupees(sum(b.too_much for b in over))} to correct" if over else "Freight bills: papers needed"
    return Letter(who, subject, "\n".join([*text, "", "Thank you."]))


CHECK = Check(
    id="freight", title="Freight bills", icon="truck", order=10,
    about="Match each transporter's bill to your rate card, lorry receipts and delivery copies, and see what is billed too much.",
    files=(FileInput("bills", "Transporter bills", "One row per trip: bill, LR, vehicle, weight, rate, freight, detention, total.", "bills.csv"),
           FileInput("rates", "Rate card", "One row per route and truck: basis, rate, free days, detention per day, valid from and to.", "rate_card.csv"),
           FileInput("trips", "Lorry receipts", "Your own register: LR, date, transporter, vehicle, route, truck, loaded weight.", "lorry_receipts.csv"),
           FileInput("pods", "Proof of delivery", "LR, reached on, unloaded on, delivered weight, remarks.", "deliveries.csv"),
           FileInput("earlier", "Bills booked earlier", "Bill and LR numbers you already booked, to catch a trip billed again.", "earlier_bills.csv", required=False)),
    run=run, sample_as_of=date(2026, 12, 21))
