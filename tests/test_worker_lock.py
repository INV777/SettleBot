"""One worker per run (settlebot/worker_lock.py), with real worker processes killed for real. Offline."""
from __future__ import annotations

import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

import main as cli
from settlebot.worker_lock import RunBusy, hold_run, is_held, lock_path

ROOT = Path(__file__).resolve().parents[1]
INVOICES = ROOT / "tests" / "fixtures" / "invoices_sample.json"
BANK_LINES = ROOT / "tests" / "fixtures" / "pdf_example_bank_lines.json"


def _args(tmp_path, *extra, run_id="r1", batch=INVOICES):
    return ["run", str(batch), "--run-id", run_id, "--fake", "--db", str(tmp_path / "s.db"),
            "--out", str(tmp_path / "o"), "--config", str(ROOT / "config.yaml"), *extra]


def _worker(args):
    return subprocess.Popen([sys.executable, str(ROOT / "main.py"), *args], cwd=ROOT, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def _wait_for(check, timeout=30.0):
    end = time.time() + timeout
    while time.time() < end:
        if check():
            return
        time.sleep(0.02)
    raise AssertionError("timed out")


def _approved_invoices(tmp_path):
    """Invoices checked and line 1 approved, plus a provider that, like Razorpay, takes a second order with the same
    receipt. (The fake provider's own table refuses one, which would hide a double payment.) Returns the pay command
    and the provider's database."""
    assert cli.main(_args(tmp_path)) == 0
    assert cli.main(["approve", "--run-id", "r1", "--line", "1", "--action", "PAY", "--yes", "--approver", "asha",
                     "--db", str(tmp_path / "s.db"), "--out", str(tmp_path / "o"),
                     "--config", str(ROOT / "config.yaml")]) == 0
    remote = tmp_path / "remote.db"
    con = sqlite3.connect(remote)
    con.execute("CREATE TABLE orders (id TEXT, receipt TEXT, amount INTEGER, notes TEXT, created_at TEXT)")
    con.commit()
    con.close()
    return _args(tmp_path, "--pay", "--pay-provider", "fake", "--fake-remote-db", str(remote), "--slow", "1"), remote


def _orders(remote):
    con = sqlite3.connect(remote, timeout=30)
    try:
        return con.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
    finally:
        con.close()


def test_two_payment_workers_at_once_place_one_order(tmp_path):
    """Both used to look the receipt up, find no order, and place one each."""
    pay, remote = _approved_invoices(tmp_path)
    workers = [_worker(pay), _worker(pay)]
    errors = [w.communicate(timeout=60)[1].decode() for w in workers]
    assert _orders(remote) == 1, errors
    # The second waits a few seconds for the first. Refused or let in after it ended, it places nothing.
    assert 0 in [w.returncode for w in workers] and {w.returncode for w in workers} <= {0, 5}, errors


def test_a_second_worker_is_refused_and_a_killed_one_leaves_no_stale_lock(tmp_path, capsys):
    pay, remote = _approved_invoices(tmp_path)
    db = tmp_path / "s.db"
    assert not is_held(db, "r1")
    first = _worker(pay)
    try:
        _wait_for(lambda: is_held(db, "r1"))
        with pytest.raises(RunBusy):
            hold_run(db, "r1", wait=0)
        assert not is_held(db, "r2")          # another run in the same state file is free
        _wait_for(lambda: _orders(remote) == 1)
    finally:
        first.kill()                          # after the order was placed, before it was recorded
        first.communicate()
    assert lock_path(db, "r1").exists()       # the file stays, and means nothing without a lock on it
    capsys.readouterr()
    assert cli.main(pay) == 0                 # the next worker gets the run at once and adopts the order
    assert _orders(remote) == 1 and "1 paid" in capsys.readouterr().out
    assert not is_held(db, "r1")


def test_a_refused_worker_changes_nothing_and_says_why(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(hold_run, "__defaults__", (0.1,))  # no need to wait the usual few seconds
    lock = hold_run(tmp_path / "s.db", "r1")
    try:
        assert cli.main(_args(tmp_path)) == 5
        said = capsys.readouterr()
        assert "run 'r1' already has a worker running" in said.err and said.out == ""
        con = sqlite3.connect(tmp_path / "s.db")
        assert con.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0
        con.close()
        assert cli.main(_args(tmp_path, run_id="r2", batch=BANK_LINES)) == 0
    finally:
        lock.release()
    assert cli.main(_args(tmp_path)) == 0


def test_lock_files_are_one_per_run_and_state_file(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert lock_path("s.db", "r1") == lock_path(tmp_path / "s.db", "r1")     # however the state file is named
    odd = ["a/b", "a_b", "a:b", "A_b", "../a_b", "x" * 300]
    paths = [lock_path("s.db", r) for r in odd]
    assert len({str(p).lower() for p in paths}) == len(odd)                  # also where file names ignore case
    assert all(p.parent == tmp_path.resolve() and len(p.name) < 120 for p in paths)


def test_a_lock_that_cannot_be_used_counts_as_taken(tmp_path, capsys):
    """Another user's lock file, or a file system without locks. It must neither start a worker nor break the console's
    list of runs. (A folder in the file's place gives an OSError for every user, root included.)"""
    lock_path(tmp_path / "s.db", "r1").mkdir()
    assert is_held(tmp_path / "s.db", "r1")
    assert cli.main(_args(tmp_path)) == 5
    assert "can't lock run 'r1'" in capsys.readouterr().err
