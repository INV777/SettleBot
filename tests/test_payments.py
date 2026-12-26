"""Approvals and exactly-once settlement, against the fake provider (tests only)."""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

import main as cli
from settlebot import approvals, billing, payments, rechecks
from settlebot.config import load_config
from settlebot.payments import FakeProvider, receipt_for, settle
from settlebot.report import (
    OUTCOME_WORDS,
    about_test_charges,
    build_report,
    decisions_text,
    line_outcomes,
    payments_to_resume,
    print_report,
    run_header,
    settlement_text,
)
from settlebot.runner import Runner, settle_run
from settlebot.store import Store

ROOT = Path(__file__).resolve().parents[1]
INVOICES = ROOT / "tests" / "fixtures" / "invoices_sample.json"
BANK_LINES = ROOT / "tests" / "fixtures" / "pdf_example_bank_lines.json"   # 1, 2 verified; 3 duplicate of 2; 4 unknown


@pytest.fixture
def env(tmp_path):
    cfg = load_config(ROOT / "config.yaml")
    store = Store(tmp_path / "s.db")
    runner = Runner(store, cfg, "p1", INVOICES, {"sources": ["fake"], "no_llm": True, "out_dir": str(tmp_path / "o")})
    runner.run()
    provider = FakeProvider(tmp_path / "remote.db")
    key = store.one("SELECT item_key FROM items WHERE run_id='p1' AND line_no=1")["item_key"]  # ty: ignore[not-subscriptable]
    return cfg, store, runner, provider, key


def orders(provider):
    return provider.conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0]


def test_nothing_is_paid_without_approval(env):
    cfg, store, runner, provider, key = env
    counts = settle_run(runner, provider)
    assert counts["paid"] == 0 and counts["waiting"] >= 1 and orders(provider) == 0


def test_approved_invoice_is_paid_once(env):
    cfg, store, runner, provider, key = env
    approvals.record(store, "p1", key, "PAY", "asha", True)
    settle_run(runner, provider)
    settle_run(runner, provider)  # second run changes nothing
    assert orders(provider) == 1
    assert len(receipt_for(cfg, key)) <= 40


def test_crash_after_order_created_adopts_it(env):
    cfg, store, runner, provider, key = env
    approvals.record(store, "p1", key, "PAY", "asha", True)
    # The order reached the provider, then the process died before recording it.
    provider.create(receipt_for(cfg, key), 4800000, {})
    with store.tx() as c:
        c.execute("INSERT INTO payments (run_id, item_key, receipt, status, provider, amount_paise, created_at,"
                  " updated_at) VALUES ('p1', ?, ?, 'IN_FLIGHT', 'fake', 4800000, 'x', 'x')",
                  (key, receipt_for(cfg, key)))
    row = settle(store, runner.ledger, provider, cfg, "p1", key, 4800000, {})
    assert row["status"] == "CREATED" and orders(provider) == 1  # ty: ignore[not-subscriptable]
    assert store.one("SELECT COUNT(*) AS n FROM ledger WHERE op='adopt_existing_order'")["n"] == 1


def _second_run(store, cfg, tmp_path, run_id="p2"):
    """Another run of the same invoice file, in the same database: the same lines, so the same item keys."""
    second = Runner(store, cfg, run_id, INVOICES, {"sources": ["fake"], "no_llm": True, "out_dir": str(tmp_path / "o")})
    second.run()
    return second


def _started(store, cfg, run_id, key):
    """A payment recorded as started (IN_FLIGHT) and not confirmed: its worker died, or is still going."""
    with store.tx() as c:
        c.execute("INSERT INTO payments (run_id, item_key, receipt, status, provider, amount_paise, created_at,"
                  " updated_at) VALUES (?, ?, ?, 'IN_FLIGHT', 'fake', 4800000, 'x', 'x')",
                  (run_id, key, receipt_for(cfg, key)))


def _with_prefix(cfg, prefix):
    return {**cfg, "payments": {**cfg.get("payments", {}), "receipt_prefix": prefix}}


def _count(store, sql, *params):
    return store.one(sql, params)["n"]


def test_a_second_run_of_the_same_file_never_pays_a_line_the_first_run_paid(env, tmp_path):
    """Paying the same invoice file in a second run crashed with `TypeError` in settle (`dict(None)`): a receipt
    depends only on the file and the line, so the unique receipt dropped the second run's payment row, the provider
    lookup found the first run's order, and there was no row of the second run's to record it in. Nothing was paid
    twice, but the console's "Pay approved invoices" crashed on any re-run of the invoice sample. Now the second run
    never pays or adopts the line, asks no one to approve it, and says it was paid in the first run."""
    cfg, store, runner, provider, key = env
    approvals.record(store, "p1", key, "PAY", "asha", True)
    assert settle_run(runner, provider)["paid"] == 1
    second = _second_run(store, cfg, tmp_path)
    assert store.one("SELECT item_key FROM items WHERE run_id='p2' AND line_no=1")["item_key"] == key

    # Nobody is asked to approve paying it again, at the terminal or in the console.
    assert 1 not in {p["item"]["line_no"] for p in approvals.pending_actions(store, cfg, "p2")}
    assert 3 in {p["item"]["line_no"] for p in approvals.pending_actions(store, cfg, "p2")}  # its duplicate still asks
    # An approval recorded in the second run anyway (how it crashed: approve there, then pay) changes nothing.
    approvals.record(store, "p2", key, "PAY", "ravi", True)
    counts = settle_run(second, provider)
    assert counts["paid_elsewhere"] == 1 and counts["paid"] == 0 and counts["held"] == 0 and counts["waiting"] == 1
    assert orders(provider) == 1
    assert _count(store, "SELECT COUNT(*) AS n FROM payments WHERE run_id='p2'") == 0
    assert _count(store, "SELECT COUNT(*) AS n FROM ledger WHERE run_id='p2' AND step='pay'") == 0  # nothing even asked
    first = dict(store.one("SELECT * FROM payments WHERE run_id='p1'"))
    assert settle(store, second.ledger, provider, cfg, "p2", key, 4800000, {}) == first
    assert settle(store, second.ledger, provider, cfg, "p2", key, 4800000, {}, may_create=False) == first
    assert orders(provider) == 1 and _count(store, "SELECT COUNT(*) AS n FROM payments") == 1

    # Everything says where it was paid, and the first run is unchanged.
    assert line_outcomes(store, cfg, "p2", store.items("p2"))[1] == ("paid_elsewhere", None)
    assert line_outcomes(store, cfg, "p1", store.items("p1"))[1] == ("paid", None)
    rows = {r["line"]: r for r in build_report(store, "p2")["lines"]}
    assert rows[1]["payment"] is None and rows[1]["paid_in"] == {
        "run_id": "p1", "status": "CREATED", "provider": "fake", "provider_id": first["provider_id"],
        "receipt": receipt_for(cfg, key)}
    assert all(r["paid_in"] is None for n, r in rows.items() if n != 1)
    assert all(r["paid_in"] is None for r in build_report(store, "p1")["lines"])
    # Charged once, by the run that paid it.
    assert billing.meter(store, cfg, "p2") == 0 and billing.meter(store, cfg, "p1") == 1
    assert billing.summary(store, "p2")["paid_in_other_runs"] == 1
    assert billing.summary(store, "p2")["not_charged_yet"] == 0
    assert billing.summary(store, "p1")["paid_in_other_runs"] == 0


def test_a_line_another_run_started_paying_is_left_to_that_run(env, tmp_path):
    """A payment the first run started, and a crash cut off before the provider answered, is finished by that run
    (which asks the provider first), never by a second run of the same file: not even under a changed receipt prefix,
    which made a new receipt, so the unique receipt didn't stop it and the second run placed a second order."""
    cfg, store, runner, provider, key = env
    approvals.record(store, "p1", key, "PAY", "asha", True)
    _started(store, cfg, "p1", key)
    second = _second_run(store, cfg, tmp_path)
    approvals.record(store, "p2", key, "PAY", "ravi", True)
    new_prefix = _with_prefix(cfg, "sb2_")
    assert receipt_for(new_prefix, key) != receipt_for(cfg, key)
    row = settle(store, second.ledger, provider, new_prefix, "p2", key, 4800000, {})
    assert row is not None and row["run_id"] == "p1"
    # Started, not paid: it says "being paid" and "paying", never "paid", until the first run confirms it.
    counts = settle_run(second, provider)
    assert counts["paying_elsewhere"] == 1 and counts["paid_elsewhere"] == 0 and orders(provider) == 0
    assert settlement_text(counts) == ("After settling: 1 invoice being paid in another run, "
                                       "1 waiting for approval.")
    assert line_outcomes(store, cfg, "p2", store.items("p2"))[1] == ("paying", None)
    assert build_report(store, "p2")["lines"][0]["paid_in"]["status"] == "IN_FLIGHT"
    # The second run has nothing to resume; the first run finishes its own payment, once.
    assert payments_to_resume(store, cfg, "p2") == [] and payments_to_resume(store, cfg, "p1") == [1]
    assert settle_run(runner, provider)["paid"] == 1 and orders(provider) == 1
    assert settle_run(second, provider)["paid_elsewhere"] == 1 and orders(provider) == 1
    assert line_outcomes(store, cfg, "p2", store.items("p2"))[1] == ("paid_elsewhere", None)


def test_two_runs_paying_the_same_line_at_once_send_it_once(env, tmp_path, monkeypatch):
    """Two workers paying the same line of the same file in two runs at the same moment: the second run's first check
    finds no payment, then the first run records its payment as started, under another receipt prefix, so the unique
    receipt wouldn't drop the second run's insert. The second run checks again inside the transaction that would
    record its own payment, sends nothing, and leaves the payment to the first."""
    cfg, store, runner, provider, key = env
    second = _second_run(store, cfg, tmp_path)
    check = payments.paid_in_another_run

    def first_run_starts_paying_now(*args):  # finds nothing, as the check did a moment before the first run's insert
        _started(store, _with_prefix(cfg, "sb2_"), "p1", key)
        monkeypatch.setattr(payments, "paid_in_another_run", check)

    monkeypatch.setattr(payments, "paid_in_another_run", first_run_starts_paying_now)
    row = settle(store, second.ledger, provider, cfg, "p2", key, 4800000, {})
    assert row is not None and row["run_id"] == "p1" and row["status"] == "IN_FLIGHT"
    assert orders(provider) == 0 and _count(store, "SELECT COUNT(*) AS n FROM payments WHERE run_id='p2'") == 0
    assert _count(store, "SELECT COUNT(*) AS n FROM ledger WHERE run_id='p2' AND step='pay'") == 0


def test_a_started_payment_is_looked_up_by_the_receipt_it_was_started_with(env):
    """A run resumed after a crash made the receipt from the config of the day, so after a change of receipt prefix
    it looked for an order the provider had never seen, and placed a second one beside the order it had placed before
    the crash. It now looks up the receipt it recorded when it started paying."""
    cfg, store, runner, provider, key = env
    approvals.record(store, "p1", key, "PAY", "asha", True)
    _started(store, cfg, "p1", key)
    provider.create(receipt_for(cfg, key), 4800000, {})    # the order reached the provider, then the worker died
    row = settle(store, runner.ledger, provider, _with_prefix(cfg, "sb2_"), "p1", key, 4800000, {})
    assert row["status"] == "CREATED" and row["receipt"] == receipt_for(cfg, key) and orders(provider) == 1  # ty: ignore[not-subscriptable]


def _orders_seen(store):
    return [r["orders"] for r in store.q("SELECT orders FROM order_checks")]


def _razorpay_like(provider):
    """Takes a second order with the same receipt, as Razorpay does. The fake provider's own table refuses one."""
    provider.conn.execute("DROP TABLE orders")
    provider.conn.execute("CREATE TABLE orders (id TEXT, receipt TEXT, amount INTEGER, notes TEXT, created_at TEXT)")


def test_a_second_order_at_the_provider_is_reported(env, capsys):
    cfg, store, runner, provider, key = env
    approvals.record(store, "p1", key, "PAY", "asha", True)
    _razorpay_like(provider)
    settle_run(runner, provider)
    assert orders(provider) == 1 and _orders_seen(store) == [1]
    # The provider's list was behind: it now shows an earlier order that a restarted payment didn't find.
    provider.create(receipt_for(cfg, key), 4800000, {})
    settle_run(runner, provider)
    report = build_report(store, "p1")
    assert report["lines"][0]["payment"]["orders"] == 2
    print_report(report, line_outcomes(store, cfg, "p1", store.items("p1")))
    assert "[PROBLEM: 2 orders at the provider for this one payment]" in capsys.readouterr().out
    # Once seen, a second order is never forgotten because a later answer is shorter.
    provider.conn.execute("DELETE FROM orders WHERE rowid = 2")
    settle_run(runner, provider)
    assert _orders_seen(store) == [2]


def test_a_count_made_long_after_paying_is_final(env):
    cfg, store, runner, provider, key = env
    approvals.record(store, "p1", key, "PAY", "asha", True)
    settle_run(runner, provider)
    store.conn.execute("UPDATE payments SET updated_at='2026-01-01T00:00:00Z'")
    for _ in range(2):
        settle_run(runner, provider)
    assert _count(store, "SELECT COUNT(*) AS n FROM ledger WHERE op='count_orders'") == 1


@pytest.mark.parametrize("answer", [payments.PaymentError("HTTP 500"), TypeError("'NoneType' is not iterable"), 0])
def test_a_count_that_gives_no_answer_never_undoes_the_payment_and_is_made_again(env, monkeypatch, capsys, answer):
    cfg, store, runner, provider, key = env
    approvals.record(store, "p1", key, "PAY", "asha", True)

    def no_answer(receipt):
        if isinstance(answer, Exception):
            raise answer
        return answer                      # the provider's list doesn't show the new order yet

    with monkeypatch.context() as m:
        m.setattr(provider, "order_count", no_answer)
        assert settle_run(runner, provider)["paid"] == 1
    report = build_report(store, "p1")
    assert report["lines"][0]["payment"]["orders"] is None and _orders_seen(store) == []
    print_report(report, line_outcomes(store, cfg, "p1", store.items("p1")))
    assert "[not checked for a second order yet]" in capsys.readouterr().out
    assert settle_run(runner, provider)["paid"] == 1       # the next payment run counts it, and pays nothing more
    assert _orders_seen(store) == [1] and orders(provider) == 1


def test_razorpay_orders_are_counted_by_exact_receipt(monkeypatch):
    monkeypatch.setenv("RAZORPAY_KEY_ID", "rzp_test_x")
    monkeypatch.setenv("RAZORPAY_KEY_SECRET", "not-a-real-secret")
    rp, asked = payments.RazorpayOrders({}), []

    def answer(method, path, **kw):
        asked.append((method, path, kw["params"]["receipt"]))
        return {"items": [{"receipt": "sb_1"}, {"receipt": "sb_12"}, {"receipt": "sb_1"}]}

    monkeypatch.setattr(rp, "_req", answer)
    assert rp.order_count("sb_1") == 2 and asked == [("GET", "/orders", "sb_1")]


def test_two_approvers_above_threshold(env):
    cfg, store, runner, provider, key = env
    cfg["approvals"]["rules"].append({"action": "PAY", "min_amount_inr": 40000, "approvers": 2})
    approvals.record(store, "p1", key, "PAY", "asha", True)
    assert settle_run(runner, provider)["paid"] == 0
    approvals.record(store, "p1", key, "PAY", "asha", True)  # same person twice doesn't count
    assert settle_run(runner, provider)["paid"] == 0
    approvals.record(store, "p1", key, "PAY", "ravi", True)
    assert settle_run(runner, provider)["paid"] == 1 and orders(provider) == 1


def test_one_person_is_not_two_approvers(env):
    """Names were compared letter for letter, so Asha approving again as "asha" made up the two approvers a large
    payment needs."""
    cfg, store, runner, provider, key = env
    cfg["approvals"] = {"rules": [{"action": "PAY", "min_amount_inr": 0, "approvers": 2}]}
    for name in ("Asha Rao", "asha rao", " Asha  RAO ", "Asha\u200b Rao"):
        approvals.record(store, "p1", key, "PAY", name, True)
    assert approvals.state(store, cfg, "p1", key, "PAY", 48000)[0] == "PENDING"
    settle_run(runner, provider)
    assert orders(provider) == 0
    # Nor are they asked again: the card waits for somebody else.
    asked = []
    settle_run(runner, provider, ask=lambda card: asked.append(card), approver="ASHA RAO")
    assert not any(card.startswith("=" * 72 + "\nPAY") for card in asked)
    approvals.record(store, "p1", key, "PAY", "Ravi", True)
    assert settle_run(runner, provider)["paid"] == 1 and orders(provider) == 1


def test_a_blank_name_is_nobody(env):
    cfg, store, runner, provider, key = env
    for name in ("", "  ", "\u200b"):
        with pytest.raises(ValueError, match="name of the person"):
            approvals.record(store, "p1", key, "PAY", name, True)
    with pytest.raises(SystemExit):
        cli.main(["approve", "--run-id", "p1", "--approver", " "])
    assert approvals.approved_by([{"approver": " ", "decision": "APPROVE"}]) == set()     # one stored before this check


def _paid_on_two_spellings(env, crashed):
    """A payment from before names were compared as people: Asha and asha were enough for it."""
    cfg, store, runner, provider, key = env
    cfg["approvals"] = {"rules": [{"action": "PAY", "min_amount_inr": 0, "approvers": 2}]}
    for name in ("Asha", "asha"):
        approvals.record(store, "p1", key, "PAY", name, True)
    provider.create(receipt_for(cfg, key), 4800000, {})
    _started(store, cfg, "p1", key)
    if not crashed:
        store.conn.execute("UPDATE payments SET status='CREATED'")
    return cfg, store, runner, provider, key


def test_a_payment_made_on_one_persons_two_spellings_is_not_asked_about_again(env):
    cfg, store, runner, provider, key = _paid_on_two_spellings(env, crashed=False)
    assert not any(p["action"] == "PAY" for p in approvals.pending_actions(store, cfg, "p1"))
    assert settle_run(runner, provider)["paid"] == 1 and orders(provider) == 1


def test_a_payment_a_crash_cut_off_is_still_recorded_but_never_sent_anew(env):
    cfg, store, runner, provider, key = _paid_on_two_spellings(env, crashed=True)
    assert settle_run(runner, provider)["paid"] == 1 and orders(provider) == 1          # found there and adopted
    store.conn.execute("UPDATE payments SET status='IN_FLIGHT'")
    provider.conn.execute("DELETE FROM orders")
    assert settle_run(runner, provider)["paid"] == 0 and orders(provider) == 0          # not there: a second person decides
    approvals.record(store, "p1", key, "PAY", "Ravi", True)
    assert settle_run(runner, provider)["paid"] == 1 and orders(provider) == 1


def test_rejection_blocks_payment(env):
    cfg, store, runner, provider, key = env
    approvals.record(store, "p1", key, "PAY", "asha", False, "wrong PO")
    assert settle_run(runner, provider)["rejected"] == 1 and orders(provider) == 0


def test_fraud_hold_is_never_payable(env):
    cfg, store, runner, provider, key = env
    pending = {p["item"]["line_no"]: p["action"] for p in approvals.pending_actions(store, cfg, "p1")}
    assert 2 not in pending            # HELD_FRAUD offers no PAY action at all
    assert pending.get(3) == "RELEASE_HOLD"


def test_a_released_duplicate_says_where_it_was_posted(env, capsys):
    """Settling a released duplicate posts it under the payee and account of the line it repeats, but the report
    gave such a line no payee or account (checking never names one for a duplicate): the console showed "–" on a
    line posted to the books, and the terminal still read "possible duplicate of line 1" after the release. Each
    report row now says where the line is in the books."""
    cfg, store, runner, provider, key = env
    dup = store.one("SELECT item_key FROM items WHERE run_id='p1' AND line_no=3")["item_key"]
    rows = {r["line"]: r for r in build_report(store, "p1")["lines"]}
    assert rows[3]["status"] == "HELD_DUPLICATE" and rows[3]["related_line"] == 1
    assert rows[3]["posted_to"] is None                                  # held: not in the books yet
    assert rows[1]["posted_to"] == {"payee": "VRL Logistics Limited", "account": "5110 Freight and carriage"}
    assert rows[1]["posted_to"] == {"payee": rows[1]["payee"], "account": rows[1]["account"]}
    assert all(r["posted_to"] is None for r in rows.values() if not r["posted_entry"])

    approvals.record(store, "p1", dup, "RELEASE_HOLD", "asha", True)
    assert settle_run(runner, provider)["released"] == 1
    report = build_report(store, "p1")
    rows = {r["line"]: r for r in report["lines"]}
    assert rows[3]["payee"] is None and rows[3]["account"] is None       # the verdict from checking is unchanged
    assert rows[3]["posted_to"] == {"payee": "VRL Logistics Limited", "account": "5110 Freight and carriage"}
    journal = store.one("SELECT payee, account_code, account_name FROM journal WHERE item_key=?", (dup,))
    assert rows[3]["posted_to"] == {"payee": journal["payee"],
                                    "account": f"{journal['account_code']} {journal['account_name']}"}

    print_report(report, line_outcomes(store, cfg, "p1", store.items("p1")))
    printed = _report_lines(capsys.readouterr().out)[3]  # line 3's row (the header may start with a count of 3, too)
    assert "released, posted to line 1's payee and account" in printed and "possible duplicate" not in printed


def test_the_terminal_release_card_says_where_the_release_posts(env, tmp_path):
    """The terminal's approval card for a release showed "Payee: -", an empty Account and, on an invoice, "Pay to:
    account ...", though settling posts a release under the payee and account of the line it repeats, only when that
    line was verified, and never pays it. The card now says which before anyone answers, and settling does just that."""
    cfg, store, _, provider, _ = env
    # The invoice sample plus a second copy of line 4 (an unknown vendor, never verified): line 3 repeats line 1, which
    # is verified, and line 7 repeats line 4.
    batch = tmp_path / "invoices_plus.json"
    sample = json.loads(INVOICES.read_text(encoding="utf-8"))
    batch.write_text(json.dumps([*sample, sample[3]]), encoding="utf-8")
    runner = Runner(store, cfg, "p2", batch, {"sources": ["fake"], "no_llm": True, "out_dir": str(tmp_path / "o2")})
    runner.run()

    cards = {}

    def ask(card):  # a person at the terminal: releases both duplicates, refuses the payment
        action, _, line = card.splitlines()[1].split()[:3]
        cards[action, int(line)] = card.splitlines()
        return action == "RELEASE_HOLD", None

    counts = settle_run(runner, provider, ask=ask, approver="asha")
    assert set(cards) == {("PAY", 1), ("RELEASE_HOLD", 3), ("RELEASE_HOLD", 7)}
    assert cards["PAY", 1][2:6] == ["Descriptor : VRL Logistics",                            # unchanged
                                    "Payee      : VRL Logistics Limited",
                                    "Account    : 5110 Freight and carriage",
                                    "Pay to     : account XXXXXXXXXX0001, IFSC HDFC0000123"]

    release = cards["RELEASE_HOLD", 3]
    assert "Payee      : VRL Logistics Limited (same as line 1)" in release
    assert "Account    : 5110 Freight and carriage (same as line 1)" in release
    assert "If released: posted under line 1's payee and account, not paid (settling never pays a duplicate)" in release
    # The invoice's own bank details are shown as what it gives: a duplicate's are never checked, and nothing is paid.
    assert "On invoice : account XXXXXXXXXX0001, IFSC HDFC0000123 (not checked: a duplicate is never looked up)" in release
    unpostable = cards["RELEASE_HOLD", 7]
    assert "Payee      : -" in unpostable and "Account    : -" in unpostable
    assert ("If released: not posted or paid. Line 4, which this line repeats, has not been verified, so there is no "
            "payee or account to post it under") in unpostable
    assert not any(x.startswith("Pay to") for x in release + unpostable)

    # Settling did what the cards said: line 3 is in the books under line 1's payee and account, line 7 nowhere, and
    # nothing was paid (line 1's payment was refused, and a release never pays).
    assert counts["released"] == 1 and counts["paid"] == 0 and orders(provider) == 0
    journal = {r["line_no"]: r for r in store.q("SELECT line_no, payee, account_code, account_name FROM journal"
                                                 " WHERE run_id='p2'")}
    assert 7 not in journal
    assert (f"Payee      : {journal[3]['payee']} (same as line 1)" in release
            and f"Account    : {journal[3]['account_code']} {journal[3]['account_name']} (same as line 1)" in release)
    rows = {r["line"]: r for r in build_report(store, "p2")["lines"]}
    assert rows[3]["posted_to"] == {"payee": "VRL Logistics Limited", "account": "5110 Freight and carriage"}
    assert rows[7]["posted_to"] is None


def test_the_release_card_for_a_bank_line(tmp_path):
    """A bank line's release card names the payee and account it is posted under, with nothing about paying: a bank
    line is money that has already gone out."""
    cfg, store = load_config(ROOT / "config.yaml"), Store(tmp_path / "s.db")
    Runner(store, cfg, "b1", BANK_LINES, {"replay": True, "no_llm": True, "out_dir": str(tmp_path / "o")}).run()
    (p,) = [p for p in approvals.pending_actions(store, cfg, "b1") if p["action"] == "RELEASE_HOLD"]
    assert p["posts_to"] == {"payee": "Amazon Web Services EMEA SARL", "account": "6420 Cloud hosting"}
    card = approvals.decision_card(p).splitlines()
    assert card[3:6] == ["Payee      : Amazon Web Services EMEA SARL (same as line 2)",
                         "Account    : 6420 Cloud hosting (same as line 2)",
                         "If released: posted under line 2's payee and account"]
    assert all("paid" not in x for x in card if not x.startswith("Why"))


def test_unanswered_prompt_leaves_actions_pending(env):
    """End of input at the approval prompt (e.g. stdin from NUL on Windows) must never approve."""
    cfg, store, runner, provider, key = env
    counts = settle_run(runner, provider, ask=lambda card: None, approver="nobody")
    assert counts["paid"] == 0 and orders(provider) == 0
    assert approvals.pending_actions(store, cfg, "p1")


def _report_lines(out: str) -> dict[int, str]:
    """The terminal report's line rows, by line number."""
    return {int(x.split()[0]): x for x in out.splitlines() if re.match(r"\s*\d+  2026-", x)}


def test_the_terminal_report_says_what_happened_to_each_line_since_checking(tmp_path, capsys):
    """Every invoice in this run is verified, and after the payment run each one read the same in the terminal:
    VERIFIED, then its payee and account. "[paid order_...]" and "[payment held: vendor re-check]" at the end of the
    line were cut off at 60 characters (the whole note after a long payee), and a payment a person rejected, or one a
    crash cut off, showed nothing at all. Each line now ends with what happened since checking, whole, from the same
    outcome the console stamps on the line; the Status column and report.json keep the verdict from checking."""
    cfg = load_config(ROOT / "config.yaml")
    fixture = tmp_path / "status.json"
    vendors = json.loads((ROOT / "tests" / "fixtures" / "fake_vendor_status.json").read_text(encoding="utf-8"))
    fixture.write_text(json.dumps(vendors), encoding="utf-8")
    cfg["rechecks"] = {"provider": "fake", "fake_fixture": str(fixture)}
    store = Store(tmp_path / "s.db")
    rechecks.run_recheck(store, cfg)                                   # every vendor active, as on file

    def invoice(no, amount, vendor_id, description, account, ifsc, holder):
        return {"kind": "invoice", "invoice_no": no, "vendor_id": vendor_id, "date": "2026-10-05",
                "description": description, "amount_inr": amount,
                "bank_account": {"account_number": account, "ifsc": ifsc, "name": holder}}

    vrl = ("V001", "VRL Logistics", "50100123450001", "HDFC0000123", "VRL LOGISTICS LIMITED")
    batch = tmp_path / "batch.json"
    batch.write_text(json.dumps([
        invoice("A1", 48000, *vrl),                                    # 1: approved and paid
        invoice("A2", 9000, *vrl),                                     # 2: a person refuses to pay it
        invoice("T1", 12500, "V002", "TCI Express", "00020456780002", "ICIC0000020", "TCI EXPRESS LIMITED"),
        invoice("A4", 3000, *vrl),                                     # 4: approved, payment cut off by a crash
        invoice("W1", 18500, "V003", "AWS EMEA", "91201000300003", "CITI0000002",
                "AMAZON WEB SERVICES EMEA SARL"),                      # 5: paid, with a long payee and account
    ]), encoding="utf-8")
    runner = Runner(store, cfg, "t1", batch, {"sources": ["fake"], "no_llm": True, "out_dir": str(tmp_path / "o")})
    runner.run()
    keys = {it["line_no"]: it["item_key"] for it in store.items("t1")}
    assert {it["line_no"]: it["status"] for it in store.items("t1")} == dict.fromkeys(range(1, 6), "VERIFIED")
    for n in (1, 3, 4, 5):
        approvals.record(store, "t1", keys[n], "PAY", "asha", True)
    approvals.record(store, "t1", keys[2], "PAY", "ravi", False, "wrong PO")
    with store.tx() as c:  # line 4: the worker died after starting the payment, before the provider answered
        c.execute("INSERT INTO payments (run_id, item_key, receipt, status, provider, amount_paise, created_at,"
                  " updated_at) VALUES ('t1', ?, ?, 'IN_FLIGHT', 'fake', 300000, 'x', 'x')",
                  (keys[4], receipt_for(cfg, keys[4])))
    vendors["vendors"]["V002"]["status"] = "struck_off"                # line 3's vendor, after it was approved
    fixture.write_text(json.dumps(vendors), encoding="utf-8")
    rechecks.run_recheck(store, cfg)
    provider = FakeProvider(tmp_path / "remote.db")
    for n, paise in ((1, 4800000), (5, 1850000)):
        settle(store, runner.ledger, provider, cfg, "t1", keys[n], paise, {})
    payments.count_orders(store, runner.ledger, provider, "t1")   # as settle_run does after paying
    order = {r["item_key"]: r["provider_id"] for r in store.q("SELECT * FROM payments WHERE status='CREATED'")}

    capsys.readouterr()
    assert cli.main(["report", "--run-id", "t1", "--db", str(tmp_path / "s.db"), "--out", str(tmp_path / "o"),
                     "--config", str(ROOT / "config.yaml")]) == 0
    printed = _report_lines(capsys.readouterr().out)
    assert printed[1].endswith(f"VRL Logistics Limited  ->  5110 Freight and carriage  [paid {order[keys[1]]}]")
    assert printed[2].endswith("VRL Logistics Limited  ->  5110 Freight and carriage  [payment rejected by ravi]")
    assert printed[3].endswith("TCI Express Limited  ->  5110 Freight and carriage  [payment held: vendor re-check]")
    assert printed[4].endswith("VRL Logistics Limited  ->  5110 Freight and carriage  "
                               "[payment started, not confirmed yet]")
    assert printed[5].endswith(f"Amazon Web Services EMEA SARL  ->  6420 Cloud hosting  [paid {order[keys[5]]}]")
    assert all(x.split()[5] == "VERIFIED" for x in printed.values())  # the Status column: the verdict from checking

    # The same outcomes as the console's stamps, and report.json still has the verdict from checking.
    assert {n: o for n, (o, _) in line_outcomes(store, cfg, "t1", store.items("t1")).items()} == {
        1: "paid", 2: "payment_rejected", 3: "held", 4: "paying", 5: "paid"}
    report = json.loads((tmp_path / "o" / "t1" / "report.json").read_text(encoding="utf-8"))
    assert [r["status"] for r in report["lines"]] == ["VERIFIED"] * 5


def test_a_payment_run_says_what_settling_did_in_words(tmp_path, capsys, monkeypatch):
    """`run --pay` printed what settling did as a Python dict ("settlement: {'paid': 1, 'released': 0, ...}"). It
    now says it in words, and the paid invoice's line ends with its whole order id, not "[paid "."""
    monkeypatch.chdir(ROOT)                          # config.yaml is then the default config, left out of the command
    common = ["--db", str(tmp_path / "s.db"), "--out", str(tmp_path / "o"), "--config", str(ROOT / "config.yaml")]
    assert cli.main(["run", str(INVOICES), "--run-id", "w1", "--fake", *common]) == 0
    assert cli.main(["approve", "--run-id", "w1", "--line", "1", "--action", "PAY", "--yes", "--approver", "asha",
                     *common]) == 0
    capsys.readouterr()
    pay = ["--pay", "--pay-provider", "fake", "--fake-remote-db", str(tmp_path / "remote.db")]
    assert cli.main(["run", str(INVOICES), "--run-id", "w1", "--fake", *pay, *common]) == 0
    out = capsys.readouterr().out
    # Line 1 is paid; line 3, a duplicate of it, waits for a person to release it or not.
    # The command names the run's state file (without --db, approve opened state.db: "no run with id 'w1'") and the
    # folder its report goes to.
    assert ("After settling: 1 invoice paid so far, 1 waiting for approval.\n"
            f"To decide: python main.py approve --run-id w1 --db {cli._shell_word(str(tmp_path / 's.db'))} "
            f"--out {cli._shell_word(str(tmp_path / 'o'))}\n") in out and "{'paid'" not in out
    # Paying again sends nothing new, and the words don't suggest a second payment.
    assert cli.main(["run", str(INVOICES), "--run-id", "w1", "--fake", *pay, *common]) == 0
    assert "After settling: 1 invoice paid so far, 1 waiting for approval.\n" in capsys.readouterr().out
    assert FakeProvider(tmp_path / "remote.db").conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 1
    store = Store(tmp_path / "s.db")
    (order,) = [r["provider_id"] for r in store.q("SELECT provider_id FROM payments WHERE run_id='w1'")]
    printed = _report_lines(out)
    assert printed[1].endswith(f"VRL Logistics Limited  ->  5110 Freight and carriage  [paid {order}]")
    # A longer text is still cut at 60 characters, and now says so.
    assert printed[2][72:] == "blocked: Bank details on this invoice (account XXXXXXXXXX..."


@pytest.mark.parametrize("counts, text", [
    ({"paid": 0, "released": 0, "waiting": 0, "rejected": 0, "held": 0}, "After settling: nothing to pay or post."),
    ({"paid": 2, "released": 1, "waiting": 0, "rejected": 0, "held": 0},
     "After settling: 2 invoices paid so far, 1 duplicate released and posted so far."),
    ({"paid": 0, "released": 2, "waiting": 3, "rejected": 1, "held": 1},
     "After settling: 2 duplicates released and posted so far, 3 waiting for approval, 1 rejected, "
     "1 not paid (vendor on hold after a re-check)."),
    ({"paid": 1, "paid_elsewhere": 2, "waiting": 1}, "After settling: 1 invoice paid so far, 2 invoices already paid "
                                                     "in other runs, 1 waiting for approval."),
])
def test_settlement_text(counts, text):
    assert settlement_text(counts) == text


@pytest.mark.parametrize("n, of, text", [
    (1, 1, "That charge is a test charge"), (2, 2, "Both charges are test charges"),
    (5, 5, "All 5 charges are test charges"), (1, 3, "1 of the 3 charges is a test charge"),
    (2, 3, "2 of the 3 charges are test charges"),
])
def test_the_terminal_says_which_charges_are_tests_as_the_console_does(n, of, text):
    """The terminal's cost lines said "Test charges: 1 of the 1"; they now use the console's words (#28)."""
    assert about_test_charges(n, of) == text


def test_paying_the_same_file_again_in_a_new_run_at_the_terminal(tmp_path, capsys):
    """The terminal's way to the crash: pay a file in one run, then run the same file again under a new run id with
    --pay. It crashed with a traceback once the second run's line 1 was approved; now line 1 is never offered or paid
    again, and the second run says where it was paid."""
    common = ["--db", str(tmp_path / "s.db"), "--out", str(tmp_path / "o"), "--config", str(ROOT / "config.yaml")]
    pay = ["--pay", "--pay-provider", "fake", "--fake-remote-db", str(tmp_path / "remote.db")]
    assert cli.main(["run", str(INVOICES), "--run-id", "w1", "--fake", *common]) == 0
    assert cli.main(["approve", "--run-id", "w1", "--line", "1", "--action", "PAY", "--yes", "--approver", "asha",
                     *common]) == 0
    assert cli.main(["run", str(INVOICES), "--run-id", "w1", "--fake", *pay, *common]) == 0
    assert cli.main(["run", str(INVOICES), "--run-id", "w2", "--fake", *common]) == 0
    capsys.readouterr()
    assert cli.main(["approve", "--run-id", "w2", "--line", "1", "--action", "PAY", "--yes", "--approver", "ravi",
                     *common]) == 4
    assert ("nothing pending for line 1: run w1 paid it (the same line of the same file), and it is never paid again"
            in capsys.readouterr().err)
    assert cli.main(["run", str(INVOICES), "--run-id", "w2", "--fake", *pay, *common]) == 0
    out = capsys.readouterr().out
    assert "After settling: 1 invoice already paid in another run, 1 waiting for approval.\n" in out
    store = Store(tmp_path / "s.db")
    (order,) = [r["provider_id"] for r in store.q("SELECT provider_id FROM payments")]
    assert FakeProvider(tmp_path / "remote.db").conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 1
    printed = _report_lines(out)
    assert printed[1].endswith(f"VRL Logistics Limited  ->  5110 Freight and carriage  [paid in another run "
                               f"({order}); never paid again]")
    assert "w1" not in printed[1]   # the run is named in report.json only (a demo worker's log may be shown)
    assert _header(out)[1].startswith("1 paid in another run, 4 held, 1 cannot verify; 0 posted to the books")
    assert ("Not charged: 5 needed a person, never charged; 1 already paid, being paid or posted by another run, "
            "not charged here") in out
    report = json.loads((tmp_path / "o" / "w2" / "report.json").read_text(encoding="utf-8"))
    assert report["lines"][0]["status"] == "VERIFIED" and report["lines"][0]["paid_in"]["run_id"] == "w1"


def _header(out):
    """The two lines above the terminal report's table, from the last report printed."""
    lines = out.splitlines()
    top = max(i for i, x in enumerate(lines) if x.startswith("Run "))
    return lines[top], lines[top + 1]


def test_the_terminal_header_says_how_the_run_went_in_words(tmp_path, capsys):
    """The terminal report opened with a debug line, `Run w1  status=DONE  cost=INR 0.00  (0.00/line)  time=0.0s
    calls=5 (cache hits 2)`: DONE whatever was left for a person to do (here two decisions), and no count of where
    the lines ended up. It now says whether checking finished and how long it took, then counts where the lines ended
    up in the console's words, so the count moves from verified to paid once the invoice is paid."""
    common = ["--db", str(tmp_path / "s.db"), "--out", str(tmp_path / "o"), "--config", str(ROOT / "config.yaml")]
    assert cli.main(["run", str(INVOICES), "--run-id", "w1", "--fake", *common]) == 0
    first, second = _header(capsys.readouterr().out)
    assert re.fullmatch(r"Run w1: finished checking 6 lines in (under 0\.1 s|\d+\.\d s)\.", first)
    # Line 1 verified (and posted); 2, 5 and 6 held as fraud, 3 as a duplicate of 1; 4's vendor is unknown.
    assert re.fullmatch(r"1 verified, 4 held, 1 cannot verify; 1 posted to the books; INR 0\.00 spent on \d+ calls"
                        r"( \((all )?\d+ reused at no cost\))?", second), second
    assert cli.main(["approve", "--run-id", "w1", "--line", "1", "--action", "PAY", "--yes", "--approver", "asha",
                     *common]) == 0
    pay = ["--pay", "--pay-provider", "fake", "--fake-remote-db", str(tmp_path / "remote.db")]
    assert cli.main(["run", str(INVOICES), "--run-id", "w1", "--fake", *pay, *common]) == 0
    out = capsys.readouterr().out
    assert _header(out)[1].startswith("1 paid, 4 held, 1 cannot verify; 1 posted to the books; INR 0.00 spent on ")
    assert "status=" not in out and "cache hits" not in out and "time=" not in out


def _report(status, *, lines=1, elapsed=0.04, cost=0.0, calls=0, reused=0, replay=None):
    rows = [{"line": n, "posted_entry": None} for n in range(1, lines + 1)]
    return {"run_id": "r1", "status": status, "elapsed_seconds": elapsed, "lines": rows, "total_cost_inr": cost,
            "ledger_calls": calls, "cache_hits": reused, "replay": replay}


@pytest.mark.parametrize("report, outcomes, header", [
    (_report("DONE", lines=2, elapsed=12.34, cost=3.354, calls=7, reused=7),
     {1: ("verified", None), 2: ("payment_rejected", None)},
     ["Run r1: finished checking 2 lines in 12.3 s.",
      "1 verified, 1 payment rejected; 0 posted to the books; INR 3.35 spent on 7 calls (all 7 reused at no cost)"]),
    (_report("DONE", lines=2, elapsed=1.25, calls=5, reused=2), {1: ("paid", None), 2: ("released", None)},
     ["Run r1: finished checking 2 lines in 1.3 s.",  # rounded half up, as the console's toFixed rounds
      "1 paid, 1 released; 0 posted to the books; INR 0.00 spent on 5 calls (2 reused at no cost)"]),
    (_report("DONE", calls=1, reused=1, replay={"calls": 1, "credits": 1.0}), {1: ("cannot_verify", None)},
     ["Run r1: finished checking 1 line in under 0.1 s.",
      "1 cannot verify; 0 posted to the books; INR 0.00 spent (replay) on 1 call (reused at no cost)"]),
    (_report("LIMIT_REACHED", lines=3, cost=1250.5, calls=40),
     {1: ("held", None), 2: ("cannot_verify", None), 3: ("cannot_verify", None)},
     ["Run r1: stopped at a cost or time limit; the remaining lines were left unverified.",
      "1 held, 2 cannot verify; 0 posted to the books; INR 1,250.50 spent on 40 calls"]),
    (_report("RUNNING", lines=2, calls=1), {1: ("verified", None), 2: ("to_check", None)},
     ["Run r1: checking is not finished (still running, or cut off by a crash). The same run command resumes it; "
      "finished steps are skipped.",
      "1 verified, 1 still to check; 0 posted to the books; INR 0.00 spent on 1 call"]),
])
def test_run_header(report, outcomes, header):
    assert run_header(report, outcomes) == header


def test_the_terminal_counts_outcomes_in_the_consoles_words_and_order():
    """The header counts line_outcomes' outcomes as the console's list of runs and run page do (OUTCOME_WORDS in
    app.js); the two lists must not drift apart."""
    js = (ROOT / "settlebot" / "web" / "static" / "app.js").read_text(encoding="utf-8")
    block = re.search(r"const OUTCOME_WORDS = \[(.*?)\];", js, re.S)
    assert block, "OUTCOME_WORDS not found in app.js"
    assert tuple(re.findall(r'\["([^"]+)", "([^"]+)", "([^"]+)"\]', block.group(1))) == OUTCOME_WORDS


def _no_answer(prompt=""):
    raise EOFError


def test_approve_says_what_it_recorded_and_what_is_ready_to_settle(tmp_path, capsys, monkeypatch):
    """`approve` ended "0 decision(s) recorded by root. Run again with --pay to settle." whatever happened: when
    nobody answered a card, and when nothing was waiting at all. It now says what was recorded and what was left
    pending, and points to --pay only when an approved invoice or release is ready to be paid or posted."""
    common = ["--db", str(tmp_path / "s.db"), "--out", str(tmp_path / "o"), "--config", str(ROOT / "config.yaml")]
    assert cli.main(["run", str(INVOICES), "--run-id", "w1", "--fake", *common]) == 0
    approve = ["approve", "--run-id", "w1", "--approver", "asha", *common]

    monkeypatch.setattr("builtins.input", _no_answer)
    capsys.readouterr()
    assert cli.main(approve) == 0                    # two cards: pay line 1, release line 3 (a duplicate of 1)
    out = capsys.readouterr().out
    assert "No decision recorded; 2 left pending.\n" in out
    assert "Ready to settle" not in out and "--pay" not in out and "decision(s)" not in out

    monkeypatch.setattr("builtins.input", lambda prompt="": "y")
    assert cli.main(approve) == 0
    out = capsys.readouterr().out
    assert ("2 decisions recorded by asha.\nReady to settle: 1 invoice to pay, 1 release to post. To settle, repeat "
            "the run command with --pay added (the same file, --run-id and other options).\n") in out

    assert cli.main(approve) == 0                    # nothing left to decide; both still ready to settle
    assert ("Nothing in run w1 is waiting for a decision.\nReady to settle: 1 invoice to pay, 1 release to post."
            in capsys.readouterr().out)
    pay = ["--pay", "--pay-provider", "fake", "--fake-remote-db", str(tmp_path / "remote.db")]
    assert cli.main(["run", str(INVOICES), "--run-id", "w1", "--fake", *pay, *common]) == 0
    capsys.readouterr()
    assert cli.main(approve) == 0                    # paid and posted: nothing to decide, nothing ready
    out = capsys.readouterr().out
    assert "Nothing in run w1 is waiting for a decision.\n" in out and "Ready to settle" not in out

    with pytest.raises(SystemExit, match="no run with id 'nope'"):
        cli.main(["approve", "--run-id", "nope", *common])
    assert "waiting for a decision" not in capsys.readouterr().out


def test_approve_never_counts_an_answer_it_does_not_record(tmp_path, capsys, monkeypatch):
    """Above two approvers' threshold, `approve` showed asha the card she had already approved, and her second answer,
    even a rejection, was dropped (one row per approver) while it said "1 decision(s) recorded". It now skips her
    decided cards, as settle_run's cards and the console do, says the action waits for another approver, and refuses
    a --line decision she has already made instead of printing "rejected: ..." for it."""
    common = ["--db", str(tmp_path / "s.db"), "--out", str(tmp_path / "o"), "--config", str(ROOT / "config.yaml")]
    batch = tmp_path / "big.json"
    rows = json.loads(INVOICES.read_text(encoding="utf-8"))
    rows[0]["amount_inr"] = 150000                   # line 1 needs two approvers (config: from INR 1,00,000)
    batch.write_text(json.dumps(rows[:1]), encoding="utf-8")
    assert cli.main(["run", str(batch), "--run-id", "b1", "--fake", *common]) == 0
    approve = ["approve", "--run-id", "b1", "--approver", "asha", *common]
    cards = []
    monkeypatch.setattr(cli, "_ask", lambda card: cards.append(card) or (True, None))
    capsys.readouterr()
    assert cli.main(approve) == 0
    out = capsys.readouterr().out
    assert len(cards) == 1 and "1 decision recorded by asha; 1 waiting for another approver.\n" in out
    assert "Ready to settle" not in out

    assert cli.main(approve) == 0                    # asha again: no card, and nothing said to be recorded
    assert len(cards) == 1
    assert "Nothing for asha to decide; 1 waiting for another approver.\n" in capsys.readouterr().out
    assert cli.main([*approve, "--line", "1", "--action", "PAY", "--no", "--reason", "changed my mind"]) == 4
    err = capsys.readouterr().err
    assert "nothing recorded: asha has already decided line 1 PAY; it waits for another approver" in err
    store = Store(tmp_path / "s.db")
    assert [(r["approver"], r["decision"]) for r in store.q("SELECT * FROM approvals WHERE run_id='b1'")] == [
        ("asha", "APPROVE")]

    assert cli.main(["approve", "--run-id", "b1", "--approver", "ravi", "--line", "1", "--action", "PAY", "--yes",
                     *common]) == 0
    assert "Ready to settle: 1 invoice to pay." in capsys.readouterr().out


def test_approve_counts_a_payment_a_crash_cut_off_as_ready_to_settle(tmp_path, capsys, monkeypatch):
    """An approved payment that a crash cut off after it started is finished by the next --pay (which asks the provider
    first), as the console's "Resume paying" is offered for it. `approve` now says so too."""
    common = ["--db", str(tmp_path / "s.db"), "--out", str(tmp_path / "o"), "--config", str(ROOT / "config.yaml")]
    assert cli.main(["run", str(INVOICES), "--run-id", "c1", "--fake", *common]) == 0
    assert cli.main(["approve", "--run-id", "c1", "--line", "1", "--action", "PAY", "--yes", "--approver", "asha",
                     *common]) == 0
    cfg = load_config(ROOT / "config.yaml")
    store = Store(tmp_path / "s.db")
    key = store.one("SELECT item_key FROM items WHERE run_id='c1' AND line_no=1")["item_key"]  # ty: ignore[not-subscriptable]
    with store.tx() as c:                            # the worker died after starting the payment
        c.execute("INSERT INTO payments (run_id, item_key, receipt, status, provider, amount_paise, created_at,"
                  " updated_at) VALUES ('c1', ?, ?, 'IN_FLIGHT', 'fake', 4800000, 'x', 'x')",
                  (key, receipt_for(cfg, key)))
    monkeypatch.setattr("builtins.input", _no_answer)
    capsys.readouterr()
    assert cli.main(["approve", "--run-id", "c1", "--approver", "asha", *common]) == 0
    assert ("No decision recorded; 1 left pending.\nReady to settle: 1 payment to finish (started, not confirmed "
            "yet).") in capsys.readouterr().out


@pytest.mark.parametrize("recorded, left, others, text", [
    (0, 0, 0, "Nothing in run w1 is waiting for a decision."),
    (1, 0, 0, "1 decision recorded by asha."),
    (2, 1, 0, "2 decisions recorded by asha; 1 left pending."),
    (0, 2, 0, "No decision recorded; 2 left pending."),
    (1, 0, 1, "1 decision recorded by asha; 1 waiting for another approver."),
    (0, 0, 2, "Nothing for asha to decide; 2 waiting for another approver."),
    (0, 1, 1, "No decision recorded; 1 left pending; 1 waiting for another approver."),
])
def test_decisions_text(recorded, left, others, text):
    assert decisions_text("w1", "asha", recorded, left, others) == text
