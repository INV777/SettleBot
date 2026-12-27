"""Continuous re-checks of vendors (fake provider only): a status change holds the vendor's invoices, even ones
already approved, until a person clears the hold."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

import main as cli
from settlebot import approvals, rechecks
from settlebot.config import load_config
from settlebot.ledger import Ledger
from settlebot.payments import FakeProvider
from settlebot.report import build_report
from settlebot.runner import Runner, settle_run
from settlebot.sources.base import PermanentError, SourceContext
from settlebot.store import Store

ROOT = Path(__file__).resolve().parents[1]
VRL_BANK = {"account_number": "50100123450001", "ifsc": "HDFC0000123", "name": "VRL LOGISTICS LIMITED"}
ACTIVE = {"V001": {"status": "active", "name": "VRL Logistics Limited", "record_date": "2026-12-01"},
          "V002": {"status": "active", "name": "TCI Express Limited", "record_date": "2026-12-01"},
          "V003": {"status": "active", "name": "Amazon Web Services EMEA SARL", "record_date": "2026-12-01"}}


def statuses(tmp_path, **changes):
    """A fixture with every vendor active, except the changes given (None removes the vendor's record)."""
    vendors = {**ACTIVE}
    for vid, rec in changes.items():
        if rec is None:
            vendors.pop(vid)
        else:
            vendors[vid] = {**ACTIVE.get(vid, {}), **rec}
    path = tmp_path / f"status{len(list(tmp_path.glob('status*.json')))}.json"
    path.write_text(json.dumps({"vendors": vendors}), encoding="utf-8")
    return str(path)


def config(fixture=None):
    cfg = load_config(ROOT / "config.yaml")
    cfg["rechecks"] = {"provider": "fake", "fake_fixture": fixture}
    return cfg


def recheck(store, fixture, check_id=None):
    res = rechecks.run_recheck(store, config(fixture), check_id=check_id)
    return {v["vendor_id"]: v for v in res["vendors"]}, res


def invoice(no, amount, vendor_id="V001", description="VRL Logistics", bank=VRL_BANK):
    return {"kind": "invoice", "invoice_no": no, "vendor_id": vendor_id, "date": "2026-10-05",
            "description": description, "amount_inr": amount, "bank_account": dict(bank)}


def run(tmp_path, store, lines, run_id="r1", cfg=None):
    batch = tmp_path / f"{run_id}.json"
    batch.write_text(json.dumps(lines), encoding="utf-8")
    runner = Runner(store, cfg or config(), run_id, batch,
                    {"sources": ["fake"], "no_llm": True, "out_dir": str(tmp_path / "o")})
    runner.run()
    return runner, {r["line"]: r for r in build_report(store, run_id)["lines"]}


def orders(provider):
    return provider.conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0]


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "s.db")


# ---- providers ----------------------------------------------------------------------------------
def test_rechecks_are_off_by_default_and_only_fake_exists(tmp_path, store):
    cfg = load_config(ROOT / "config.yaml")
    ctx = SourceContext(store, Ledger(store, "c", cfg), cfg, "c")
    assert rechecks.build_status_source(cfg, ctx) is None
    with pytest.raises(rechecks.RecheckError, match="off"):
        rechecks.run_recheck(store, cfg)
    cfg["rechecks"]["provider"] = "fake"
    source = rechecks.build_status_source(cfg, ctx)
    assert source is not None and source.provider == "fake"
    cfg["rechecks"]["provider"] = "crustdata_watch"
    with pytest.raises(ValueError, match="not wired"):
        rechecks.build_status_source(cfg, ctx)


def test_status_text_is_normalised():
    assert rechecks.normalize_status("Strike Off") == "strike_off"
    assert rechecks.normalize_status("under-liquidation") == "under_liquidation"
    assert rechecks.normalize_status("") == "unknown"


# ---- a pass ---------------------------------------------------------------------------------------
def test_all_active_raises_no_hold_and_each_answer_is_stored_and_ledgered(tmp_path, store):
    got, res = recheck(store, statuses(tmp_path), check_id="c1")
    assert [v["result"] for v in got.values()] == ["active"] * 3 and res["holds_raised"] == 0
    assert rechecks.open_holds(store) == []
    rows = store.q("SELECT * FROM vendor_checks WHERE check_id='c1'")
    assert len(rows) == 3 and all(r["evidence_id"] and store.evidence(r["evidence_id"]) for r in rows)
    calls = store.q("SELECT * FROM ledger WHERE run_id='c1' AND op='vendor_status'")
    assert len(calls) == 3 and all(c["ok"] and c["provider"] == "fake" for c in calls)


def test_struck_off_vendor_is_held_and_its_new_invoices_are_never_paid(tmp_path, store):
    got, res = recheck(store, statuses(tmp_path, V001={"status": "struck_off"}))
    assert got["V001"]["hold"] == "do_not_pay" and got["V002"]["hold"] is None and res["holds_raised"] == 1
    (hold,) = rechecks.open_holds(store)
    assert "found vendor V001 'VRL Logistics Limited' struck off the register of companies (record dated " \
           "2026-12-01)." in hold["reason"]

    runner, lines = run(tmp_path, store, [invoice("A1", 1000),
                                          invoice("T1", 500, "V002", "TCI Express",
                                                  {"account_number": "00020456780002", "ifsc": "ICIC0000020"})])
    assert lines[1]["status"] == "HELD_FRAUD" and "struck off" in lines[1]["explanation"]
    assert lines[1]["posted_entry"] is None
    assert lines[1]["citations"][-1]["source_url"] == "fake://vendor-status/V001"
    assert lines[1]["citations"][-1]["field_or_passage"] == "struck_off"
    assert lines[2]["status"] == "VERIFIED"                                    # other vendors are unaffected
    approvals.record(store, "r1", store.items("r1")[0]["item_key"], "PAY", "asha", True)   # even if approved
    provider = FakeProvider(tmp_path / "remote.db")
    assert settle_run(runner, provider)["paid"] == 0 and orders(provider) == 0


def test_a_cancelled_gstin_goes_to_a_person_with_the_way_to_clear_it(tmp_path, store):
    recheck(store, statuses(tmp_path, V001={"status": "gstin_cancelled"}))
    _, lines = run(tmp_path, store, [invoice("A1", 1000)])
    assert lines[1]["status"] == "CANNOT_VERIFY"
    assert "with its GSTIN cancelled" in lines[1]["missing"][0]
    assert 'python main.py holds --clear V001 --reason "..."' in lines[1]["missing"][0]


@pytest.mark.parametrize("change, words, status", [
    ({"status": "Under Liquidation"}, "being wound up (under liquidation)", "HELD_FRAUD"),
    ({"status": "amalgamated"}, "amalgamated into another company", "HELD_FRAUD"),
    ({"status": "dormant"}, "dormant", "CANNOT_VERIFY"),
    ({"status": "under_cirp"}, "reported as 'under_cirp'", "CANNOT_VERIFY"),     # a status we don't know: held
    ({"name": "VRL Logistics Private Limited"}, "under the name 'VRL Logistics Private Limited'", "CANNOT_VERIFY"),
])
def test_every_change_for_the_worse_holds_the_vendor(tmp_path, store, change, words, status):
    recheck(store, statuses(tmp_path, V001=change))
    (hold,) = rechecks.open_holds(store)
    assert words in hold["reason"]
    _, lines = run(tmp_path, store, [invoice("A1", 1000)])
    assert lines[1]["status"] == status


# ---- the hold reaches payment -------------------------------------------------------------------------
def test_a_hold_raised_after_approval_stops_the_payment_until_a_person_clears_it(tmp_path, store):
    recheck(store, statuses(tmp_path))
    runner, lines = run(tmp_path, store, [invoice("A1", 1000)])
    assert lines[1]["status"] == "VERIFIED"
    key = store.items("r1")[0]["item_key"]
    approvals.record(store, "r1", key, "PAY", "asha", True)

    recheck(store, statuses(tmp_path, V001={"status": "struck_off"}))           # before the payment run
    provider = FakeProvider(tmp_path / "remote.db")
    counts = settle_run(runner, provider)
    assert counts["paid"] == 0 and counts["held"] == 1 and orders(provider) == 0
    assert store.q("SELECT * FROM payments") == []                              # nothing even started
    line = build_report(store, "r1")["lines"][0]
    assert line["status"] == "VERIFIED" and "struck off" in line["vendor_hold"]

    assert rechecks.clear_holds(store, "V001", "ravi", "Restored by NCLT order; confirmed by phone") == 1
    assert settle_run(runner, provider)["paid"] == 1 and orders(provider) == 1
    settle_run(runner, provider)
    assert orders(provider) == 1                                                # still exactly once
    assert build_report(store, "r1")["lines"][0]["vendor_hold"] is None


def test_a_held_vendor_gets_no_pay_action(tmp_path, store):
    runner, _ = run(tmp_path, store, [invoice("A1", 1000)])
    assert [p["action"] for p in approvals.pending_actions(store, runner.cfg, "r1")] == ["PAY"]
    recheck(store, statuses(tmp_path, V001={"status": "dissolved"}))
    assert approvals.pending_actions(store, runner.cfg, "r1") == []
    assert settle_run(runner, FakeProvider(tmp_path / "remote.db"))["held"] == 1


def test_a_payment_in_flight_before_the_hold_is_looked_up_never_sent_again(tmp_path, store):
    runner, _ = run(tmp_path, store, [invoice("A1", 1000), invoice("A2", 2000)])
    k1, k2 = (it["item_key"] for it in store.items("r1"))
    for k in (k1, k2):
        approvals.record(store, "r1", k, "PAY", "asha", True)
    # Both payments were started (IN_FLIGHT) when the process died; only the first reached the provider.
    provider = FakeProvider(tmp_path / "remote.db")
    from settlebot.payments import receipt_for
    with store.tx() as c:
        for k in (k1, k2):
            c.execute("INSERT INTO payments (run_id, item_key, receipt, status, provider, amount_paise, created_at, "
                      "updated_at) VALUES ('r1',?,?,'IN_FLIGHT','fake',100,'t','t')", (k, receipt_for(runner.cfg, k)))
    provider.create(receipt_for(runner.cfg, k1), 100000, {})

    recheck(store, statuses(tmp_path, V001={"status": "struck_off"}))
    counts = settle_run(runner, provider)
    assert (counts["paid"], counts["held"]) == (1, 1)
    assert orders(provider) == 1                                                # the second was not sent
    pay = {r["item_key"]: r["status"] for r in store.q("SELECT * FROM payments")}
    assert pay == {k1: "CREATED", k2: "IN_FLIGHT"}                              # the first was recorded as paid

    rechecks.clear_holds(store, "V001", "ravi", "confirmed")
    settle_run(runner, provider)
    settle_run(runner, provider)
    assert orders(provider) == 2 and {r["status"] for r in store.q("SELECT * FROM payments")} == {"CREATED"}


def test_the_hold_is_checked_before_asking_the_bank(tmp_path, store):
    recheck(store, statuses(tmp_path, V001={"status": "struck_off"}))
    cfg = config()
    cfg["bank_name_check"] = {"provider": "fake"}
    _, lines = run(tmp_path, store, [invoice("A1", 1000)], cfg=cfg)
    assert lines[1]["status"] == "HELD_FRAUD"
    assert store.q("SELECT * FROM ledger WHERE run_id='r1' AND op='account_name'") == []


# ---- only a change raises a hold; only a person clears one --------------------------------------------
def test_only_a_change_raises_a_hold(tmp_path, store):
    struck = statuses(tmp_path, V001={"status": "struck_off"})
    recheck(store, struck)
    rechecks.clear_holds(store, "V001", "ravi", "Company restored; the registry is behind")
    got, res = recheck(store, struck)                                           # same answer again
    assert res["holds_raised"] == 0 and rechecks.open_holds(store) == []
    assert "unchanged since the last re-check" in got["V001"]["result"]
    got, res = recheck(store, statuses(tmp_path, V001={"status": "dissolved"}))  # a new change
    assert res["holds_raised"] == 1 and "dissolved" in rechecks.open_holds(store)[0]["reason"]


def test_a_missing_field_or_a_change_for_the_better_raises_no_new_hold(tmp_path, store):
    recheck(store, statuses(tmp_path, V001={"status": "struck_off", "name": "VRL Logistics (India) Limited"}))
    rechecks.clear_holds(store, "V001", "ravi", "Checked with the vendor")
    got, res = recheck(store, statuses(tmp_path, V001={"status": "struck_off", "name": None}))   # no name given
    assert res["holds_raised"] == 0 and "unchanged since the last re-check" in got["V001"]["result"]
    got, res = recheck(store, statuses(tmp_path, V001={"status": "struck_off"}))   # the name on file again
    assert res["holds_raised"] == 0 and rechecks.open_holds(store) == []
    got, res = recheck(store, statuses(tmp_path, V001={"status": "struck_off", "name": "VRL Freight Limited"}))
    assert res["holds_raised"] == 1 and got["V001"]["hold"] == "do_not_pay"     # a new problem: held again


def test_active_again_does_not_clear_a_hold(tmp_path, store):
    recheck(store, statuses(tmp_path, V001={"status": "struck_off"}))
    got, _ = recheck(store, statuses(tmp_path))
    assert got["V001"]["result"] == "active" and len(rechecks.open_holds(store, "V001")) == 1


def test_a_vendor_dropping_off_the_record_is_held_but_one_never_on_it_is_not(tmp_path, store):
    got, res = recheck(store, statuses(tmp_path, V003=None))
    assert got["V003"]["result"] == "not on record at the provider, so not watched" and res["holds_raised"] == 0
    got, res = recheck(store, statuses(tmp_path, V001=None, V003=None))
    assert res["holds_raised"] == 1 and got["V001"]["hold"] == "check"
    assert "no longer on record at the provider (it was active on " in rechecks.open_holds(store)[0]["reason"]


def test_a_provider_failure_raises_no_hold_and_is_reported(tmp_path, store, monkeypatch):
    recheck(store, statuses(tmp_path))
    real = rechecks.FakeVendorStatus.status

    def flaky(self, vendor, **kw):
        if vendor["vendor_id"] == "V002":
            raise PermanentError("HTTP 503 after 3 tries")
        return real(self, vendor, **kw)

    monkeypatch.setattr(rechecks.FakeVendorStatus, "status", flaky)
    got, res = recheck(store, statuses(tmp_path, V001={"status": "struck_off"}), check_id="c2")
    assert got["V002"]["result"] == "not re-checked: HTTP 503 after 3 tries" and res["not_checked"] == 1
    assert res["holds_raised"] == 1                                             # the rest of the pass still ran
    monkeypatch.setattr(rechecks.FakeVendorStatus, "status", real)
    got, res = recheck(store, statuses(tmp_path, V001={"status": "struck_off"}), check_id="c2")   # resume
    assert got["V002"]["result"] == "active" and got["V001"]["result"] == "already re-checked in this pass"
    assert res["holds_raised"] == 0 and len(rechecks.open_holds(store)) == 1


def test_resuming_a_pass_asks_nothing_twice_and_holds_once(tmp_path, store):
    fx = statuses(tmp_path, V001={"status": "struck_off"})
    recheck(store, fx, check_id="c1")
    recheck(store, fx, check_id="c1")
    assert len(store.q("SELECT * FROM ledger WHERE run_id='c1' AND op='vendor_status' AND cache_hit=0")) == 3
    assert len(rechecks.open_holds(store)) == 1


def test_a_cost_or_time_limit_stops_the_pass(tmp_path, store):
    cfg = config(statuses(tmp_path))
    cfg["limits"]["max_time_seconds"] = 0
    res = rechecks.run_recheck(store, cfg)
    assert res["not_checked"] == 3 and all("time limit" in v["result"] for v in res["vendors"])
    assert store.q("SELECT * FROM vendor_checks") == []


def test_clearing_needs_a_reason_and_records_who(tmp_path, store):
    recheck(store, statuses(tmp_path, V001={"status": "struck_off"}))
    with pytest.raises(rechecks.RecheckError, match="why"):
        rechecks.clear_holds(store, "V001", "ravi", "  ")
    assert rechecks.clear_holds(store, "V002", "ravi", "x") == 0
    assert rechecks.clear_holds(store, "V001", "ravi", "Confirmed with the vendor") == 1
    row = store.one("SELECT * FROM vendor_holds")
    assert (row["cleared_by"], row["cleared_reason"]) == ("ravi", "Confirmed with the vendor") and row["cleared_at"]


# ---- command line ---------------------------------------------------------------------------------
def test_command_line(tmp_path, capsys):
    cfg_path, db = tmp_path / "config.yaml", str(tmp_path / "s.db")
    cfg = load_config(ROOT / "config.yaml")
    cfg["vendor_master"] = str(ROOT / "data" / "vendor_master.json")
    cfg["rechecks"]["fake_fixture"] = statuses(tmp_path, V001={"status": "struck_off"})
    cfg_path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    common = ["--config", str(cfg_path), "--db", db]

    assert cli.main(["recheck"] + common) == 2                                  # off in config
    assert "Re-checks are off" in capsys.readouterr().err
    assert cli.main(["recheck", "--fake"] + common) == 0
    out = capsys.readouterr().out
    assert "struck off the register of companies: HOLD (do not pay)" in out and "1 new hold(s)" in out
    assert cli.main(["holds"] + common) == 0
    assert "V001     do not pay" in capsys.readouterr().out
    assert cli.main(["holds", "--clear", "V001", "--approver", "ravi"] + common) == 4   # no reason
    assert cli.main(["holds", "--clear", "V001", "--reason", "Confirmed by phone", "--approver", "ravi"] + common) == 0
    assert cli.main(["holds"] + common) == 0
    assert "No vendor is on hold." in capsys.readouterr().out
