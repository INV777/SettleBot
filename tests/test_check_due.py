"""What to pay this week: last days to pay, interest on late payments, and cash."""
from __future__ import annotations

from datetime import date

import pytest

from settlebot.checks import all_checks, run_check
from settlebot.checks.files import Problem, Upload
from settlebot.checks.rules import load_rules

CHECK = all_checks()["due"]
HEADS = {"bills": "Vendor,Bill No,Bill date,Accepted on,Amount to pay,Status", "vendors": "Vendor,Size,Activity,Credit days,Agreed in writing",
         "cash": "Date,What,Amount"}
TODAY = date(2026, 12, 21)      # a Monday


def check(bills, vendor, cash=None, as_of=TODAY, rules=None):
    files = {"bills": bills, "vendors": [vendor], **({"cash": cash} if cash else {})}
    return run_check(CHECK, {k: Upload(f"{k}.csv", "\n".join([HEADS[k], *v]).encode()) for k, v in files.items()}, as_of, rules)


def one(vendor, billed="01-12-2026", accepted="01-12-2026", amount=100000, status="", **kw):
    (line,) = check([f"A,1,{billed},{accepted},{amount},{status}"], vendor, **kw).lines
    return line


def pay_by(line):
    return line.cells[3].value


@pytest.mark.parametrize("vendor, last, stamp", [
    ("A,Micro,Services,,No", date(2026, 12, 16), "Pay now"),                   # no agreement: 15 days
    ("A,Small,Manufacturing,30,No", date(2026, 12, 16), "Pay now"),            # terms nobody wrote down don't count
    ("A,Small,Services,30,Yes", date(2026, 12, 31), "Later"),
    ("A,Micro,Services,25,Yes", date(2026, 12, 26), "Pay this week"),
    ("A,Micro,Services,90,Yes", date(2027, 1, 15), "Later"),                   # never more than 45 days
    ("A,Medium,Services,20,Yes", date(2026, 12, 21), "Due this week"),
    ("A,Not registered,Services,15,Yes", date(2026, 12, 16), "Overdue"),
    ("A,Small,Wholesale trade,90,Yes", date(2027, 3, 1), "Later"),             # traders are outside the law
    ("A,,Services,90,Yes", date(2027, 1, 15), "Ask first"),                    # size not known: the legal date until someone asks
    ("B,Micro,Services,30,Yes", date(2026, 12, 16), "Ask first"),              # a vendor with no terms at all
])
def test_the_last_day_to_pay(vendor, last, stamp):
    line = one(vendor)
    assert (pay_by(line), line.stamp) == (last, stamp), line.why


def test_days_run_from_acceptance_or_the_bill_when_it_is_missing():
    assert pay_by(one("A,Micro,Services,,No", billed="20-11-2026", accepted="10-12-2026")) == date(2026, 12, 25)
    missing = one("A,Micro,Services,,No", billed="10-12-2026", accepted="")
    assert pay_by(missing) == date(2026, 12, 25) and "no acceptance date" in " ".join(missing.why)


def test_the_first_late_day_is_the_day_after():
    assert one("A,Micro,Services,,No", accepted="06-12-2026").stamp == "Pay this week"      # day 15 is today
    assert one("A,Micro,Services,,No", accepted="05-12-2026").stamp == "Pay now"


def simple(amount, *spans):
    """Rupees of interest for (days, bank rate) spans at three times the rate, with no compounding."""
    return round(sum(amount * 3 * rate * days / 36500 for days, rate in spans), 2)


def test_interest_follows_the_bank_rate_and_compounds_monthly():
    # Late from 1 Dec to 21 Dec: three days at 5.75% before the RBI raised it, then eighteen at 6.25%.
    line = one("A,Micro,Services,,No", billed="15-11-2026", accepted="15-11-2026")
    assert line.cells[4].value / 100 == simple(100000, (3, 5.75), (18, 6.25))
    # Late from 1 Nov: a full month is added to the amount before December's days are counted.
    line = one("A,Micro,Services,,No", billed="16-10-2026", accepted="16-10-2026")
    november = 100000 * 3 * 5.75 * 30 / 36500
    assert line.cells[4].value / 100 == pytest.approx(november + (100000 + november) * 3 * (3 * 5.75 + 18 * 6.25) / 36500, abs=0.01)


def test_a_day_with_no_bank_rate_is_not_priced():
    line = one("A,Micro,Services,,No", billed="01-10-2025", accepted="01-10-2025")
    assert line.cells[4].value is None and "isn't in the rules file" in " ".join(line.why)
    rules = {"rules": {k: dict(v) for k, v in load_rules("due").entries.items()}}
    rules["rules"]["bank_rate"]["value"] = 6.25
    with pytest.raises(Problem, match="bank_rate"):
        one("A,Micro,Services,,No", rules=rules)


def test_held_and_unreadable_bills_are_kept_out_of_the_total():
    res = check(["A,1,01-12-2026,01-12-2026,100000,On hold", "A,2,01-12-2026,01-12-2026,50000,", "A,3,soon,01-12-2026,70000,"], "A,Micro,Services,,No")
    assert {ln.cells[0].value: ln.stamp for ln in res.lines} == {"1": "On hold", "2": "Pay now", "3": "Can't be read"}
    assert res.headline.startswith("₹50,000 to pay this week")
    assert next(g for g in res.groups if g.key == "hold").beside
    with pytest.raises(Problem, match="size"):
        check(["A,1,01-12-2026,01-12-2026,100000,"], "A,Tiny,Services,,No")


def test_cash_pays_small_enterprises_first_and_says_what_is_short():
    bills = ["B,big,01-11-2026,01-11-2026,300000,", "A,law,01-12-2026,01-12-2026,100000,", "A,later,20-12-2026,20-12-2026,900000,"]
    vendors = "A,Micro,Services,,No\nB,Not registered,Services,30,Yes"
    cash = ["20-12-2026,Bank balance,150000", "24-12-2026,Customer,100000", "04-01-2027,Next month,900000"]
    res = check(bills, vendors, cash)
    assert "covers 1 of them and is ₹1,50,000 short" in res.summary
    enough = {ln.cells[0].value: dict(ln.facts).get("Cash this week") for ln in res.lines}
    assert enough == {"law": "Enough", "big": "Not enough", "later": None}
    assert "covers all of it and leaves ₹50,000" in check(bills, vendors, ["21-12-2026,Bank balance,450000"]).summary
    with pytest.raises(Problem, match="no bank balance"):
        check(bills, vendors, ["24-12-2026,Customer,100000"])


def test_every_bill_that_is_not_held_is_in_one_week():
    res = run_check(CHECK, None)
    assert res.bars and sum(b.paise for b in res.bars.bars) == sum(ln.cells[2].value for ln in res.lines if ln.group != "hold")
    assert res.headline == "₹10,10,830 to pay this week, ₹5,90,400 of it by law"
    assert "₹95,830 short" in res.summary


@pytest.mark.parametrize("vendor, name, last, stamp", [
    ("A,Micro,Manufacturing and trading,90,Yes", "A", date(2027, 1, 15), "Later"),            # a maker that also trades is covered
    ("A,Micro,Services to retail chains,,No", "A", date(2026, 12, 16), "Pay now"),
    ("A,Micro,Non-trading,,No", "A", date(2026, 12, 16), "Pay now"),
    ("A,Medium,Services,90,Yes\nA,Micro,Services,,No", "A", date(2026, 12, 16), "Pay now"),   # listed twice: the strictest row
    ("Sharma Pvt Ltd,Not registered,Services,90,Yes\nSharma & Co,Micro,Services,,No", "Sharma & Co", date(2026, 12, 16), "Pay now"),
    ("श्याम ट्रेडर्स,Not registered,Services,90,Yes\nराम उद्योग,Micro,Manufacturing,,No", "राम उद्योग", date(2026, 12, 16), "Pay now"),
    ("श्याम ट्रेडर्स,Not registered,Services,90,Yes", "राम उद्योग", date(2026, 12, 16), "Ask first"),
    ("A,Micro,Services,9999999999,Yes", "A", date(2026, 12, 16), "Pay now"),                  # days nobody could have agreed
])
def test_nothing_hides_a_legal_date(vendor, name, last, stamp):
    (line,) = check([f"{name},1,01-12-2026,01-12-2026,100000,"], vendor).lines
    assert (pay_by(line), line.stamp) == (last, stamp), line.why


def test_a_udyam_number_on_an_unregistered_vendor_is_a_question():
    files = {"bills": HEADS["bills"] + "\nA,1,01-12-2026,01-12-2026,100000,", "vendors": "Vendor,Size,Activity,Udyam number,Credit days,Agreed in writing\n"
             "A,Not registered,Services,UDYAM-XX-00-0000009,90,Yes"}
    (line,) = run_check(CHECK, {k: Upload(f"{k}.csv", v.encode()) for k, v in files.items()}, TODAY).lines
    assert line.stamp == "Ask first" and "Udyam number" in line.why[0]


def test_a_vendor_that_grew_to_medium_may_keep_the_legal_date():
    assert "three years" in " ".join(one("A,Medium,Services,90,Yes").why)


@pytest.mark.parametrize("billed, accepted", [("01-12-2026", "01-12-2027"), ("01-12-2027", "")])
def test_a_date_that_has_not_come_yet_is_not_a_late_deadline(billed, accepted):
    line = one("A,Micro,Services,,No", billed=billed, accepted=accepted)
    assert line.stamp == "Can't be read" and "hasn't come yet" in line.why[0]


@pytest.mark.parametrize("status, stamp", [
    ("Held for GST", "On hold"), ("HELD_FRAUD", "On hold"), ("Held: do not pay", "On hold"), ("Cannot verify", "On hold"), ("Under dispute", "On hold"),
    ("Rejected", "On hold"), ("Paid", "Not counted"), ("Paid on 12 Dec", "Not counted"), ("Cancelled", "Not counted"),
    ("Unpaid", "Pay now"), ("Not paid", "Pay now"), ("Part paid", "Pay now"), ("Paid in part", "Pay now"), ("Dispute resolved", "Pay now"),
    ("Not on hold", "Pay now"), ("Approved", "Pay now"), ("Objection not resolved", "On hold"), ("On hold until GST is settled", "On hold"),
    ("Paid 50%, balance pending", "Pay now"), ("Stop payment", "On hold")])
def test_held_and_paid_bills_are_never_to_pay(status, stamp):
    res = check([f"A,1,01-12-2026,01-12-2026,100000,{status}"], "A,Micro,Services,,No")
    assert res.lines[0].stamp == stamp and res.headline.startswith("₹1,00,000" if stamp == "Pay now" else "Nothing")


def test_a_bill_listed_twice_counts_once_and_a_credit_note_is_named():
    bill = "A,1,01-12-2026,01-12-2026,100000,"
    res = check([bill, bill, bill.replace("100000", "50000"), "A,CN1,05-12-2026,05-12-2026,-20000,"], "A,Micro,Services,,No")
    assert res.headline.startswith("₹1,50,000 to pay")       # the 50,000 is another part of the bill
    assert [ln.stamp for ln in res.lines].count("Not counted") == 1
    assert "credit note" in res.lines[0].why[0] and "1 row can't be read" in res.summary


def test_a_late_bill_from_last_tax_year_is_already_out_of_it():
    why = " ".join(one("A,Micro,Services,,No", billed="01-02-2027", accepted="01-02-2027", as_of=date(2027, 4, 10)).why)
    assert "31 Mar 2027" in why and "the year you pay it" in why and "2028" not in why


def test_money_goes_to_the_law_first_and_has_to_be_there_on_the_day():
    vendors = "A,Micro,Services,,No\nB,Not registered,Services,15,Yes"
    bills = ["A,law,01-12-2026,01-12-2026,100000,", "B,own,01-12-2026,01-12-2026,40000,"]
    enough = lambda res: {ln.cells[0].value: dict(ln.facts).get("Cash this week") for ln in res.lines}  # noqa: E731
    assert enough(check(bills, vendors, ["21-12-2026,Bank balance,50000"])) == {"law": "Not enough", "own": "Not enough"}
    # Money expected today is not the bank balance, and it does count.
    res = check(bills, vendors, ["20-12-2026,Bank balance,10000", "21-12-2026,Customer,60000"])
    assert "₹70,000 short" in res.summary
    # Last day 22 December, money on the 27th.
    res = check(["A,law,07-12-2026,07-12-2026,100000,"], vendors, ["21-12-2026,Bank balance,0", "27-12-2026,Customer,100000"])
    assert "₹1,00,000 due by law needs money that comes in after its last day" in res.summary


@pytest.mark.parametrize("cash, short", [
    (["20-12-2026,Bank balance,10000", "21-12-2026,Bank balance,40000"], "₹60,000"),            # the newer balance replaces the older
    (["15-12-2026,Old receipt,900000", "21-12-2026,Bank balance,40000"], "₹60,000"),           # already in the balance
    (["21-12-2026,HDFC balance,10000", "21-12-2026,ICICI balance,40000"], "₹50,000"),          # two accounts
])
def test_the_bank_balance_is_the_row_that_says_so(cash, short):
    assert f"is {short} short" in check(["A,1,01-12-2026,01-12-2026,100000,"], "A,Micro,Services,,No", cash).summary
