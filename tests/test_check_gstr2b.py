"""GSTR-2B against the purchase register."""
from __future__ import annotations

import io
import json
import time
from datetime import date

import openpyxl
import pytest

from settlebot.checks import SAMPLES, all_checks, run_check
from settlebot.checks.files import Problem, Upload
from settlebot.registry_ids import gstin_check_char

CHECK = all_checks()["gstr2b"]
TODAY = date(2026, 12, 21)


def gstin(state="27", pan="ZZZCN1001A"):
    return f"{state}{pan}1Z" + gstin_check_char(f"{state}{pan}1Z")


A, A_GUJARAT, B = gstin(), gstin("24"), gstin(pan="ZZZFK1003C")
REGISTER = "Vendor,GSTIN,Invoice No,Invoice Date,Taxable value,IGST,CGST,SGST,Document type,Reverse charge,Still unpaid"


def inv(number, tax=1800, sup=A, day="05-11-2026", **kw):
    return {"ctin": sup, "x": {"inum": number, "dt": day, "txval": 10000, "igst": tax, "cgst": 0, "sgst": 0, "cess": 0, "rev": "N", "itcavl": "Y", "rsn": "", **kw}}


def check(register, b2b=(), cdnr=(), b2ba=(), as_of=TODAY):
    part = lambda rows, inner: [{"ctin": r["ctin"], "trdnm": "NAMUNA", inner: [r["x"]]} for r in rows]  # noqa: E731
    portal = {"data": {"rtnprd": "112026", "docdata": {"b2b": part(b2b, "inv"), "b2ba": part(b2ba, "inv"), "cdnr": part(cdnr, "nt")}}}
    return run_check(CHECK, {"gstr2b": Upload("2b.json", json.dumps(portal).encode()),
                             "register": Upload("r.csv", "\n".join([REGISTER, *register]).encode())}, as_of)


def row(number="N-1", tax=1800, sup=A, day="05-11-2026", kind="", rcm="", unpaid=0, value=10000):
    return f"Namuna,{sup},{number},{day},{value},{tax},0,0,{kind},{rcm},{unpaid}"


def only(res):
    (line,) = res.lines
    return line


def sums(res):
    return {g.key: g.paise for g in res.groups if g.paise}


def test_an_invoice_in_both_papers_is_safe():
    res = check([row("NR/0045")], [inv("nr-45")])
    assert only(res).stamp == "Safe to claim" and sums(res) == {"safe": 180000}
    assert "Take the credit by 30 Nov 2027" in only(res).why[0]


@pytest.mark.parametrize("register, portal, stamp, expected", [
    (row(), [], "Not in GSTR-2B", {"risk": 180000}),
    (row(), [inv("N-1", 180)], "Tax differs", {"risk": 162000, "safe": 18000}),
    (row(), [inv("N-1", itcavl="N", rsn="P")], "Not available", {"risk": 180000}),
    (row(day="20-03-2026"), [inv("N-1", day="20-03-2026")], "Too late", {"risk": 180000}),
    (row(sup="27ZZZCN1001A1Z9"), [], "GSTIN is wrong", {"risk": 180000}),
    (row(sup=A[:14] + "*"), [], "GSTIN is wrong", {"risk": 180000}),
    (row(tax="18O0"), [inv("N-1")], "Can't be read", {}),
    # Half the bill is unpaid after 180 days: half the credit goes back.
    (row(day="20-05-2026", unpaid=5900), [inv("N-1", day="20-05-2026")], "Unpaid too long", {"risk": 90000, "safe": 90000}),
])
def test_credit_that_is_not_safe(register, portal, stamp, expected):
    res = check([register], portal)
    assert only(res).stamp == stamp and sums(res) == expected, only(res).why
    assert only(res).next


def test_180_days_and_30_november_are_the_last_good_days():
    assert only(check([row(day="24-06-2026", unpaid=100)], [inv("N-1", day="24-06-2026")])).stamp == "Safe to claim"      # day 180
    assert only(check([row(day="23-06-2026", unpaid=100)], [inv("N-1", day="23-06-2026")])).stamp == "Unpaid too long"
    old = [row(day="31-03-2026")], [inv("N-1", day="31-03-2026")]
    assert only(check(*old, as_of=date(2026, 11, 30))).stamp == "Safe to claim"
    assert only(check(*old, as_of=date(2026, 12, 1))).stamp == "Too late"


def test_an_invoice_from_another_month_is_not_called_missing():
    line = only(check([row(day="05-10-2026")]))
    assert (line.stamp, line.group) == ("Another month", "check") and "GSTR-2B for October" in line.next


def test_a_likely_match_is_shown_and_never_called_safe():
    for register, portal, why in (([row("FS-22")], [inv("FS/2026/22")], "The supplier's number for it is FS/2026/22"),
                                  ([row()], [inv("N-1", sup=A_GUJARAT)], "registration in another state"),
                                  ([row()], [inv("N-1", sup=B)], "under another company's GSTIN")):
        line = only(check(register, portal))
        assert (line.stamp, line.group) == ("Confirm the match", "check") and why in line.why[0]
    # Two entries that could each be it: neither is picked.
    res = check([row("FS-22")], [inv("FS/1"), inv("FS/2")])
    assert sorted(ln.stamp for ln in res.lines) == ["Not in GSTR-2B", "Not in your books", "Not in your books"]


def test_an_invoice_entered_twice_and_one_split_by_rate():
    twice = check([row(), row()], [inv("N-1")])
    assert sorted(ln.stamp for ln in twice.lines) == ["Entered twice", "Safe to claim"] and sums(twice) == {"risk": 180000, "safe": 180000}
    assert only(check([row(tax=900, value=5000), row(tax=900, value=5000)], [inv("N-1")])).stamp == "Safe to claim"


def test_credit_notes_bring_the_credit_down():
    note = {"ctin": A, "x": {"ntnum": "CN-1", "typ": "C", "dt": "25-11-2026", "txval": 2000, "igst": 360, "rev": "N", "itcavl": "Y"}}
    missed = check([row()], [inv("N-1")], [note])
    assert {ln.stamp for ln in missed.lines} == {"Safe to claim", "Credit note missed"} and sums(missed) == {"risk": 36000, "safe": 144000}
    booked = check([row(), row("CN-1", 360, kind="Credit note", value=2000)], [inv("N-1")], [note])
    assert sums(booked) == {"safe": 144000}
    assert sums(check([row(), row("CN-1", 100, kind="Credit note", value=2000)], [inv("N-1")], [note])) == {"risk": 26000, "safe": 144000}


def test_reverse_charge_is_kept_apart():
    res = check([row(rcm="Yes", tax=500)], [inv("N-1", 500, rev="Y")])
    assert only(res).stamp == "Reverse charge" and sums(res) == {"rcm": 50000} and "table 4(A)(3)" in only(res).next
    assert only(check([row(rcm="Yes")], [inv("N-1")])).stamp == "Reverse charge?"


def test_an_amended_invoice_replaces_the_first_one():
    res = check([row()], [inv("N-1", 180)], b2ba=[inv("N-1", 1800, oinum="N-1", oidt="05-11-2026")])
    assert only(res).stamp == "Safe to claim"
    # Without the first version in this file, credit on it may have been taken in an earlier month.
    res = check([row()], b2ba=[inv("N-1", 1800, oinum="N-1", oidt="05-11-2026")])
    assert only(res).stamp == "Amended" and sums(res) == {"check": 180000}


@pytest.mark.parametrize("register, portal, stamp, expected", [
    # ₹1 unpaid after 180 days must not hide that GSTR-2B has a tenth of the tax, or the tax under other heads.
    (row(day="20-05-2026", unpaid=1), inv("N-1", 180, day="20-05-2026"), "Unpaid too long", {"risk": 162002, "safe": 17998}),
    (row(day="20-05-2026", unpaid=1), inv("N-1", 0, cgst=900, sgst=900, day="20-05-2026"), "Unpaid too long", {"risk": 180000}),
    (row(day="20-05-2026", unpaid=-5000), inv("N-1", day="20-05-2026"), "Safe to claim", {"safe": 180000}),     # an advance
    (row("FS-22", day="20-05-2026", unpaid=1), inv("FS/2026/22", day="20-05-2026"), "Unpaid too long", {"risk": 180000}),   # a likely match
    (row(), inv("N-1", 0, cgst=500, sgst=500), "Tax differs", {"risk": 180000}),      # IGST is no credit for CGST
    (row(day="05-11-2025"), inv("N-1"), "Another year", {"check": 180000}),           # numbers start again in April
    (row(day="05-01-2027"), inv("N-1", day="05-01-2027"), "Date is ahead", {"check": 180000}),
    (row(day="05-11-9999"), inv("N-1", day="05-11-9999"), "Date is ahead", {"check": 180000}),
    (row(), inv("N-1", itcavl="T"), "Can't be read", {"check": 180000}),
    (row(), inv("N-1", itcavl=None), "Not marked", {"check": 180000}),
])
def test_more_credit_that_is_not_safe(register, portal, stamp, expected):
    res = check([register], [portal])
    assert only(res).stamp == stamp and sums(res) == expected, only(res).why


def test_reverse_charge_credit_the_portal_does_not_give():
    line = only(check([row(rcm="Yes")], [inv("N-1", rev="Y", itcavl="N", rsn="C")]))
    assert line.stamp == "Reverse charge" and "don't take it" in line.next


def cn(number="CN-1", tax=360, **kw):
    return {"ctin": A, "x": {"ntnum": number, "typ": "C", "dt": "25-11-2026", "txval": 2000, "igst": tax, "rev": "N", "itcavl": "Y", **kw}}


@pytest.mark.parametrize("kind", ["Invoice", "Debit note", ""])
def test_a_row_with_tax_below_zero_brings_the_credit_down(kind):
    assert sums(check([row(), row("RET-1", -360, kind=kind, value=-2000)], [inv("N-1")])) == {"safe": 144000}


def test_a_credit_note_that_cannot_be_read_still_counts():
    unread = row("CN-1", "3x", kind="Credit note", value=2000)
    assert sums(check([row(), unread], [inv("N-1")], [cn()])) == {"risk": 36000, "safe": 144000}
    alone = check([row(), unread], [inv("N-1")])
    assert "Can't be read" in {ln.stamp for ln in alone.lines} and alone.headline.startswith("1 line needs a second look")
    # Last year's credit note with the same number is another one.
    old = row("CN-1", 360, kind="Credit note", value=2000, day="25-11-2025")
    assert "Credit note missed" in {ln.stamp for ln in check([row(), old], [inv("N-1")], [cn()]).lines}


def test_a_credit_note_entered_twice_is_not_counted_three_times():
    twice = [row("CN-1", 360, kind="Credit note", value=2000)] * 2
    assert sums(check([row(), *twice], [inv("N-1")], [cn()])) == {"safe": 108000}


def test_a_note_of_no_clear_type_is_never_taken_for_a_debit_note():
    assert sums(check([row()], [inv("N-1")], [cn(typ="R", nttyp="C")])) == {"risk": 36000, "safe": 144000}
    with pytest.raises(Problem, match="CN-1 has the type"):
        check([row()], [inv("N-1")], [cn(typ=None)])


def test_an_invoice_entered_twice_with_another_date_is_not_blamed_on_the_supplier():
    res = check([row(), row(day="15-11-2026")], [inv("N-1")])
    assert sorted(ln.stamp for ln in res.lines) == ["Entered twice", "Safe to claim"] and not res.letters


def test_a_long_month_with_equal_amounts_is_read_in_time():
    n = 3000
    start = time.perf_counter()
    res = check([row(f"N-{i}") for i in range(n)], [inv(f"M/{i}/X") for i in range(n)], b2ba=[inv(f"M/{i}/X") for i in range(n)])
    assert len(res.lines) == 2 * n and time.perf_counter() - start < 15     # 50 seconds and more when each was compared with all


def test_json_with_a_mark_in_front_and_json_that_never_ends():
    portal = b'\xef\xbb\xbf\n{"data": {"docdata": {"b2b": []}}}'
    files = {"register": Upload("r.csv", f"{REGISTER}\n{row()}".encode())}
    assert only(run_check(CHECK, {**files, "gstr2b": Upload("2b.json", portal)}, TODAY)).stamp == "Not in GSTR-2B"
    with pytest.raises(Problem, match="not a GSTR-2B"):
        run_check(CHECK, {**files, "gstr2b": Upload("2b.json", b"[" * 200_000)}, TODAY)


@pytest.mark.parametrize("change", ["no sheet", "heading", "amended"])
def test_credit_notes_that_were_not_read_are_said_up_front(change):
    wb = openpyxl.load_workbook(SAMPLES / "gstr2b" / "gstr2b_november.xlsx")
    notes = wb["B2B-CDNR"]
    if change == "no sheet":
        del wb["B2B-CDNR"]
    elif change == "heading":
        notes["C6"] = "Note no."
    else:
        wb.copy_worksheet(notes).title = "B2B-CDNRA"
    out = io.BytesIO()
    wb.save(out)
    register = f"{REGISTER}\nNamuna,27ZZZCN1001A1ZP,NR/1160,05-11-2026,120000,0,10800,10800,,No,0"
    res = run_check(CHECK, {"gstr2b": Upload("2b.xlsx", out.getvalue()), "register": Upload("r.csv", register.encode())}, TODAY)
    assert "wasn't read, so less may be safe" in res.summary and "All" not in res.headline and res.tone != "good"


def test_the_portals_workbook_and_sheets_it_does_not_read():
    path = SAMPLES / "gstr2b" / "gstr2b_november.xlsx"
    wb = openpyxl.load_workbook(path)
    extra = wb.create_sheet("IMPG")
    for n in range(8):
        extra.append([f"row {n}"])
    out = io.BytesIO()
    wb.save(out)
    files = {**CHECK.samples(), "gstr2b": Upload("2b.xlsx", out.getvalue())}
    res = run_check(CHECK, files, TODAY)
    assert "for November" in res.summary and any("Sheet 'IMPG'" in t for t in res.not_checked)
    with pytest.raises(Problem, match="no sheet called B2B"):
        del wb["B2B"]
        out = io.BytesIO()
        wb.save(out)
        run_check(CHECK, {**files, "gstr2b": Upload("2b.xlsx", out.getvalue())}, TODAY)
    with pytest.raises(Problem, match="not a GSTR-2B"):
        run_check(CHECK, {**files, "gstr2b": Upload("2b.json", b'{"data": {}}')}, TODAY)


def test_the_sample_story_adds_up():
    res = run_check(CHECK, None)
    assert res.headline == "₹96,300 of ₹1,73,970 GST credit is at risk"
    s = sums(res)
    assert s["risk"] + s["check"] + s["safe"] == 17397000    # every rupee of tax in the register, reverse charge aside
    assert [m.to for m in res.letters] == ["Misaal Warehousing Pvt Ltd", "Dikhava Tyres and Spares", "Udaharan Carriers"]
    assert "MW/26-27/081" in res.letters[0].body and "₹45,000" in res.letters[0].subject
