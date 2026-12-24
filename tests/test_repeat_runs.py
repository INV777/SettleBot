"""The same file run twice: each line is posted once, and a payment someone refused stays refused."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

import main as cli
from settlebot import approvals, billing, books
from settlebot.config import load_config
from settlebot.payments import FakeProvider, PaymentError
from settlebot.report import build_report, line_outcomes
from settlebot.runner import Runner, settle_run
from settlebot.store import Store

ROOT = Path(__file__).resolve().parents[1]
INVOICES = ROOT / "tests" / "fixtures" / "invoices_sample.json"                 # only line 1 is verified
BANK_LINES = ROOT / "tests" / "fixtures" / "pdf_example_bank_lines.json"        # 1, 2 verified; 3 repeats 2; 4 unknown


@pytest.fixture
def env(tmp_path):
    cfg = load_config(ROOT / "config.yaml")

    def run(store, run_id, path=BANK_LINES, **options):
        r = Runner(store, cfg, run_id, path,
                   {"sources": ["fake"], "no_llm": True, "out_dir": str(tmp_path / "o"), **options})
        r.run()
        return r
    return cfg, Store(tmp_path / "s.db"), FakeProvider(tmp_path / "remote.db"), run


def posted(store, run_id):
    return [r["line_no"] for r in store.q("SELECT line_no FROM journal WHERE run_id=? ORDER BY line_no", (run_id,))]


def key(store, run_id, line):
    return store.items(run_id)[line - 1]["item_key"]


def test_a_second_run_of_a_file_posts_and_charges_nothing_again(env):
    cfg, store, provider, run = env
    run(store, "a")
    run(store, "b")
    assert (posted(store, "a"), posted(store, "b")) == ([1, 2], [])
    lines = build_report(store, "b")["lines"]
    assert [ln["status"] for ln in lines[:2]] == ["VERIFIED", "VERIFIED"]
    assert lines[0]["posted_entry"] is None and lines[0]["posted_in"]["run_id"] == "a" and lines[0]["posted_to"]["payee"]
    assert (billing.meter(store, cfg, "a"), billing.meter(store, cfg, "b")) == (2, 0)
    assert billing.summary(store, "b")["paid_in_other_runs"] == 2


def test_a_corrected_file_is_a_new_file(env, tmp_path):
    cfg, store, provider, run = env
    run(store, "a")
    new = tmp_path / "corrected.json"
    new.write_bytes(BANK_LINES.read_bytes() + b"\n")
    run(store, "b", new)
    assert posted(store, "b") == [1, 2]


def test_a_released_duplicate_is_not_offered_or_posted_twice(env):
    cfg, store, provider, run = env
    first, second = run(store, "a"), run(store, "b")
    for r in ("a", "b"):    # both approved before either posts
        approvals.record(store, r, key(store, r, 3), "RELEASE_HOLD", "asha", True)
    assert settle_run(first, provider)["released"] == 1
    assert settle_run(second, provider)["released"] == 0
    assert (posted(store, "a"), posted(store, "b")) == ([1, 2, 3], [])
    assert line_outcomes(store, cfg, "b", store.items("b"))[3] == ("released", None)
    run(store, "c")
    assert approvals.pending_actions(store, cfg, "c") == []


def test_two_runs_that_reach_a_line_together_post_it_once(env, monkeypatch):
    """Each run looked before the other had posted. The statement that posts the line looks again."""
    cfg, store, provider, run = env
    run(store, "a")
    monkeypatch.setattr(books, "posted_in_another_run", lambda *args: None)
    run(store, "b")
    assert posted(store, "b") == []


def test_a_practice_run_does_not_keep_a_line_out_of_the_books(env):
    """Trying a file on recorded or fixture data first must not stop the live run from posting it."""
    cfg, store, provider, run = env
    run(store, "practice")
    run(store, "live")
    with store.tx() as c:   # as if "live" had asked live sources and got there on its own
        c.execute("DELETE FROM journal")
        c.execute("UPDATE ledger SET provider='crustdata' WHERE run_id='live'")
    row = {"line_no": 1, "date": "2026-10-01", "account_code": "1", "account_name": "A", "payee": "P",
           "amount_paise": 100}
    k = key(store, "live", 1)

    def post(run_id):
        with store.tx() as c:
            c.execute(*books.entry(run=run_id, entry_id=run_id, key=k, **row))
    post("practice")
    assert books.posted_in_another_run(store, "live", k) is None and books.posted_in_other_runs(store, "live") == {}
    post("live")
    assert posted(store, "live") == [1]
    with store.tx() as c:
        c.execute("DELETE FROM journal WHERE run_id='practice'")
    post("practice")        # the other way round, the line is already in the books
    assert posted(store, "practice") == [] and books.posted_in_other_runs(store, "practice")[k]["run_id"] == "live"


def test_a_refused_payment_stays_refused_when_the_file_is_run_again(env):
    cfg, store, provider, run = env
    run(store, "a", INVOICES)
    approvals.record(store, "a", key(store, "a", 1), "PAY", "ravi", False, "wrong amount")
    second = run(store, "b", INVOICES)
    assert [p["item"]["line_no"] for p in approvals.pending_actions(store, cfg, "b")] == [3]      # nobody is asked again
    approvals.record(store, "b", key(store, "b", 1), "PAY", "asha", True)     # an approval recorded anyway changes nothing
    counts = settle_run(second, provider)
    assert counts["rejected"] == 1 and counts["paid"] == 0
    assert provider.conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0
    assert line_outcomes(store, cfg, "b", store.items("b"))[1] == ("payment_rejected", None)
    refusal = next(a for a in build_report(store, "b")["lines"][0]["approvals"] if a["decision"] == "REJECT")
    assert (refusal["approver"], refusal["reason"], refusal["run_id"]) == ("ravi", "wrong amount", "a")
    billing.meter(store, cfg, "b")
    assert billing.summary(store, "b")["charged_lines"] == 0


def test_a_refusal_after_the_payment_changes_nothing(env):
    cfg, store, provider, run = env
    first = run(store, "a", INVOICES)
    run(store, "b", INVOICES)
    approvals.record(store, "a", key(store, "a", 1), "PAY", "asha", True)
    assert settle_run(first, provider)["paid"] == 1
    approvals.record(store, "b", key(store, "b", 1), "PAY", "ravi", False)
    assert settle_run(first, provider)["paid"] == 1
    assert line_outcomes(store, cfg, "a", store.items("a"))[1] == ("paid", None)


def test_the_terminal_says_what_another_run_did(tmp_path, capsys):
    common = ["--db", str(tmp_path / "s.db"), "--out", str(tmp_path / "o"), "--config", str(ROOT / "config.yaml")]
    for r in ("w1", "w2"):
        assert cli.main(["run", str(BANK_LINES), "--run-id", r, "--fake", *common]) == 0
    out = capsys.readouterr().out
    assert out.count("[already in the books from another run]") == 2 and "0 posted to the books" in out
    for r in ("i1", "i2"):
        assert cli.main(["run", str(INVOICES), "--run-id", r, "--fake", *common]) == 0
        capsys.readouterr()
        if r == "i1":
            store = Store(tmp_path / "s.db")
            approvals.record(store, r, key(store, r, 1), "PAY", "ravi", False)
    assert cli.main(["approve", "--run-id", "i2", "--line", "1", "--action", "PAY", "--yes", "--approver", "asha",
                     *common]) == 4
    assert "ravi rejected this payment in run i1, of the same file" in capsys.readouterr().err
    assert cli.main(["report", "--run-id", "i2", *common]) == 0
    assert "[payment rejected by ravi in another run]" in capsys.readouterr().out


def test_separate_runs_start_clean_but_only_with_the_simulated_provider(env, tmp_path):
    cfg, _, provider, run = env
    store = Store(tmp_path / "demo.db", separate_runs=True)
    for n, r in enumerate(("a", "b"), start=1):
        runner = run(store, r, INVOICES)
        assert posted(store, r) == [1]
        approvals.record(store, r, key(store, r, 1), "PAY", "asha", True)
        assert settle_run(runner, provider)["paid"] == 1 and settle_run(runner, provider)["paid"] == 1
        assert provider.conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == n      # once in each run
    runner = run(store, "c", INVOICES)
    approvals.record(store, "c", key(store, "c", 1), "PAY", "asha", True)
    provider.name = "razorpay"
    with pytest.raises(PaymentError, match="only use the simulated payment provider"):
        settle_run(runner, provider)


def test_only_the_demo_keeps_runs_separate(tmp_path):
    from settlebot.web.workers import Paths, Workers
    meta = {"run_id": "r", "input_path": "x.json", "mode": "fixtures", "slow": False, "pay_provider": "fake"}
    for demo in (True, False):
        command = Workers(Paths(tmp_path), ROOT / "config.yaml", keyless=demo).command(meta)
        assert ("--separate-runs" in command) is demo, json.dumps(command)
