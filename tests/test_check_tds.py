"""TDS on contractor bills, and the line shown before a payment is approved."""
from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest

from settlebot import approvals, tds_advice
from settlebot.checks import all_checks, run_check
from settlebot.checks.files import Upload
from settlebot.config import load_config
from settlebot.runner import Runner
from settlebot.store import Store

ROOT = Path(__file__).resolve().parents[1]
CHECK = all_checks()["tds"]
BILLS = "Contractor,Bill No,Booked on,Type of work,Value before GST,Bill total,TDS deducted"
VENDORS = "Contractor,PAN,PAN inoperative,\"10 or fewer trucks, declared\",Declaration for tax year,Lower TDS rate (%),Certificate limit,Certificate from,Certificate to"
FIRM, PERSON = "A,ZZZFU1002B,No,No,,,,,", "A,ZZZPC1012M,No,No,,,,,"


def check(bills, vendor=FIRM, as_of=date(2026, 12, 21)):
    return run_check(CHECK, {"bills": Upload("b.csv", "\n".join([BILLS, *bills]).encode()),
                             "vendors": Upload("v.csv", f"{VENDORS}\n{vendor}".encode())}, as_of)


def bill(value, no="1", day="10-12-2026", work="Freight", total=None, tds=""):
    return f"A,{no},{day},{work},{value},{total or value or 1},{tds}"


def tax(res):
    """Tax due per bill, in rupees, by bill number."""
    return {ln.cells[0].value: (ln.cells[3].value or 0) / 100 for ln in res.lines}


@pytest.mark.parametrize("vendor, value, due", [
    (FIRM, 30000, 0), (FIRM, 30001, 600.02), (PERSON, 30001, 300.01), (PERSON, 100000, 1000),
    ("A,ZZZHU1002B,No,No,,,,,", 50000, 500), ("A,ZZZCU1002B,No,No,,,,,", 50000, 1000),
    ("B,ZZZCU1002B,No,No,,,,,", 50000, 10000),       # not in the tax details at all
    ("A,,No,No,,,,,", 50000, 10000), ("A,ZZZ1,No,No,,,,,", 50000, 10000), ("A,ZZZFU1002B,Yes,No,,,,,", 50000, 10000),
    ("A,,No,No,,,,,", 20000, 0),                     # below the limits there is nothing to deduct, PAN or not
])
def test_the_rate_follows_the_pan_and_the_limit_for_one_bill(vendor, value, due):
    assert tax(check([bill(value)], vendor)) == {"1": due}


def test_the_bill_that_crosses_the_yearly_limit_carries_the_earlier_ones():
    res = check([bill(25000, str(n), f"{n:02d}-10-2026") for n in range(1, 6)], PERSON)
    assert tax(res) == {"1": 0, "2": 0, "3": 0, "4": 0, "5": 1250}      # exactly ₹1,00,000 is not above it
    more = check([bill(25000, str(n), f"{n:02d}-10-2026") for n in range(1, 7)], PERSON)
    assert tax(more)["6"] == 250                                         # and each bill after it is taxed on its own
    big = check([bill(40000, "1", "01-10-2026"), bill(20000, "2", "02-10-2026"), bill(45000, "3", "03-10-2026")], PERSON)
    assert tax(big) == {"1": 400, "2": 0, "3": 650}                      # the first was taxed already, the second wasn't
    # The order in the file doesn't matter, the dates do; and a new tax year starts from nothing.
    assert tax(check([bill(25000, str(n), f"{n:02d}-10-2026") for n in range(5, 0, -1)], PERSON))["5"] == 1250
    assert tax(check([bill(90000, "1", "31-03-2027"), bill(20000, "2", "01-04-2027")], PERSON, date(2027, 4, 2))) == {"1": 900, "2": 0}


def test_a_small_transporter_needs_this_years_declaration_a_pan_and_transport_work():
    declared = "A,ZZZFU1002B,No,Yes,2026-27,,,,"
    res = check([bill(500000)], declared)
    assert tax(res) == {"1": 0} and "Report the payment" in res.lines[0].next
    assert tax(check([bill(500000)], declared.replace("2026-27", "2026-2027"))) == {"1": 0}
    for vendor, work in ((declared.replace("2026-27", "2025-26"), "Freight"), (declared.replace("2026-27", ""), "Freight"),
                         (declared.replace("ZZZFU1002B", ""), "Freight"), (declared, "Loading labour"), (declared.replace(",No,Yes", ",Yes,Yes"), "Freight")):
        assert tax(check([bill(500000, work=work)], vendor))["1"] >= 10000, (vendor, work)


def test_a_lower_rate_certificate_holds_within_its_dates_and_limit():
    cert = "A,ZZZFU1002B,No,No,,0.5,300000,01-10-2026,31-12-2026"
    assert tax(check([bill(200000)], cert)) == {"1": 1000}
    assert tax(check([bill(200000, day="30-09-2026")], cert)) == {"1": 4000}
    assert tax(check([bill(200000, "1", "10-12-2026"), bill(200000, "2", "11-12-2026")], cert)) == {"1": 1000, "2": 4000}
    assert tax(check([bill(200000)], cert.replace(",No,No,", ",Yes,No,"))) == {"1": 40000}     # an inoperative PAN undoes it
    # The bill that crosses the yearly limit has the lower rate; the earlier, untaxed ones don't.
    crossing = check([bill(30000, "1", "01-09-2026"), bill(30000, "2", "02-09-2026"), bill(50000, "3", "01-10-2026")], cert)
    assert tax(crossing)["3"] == 250 + 1200


def test_gst_is_left_out_only_when_the_bill_shows_it():
    assert tax(check([bill(100000, total=118000)])) == {"1": 2000}
    res = check([bill("", total=118000)])
    assert tax(res) == {"1": 2360} and "doesn't show GST separately" in " ".join(res.lines[0].why)


def test_what_was_deducted_is_compared_with_what_was_due():
    res = check([bill(80000, tds=800), bill(80000, "2", "11-12-2026", tds=1600), bill(80000, "3", "12-12-2026", tds=0)])
    assert {ln.cells[0].value: ln.stamp for ln in res.lines} == {"1": "Too little", "2": "Right", "3": "Too little"}
    assert res.headline == "₹2,400 of TDS was missed"
    # Tax taken early on small bills is not asked for again when the year's limit is crossed.
    early = check([bill(28000, str(n), f"{n:02d}-10-2026", tds=280 if n < 4 else "") for n in range(1, 5)], PERSON)
    assert tax(early)["4"] == 280


def test_what_the_check_does_not_cover_is_said():
    for b in (bill(50000, work="Professional fees"), bill(50000, day="31-03-2026")):
        assert check([b]).lines[0].stamp == "Not covered"
    for b in (bill("5O000"), "A,1,10-12-2026,Freight,60000,50000,", bill(50000, day="soon")):
        res = check([b])
        assert res.lines[0].stamp == "Can't say" and any("may be higher than shown" in t for t in res.not_checked)


def test_dates_for_the_government_and_interest():
    res = check([bill(100000, day="15-10-2026"), bill(100000, "2", "20-12-2026")])
    late = next(ln for ln in res.lines if ln.cells[0].value == "1")
    facts = dict(late.facts)
    assert facts["Pay to the government by"].value == date(2026, 11, 7)
    assert facts["Interest so far, about"].value == 6000      # 1% of ₹2,000 for October, November and December
    assert [r[2].value for r in res.grids[0].rows] == [date(2026, 11, 7), date(2027, 1, 7)]
    march = check([bill(100000, day="15-03-2027")], as_of=date(2027, 3, 20))
    assert march.grids[0].rows[0][2].value == date(2027, 4, 30)


def test_the_sample_story():
    res = run_check(CHECK, None)
    assert res.headline == "Deduct ₹20,361.60 of TDS before you pay"
    assert res.counts() == {"short": 1, "now": 6, "done": 2, "none": 5, "ask": 0, "other": 1}


# ---- before a payment is approved --------------------------------------------------------------
@pytest.fixture
def run(tmp_path):
    cfg = load_config(ROOT / "config.yaml")
    cfg["vendor_master"] = str(ROOT / cfg["vendor_master"])
    cfg["vendor_tax_details"] = str(tmp_path / "tax.json")

    def go(details, lines=None):
        if details is not None:
            Path(cfg["vendor_tax_details"]).write_text(details if isinstance(details, str) else json.dumps({"vendors": details}), encoding="utf-8")
        batch = tmp_path / "batch.json"
        batch.write_text(json.dumps(lines or json.loads((ROOT / "tests/fixtures/invoices_sample.json").read_text(encoding="utf-8"))[:1]), encoding="utf-8")
        store = Store(tmp_path / f"{len(list(tmp_path.iterdir()))}.db")
        Runner(store, cfg, "r", batch, {"out_dir": str(tmp_path), "sources": ["fake"], "no_llm": True}).run()
        return approvals.pending_actions(store, cfg, "r")
    return go


def test_the_approval_says_what_to_deduct_and_that_the_full_amount_is_paid(run):
    (p,) = run([{"vendor_id": "V001", "pan": "ZZZCV0001A", "work": "Freight"}])
    assert (p["tds"]["deduct_paise"], p["tds"]["pay_paise"], p["amount_inr"]) == (96000, 4704000, 48000)
    card = approvals.decision_card(p)
    assert "TDS        : deduct ₹960 (2%), so the vendor gets ₹47,040." in card and "approving pays the full ₹48,000" in card


@pytest.mark.parametrize("details, why", [
    (None, "no tax details"), ([], "no tax details"), ("{not json", "TDS not worked out"), ('{"vendors": [{}]}', "TDS not worked out"),
    ([{"vendor_id": "V001", "pan": "ZZZCV0001A"}], "work not recorded"),
    ([{"vendor_id": "V001", "pan": "ZZZCV0001A", "work": "Freight", "billed_this_year_inr": "lots"}], "TDS not worked out")])
def test_missing_or_broken_tax_details_never_stop_an_approval(run, details, why):
    (p,) = run(details)
    said = f"{p['tds']['head']} {p['tds']['why']}"
    assert p["action"] == "PAY" and p["tds"]["deduct_paise"] is None and why.lower() in said.lower(), said
    assert "TDS        : TDS not worked out." in approvals.decision_card(p)


def test_earlier_bills_count_towards_the_year(run):
    (p,) = run([{"vendor_id": "V001", "pan": "ZZZPV0001A", "work": "Freight", "billed_this_year_inr": 70000, "without_tds_inr": 70000}])
    assert p["tds"]["deduct_paise"] == 118000       # 1% of 70,000 + 48,000
    (p,) = run([{"vendor_id": "V001", "pan": "ZZZPV0001A", "work": "Freight", "small_transporter_year": "2026-27"}])
    assert p["tds"]["deduct_paise"] == 0


def test_the_yearly_limit_starts_again_in_april(tmp_path):
    """Four bills in March and one in April: April's was told to carry 2% of all five."""
    (tmp_path / "tax.json").write_text(json.dumps({"vendors": [{"vendor_id": "V1", "pan": "ZZZCV0001A", "work": "Freight",
                                                                "billed_this_year_inr": 20000, "without_tds_inr": 20000}]}), encoding="utf-8")
    cfg = {"vendor_tax_details": str(tmp_path / "tax.json"), "vendor_master": str(ROOT / "data/vendor_master.json")}
    days = ["2027-04-02", "2027-03-20", "2027-03-21", "2027-03-22", "2027-03-23"]
    items = [{"line_no": n, "kind": "invoice", "status": "VERIFIED", "decision_json": "{}",
              "raw_json": json.dumps({"vendor_id": "V1", "amount_inr": 25000, "date": d})} for n, d in enumerate(days, 1)]
    said = tds_advice.for_run(items, cfg)
    assert [said[n]["deduct_paise"] for n in range(1, 6)] == [0, 0, 0, 0, 240000]   # 2% of the 20,000 on file and March's 1,00,000
    assert "the year's bills come to ₹25,000" in said[1]["why"] and "the ₹0 on file" in said[1]["why"]
    assert "this run and the ₹20,000 on file from before it, not bills in other runs" in said[2]["why"]


def test_two_pans_on_file_are_not_guessed_between(tmp_path):
    (tmp_path / "master.json").write_text(json.dumps({"vendors": [{"vendor_id": "V001", "legal_name": "A", "pan": "ZZZCX9999X"}]}), encoding="utf-8")
    cfg = {"vendor_tax_details": str(ROOT / "data/vendor_tax_details.json"), "vendor_master": str(tmp_path / "master.json")}
    item = {"line_no": 1, "kind": "invoice", "status": "VERIFIED", "decision_json": "{}",
            "raw_json": json.dumps({"vendor_id": "V001", "amount_inr": 48000, "date": "2026-10-05"})}
    said = tds_advice.for_run([item], cfg)[1]
    assert said["deduct_paise"] is None and said["why"].startswith("Two different PANs are on file")
