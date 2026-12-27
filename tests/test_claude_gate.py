"""Claude only proposes. These tests script Claude's answers and check the code's gates."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from settlebot import llm
from settlebot.config import load_config
from settlebot.ledger import Ledger
from settlebot.report import build_report
from settlebot.runner import Runner
from settlebot.sources import crustdata as cd
from settlebot.store import Store

ROOT = Path(__file__).resolve().parents[1]

SEARCH = {"success": True, "timestamp": 1795346060311, "results": [
    {"title": "Contact us", "url": "https://www.grab.com/my/legal/",
     "snippet": "Services in Malaysia are provided by GrabPay Malaysia Berhad, a licensed e-money issuer."},
]}


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setenv("CRUSTDATA_API_KEY", "test")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.setattr(cd.CrustdataClient, "post",
                        lambda self, path, body: (SEARCH if "search" in path else [], 1.0))
    answers: list[dict] = []
    monkeypatch.setattr(llm.Claude, "call_tool", lambda self, tool, prompt, **kw: answers.pop(0))
    inp = tmp_path / "in.json"
    inp.write_text(json.dumps([{"date": "2026-10-11", "description": "GRABPAY", "amount_inr": 900}]))
    cfg = load_config(ROOT / "config.yaml")

    def run():
        store = Store(tmp_path / "s.db")
        Runner(store, cfg, "c1", inp, {"out_dir": str(tmp_path / "o")}).run()
        return build_report(store, "c1")["lines"][0]
    return answers, run


def test_valid_claude_proposal_is_accepted(setup):
    answers, run = setup
    answers += [
        {"found": True, "result_index": 0, "field": "snippet", "legal_name": "GrabPay Malaysia Berhad",
         "quote": "provided by GrabPay Malaysia Berhad", "reason": "states the provider"},
        {"account_code": "6430", "reason": "payment app subscription"},
    ]
    line = run()
    assert line["status"] == "VERIFIED" and line["payee"] == "GrabPay Malaysia Berhad"
    assert line["account"] == "6430 Software subscriptions"
    assert line["citations"][0]["field_or_passage"] == "provided by GrabPay Malaysia Berhad"


def test_quote_not_in_source_is_rejected(setup):
    answers, run = setup
    answers += [{"found": True, "result_index": 0, "field": "snippet", "legal_name": "GrabPay Malaysia Berhad",
                 "quote": "GrabPay Malaysia Berhad is the merchant of record", "reason": "made up"}]
    line = run()
    assert line["status"] == "CANNOT_VERIFY" and line["payee"] is None


def test_name_unrelated_to_descriptor_is_rejected(setup):
    answers, run = setup
    answers += [{"found": True, "result_index": 0, "field": "snippet", "legal_name": "Malaysia Berhad",
                 "quote": "Malaysia Berhad", "reason": "wrong entity"}]
    assert run()["status"] == "CANNOT_VERIFY"


def test_account_outside_chart_fails_closed(setup):
    answers, run = setup
    answers += [
        {"found": True, "result_index": 0, "field": "snippet", "legal_name": "GrabPay Malaysia Berhad",
         "quote": "provided by GrabPay Malaysia Berhad", "reason": "ok"},
        {"account_code": "1234", "reason": "invented code"},
    ]
    line = run()
    assert line["status"] == "CANNOT_VERIFY" and line["payee"] == "GrabPay Malaysia Berhad"


def test_gstin_and_the_pan_inside_it_are_masked():
    """A proprietor's GSTIN carries their personal PAN. `mask` used to pass a GSTIN through whole: no word boundary
    falls inside one, so the PAN rule never matched (found 2026-12-02)."""
    from settlebot.pii_guard import mask
    gstin, pan = "29AAEPT4821K1Z9", "AAEPT4821K"
    for text in (f"GSTIN {gstin} of Ramesh Traders", f"GSTIN:{gstin}.", f"({gstin})", gstin.lower()):
        out = mask(text)
        assert "[GSTIN]" in out and pan.casefold() not in out.casefold(), out
    # Run into other text, mistyped or cut short: not a whole GSTIN, but the PAN inside it is still masked, in any case.
    for text in (f"GSTIN{gstin}", f"{gstin}X", gstin[:-1], f"REF/{gstin[:12]}/2026", "neft/ramesh/29aaept4821k1z",
                 "pan aaept4821k"):
        out = mask(text)
        assert pan.casefold() not in out.casefold() and "[PAN]" in out, out
    # Text Claude needs to read is left as it is.
    for text in ("GrabPay Malaysia Berhad", "INV-2026-0042", "Name of the Listed Entity Swiggy Limited", "FY 2025-26"):
        assert mask(text) == text


@pytest.mark.parametrize("text, tag", [
    ("+91 98765 43210", "[PHONE]"), ("+91-98765-43210", "[PHONE]"), ("098765 43210", "[PHONE]"),
    ("98765-43210", "[PHONE]"), ("9876 543 210", "[PHONE]"), ("080-4123 4567", "[PHONE]"),
    ("+91 22 6655 4433", "[PHONE]"), ("+91 (80) 4123-4567", "[PHONE]"),
    ("98765 43210 98765 43211", "[PHONE] [PHONE]"), ("560001 98765 43210", "560001 [PHONE]"),
    ("05-10-2026 98765 43210", "05-10-2026 [PHONE]"), ("98765 43210 1,18,500.00", "[PHONE] 1,18,500.00"),
    ("Mob98765 43210", "Mob[PHONE]"), ("98765\u202f43210", "[PHONE]"),
    ("27AAEPT 4821K1Z7", "[GSTIN]"), ("27  AAEPT  4821K 1Z7", "[GSTIN]"), ("GSTIN27AAEPT 4821K1Z7", "GSTIN[GSTIN]"), ("27 AAEPT4821K 1Z7", "[GSTIN]"), ("27-aaept4821k-1z7", "[GSTIN]"),
])
def test_spaced_out_identifiers_are_masked_whole(text, tag):
    """Common on company pages and invoices, and all of these used to pass through as they were (the PAN inside a
    GSTIN at best was masked)."""
    from settlebot.pii_guard import mask
    assert mask(f"Call {text}, or write") == f"Call {tag}, or write"


def test_a_pan_run_into_letters_is_masked_and_ordinary_text_is_not():
    from settlebot.pii_guard import mask
    assert mask("PANAAEPT4821K") == "PAN[PAN]" and mask("panaaept4821kramesh") == "pan[PAN]ramesh"
    for text in ("INR 1,18,500.00 on 05/10/2026", "INR 98,765.43 210", "2026-10-05 98765", "INV-2026-10-0098765",
                 "qty 20 x 4000 = 80,000", "CIN U74110KA2013PLC096530", "FY 2025-26 to 2026-27"):
        assert mask(text) == text


def test_a_upi_id_with_a_pan_in_it_is_still_masked_whole():
    from settlebot.pii_guard import mask
    assert mask("rameshAAEPT4821K@ybl") == "[UPI]"
    assert mask("UPI/ramesh.kumarAAEPT4821K@okhdfcbank/pay") == "UPI/[UPI]/pay"


def test_a_upi_id_is_masked_whole_at_any_bank():
    from settlebot.pii_guard import mask
    assert mask("9876543210@ybl") == mask("ravi.kumar@kotak") == mask("ravi_kumar@pthdfc") == "[UPI]"
    assert mask("write to ravi@example.com") == "write to [EMAIL]"
    for text in ("4 kg @ INR 200", "10@450", "follow @swiggy"):
        assert mask(text) == text


def test_masking_leaves_the_recorded_responses_as_they_were():
    """Nothing in what Crustdata really returned for the sample payees is mistaken for an identifier."""
    from settlebot.pii_guard import mask
    recorded = list(_strings(json.loads((ROOT / "tests/fixtures/crustdata_recorded.json").read_text("utf-8"))))
    assert any("Swiggy Limited" in text for text in recorded)
    for text in recorded:
        assert mask(text) == text


def _strings(o):
    if isinstance(o, str):
        yield o
    for x in o.values() if isinstance(o, dict) else o if isinstance(o, list) else ():
        yield from _strings(x)


def test_identifiers_in_the_descriptor_never_reach_claude(tmp_path, monkeypatch):
    """The prompt's "Merchant words" are the descriptor's own words, and were sent unmasked, so an account number,
    PAN, phone number or GSTIN in a bank descriptor reached Claude even though the descriptor itself was masked."""
    monkeypatch.setenv("CRUSTDATA_API_KEY", "test")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    search = {"success": True, "timestamp": 1795346060311, "results": [
        {"title": "Contact us", "url": "https://www.grab.com/my/legal/",
         "snippet": "Services in Malaysia are provided by GrabPay Malaysia Berhad. GSTIN 29AAEPT4821K1Z9."}]}
    monkeypatch.setattr(cd.CrustdataClient, "post", lambda self, path, body: (search if "search" in path else [], 1.0))
    prompts: list[str] = []

    def claude(self, tool, prompt, **kw):
        prompts.append(prompt)
        return {"found": False, "reason": "scripted"}
    monkeypatch.setattr(llm.Claude, "call_tool", claude)
    inp = tmp_path / "in.json"
    inp.write_text(json.dumps([{"date": "2026-10-11", "amount_inr": 900,
                                "description": "NEFT/GRABPAY/29AAEPT4821K1Z9/501001234567/ABCDE1234F/9876543210"}]))
    store = Store(tmp_path / "s.db")
    Runner(store, load_config(ROOT / "config.yaml"), "c1", inp, {"out_dir": str(tmp_path / "o")}).run()

    assert prompts and "Merchant words:" in prompts[0]
    for prompt in prompts:
        for raw in ("29AAEPT4821K1Z9", "AAEPT4821K", "501001234567", "ABCDE1234F", "9876543210"):
            assert raw not in prompt, f"{raw} reached Claude:\n{prompt}"
    merchant = next(ln for ln in prompts[0].splitlines() if ln.startswith("Merchant words:"))
    assert all(tag in merchant for tag in ("[GSTIN]", "[PAN]", "[PHONE]")) and "GRABPAY" in merchant
    assert build_report(store, "c1")["lines"][0]["status"] == "CANNOT_VERIFY"   # Claude found nothing: not verified


def test_merchant_words_are_made_from_the_masked_descriptor():
    """Normalizing turns the @ of an email or UPI ID into a space, after which mask() can't see it, so the merchant
    words are made from the masked descriptor instead, with each mask kept in its place."""
    cfg = load_config(ROOT / "config.yaml")
    cases = {
        "UPI/412345678901/rahul.sharma@okaxis/Payment": ("rahul.sharma", "[UPI]"),
        "IMPS/P2A/rahul.k@gmail.com/9876543210": ("rahul.k", "[EMAIL]"),
        "NEFT/29AAEPT4821K1Z9/RAMESH TRADERS": ("AAEPT4821K", "[GSTIN]"),
    }
    for desc, (raw, tag) in cases.items():
        words = llm.masked_merchant_words(desc, cfg)
        assert raw.casefold() not in words.casefold() and tag in words, words
    assert llm.masked_merchant_words("NEFT/29AAEPT4821K1Z9/RAMESH TRADERS", cfg) == "NEFT [GSTIN] RAMESH TRADERS"
    # With nothing to mask, the words are exactly the ones code checks Claude's answer against.
    from settlebot.normalize import normalize_descriptor
    for desc in ("RAZ*SWIGGY BLR", "GRABPAY", "POS 4521 AMAZON WEB SERVICES"):
        assert llm.masked_merchant_words(desc, cfg) == normalize_descriptor(desc, cfg)["merchant"]


def test_pii_is_masked_before_prompting():
    from settlebot.pii_guard import mask, mask_account
    s = mask("Pay ABCDE1234F at 9876543210, acct 123456789012, rahul@okhdfc, x@y.com")
    assert "ABCDE1234F" not in s and "9876543210" not in s and "123456789012" not in s
    assert "x@y.com" not in s
    assert mask_account("50100123456789") == "XXXXXXXXXX6789"
    # Text in, text out (the console's previews rely on it); only None stays None.
    assert (mask_account(""), mask_account(None), mask_account("no digits")) == ("", None, "no digits")


# ---- reading Claude's answer (scripted: no network, no key) ------------------------------------------------------
def _api_answer(content: list[dict], stop: str = "tool_use"):
    """An answer as the Anthropic SDK reads it from the API."""
    from anthropic.types import Message
    return Message.model_validate({"id": "msg_1", "type": "message", "role": "assistant", "model": "claude-haiku-5-5",
                                   "content": content, "stop_reason": stop, "stop_sequence": None,
                                   "usage": {"input_tokens": 120, "output_tokens": 30}})


@pytest.fixture
def scripted_claude(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    cfg = load_config(ROOT / "config.yaml")
    store = Store(tmp_path / "s.db")
    claude = llm.Claude(cfg, SimpleNamespace(store=store, ledger=Ledger(store, "r", cfg), run_id="r"))
    sent: list[dict] = []

    def answer_with(message):
        monkeypatch.setattr(claude.client.messages, "create", lambda **k: (sent.append(k), message)[1])
    return claude, store, sent, answer_with


def test_claude_s_answer_is_read_from_its_tool_call(scripted_claude):
    """The tool call is found among the answer's blocks (text may come first), its tokens are recorded, and it is kept
    as evidence, so asking again in the same run calls the API no more."""
    claude, store, sent, answer_with = scripted_claude
    answer_with(_api_answer([{"type": "text", "text": "Choosing the account."},
                             {"type": "tool_use", "id": "toolu_1", "name": "choose_account",
                              "input": {"account_code": "6110", "reason": "staff meals"}}]))
    for _ in range(2):
        got = claude.call_tool(llm.ACCOUNT_TOOL, "Payee: Swiggy Limited", item_key="k", step="decide", attempt=1)
        assert got == {"account_code": "6110", "reason": "staff meals"}
    assert len(sent) == 1 and sent[0]["tool_choice"] == {"type": "tool", "name": "choose_account"}
    calls = store.q("SELECT op, ok, cache_hit, units FROM ledger WHERE run_id='r' ORDER BY rowid")
    assert [tuple(c) for c in calls] == [("choose_account", 1, 0, 150), ("choose_account", 1, 1, 0)]


def test_an_answer_with_no_tool_call_proposes_nothing(scripted_claude):
    claude, _, _, answer_with = scripted_claude
    answer_with(_api_answer([{"type": "text", "text": "I can't tell from this."}], stop="end_turn"))
    assert claude.call_tool(llm.EXTRACT_TOOL, "Merchant words: GRABPAY", item_key="k", step="decide", attempt=1) == {}
