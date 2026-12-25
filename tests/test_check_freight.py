"""Freight bills against the rate card, lorry receipts and proof of delivery."""
from __future__ import annotations

import io

import openpyxl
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


# ---- found by an independent review: each of these was read wrongly before ----------------------------------------------
BILL = "B1,20-12-2026,Namuna Roadlines,101,MH00A1,"
RATE = "Namuna Roadlines Pvt Ltd,Pune,Delhi,Trailer,"
TRIP = "101,14-12-2026,Namuna Roadlines Pvt Ltd,MH 00 A 1,Pune,Delhi,Trailer,"


def renamed(key, old, new, **changed):
    """The check with a heading of one file changed."""
    files = {k: "\n".join([HEADS[k].replace(old, new) if k == key else HEADS[k], *rows]) for k, rows in {**GOOD, **changed}.items()}
    return run_check(CHECK, {k: Upload(f"{k}.csv", v.encode()) for k, v in files.items()})


def said(line):
    return line.stamp, line.stamp_note


def test_gst_you_pay_yourself_does_not_hide_a_wrong_rate():
    res = check(bills=[BILL + "20000,4200,84000,,,4200,84000"])   # the GST is shown, not billed
    assert said(only(res)) == ("Query", "Wrong rate") and share(res, "over") == 400000
    clean = only(check(bills=[BILL + "20000,4000,80000,,,4000,80000"]))
    assert clean.stamp == "Matches" and "reverse charge" in clean.why[0]


def test_an_advance_taken_off_the_total_does_not_hide_a_wrong_rate():
    line = only(check(bills=[BILL + "20000,4500,90000,,,,70000"]))
    assert said(line) == ("Wait", "Something was taken off") and "₹10,000 of the parts" in line.why[0]
    res = check(bills=[BILL + "20000,4500,90000,,,,89000"])       # too much, whatever the 1,000 was
    assert said(only(res)) == ("Query", "Wrong rate") and share(res, "over") == 900000 and "advance or TDS" in only(res).why[1]


@pytest.mark.parametrize("heading, cells", [("GST %", "5"), ("GST", "5"), ("GST %", "0.05"), ("GST %,GST Amount", "5,4000"),
                                            ("CGST,SGST", "2000,2000"), ("CGST %,SGST %", "0.025,0.025"), ("IGST Amount", "4000")])
def test_gst_as_a_rate_or_in_parts_is_not_a_wrong_total(heading, cells):
    line = only(renamed("bills", ",GST,", f",{heading},", bills=[BILL + f"20000,4000,80000,,,{cells},84000"]))
    assert line.stamp == "Matches", line.why
    wrong = renamed("bills", ",GST,", f",{heading},", bills=[BILL + f"20000,4000,80000,,,{cells},85000"])
    assert share(wrong, "over") > 0 and only(wrong).stamp_note == "Bill adds up wrong"


def test_a_total_that_no_column_explains_waits():
    line = only(renamed("bills", ",GST,", ",GST @5%,", bills=[BILL + "20000,4000,80000,,,4000,84000"]))
    assert said(line) == ("Wait", "Total not explained")


@pytest.mark.parametrize("loaded, got, note", [
    ("0", "20000", "Lorry receipt can't be read"), ("20", "20", "Units don't fit"), ("20000000", "20000000", "Lorry receipt can't be read"),
    ("20000", "20", "Units don't fit"), ("20000", "22000", "Delivered more than loaded")])
def test_a_weight_that_cannot_be_right_waits(loaded, got, note):
    rates = [RATE + "per tonne,4000,,1,2500,01-10-2026,"]
    res = check(rates=rates, trips=[TRIP + loaded], pods=[f"101,17-12-2026,18-12-2026,{got},OK"], bills=[BILL + "22000,4000,88000,,,,88000"])
    assert said(only(res)) == ("Wait", note) and share(res, "over") == 0


def test_a_minimum_weight_must_say_its_unit_and_make_sense():
    with pytest.raises(Problem, match="doesn't say its unit"):
        renamed("rates", "Minimum weight (kg)", "Minimum weight")
    for least in ("18", "18000000"):
        with pytest.raises(Problem, match="kilograms or tonnes"):
            check(rates=[RATE + f"per tonne,4000,{least},1,2500,01-10-2026,"])


def test_the_weight_allowance_is_not_for_an_agreed_minimum():
    bill, pods = [BILL + "18090,4000,72360,,,,72360"], ["101,17-12-2026,18-12-2026,15000,OK"]
    assert share(check(bills=bill, trips=[TRIP + "15000"], pods=pods), "over") == 36000


def test_a_rate_keeps_its_decimals():
    rates = [RATE + "per kg,4.124,,1,2500,01-10-2026,"]
    assert only(check(rates=rates, bills=[BILL + "20000,4.124,82480,,,,82480"])).stamp == "Matches"
    res = check(rates=rates, bills=[BILL + "20000,4.13,82600,,,,82600"])
    assert share(res, "over") == 12000 and "The rate card says ₹4.124" in only(res).why[0]


def test_a_rate_per_kg_against_one_per_tonne():
    res = check(bills=[BILL + "22000,4,88000,,,,88000"])
    assert said(only(res)) == ("Query", "Wrong weight") and share(res, "over") == 800000 and len(only(res).why) == 1
    trip = check(rates=[RATE + "per trip,75000,,1,2500,01-10-2026,"])
    assert said(only(trip)) == ("Query", "Not the agreed way") and "₹4,000 a tonne" in only(trip).why[0]


def test_what_a_rate_card_agrees_besides_the_rate():
    bills, pods = [BILL + "3000,4000,25000,,1200,,26200"], ["101,17-12-2026,18-12-2026,3000,OK"]
    changed = {"bills": bills, "pods": pods, "trips": [TRIP + "3000"]}
    head = "Valid to,Minimum charge,Loading charges"
    assert only(renamed("rates", "Valid to", head, rates=[RATE + "per tonne,4000,,1,2500,01-10-2026,,25000,1200"], **changed)).stamp == "Matches"
    res = renamed("rates", "Valid to", head, rates=[RATE + "per tonne,4000,,1,2500,01-10-2026,,24000,1000"], **changed)
    assert share(res, "over") == 120000 and only(res).stamp_note == "Over the minimum charge and 1 more"
    asked = renamed("rates", "Valid to", head, rates=[RATE + "per tonne,4000,,1,2500,01-10-2026,,25000,As per actuals"], **changed)
    assert said(only(asked)) == ("Wait", "Charge to look at")


def test_a_rate_that_ended_under_another_heading():
    old = [RATE + "per tonne,4000,18000,1,2500,01-04-2026,30-09-2026"]
    assert only(renamed("rates", "Valid to", "Valid till", rates=old)).stamp_note == "No agreed rate"
    assert any("no Valid to column" in t for t in renamed("rates", "Valid to", "Closes", rates=old).not_checked)


@pytest.mark.parametrize("reached, unloaded", [("01-12-2026", "02-12-2026"), ("18-12-2026", "17-12-2026"), ("17-12-2026", "18-12-2027")])
def test_delivery_dates_that_cannot_be_this_trip_wait(reached, unloaded):
    line = only(check(rates=[RATE + "per tonne,4000,18000,,,01-10-2026,"], pods=[f"101,{reached},{unloaded},20000,OK"]))
    assert said(line) == ("Wait", "Delivery dates don't fit")


@pytest.mark.parametrize("heading, note", [("Remark", "Remark on delivery"), ("Comments", "Remark on delivery"), ("Damage", "Damage on delivery")])
def test_damage_is_seen_under_other_headings(heading, note):
    broken = ["101,17-12-2026,18-12-2026,20000,14 cartons broken"]
    assert said(only(renamed("pods", "Remarks", heading, pods=broken))) == ("Wait", note)
    assert any("no Remarks column" in t for t in renamed("pods", "Remarks", "Seen by", pods=broken).not_checked)


def test_another_transporters_delivery_copy_is_no_proof():
    pods = ["101,17-12-2026,18-12-2026,20000,OK,Udaharan Carriers"]
    assert said(only(renamed("pods", "Remarks", "Remarks,Transporter", pods=pods))) == ("Wait", "No proof of delivery")


@pytest.mark.parametrize("before, note", [
    (",Namuna Roadlines,101", "Billed twice"), ("B0,Namuna Roadlines,LR No. 101", "Billed twice"), ("B0,Namuna Roadlines,L.R. 00101", "Billed twice"),
    ("B0,M/s Namuna Road Lines,101", "Billed twice"), ("B0,Namuna Roadline,101", "Maybe billed before")])
def test_a_trip_billed_before_is_found_however_it_was_written(before, note):
    assert only(check(earlier=[before])).stamp_note == note


def test_what_the_earlier_bills_can_and_cannot_show():
    head = {"old": "LR No", "new": "LR No,Freight,Detention"}
    assert only(renamed("earlier", **head, earlier=["B0,Namuna Roadlines,101,,2500"])).stamp == "Matches"   # detention only
    assert only(renamed("earlier", **head, earlier=["B0,Namuna Roadlines,101,,"])).stamp_note == "Billed twice"
    left_out = check(earlier=["B0,,101", "B0,Udaharan Carriers,7"]).not_checked
    assert any(t.startswith("1 row of earlier.csv") for t in left_out) and any("no Detention column" in t for t in left_out)


def test_a_row_that_cannot_be_read_still_billed_its_trip():
    res = check(bills=[BILL + "20000,4000,8O000,,,,80000", *GOOD["bills"]])
    assert sorted(ln.stamp_note for ln in res.lines) == ["Billed twice", "Can't be read"]
    lookup = GOOD["bills"][0].replace(",101,", ",#N/A,")
    assert {ln.stamp_note for ln in check(bills=[lookup, lookup]).lines} == {"Can't be read"}


def test_a_workbook_with_a_sheet_a_month_is_not_half_read():
    wb = openpyxl.Workbook()
    for ws in (wb.active, wb.create_sheet("Dec")):
        ws.append(HEADS["bills"].split(","))
        ws.append(GOOD["bills"][0].split(","))
    data = io.BytesIO()
    wb.save(data)
    files = {k: Upload(f"{k}.csv", "\n".join([HEADS[k], *v]).encode()) for k, v in GOOD.items()}
    with pytest.raises(Problem, match="table on 2 sheets"):
        run_check(CHECK, {**files, "bills": Upload("bills.xlsx", data.getvalue())})


def test_what_the_allowances_let_through_is_added_up():
    res = check(bills=[BILL + "20050,4000,80200,,,,80200"])
    assert only(res).stamp == "Matches" and any("₹200 in all, on 1 line" in t for t in res.not_checked)


def test_the_sample_story():
    res = run_check(CHECK, None)
    assert res.headline == "₹1,00,552.50 of ₹7,59,935.60 is billed too much"
    assert {k: v for k, v in res.counts().items()} == {"over": 6, "hold": 3, "ok": 5}
    assert len(res.letters) == 3 and "credit note for ₹62,332.50" in res.letters[0].body
