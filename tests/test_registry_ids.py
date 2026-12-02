"""GSTIN and PAN checks (offline), and how they hold invoices. All IDs here are invented except the
GST documentation example 27AAPFU0939F1ZV; check characters were computed with an independent
implementation (python-stdnum), not with the code under test."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from settlebot import approvals
from settlebot.config import load_config
from settlebot.models import Decision, LineItem, Status
from settlebot.payments import FakeProvider
from settlebot.registry_ids import (ALPHABET, compact, gstin_check_char, gstin_problem, mask_pan, pan_of_gstin,
                                    pan_problem)
from settlebot.report import build_report
from settlebot.runner import Runner, settle_run
from settlebot.store import Store
from settlebot.vendors import check_invoice

ROOT = Path(__file__).resolve().parents[1]

DOCS_EXAMPLE = "27AAPFU0939F1ZV"
TARANGINI_KA = "29AAECT4821K1Z1"     # PAN AAECT4821K, Karnataka
TARANGINI_MH = "27AAECT4821K1Z5"     # same PAN, Maharashtra
TARANGINI_KA_2 = "29AAECT4821K2Z0"   # same PAN, second registration in Karnataka
OTHER_ENTITY = "29AAKFT7310B1ZA"     # a different PAN (a firm)


# ---- the ID checks on their own -----------------------------------------------------------------
@pytest.mark.parametrize("gstin", [DOCS_EXAMPLE, TARANGINI_KA, TARANGINI_MH, TARANGINI_KA_2, OTHER_ENTITY])
def test_valid_gstins_pass(gstin):
    assert gstin_problem(gstin) is None
    assert gstin_check_char(gstin[:14]) == gstin[14]


def test_gstin_as_people_type_it():
    assert gstin_problem(" 29 aaect 4821 k1z1 ") is None
    assert gstin_problem("29-AAECT-4821-K1Z1") is None
    assert compact("29 aaect.4821-k1z1") == TARANGINI_KA
    assert pan_of_gstin(TARANGINI_KA) == "AAECT4821K"


def test_every_single_character_typo_is_caught():
    """Luhn mod 36 catches any one wrong character, wherever it is."""
    for i in range(15):
        for ch in ALPHABET:
            if ch != TARANGINI_KA[i]:
                typo = TARANGINI_KA[:i] + ch + TARANGINI_KA[i + 1:]
                assert gstin_problem(typo), typo


@pytest.mark.parametrize("gstin, says", [
    ("27AAPFU0939F1ZO", "check character"),           # documentation example with the last character changed
    ("27AAPFU0939F1Z", "has 14 characters"),
    ("27AAPFU0939F1ZVV", "has 16 characters"),
    ("40AAECT4821K1ZH", "not a GST state code"),       # check character right, state code made up
    ("29AAEXT4821K1ZU", "4th letter"),                 # PAN holder type X does not exist
    ("29AAECT0000K1ZM", "serial number 0000"),
    ("29AAECT4821K0Z2", "13th character"),        # each of these has the right check character
    ("29AAECT4821K1DA", "14th character"),
    ("29ААECT4821K1Z1", "letters and digits"),         # Cyrillic А twice: looks identical, is not
    ("29AAEC14821K1Z1", "not in PAN format"),
])
def test_malformed_gstins_say_why(gstin, says):
    why = gstin_problem(gstin)
    assert why and says in why, why


@pytest.mark.parametrize("pan, ok", [
    ("AAECT4821K", True), ("aaect4821k", True), ("AAPFU0939F", True),
    ("AAECT4821", False), ("AAECT48211", False), ("AAEXT4821K", False), ("AAECT0000K", False),
])
def test_pan_shape(pan, ok):
    assert (pan_problem(pan) is None) == ok


def test_pan_is_masked_like_an_account_number():
    assert mask_pan("AAECT4821K") == "AAECTXXXXK"


# ---- what they do to an invoice -----------------------------------------------------------------
BANK = {"account_number": "60100200300101", "ifsc": "HDFC0001234", "name": "TARANGINI FREIGHT PVT LTD"}


def vendor(**ids):
    return {"V101": {"vendor_id": "V101", "legal_name": "Tarangini Freight Private Limited",
                     "bank_account": dict(BANK), "domains": ["taranginifreight.in"], **ids}}


def invoice(gstin=None, vendor_id="V101", bank=BANK):
    d = {"kind": "invoice", "invoice_no": "TF-1", "vendor_id": vendor_id, "date": "2026-10-10",
         "description": "Tarangini Freight", "amount_inr": 48000, "bank_account": dict(bank)}
    if gstin is not None:
        d["gstin"] = gstin
    return LineItem.from_dict(1, d)


def verified():
    return Decision(status=Status.VERIFIED, payee="Tarangini Freight Private Limited", account_code="5110",
                    account_name="Freight and carriage", explanation="Payee proven.")


def no_source():
    return Decision(status=Status.CANNOT_VERIFY, missing=["No source names a payee."], explanation="No source.")


def test_no_ids_anywhere_changes_nothing():
    d = check_invoice(invoice(), verified(), vendor(gstin=None))
    assert d.status == Status.VERIFIED and "GSTIN" not in d.explanation


def test_matching_gstin_passes_and_says_so():
    d = check_invoice(invoice(TARANGINI_KA), verified(), vendor(gstin=TARANGINI_KA))
    assert d.status == Status.VERIFIED
    assert f"GSTIN {TARANGINI_KA} matches the vendor's GSTIN on file" in d.explanation


def test_same_pan_in_another_state_passes_with_a_note():
    d = check_invoice(invoice(TARANGINI_MH), verified(), vendor(gstin=TARANGINI_KA))
    assert d.status == Status.VERIFIED
    assert "another registration of the same PAN" in d.explanation and "27 Maharashtra" in d.explanation


def test_gstin_checked_against_pan_on_file():
    d = check_invoice(invoice(TARANGINI_KA_2), verified(), vendor(pan="AAECT4821K"))
    assert d.status == Status.VERIFIED and "matches the vendor's PAN on file" in d.explanation


def test_gstin_of_another_entity_is_never_paid():
    d = check_invoice(invoice(OTHER_ENTITY), verified(), vendor(gstin=TARANGINI_KA))
    assert d.status == Status.HELD_FRAUD
    assert "different legal entity" in d.explanation and "Payment blocked" in d.explanation


def test_pan_on_file_is_masked_in_the_reason():
    d = check_invoice(invoice(OTHER_ENTITY), verified(), vendor(pan="AAECT4821K"))
    assert d.status == Status.HELD_FRAUD
    assert "AAECT4821K" not in d.explanation and "AAECTXXXXK" in d.explanation


def test_gstin_of_another_entity_outranks_a_missing_source():
    d = check_invoice(invoice(OTHER_ENTITY), no_source(), vendor(gstin=TARANGINI_KA))
    assert d.status == Status.HELD_FRAUD


def test_mistyped_gstin_on_invoice_is_held():
    d = check_invoice(invoice("29AAECT4821K1Z2"), verified(), vendor(gstin=TARANGINI_KA))
    assert d.status == Status.CANNOT_VERIFY
    assert any("check character" in m and "corrected invoice" in m for m in d.missing)


def test_mistyped_gstin_is_added_to_other_reasons():
    d = check_invoice(invoice("29AAECT4821K1Z2"), no_source(), vendor(gstin=TARANGINI_KA))
    assert d.status == Status.CANNOT_VERIFY and len(d.missing) == 2


def test_mistyped_gstin_under_unknown_vendor_lists_both_problems():
    d = check_invoice(invoice("29AAECT4821K1Z2", vendor_id="V999"), verified(), vendor())
    assert d.status == Status.CANNOT_VERIFY
    assert "not in the vendor master" in d.missing[0] and "check character" in d.missing[-1]


def test_malformed_vendor_master_gstin_holds_every_invoice_for_that_vendor():
    d = check_invoice(invoice(), verified(), vendor(gstin="29AAECT4821K1Z2"))
    assert d.status == Status.CANNOT_VERIFY and "Correct the vendor master" in d.missing[0]


def test_vendor_master_that_contradicts_itself_is_held():
    d = check_invoice(invoice(TARANGINI_KA), verified(), vendor(gstin=TARANGINI_KA, pan="AAKFT7310B"))
    assert d.status == Status.CANNOT_VERIFY and "contradicts itself" in d.missing[0]
    assert "AAKFT7310B" not in d.missing[0]


def test_changed_bank_details_still_win_over_a_bad_gstin():
    bank = dict(BANK, account_number="99887766554433")
    d = check_invoice(invoice("29AAECT4821K1Z2", bank=bank), verified(), vendor(gstin=TARANGINI_KA))
    assert d.status == Status.HELD_FRAUD and "Bank details" in d.explanation


def test_gstin_without_one_on_file_is_checked_for_format_only():
    d = check_invoice(invoice(TARANGINI_KA), verified(), vendor())
    assert d.status == Status.VERIFIED and "format only" in d.explanation


def test_duplicates_are_left_alone():
    dup = Decision(status=Status.HELD_DUPLICATE, related_line=1, explanation="Same invoice.")
    assert check_invoice(invoice(OTHER_ENTITY), dup, vendor(gstin=TARANGINI_KA)).status == Status.HELD_DUPLICATE


# ---- end to end: held invoices never reach payment ----------------------------------------------
def test_bad_or_foreign_gstin_never_reaches_payment(tmp_path):
    """Regression for the money path: even with a recorded approval, only the clean invoice is paid."""
    cfg = load_config(ROOT / "config.yaml")
    master = json.loads((ROOT / "data" / "vendor_master.json").read_text(encoding="utf-8"))
    vrl = next(v for v in master["vendors"] if v["vendor_id"] == "V001")
    vrl["gstin"] = "29AABCV5911R1ZN"
    (tmp_path / "vm.json").write_text(json.dumps(master), encoding="utf-8")
    cfg["vendor_master"] = str(tmp_path / "vm.json")
    base = {"kind": "invoice", "vendor_id": "V001", "date": "2026-10-05", "description": "VRL Logistics",
            "bank_account": vrl["bank_account"]}
    lines = [dict(base, invoice_no="A1", amount_inr=1000, gstin="29AABCV5911R1ZN"),   # matches
             dict(base, invoice_no="A2", amount_inr=2000, gstin="29AABCV5911R1ZP"),   # mistyped
             dict(base, invoice_no="A3", amount_inr=3000, gstin=OTHER_ENTITY)]        # another entity
    batch = tmp_path / "batch.json"
    batch.write_text(json.dumps(lines), encoding="utf-8")
    store = Store(tmp_path / "s.db")
    runner = Runner(store, cfg, "g1", batch, {"sources": ["fake"], "no_llm": True, "out_dir": str(tmp_path / "o")})
    runner.run()
    got = {r["line"]: r["status"] for r in build_report(store, "g1")["lines"]}
    assert got == {1: "VERIFIED", 2: "CANNOT_VERIFY", 3: "HELD_FRAUD"}
    assert [p["item"]["line_no"] for p in approvals.pending_actions(store, cfg, "g1")] == [1]
    for it in store.items("g1"):
        approvals.record(store, "g1", it["item_key"], "PAY", "asha", True)
    provider = FakeProvider(tmp_path / "remote.db")
    assert settle_run(runner, provider)["paid"] == 1
    assert provider.conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 1


# ---- matching on tax IDs: the GSTIN as the join key between invoice and vendor master ---------------
MEKHALA = "33AAMFM2468H1Z5"
MEKHALA_BANK = {"account_number": "70200300400102", "ifsc": "SBIN0004567", "name": "MEKHALA ROADLINES LLP"}


def two_vendors(**tarangini_ids):
    m = vendor(**({"gstin": TARANGINI_KA} | tarangini_ids))
    m["V102"] = {"vendor_id": "V102", "legal_name": "Mekhala Roadlines LLP", "gstin": MEKHALA,
                 "bank_account": dict(MEKHALA_BANK), "domains": ["mekhalaroadlines.com"]}
    return m


def test_invoice_without_vendor_id_is_matched_by_its_gstin():
    d = check_invoice(invoice(TARANGINI_KA, vendor_id=None), verified(), two_vendors())
    assert d.status == Status.VERIFIED and d.extra["vendor_id"] == "V101" and d.extra["vendor_found_by"] == "gstin"
    assert "is the GSTIN on file for vendor V101" in d.explanation


def test_invoice_without_vendor_id_is_matched_by_the_pan_in_its_gstin():
    d = check_invoice(invoice(TARANGINI_MH, vendor_id=""), verified(), two_vendors())
    assert d.status == Status.VERIFIED and d.extra["vendor_id"] == "V101"
    assert "carries the PAN on file for vendor V101" in d.explanation


def test_gstin_that_fits_two_vendor_records_picks_neither():
    m = two_vendors()
    m["V104"] = dict(m["V101"], vendor_id="V104", gstin=TARANGINI_MH)
    d = check_invoice(invoice("07AAECT4821K1Z7", vendor_id=None), verified(), m)
    assert d.status == Status.CANNOT_VERIFY and "vendor_id" not in d.extra
    assert any("more than one vendor record" in x and "V101" in x and "V104" in x for x in d.missing)


def test_gstin_that_fits_no_vendor_record_leaves_the_invoice_unmatched():
    d = check_invoice(invoice(OTHER_ENTITY, vendor_id=None), verified(), two_vendors())
    assert d.status == Status.CANNOT_VERIFY and d.missing[0] == "The invoice has no vendor ID."


def test_mistyped_gstin_never_matches_a_vendor():
    d = check_invoice(invoice("29AAECT4821K1Z2", vendor_id=None), verified(), two_vendors())
    assert d.status == Status.CANNOT_VERIFY and "vendor_found_by" not in d.extra
    assert any("check character" in x for x in d.missing)


def test_unknown_vendor_id_with_a_known_gstin_is_held_with_a_pointer():
    d = check_invoice(invoice(MEKHALA, vendor_id="V556"), no_source(), two_vendors())
    assert d.status == Status.CANNOT_VERIFY and "vendor_found_by" not in d.extra   # the ID on the invoice stands
    assert any("fits vendor V102 'Mekhala Roadlines LLP'" in x and "new ID" in x for x in d.missing)


def test_another_vendors_gstin_under_a_known_id_points_at_that_vendor():
    d = check_invoice(invoice(MEKHALA), verified(), two_vendors())
    assert d.status == Status.HELD_FRAUD
    assert "fits vendor V102" in d.explanation and "keyed wrongly" in d.explanation
    assert d.extra["gstin_fits_vendor"] == ["V102"]


def test_a_real_gstin_never_lets_a_lookalike_name_skip_its_hold():
    """Regression: matching by GSTIN must not bypass the lookalike check for invoices without a known ID."""
    d = check_invoice(LineItem.from_dict(1, {
        "kind": "invoice", "invoice_no": "X-1", "date": "2026-10-10",
        "description": "Tarangini Frieght Private Limited",
        "amount_inr": 61000, "gstin": TARANGINI_KA,
        "bank_account": {"account_number": "11112222333344", "ifsc": "KKBK0000001"}}), no_source(), two_vendors())
    assert d.status == Status.HELD_FRAUD and "imitates" in d.explanation


def test_vendor_found_by_gstin_still_needs_the_bank_details_on_file():
    bank = dict(BANK, account_number="99887766554433")
    d = check_invoice(invoice(TARANGINI_KA, vendor_id=None, bank=bank), verified(), two_vendors())
    assert d.status == Status.HELD_FRAUD and "Bank details" in d.explanation


def test_vendor_found_by_gstin_still_needs_the_live_name_to_match():
    other = Decision(status=Status.VERIFIED, payee="Tarangini Logistics Private Limited", explanation="Proven.")
    d = check_invoice(invoice(TARANGINI_KA, vendor_id=None), other, two_vendors())
    assert d.status == Status.CANNOT_VERIFY and "vendor master says" in d.missing[0]


def test_a_record_with_bad_or_contradictory_ids_is_never_matched():
    from settlebot.vendors import pan_on_file
    assert pan_on_file({"gstin": TARANGINI_KA}) == "AAECT4821K"
    assert pan_on_file({"gstin": TARANGINI_KA, "pan": "aaect 4821 k"}) == "AAECT4821K"
    assert pan_on_file({"gstin": "29AAECT4821K1Z2"}) is None
    assert pan_on_file({"gstin": TARANGINI_KA, "pan": "AAKFT7310B"}) is None
    assert pan_on_file({}) is None


def test_invoice_matched_by_gstin_is_paid_once_after_approval(tmp_path):
    cfg = load_config(ROOT / "config.yaml")
    master = json.loads((ROOT / "data" / "vendor_master.json").read_text(encoding="utf-8"))
    vrl = next(v for v in master["vendors"] if v["vendor_id"] == "V001")
    vrl["gstin"] = "29AABCV5911R1ZN"
    (tmp_path / "vm.json").write_text(json.dumps(master), encoding="utf-8")
    cfg["vendor_master"] = str(tmp_path / "vm.json")
    line = {"kind": "invoice", "invoice_no": "N1", "date": "2026-10-05", "description": "VRL Logistics",
            "amount_inr": 1000, "gstin": "29AABCV5911R1ZN", "bank_account": vrl["bank_account"]}
    batch = tmp_path / "batch.json"
    batch.write_text(json.dumps([line]), encoding="utf-8")
    store = Store(tmp_path / "s.db")
    runner = Runner(store, cfg, "g2", batch, {"sources": ["fake"], "no_llm": True, "out_dir": str(tmp_path / "o")})
    runner.run()
    assert build_report(store, "g2")["lines"][0]["status"] == "VERIFIED"
    key = store.items("g2")[0]["item_key"]
    approvals.record(store, "g2", key, "PAY", "asha", True)
    provider = FakeProvider(tmp_path / "remote.db")
    settle_run(runner, provider)
    settle_run(runner, provider)
    assert provider.conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 1


def test_gstin_on_file_for_another_company_holds_a_vendor_with_no_ids():
    """The vendor keyed in has no tax ID on file, but the master says the GSTIN is another company's."""
    m = two_vendors()
    m["V101"]["gstin"] = None
    d = check_invoice(invoice(MEKHALA), verified(), m)
    assert d.status == Status.HELD_FRAUD
    assert "on file for vendor V102 'Mekhala Roadlines LLP'" in d.explanation and "keyed wrongly" in d.explanation


def test_gstin_on_file_for_a_second_record_of_the_same_name_is_held_for_a_person():
    m = vendor()
    m["V105"] = dict(m["V101"], vendor_id="V105", gstin=TARANGINI_KA)
    d = check_invoice(invoice(TARANGINI_KA), verified(), m)
    assert d.status == Status.CANNOT_VERIFY and "another record with the same name" in d.missing[0]
