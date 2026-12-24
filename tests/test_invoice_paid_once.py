"""An invoice that turns up in a second file is paid once: the run that paid it first is the only one that ever does."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from settlebot import approvals, billing
from settlebot.config import load_config
from settlebot.payments import FakeProvider, receipt_for, settle
from settlebot.report import build_report
from settlebot.runner import Runner, settle_run
from settlebot.store import Store

ROOT = Path(__file__).resolve().parents[1]
FIRST = json.loads((ROOT / "tests" / "fixtures" / "invoices_sample.json").read_text(encoding="utf-8"))[0]

GSTIN = "29AAECT4821K1Z1"      # valid, invented


@pytest.fixture
def env(tmp_path):
    cfg = load_config(ROOT / "config.yaml")
    cfg["vendor_master"] = str(ROOT / "data" / "vendor_master.json")
    store, provider = Store(tmp_path / "s.db"), FakeProvider(tmp_path / "remote.db")

    def run(run_id, lines, approve=True):
        batch = tmp_path / f"{run_id}.json"
        batch.write_text(json.dumps(lines), encoding="utf-8")
        r = Runner(store, cfg, run_id, batch, {"sources": ["fake"], "no_llm": True, "out_dir": str(tmp_path / "o")})
        r.run()
        if approve:
            for p in approvals.pending_actions(store, cfg, run_id):
                approvals.record(store, run_id, p["item"]["item_key"], p["action"], "asha", True)
        return r
    return cfg, store, provider, run


def orders(provider):
    return provider.conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0]


def invoice(**changes):
    return {**FIRST, **changes}


def test_the_same_invoice_in_a_second_file_is_not_paid_again(env):
    cfg, store, provider, run = env
    october = run("oct", [invoice()])
    assert settle_run(october, provider)["paid"] == 1
    november = run("nov", [invoice(invoice_no="VRL-90"), invoice()], approve=False)
    assert {p["item"]["line_no"] for p in approvals.pending_actions(store, cfg, "nov")} == {1}, "no card for line 2"
    keys = {it["line_no"]: it["item_key"] for it in store.items("nov")}
    approvals.record(store, "nov", keys[1], "PAY", "ravi", True)
    approvals.record(store, "nov", keys[2], "PAY", "ravi", True)   # an approval recorded anyway changes nothing
    counts = settle_run(november, provider)
    assert counts["paid"] == 1 and counts["paid_elsewhere"] == 1 and orders(provider) == 2
    lines = build_report(store, "nov")["lines"]
    assert lines[0]["paid_in"] is None and lines[1]["paid_in"]["run_id"] == "oct" and lines[1]["payment"] is None
    assert billing.summary(store, "nov")["paid_in_other_runs"] == 1


@pytest.mark.parametrize("changes, paid_again", [
    ({"invoice_no": "  " + str(FIRST["invoice_no"]).lower() + " "}, False),  # typed another way
    ({"date": "2026-10-20", "amount_inr": 47000}, False),                    # a corrected copy, dated and priced again
    ({"date": "not a date"}, False),                                         # a doubt stops it
    ({"invoice_no": "ANOTHER-1"}, True),
    ({"date": "2028-10-03"}, True),                                          # numbers may start again each year
    ({"invoice_no": 101}, True)])
def test_what_counts_as_the_same_invoice(env, changes, paid_again):
    cfg, store, provider, run = env
    settle_run(run("a", [invoice(date="2026-10-03")]), provider)
    second = run("b", [invoice(**changes)], approve=False)
    key = store.items("b")[0]["item_key"]
    row = settle(store, second.ledger, provider, cfg, "b", key, 4800000, {})
    assert row is not None and row["run_id"] == ("b" if paid_again else "a")
    assert orders(provider) == (2 if paid_again else 1)


OTHER_STATE = "27AAECT4821K1Z5"   # the same company's registration in another state
BANK = {"account_number": "99887766554433", "ifsc": "HDFC0001234"}


@pytest.mark.parametrize("a, b, same", [
    ({"vendor_id": "V901"}, {}, True),                                              # a second vendor record, same account
    ({"vendor_id": "V901", "bank_account": BANK}, {}, False),                       # another supplier's INV-101
    ({"gstin": GSTIN}, {"vendor_id": None}, True),                                  # one copy shows its GSTIN, one doesn't
    ({"gstin": GSTIN}, {"gstin": OTHER_STATE}, False),                              # two registrations number apart
    ({"invoice_no": "VRL-\u096a\u096b"}, {"invoice_no": "VRL-\u096a\u096c"}, False),   # 45 and 46 in Devanagari digits
    ({"invoice_no": "VRL-\u096a\u096b"}, {"invoice_no": "VRL-45"}, True),
    ({"invoice_no": 101}, {"invoice_no": 101.0}, True),
    ({"date": "2026-03-31"}, {"date": "2026-04-02"}, True),                         # sent again after the year ended
    ({"date": "2026-03-31"}, {"date": "2026-04-02", "amount_inr": 9000}, False),
    ({"date": "2026-03-31", "amount_inr": "48000"}, {"date": "2026-04-02", "amount_inr": 48000}, True),
    ({"date": "05/10/2024"}, {"date": "05/10/2026"}, False),                        # two years, written the Indian way
    ({"invoice_no": "TF/26-27/101"}, {"invoice_no": "TF/2627/101"}, True),          # split differently, same amount
    ({"invoice_no": "1/12"}, {"invoice_no": "11/2", "amount_inr": 9000}, False),
    ({"invoice_no": ""}, {"invoice_no": ""}, False)])
def test_which_invoices_are_one(a, b, same):
    from settlebot.same_invoice import _invoice, _same_invoice
    x, y = (_invoice(json.dumps(invoice(**{"invoice_no": "INV-101", **c}))) for c in (a, b))
    assert _same_invoice(x, y) is _same_invoice(y, x) is same


def test_every_lookup_names_the_same_payment(env):
    from settlebot.payments import paid_in_another_run, paid_in_other_runs
    cfg, store, provider, run = env
    settle_run(run("a", [invoice(), invoice(invoice_no="A-2")]), provider)
    settle_run(run("b", [invoice(invoice_no="A-3")]), provider)
    run("c", [invoice(invoice_no="A-3"), invoice(invoice_no="A-02"), invoice(invoice_no="A-4"), invoice()])
    every = paid_in_other_runs(store, "c")
    one = {it["item_key"]: paid_in_another_run(store, "c", it["item_key"]) for it in store.items("c")}
    assert every == {k: v for k, v in one.items() if v} and len(every) == 3


def test_one_gstin_and_number_is_one_invoice_with_or_without_a_vendor_id(env, tmp_path):
    cfg, store, provider, run = env
    master = json.loads((ROOT / "data" / "vendor_master.json").read_text(encoding="utf-8"))
    master["vendors"][0]["gstin"] = GSTIN
    (tmp_path / "master.json").write_text(json.dumps(master), encoding="utf-8")
    cfg["vendor_master"] = str(tmp_path / "master.json")
    settle_run(run("a", [invoice(gstin=GSTIN)]), provider)
    without_id = {k: v for k, v in invoice(gstin=GSTIN.lower(), kind="invoice").items() if k != "vendor_id"}
    second = run("b", [without_id], approve=False)
    assert store.items("b")[0]["status"] == "VERIFIED"   # found by its GSTIN
    row = settle(store, second.ledger, provider, cfg, "b", store.items("b")[0]["item_key"], 4800000, {})
    assert row is not None and row["run_id"] == "a" and orders(provider) == 1


def test_a_held_copy_keeps_its_own_reason(env):
    cfg, store, provider, run = env
    settle_run(run("a", [invoice()]), provider)
    run("b", [invoice(), invoice()])
    lines = build_report(store, "b")["lines"]
    assert lines[0]["paid_in"]["run_id"] == "a"
    assert lines[1]["status"] == "HELD_DUPLICATE" and lines[1]["paid_in"] is None


def test_a_payment_another_file_started_a_moment_ago_stops_this_one(env, monkeypatch):
    """Both runs are verified and approved before either pays; the check inside the write transaction decides."""
    from settlebot import payments
    cfg, store, provider, run = env
    run("a", [invoice()])
    second = run("b", [invoice(), invoice(invoice_no="B-2")])
    a_key, b_key = store.items("a")[0]["item_key"], store.items("b")[0]["item_key"]
    check = payments.paid_in_another_run

    def the_other_starts_now(*args):
        with store.tx() as c:
            c.execute("INSERT INTO payments (run_id, item_key, receipt, status, provider, amount_paise, created_at,"
                      " updated_at) VALUES ('a', ?, ?, 'IN_FLIGHT', 'fake', 4800000, 'x', 'x')", (a_key, receipt_for(cfg, a_key)))
        monkeypatch.setattr(payments, "paid_in_another_run", check)

    monkeypatch.setattr(payments, "paid_in_another_run", the_other_starts_now)
    row = settle(store, second.ledger, provider, cfg, "b", b_key, 4800000, {})
    assert row is not None and row["run_id"] == "a" and row["status"] == "IN_FLIGHT" and orders(provider) == 0


@pytest.mark.parametrize("first, second", [
    ("2026-27/45", "2026-27/045"), ("TF/26-27/101", "TF/26-27/0101"), ("INV 26-27/7", "inv26-27/007"),
    ("VRL-77", "\uff36\uff32\uff2c-77")])                 # the last is full-width letters
def test_one_invoice_number_typed_two_ways_is_held(env, first, second):
    cfg, store, provider, run = env
    runner = run("a", [invoice(invoice_no=first), invoice(invoice_no=second)])
    lines = build_report(store, "a")["lines"]
    assert [ln["status"] for ln in lines] == ["VERIFIED", "HELD_DUPLICATE"]
    assert "Same vendor, invoice number and amount as line 1" in lines[1]["explanation"]
    settle_run(runner, provider)
    assert orders(provider) == 1


@pytest.mark.parametrize("first, second", [("VRL-\u096d\u096d\u096e\u096e\u096f", "VRL-77889"),
                                           ("TF/26-27/88231", "TF/2627/88231"), ("2026-27/9", "202627/9")])
def test_other_spellings_across_two_files_both_ways_round(env, first, second):
    from settlebot.payments import paid_in_other_runs
    cfg, store, provider, run = env
    for n, (a, b) in enumerate([(first, second), (second, first)]):
        year = {"date": f"20{30 + 3 * n}-10-03"}
        settle_run(run(f"a{n}", [invoice(invoice_no=a, **year)]), provider)
        counts = settle_run(run(f"b{n}", [invoice(invoice_no=b, **year)]), provider)
        assert counts["paid_elsewhere"] == 1 and orders(provider) == n + 1
        assert [p["run_id"] for p in paid_in_other_runs(store, f"b{n}").values()] == [f"a{n}"]


@pytest.mark.parametrize("bank, status", [
    ("50100123450001", "HELD_FRAUD"), (["x"], "HELD_FRAUD"), (5, "HELD_FRAUD"),    # given, but not readable as details
    ({"account_number": "N/A"}, "HELD_FRAUD"), ({"ifsc": "HDFC0000060"}, "HELD_FRAUD"),
    (None, "CANNOT_VERIFY"), ({}, "CANNOT_VERIFY"), ({"account_number": " ", "ifsc": None, "name": "VRL"}, "CANNOT_VERIFY")])
def test_an_odd_or_missing_bank_account_does_not_stop_the_run_and_is_never_paid(env, bank, status):
    cfg, store, provider, run = env
    a = run("a", [invoice(vendor_id="V777", bank_account=bank), invoice(), invoice(invoice_no="N-2", bank_account=bank)])
    assert [ln["status"] for ln in build_report(store, "a")["lines"]][1:] == ["VERIFIED", status]
    approvals.record(store, "a", store.items("a")[2]["item_key"], "PAY", "asha", True)   # approved anyway
    assert settle_run(a, provider)["paid"] == 1 and orders(provider) == 1                # only the good invoice, line 2
    assert [r["line_no"] for r in store.q("SELECT line_no FROM journal")] == [2]


def test_a_missing_number_never_hides_a_stronger_reason(env, monkeypatch):
    from settlebot import runner
    cfg, store, provider, run = env

    class Bank:
        def holder(self, *args, **kwargs):
            raise AssertionError("asked")
    monkeypatch.setattr(runner, "build_account_names", lambda *args: Bank())
    with pytest.raises(AssertionError, match="asked"):   # the bank is asked whose account it is before the number counts
        run("a", [invoice(invoice_no="", kind="invoice")])


@pytest.mark.parametrize("number", [None, "", " - "])
def test_an_invoice_without_a_number_is_held(env, number):
    cfg, store, provider, run = env
    run("a", [invoice(), invoice(invoice_no=number, kind="invoice", date="2026-10-09")])
    line = build_report(store, "a")["lines"][1]
    assert line["status"] == "CANNOT_VERIFY" and "no invoice number" in " ".join(line["missing"])


def test_one_vendor_set_up_twice_without_a_gstin(env, tmp_path):
    cfg, store, provider, run = env
    master = json.loads((ROOT / "data" / "vendor_master.json").read_text(encoding="utf-8"))
    master["vendors"].append({**master["vendors"][0], "vendor_id": "V901"})
    (tmp_path / "master.json").write_text(json.dumps(master), encoding="utf-8")
    cfg["vendor_master"] = str(tmp_path / "master.json")
    runner = run("a", [invoice(), invoice(vendor_id="V901"), invoice(vendor_id="V901", invoice_no="OTHER-1")])
    lines = build_report(store, "a")["lines"]
    assert [ln["status"] for ln in lines] == ["VERIFIED", "HELD_DUPLICATE", "VERIFIED"]
    assert "Same bank account, invoice number and amount as line 1" in lines[1]["explanation"]
    settle_run(runner, provider)
    assert orders(provider) == 2


def test_the_kept_list_of_payments_is_never_out_of_date(env, tmp_path):
    """It is read once per page, so a payment by this connection or another one must be seen at once."""
    from settlebot.payments import paid_in_another_run
    cfg, store, provider, run = env
    first, second = run("a", [invoice()]), run("b", [invoice(), invoice(invoice_no="B-2")])
    key = store.items("b")[0]["item_key"]

    def seen(by):
        row = paid_in_another_run(by, "b", key)
        return row["status"] if row else None
    page = Store(tmp_path / "s.db")                       # the console's own connection
    assert seen(page) is None and seen(store) is None
    settle_run(first, provider)
    assert seen(page) == seen(store) == "CREATED"
    with page.tx() as c:
        c.execute("UPDATE payments SET status='IN_FLIGHT' WHERE run_id='a'")
        assert seen(page) == "IN_FLIGHT"       # inside the transaction too
    assert seen(store) == "IN_FLIGHT"
    page.delete_run("a")
    assert seen(store) is None
    assert second.run_id == "b"
