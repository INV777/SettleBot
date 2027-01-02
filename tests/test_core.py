"""Core behaviour on the problem statement's example, using fixture sources only."""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from settlebot.config import load_config
from settlebot.grounding import passage_in_body
from settlebot.models import LineItem
from settlebot.normalize import normalize_descriptor
from settlebot.report import build_report
from settlebot.runner import RunError, Runner
from settlebot.store import Store

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "tests" / "fixtures" / "pdf_example_bank_lines.json"


@pytest.fixture
def cfg():
    return load_config(ROOT / "config.yaml")


def run_fake(tmp_path, cfg, run_id="t1", input_path=EXAMPLE):
    store = Store(tmp_path / "state.db")
    Runner(store, cfg, run_id, input_path, {"sources": ["fake"], "out_dir": str(tmp_path / "out")}).run()
    return store


def test_identical_lines_get_distinct_keys():
    a = LineItem.from_dict(2, {"date": "2026-10-07", "description": "AWS EMEA", "amount_inr": 18500})
    b = LineItem.from_dict(3, {"date": "2026-10-07", "description": "AWS EMEA", "amount_inr": 18500})
    assert a.item_key("x") != b.item_key("x")


def test_normalize_strips_processor_and_city(cfg):
    n = normalize_descriptor("RAZ*SWIGGY BLR", cfg)
    assert (n["merchant"], n["processor"], n["city"]) == ("SWIGGY", "Razorpay", "BLR")
    n = normalize_descriptor("PAYTM*SHARMA TRD", cfg)
    assert (n["merchant"], n["processor"]) == ("SHARMA TRD", "Paytm")


@pytest.mark.parametrize("descriptor, merchant", [
    ("POS CAFÉ COFFEE DAY PUNE", "CAFÉ COFFEE DAY"),            # was looked up as "CAF COFFEE DAY"
    ("POS Cafe\u0301 Coffee Day PUNE", "CAFÉ COFFEE DAY"),      # the accent as a character of its own
    ("UPI/स्विगी", "स्विगी"),                                       # was looked up as nothing at all
    ("NEFT_A/B*C & CO.", "NEFT A B C & CO."), ("RAZ*SWIGGY BLR", "SWIGGY"),
])
def test_letters_outside_a_to_z_stay_in_the_merchant_name(cfg, descriptor, merchant):
    assert normalize_descriptor(descriptor, cfg)["merchant"] == merchant


def test_an_accented_name_matches_itself_and_never_the_plain_one(cfg):
    from settlebot.entities import corroborates, token_names
    cafe = "Run by Café Coffee Day Limited."
    assert corroborates("CAFÉ COFFEE DAY", "Café Coffee Day Limited", cafe)
    assert token_names(cafe, "CAFÉ COFFEE DAY") == ["Café Coffee Day Limited"]
    # One changed letter is how a payee is imitated, so an accent, or a Cyrillic letter, is a different name.
    for descriptor in ("SWÍGGY BLR", "SWIGG\u0423 BLR", "SW\u0406GGY BLR"):
        merchant = normalize_descriptor(descriptor, cfg)["merchant"]
        assert not corroborates(merchant, "Swiggy Limited", "Name of the Listed Entity Swiggy Limited")
        assert token_names("Swiggy Limited", merchant) == []
    assert not corroborates("CAF", "Café Limited", "Café Limited")   # "Café" used to be read as the word "CAF"


def test_an_accented_lookalike_of_a_known_payee_is_not_verified_as_it(tmp_path, cfg):
    batch = tmp_path / "in.json"
    batch.write_text(json.dumps([{"date": "2026-10-03", "description": "RAZ*SWÍGGY BLR", "amount_inr": 1240}]), "utf-8")
    [line] = build_report(run_fake(tmp_path, cfg, input_path=batch), "t1")["lines"]
    assert line["status"] == "CANNOT_VERIFY" and line["payee"] is None


def test_problem_statement_example(tmp_path, cfg):
    store = run_fake(tmp_path, cfg)
    lines = {r["line"]: r for r in build_report(store, "t1")["lines"]}
    assert lines[1]["status"] == "VERIFIED" and lines[1]["payee"] == "Swiggy Limited"
    assert lines[1]["account"] == "6110 Staff meals"
    assert lines[2]["status"] == "VERIFIED" and lines[2]["payee"] == "Amazon Web Services EMEA SARL"
    assert lines[2]["account"] == "6420 Cloud hosting"
    assert lines[3]["status"] == "HELD_DUPLICATE" and lines[3]["related_line"] == 2
    assert lines[4]["status"] == "CANNOT_VERIFY" and lines[4]["payee"] is None
    assert lines[4]["missing"]
    # Only the two verified lines are posted; the duplicate and the unknown payee are not.
    assert store.one("SELECT COUNT(*) AS n FROM journal WHERE run_id='t1'")["n"] == 2
    # Every verified fact carries a citation with a URL, a passage and a retrieval date.
    for n in (1, 2):
        c = lines[n]["citations"][0]
        assert c["source_url"] and c["field_or_passage"] and c["retrieved_at"]


def test_rerun_same_run_id_changes_nothing(tmp_path, cfg):
    store = run_fake(tmp_path, cfg)
    ledger_rows = store.one("SELECT COUNT(*) AS n FROM ledger")["n"]
    run_fake(tmp_path, cfg)  # same run-id, same input
    assert store.one("SELECT COUNT(*) AS n FROM journal")["n"] == 2
    assert store.one("SELECT COUNT(*) AS n FROM ledger")["n"] == ledger_rows  # no new calls at all


def test_run_id_cannot_be_reused_for_other_input(tmp_path, cfg):
    run_fake(tmp_path, cfg)
    other = tmp_path / "other.json"
    other.write_text(json.dumps([{"date": "2026-10-10", "description": "X", "amount_inr": 1}]))
    with pytest.raises(RunError):
        run_fake(tmp_path, cfg, input_path=other)


def test_grounding_rejects_passage_not_in_source():
    body = json.dumps({"name": "Swiggy Limited"})
    assert passage_in_body("Swiggy Limited", body)
    assert not passage_in_body("Swiggy Private Limited", body)


def test_cost_limit_fails_closed(tmp_path, cfg):
    cfg["limits"]["max_cost_inr"] = 0.0  # nothing may be spent
    store = run_fake(tmp_path, cfg)
    statuses = [r["status"] for r in build_report(store, "t1")["lines"]]
    assert statuses == ["CANNOT_VERIFY", "CANNOT_VERIFY", "HELD_DUPLICATE", "CANNOT_VERIFY"]
    assert store.one("SELECT COUNT(*) AS n FROM journal")["n"] == 0


@pytest.mark.parametrize("limits", [{"max_cost_inr": 0.0}, {"max_time_seconds": 0}])
def test_repeating_a_run_stopped_at_a_limit_never_makes_it_finished(tmp_path, cfg, limits):
    """The status came from the current process only. Repeating the command skipped the lines the limit had cut off, so
    nothing hit it again and the run was recorded as DONE with those lines never verified."""
    cut_off = {**cfg, "limits": {**cfg["limits"], **limits}}
    for used in (cut_off, cut_off, cfg):                      # also when it is repeated with room to spare
        store = run_fake(tmp_path, used)
        report = build_report(store, "t1")
        assert report["status"] == "LIMIT_REACHED"
        assert [r["status"] for r in report["lines"]][:2] == ["CANNOT_VERIFY", "CANNOT_VERIFY"]
    store = run_fake(tmp_path, cfg, run_id="t2")               # a line that can't be verified for another reason
    assert build_report(store, "t2")["status"] == "DONE"


INVOICES = ROOT / "tests" / "fixtures" / "invoices_sample.json"


def test_invoices_bank_change_duplicate_and_unknown_vendor(tmp_path, cfg):
    store = run_fake(tmp_path, cfg, run_id="inv", input_path=INVOICES)
    lines = {r["line"]: r for r in build_report(store, "inv")["lines"]}
    assert lines[1]["status"] == "VERIFIED" and lines[1]["account"] == "5110 Freight and carriage"
    assert lines[2]["status"] == "HELD_FRAUD"
    assert "33330000999999" not in lines[2]["explanation"]          # account numbers are masked
    assert lines[3]["status"] == "HELD_DUPLICATE" and lines[3]["related_line"] == 1  # INV-0101 == INV-101
    assert lines[4]["status"] == "CANNOT_VERIFY"                     # vendor not in master
    assert store.one("SELECT COUNT(*) AS n FROM journal WHERE run_id='inv'")["n"] == 1


def test_duplicate_explanation_fits_the_line_kind(tmp_path, cfg):
    inv = {r["line"]: r for r in build_report(run_fake(tmp_path / "a", cfg, run_id="inv", input_path=INVOICES),
                                               "inv")["lines"]}
    assert "invoice number" in inv[3]["explanation"] and "descriptor" not in inv[3]["explanation"]
    bank = {r["line"]: r for r in build_report(run_fake(tmp_path / "b", cfg), "t1")["lines"]}
    assert "descriptor" in bank[3]["explanation"]


def _batch(tmp_path, content) -> Path:
    path = tmp_path / "in.json"
    path.write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf-8")
    return path


@pytest.mark.parametrize("amount, says", [
    (-48000, "more than zero"), (0, "more than zero"), (0.004, "more than zero"), ("-5", "more than zero"),
    (True, "plain number"), (float("nan"), "plain number"), (float("inf"), "plain number"),
    ("1,18,500.00", "plain number"), ([5], "plain number"), (None, "missing amount_inr"), (1e18, "too large"),
])
def test_an_amount_that_is_not_a_payment_stops_the_batch(tmp_path, cfg, capsys, amount, says):
    """A negative or zero invoice was verified, approved and "paid", and NaN crashed half-way through the run."""
    import main as cli
    lines = [{"date": "2026-10-03", "description": "RAZ*SWIGGY BLR", "amount_inr": 1240},
             {"kind": "invoice", "invoice_no": "N-1", "vendor_id": "V001", "date": "2026-10-05",
              "description": "VRL Logistics", "amount_inr": amount}]
    assert cli.main(["run", str(_batch(tmp_path, lines)), "--run-id", "t1", "--fake", "--db", str(tmp_path / "s.db"),
                     "--out", str(tmp_path / "o"), "--config", str(ROOT / "config.yaml")]) == 2
    err = capsys.readouterr().err
    assert err.startswith("error: line 2: ") and says in err
    assert Store(tmp_path / "s.db").one("SELECT 1 FROM runs") is None      # nothing half-started


@pytest.mark.parametrize("content, says", [
    ("{not json", "not valid JSON"), ("7", "not a list"), ('["x"]', "line 1: expected an object"),
    ([{"amount_inr": 5, "kind": "credit"}], "kind is 'credit'"),
])
def test_a_batch_that_cannot_be_read_is_explained(tmp_path, cfg, content, says):
    with pytest.raises(RunError, match=says):
        Runner(Store(tmp_path / "s.db"), cfg, "t1", _batch(tmp_path, content), {"sources": ["fake"]})
    (tmp_path / "utf16.json").write_bytes("[]".encode("utf-16"))
    with pytest.raises(RunError, match="not valid JSON"):
        Runner(Store(tmp_path / "s.db"), cfg, "t1", tmp_path / "utf16.json", {"sources": ["fake"]})
    with pytest.raises(RunError, match="can't open"):
        Runner(Store(tmp_path / "s.db"), cfg, "t1", tmp_path / "none.json", {"sources": ["fake"]})


def test_a_run_from_before_the_checks_can_still_be_finished(tmp_path, cfg, monkeypatch):
    """Its good invoices stay payable; one of zero or less is never sent."""
    from settlebot import approvals, models
    from settlebot.payments import FakeProvider
    from settlebot.runner import settle_run
    good = json.loads(INVOICES.read_text(encoding="utf-8"))[0]
    refund = {"date": "2026-10-03", "description": "RAZ*SWIGGY BLR", "amount_inr": -50}
    path = _batch(tmp_path, [good, {**good, "invoice_no": "NEG-1", "amount_inr": -48000}, refund])
    options = {"sources": ["fake"], "no_llm": True, "out_dir": str(tmp_path / "out")}
    store = Store(tmp_path / "s.db")
    with monkeypatch.context() as m:
        m.setattr(models, "_amount", lambda line_no, value: float(value))     # as it was
        Runner(store, cfg, "old", path, options).run()
    for item in store.items("old")[:2]:
        approvals.record(store, "old", item["item_key"], "PAY", "asha", True)
    provider = FakeProvider(tmp_path / "remote.db")
    runner = Runner(store, cfg, "old", path, options)
    runner.run()
    assert settle_run(runner, provider)["paid"] == 1
    assert [r[0] for r in provider.conn.execute("SELECT amount FROM orders")] == [4800000]
    with pytest.raises(RunError, match="line 2"):
        Runner(store, cfg, "new", path, options)


def test_the_kind_of_a_line_is_read_in_any_case(tmp_path, cfg):
    """"Invoice" was not "invoice", so the line skipped every invoice check: a changed bank account came back verified,
    and a repeated invoice number was not noticed."""
    lines = json.loads(INVOICES.read_text(encoding="utf-8"))
    for line in lines:
        line["kind"] = " Invoice "
    got = run_fake(tmp_path, cfg, "caps", _batch(tmp_path, lines))
    want = run_fake(tmp_path, cfg, "plain", INVOICES)
    assert [r["status"] for r in got.items("caps")] == [r["status"] for r in want.items("plain")]
    assert {r["kind"] for r in got.items("caps")} == {"invoice"}
    assert {LineItem.from_dict(1, {"amount_inr": 5, "kind": k}).kind for k in ("bank", "Bank Line", "bank-line")} == {"bank_line"}


def test_model_tokens_are_priced_in_rupees(tmp_path, cfg):
    """Regression: a broken price block once logged every Claude call at INR 0, so the cost cap ignored it."""
    from settlebot.ledger import Ledger
    p = cfg["llm"]["price_inr_per_mtok"]
    assert p["input"] > 0 and p["output"] > 0
    ledger = Ledger(Store(tmp_path / "state.db"), "x", cfg)
    assert ledger.llm_inr(1_000_000, 0) == pytest.approx(p["input"])
    assert ledger.llm_inr(800, 120) > 0


def test_lookalike_sender_domain_and_vendor_name_are_blocked(tmp_path, cfg):
    store = run_fake(tmp_path, cfg, run_id="lk", input_path=INVOICES)
    lines = {r["line"]: r for r in build_report(store, "lk")["lines"]}
    assert lines[1]["status"] == "VERIFIED"                       # real domain on file
    assert lines[5]["status"] == "HELD_FRAUD"                     # vrlgr0up.in imitates vrlgroup.in
    assert "vrlgroup.in" in lines[5]["explanation"]
    assert lines[6]["status"] == "HELD_FRAUD"                     # 'VRL Logistlcs' under unknown vendor id
    assert "V001" in lines[6]["explanation"]
    assert "('o' changed to '0')" in lines[5]["explanation"]


def test_a_lookalike_sender_domain_in_cyrillic_or_punycode_is_blocked(tmp_path, cfg):
    """Regression: a sender address with a Cyrillic о (billing@vrlgrоup.in), or the same domain in punycode as mail
    headers carry it, gave no domain to compare, so the invoice was VERIFIED and payable. Only 0 for o was held."""
    real = json.loads(INVOICES.read_text(encoding="utf-8"))[0]                  # V001, bank details on file
    senders = ["billing@vrlgr\u043eup.in", "VRL Billing <billing@vrlgr\u043eup.in>", "billing@xn--vrlgrup-ejg.in",
               "billing@VRLGR\u041eUP.IN", "accounts@vrlgroup.in", "Accounts <accounts@vrlgroup.in>",
               "billing@vrlgr\u043eup.in, accounts@vrlgroup.in", '"accounts@vrlgroup.in" <billing@vrlgr0up.in>']
    batch = [dict(real, invoice_no=f"CY-{n}", sender_email=s) for n, s in enumerate(senders, 1)]
    store = run_fake(tmp_path, cfg, run_id="cy", input_path=_batch(tmp_path, batch))
    lines = {r["line"]: r for r in build_report(store, "cy")["lines"]}
    for n in (1, 2, 3, 4):
        assert lines[n]["status"] == "HELD_FRAUD", senders[n - 1]
        assert "imitates V001's domain on file 'vrlgroup.in' ('o' changed to Cyrillic '\u043e')" in lines[n]["explanation"]
    assert "sent from 'xn--vrlgrup-ejg.in', the coded form of 'vrlgr\u043eup.in', which imitates" in lines[3]["explanation"]
    assert lines[5]["status"] == lines[6]["status"] == "VERIFIED"   # the vendor's own domain, as before
    assert lines[7]["status"] == lines[8]["status"] == "HELD_FRAUD"  # a real address beside it, or quoted, hid it
    assert "('o' changed to Cyrillic '\u043e')" in lines[7]["explanation"]
    assert "sent from 'vrlgr0up.in', which imitates" in lines[8]["explanation"]
    from settlebot import approvals
    assert [(a["action"], a["item"]["line_no"]) for a in approvals.pending_actions(store, cfg, "cy")] == \
        [("PAY", 5), ("PAY", 6)]                                     # no payment action for a held line


def test_a_character_no_domain_can_hold_in_the_sender_domain_holds_the_invoice(tmp_path, cfg):
    """Regression: a Devanagari danda (Unicode lists it as looking like l) or a zero width space inside the sender's
    domain stopped it being read, so nothing was compared with the vendor's domain on file and the invoice was VERIFIED
    and payable: behind a display name, beside a second look-alike letter, or after the vendor's own domain, where it
    hid the rest ('vrlgroup.in', a zero width space, '.evil.com' read as the vendor's). Such an invoice goes to a
    person, and a stronger hold still comes first."""
    real = json.loads(INVOICES.read_text(encoding="utf-8"))[0]                  # V001, vrlgroup.in on file
    senders = ["billing@vr\u0964gr\u043eup.in", "VRL Billing <billing@vr\u0964group.in>",
               "VRL Billing <billing@vrlgroup.in\u200bfo>", "billing@vrlgroup.in\u200b.evil.com",
               "billing@vrlgroup.in\u2024evil.com", '"accounts@vrlgroup.in" <billing@vr|group.in>',
               "accounts@vrlgroup.in!", "billing@vr\u0964group.in", "billing@vr\u0964gr\u043eup.in, billing@vrlgr0up.in"]
    batch: list[dict] = [dict(real, invoice_no=f"UN-{n}", sender_email=s) for n, s in enumerate(senders, 1)]
    batch.append(dict(real, invoice_no="UN-10", sender_email=senders[0],                 # changed bank details too
                      bank_account={"account_number": "11112222333344", "ifsc": "HDFC0000123"}))
    batch.append(dict(real, invoice_no="", sender_email=senders[0]))                      # no invoice number too
    store = run_fake(tmp_path, cfg, run_id="un", input_path=_batch(tmp_path, batch))
    lines = {r["line"]: r for r in build_report(store, "un")["lines"]}
    shown = {1: "vr\u0964gr\u043eup.in' holds '\u0964' (U+0964, Devanagari danda)",
             2: "vr\u0964group.in' holds '\u0964' (U+0964, Devanagari danda)",
             3: "vrlgroup.in<U+200B>fo' holds U+200B (zero width space)",
             4: "vrlgroup.in<U+200B>.evil.com' holds U+200B (zero width space)",
             5: "vrlgroup.in\u2024evil.com' holds '\u2024' (U+2024, One dot leader)",
             6: "vr|group.in' holds '|' (U+007C, Vertical line)"}
    for n, says in shown.items():
        assert lines[n]["status"] == "CANNOT_VERIFY", senders[n - 1]
        assert lines[n]["missing"] == [f"The sender's domain '{says}, which no domain can hold, so it was not compared "
                                       "with V001's domain on file 'vrlgroup.in'. Check who sent this invoice through a "
                                       "contact on file before paying."], lines[n]["missing"]
        assert lines[n]["explanation"] == "The sender's domain can't be read. Held for a person."
    assert lines[7]["status"] == "VERIFIED"                          # a character after the whole domain: the vendor's
    assert [lines[n]["status"] for n in (8, 9, 10)] == ["HELD_FRAUD"] * 3   # stronger holds come first, as before
    assert "imitates V001's domain on file 'vrlgroup.in' ('l' changed to Devanagari '\u0964')" in lines[8]["explanation"]
    assert "sent from 'vrlgr0up.in', which imitates" in lines[9]["explanation"]
    assert "Bank details on this invoice" in lines[10]["explanation"]
    assert lines[11]["status"] == "CANNOT_VERIFY" and len(lines[11]["missing"]) == 2
    assert "no invoice number" in lines[11]["missing"][0] and "which no domain can hold" in lines[11]["missing"][1]
    from settlebot import approvals
    assert [(a["action"], a["item"]["line_no"]) for a in approvals.pending_actions(store, cfg, "un")] == [("PAY", 7)]


def test_a_lookalike_in_greek_armenian_or_look_alike_latin_letters_is_blocked(tmp_path, cfg):
    """Regression: only Cyrillic letters were read as the Latin letters they look like. A sender address with two Greek
    letters (billing@vrlgrουp.in), two Armenian ones, a Latin script ɡ beside a Greek ο, or their punycode, and a vendor
    name in four Greek capitals under an unknown vendor ID, were VERIFIED and payable."""
    rows = json.loads(INVOICES.read_text(encoding="utf-8"))
    real = rows[0]                                                                # V001, bank details on file
    senders = ["billing@vrlgr\u03bf\u03c5p.in", "billing@xn--vrlgrp-m0e2c.in", "billing@vrlgr\u0585\u057dp.in",
               "Billing <billing@vrl\u0261r\u03bfup.in>", "accounts@vrlgroup.in"]
    batch = [dict(real, invoice_no=f"GR-{n}", sender_email=s) for n, s in enumerate(senders, 1)]
    batch.append(dict(rows[5], invoice_no="GR-6", description="VRL L\u039fG\u0399S\u03a4\u0399CS LIMITED",
                      vendor_name="VRL L\u039fG\u0399S\u03a4\u0399CS LIMITED"))   # V777, not in the master
    store = run_fake(tmp_path, cfg, run_id="gr", input_path=_batch(tmp_path, batch))
    lines = {r["line"]: r for r in build_report(store, "gr")["lines"]}
    greek = "'o' changed to Greek '\u03bf' and 'u' changed to Greek '\u03c5'"
    for n, why in ((1, greek), (2, greek), (3, "'o' changed to Armenian '\u0585' and 'u' changed to Armenian '\u057d'"),
                   (4, "'g' changed to '\u0261' (Latin small letter script g) and 'o' changed to Greek '\u03bf'")):
        assert lines[n]["status"] == "HELD_FRAUD", senders[n - 1]
        assert f"imitates V001's domain on file 'vrlgroup.in' ({why}" in lines[n]["explanation"]
    assert "sent from 'xn--vrlgrp-m0e2c.in', the coded form of 'vrlgr\u03bf\u03c5p.in', which imitates" in lines[2]["explanation"]
    assert lines[5]["status"] == "VERIFIED"                                       # the vendor's own domain
    assert lines[6]["status"] == "HELD_FRAUD"
    assert "imitates vendor V001 'VRL Logistics Limited' (look-alike characters in the name: 'O' changed to Greek " \
        "'\u039f', 'I' changed to Greek '\u0399' twice and 'T' changed to Greek '\u03a4')" in lines[6]["explanation"]
    from settlebot import approvals
    assert [(a["action"], a["item"]["line_no"]) for a in approvals.pending_actions(store, cfg, "gr")] == [("PAY", 5)]


def test_a_lookalike_with_a_letter_nfkc_changes_is_blocked(tmp_path, cfg):
    """Regression: NFKC turned a Greek lunate sigma ϲ (looks like c) into ς before the look-alike table was read, and
    its capital Ϲ into Σ. So a V002 bill from billing@tϲiεxpress.in, billing@TϹIΕXPRESS.IN or billing@tϲıexpress.in
    (two changed letters, past the one-letter edit) was VERIFIED and payable, and 'VRL LΟGΙSTIϹS LIMITED' under an
    unknown vendor ID wasn't held as an imitation of V001. So was billing@tcı̇express.in: a dotless ı with a dot above."""
    rows = json.loads(INVOICES.read_text(encoding="utf-8"))
    tci = dict(rows[1], description="TCI Express",                                 # V002 with its bank details on file
               bank_account={"account_number": "00020456780002", "ifsc": "ICIC0000020", "name": "TCI EXPRESS LIMITED"})
    senders = ["billing@t\u03f2i\u03b5xpress.in", "billing@T\u03f9I\u0395XPRESS.IN", "billing@t\u03f2\u0131express.in",
               "accounts@tciexpress.in", "billing@tc\u0131\u0307express.in"]
    batch = [dict(tci, invoice_no=f"LS-{n}", sender_email=s) for n, s in enumerate(senders, 1)]
    batch.append(dict(rows[5], invoice_no="LS-6", description="VRL L\u039fG\u0399STI\u03f9S LIMITED",
                      vendor_name="VRL L\u039fG\u0399STI\u03f9S LIMITED"))   # V777, not in the master
    store = run_fake(tmp_path, cfg, run_id="ls", input_path=_batch(tmp_path, batch))
    lines = {r["line"]: r for r in build_report(store, "ls")["lines"]}
    greek = "'c' changed to Greek '\u03f2' and 'e' changed to Greek '\u03b5'"
    for n, why in ((1, greek), (2, greek), (3, "'c' changed to Greek '\u03f2' and 'i' changed to '\u0131' (Latin small "
                                                "letter dotless i)")):
        assert lines[n]["status"] == "HELD_FRAUD", senders[n - 1]
        assert f"imitates V002's domain on file 'tciexpress.in' ({why})" in lines[n]["explanation"]
    assert lines[4]["status"] == "VERIFIED"                                       # the vendor's own domain
    assert lines[5]["status"] == "HELD_FRAUD"      # a dotless \u0131 with a dot above renders as i (UTS #39 section 5.4)
    assert "imitates V002's domain on file 'tciexpress.in' ('i' changed to '\u0131\u0307' (Latin small letter dotless i, " \
        "Combining dot above))" in lines[5]["explanation"]
    assert lines[6]["status"] == "HELD_FRAUD"
    assert "imitates vendor V001 'VRL Logistics Limited' (look-alike characters in the name: 'O' changed to Greek " \
        "'\u039f', 'I' changed to Greek '\u0399' and 'C' changed to Greek '\u03f9')" in lines[6]["explanation"]
    from settlebot import approvals
    assert [(a["action"], a["item"]["line_no"]) for a in approvals.pending_actions(store, cfg, "ls")] == [("PAY", 4)]


def test_unverified_descriptor_that_resembles_known_payee_says_so(tmp_path, cfg):
    p = tmp_path / "lines.json"
    p.write_text(json.dumps([
        {"date": "2026-10-03", "description": "RAZ*SWIGGY BLR", "amount_inr": 1240},
        {"date": "2026-10-04", "description": "RAZ*SW1GGY BLR", "amount_inr": 990},
    ]))
    store = run_fake(tmp_path, cfg, run_id="sw", input_path=p)
    lines = {r["line"]: r for r in build_report(store, "sw")["lines"]}
    assert lines[2]["status"] == "CANNOT_VERIFY" and lines[2]["payee"] is None
    assert any("resembles known payee 'Swiggy Limited'" in m for m in lines[2]["missing"])


def test_second_run_with_same_responses_keeps_its_own_cache(tmp_path, cfg):
    """Regression: evidence ids ignored the run, so a second run's identical responses were dropped
    (INSERT OR IGNORE) and a crash in that run would have paid for the same calls again."""
    store = Store(tmp_path / "state.db")
    for run_id in ("first", "second"):
        Runner(store, cfg, run_id, EXAMPLE, {"sources": ["fake"], "out_dir": str(tmp_path / "out")}).run()
    a = store.row("SELECT COUNT(*) AS n FROM evidence WHERE run_id='first'")["n"]
    b = store.row("SELECT COUNT(*) AS n FROM evidence WHERE run_id='second'")["n"]
    assert a > 0 and a == b
    # A restart of the second run finds every response in its own cache: no new source calls.
    before = store.row("SELECT COUNT(*) AS n FROM ledger WHERE run_id='second' AND cache_hit=0")["n"]
    with store.tx() as c:
        c.execute("DELETE FROM steps WHERE run_id='second' AND step IN ('resolve', 'decide', 'bank_check', 'post')")
    Runner(store, cfg, "second", EXAMPLE, {"sources": ["fake"], "out_dir": str(tmp_path / "out")}).run()
    after = store.row("SELECT COUNT(*) AS n FROM ledger WHERE run_id='second' AND cache_hit=0")["n"]
    assert after == before


def test_same_invoice_number_with_new_amount_is_held(tmp_path, cfg):
    """Found by the evaluation suite: a re-sent invoice with a changed amount was VERIFIED and payable."""
    lines = [
        {"kind": "invoice", "invoice_no": "INV-101", "vendor_id": "V001", "date": "2026-10-05",
         "description": "VRL Logistics", "amount_inr": 48000,
         "bank_account": {"account_number": "50100123450001", "ifsc": "HDFC0000123"}},
        {"kind": "invoice", "invoice_no": "INV-0101", "vendor_id": "V001", "date": "2026-10-20",
         "description": "VRL Logistics", "amount_inr": 52000,
         "bank_account": {"account_number": "50100123450001", "ifsc": "HDFC0000123"}},
    ]
    path = tmp_path / "revised.json"
    path.write_text(json.dumps(lines), encoding="utf-8")
    store = run_fake(tmp_path, cfg, run_id="rev", input_path=path)
    rows = {r["line"]: r for r in build_report(store, "rev")["lines"]}
    assert rows[1]["status"] == "VERIFIED"
    assert rows[2]["status"] == "HELD_DUPLICATE" and rows[2]["related_line"] == 1
    assert "52,000.00" in rows[2]["explanation"] and "48,000.00" in rows[2]["explanation"]


def test_known_name_under_new_vendor_id_says_so(tmp_path, cfg):
    """Found by the evaluation suite: the note only stripped 'Limited', not 'Private Limited' or 'LLP'."""
    from settlebot.lookalike import core_name
    assert core_name("Tarangini Freight Private Limited") == core_name("Tarangini Freight") == "TARANGINI FREIGHT"
    assert core_name("Mekhala Roadlines LLP") == "MEKHALA ROADLINES"


def test_explanations_name_sources_in_plain_words(tmp_path, cfg):
    """An explanation used to read 'fake (registry.legal_name) states ...', and a note 'fake: no record for ...'."""
    lines = {r["line"]: r for r in build_report(run_fake(tmp_path, cfg), "t1")["lines"]}
    assert ('A test fixture record states "Legal name: Swiggy Limited", naming the payee Swiggy Limited.'
            in lines[1]["explanation"])
    assert "Test fixture: no record for 'SHARMA TRD'" in lines[4]["missing"]
    for line in lines.values():
        text = " ".join([line["explanation"] or ""] + line["missing"])
        assert "fake" not in text and "registry.legal_name" not in text
    # The citation keeps the source's own name and the exact field, for the evidence viewer and report.json.
    c = lines[1]["citations"][0]
    assert (c["source"], c["field"]) == ("fake", "registry.legal_name")


def test_every_source_has_a_plain_name():
    from settlebot import bank_names, rechecks  # noqa: F401  (they define the bank-holder and re-check sources)
    from settlebot.sources import crustdata, fake  # noqa: F401
    from settlebot.sources.base import LABELS, Source

    def subclasses(cls):
        for sub in cls.__subclasses__():
            yield sub
            yield from subclasses(sub)
    names = {c.name for c in subclasses(Source) if c.__module__.startswith("settlebot.")} - {"base"}
    assert names >= {"fake", "crustdata_web", "crustdata_identify", "fake_account_names", "fake_vendor_status"}
    assert names <= set(LABELS), f"no plain name for {sorted(names - set(LABELS))}"
    for name, (label, record) in LABELS.items():
        assert label != name and record.startswith(("a ", "an ", "Claude"))


def test_every_step_and_call_has_a_plain_name():
    """The console's list of calls showed the ledger's internal names ("resolve", "pay", "Web search live" next to
    "Crustdata (replay)"). Every step and call the code records now has a plain name, which the page reads from
    /api/info, so a new call can't appear under its internal name."""
    from settlebot import llm
    from settlebot.ledger import CALL_LABELS
    from settlebot.runner import STEP_LABELS, STEPS

    code = "\n".join(p.read_text(encoding="utf-8") for p in (ROOT / "settlebot").rglob("*.py"))
    steps = set(re.findall(r"""\bstep\s*=\s*["'](\w+)["']""", code)) | set(STEPS)
    calls = set(re.findall(r"""\bop\s*=\s*["'](\w+)["']""", code))
    # A Claude call is recorded under its tool's name (op=tool["name"]): every tool passed to call_tool.
    tools = {str(getattr(llm, t)["name"]) for t in re.findall(r"\.call_tool\(\s*(\w+)", code)}
    assert tools >= {"record_payee", "choose_account"}
    calls |= tools
    assert steps >= {"resolve", "decide", "bank_check", "pay", "recheck"}           # the search finds what it should
    assert calls >= {"company_identify", "web_search_live", "lookup", "create_order", "adopt_existing_order"}
    assert steps <= set(STEP_LABELS), f"no plain name for step {sorted(steps - set(STEP_LABELS))}"
    assert calls <= set(CALL_LABELS), f"no plain name for call {sorted(calls - set(CALL_LABELS))}"
    for name, label in {**STEP_LABELS, **CALL_LABELS}.items():
        assert label[0].isupper() and "_" not in label, (name, label)
    assert "live" not in CALL_LABELS["web_search_live"].lower()   # it sat next to "Crustdata (replay)"


def test_quoted_passage_is_cut_at_a_word_and_says_so():
    from settlebot.runner import says, shorten
    long = "Name of the Listed Entity Swiggy Limited 3. Year of incorporation 2013 " + "Registered office " * 12
    cut = shorten(long)
    assert len(long) > 160 and cut.endswith("…") and len(cut) <= 161
    assert long.startswith(cut[:-1]) and long[len(cut) - 1] == " "    # a whole word, never half of one
    assert shorten("Legal name: Swiggy Limited") == "Legal name: Swiggy Limited"
    exact = "word " * 31 + "Agent and more"                   # the cut falls right after a whole word: kept
    assert shorten(exact) == "word " * 31 + "Agent…"
    for odd in ("x" * 200, " " + "y" * 200, ": " + "z" * 200):  # no word to end at: a plain cut, never empty
        assert shorten(odd) == odd[:160] + "…"
    snippet = {"source": "crustdata_web", "field": "results[2].snippet", "passage": "Swiggy Limited is ..."}
    assert says(snippet) == "A Crustdata web search result states"
    title = {"source": "crustdata_web", "field": "results[0].title", "passage": "Swiggy Limited",
             "extra": {"title": "Swiggy Limited"}}
    assert says(title) == "A Crustdata web search result is titled"
    # Claude may quote part of a title; that is not what the page is titled.
    part = {**title, "passage": "GrabPay Malaysia Berhad", "extra": {"title": "Grab: GrabPay Malaysia Berhad app"}}
    assert says(part) == "A Crustdata web search result states"
    assert says({"source": "fake", "field": None, "passage": "Legal name: Swiggy Limited"}) == "A test fixture record states"


def test_the_ledger_file_is_not_rewritten_for_every_line(tmp_path, cfg, monkeypatch):
    """It is written whole each time, so 1,800 lines spent most of their time on it. The end always writes all of it."""
    import json as j
    from pathlib import Path as P
    lines = [{"date": "2026-10-03", "description": f"SWIGGY {i}", "amount_inr": 10 + i} for i in range(60)]
    (tmp_path / "b.json").write_text(j.dumps(lines), encoding="utf-8")
    store, written, real = Store(tmp_path / "s.db"), [], P.replace
    runner = Runner(store, cfg, "r", tmp_path / "b.json", {"sources": ["fake"], "no_llm": True, "out_dir": str(tmp_path / "o")})
    monkeypatch.setattr(P, "replace", lambda self, to: (written.append(to), real(self, to))[1])
    runner.run()
    rows = store.row("SELECT COUNT(*) AS n FROM ledger WHERE run_id='r'")["n"]
    assert 2 <= len(written) < 60
    assert len(runner.ledger_path().read_text(encoding="utf-8").splitlines()) == rows > 0


def test_store_row_returns_the_row_an_aggregate_always_gives(tmp_path):
    """Store.row is for queries that always return a row. With nothing in the table it still gives the zero."""
    store = Store(tmp_path / "s.db")
    assert store.row("SELECT COUNT(*) AS n FROM ledger WHERE run_id=?", ("none",))["n"] == 0
    assert store.total_cost("none") == 0.0


def test_store_row_names_the_query_that_found_nothing(tmp_path):
    """Where one() returns None, row() says which query came back empty, instead of a TypeError on the next line."""
    store = Store(tmp_path / "s.db")
    assert store.one("SELECT * FROM runs WHERE run_id=?", ("none",)) is None
    with pytest.raises(LookupError, match="no row for: SELECT \\* FROM runs WHERE run_id=\\?"):
        store.row("SELECT * FROM runs WHERE run_id=?", ("none",))


@pytest.mark.parametrize("other", [None, "a StringIO"])
def test_a_command_runs_when_its_streams_cannot_be_reconfigured(monkeypatch, other):
    """main() asks the console's streams to replace characters they can't show. A stream put in their place (a
    StringIO, or none at all under pythonw) has no reconfigure, and the command must still run."""
    import io
    import sys

    import main as cli

    class Console(io.StringIO):
        """A console stream: it can be told how to handle characters it can't show."""
        def __init__(self):
            super().__init__()
            self.asked: list[dict] = []

        def reconfigure(self, **how):
            self.asked.append(how)
    out = Console()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", io.StringIO() if other else None)
    with pytest.raises(SystemExit) as e:
        cli.main(["--help"])
    assert e.value.code == 0 and "usage:" in out.getvalue()
    assert out.asked == [{"errors": "replace"}]


def test_sender_domains_on_file_in_another_alphabet(cfg):
    """A domain on file in punycode is also compared as its letters, and a vendor's own domain in another alphabet is
    never held, however it is written. No sender is no check, even when the vendor's domains are missing."""
    from settlebot.models import Decision, LineItem, Status
    from settlebot.vendors import check_invoice
    bank = {"account_number": "60100200300101", "ifsc": "HDFC0001234"}

    def status(domains, sender):
        master = {"V1": {"vendor_id": "V1", "legal_name": "VRL Logistics Limited", "domains": domains, "bank_account": bank}}
        raw = {"kind": "invoice", "invoice_no": "X-1", "vendor_id": "V1", "amount_inr": 100, "bank_account": bank,
               **({"sender_email": sender} if sender else {})}
        item = LineItem(line_no=1, kind="invoice", date="2026-10-17", raw=raw, description="VRL Logistics Limited",
                        amount_inr=100, vendor_id="V1", invoice_no="X-1", bank_account=bank)
        return check_invoice(item, Decision(status=Status.VERIFIED, payee="VRL Logistics Limited"), master).status.value

    assert status(["xn--mller-kva.de"], "Billing <billing@m\u00fcl1er.de>") == "HELD_FRAUD"   # imitates m\u00fcller.de
    assert status(["xn--mller-kva.de"], "billing@m\u00fcller.de") == "VERIFIED"
    assert status(["xn--mller-kva.de"], "billing@xn--mller-kva.de") == "VERIFIED"
    hindi = "\u0924\u0930\u0902\u0917\u093f\u0928\u0940.\u092d\u093e\u0930\u0924"
    assert status([hindi], "billing@xn--i1b6bvbs1b6fi.xn--h2brj9c") == "VERIFIED"   # the same domain, coded
    assert status([hindi], f"Billing <billing@{hindi}>") == "VERIFIED"
    assert status(["vrlgr\u043eup.in"], "billing@vrlgroup.in") == "HELD_FRAUD"      # Latin o: not the one on file
    assert status(None, None) == status(["vrlgroup.in", None], None) == "VERIFIED"


def test_a_domain_on_file_is_read_as_before_and_a_reason_shows_no_invisible_character(cfg):
    """Regression (found in review): reading a domain on file as plain punycode too made a sender in its letters the
    vendor's own, so invoices held before were VERIFIED. Domains on file are read as before; only a sender's domain is
    read as plain punycode. A reason writes each character that shows nothing as its code point."""
    from settlebot.models import Decision, LineItem, Status
    from settlebot.vendors import check_invoice
    bank = {"account_number": "60100200300101", "ifsc": "HDFC0001234"}

    def check(domains, sender):
        master = {"V1": {"vendor_id": "V1", "legal_name": "VRL Logistics Limited", "domains": domains, "bank_account": bank}}
        raw = {"kind": "invoice", "invoice_no": "X-1", "vendor_id": "V1", "amount_inr": 100, "bank_account": bank,
               "sender_email": sender}
        item = LineItem(line_no=1, kind="invoice", date="2026-10-17", raw=raw, description="VRL Logistics Limited",
                        amount_inr=100, vendor_id="V1", invoice_no="X-1", bank_account=bank)
        return check_invoice(item, Decision(status=Status.VERIFIED, payee="VRL Logistics Limited"), master)

    for domains, sender in ((["strasse.de", "xn--strae-oqa.de"], "Billing <billing@stra\u00dfe.de>"),
                            (["strasse.de", "xn--strae-oqa.de"], "a@strasse.de, billing@stra\u00dfe.de"),
                            (["tciexpress.in", "xn--tixpress-gbg22d.in"], "TCI <billing@t\u03f2i\u03b5xpress.in>")):
        assert check(domains, sender).status == Status.HELD_FRAUD, (domains, sender)          # as on main
    assert check(["xn--strae-oqa.de"], "billing@strasse.de").status == Status.VERIFIED          # as on main
    assert check(["tciexpress.in"], "billing@xn--tixpress-gbg22d.in").status == Status.HELD_FRAUD   # the sender's is read
    d = check(["vrlgroup.in"], "Billing <billing@vrl\u034fgr\ufe0f0up\u200b.in>")
    reason = d.extra["sender_domain_unreadable"]
    assert "'vrl<U+034F>gr<U+FE0F>0up<U+200B>.in' holds U+034F (combining grapheme joiner), U+FE0F (variation " \
           "selector-16) and U+200B (zero width space)" in reason, reason
    assert all(c.isprintable() for c in reason) and not any(ord(c) in (0x34F, 0xFE0F, 0x200B) for c in reason)
    # The vendor's own domain: on file as written, in punycode, or read without what shows nothing (a soft hyphen
    # from a PDF, a dot leader for the dot), or a subdomain of it.
    hindi = "\u0915\u094d\u200c\u0937.\u092d\u093e\u0930\u0924"                  # a joiner after a virama
    for domains, sender in (([hindi], f"Billing <billing@{hindi}>"), (["xn--11b2ezcs70k.xn--h2brj9c"], f"B <b@{hindi}>"),
                            (["vrlgroup.in"], "V <b@vrlgr\u200boup.in>"), (["vrlgroup.in"], "V <b@vrlgro\u00adup.in>"),
                            (["vrlgroup.in"], "V <b@vrlgroup\u2024in>"), (["vrlgroup.in"], "V <b@mail.vrlgroup.in\u200b.\u3164>"),
                            (["vrlgroup.in"], "V <b@mail.vrlgroup\u200b.in>")):
        d = check(domains, sender)
        assert d.status == Status.VERIFIED and "sender_domain_unreadable" not in d.extra, (domains, sender)
    # Found in review: junk before '.vrlgroup.in' read as a subdomain of the vendor's, and hid the danda case again.
    for sender in ("TCI <billing@tc\u0964\u0435xpress.in\u2022.vrlgroup.in>", "TCI <billing@vrlgroup.in\u200bfo|.vrlgroup.in>",
                   "TCI <billing@vrlgroup.in\u200b.evil.com!.vrlgroup.in>", "billing@mail_srv.vrlgroup.in"):
        assert "sender_domain_unreadable" in check(["vrlgroup.in"], sender).extra, sender
    taranginī = "\u0924\u0930\u0902\u0917\u093f\u0928\u0940.\u092d\u093e\u0930\u0924"
    assert "sender_domain_unreadable" in check([taranginī], "B <b@\u0924\u0930\u0902\u0917\u093f\u094d\u200c"
                                                             "\u0928\u0940.\u092d\u093e\u0930\u0924>").extra
    # Found in review: the vendor's own punycode domain, with another on file, read leniently, was held as fraud.
    for domains, sender in ((["xn--strae-oqa.in", "strasse.in"], "billing@xn--strae-oqa.in"),
                            (["tciexpress.in", "xn--tixpress-gbg22d.in"], "TCI <billing@xn--tixpress-gbg22d.in>")):
        assert check(domains, sender).status == Status.VERIFIED, (domains, sender)
    # Found in review: a Hangul filler after a dot read as a label, and building the reason crashed.
    for sender in ("billing@evil.com\u2024\u3164", "VRL <billing@mail.evil.com\u200b.\u3164>", "x@tcs.com\ufe52\uffa0"):
        check(["vrlgroup.in"], sender)


def test_a_lookalike_of_a_domain_on_file_with_a_subdomain_is_held(cfg):
    """Regression: with a subdomain on file ('mail.vrlgroup.in', or a country one such as 'in.bosch.com') its first
    part was read as the vendor's name, so an invoice from 'vrlgr0up.in' or 'b0sch.com' was VERIFIED and payable; so
    was one from 'mail.tc5.com' for 'tcs.com', a short name behind a subdomain. The vendor's own registered domain
    is still the vendor."""
    from settlebot.models import Decision, LineItem, Status
    from settlebot.vendors import check_invoice
    bank = {"account_number": "60100200300101", "ifsc": "HDFC0001234"}

    def check(domains, sender):
        master = {"V1": {"vendor_id": "V1", "legal_name": "VRL Logistics Limited", "domains": domains, "bank_account": bank}}
        raw = {"kind": "invoice", "invoice_no": "X-1", "vendor_id": "V1", "amount_inr": 100, "bank_account": bank,
               "sender_email": sender}
        item = LineItem(line_no=1, kind="invoice", date="2026-10-17", raw=raw, description="VRL Logistics Limited",
                        amount_inr=100, vendor_id="V1", invoice_no="X-1", bank_account=bank)
        return check_invoice(item, Decision(status=Status.VERIFIED, payee="VRL Logistics Limited"), master)

    for domains, sender, why in (
            (["mail.vrlgroup.in"], "Billing <billing@vrlgr0up.in>", "'o' changed to '0'"),
            (["mail.vrlgroup.in"], "billing@mail.vrlgr0up.in", "'o' changed to '0'"),
            (["mail.vrlgroup.in"], "billing@vrlgr\u043eup.in", "'o' changed to Cyrillic '\u043e'"),
            (["in.bosch.com"], "accounts@b0sch.com", "'o' changed to '0'"),
            (["in.bosch.com"], "accounts@bosch.co.in", "same name with a different ending (.co.in instead of .com)"),
            (["tcs.com"], "billing@mail.tc5.com", "'s' changed to '5'")):
        d = check(domains, sender)
        assert d.status == Status.HELD_FRAUD, sender
        assert f"which imitates V1's domain on file '{domains[0]}' ({why})" in d.explanation, d.explanation
        assert d.extra["domain_on_file"] == domains[0]
    for domains, sender in ((["mail.vrlgroup.in"], "billing@vrlgroup.in"), (["mail.vrlgroup.in"], "ap@smtp.vrlgroup.in"),
                            (["in.bosch.com"], "accounts@bosch.com"), (["tcs.com"], "billing@mail.tcs.com")):
        d = check(domains, sender)
        assert d.status == Status.VERIFIED, sender                       # the vendor's own registered domain
