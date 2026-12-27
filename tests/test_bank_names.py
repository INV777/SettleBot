"""Account-holder name check before the first payment to a vendor's bank details (fake provider only)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from settlebot import approvals
from settlebot.bank_names import build_account_names, compare_holder
from settlebot.config import load_config
from settlebot.ledger import Ledger
from settlebot.payments import FakeProvider
from settlebot.report import build_report
from settlebot.runner import Runner, settle_run
from settlebot.sources.base import PermanentError, SourceContext
from settlebot.store import Store

ROOT = Path(__file__).resolve().parents[1]
VRL_BANK = {"account_number": "50100123450001", "ifsc": "HDFC0000123", "name": "VRL LOGISTICS LIMITED"}
TCI_BANK = {"account_number": "00020456780002", "ifsc": "ICIC0000020", "name": "TCI EXPRESS LIMITED"}


# ---- comparing names --------------------------------------------------------------------------
@pytest.mark.parametrize("holder, verdict", [
    ("TARANGINI FREIGHT PRIVATE LIMITED", "match"),
    ("TARANGINI FREIGHT PVT LTD", "match"),
    ("TARANGINI FREIGHT P. LTD.", "match"),
    ("M/s. Tarangini Freight", "match"),
    ("TARANGINI FREIGHT", "match"),                  # banks often leave out the legal form
    ("TARANGINI FREIGHT PRIV", "unclear"),           # cut short: a person compares
    ("TARANGINI FREIGHT LLP", "mismatch"),           # another legal form is another entity
    ("TARANGINI FRIEGHT PVT LTD", "mismatch"),       # a lookalike
    ("TARANGINI FREIGHTS PVT LTD", "mismatch"),
    ("RAMESH KUMAR", "mismatch"),
    ("TARANGINI", "mismatch"),                       # too short to be the vendor
    ("", "mismatch"),
])
def test_holder_names(holder, verdict):
    assert compare_holder(holder, "Tarangini Freight Private Limited")[0] == verdict


def test_mismatch_says_why():
    assert compare_holder("TARANGINI FRIEGHT PVT LTD", "Tarangini Freight Private Limited")[1] == "two letters swapped"
    assert "legal form" in compare_holder("TARANGINI FREIGHT LLP", "Tarangini Freight Private Limited")[1]


# ---- providers ----------------------------------------------------------------------------------
def test_check_is_off_by_default_and_only_fake_exists(tmp_path):
    cfg = load_config(ROOT / "config.yaml")
    store = Store(tmp_path / "s.db")
    ctx = SourceContext(store, Ledger(store, "r", cfg), cfg, "r")
    assert build_account_names(cfg, ctx) is None
    cfg["bank_name_check"]["provider"] = "fake"
    source = build_account_names(cfg, ctx)
    assert source is not None and source.provider == "fake"
    cfg["bank_name_check"]["provider"] = "razorpay_fav"
    with pytest.raises(ValueError, match="human decision"):
        build_account_names(cfg, ctx)


# ---- in a run -----------------------------------------------------------------------------------
def accounts(tmp_path, **by_key):
    path = tmp_path / "accounts.json"
    path.write_text(json.dumps({"accounts": by_key}), encoding="utf-8")
    return str(path)


def invoice(no, amount, bank=VRL_BANK, vendor_id="V001", description="VRL Logistics"):
    return {"kind": "invoice", "invoice_no": no, "vendor_id": vendor_id, "date": "2026-10-05",
            "description": description, "amount_inr": amount, "bank_account": dict(bank)}


def run(tmp_path, lines, fixture, run_id="b1", store=None, **cfg_over):
    cfg = load_config(ROOT / "config.yaml")
    cfg["bank_name_check"] = {"provider": "fake", "fake_fixture": fixture}
    for k, v in cfg_over.items():
        cfg[k] = v
    batch = tmp_path / f"{run_id}.json"
    batch.write_text(json.dumps(lines), encoding="utf-8")
    store = store or Store(tmp_path / "s.db")
    runner = Runner(store, cfg, run_id, batch, {"sources": ["fake"], "no_llm": True, "out_dir": str(tmp_path / "o")})
    runner.run()
    return store, runner, {r["line"]: r for r in build_report(store, run_id)["lines"]}


def name_calls(store, run_id):
    return store.q("SELECT cache_hit FROM ledger WHERE run_id=? AND op='account_name'", (run_id,))


def test_matching_holder_passes_with_the_bank_as_a_source(tmp_path):
    fx = accounts(tmp_path, **{"50100123450001|HDFC0000123": {"status": "active", "name": "VRL LOGISTICS LTD"}})
    store, _, lines = run(tmp_path, [invoice("A1", 1000)], fx)
    assert lines[1]["status"] == "VERIFIED"
    assert "The bank names 'VRL LOGISTICS LTD' as the holder of account XXXXXXXXXX0001" in lines[1]["explanation"]
    assert "50100123450001" not in json.dumps(lines[1])                     # the account number stays masked
    assert lines[1]["citations"][-1]["field_or_passage"] == "VRL LOGISTICS LTD"
    assert store.one("SELECT COUNT(*) AS n FROM account_names")["n"] == 1


def test_details_confirmed_once_are_not_checked_again(tmp_path):
    fx = accounts(tmp_path, **{"50100123450001|HDFC0000123": {"status": "active", "name": "VRL LOGISTICS LTD"}})
    store, _, _ = run(tmp_path, [invoice("A1", 1000), invoice("A2", 2000)], fx)
    assert len([r for r in name_calls(store, "b1") if not r["cache_hit"]]) == 1    # one call for two invoices
    store, _, lines = run(tmp_path, [invoice("A3", 3000)], fx, run_id="b2", store=store)
    assert lines[1]["status"] == "VERIFIED" and "The bank confirmed 'VRL LOGISTICS LTD'" in lines[1]["explanation"]
    assert name_calls(store, "b2") == []                                         # no call at all in the next run


def test_someone_elses_account_is_never_paid(tmp_path):
    fx = accounts(tmp_path, **{"50100123450001|HDFC0000123": {"status": "active", "name": "RAMESH KUMAR"}})
    store, runner, lines = run(tmp_path, [invoice("A1", 1000)], fx)
    assert lines[1]["status"] == "HELD_FRAUD" and "not vendor V001 'VRL Logistics Limited'" in lines[1]["explanation"]
    assert lines[1]["posted_entry"] is None
    assert approvals.pending_actions(store, runner.cfg, "b1") == []
    approvals.record(store, "b1", store.items("b1")[0]["item_key"], "PAY", "asha", True)   # even if approved
    provider = FakeProvider(tmp_path / "remote.db")
    assert settle_run(runner, provider)["paid"] == 0
    assert provider.conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0
    assert store.one("SELECT COUNT(*) AS n FROM account_names")["n"] == 0        # a failed check is not remembered


def test_lookalike_holder_is_held_with_the_reason(tmp_path):
    fx = accounts(tmp_path, **{"50100123450001|HDFC0000123": {"status": "active", "name": "VRL LOGISTlCS LTD"}})
    _, _, lines = run(tmp_path, [invoice("A1", 1000)], fx)
    assert lines[1]["status"] == "HELD_FRAUD" and "'i' changed to 'l'" in lines[1]["explanation"]


def test_cut_short_name_goes_to_a_person(tmp_path):
    fx = accounts(tmp_path, **{"00020456780002|ICIC0000020": {"status": "active", "name": "TCI EXPRESS LIMI"}})
    _, _, lines = run(tmp_path, [invoice("T1", 1000, bank=TCI_BANK, vendor_id="V002", description="TCI Express")], fx)
    assert lines[1]["status"] == "CANNOT_VERIFY" and "cut short" in lines[1]["missing"][0]


def test_closed_or_unknown_account_goes_to_a_person(tmp_path):
    fx = accounts(tmp_path, **{"50100123450001|HDFC0000123": {"status": "closed", "name": "VRL LOGISTICS LTD"}})
    _, _, lines = run(tmp_path, [invoice("A1", 1000)], fx)
    assert lines[1]["status"] == "CANNOT_VERIFY" and "as closed" in lines[1]["missing"][0]
    (tmp_path / "x").mkdir()
    _, _, lines = run(tmp_path / "x", [invoice("A1", 1000)], accounts(tmp_path))     # not in the fixture
    assert lines[1]["status"] == "CANNOT_VERIFY" and "as not found" in lines[1]["missing"][0]


def test_provider_failure_goes_to_a_person(tmp_path, monkeypatch):
    from settlebot.bank_names import FakeAccountNames

    def broken(self, *a, **k):
        raise PermanentError("gave up after 3 tries: HTTP 503")
    monkeypatch.setattr(FakeAccountNames, "holder", broken)
    _, _, lines = run(tmp_path, [invoice("A1", 1000)], accounts(tmp_path))
    assert lines[1]["status"] == "CANNOT_VERIFY" and "could not say who holds" in lines[1]["missing"][0]


def test_run_limit_stops_before_the_check(tmp_path):
    fx = accounts(tmp_path, **{"50100123450001|HDFC0000123": {"status": "active", "name": "VRL LOGISTICS LTD"}})
    cfg = load_config(ROOT / "config.yaml")
    store, runner, lines = run(tmp_path, [invoice("A1", 1000)], fx,
                               limits=dict(cfg["limits"], max_time_seconds=0))
    assert lines[1]["status"] == "CANNOT_VERIFY" and name_calls(store, "b1") == []


def test_bank_lines_and_held_invoices_are_not_checked(tmp_path):
    fx = accounts(tmp_path)
    changed = dict(VRL_BANK, account_number="99887766554433")
    store, _, lines = run(tmp_path, [{"date": "2026-10-03", "description": "RAZ*SWIGGY BLR", "amount_inr": 1240},
                                     invoice("A1", 1000, bank=changed)], fx)
    assert lines[1]["status"] == "VERIFIED" and lines[2]["status"] == "HELD_FRAUD"
    assert name_calls(store, "b1") == []


def test_restart_does_not_ask_the_bank_twice(tmp_path):
    """A crash after the call but before the step finished: the rerun reuses the stored answer."""
    fx = accounts(tmp_path, **{"50100123450001|HDFC0000123": {"status": "active", "name": "VRL LOGISTICS LTD"}})
    store, runner, _ = run(tmp_path, [invoice("A1", 1000)], fx)
    key = store.items("b1")[0]["item_key"]
    with store.tx() as c:   # roll the step back to "started", as a kill between call and commit would leave it
        c.execute("UPDATE steps SET status='STARTED', output_json=NULL WHERE run_id='b1' AND item_key=? AND step "
                  "IN ('bank_check', 'post')", (key,))
        c.execute("DELETE FROM account_names")
    runner.run()
    calls = name_calls(store, "b1")
    assert [r["cache_hit"] for r in calls] == [0, 1]
    assert store.one("SELECT COUNT(*) AS n FROM journal WHERE run_id='b1'")["n"] == 1


def test_demo_clean_up_removes_what_a_run_confirmed(tmp_path):
    fx = accounts(tmp_path, **{"50100123450001|HDFC0000123": {"status": "active", "name": "VRL LOGISTICS LTD"}})
    store, _, _ = run(tmp_path, [invoice("A1", 1000)], fx)
    store.delete_run("b1")
    assert store.one("SELECT COUNT(*) AS n FROM account_names")["n"] == 0


def test_shipped_fixture_covers_the_sample_vendors(tmp_path):
    """The fixture in tests/fixtures works with the sample invoices: VRL passes, TCI's changed account never asks."""
    store, _, lines = run(tmp_path, json.loads((ROOT / "tests/fixtures/invoices_sample.json").read_text()),
                          str(ROOT / "tests/fixtures/fake_accounts.json"))
    assert lines[1]["status"] == "VERIFIED" and "VRL LOGISTICS LTD" in lines[1]["explanation"]
    assert lines[2]["status"] == "HELD_FRAUD"


def test_invoice_matched_by_gstin_gets_the_holder_check_too(tmp_path):
    """An invoice with no vendor ID, matched to V001 by its GSTIN, is checked against V001's legal name."""
    master = json.loads((ROOT / "data" / "vendor_master.json").read_text(encoding="utf-8"))
    next(v for v in master["vendors"] if v["vendor_id"] == "V001")["gstin"] = "29AABCV5911R1ZN"
    (tmp_path / "vm.json").write_text(json.dumps(master), encoding="utf-8")
    fx = accounts(tmp_path, **{"50100123450001|HDFC0000123": {"status": "active", "name": "RAMESH KUMAR"}})
    line = dict(invoice("G1", 1000, vendor_id=None), gstin="29AABCV5911R1ZN")
    store, _, lines = run(tmp_path, [line], fx, vendor_master=str(tmp_path / "vm.json"))
    assert lines[1]["status"] == "HELD_FRAUD" and "not vendor V001" in lines[1]["explanation"]
