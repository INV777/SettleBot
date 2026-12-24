"""What a payee search sends to Crustdata: the merchant's words, never the identifiers in the bank line."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from settlebot.config import load_config
from settlebot.normalize import normalize_descriptor
from settlebot.report import build_report
from settlebot.runner import Runner
from settlebot.sources import crustdata as cd
from settlebot.store import Store

ROOT = Path(__file__).resolve().parents[1]
CFG = load_config(ROOT / "config.yaml")

# descriptor, what may be searched, what must not leave
IDENTIFIERS = [
    ("NEFT SWIGGY 9876543210", "NEFT SWIGGY", "9876543210"),
    ("UPI/412345678901/SWIGGY", "SWIGGY", "412345678901"),
    ("SWIGGY 50100123456789", "SWIGGY", "50100123456789"),
    ("SWIGGY AAEPT4821K", "SWIGGY", "AAEPT4821K"),
    ("SWIGGY 29AAEPT4821K1Z9", "SWIGGY", "AAEPT4821K"),
    ("SWIGGY HDFC0001234", "SWIGGY", "HDFC0001234"),
    ("SWIGGY ravi.kumar@example.com", "SWIGGY", "KUMAR"),   # normalising splits these at the @
    ("SWIGGY ravikumar@ybl", "SWIGGY", "RAVIKUMAR"),
    ("SWIGGY ravi.kumar@kotak", "SWIGGY", "KUMAR"),         # any bank's UPI IDs, not a list of them
    ("SWIGGY 9876543210@pthdfc", "SWIGGY", "PTHDFC"),       # the whole ID goes, not only the number in it
    ("SWIGGY 4111-1111-1111-1111", "SWIGGY", "1111"),
    ("SWIGGY 50100-12345-6789", "SWIGGY", "12345"),
    ("UPI-SWIGGY-SWIGGY8@YBL-YESB0YBLUPI-412345678901-PAYMENT", "UPI SWIGGY PAYMENT", "SWIGGY8"),   # keeps the name
]


def run(tmp_path, monkeypatch, descriptors):
    """Runs bank lines against the recorded answers and returns the report's lines and every request sent."""
    sent = []
    recorded = cd.ReplayClient(cd.DEFAULT_CASSETTE)

    def post(self, path, body):
        sent.append(json.dumps(body, ensure_ascii=False))
        return recorded.post(path, body)

    monkeypatch.setattr(cd.CrustdataClient, "post", post)
    monkeypatch.setenv("CRUSTDATA_API_KEY", "test-key-not-real")
    batch = tmp_path / "batch.json"
    batch.write_text(json.dumps([{"date": "2026-10-03", "description": d, "amount_inr": 100 + i}
                                 for i, d in enumerate(descriptors)]), encoding="utf-8")
    store = Store(tmp_path / "state.db")
    Runner(store, CFG, "r1", batch, {"no_llm": True, "out_dir": str(tmp_path / "out")}).run()
    return build_report(store, "r1")["lines"], sent


@pytest.mark.parametrize("descriptor, searched, private", IDENTIFIERS)
def test_identifiers_are_left_out_of_every_search(tmp_path, monkeypatch, descriptor, searched, private):
    _, sent = run(tmp_path, monkeypatch, [descriptor])
    assert json.loads(sent[0]) == {"names": [searched]}
    assert json.loads(sent[1]) == {"query": f'"{searched}" company legal name'}
    assert not any(private in s.upper() for s in sent)


@pytest.mark.parametrize("descriptor", ["9876543210", "UPI 9876543210", "NEFT/50100123456789", "UPI/ravi@ybl/PAYMENT",
                                        "UPI/9876543210@ybl"])   # not searched as YBL, a real company
def test_a_descriptor_of_only_identifiers_is_not_searched(tmp_path, monkeypatch, descriptor):
    """Searched as UPI or NEFT, it could match a company of that name."""
    lines, sent = run(tmp_path, monkeypatch, [descriptor])
    assert sent == []
    assert lines[0]["status"] == "CANNOT_VERIFY"
    assert any("nothing was searched" in m for m in lines[0]["missing"])


@pytest.mark.parametrize("descriptor, verified", [
    ("SWIGGY ravikumar@ybl", False), ("SWIGGY ravi.kumar@example.com", False),   # searched as SWIGGY: says nothing of Ravi
    ("SWIGGY 9876543210@ybl", False), ("UPI-SWIGGY-RAVIKUMAR@YBL-YESB0YBLUPI-412345678901-PAYMENT", False),
    ("SWIGGY swiggystores@icici", True), ("SWIGGY 9876543210", True)])
def test_a_brand_match_is_not_used_when_an_unsearched_id_names_someone_else(tmp_path, monkeypatch, descriptor, verified):
    lines, sent = run(tmp_path, monkeypatch, [descriptor])
    assert sent and (lines[0]["status"] == "VERIFIED") is verified
    assert verified or (lines[0]["payee"] is None and any("the match is not used" in m for m in lines[0]["missing"]))


def test_plain_descriptors_are_searched_exactly_as_before():
    lines = json.loads((ROOT / "tests" / "fixtures" / "pdf_example_bank_lines.json").read_text(encoding="utf-8"))
    names = [ln["description"] for ln in lines] + ["VRL LOGISTICS LIMITED", "RAZ*SWIGGY BLR", "H&M INDIA", "7-ELEVEN 24", "UPI", "NEFT PAYMENT",
                                              "PAYMENT [SWIGGY]", "SWIGGY 2026-10-03"]
    for d in names:
        assert cd.search_name(d, CFG) == normalize_descriptor(d, CFG)["merchant"]
