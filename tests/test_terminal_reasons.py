"""Below its table, the terminal report gives each blocked or cannot-verify line's reason in full, in the console's
words. The table's last column cuts at 60 characters, so "blocked: The invoice was sent from 'vrlgr0up.in', which i..."
stopped before the reason, and only the first point of what's missing was shown. Offline."""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

import main as cli
from settlebot.report import REPORT_WIDTH, _line_numbers, print_report, reasons_in_full

ROOT = Path(__file__).resolve().parents[1]
INVOICES = ROOT / "tests" / "fixtures" / "invoices_sample.json"   # 1 verified; 3 a duplicate of 1; 2, 5, 6 blocked; 4 unknown
BANK_LINES = ROOT / "tests" / "fixtures" / "pdf_example_bank_lines.json"   # 1, 2 verified; 3 duplicate of 2; 4 unknown
HEADING = "Why each line above was blocked or could not be verified:"


def _common(tmp_path: Path) -> list[str]:
    return ["--db", str(tmp_path / "s.db"), "--out", str(tmp_path / "o"), "--config", str(ROOT / "config.yaml")]


def _block(out: str) -> list[str]:
    """The lines under the heading, up to the rule that closes them."""
    lines = out.splitlines()
    start = lines.index(HEADING)
    end = lines.index("-" * REPORT_WIDTH, start)
    assert lines[start - 1] == "-" * REPORT_WIDTH   # straight after the table's closing rule
    return lines[start + 1:end]


def _entries(block: list[str]) -> dict[int, str]:
    """Each entry's text by line number, with the wrapping undone."""
    out: dict[int, list[str]] = {}
    for x in block:
        m = re.match(r"\s*(\d+)  (\S.*)", x)
        if m:
            out[int(m[1])] = [m[2]]
        else:
            assert x.startswith(" " * 5) and x.strip(), x     # a continuation, indented under its line number
            out[list(out)[-1]].append(x.strip())
    return {n: " ".join(parts) for n, parts in out.items()}


def _console_words(row: dict) -> str:
    """What the console shows when the line is opened: its explanation, then each point of "What's missing"."""
    return " ".join([row["explanation"], *(f"- {m}" for m in row["missing"])] if row["explanation"]
                    else [f"- {m}" for m in row["missing"]])


def _rows(out: str) -> dict[int, str]:
    return {int(x.split()[0]): x for x in out.splitlines() if re.match(r"\s*\d+  2026-", x)}


def test_each_blocked_or_unknown_invoice_gets_its_whole_reason(tmp_path, capsys):
    assert cli.main(["run", str(INVOICES), "--run-id", "w1", "--fake", *_common(tmp_path)]) == 0
    out = capsys.readouterr().out
    report = json.loads((tmp_path / "o" / "w1" / "report.json").read_text(encoding="utf-8"))
    block = _block(out)
    entries = _entries(block)
    # Blocked (2, 5, 6) and cannot verify (4); not the verified invoice or the duplicate, whose rows say it all.
    assert list(entries) == [2, 4, 5, 6]
    for row in report["lines"]:
        if row["line"] in entries:
            assert entries[row["line"]] == _console_words(row)       # every word, in the console's order
    # What the 60-character column cut off, or never showed at all.
    assert "which imitates V001's domain on file 'vrlgroup.in'" in entries[5]
    assert "differ from the vendor master (account XXXXXXXXXX0002, IFSC ICIC0000020)" in entries[2]
    assert entries[4] == ("Unknown vendor. Held for a person. - Vendor 'V009' is not in the vendor master. - The name "
                          "matches vendor V001 'VRL Logistics Limited'; check whether this is the same vendor under "
                          "a new ID before paying.")
    assert all(len(x) <= REPORT_WIDTH for x in block)
    # The table is as it was: the same rows, cut where they were.
    rows = _rows(out)
    assert rows[5].endswith("blocked: The invoice was sent from 'vrlgr0up.in', which i...")
    assert rows[4].endswith("cannot verify: Vendor 'V009' is not in the vendor master.")
    assert out.index(HEADING) < out.index("Unit economics:")


def test_an_unknown_payee_gets_every_point_of_whats_missing(tmp_path, capsys):
    assert cli.main(["run", str(BANK_LINES), "--run-id", "b1", "--replay", *_common(tmp_path)]) == 0
    out = capsys.readouterr().out
    entries = _entries(_block(out))
    assert list(entries) == [4]
    assert entries[4].startswith("No source identifies the payee. Held for a person. - No source names a payee for "
                                 "descriptor 'PAYTM*SHARMA TRD' (merchant 'SHARMA TRD'). - Crustdata company "
                                 "identify: ")
    assert entries[4].count(" - ") == 3                       # the row showed the first of three points, cut short
    assert _rows(out)[4].endswith("cannot verify: No source names a payee for descriptor 'PA...")


def test_report_prints_the_reasons_again_and_approve_after_its_decisions(tmp_path, capsys):
    common = _common(tmp_path)
    assert cli.main(["run", str(INVOICES), "--run-id", "w1", "--fake", *common]) == 0
    first = _block(capsys.readouterr().out)
    assert cli.main(["report", "--run-id", "w1", *common]) == 0
    assert _block(capsys.readouterr().out) == first
    assert cli.main(["approve", "--run-id", "w1", "--line", "1", "--action", "PAY", "--yes", "--approver", "asha",
                     *common]) == 0
    assert _block(capsys.readouterr().out) == first           # deciding a payment leaves the held lines' reasons


def test_no_reasons_when_nothing_was_blocked_or_left_unverified(capsys):
    report = {"run_id": "r", "status": "DONE", "elapsed_seconds": 0.0, "total_cost_inr": 0.0, "ledger_calls": 0,
              "cache_hits": 0, "replay": None, "lines": [
                  {"line": 1, "kind": "bank_line", "date": "2026-10-03", "description": "RAZ*SWIGGY BLR",
                   "amount_inr": 1240, "status": "VERIFIED", "payee": "Swiggy Limited", "account": "6110 Staff meals",
                   "explanation": "Verified.", "missing": [], "related_line": None, "posted_entry": "e"},
                  {"line": 2, "kind": "bank_line", "date": "2026-10-03", "description": "RAZ*SWIGGY BLR",
                   "amount_inr": 1240, "status": "HELD_DUPLICATE", "payee": None, "account": None,
                   "explanation": "Same date, descriptor and amount as line 1.", "missing": [], "related_line": 1,
                   "posted_entry": None}]}
    assert reasons_in_full(report) == []
    print_report(report, {1: ("verified", None), 2: ("held", "decide")})
    out = capsys.readouterr().out
    assert HEADING not in out and out.count("-" * REPORT_WIDTH) == 2   # the table's own two rules, nothing more


def _row(line: int, status: str, explanation: str | None, missing: list[str]) -> dict:
    return {"line": line, "status": status, "explanation": explanation, "missing": missing}


def test_reasons_are_wrapped_under_their_line_number_and_nothing_is_lost():
    url = "https://example.invalid/" + "x" * 150                   # longer than a whole line: broken, not dropped
    report = {"lines": [
        _row(7, "CANNOT_VERIFY", None, ["Vendor 'V9' is not in the vendor master."]),   # no explanation recorded
        _row(8, "CANNOT_VERIFY", None, []),                         # nothing beyond the status: no entry
        _row(1234, "HELD_FRAUD", "word " * 60 + url, ["one more point " * 10]),
    ]}
    got = reasons_in_full(report, width=80)
    assert got[0] == HEADING
    assert got[1] == "  7  - Vendor 'V9' is not in the vendor master."         # the first point takes the number
    assert not any(x.lstrip().startswith("8  ") for x in got)
    big = got[2:]
    assert big[0].startswith("1234  word word")
    assert all(x.startswith(" " * 6) for x in big[1:])                  # indented as far as the wider number
    assert all(len(x) <= 80 for x in got)
    point = next(i for i, x in enumerate(big) if x.startswith(" " * 6 + "- "))
    assert all(x.startswith(" " * 8) for x in big[point + 1:])           # a point's own lines hang under its text
    assert "".join("".join(big).split()) == "".join(("1234" + "word " * 60 + url + "- " + "one more point " * 10).split())


def test_lines_left_by_a_limit_share_one_entry(tmp_path, capsys):
    """A run stopped at a limit gives every line it left the same reason; it is printed once, not once a line."""
    config = tmp_path / "config.yaml"
    config.write_text((ROOT / "config.yaml").read_text(encoding="utf-8").replace(
        "max_cost_inr: 50.0", "max_cost_inr: 0.0", 1), encoding="utf-8")
    assert "max_cost_inr: 0.0" in config.read_text(encoding="utf-8")
    common = ["--db", str(tmp_path / "s.db"), "--out", str(tmp_path / "o"), "--config", str(config)]
    assert cli.main(["run", str(BANK_LINES), "--run-id", "l1", "--fake", *common]) == 0
    out = capsys.readouterr().out
    report = json.loads((tmp_path / "o" / "l1" / "report.json").read_text(encoding="utf-8"))
    assert [r["status"] for r in report["lines"]] == ["CANNOT_VERIFY", "CANNOT_VERIFY", "HELD_DUPLICATE",
                                                      "CANNOT_VERIFY"]
    entries = _entries(_block(out))
    assert list(entries) == [1]
    assert entries[1] == _console_words(report["lines"][0]) + " Same for lines 2 and 4."
    assert all(_console_words(r) == _console_words(report["lines"][0]) for r in report["lines"] if r["line"] != 3)


def test_the_same_reason_is_given_once_in_the_order_the_lines_come():
    no_bank = ("The bill has no bank details. Held for a person.", ["This bill has no bank account or IFSC."])
    report = {"lines": [_row(n, "CANNOT_VERIFY", *no_bank) for n in (3, 4, 5, 7, 9, 10, 12, 13, 14, 15)]
              + [_row(2, "HELD_FRAUD", "Bank details differ from the vendor master.", []),
                 _row(20, "CANNOT_VERIFY", no_bank[0], [*no_bank[1], "The GSTIN is not valid."])]}  # one point more
    assert reasons_in_full(report)[1:] == [
        "  3  The bill has no bank details. Held for a person.",
        "     - This bill has no bank account or IFSC.",
        "     Same for lines 4, 5, 7, 9, 10 and 12 to 15.",
        "  2  Bank details differ from the vendor master.",
        " 20  The bill has no bank details. Held for a person.",
        "     - This bill has no bank account or IFSC.",
        "     - The GSTIN is not valid.",
    ]
    two = {"lines": [_row(1, "HELD_FRAUD", "Blocked.", []), _row(8, "HELD_FRAUD", "Blocked.", [])]}
    assert reasons_in_full(two)[1:] == ["  1  Blocked.", "     Same for line 8."]


@pytest.mark.parametrize("numbers, words", [
    ([9], "9"), ([9, 10], "9 and 10"), ([9, 11], "9 and 11"), ([9, 10, 11], "9 to 11"),
    ([2, 4, 5, 6, 9], "2, 4 to 6 and 9"), ([9, 12, 13, 14, 52], "9, 12 to 14 and 52"),
    ([1, 2, 4, 5], "1, 2, 4 and 5"),
])
def test_line_numbers_in_words(numbers, words):
    assert _line_numbers(numbers) == words
