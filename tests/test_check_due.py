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
