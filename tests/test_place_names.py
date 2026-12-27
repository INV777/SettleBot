"""A bank line that ends in a place: matched only when the stored source accounts for the company and the place."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from settlebot.config import load_config
from settlebot.entities import states_place
from settlebot.normalize import split_place
from settlebot.report import build_report
from settlebot.runner import Runner
from settlebot.store import Store

ROOT = Path(__file__).resolve().parents[1]


def record(name, passage, **more):
    return {"legal_name": name, "passage": passage, "url": "fake://registry/x", "category_hint": "freight", **more}


@pytest.fixture
def check(tmp_path):
    """Run lines against invented records through the real pipeline; returns the report's rows."""
    runs = iter(range(100))

    def run(records, *lines):
        cfg, run_id = load_config(ROOT / "config.yaml"), f"r{next(runs)}"
        (tmp_path / "records.json").write_text(json.dumps(records), encoding="utf-8")
        (tmp_path / "lines.json").write_text(json.dumps(
            [{"date": "2026-10-03", "amount_inr": 100, **({"description": x} if isinstance(x, str) else x)}
             for x in lines]), encoding="utf-8")
        store = Store(tmp_path / "state.db")
        try:
            Runner(store, cfg, run_id, tmp_path / "lines.json",
                   {"sources": ["fake"], "no_llm": True, "fake_fixture": str(tmp_path / "records.json"),
                    "out_dir": str(tmp_path / "out")}).run()
            return build_report(store, run_id)["lines"]
        finally:
            store.close()
    return run


ACME = record("Acme Haulage Private Limited", "Acme Haulage Private Limited is a carrier. Its depot is elsewhere.")
IN_SURAT = record("Acme Haulage Private Limited", "Acme Haulage Private Limited runs trucks from Surat.")


def test_place_is_accepted_only_with_evidence_and_is_explained(check):
    [line] = check({"ACME HAULAGE": IN_SURAT}, "POS ACME HAULAGE SURAT")
    assert (line["status"], line["payee"]) == ("VERIFIED", "Acme Haulage Private Limited")
    assert "'ACME HAULAGE' in SURAT, and the source states both" in line["explanation"]
    assert "Surat" in line["citations"][0]["field_or_passage"]


@pytest.mark.parametrize("records,description", [
    ({"ACME HAULAGE": ACME}, "ACME HAULAGE SURAT"),                                        # never says Surat
    ({"ACME HAULAGE": IN_SURAT}, "ACME HAULAGE NASHIK"),                                   # says another place
    ({"ACME HAULAGE": IN_SURAT}, "ACME HAULAGE TRUCKS"),                                   # not a place
    ({"ACME": record("Acme Haulage Limited", "Acme Haulage Limited, Surat")}, "ACME SURAT"),  # part of a name
    ({"BANK OF": record("Bank of India", "Bank of India has a branch in Baroda")}, "BANK OF BARODA"),
    ({"ACME HAULAGE": record("Acme Haulage Limited", "Acme Haulage Limited is not the Acme of Surat")},
     "ACME HAULAGE SURAT"),                                                                # a denial
])
def test_anything_less_is_held_without_a_payee(check, records, description):
    [line] = check(records, description)
    assert (line["status"], line["payee"], line["posted_entry"]) == ("CANNOT_VERIFY", None, None)


def test_full_name_wins_over_the_name_without_its_place(check):
    """A company whose own name ends in the place is found first and is never swapped for its namesake."""
    own = record("Acme Haulage Surat LLP", "Acme Haulage Surat LLP is a carrier")
    [line] = check({"ACME HAULAGE SURAT": own, "ACME HAULAGE": IN_SURAT}, "ACME HAULAGE SURAT")
    assert line["payee"] == "Acme Haulage Surat LLP"
    # A record that exists for the full name but does not support it is not papered over either.
    vague = record("Acme Haulage Surat LLP", "A carrier in Gujarat")
    [line] = check({"ACME HAULAGE SURAT": vague, "ACME HAULAGE": IN_SURAT}, "ACME HAULAGE SURAT")
    assert line["status"] == "CANNOT_VERIFY" and line["payee"] is None


def test_invoices_are_never_matched_this_way(check):
    [line] = check({"ACME HAULAGE": IN_SURAT}, {"kind": "invoice", "invoice_no": "A-1", "vendor_id": "V999",
                                               "description": "ACME HAULAGE SURAT"})
    assert line["status"] == "CANNOT_VERIFY" and line["payee"] is None


def test_limit_during_the_second_lookup_fails_closed(check, monkeypatch):
    from settlebot import runner
    calls = []

    def check_limit(self, now):
        calls.append(now)
        if len(calls) == 2:  # the first lookup passed, the one without the place does not
            raise runner.LimitReached("time limit reached")
    monkeypatch.setattr(runner.Guard, "check", check_limit)
    [line] = check({"ACME HAULAGE": IN_SURAT}, "ACME HAULAGE SURAT")
    assert line["status"] == "CANNOT_VERIFY" and "limit" in " ".join(line["missing"])
    assert len(calls) == 2


def test_two_companies_of_the_same_name_are_held(tmp_path):
    """Same name, two legal forms, only one of them stating the place: the bank line does not say which was paid."""
    from settlebot.sources.base import Source, SourceHit

    cfg = load_config(ROOT / "config.yaml")
    (tmp_path / "lines.json").write_text(json.dumps(
        [{"date": "2026-10-03", "amount_inr": 100, "description": "ACME HAULAGE SURAT"}]), encoding="utf-8")
    store = Store(tmp_path / "state.db")
    passages = {"Acme Haulage Private Limited": "Acme Haulage Private Limited runs trucks from Surat",
                "Acme Haulage LLP": "Acme Haulage LLP is a carrier"}
    body = json.dumps(list(passages.values()))
    store.save_evidence({"evidence_id": "e1", "run_id": "r", "source": "fake", "query_key": "q", "url": "fake://x",
                         "retrieved_at": "2026-10-03T00:00:00Z", "record_date": None, "body_sha256": "x", "body": body})

    class TwoCompanies(Source):
        name = "fake"

        def lookup(self, query, *, item_key, step, attempt):
            if query["merchant"] != "ACME HAULAGE":
                return [], []
            return [SourceHit("fake", "fake://x", name, passage, None, None, "2026-10-03T00:00:00Z", "e1")
                    for name, passage in passages.items()], []
    try:
        runner = Runner(store, cfg, "r", tmp_path / "lines.json", {"no_llm": True, "sources": ["fake"],
                                                                  "out_dir": str(tmp_path / "out")})
        runner.sources = [TwoCompanies(runner.sources[0].ctx)]
        runner.run()
        [line] = build_report(store, "r")["lines"]
    finally:
        store.close()
    assert line["status"] == "CANNOT_VERIFY" and line["payee"] is None
    assert any("more than one possible payee" in m for m in line["missing"])


def test_place_must_share_a_sentence_with_the_company():
    name = "Acme Ltd."
    assert states_place("Acme Ltd. of Mumbai-Surat road", name, "SURAT")
    assert states_place("About us\nACME  LTD. Surat", "Acme  Ltd.", "surat")
    assert not states_place("Acme Ltd. is a carrier. Another firm is in Surat.", name, "SURAT")
    assert not states_place("Surat Acme Ltd. sells Suratware", "Surat Acme Ltd.", "SURAT")  # inside its own name


def test_split_place_only_suggests_listed_places():
    cfg = {"descriptor": {"place_names": ["Surat"]}}
    assert split_place("ACME HAULAGE SURAT", cfg) == ("ACME HAULAGE", "SURAT")
    for merchant in ("SURAT", "ACME", "SURAT ACME", "ACME SURATI", ""):
        assert split_place(merchant, cfg) is None
    assert split_place("ACME SURAT", {}) is None
