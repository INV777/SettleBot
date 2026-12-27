"""The evaluation suite must stay free of wrong and unsafe answers (evals/cases.yaml)."""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))


def test_evaluation_suite_has_no_wrong_or_unsafe_answer(capsys):
    import eval as suite
    assert suite.main([]) == 0, capsys.readouterr().out


def test_published_score_is_the_same_everywhere():
    """The report is measured. The badge, homepage, README and chart repeat it, so none may keep an older score."""
    def text(name):
        return (ROOT / name).read_text(encoding="utf-8")
    row = re.search(r"^\| \*\*Total\*\* .*$", text("evals/RESULTS.md"), re.M)
    assert row
    cases, lines, right, unresolved, wrong, unsafe = [int(n) for n in re.findall(r"\*\*(\d+)\*\*", row[0])[:6]]
    chart = (f"{cases} evaluation cases. {right} of {lines} lines correct, {unresolved} unresolved, {wrong} wrong, "
             f"{unsafe} unsafe.")
    assert f"{right} of {lines} right, {unsafe} unsafe" in text("evals/badge.json")
    assert f"<div>{right}<span>/{lines}</span>" in text("site/index.html")
    assert chart in text("README.md") and chart in text("docs/readme/stats.svg")
