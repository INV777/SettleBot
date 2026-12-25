"""A run's posted entries as a file for Tally."""
from __future__ import annotations

import json
import time
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

import main
from settlebot import approvals, tally
from settlebot.config import load_config
from settlebot.payments import FakeProvider
from settlebot.runner import Runner, settle_run
from settlebot.store import Store

ROOT = Path(__file__).resolve().parents[1]
INVOICES = json.loads((ROOT / "tests/fixtures/invoices_sample.json").read_text(encoding="utf-8"))


@pytest.fixture
def cfg(monkeypatch):
    monkeypatch.chdir(ROOT)
    return load_config(ROOT / "config.yaml")


def run(tmp_path, cfg, lines, run_id="r1", store=None):
    batch = tmp_path / "batch.json"
    batch.write_text(json.dumps(lines), encoding="utf-8")
    store = store or Store(tmp_path / "state.db")
    runner = Runner(store, cfg, run_id, batch, {"out_dir": str(tmp_path / "out"), "sources": ["fake"], "no_llm": True})
    runner.run()
    return store, runner


def vouchers(data):
    return ET.fromstring(tally.to_xml(data)).findall("BODY/IMPORTDATA/REQUESTDATA/TALLYMESSAGE/VOUCHER")


def entries(v):
    return [(e.findtext("LEDGERNAME"), e.findtext("ISDEEMEDPOSITIVE"), e.findtext("AMOUNT")) for e in v.findall("ALLLEDGERENTRIES.LIST")]


def test_only_what_was_posted_goes_and_every_entry_balances(tmp_path, cfg):
    store, _ = run(tmp_path, cfg, INVOICES)
    data = tally.build(store, cfg, "r1")
    (v,) = vouchers(data)
    assert (v.get("VCHTYPE"), v.findtext("DATE"), v.findtext("REFERENCE")) == ("Journal", "20261005", "INV-101")
    assert v.findtext("ISOPTIONAL") == "Yes"
    assert entries(v) == [("Freight and carriage", "Yes", "-48000.00"), ("VRL Logistics Limited", "No", "48000.00")]
    assert v.find("ALLLEDGERENTRIES.LIST/BILLALLOCATIONS.LIST").findtext("NAME") == "INV-101"
    assert [x["line"] for x in data["left_out"]] == [2, 3, 4, 5, 6] and data["left_out"][0]["why"] == "Held: do not pay"
    assert data["sample"] and v.findtext("NARRATION").startswith("SAMPLE DATA, NOT A REAL ENTRY")
    assert "SAMPLE" in tally.file_name("r1", True)


def test_a_payment_adds_nothing_and_a_released_duplicate_is_an_entry(tmp_path, cfg):
    store, runner = run(tmp_path, cfg, INVOICES[:3])
    before = tally.to_xml(tally.build(store, cfg, "r1"))
    items = store.items("r1")
    approvals.record(store, "r1", items[0]["item_key"], "PAY", "Asha", True)
    settle_run(runner, FakeProvider(tmp_path / "remote.db"))
    assert store.one("SELECT status FROM payments")["status"] == "CREATED"
    assert tally.to_xml(tally.build(store, cfg, "r1")) == before
    approvals.record(store, "r1", items[2]["item_key"], "RELEASE_HOLD", "Asha", True)
    settle_run(runner, FakeProvider(tmp_path / "remote.db"))
    data = tally.build(store, cfg, "r1")
    ids = [v.get("REMOTEID") for v in vouchers(data)]
    assert len(ids) == 2 == len(set(ids)) and ids[0] in before.decode()      # an entry keeps its ID for good


def test_a_file_run_again_is_not_sent_twice(tmp_path, cfg):
    store, _ = run(tmp_path, cfg, INVOICES[:1])
    run(tmp_path, cfg, INVOICES[:1], "r2", store)
    again = tally.build(store, cfg, "r2")
    assert not again["vouchers"] and "Another run posted it" in again["left_out"][0]["why"]


def test_ledger_names_come_from_config_and_odd_names_cannot_break_the_file(tmp_path, cfg):
    store, _ = run(tmp_path, cfg, INVOICES[:1])
    cfg = {**cfg, "tally": {"bank_ledger": "HDFC <Current> & Co", "ledgers": {"5110": "Transportation & Freight", "VRL Logistics Limited": "वीआरएल"}}}
    data = tally.build(store, cfg, "r1")
    assert [e[0] for e in entries(vouchers(data)[0])] == ["Transportation & Freight", "वीआरएल"]
    assert tally.to_xml(data).isascii()
    with store.tx() as c:
        c.execute("UPDATE journal SET payee=?", ("A\x00B\x08 <Ltd>",))
    assert entries(vouchers(tally.build(store, cfg, "r1"))[0])[1][0] == "AB <Ltd>"
    with pytest.raises(ValueError, match="bank_ledger"):
        tally.build(store, {**cfg, "tally": {}}, "r1")


def test_a_bank_line_is_a_payment_from_the_bank_ledger(tmp_path, cfg):
    store, _ = run(tmp_path, cfg, [{"date": "2026-10-03", "description": "VRL LOGISTICS", "amount_inr": 1240.5}])
    (v,) = vouchers(tally.build(store, cfg, "r1"))
    assert v.get("VCHTYPE") == "Payment" and entries(v)[1] == ("Bank Account", "No", "1240.50") and v.find(".//BILLALLOCATIONS.LIST") is None


def test_a_date_that_cannot_be_read_is_left_out(tmp_path, cfg):
    store, _ = run(tmp_path, cfg, INVOICES[:1])
    with store.tx() as c:
        c.execute("UPDATE journal SET date='05/10/26'")
    data = tally.build(store, cfg, "r1")
    assert not data["vouchers"] and "can't be read" in data["left_out"][0]["why"]


def test_the_command_and_the_console(tmp_path, cfg, capsys):
    run(tmp_path, cfg, INVOICES)
    out = tmp_path / "t.xml"
    assert main.main(["report", "--run-id", "r1", "--db", str(tmp_path / "state.db"), "--out", str(tmp_path / "out"), "--tally", str(out)]) == 0
    assert "1 optional voucher" in capsys.readouterr().out and ET.parse(out).getroot().tag == "ENVELOPE"

    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from settlebot.web.app import create_app
    mine, other = {"x-settlebot-owner": "a" * 20}, {"x-settlebot-owner": "b" * 20}
    with TestClient(create_app(data_dir=tmp_path / "data", config_path=ROOT / "config.yaml", demo=True, seed=False)) as c:
        rid = c.post("/api/runs", json={"lines": INVOICES[:1], "mode": "fixtures"}, headers=mine).json()["run_id"]
        end = time.time() + 60
        while time.time() < end and c.get(f"/api/runs/{rid}", headers=mine).json()["status"] != "DONE":
            time.sleep(0.2)
        seen = c.get(f"/api/runs/{rid}/tally", headers=mine).json()
        assert [v["amount_inr"] for v in seen["vouchers"]] == [48000] and seen["file_name"].startswith("settlebot-SAMPLE-")
        file = c.get(f"/api/runs/{rid}/tally.xml", headers=mine)
        assert file.headers["content-type"] == "application/xml" and len(vouchers(tally.build(Store(tmp_path / "data/console.db"), cfg, rid))) == 1
        assert ET.fromstring(file.content).tag == "ENVELOPE"
        for path in ("tally", "tally.xml"):      # someone else's private run stays private
            assert c.get(f"/api/runs/{rid}/{path}", headers=other).status_code == 404
