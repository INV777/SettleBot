"""The same invoice entered twice under different vendor records (or under none), told by its GSTIN and number.

A supplier uses an invoice number once per GSTIN in a financial year. The duplicate check compared invoice numbers
per vendor ID only, so an invoice with no vendor ID whose GSTIN is on file for V101, next to V101's own copy of it,
was verified twice and payable twice; so was one company set up as two vendor records with one GSTIN. Such a line
is now held as a duplicate, but only when it would otherwise be payable: a fraud hold or a "cannot verify" it earns
on its own stays as it is. Fixtures only (evals/sources.json and the evaluation's vendor master), no keys.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from settlebot import approvals
from settlebot.config import load_config
from settlebot.payments import FakeProvider
from settlebot.report import build_report
from settlebot.runner import Runner, settle_run
from settlebot.store import Store

ROOT = Path(__file__).resolve().parents[1]
TF_GSTIN = "29AAECT4821K1Z1"                               # V101's GSTIN in evals/vendor_master.json
TF_BANK = {"account_number": "60100200300101", "ifsc": "HDFC0001234"}


def invoice(no, amount, vendor_id=None, gstin=None, description="Tarangini Freight", bank=TF_BANK):
    line = {"kind": "invoice", "invoice_no": no, "date": "2026-10-23", "description": description,
            "amount_inr": amount, "bank_account": bank}
    if vendor_id:
        line["vendor_id"] = vendor_id
    if gstin:
        line["gstin"] = gstin
    return line


def run(tmp_path, lines, *, extra_vendors=(), master="vendor_master.json"):
    cfg = load_config(ROOT / "config.yaml")
    vm = json.loads((ROOT / "evals" / master).read_text(encoding="utf-8"))
    vm["vendors"] += list(extra_vendors)
    (tmp_path / "vm.json").write_text(json.dumps(vm), encoding="utf-8")
    cfg["vendor_master"] = str(tmp_path / "vm.json")
    (tmp_path / "batch.json").write_text(json.dumps(lines), encoding="utf-8")
    store = Store(tmp_path / "s.db")
    runner = Runner(store, cfg, "g1", tmp_path / "batch.json",
                    {"sources": ["fake"], "fake_fixture": str(ROOT / "evals" / "sources.json"), "no_llm": True,
                     "out_dir": str(tmp_path / "out")})
    runner.run()
    return store, runner, {r["line"]: r for r in build_report(store, "g1")["lines"]}


def test_an_invoice_with_no_vendor_id_repeating_a_vendors_invoice_is_held(tmp_path):
    """Was: both VERIFIED (keys V101|TF8801 and None|TF8801), so both could be approved and paid."""
    _, _, lines = run(tmp_path, [invoice("TF-8801", 18000, vendor_id="V101"),
                                 invoice("TF-08801", 18000, gstin=TF_GSTIN)])       # TF-08801 == TF-8801
    assert lines[1]["status"] == "VERIFIED"
    assert lines[2]["status"] == "HELD_DUPLICATE" and lines[2]["related_line"] == 1
    why = lines[2]["explanation"]
    assert f"Same GSTIN ({TF_GSTIN}), invoice number and amount as line 1" in why
    assert "entered under vendor V101 (this line: no vendor ID)" in why
    assert "payee Tarangini Freight Private Limited" in why                        # what checking it found
    assert lines[2]["payee"] is None and lines[2]["account"] is None and lines[2]["posted_entry"] is None


def test_one_company_set_up_twice_with_one_gstin(tmp_path):
    """Two vendor records with the same GSTIN are one registration: the same number is the same invoice. A changed
    amount is a revised or altered copy, held too. The vendor IDs need no GSTIN on the invoice: the ones on file do."""
    copy = {"vendor_id": "V105", "legal_name": "Tarangini Freight Private Limited", "gstin": TF_GSTIN,
            "bank_account": {**TF_BANK, "name": "TARANGINI FREIGHT PVT LTD"}, "domains": ["taranginifreight.in"]}
    _, _, lines = run(tmp_path, [invoice("TF-8802", 9000, vendor_id="V101"),
                                 invoice("TF-8802", 9000, vendor_id="V105"),
                                 invoice("TF-8803", 12000, vendor_id="V101"),
                                 invoice("TF-8803", 12600, vendor_id="V105")], extra_vendors=[copy])
    assert [lines[n]["status"] for n in (1, 2, 3, 4)] == ["VERIFIED", "HELD_DUPLICATE", "VERIFIED", "HELD_DUPLICATE"]
    assert lines[2]["related_line"] == 1 and lines[4]["related_line"] == 3
    assert "entered under vendor V101 (this line: vendor V105)" in lines[2]["explanation"]
    assert "INR 12,600.00 instead of INR 12,000.00" in lines[4]["explanation"]
    assert "revised or altered copy" in lines[4]["explanation"]


@pytest.mark.parametrize("second, status, says", [
    # Bank details that differ from the vendor master: do-not-pay, which a person can't release. It must not become
    # a duplicate, whose release posts it.
    (invoice("TF-8804", 18000, gstin=TF_GSTIN, bank={"account_number": "99900011122233", "ifsc": "HDFC0001234"}),
     "HELD_FRAUD", "differ from the vendor master"),
    # The live record names another company: it waits for a person as "cannot verify", as on its own.
    (invoice("TF-8804", 18000, gstin=TF_GSTIN, description="Tarangini Logistics"),
     "CANNOT_VERIFY", None),
])
def test_a_stronger_hold_is_kept(tmp_path, second, status, says):
    _, _, lines = run(tmp_path, [invoice("TF-8804", 18000, vendor_id="V101"), second])
    assert lines[1]["status"] == "VERIFIED"
    assert lines[2]["status"] == status and lines[2]["related_line"] is None
    if says:
        assert says in lines[2]["explanation"]


def test_two_registrations_of_one_company_may_use_the_same_number(tmp_path):
    """Invoice numbers are unique per GSTIN, not per PAN: the Karnataka and Maharashtra registrations of one company
    each number their own invoices, so the same number under the two is two invoices. Nothing new is held."""
    v104_bank = {"account_number": "60100200300104", "ifsc": "HDFC0001234"}       # V104's account on file
    _, _, lines = run(tmp_path, [invoice("TF-8805", 7000, vendor_id="V101"),
                                 invoice("TF-8805", 7000, vendor_id="V104", bank=v104_bank)],
                      master="vendor_master_same_pan.json")
    assert [lines[1]["status"], lines[2]["status"]] == ["VERIFIED", "VERIFIED"]


def test_two_suppliers_without_vendor_ids_stay_held_and_the_reason_says_why(tmp_path):
    """Held before and after (invoice number with no vendor ID), but the reason said "Same vendor", which nothing
    showed. It now names both GSTINs, or says that nothing tells the vendors apart."""
    mekhala = {"account_number": "70200300400102", "ifsc": "SBIN0004567"}
    _, _, lines = run(tmp_path, [
        invoice("77", 15000, gstin=TF_GSTIN),
        invoice("77", 15000, gstin="33AAMFM2468H1Z5", description="Mekhala Roadlines", bank=mekhala),
        invoice("78", 5000, gstin=TF_GSTIN),
        invoice("78", 5200, description="Mekhala Roadlines", bank=mekhala),       # no GSTIN either
        invoice("79", 4000, gstin=TF_GSTIN),
        invoice("79", 4400, gstin=TF_GSTIN),
    ])
    assert [lines[n]["status"] for n in (2, 4, 6)] == ["HELD_DUPLICATE"] * 3
    assert [lines[n]["related_line"] for n in (2, 4, 6)] == [1, 3, 5]
    assert all("Same vendor" not in lines[n]["explanation"] for n in (2, 4, 6))
    assert "under another GSTIN (33AAMFM2468H1Z5; line 1 has 29AAECT4821K1Z1)" in lines[2]["explanation"]
    assert "can't be told apart" in lines[4]["explanation"]
    assert "INR 5,200.00 instead of INR 5,000.00" in lines[4]["explanation"]
    assert f"Same GSTIN ({TF_GSTIN}) and invoice number as line 5" in lines[6]["explanation"]


def test_released_repeat_is_posted_once_and_never_paid(tmp_path):
    """The card says where a release goes and that its bank details were checked (a plain duplicate's never are);
    settling pays line 1 once and posts the released line 2 under line 1's payee, paying nothing for it."""
    store, runner, _ = run(tmp_path, [invoice("TF-8806", 18000, vendor_id="V101"),
                                      invoice("TF-8806", 18000, gstin=TF_GSTIN)])
    pending = {p["item"]["line_no"]: p for p in approvals.pending_actions(store, runner.cfg, "g1")}
    assert pending[1]["action"] == "PAY" and pending[2]["action"] == "RELEASE_HOLD"
    card = approvals.decision_card(pending[2])
    assert "On invoice : account XXXXXXXXXX0101, IFSC HDFC0001234 (checked: on file for vendor V101)" in card
    assert "If released: posted under line 1's payee and account, not paid" in card
    for line, action in ((1, "PAY"), (2, "RELEASE_HOLD")):
        approvals.record(store, "g1", pending[line]["item"]["item_key"], action, "asha", True)
    provider = FakeProvider(tmp_path / "remote.db")
    counts = settle_run(runner, provider)
    settle_run(runner, provider)                                                 # a second settle changes nothing
    assert counts["paid"] == 1 and counts["released"] == 1
    assert provider.conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 1
    journal = [dict(r) for r in store.q("SELECT line_no, payee FROM journal WHERE run_id='g1' ORDER BY line_no")]
    assert journal == [{"line_no": 1, "payee": "Tarangini Freight Private Limited"},
                       {"line_no": 2, "payee": "Tarangini Freight Private Limited"}]
