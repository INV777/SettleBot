"""Outcome billing: a line is charged once, when it is finished without a person, and never again."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

import main as cli
from settlebot import approvals, billing
from settlebot.config import load_config
from settlebot.payments import FakeProvider, receipt_for
from settlebot.report import build_report, unit_economics
from settlebot.runner import Runner, settle_run
from settlebot.store import Store

ROOT = Path(__file__).resolve().parents[1]
BANK_LINES = ROOT / "tests" / "fixtures" / "pdf_example_bank_lines.json"   # 1, 2 verified; 3 duplicate; 4 unknown
INVOICES = ROOT / "tests" / "fixtures" / "invoices_sample.json"            # only line 1 (V001, INR 48,000) verified


@pytest.fixture
def cfg():
    return load_config(ROOT / "config.yaml")


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "s.db")


def run(tmp_path, store, cfg, path, run_id="r1"):
    runner = Runner(store, cfg, run_id, path, {"sources": ["fake"], "no_llm": True, "out_dir": str(tmp_path / "o")})
    runner.run()
    return runner


def key(store, run_id, line):
    return store.one("SELECT item_key FROM items WHERE run_id=? AND line_no=?", (run_id, line))["item_key"]


def charged(store, run_id="r1"):
    return {r["line_no"]: dict(r) for r in store.q("SELECT * FROM charges WHERE run_id=?", (run_id,))}


def test_verified_bank_lines_are_charged_once_and_held_lines_never(tmp_path, store, cfg):
    run(tmp_path, store, cfg, BANK_LINES)
    assert billing.meter(store, cfg, "r1") == 2
    assert billing.meter(store, cfg, "r1") == 0          # the next command, or a restart, adds nothing
    got = charged(store)
    assert set(got) == {1, 2}
    assert all(c["outcome"] == "posted" and c["price_paise"] == 1200 for c in got.values())
    assert got[1]["charge_id"] == billing.charge_id("r1", key(store, "r1", 1))
    assert billing.summary(store, "r1") == {"charged_lines": 2, "charged_inr": 24.0, "test_lines": 2,
                                            "not_charged_yet": 0, "never_charged": 2}


def test_an_invoice_is_charged_when_it_is_paid_and_not_before(tmp_path, store, cfg):
    runner = run(tmp_path, store, cfg, INVOICES)
    provider = FakeProvider(tmp_path / "remote.db")
    k = key(store, "r1", 1)
    assert billing.meter(store, cfg, "r1") == 0          # verified and posted, but nobody approved it yet
    assert billing.summary(store, "r1")["not_charged_yet"] == 1
    approvals.record(store, "r1", k, "PAY", "asha", True)
    assert billing.meter(store, cfg, "r1") == 0          # approved is not paid
    settle_run(runner, provider)
    assert billing.meter(store, cfg, "r1") == 1
    settle_run(runner, provider)                          # settling again pays nothing and charges nothing
    assert billing.meter(store, cfg, "r1") == 0
    got = charged(store)
    assert set(got) == {1} and got[1]["outcome"] == "paid" and got[1]["reference"] == receipt_for(cfg, k)
    assert billing.summary(store, "r1") == {"charged_lines": 1, "charged_inr": 12.0, "test_lines": 1,
                                            "not_charged_yet": 0, "never_charged": 5}


def test_a_payment_a_person_rejected_is_never_charged(tmp_path, store, cfg):
    runner = run(tmp_path, store, cfg, INVOICES)
    approvals.record(store, "r1", key(store, "r1", 1), "PAY", "asha", False, "not ours")
    settle_run(runner, FakeProvider(tmp_path / "remote.db"))
    assert billing.meter(store, cfg, "r1") == 0
    assert billing.summary(store, "r1")["never_charged"] == 6


def test_a_duplicate_a_person_releases_is_posted_but_never_charged(tmp_path, store, cfg):
    runner = run(tmp_path, store, cfg, BANK_LINES)
    approvals.record(store, "r1", key(store, "r1", 3), "RELEASE_HOLD", "asha", True)
    assert settle_run(runner, FakeProvider(tmp_path / "remote.db"))["released"] == 1
    assert store.one("SELECT COUNT(*) AS n FROM journal WHERE run_id='r1' AND line_no=3")["n"] == 1
    billing.meter(store, cfg, "r1")
    assert set(charged(store)) == {1, 2}


def test_an_invoice_on_a_vendor_hold_is_not_charged_until_the_hold_is_cleared_and_it_is_paid(tmp_path, store, cfg):
    runner = run(tmp_path, store, cfg, INVOICES)
    provider = FakeProvider(tmp_path / "remote.db")
    approvals.record(store, "r1", key(store, "r1", 1), "PAY", "asha", True)
    with store.tx() as c:   # a re-check put V001 on hold after its invoice was verified and approved
        c.execute("INSERT INTO vendor_holds (vendor_id, check_id, status, reason, do_not_pay, raised_at) "
                  "VALUES ('V001', 'c1', 'dormant', 'Dormant at the registry.', 0, '2026-12-05T00:00:00Z')")
    assert settle_run(runner, provider)["held"] == 1
    assert billing.meter(store, cfg, "r1") == 0
    assert billing.summary(store, "r1")["not_charged_yet"] == 1
    with store.tx() as c:
        c.execute("UPDATE vendor_holds SET cleared_by='ravi', cleared_reason='ok', cleared_at='x'")
    assert settle_run(runner, provider)["paid"] == 1
    assert billing.meter(store, cfg, "r1") == 1


def test_lines_of_an_unfinished_run_are_not_charged_yet(tmp_path, store, cfg):
    Runner(store, cfg, "r1", BANK_LINES, {"sources": ["fake"], "no_llm": True, "out_dir": str(tmp_path / "o")})
    assert billing.meter(store, cfg, "r1") == 0
    assert billing.summary(store, "r1")["not_charged_yet"] == 4


def test_a_charge_keeps_the_price_it_was_made_at(tmp_path, store, cfg):
    run(tmp_path, store, cfg, BANK_LINES)
    billing.meter(store, cfg, "r1")
    cfg["finance"]["price_inr_per_line"] = 20.0
    assert billing.meter(store, cfg, "r1") == 0
    assert billing.summary(store, "r1")["charged_inr"] == 24.0
    run(tmp_path, store, cfg, BANK_LINES, run_id="r2")    # a new run is a new job at the new price
    billing.meter(store, cfg, "r2")
    assert billing.summary(store, "r2")["charged_inr"] == 40.0


def test_only_live_data_and_a_real_payment_make_a_charge_that_is_not_a_test(tmp_path, store, cfg):
    mixed = tmp_path / "mixed.json"   # a bank line and an invoice in one batch
    mixed.write_text(json.dumps([json.loads(BANK_LINES.read_text(encoding="utf-8"))[0],
                                 json.loads(INVOICES.read_text(encoding="utf-8"))[0]]), encoding="utf-8")
    runner = run(tmp_path, store, cfg, mixed)
    assert billing.recorded_data(store, "r1")             # fixture sources: every charge would be a test
    with store.tx() as c:                                 # pretend the lookups were live
        c.execute("UPDATE ledger SET provider='crustdata' WHERE provider='fake'")
    approvals.record(store, "r1", key(store, "r1", 2), "PAY", "asha", True)
    settle_run(runner, FakeProvider(tmp_path / "remote.db"))   # its calls are logged as provider 'fake'
    assert billing.meter(store, cfg, "r1") == 2
    got = charged(store)
    assert got[1]["outcome"] == "posted" and got[1]["test"] == 0   # a live check, nothing simulated
    assert got[2]["outcome"] == "paid" and got[2]["test"] == 1     # paid through the simulated provider
    assert "razorpay" in billing.SIMULATED_PAYMENTS       # Razorpay runs in test mode only, so it moves no money


def test_charges_are_written_as_cloudevents_with_the_charge_id(tmp_path, store, cfg):
    run(tmp_path, store, cfg, BANK_LINES)
    billing.meter(store, cfg, "r1")
    path = billing.export_jsonl(store, cfg, "r1", tmp_path / "o" / "r1" / "charges.jsonl")
    first = path.read_text(encoding="utf-8")
    events = [json.loads(x) for x in first.splitlines()]
    assert [e["data"]["line"] for e in events] == [1, 2]
    assert {e["id"] for e in events} == {c["charge_id"] for c in charged(store).values()}
    e = events[0]
    assert e["specversion"] == "1.0" and e["type"] == "settlebot.line.finished" and e["source"] == "settlebot"
    assert e["subject"] == cfg["client"]["name"]
    assert e["data"]["quantity"] == 1 and e["data"]["amount_inr"] == 12.0 and e["data"]["currency"] == "INR"
    assert e["data"]["outcome"] == "posted" and e["data"]["test"] is True
    billing.meter(store, cfg, "r1")
    assert billing.export_jsonl(store, cfg, "r1", path).read_text(encoding="utf-8") == first


def test_report_and_unit_economics_use_the_charges(tmp_path, store, cfg):
    run(tmp_path, store, cfg, BANK_LINES)
    rep = build_report(store, "r1")
    assert unit_economics(rep, cfg)["revenue_inr"] == 0   # nothing metered yet, so nothing charged
    billing.meter(store, cfg, "r1")
    rep = build_report(store, "r1")
    lines = {r["line"]: r for r in rep["lines"]}
    assert lines[1]["charge"]["amount_inr"] == 12.0 and lines[3]["charge"] is None
    ue = unit_economics(rep, cfg)
    assert ue["finished_lines"] == 2 and ue["revenue_inr"] == 24.0 and ue["never_charged"] == 2


def test_every_command_meters_and_writes_charges_jsonl(tmp_path, capsys):
    common = ["--db", str(tmp_path / "s.db"), "--out", str(tmp_path / "out"), "--config", str(ROOT / "config.yaml")]
    assert cli.main(["run", str(BANK_LINES), "--run-id", "c1", "--fake"] + common) == 0
    out = capsys.readouterr().out
    assert "revenue INR 24.00" in out and "Not charged: 2 needed a person, never charged" in out
    assert "Test charges: 2" in out
    path = tmp_path / "out" / "c1" / "charges.jsonl"
    assert len(path.read_text(encoding="utf-8").splitlines()) == 2
    assert cli.main(["report", "--run-id", "c1"] + common) == 0
    assert len(path.read_text(encoding="utf-8").splitlines()) == 2
    report = json.loads((tmp_path / "out" / "c1" / "report.json").read_text(encoding="utf-8"))
    assert report["billing"]["charged_lines"] == 2 and report["unit_economics"]["revenue_inr"] == 24.0


def test_deleting_a_run_deletes_its_charges(tmp_path, store, cfg):
    run(tmp_path, store, cfg, BANK_LINES)
    billing.meter(store, cfg, "r1")
    store.delete_run("r1")
    assert charged(store) == {}
