"""Outcome billing: a line is charged once in a run, when it is finished without a person, and never again."""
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
from settlebot.store import Store, now_iso

ROOT = Path(__file__).resolve().parents[1]
BANK_LINES = ROOT / "tests" / "fixtures" / "pdf_example_bank_lines.json"   # 1, 2 verified; 3 duplicate; 4 unknown
INVOICES = ROOT / "tests" / "fixtures" / "invoices_sample.json"            # only line 1 (V001, INR 48,000) verified


@pytest.fixture
def cfg():
    return load_config(ROOT / "config.yaml")


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "s.db")


def run(tmp_path, store, cfg, path, run_id="r1", options=None):
    runner = Runner(store, cfg, run_id, path,
                    options or {"sources": ["fake"], "no_llm": True, "out_dir": str(tmp_path / "o")})
    runner.run()
    return runner


def key(store, run_id, line):
    return store.one("SELECT item_key FROM items WHERE run_id=? AND line_no=?", (run_id, line))["item_key"]


def charged(store, run_id="r1"):
    return {r["line_no"]: dict(r) for r in store.q("SELECT * FROM charges WHERE run_id=?", (run_id,))}


def hold_vendor(store, raised_at, vendor_id="V001"):
    with store.tx() as c:
        c.execute("INSERT INTO vendor_holds (vendor_id, check_id, status, reason, do_not_pay, raised_at) "
                  "VALUES (?, 'c1', 'dormant', 'Dormant at the registry.', 0, ?)", (vendor_id, raised_at))


class LiveBank(FakeProvider):
    """Stands in for a provider that moves real money (none exists yet)."""
    name = "live-bank"


def test_verified_bank_lines_are_charged_once_and_held_lines_never(tmp_path, store, cfg):
    run(tmp_path, store, cfg, BANK_LINES)
    assert billing.meter(store, cfg, "r1") == 2
    assert billing.meter(store, cfg, "r1") == 0          # the next command, or a restart, adds nothing
    got = charged(store)
    assert set(got) == {1, 2}
    assert all(c["outcome"] == "posted" and c["price_paise"] == 1200 for c in got.values())
    assert got[1]["charge_id"] == billing.charge_id("r1", key(store, "r1", 1))
    assert billing.summary(store, "r1") == {"charged_lines": 2, "charged_inr": 24.0, "test_lines": 2,
                                            "not_charged_yet": 0, "never_charged": 2, "paid_in_other_runs": 0}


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
                                            "not_charged_yet": 0, "never_charged": 5, "paid_in_other_runs": 0}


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


def test_an_invoice_whose_vendor_was_held_before_payment_is_never_charged(tmp_path, store, cfg):
    runner = run(tmp_path, store, cfg, INVOICES)
    provider = FakeProvider(tmp_path / "remote.db")
    approvals.record(store, "r1", key(store, "r1", 1), "PAY", "asha", True)
    hold_vendor(store, now_iso())                         # a re-check held V001 after the check
    assert settle_run(runner, provider)["held"] == 1
    assert billing.meter(store, cfg, "r1") == 0
    assert billing.summary(store, "r1")["never_charged"] == 6
    with store.tx() as c:   # a person checked with the vendor and cleared the hold; the invoice is then paid
        c.execute("UPDATE vendor_holds SET cleared_by='ravi', cleared_reason='Confirmed by phone', cleared_at='x'")
    assert settle_run(runner, provider)["paid"] == 1
    assert billing.meter(store, cfg, "r1") == 0          # a person had to step in, so it is still not charged


def test_a_vendor_hold_raised_after_the_payment_started_does_not_stop_the_charge(tmp_path, store, cfg):
    runner = run(tmp_path, store, cfg, INVOICES)
    approvals.record(store, "r1", key(store, "r1", 1), "PAY", "asha", True)
    settle_run(runner, FakeProvider(tmp_path / "remote.db"))
    hold_vendor(store, "2999-01-01T00:00:00Z")            # long after the payment
    assert billing.meter(store, cfg, "r1") == 1


def test_lines_of_an_unfinished_run_are_not_charged_yet(tmp_path, store, cfg):
    Runner(store, cfg, "r1", BANK_LINES, {"sources": ["fake"], "no_llm": True, "out_dir": str(tmp_path / "o")})
    assert billing.meter(store, cfg, "r1") == 0
    assert billing.summary(store, "r1")["not_charged_yet"] == 4


def test_a_run_is_charged_at_the_price_it_was_started_with(tmp_path, store, cfg):
    run(tmp_path, store, cfg, BANK_LINES)                 # started at INR 12, not metered yet
    later = json.loads(json.dumps(cfg))
    later["finance"]["price_inr_per_line"] = 20.0
    later["client"]["name"] = "Someone Else Pvt Ltd"
    assert billing.meter(store, later, "r1") == 2         # e.g. `report --config` with another file
    assert billing.summary(store, "r1")["charged_inr"] == 24.0
    assert {c["customer"] for c in charged(store).values()} == {cfg["client"]["name"]}
    november = tmp_path / "november.json"  # another file is a new job, at the new price
    november.write_bytes(BANK_LINES.read_bytes() + b"\n")
    run(tmp_path, store, later, november, run_id="r2")
    billing.meter(store, later, "r2")
    assert billing.summary(store, "r2")["charged_inr"] == 40.0


def test_a_charge_is_a_test_unless_the_data_was_live_and_the_payment_real(tmp_path, store, cfg):
    for run_id, provider in (("sim", FakeProvider(tmp_path / "sim.db")), ("real", LiveBank(tmp_path / "real.db"))):
        # A bank line and an invoice in one batch; a file of its own per run, since a line of the same file can
        # only ever be paid in one run (receipts are per file and line), and an invoice number of its own, since the
        # same invoice in two files is paid once too.
        mixed = tmp_path / f"{run_id}.json"
        mixed.write_text(json.dumps([json.loads(BANK_LINES.read_text(encoding="utf-8"))[0] | {"batch": run_id},
                                     json.loads(INVOICES.read_text(encoding="utf-8"))[0] | {"invoice_no": run_id}]),
                         encoding="utf-8")
        runner = run(tmp_path, store, cfg, mixed, run_id=run_id)
        assert billing.recorded_data(store, run_id)       # fixture sources: every charge would be a test
        with store.tx() as c:                             # pretend the lookups were live
            c.execute("UPDATE ledger SET provider='crustdata' WHERE run_id=?", (run_id,))
        assert not billing.recorded_data(store, run_id)
        approvals.record(store, run_id, key(store, run_id, 2), "PAY", "asha", True)
        settle_run(runner, provider)                      # the simulated provider's calls are logged as 'fake'
        assert billing.meter(store, cfg, run_id) == 2
    assert {n: c["test"] for n, c in charged(store, "sim").items()} == {1: 0, 2: 1}   # only the simulated payment
    assert {n: c["test"] for n, c in charged(store, "real").items()} == {1: 0, 2: 0}
    assert "razorpay" in billing.SIMULATED_PAYMENTS       # Razorpay runs in test mode only, so it moves no money


def test_replayed_responses_make_test_charges(tmp_path, store, cfg, monkeypatch):
    monkeypatch.delenv("CRUSTDATA_API_KEY", raising=False)
    run(tmp_path, store, cfg, BANK_LINES, options={"replay": True, "no_llm": True, "out_dir": str(tmp_path / "o")})
    assert billing.meter(store, cfg, "r1") == 2
    assert {c["test"] for c in charged(store).values()} == {1}


def test_charges_are_written_as_cloudevents_with_the_charge_id(tmp_path, store, cfg):
    run(tmp_path, store, cfg, BANK_LINES)
    billing.meter(store, cfg, "r1")
    path = billing.export_jsonl(store, "r1", tmp_path / "o" / "r1" / "charges.jsonl")
    first = path.read_text(encoding="utf-8")
    events = [json.loads(x) for x in first.splitlines()]
    assert [e["data"]["line"] for e in events] == [1, 2]
    assert {e["id"] for e in events} == {c["charge_id"] for c in charged(store).values()}
    e = events[0]
    assert e["specversion"] == "1.0" and e["source"] == "settlebot" and e["subject"] == cfg["client"]["name"]
    assert e["type"] == "settlebot.line.finished.test"   # fixture data: a billing system metering the plain type
    assert e["data"]["quantity"] == 1 and e["data"]["amount_inr"] == 12.0 and e["data"]["currency"] == "INR"
    assert e["data"]["outcome"] == "posted" and e["data"]["test"] is True
    billing.meter(store, cfg, "r1")
    assert billing.export_jsonl(store, "r1", path).read_text(encoding="utf-8") == first


def test_a_live_charge_has_the_plain_type_and_no_empty_subject(tmp_path, store, cfg):
    cfg["client"]["name"] = ""
    run(tmp_path, store, cfg, BANK_LINES)
    with store.tx() as c:
        c.execute("UPDATE ledger SET provider='crustdata' WHERE run_id='r1'")
    billing.meter(store, cfg, "r1")
    e = json.loads(billing.export_jsonl(store, "r1", tmp_path / "c.jsonl").read_text(encoding="utf-8").splitlines()[0])
    assert e["type"] == "settlebot.line.finished" and e["data"]["test"] is False and "subject" not in e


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


def common(tmp_path):
    return ["--db", str(tmp_path / "s.db"), "--out", str(tmp_path / "out"), "--config", str(ROOT / "config.yaml")]


def test_every_command_meters_and_writes_charges_jsonl(tmp_path, capsys):
    assert cli.main(["run", str(BANK_LINES), "--run-id", "c1", "--fake"] + common(tmp_path)) == 0
    out = capsys.readouterr().out
    assert "revenue INR 24.00" in out and "Not charged: 2 needed a person, never charged" in out
    assert ("Both charges are test charges (recorded or fixture data, or a simulated payment): counted in revenue "
            "above, never invoiced") in out
    path = tmp_path / "out" / "c1" / "charges.jsonl"
    assert len(path.read_text(encoding="utf-8").splitlines()) == 2
    assert cli.main(["report", "--run-id", "c1"] + common(tmp_path)) == 0
    assert len(path.read_text(encoding="utf-8").splitlines()) == 2
    report = json.loads((tmp_path / "out" / "c1" / "report.json").read_text(encoding="utf-8"))
    assert report["billing"]["charged_lines"] == 2 and report["unit_economics"]["revenue_inr"] == 24.0


def test_approve_meters_too(tmp_path, cfg):
    store = Store(tmp_path / "s.db")
    run(tmp_path, store, cfg, BANK_LINES, run_id="c1")    # finished, never metered (say the process was killed)
    assert cli.main(["approve", "--run-id", "c1", "--line", "3", "--action", "RELEASE_HOLD", "--yes",
                     "--approver", "asha"] + common(tmp_path)) == 0
    assert set(charged(store, "c1")) == {1, 2}


def test_verified_lines_are_charged_even_when_the_payment_step_cannot_start(tmp_path, monkeypatch):
    for k in ("RAZORPAY_KEY_ID", "RAZORPAY_KEY_SECRET"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.chdir(tmp_path)   # no .env here
    assert cli.main(["run", str(BANK_LINES), "--run-id", "c1", "--fake", "--pay"] + common(tmp_path)) == 3
    assert set(charged(Store(tmp_path / "s.db"), "c1")) == {1, 2}


def test_a_paid_invoice_is_charged_even_when_settling_stops_half_way(tmp_path, monkeypatch):
    c = common(tmp_path)
    assert cli.main(["run", str(INVOICES), "--run-id", "c1", "--fake"] + c) == 0
    assert cli.main(["approve", "--run-id", "c1", "--line", "1", "--action", "PAY", "--yes", "--approver", "a"] + c) == 0
    real = cli.settle_run

    def pays_then_fails(*a, **k):
        real(*a, **k)
        raise RuntimeError("the provider went away before the next invoice")

    monkeypatch.setattr(cli, "settle_run", pays_then_fails)
    with pytest.raises(RuntimeError):
        cli.main(["run", str(INVOICES), "--run-id", "c1", "--fake", "--pay", "--pay-provider", "fake",
                  "--fake-remote-db", str(tmp_path / "remote.db")] + c)
    assert {n: r["outcome"] for n, r in charged(Store(tmp_path / "s.db"), "c1").items()} == {1: "paid"}


def test_deleting_a_run_deletes_its_charges(tmp_path, store, cfg):
    run(tmp_path, store, cfg, BANK_LINES)
    billing.meter(store, cfg, "r1")
    store.delete_run("r1")
    assert charged(store) == {}
