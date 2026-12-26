"""After `run` and `report`, the terminal says what waits for a person and gives the command for it, as the console's
"Waiting for you" does. Both used to end on the report with no word of the decisions waiting or of `approve`. Offline."""
from __future__ import annotations

import argparse
import os
import re
import shlex
from pathlib import Path

import pytest

import main as cli
from settlebot.payments import FakeProvider
from settlebot.people import People
from settlebot.report import waiting_text
from settlebot.store import Store
from settlebot.worker_lock import hold_run

ROOT = Path(__file__).resolve().parents[1]
INVOICES = ROOT / "tests" / "fixtures" / "invoices_sample.json"      # 1 verified; 3 a duplicate of 1; the rest held
BANK_LINES = ROOT / "tests" / "fixtures" / "pdf_example_bank_lines.json"   # 3 a duplicate of 2


def _common(tmp_path: Path, db: Path | None = None) -> list[str]:
    return ["--db", str(db or tmp_path / "s.db"), "--out", str(tmp_path / "o"), "--config", str(ROOT / "config.yaml")]


def _said(out: str, start: str) -> list[str]:
    return [line for line in out.splitlines() if line.startswith(start)]


def test_run_and_report_say_what_waits_and_the_command_decides_it(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(ROOT)                          # so config.yaml is the default config, and left out of the command
    db = tmp_path / "s.db"
    common = _common(tmp_path)
    assert cli.main(["run", str(INVOICES), "--run-id", "w1", "--fake", *common]) == 0
    out = capsys.readouterr().out
    # Two decisions: paying line 1 and releasing line 3. The command names the state file the run is in: without
    # --db, approve opens state.db and answers "no run with id 'w1'".
    assert _said(out, "Waiting for you") == [
        f"Waiting for you: 2 decisions. To decide: python main.py approve --run-id w1 --db {db}"]
    assert "Ready to settle" not in out
    assert out.index("Waiting for you") < out.index("Run w1: finished checking")   # where approve and --pay say theirs

    # A worker on the run (the console paying it, another terminal): decisions still wait, and nothing is offered
    # that would start a second worker.
    lock = hold_run(db, "w1")
    try:
        assert cli.main(["report", "--run-id", "w1", *common]) == 0
        out = capsys.readouterr().out
        assert _said(out, "Waiting for you: 2 decisions.") and "Ready to settle" not in out
    finally:
        lock.release()

    # The printed command decides this run's cards.
    command = _said(out, "Waiting for you")[0].split("To decide: ", 1)[1]
    words = shlex.split(command) if os.name != "nt" else command.split()
    assert words[:3] == ["python", "main.py", "approve"]
    monkeypatch.setattr("builtins.input", lambda prompt="": "y")
    assert cli.main(words[2:]) == 0
    out = capsys.readouterr().out
    assert re.search(r"^2 decisions recorded by .+\.$", out, re.M)
    assert "Ready to settle: 1 invoice to pay, 1 release to post." in out

    # Both approved: `report` says what a payment run would do, and that nothing waits for a decision.
    assert cli.main(["report", "--run-id", "w1", *common]) == 0
    out = capsys.readouterr().out
    assert _said(out, "Ready to settle") == [
        "Ready to settle: 1 invoice to pay, 1 release to post. To settle, repeat the run command with --pay added "
        "(the same file, --run-id and other options)."]
    assert "Waiting for you" not in out

    pay = ["--pay", "--pay-provider", "fake", "--fake-remote-db", str(tmp_path / "remote.db")]
    assert cli.main(["run", str(INVOICES), "--run-id", "w1", "--fake", *pay, *common]) == 0
    out = capsys.readouterr().out
    assert "After settling: 1 invoice paid so far, 1 duplicate released and posted so far." in out
    assert "To decide" not in out and "Waiting for you" not in out
    assert FakeProvider(tmp_path / "remote.db").conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 1

    for cmd in (["report", "--run-id", "w1"], ["run", str(INVOICES), "--run-id", "w1", "--fake"]):
        assert cli.main([*cmd, *common]) == 0      # paid and posted: nothing waits, nothing to settle
        out = capsys.readouterr().out
        assert "Waiting for you" not in out and "Ready to settle" not in out and "To decide" not in out


def test_one_decision_and_a_run_that_waits_for_nothing(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(ROOT)
    common = _common(tmp_path)
    assert cli.main(["run", str(BANK_LINES), "--run-id", "b1", "--replay", *common]) == 0
    assert _said(capsys.readouterr().out, "Waiting for you") == [
        f"Waiting for you: 1 decision. To decide: python main.py approve --run-id b1 --db {tmp_path / 's.db'}"]
    assert cli.main(["approve", "--run-id", "b1", "--line", "3", "--action", "RELEASE_HOLD", "--no",
                     "--approver", "asha", *common]) == 0
    capsys.readouterr()
    assert cli.main(["report", "--run-id", "b1", *common]) == 0   # release rejected: nothing waits any more
    out = capsys.readouterr().out
    assert "Waiting for you" not in out and "Ready to settle" not in out

    with pytest.raises(SystemExit, match="no run with id 'nope'"):
        cli.main(["report", "--run-id", "nope", *common])
    assert "Waiting for you" not in capsys.readouterr().out


def test_with_sign_in_on_it_sends_you_to_the_console(tmp_path, capsys, monkeypatch):
    """`approve` refuses when sign-in is on (the terminal can't tell who you are), so the hint doesn't offer it."""
    monkeypatch.chdir(ROOT)
    common = _common(tmp_path)
    People(Store(tmp_path / "s.db")).add("Asha", "admin", "correct horse battery")
    assert cli.main(["run", str(INVOICES), "--run-id", "w1", "--fake", *common]) == 0
    assert _said(capsys.readouterr().out, "Waiting for you") == [
        "Waiting for you: 2 decisions. To decide: sign-in is on for this state file, so decide in the web console"]
    assert cli.main(["approve", "--run-id", "w1", *common]) == 4      # what the hint no longer offers
    pay = ["--pay", "--pay-provider", "fake", "--fake-remote-db", str(tmp_path / "remote.db")]
    capsys.readouterr()
    assert cli.main(["run", str(INVOICES), "--run-id", "w1", "--fake", *pay, *common]) == 0
    assert _said(capsys.readouterr().out, "To decide") == [
        "To decide: sign-in is on for this state file, so decide in the web console"]


def test_the_command_keeps_a_path_with_a_space_and_an_odd_run_id_whole(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(ROOT)
    db = tmp_path / "my runs" / "s.db"
    db.parent.mkdir()
    assert cli.main(["run", str(INVOICES), "--run-id", "oct run", "--fake", *_common(tmp_path, db)]) == 0
    (line,) = _said(capsys.readouterr().out, "Waiting for you")
    command = line.split("To decide: ", 1)[1]
    if os.name == "nt":
        assert command == f'python main.py approve --run-id "oct run" --db "{db}"'
    else:
        assert shlex.split(command) == ["python", "main.py", "approve", "--run-id", "oct run", "--db", str(db)]


def test_the_command_names_the_state_file_and_config_only_when_they_are_not_the_defaults(tmp_path, monkeypatch):
    monkeypatch.chdir(ROOT)
    store = Store(tmp_path / "s.db")

    def command(**kw):
        return cli._decide_with(argparse.Namespace(**{"run_id": "w1", "db": "state.db", "config": "config.yaml",
                                                      **kw}), store)

    assert command() == "python main.py approve --run-id w1"
    assert command(db=str(ROOT / "state.db"), config=str(ROOT / "config.yaml")) == "python main.py approve --run-id w1"
    # The config holds the approval rules, so a run checked under another one is decided under it too.
    assert command(config="strict.yaml") == "python main.py approve --run-id w1 --config strict.yaml"
    assert command(db="runs/oct.db") == "python main.py approve --run-id w1 --db runs/oct.db"


def test_waiting_text_counts_decisions_only():
    assert waiting_text({1: ("verified", "decide")}, "X") == "Waiting for you: 1 decision. To decide: X"
    assert waiting_text({1: ("verified", "decide"), 3: ("held", "decide"), 4: ("held", None)}, "X") == (
        "Waiting for you: 2 decisions. To decide: X")
    # Approved items wait for a payment run, which ready_to_settle_text names; held and finished lines for nothing.
    assert waiting_text({1: ("verified", "pay"), 3: ("held", "post"), 4: ("paid", None)}, "X") is None
