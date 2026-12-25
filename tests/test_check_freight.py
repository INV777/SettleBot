"""Freight bills against the rate card, lorry receipts and proof of delivery."""
from __future__ import annotations

import pytest

from settlebot.checks import all_checks, run_check
from settlebot.checks.files import Problem, Upload

CHECK = all_checks()["freight"]
HEADS = {
    "bills": "Bill No,Bill Date,Transporter,LR No,Vehicle No,Billed weight (kg),Rate,Freight,Detention,Other charges,GST,Total",
    "rates": "Transporter,From,To,Truck type,Rate basis,Rate,Minimum weight (kg),Free days,Detention per day,Valid from,Valid to",
    "trips": "LR No,LR Date,Transporter,Vehicle No,From,To,Truck type,Loaded weight (kg)",
    "pods": "LR No,Reached on,Unloaded on,Delivered weight (kg),Remarks",
    "earlier": "Bill No,Transporter,LR No"}
GOOD = {
    "bills": ["B1,20-12-2026,Namuna Roadlines,101,MH00A1,20000,4000,80000,,,,80000"],
    "rates": ["Namuna Roadlines Pvt Ltd,Pune,Delhi,Trailer,per tonne,4000,18000,1,2500,01-10-2026,"],
    "trips": ["101,14-12-2026,Namuna Roadlines Pvt Ltd,MH 00 A 1,Pune,New Delhi,Trailer,20000"],
    "pods": ["101,17-12-2026,18-12-2026,20000,OK"]}


def check(**changed):
    files = {**GOOD, **changed}
    return run_check(CHECK, {k: Upload(f"{k}.csv", "\n".join([HEADS[k], *rows]).encode()) for k, rows in files.items()})


def only(res):
    (line,) = res.lines
    return line


def share(res, group):
    return next(g.paise for g in res.groups if g.key == group)


def test_a_bill_that_matches_every_paper():
    res = check()
    assert only(res).stamp == "Matches" and share(res, "ok") == 8000000 and share(res, "over") == 0
    assert "usual approval" in " ".join(only(res).why)


@pytest.mark.parametrize("bill, over, why", [
    ("B1,20-12-2026,Namuna Roadlines,101,MH00A1,22000,4000,88000,,,,88000", 800000, "Billed for 22,000 kg"),
    ("B1,20-12-2026,Namuna Roadlines,101,MH00A1,20000,4300,86000,,,,86000", 600000, "The rate card says ₹4,000"),
    ("B1,20-12-2026,Namuna Roadlines,101,MH00A1,20000,4000,81000,,,,81000", 100000, "make ₹80,000, not ₹81,000"),
    ("B1,20-12-2026,Namuna Roadlines,101,MH00A1,20000,4000,80000,5000,,,85000", 500000, "No detention is due"),
    ("B1,20-12-2026,Namuna Roadlines,101,MH00A1,20000,4000,80000,,1200,,81200", 120000, "Nothing on the rate card allows them"),
    ("B1,20-12-2026,Namuna Roadlines,101,MH00A1,20000,4000,80000,,,,90000", 1000000, "add up to ₹80,000"),
    ("B1,20-12-2026,Namuna Roadlines,101,MH00A1,20000,85000,85000,,,,85000", 500000, "Billed as one price"),
    # GST on the part billed too much comes off with it.
    ("B1,20-12-2026,Namuna Roadlines,101,MH00A1,20000,4300,86000,,,15480,101480", 708000, "GST billed on the amounts above"),
    # A higher rate and a lower weight: only what is over in all, and the parts still add up to it.
    ("B1,20-12-2026,Namuna Roadlines,101,MH00A1,19000,4300,81700,,,,81700", 170000, "That lowers the bill"),
])
def test_each_way_of_billing_too_much(bill, over, why):
    res = check(bills=[bill])
    line = only(res)
    assert line.stamp == "Query" and share(res, "over") == over, line.why
    assert why in " ".join(line.why)
    assert share(res, "over") + share(res, "ok") + share(res, "hold") == round(float(bill.rsplit(",", 1)[1]) * 100)


def test_small_differences_and_underbilling_are_not_queried():
    assert only(check(bills=["B1,20-12-2026,Namuna Roadlines,101,MH00A1,20100,4000,80400,,,,80400"])).stamp == "Matches"   # 0.5%
    assert only(check(bills=["B1,20-12-2026,Namuna Roadlines,101,MH00A1,20101,4000,80404,,,,80404"])).stamp == "Query"
    low = only(check(bills=["B1,20-12-2026,Namuna Roadlines,101,MH00A1,20000,3900,78000,,,,78000"]))
    assert low.stamp == "Matches" and "₹2,000 less than the agreed" in low.why[0]


def test_the_minimum_weight_and_detention_the_dates_earn_are_allowed():
    res = check(bills=["B1,20-12-2026,Namuna Roadlines,101,MH00A1,18000,4000,72000,5000,,,77000"],
                trips=["101,14-12-2026,Namuna Roadlines Pvt Ltd,MH 00 A 1,Pune,Delhi,Trailer,15000"], pods=["101,17-12-2026,20-12-2026,15000,OK"])
    assert only(res).stamp == "Matches", only(res).why


def test_a_trip_is_paid_once_per_transporter():
    twice = GOOD["bills"] + ["B2,21-12-2026,Namuna Roadlines Pvt Ltd,LR-00101,MH00A1,20000,4000,80000,,,,80000"]
    res = check(bills=twice)
    assert [ln.stamp_note for ln in res.lines] == ["Billed twice", ""] and share(res, "over") == 8000000
    assert only(check(earlier=["B0,Namuna Roadlines,101"])).stamp_note == "Billed twice"
    # Another transporter's LR 101 is another trip.
    assert only(check(earlier=["B0,Udaharan Carriers,101"])).stamp == "Matches"
    # A later bill for detention alone isn't the same charge again.
    later = check(bills=GOOD["bills"] + ["B2,21-12-2026,Namuna Roadlines,101,MH00A1,20000,0,0,2500,,,2500"], pods=["101,17-12-2026,19-12-2026,20000,OK"])
    assert {ln.stamp for ln in later.lines} == {"Matches"}
    # Nor is a bill for another charge; but detention billed again beside new freight is.
    first = ["B0,20-12-2026,Namuna Roadlines,101,MH00A1,20000,0,0,2500,,,2500"]
    pods = ["101,17-12-2026,19-12-2026,20000,OK"]
    other = check(bills=[*first, "B1,20-12-2026,Namuna Roadlines,101,MH00A1,20000,0,0,,1200,,1200"], pods=pods)
    assert sorted(ln.stamp_note for ln in other.lines) == ["", "Charge not agreed"]
    again = check(bills=[*first, "B1,20-12-2026,Namuna Roadlines,101,MH00A1,20000,4000,80000,2500,,,82500"], pods=pods)
    assert sorted(ln.stamp_note for ln in again.lines) == ["", "Detention billed before"]


def test_two_transporters_may_use_the_same_lr_number():
    trips = [*GOOD["trips"], "101,15-12-2026,Udaharan Carriers,GJ00B2,Surat,Delhi,Trailer,9000"]
    pods = ["101,17-12-2026,18-12-2026,20000,OK,Namuna Roadlines", "101,17-12-2026,18-12-2026,9000,OK,Udaharan Carriers"]
    files = {k: "\n".join([HEADS[k], *v]) for k, v in {**GOOD, "trips": trips}.items()}
    files["pods"] = "\n".join([HEADS["pods"] + ",Transporter", *pods])
    line = only(run_check(CHECK, {k: Upload(k, v.encode()) for k, v in files.items()}))
    assert line.stamp == "Matches", line.why


@pytest.mark.parametrize("changed, note", [
    ({"pods": ["999,17-12-2026,18-12-2026,20000,OK"]}, "No proof of delivery"),
    ({"pods": ["101,17-12-2026,18-12-2026,18000,OK"]}, "Short delivery"),
    ({"pods": ["101,17-12-2026,18-12-2026,20000,3 boxes wet"]}, "Remark on delivery"),
    ({"pods": ["101,17-12-2026,not yet,20000,OK"]}, "No proof of delivery"),
    ({"pods": ["101,17-12-2026,18-12-2026,,OK"]}, "Delivered weight missing"),
    ({"trips": ["102,14-12-2026,Namuna Roadlines,MH00A1,Pune,Delhi,Trailer,20000"]}, "No lorry receipt"),
    ({"trips": ["101,14-12-2026,Udaharan Carriers,MH00A1,Pune,Delhi,Trailer,20000"]}, "Another transporter's trip"),
    ({"trips": ["101,14-12-2026,Namuna Roadlines,MH00A9,Pune,Delhi,Trailer,20000"]}, "Vehicle doesn't match"),
    ({"trips": ["101,14-12-2026,Namuna Roadlines,MH00A1,Pune,Delhi,Trailer,twenty"]}, "Lorry receipt can't be read"),
    ({"rates": ["Namuna Roadlines,Pune,Delhi,Trailer,per tonne,4000,18000,1,2500,15-12-2026,"]}, "No agreed rate"),
    ({"rates": GOOD["rates"] * 2}, "Two agreed rates"),
    ({"bills": ["B1,20-12-2026,Namuna Roadlines,101,MH00A1,20000,4000,8O000,,,,80000"]}, "Can't be read"),
])
def test_a_missing_or_conflicting_paper_waits(changed, note):
    res = check(**changed)
    line = only(res)
    assert (line.stamp, line.stamp_note, line.group) == ("Wait", note, "hold")
    assert share(res, "hold") == 8000000 and share(res, "ok") == 0 and line.next


def test_the_old_rate_applies_to_an_old_trip():
    rates = ["Namuna Roadlines,Pune,Delhi,Trailer,per tonne,3500,18000,1,2500,01-04-2026,15-12-2026",
             "Namuna Roadlines,Pune,Delhi,Trailer,per tonne,4000,18000,1,2500,16-12-2026,"]
    res = check(rates=rates)
    assert share(res, "over") == 1000000 and "₹3,500 from 1 Apr 2026" in " ".join(only(res).why)


def test_a_weight_with_no_unit_and_an_unknown_basis_stop_the_check():
    with pytest.raises(Problem, match="no weight column that says its unit"):
        run_check(CHECK, {k: Upload(f"{k}.csv", "\n".join([HEADS[k].replace("Loaded weight (kg)", "Loaded weight"), *v]).encode()) for k, v in GOOD.items()})
    with pytest.raises(Problem, match="basis"):
        check(rates=[GOOD["rates"][0].replace("per tonne", "per mile")])


def test_tonnes_are_read_as_tonnes():
    files = {k: "\n".join([HEADS[k], *v]) for k, v in GOOD.items()}
    files["trips"] = files["trips"].replace("Loaded weight (kg)", "Loaded weight (MT)").replace(",20000", ",20")
    assert only(run_check(CHECK, {k: Upload(k, v.encode()) for k, v in files.items()})).stamp == "Matches"


def test_the_sample_story():
    res = run_check(CHECK, None)
    assert res.headline == "₹1,00,552.50 of ₹7,59,935.60 is billed too much"
    assert {k: v for k, v in res.counts().items()} == {"over": 6, "hold": 3, "ok": 5}
    assert len(res.letters) == 3 and "credit note for ₹62,332.50" in res.letters[0].body
