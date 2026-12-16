"""Approvals and exactly-once settlement, against the fake provider (tests only)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from settlebot import approvals
from settlebot.config import load_config
from settlebot.payments import FakeProvider, receipt_for, settle
from settlebot.report import build_report, print_report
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


def test_two_approvers_above_threshold(env):
    cfg, store, runner, provider, key = env
    cfg["approvals"]["rules"].append({"action": "PAY", "min_amount_inr": 40000, "approvers": 2})
    approvals.record(store, "p1", key, "PAY", "asha", True)
    assert settle_run(runner, provider)["paid"] == 0
    approvals.record(store, "p1", key, "PAY", "asha", True)  # same person twice doesn't count
    assert settle_run(runner, provider)["paid"] == 0
    approvals.record(store, "p1", key, "PAY", "ravi", True)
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

    print_report(report)
    printed = next(x for x in capsys.readouterr().out.splitlines() if x.lstrip().startswith("3 "))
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
