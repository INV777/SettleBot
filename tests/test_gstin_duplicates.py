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
    line = {"kind": "invoice", "date": "2026-10-23", "description": description, "amount_inr": amount,
            "bank_account": bank}
    if no:
        line["invoice_no"] = no
    if vendor_id:
        line["vendor_id"] = vendor_id
    if gstin:
        line["gstin"] = gstin
    return line


def run(tmp_path, lines, *, extra_vendors=(), master="vendor_master.json", config=None):
    cfg = {**load_config(ROOT / "config.yaml"), **(config or {})}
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
    assert "this line (no vendor ID) has the GSTIN on the invoice, line 1 (vendor V101) on file for its vendor" in why
    assert "most likely the same invoice entered twice" in why and "so it is not paid twice" in why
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
    assert "this line (vendor V105) has the GSTIN on file for its vendor, line 1 (vendor V101)" in lines[2]["explanation"]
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


def test_the_copy_with_no_vendor_id_may_come_first(tmp_path):
    _, _, lines = run(tmp_path, [invoice("TF-8807", 18000, gstin=TF_GSTIN), invoice("TF-8807", 18000, vendor_id="V101")])
    assert [lines[1]["status"], lines[2]["status"], lines[2]["related_line"]] == ["VERIFIED", "HELD_DUPLICATE", 1]
    assert "this line (vendor V101) has the GSTIN on file for its vendor, line 1 (no vendor ID) on the invoice" \
        in lines[2]["explanation"]


COPY = {"vendor_id": "V105", "legal_name": "Tarangini Freight Private Limited", "gstin": TF_GSTIN,
        "bank_account": {**TF_BANK, "name": "TARANGINI FREIGHT PVT LTD"}, "domains": ["taranginifreight.in"]}
TF_MH = "27AAECT4821K1Z5"                                  # the same company's Maharashtra registration


@pytest.mark.parametrize("first_gstin, held", [
    (None, True),     # line 1 shows no GSTIN: its vendor's on file stands in, and it is line 2's vendor's GSTIN on file
    (TF_GSTIN, False),  # both invoices show their own, and they differ: two registrations number apart, both are paid
])
def test_a_second_record_whose_invoice_shows_another_registration(tmp_path, first_gstin, held):
    """Found by the review: V105 has V101's GSTIN on file, but its invoice shows the Maharashtra registration. When
    line 1's own GSTIN is unknown, a doubt holds; when both invoices show their own, those decide."""
    _, _, lines = run(tmp_path, [invoice("TF-8808", 9000, vendor_id="V101", gstin=first_gstin),
                                 invoice("TF-8808", 9000, vendor_id="V105", gstin=TF_MH)], extra_vendors=[COPY])
    assert lines[1]["status"] == "VERIFIED"
    assert lines[2]["status"] == ("HELD_DUPLICATE" if held else "VERIFIED")
    if held:
        assert f"on file for its vendor (the invoice itself shows {TF_MH})" in lines[2]["explanation"]


def test_a_repeat_of_a_do_not_pay_line_is_held_and_says_so(tmp_path):
    """Found by the review: the changed-bank copy may come first. The checked copy is held too (as a duplicate of a
    line that is never paid, as for one vendor's repeats), and its reason says line 1 is held, not "not paid twice".
    Approving everything pays nothing and posts nothing."""
    store, runner, lines = run(tmp_path, [
        invoice("TF-8809", 18000, gstin=TF_GSTIN, bank={"account_number": "99900011122233", "ifsc": "HDFC0001234"}),
        invoice("TF-8809", 18000, vendor_id="V101")])
    assert [lines[1]["status"], lines[2]["status"], lines[2]["related_line"]] == ["HELD_FRAUD", "HELD_DUPLICATE", 1]
    why = lines[2]["explanation"]
    assert "Line 1 is held too (do not pay), so a person checks which copy, if either, is genuine" in why
    assert "not paid twice" not in why
    for p in approvals.pending_actions(store, runner.cfg, "g1"):
        approvals.record(store, "g1", p["item"]["item_key"], p["action"], "asha", True)
    provider = FakeProvider(tmp_path / "remote.db")
    settle_run(runner, provider)
    assert provider.conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0
    assert store.one("SELECT COUNT(*) AS n FROM journal WHERE run_id='g1'")["n"] == 0


def test_dates_in_two_financial_years_are_still_held_but_the_reason_says_so(tmp_path):
    a, b = invoice("TF-8810", 5000, vendor_id="V101"), invoice("TF-8810", 5000, gstin=TF_GSTIN)
    a["date"], b["date"] = "2026-03-30", "2026-04-02"
    _, _, lines = run(tmp_path, [a, b])
    assert lines[2]["status"] == "HELD_DUPLICATE"
    assert "different financial years" in lines[2]["explanation"]
    assert "most likely the same invoice" not in lines[2]["explanation"]


def test_a_resumed_run_still_finds_the_copy(tmp_path):
    """Found by the review: the twin used to be stored in the duplicate check's output, so a line whose duplicate check
    was saved by an older version, then resumed, was verified. It is now looked up when the bank check runs."""
    store, runner, _ = run(tmp_path, [invoice("TF-8811", 18000, vendor_id="V101"),
                                      invoice("TF-8811", 18000, gstin=TF_GSTIN)])
    with store.tx() as c:  # as if killed after line 2's duplicate check, with that step saved as main saved it
        c.execute("DELETE FROM steps WHERE run_id='g1' AND step IN ('resolve', 'decide', 'bank_check', 'post') AND "
                  "item_key=(SELECT item_key FROM items WHERE run_id='g1' AND line_no=2)")
        c.execute("UPDATE steps SET output_json=? WHERE run_id='g1' AND step='dedupe' AND item_key=(SELECT item_key "
                  "FROM items WHERE run_id='g1' AND line_no=2)", (json.dumps({"duplicate_of_line": None}),))
        c.execute("UPDATE items SET status='PENDING', decision_json=NULL WHERE run_id='g1' AND line_no=2")
    Runner(store, runner.cfg, "g1", tmp_path / "batch.json", runner.options).run()
    lines = {r["line"]: r for r in build_report(store, "g1")["lines"]}
    assert [lines[1]["status"], lines[2]["status"], lines[2]["related_line"]] == ["VERIFIED", "HELD_DUPLICATE", 1]


def test_an_account_holder_hold_is_kept(tmp_path):
    """V105 is V101 set up again, with another account on file, which the bank says someone else holds: do-not-pay,
    which outranks being a copy of line 1."""
    other = {"account_number": "60100200300105", "ifsc": "HDFC0001234"}
    names = tmp_path / "accounts.json"
    names.write_text(json.dumps({"accounts": {
        "60100200300101|HDFC0001234": {"status": "active", "name": "TARANGINI FREIGHT PRIVATE LIMITED"},
        "60100200300105|HDFC0001234": {"status": "active", "name": "RAVI KUMAR"}}}), encoding="utf-8")
    cfg_extra = {"bank_name_check": {"provider": "fake", "fake_fixture": str(names)}}
    _, _, lines = run(tmp_path, [invoice("TF-8812", 18000, vendor_id="V101"),
                                 invoice("TF-8812", 18000, vendor_id="V105", bank=other)],
                      extra_vendors=[{**COPY, "bank_account": {**other, "name": "TARANGINI FREIGHT PVT LTD"}}],
                      config=cfg_extra)
    assert [lines[1]["status"], lines[2]["status"], lines[2]["related_line"]] == ["VERIFIED", "HELD_FRAUD", None]
    assert "RAVI KUMAR" in lines[2]["explanation"]


def test_an_invoice_without_a_number_is_not_said_to_share_one(tmp_path):
    """Found by the review: invoices without a number are compared as bank lines are (date, description, amount), but
    the reason said "Same vendor, invoice number and amount"."""
    a, b = invoice(None, 18000, vendor_id="V101"), invoice(None, 18000, gstin=TF_GSTIN)
    _, _, lines = run(tmp_path, [a, b])
    assert lines[2]["status"] == "HELD_DUPLICATE" and lines[2]["related_line"] == 1
    assert "invoice number" not in lines[2]["explanation"] and "vendor ID" not in lines[2]["explanation"]
