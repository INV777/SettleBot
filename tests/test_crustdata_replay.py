"""The real Crustdata path, replaying responses recorded from the live API."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from settlebot.config import load_config
from settlebot.report import build_report
from settlebot.runner import Runner
from settlebot.sources import crustdata as cd
from settlebot.store import Store

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "tests" / "fixtures" / "pdf_example_bank_lines.json"
RECORDED = json.loads((ROOT / "tests" / "fixtures" / "crustdata_recorded.json").read_text(encoding="utf-8"))


@pytest.fixture
def replay(monkeypatch):
    calls = []

    def fake_post(self, path, body):
        calls.append((path, body))
        text = json.dumps(body).upper()
        for merchant, data in RECORDED[path].items():
            if merchant in text:
                return data, cd.DEFAULT_CREDITS[path]
        return ({"results": []} if "search" in path else []), cd.DEFAULT_CREDITS[path]

    monkeypatch.setattr(cd.CrustdataClient, "post", fake_post)
    monkeypatch.setenv("CRUSTDATA_API_KEY", "test-key-not-real")
    return calls


def test_problem_statement_example_with_recorded_crustdata(tmp_path, replay):
    cfg = load_config(ROOT / "config.yaml")
    cfg["crustdata"]["inr_per_credit"] = 1.0
    store = Store(tmp_path / "state.db")
    Runner(store, cfg, "r1", EXAMPLE, {"out_dir": str(tmp_path / "out")}).run()
    rep = build_report(store, "r1")
    lines = {r["line"]: r for r in rep["lines"]}

    assert lines[1]["status"] == "VERIFIED" and lines[1]["payee"] == "Swiggy Limited"
    assert lines[1]["account"] == "6110 Staff meals"
    assert lines[2]["status"] == "VERIFIED" and lines[2]["payee"] == "Amazon Web Services EMEA SARL"
    assert lines[2]["citations"][0]["source_url"] == "https://aws.amazon.com/legal/aws-emea/"
    assert lines[3]["status"] == "HELD_DUPLICATE"
    assert lines[4]["status"] == "CANNOT_VERIFY"       # no guess from Paytm / Sharma noise
    assert lines[4]["payee"] is None

    # The duplicate line made no calls; costs are in the ledger in INR.
    assert rep["total_cost_inr"] > 0
    assert store.row("SELECT COUNT(*) AS n FROM ledger WHERE item_key IN "
                     "(SELECT item_key FROM items WHERE line_no=3)")["n"] == 0


def test_restart_reuses_cached_responses(tmp_path, replay):
    cfg = load_config(ROOT / "config.yaml")
    store = Store(tmp_path / "state.db")
    Runner(store, cfg, "r1", EXAMPLE, {"out_dir": str(tmp_path / "out")}).run()
    n_calls = len(replay)
    # Simulate a crash after the resolve step of line 1 finished but before decide:
    store.conn.execute("DELETE FROM steps WHERE step IN ('resolve','decide','post')")
    store.conn.execute("DELETE FROM journal")
    Runner(store, cfg, "r1", EXAMPLE, {"out_dir": str(tmp_path / "out")}).run()
    assert len(replay) == n_calls  # every repeated lookup came from the evidence cache
    assert store.row("SELECT COUNT(*) AS n FROM journal")["n"] == 2


def test_recorded_explanations_name_sources_in_plain_words(tmp_path, replay):
    """An explanation used to read 'crustdata_web (results[2].snippet) states ...'."""
    cfg = load_config(ROOT / "config.yaml")
    store = Store(tmp_path / "state.db")
    Runner(store, cfg, "r1", EXAMPLE, {"out_dir": str(tmp_path / "out")}).run()
    lines = {r["line"]: r for r in build_report(store, "r1")["lines"]}
    assert ('A Crustdata web search result states "Name of the Listed Entity Swiggy Limited'
            in lines[1]["explanation"])
    assert lines[4]["missing"][1] == "Crustdata company identify: no confident company match for 'SHARMA TRD'"
    assert lines[4]["missing"][2] == "Crustdata web search for the legal name of 'SHARMA TRD': no result names one"
    for line in lines.values():
        text = " ".join([line["explanation"] or ""] + line["missing"])
        assert "crustdata_" not in text and "results[" not in text and "crustdata identify" not in text
    c = lines[1]["citations"][0]
    assert (c["source"], c["field"]) == ("crustdata_web", "results[2].snippet")


def test_a_source_that_fails_is_named_once_in_plain_words(tmp_path, monkeypatch):
    """The note read 'crustdata_web: crustdata_web: gave up after 3 tries: ...'."""
    def down(self, path, body):
        raise cd.TransientError(f"{path}: HTTP 503")
    monkeypatch.setattr(cd.CrustdataClient, "post", down)
    monkeypatch.setenv("CRUSTDATA_API_KEY", "test-key-not-real")
    cfg = load_config(ROOT / "config.yaml")
    cfg["sources"].update(retries=1, backoff_seconds=0)
    store = Store(tmp_path / "state.db")
    Runner(store, cfg, "r1", EXAMPLE, {"out_dir": str(tmp_path / "out")}).run()
    line = build_report(store, "r1")["lines"][0]
    assert line["status"] == "CANNOT_VERIFY"
    assert "Crustdata company identify: gave up after 2 tries: /company/identify: HTTP 503" in line["missing"]
    assert "Crustdata web search: gave up after 2 tries: /web/search/live: HTTP 503" in line["missing"]
    assert not any("crustdata_" in m for m in line["missing"])


def test_a_payee_nothing_was_recorded_for_is_not_looked_up_and_says_so(tmp_path):
    """In the console's default data mode (recorded responses), a payee the recordings don't hold used to read as if
    Crustdata had been asked and found nothing: "Crustdata company identify: no confident company match for 'VRL
    LOGISTICS LIMITED'". Nothing was asked: the replay served an empty answer. It now says it was not looked up, and a
    payee whose recorded answer really was empty (SHARMA TRD) keeps Crustdata's own answer."""
    batch = tmp_path / "batch.json"
    batch.write_text(json.dumps([*json.loads(EXAMPLE.read_text(encoding="utf-8")),
                                 {"date": "2026-10-10", "description": "ACME TRADERS", "amount_inr": 5000},
                                 {"date": "2026-10-11", "description": "SWIGGYX FOODS PVT", "amount_inr": 900}]),
                     encoding="utf-8")
    cfg = load_config(ROOT / "config.yaml")
    store = Store(tmp_path / "state.db")
    options = {"replay": True, "no_llm": True, "out_dir": str(tmp_path / "out")}
    Runner(store, cfg, "r1", batch, options).run()

    def lines():
        return {r["line"]: r for r in build_report(store, "r1")["lines"]}

    got = lines()
    assert got[1]["status"] == "VERIFIED" and got[1]["payee"] == "Swiggy Limited"   # recorded: unchanged
    assert got[4]["explanation"] == "No source identifies the payee. Held for a person."
    assert got[4]["missing"][1] == "Crustdata company identify: no confident company match for 'SHARMA TRD'"
    acme = got[5]
    assert acme["status"] == "CANNOT_VERIFY" and acme["payee"] is None                # still fails closed
    assert acme["explanation"].startswith("Not looked up: the recorded responses have no answer for 'ACME TRADERS'")
    assert acme["missing"] == [
        "No source names a payee for descriptor 'ACME TRADERS' (merchant 'ACME TRADERS').",
        "Crustdata company identify: 'ACME TRADERS' is not in the recorded responses, so it was not looked up",
        "Crustdata web search for the legal name of 'ACME TRADERS': not in the recorded responses, so it was not "
        "searched"]

    # A name that only contains a recorded one is not that payee: SWIGGYX used to get Swiggy's recorded answer and
    # came out VERIFIED as Swiggy Limited. Recordings match whole words only.
    assert got[6]["status"] == "CANNOT_VERIFY" and got[6]["payee"] is None
    assert got[6]["explanation"].startswith("Not looked up: the recorded responses have no answer for 'SWIGGYX FOODS")

    # A crash after the lookups: the redone step reuses the stored answers and says the same.
    store.conn.execute("DELETE FROM steps WHERE step IN ('resolve','decide','post')")
    store.conn.execute("DELETE FROM journal")
    Runner(store, cfg, "r1", batch, options).run()
    assert lines()[5]["explanation"] == acme["explanation"] and lines()[5]["missing"] == acme["missing"]


def test_replay_knows_which_payees_it_can_check():
    replay = cd.ReplayClient(cd.DEFAULT_CASSETTE)
    assert all(replay.covers(m) for m in ("SWIGGY", "AWS EMEA", "SHARMA TRD"))
    assert replay.covers("SWIGGY FOODS") and replay.covers("AWS EMEA SARL")          # the same names, as whole words
    assert not replay.covers("VRL LOGISTICS LIMITED") and not replay.covers("CAF COFFEE DAY")
    assert not replay.covers("SWIGGYX FOODS PVT") and not replay.covers("SHARMA TRDG CO")
    assert replay.answer("/company/identify", {"names": ["ACME"]}) is None
    assert replay.post("/company/identify", {"names": ["ACME"]})[0] == []   # still an empty answer: fails closed


def test_a_web_search_note_says_what_was_searched_for_in_words(tmp_path, monkeypatch):
    """The note quoted the search itself, quotes and all, on the flagship PAYTM*SHARMA TRD line: "Crustdata web search
    for '"SHARMA TRD" company legal name': no result names a legal entity for 'SHARMA TRD'". It now says what each
    search looked for, including the second one, made for the company identify matched when that is another name."""
    sent = []

    def post(self, path, body):
        sent.append(body)
        if path == "/company/identify":
            return [{"matches": [{"confidence_score": 0.97, "company_data": {"basic_info": {
                "name": "Sharma Logistics", "primary_domain": "sharmalogistics.example"}}}]}], 1
        return {"results": [{"title": "Sharma Trd | Home", "snippet": "Welcome to our shop."}]}, 1

    monkeypatch.setattr(cd.CrustdataClient, "post", post)
    monkeypatch.setenv("CRUSTDATA_API_KEY", "test-key-not-real")
    batch = tmp_path / "batch.json"
    batch.write_text(json.dumps([{"date": "2026-10-03", "description": "PAYTM*SHARMA TRD", "amount_inr": 100}]),
                     encoding="utf-8")
    cfg = load_config(ROOT / "config.yaml")
    store = Store(tmp_path / "state.db")
    Runner(store, cfg, "r1", batch, {"no_llm": True, "out_dir": str(tmp_path / "out")}).run()
    line = build_report(store, "r1")["lines"][0]
    assert line["status"] == "CANNOT_VERIFY"
    assert [b["query"] for b in sent if "query" in b] == ['"SHARMA TRD" company legal name',
                                                          '"Sharma Logistics" legal entity name']   # searches as before
    assert line["missing"][1:] == [
        "Crustdata web search for the legal name of 'SHARMA TRD': no result names one",
        "Crustdata web search for the legal name of 'Sharma Logistics', the company matched to the descriptor: no "
        "result names one"]
    assert not any("company legal name" in m or "legal entity name" in m for m in line["missing"])
