"""Freight bills against the rate card, the lorry receipt and the proof of delivery.

For each line a transporter bills, this works out what the papers support: the agreed rate on the day of the trip, on the
weight on the lorry receipt (or the least weight agreed), and the detention the delivery dates earn. The rest is billed
too much. A trip with a paper missing, or papers that disagree about which trip it is, is not judged: it waits.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date
from decimal import Decimal
from typing import Any

from ..lookalike import core_name
from ..same_invoice import invoice_number_runs
from . import Check, FileInput
from .files import Column, Problem, Row, Table, Upload, paise, read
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
         *_weight("billed weight", "charged weight", "weight"),
         Column("rate", "Rate", ("rate", "freight rate", "billed rate"), "money"),
         Column("freight", "Freight", ("freight", "freight amount", "freight charges"), "money"),
         Column("days", "Detention days", ("detention days", "halting days"), "number", False),
         Column("detention", "Detention", ("detention", "detention charges", "halting charges"), "money", False),
         Column("other", "Other charges", ("other charges", "loading unloading", "extra charges"), "money", False),
         Column("gst", "GST", ("gst", "gst amount", "tax"), "money", False),
         Column("total", "Total", ("total", "bill amount", "total amount", "amount"), "money"))
RATES = (_WHO, _FROM, _TO, _TRUCK, Column("basis", "Rate basis", ("basis", "rate basis", "per")),
         Column("rate", "Rate", ("rate", "agreed rate", "freight rate"), "money"),
         *_weight("minimum weight", "min weight", "guaranteed weight"),
         Column("free", "Free days", ("free days", "free detention days"), "number", False),
         Column("per_day", "Detention per day", ("detention per day", "halting per day"), "money", False),
         Column("since", "Valid from", ("valid from", "from date", "effective from"), "date"),
         Column("until", "Valid to", ("valid to", "to date", "valid until"), "date", False))
TRIPS = (_LR, Column("date", "LR date", ("lr date", "date", "loading date"), "date"), _WHO, _VEHICLE, _FROM, _TO, _TRUCK,
         *_weight("loaded weight", "actual weight", "weight"))
PODS = (_LR, replace(_WHO, required=False), Column("reached", "Reached on", ("reached on", "reporting date", "arrival date"), "date"),
        Column("unloaded", "Unloaded on", ("unloaded on", "unloading date", "delivery date", "delivered on"), "date"),
        *_weight("delivered weight", "received weight", "unloaded weight", "weight"),
        Column("remarks", "Remarks", ("remarks", "pod remarks", "condition"), required=False))
EARLIER = (Column("bill", "Bill number", ("bill no", "bill number", "invoice no", "invoice number")), _WHO, _LR,
           Column("detention", "Detention", ("detention", "detention charges", "halting charges"), "money", False))

_BASIS = {"trip": "trip", "per trip": "trip", "fixed": "trip", "tonne": "tonne", "per tonne": "tonne", "mt": "tonne",
          "per mt": "tonne", "ton": "tonne", "per ton": "tonne", "kg": "kg", "per kg": "kg"}
_KG = {"tonne": Decimal(1000), "kg": Decimal(1)}


def _lr(value: Any) -> str:
    """An LR number to compare: LR-050236, GR 50236 and 50236 are one. Numbers run per transporter, so it is always
    compared together with the transporter's name."""
    runs = invoice_number_runs(value).split("-")
    return "-".join(runs[1:] if len(runs) > 1 and runs[0] in ("LR", "GR", "CN") else runs)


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

    @property
    def too_much(self) -> int:
        return 0 if self.hold else self.billed - self.good


def run(files: dict[str, Upload], rules: Rules, as_of: date) -> Result:
    bills = read(files["bills"], "Transporter bills", BILLS)
    rates = read(files["rates"], "Rate card", RATES)
    trips = read(files["trips"], "Lorry receipts", TRIPS)
    pods = read(files["pods"], "Proof of delivery", PODS)
    book = _Papers(rules, bills, rates, trips, pods)
    seen: dict[tuple[str, str, str], str] = {}   # (transporter, LR, what was billed) -> where
    if "earlier" in files:
        for r in read(files["earlier"], "Bills booked earlier", EARLIER).rows:
            if r["lr"] and r["bill"] and r["who"]:
                for kind in ("freight", "detention") if r["detention"] else ("freight",):
                    seen.setdefault((core_name(r["who"]), _lr(r["lr"]), kind), f"bill {r['bill']}, booked earlier")
    return _result([book.check(r, seen) for r in bills.rows], "earlier" in files,
                   [*bills.notes, *rates.notes, *trips.notes, *pods.notes])


class _Papers:
    def __init__(self, rules: Rules, bills: Table, rates: Table, trips: Table, pods: Table):
        self.tolerance = rules.number("weight_tolerance_percent") / 100
        self.round_off = paise(rules.number("rupee_tolerance"))
        self.places = {str(k): str(v) for k, v in dict(rules["same_places"]).items()}
        self.bills, self.rates, self.trips, self.pods = bills, rates, trips, pods
        self.trip = self._by_lr(trips, "Lorry receipts")
        self.pod = self._by_lr(pods, "Proof of delivery")
        self.rate: dict[tuple[str, ...], list[Row]] = {}
        for r in rates.rows:
            basis = _BASIS.get(str(r["basis"] or "").lower())
            if basis is None:
                raise Problem(f"Rate card: row {r.no} of {rates.name} has the basis '{r['basis'] or r.bad.get('basis', '')}'. "
                              "Use per trip, per tonne or per kg.")
            if not r["rate"] or r["rate"] < 0 or not r["since"] or r.bad:
                raise Problem(f"Rate card: row {r.no} of {rates.name} has a rate or a date that can't be read.")
            r.values["basis"] = basis
            self.rate.setdefault(self._route(r), []).append(r)

    def _by_lr(self, table: Table, what: str) -> dict[str, list[Row]]:
        out: dict[str, list[Row]] = {}
        for r in table.rows:
            if r["lr"]:
                _kg(r, table, what)
                out.setdefault(_lr(r["lr"]), []).append(r)
        return out

    def _rows(self, papers: dict[str, list[Row]], who: str, lr: str) -> list[Row]:
        """The papers for an LR: the transporter's own when the file names one, else whoever's has that number."""
        rows = papers.get(lr, [])
        return [r for r in rows if r["who"] and core_name(r["who"]) == core_name(who)] or rows

    def _route(self, r: Row) -> tuple[str, ...]:
        """What a rate is agreed for: transporter, from, to and truck."""
        places = (" ".join(str(r[k] or "").lower().split()) for k in ("start", "end"))
        return core_name(r["who"] or ""), *(self.places.get(p, p) for p in places), _key(r["truck"])

    def _near(self, a: Decimal, b: Decimal) -> bool:
        return abs(a - b) <= b * self.tolerance

    # ---- one billed line -----------------------------------------------------------------------
    def check(self, r: Row, seen: dict[tuple[str, str, str], str]) -> Bill:
        b = Bill(r, r["total"] or 0)
        wrong = [c.label for c in BILLS if c.key in r.bad] + [
            c.label for c in BILLS if c.required and c.key not in r.bad and r[c.key] is None]
        kg = _kg(r, self.bills, "Transporter bills")
        if wrong or kg is None or b.billed <= 0 or any((r[k] or 0) < 0 for k in ("freight", "detention", "other", "gst", "rate")):
            b.hold.append(("Can't be read", f"Row {r.no} of the bill file has no usable {', '.join(wrong) or 'weight or amount'}.",
                           "Correct the row, or ask the transporter for a readable bill."))
            return b
        who, lr = core_name(r["who"]), _lr(r["lr"])
        where = f"bill {r['bill']}, row {r.no}"
        billed = [kind for kind in ("freight", "detention") if r[kind]]
        before = {kind: seen[who, lr, kind] for kind in billed if (who, lr, kind) in seen}
        for kind in billed:
            seen.setdefault((who, lr, kind), where)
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
        if self._find_papers(b, lr):
            self._price(b, kg)
        return b

    def _find_papers(self, b: Bill, lr: str) -> bool:
        """The trip, its delivery and the agreed rate. Returns False, with the reason in b.hold, when it can't be priced."""
        r, found = b.row, self._rows(self.trip, b.row["who"], lr)
        if len(found) != 1:
            b.hold.append(("No lorry receipt", f"{_lr_text(r['lr'])} is not in your lorry receipts.", "Ask the transporter for the signed "
                           "lorry receipt, and check that your team booked this trip.") if not found else
                          ("Two lorry receipts", f"{_lr_text(r['lr'])} is on {len(found)} rows of your lorry receipts.",
                           "Find out which one is right before paying."))
            return False
        b.trip = t = found[0]
        if t.bad or _kg(t, self.trips, "Lorry receipts") is None or not t["date"]:
            b.hold.append(("Lorry receipt can't be read", f"Row {t.no} of your lorry receipts has a date or weight that can't be read.",
                           "Correct your lorry receipt record."))
            return False
        if core_name(t["who"] or "") != core_name(r["who"]):
            b.hold.append(("Another transporter's trip", f"{_lr_text(r['lr'])} was carried by {t['who']}, but {r['who']} billed it.",
                           "Don't pay until both transporters confirm who carried the load."))
        if _key(t["vehicle"]) != _key(r["vehicle"]):
            b.hold.append(("Vehicle doesn't match", f"The bill names vehicle {r['vehicle']}. The lorry receipt names {t['vehicle']}.",
                           "Ask the transporter which vehicle ran, with the e-way bill or a signed lorry receipt."))
        pods = self._rows(self.pod, r["who"], lr)
        if len(pods) != 1 or pods[0].bad or not pods[0]["unloaded"] or not pods[0]["reached"]:
            b.hold.append(("No proof of delivery", f"There is no readable proof of delivery for {_lr_text(r['lr'])}." if len(pods) < 2 else
                           f"{_lr_text(r['lr'])} has {len(pods)} proofs of delivery.", "Ask for the signed and stamped delivery copy. Pay after it arrives."))
        else:
            b.pod = pods[0]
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
        charge_kg = max(loaded, least or Decimal(0))
        if self._near(billed_kg, charge_kg):
            charge_kg = billed_kg
        if c["basis"] == "trip":
            agreed, by_bill = c["rate"], r["rate"]
        else:
            unit = _KG[c["basis"]]
            agreed, by_bill = (paise(Decimal(rate) * kg / unit / 100) for rate, kg in ((c["rate"], charge_kg), (r["rate"], billed_kg)))
        per = f" {'a' if c['basis'] != 'trip' else 'per'} {c['basis']}"
        over = self._freight(b, c, r["freight"], agreed, by_bill, charge_kg, billed_kg, loaded, least, per)
        days, allowed, over_detention = self._detention(b, c)
        other = r["other"] or 0
        if other > self.round_off:
            b.over.append(("Charge not agreed", other, "Other charges. Nothing on the rate card allows them."))
        parts = r["freight"] + (r["detention"] or 0) + other
        tax = r["gst"] or 0
        extra = over + over_detention + (other if other > self.round_off else 0)
        if extra and tax and parts:
            share = paise(Decimal(tax) * extra / parts / 100)
            b.over.append(("GST on that", share, "GST billed on the amounts above."))
            extra += share
        adds_up = b.billed - parts - tax
        if adds_up > self.round_off:
            b.over.append(("Bill adds up wrong", adds_up, f"The parts of this bill add up to {rupees(parts + tax)}, not {rupees(b.billed)}."))
            extra += adds_up
        elif adds_up < -self.round_off:
            b.notes.append(f"The parts of this bill add up to {rupees(parts + tax)}, more than its total of {rupees(b.billed)}.")
            extra = max(0, extra + adds_up)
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
            ["Rate", f"{rupees(c['rate'])}{per}", Cell(f"{rupees(r['rate'])}{per}", tone=bad(r["rate"] > c["rate"]))],
            ["Freight", money(agreed), money(r["freight"], tone=bad(over > 0))],
            ["Detention", money(allowed, count(days, "day") if days else ""),
             money(r["detention"] or 0, f"{_n(r['days'])} days" if r["days"] else "", bad(over_detention > 0))],
            ["Other charges", money(0), money(other, tone=bad(other > self.round_off))],
            *([["GST", "", money(tax)]] if tax else []),
            ["Total", money(b.good), money(b.billed, tone=bad(b.billed > b.good))]]

    def _freight(self, b: Bill, c: Row, billed: int, agreed: int, by_bill: int, charge_kg: Decimal, billed_kg: Decimal,
                 loaded: Decimal, least: Decimal | None, per: str) -> int:
        """How much freight is over the agreed amount, with a reason for each part of it."""
        r, over = b.row, billed - agreed
        if not billed or over <= self.round_off:
            if billed and over < -self.round_off:
                b.notes.append(f"Freight is {rupees(-over)} less than the agreed {rupees(agreed)}. Nothing to query.")
            return 0
        if c["basis"] != "trip" and abs(billed - r["rate"]) <= self.round_off:
            b.over.append(("Not the agreed way", over, f"Billed as one price. The rate card says {rupees(c['rate'])}{per}, which on {_n(charge_kg)} kg is "
                           f"{rupees(agreed)}."))
            return over
        at_agreed_weight = r["rate"] if c["basis"] == "trip" else paise(Decimal(r["rate"]) * charge_kg / _KG[c["basis"]] / 100)
        reasons = []
        if at_agreed_weight != agreed:
            reasons.append(("Wrong rate", at_agreed_weight - agreed, f"Billed at {rupees(r['rate'])}{per}. The rate card says "
                            f"{rupees(c['rate'])} from {day_text(c['since'])}."))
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
        if unloaded < reached:
            b.hold.append(("Delivery dates don't fit", f"The delivery copy says unloaded on {day_text(unloaded)}, before the truck reached on "
                           f"{day_text(reached)}.", "Correct the dates from the stamped delivery copy."))
            return 0, 0, 0
        waited, free = (unloaded - reached).days, int(c["free"] or 0)
        days = max(0, waited - free)
        allowed = days * (c["per_day"] or 0)
        over = billed - allowed
        if over <= self.round_off:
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
        elif got < loaded and not self._near(got, loaded):
            b.hold.append(("Short delivery", f"{_n(loaded - got)} kg of the {_n(loaded)} kg loaded was not delivered.",
                           "Settle the claim for the missing goods before paying the freight."))
        if remarks and str(remarks).lower() not in ("ok", "good", "good condition", "clean"):
            b.hold.append(("Remark on delivery", f"The delivery copy says: {remarks}.", "Settle this with the transporter before paying."))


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
