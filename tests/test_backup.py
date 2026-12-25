"""Copies of the state file, going back to one, and files from another version."""
from __future__ import annotations

import os
import shutil
import sqlite3
import sys
from pathlib import Path

import pytest

import main as cli
from settlebot import backup
from settlebot.backup import BackupError, back_up, look, restore
from settlebot.payments import FakeProvider, settle
from settlebot.store import Store
from settlebot.worker_lock import RunBusy, hold_run

ROOT = Path(__file__).resolve().parents[1]
INVOICES = ROOT / "tests" / "fixtures" / "invoices_sample.json"


def runs(path):
    with sqlite3.connect(path) as c:
        out = [r[0] for r in c.execute("SELECT run_id FROM runs ORDER BY run_id")]
    c.close()
    return out


@pytest.fixture
def live(tmp_path):
    """A state file in use: its connection stays open, so the newest writes are still in the -wal file."""
    store = Store(tmp_path / "s.db")
    for n in range(3):
        store.create_run(f"r{n}", "x", "x", {})
    yield store
    store.close()


def pay(store, key="k"):
    from settlebot.ledger import Ledger
    settle(store, Ledger(store, "r0", {}), FakeProvider(Path(store.path).with_name("p.db")), {}, "r0", key, 100, {})


def test_a_copy_made_while_in_use_has_everything(live, tmp_path):
    """`cp state.db` at the same moment gives a file with no tables at all."""
    by_hand = tmp_path / "cp.db"
    shutil.copy(live.path, by_hand)
    with pytest.raises(BackupError, match="copy made by hand"):
        look(by_hand)
    made = back_up(live.path)
    assert made.parent == tmp_path / "backups" and runs(made) == ["r0", "r1", "r2"]
    assert [p.name for p in made.parent.iterdir()] == [made.name]       # one file, and nothing half-written beside it
    live.create_run("r3", "x", "x", {})
    assert len(runs(made)) == 3


def test_going_back_while_a_console_has_the_file_open(live):
    made = back_up(live.path)
    live.create_run("later", "x", "x", {})
    before, forgotten = restore(made, live.path)
    assert [r["run_id"] for r in live.q("SELECT run_id FROM runs")] == ["r0", "r1", "r2"] and forgotten == 0
    assert before and "later" in runs(before)                            # the way back


def test_a_copy_that_would_forget_a_payment_is_refused(live):
    """A forgotten payment could be made again: the same invoice in another file is matched against this table."""
    made = back_up(live.path)
    pay(live)
    with pytest.raises(BackupError, match=r"1 payment\(s\) were made or started after this copy"):
        restore(made, live.path)
    assert len(live.q("SELECT 1 FROM payments")) == 1 and len(list(made.parent.iterdir())) == 1
    assert restore(made, live.path, forget_payments=True)[1] == 1 and live.q("SELECT 1 FROM payments") == []


def test_a_damaged_state_file_can_be_replaced(live, tmp_path, capsys):
    made = back_up(live.path)
    live.close()
    db = Path(live.path)
    for end in ("-wal", "-shm"):
        db.with_name(db.name + end).unlink(missing_ok=True)
    db.write_bytes(b"not a database" * 1000)
    assert cli.main(["restore", str(made), "--db", str(db)]) == 4
    err = capsys.readouterr().err
    assert "Check with the payment provider" in err and db.read_bytes().startswith(b"not a database")
    assert cli.main(["restore", str(made), "--db", str(db), "--forget-payments"]) == 0
    assert runs(db) == ["r0", "r1", "r2"] and list(tmp_path.glob("s.db.damaged-*"))


def test_nothing_is_restored_under_a_running_worker(live):
    made = back_up(live.path)
    lock = hold_run(live.path, "r0")
    try:
        with pytest.raises(BackupError, match="a worker is running"):
            restore(made, live.path)
    finally:
        lock.release()
    restore(made, live.path)


@pytest.mark.parametrize("name, link", [("s[1].db", False), ("real.db", True)])
def test_a_running_worker_is_seen_whatever_the_file_is_called(tmp_path, name, link):
    """The locks were looked for by the name typed, as a pattern. Under a link, or with a [ in the name, none was found."""
    (tmp_path / "data").mkdir()
    db = tmp_path / "data" / name
    Store(db).close()
    made = back_up(db)
    if link:
        try:
            (tmp_path / "s.db").symlink_to(db)
        except OSError:
            pytest.skip("this account can't make links")
        db = tmp_path / "s.db"
    lock = hold_run(db, "r1")
    with pytest.raises(BackupError, match="a worker is running"):
        restore(made, db)
    lock.release()
    restore(made, db)


def test_no_worker_can_start_while_going_back(live, monkeypatch):
    """A payment made after the comparison and before the copy would be forgotten without a word."""
    hold_run(live.path, "r0").release()   # r0 has had a worker
    made, copy_file, tried = back_up(live.path), backup._copy, []

    def while_copying(source, target):
        with pytest.raises(RunBusy):
            hold_run(live.path, "r0", wait=0)
        tried.append(target)
        copy_file(source, target)

    monkeypatch.setattr(backup, "_copy", while_copying)
    restore(made, live.path)
    assert tried
    hold_run(live.path, "r0", wait=0).release()


def accounts(store, *people):
    store.conn.executescript("CREATE TABLE IF NOT EXISTS people (person TEXT PRIMARY KEY, active INTEGER);"
                             "CREATE TABLE IF NOT EXISTS sessions (token_sha TEXT PRIMARY KEY, person TEXT);"
                             "DELETE FROM people; DELETE FROM sessions;")
    for person, active in people:
        store.conn.execute("INSERT INTO people VALUES (?,?)", (person, active))
        if active:
            store.conn.execute("INSERT INTO sessions VALUES (?,?)", (f"session of {person}", person))


def test_going_back_does_not_let_a_disabled_person_in_again(live):
    """The accounts are in the state file. A copy from before Ravi was disabled brought him, and his open session, back."""
    before_sign_in = back_up(live.path)
    accounts(live, ("asha", 1), ("ravi", 1))
    with_ravi = back_up(live.path)
    accounts(live, ("asha", 1), ("ravi", 0))
    for copy in (with_ravi, before_sign_in):   # the older one would have turned sign-in off
        restore(copy, live.path)
        assert [tuple(r) for r in live.q("SELECT * FROM people ORDER BY person")] == [("asha", 1), ("ravi", 0)]
        assert [r[0] for r in live.q("SELECT person FROM sessions")] == ["asha"]


def test_a_lost_state_file_gets_the_accounts_of_the_copy_and_nobody_signed_in(live, tmp_path):
    accounts(live, ("asha", 1))
    made = back_up(live.path)
    empty = Store(tmp_path / "new.db")
    accounts(empty)
    empty.close()
    for db in (tmp_path / "new.db", tmp_path / "gone.db"):
        restore(made, db)
        with sqlite3.connect(db) as c:
            assert c.execute("SELECT person FROM people").fetchall() == [("asha",)]
            assert c.execute("SELECT * FROM sessions").fetchall() == []
        c.close()
        assert not list(tmp_path.glob("*.restoring*"))


def test_forgotten_refusals_and_holds_are_said(live, capsys):
    made = back_up(live.path)
    live.conn.execute("INSERT INTO approvals VALUES ('r0','k','PAY','ravi','REJECT','wrong goods','2026-12-25T00:00:00Z')")
    live.conn.execute("INSERT INTO vendor_holds (vendor_id, check_id, status, reason, do_not_pay, raised_at) VALUES "
                      "('V001','c','struck_off','struck off',1,'2026-12-25T00:00:00Z')")
    assert cli.main(["restore", str(made), "--db", live.path]) == 0
    assert "WARNING: 1 refusal(s) and 1 vendor hold(s) made after the copy" in capsys.readouterr().out
    assert cli.main(["restore", str(made), "--db", live.path]) == 0
    assert "WARNING" not in capsys.readouterr().out


@pytest.mark.parametrize("content, says", [(b"hello " * 500, "can't be read"), (b"", "not a SettleBot state file"), (None, "there is no copy")])
def test_a_bad_copy_is_refused_and_changes_nothing(live, tmp_path, content, says):
    bad = tmp_path / "bad.db"
    if content is not None:
        bad.write_bytes(content)
    with pytest.raises(BackupError, match=says):
        restore(bad, live.path)
    with pytest.raises(BackupError, match="itself"):
        restore(live.path, live.path)
    assert len(live.q("SELECT 1 FROM runs")) == 3


def test_damage_inside_a_copy_is_found(live, tmp_path):
    for n in range(300):
        live.create_run(f"many{n}", "x" * 300, "x", {})
    made = back_up(live.path)
    data = bytearray(made.read_bytes())
    data[9000:30000] = bytes(21000)
    made.write_bytes(data)
    with pytest.raises(BackupError, match="damaged|can't be read"):
        look(made)


def test_the_commands(tmp_path, capsys):
    common = ["--db", str(tmp_path / "s.db"), "--out", str(tmp_path / "out"), "--config", str(ROOT / "config.yaml")]
    assert cli.main(["backup", "--db", str(tmp_path / "s.db")]) == 4 and not (tmp_path / "s.db").exists()
    cli.main(["run", str(INVOICES), "--run-id", "r1", "--fake", *common])
    to = str(tmp_path / "copy.db")
    assert cli.main(["backup", "--db", str(tmp_path / "s.db"), "--to", to]) == 0
    assert "copied and checked" in capsys.readouterr().out
    assert cli.main(["backup", "--db", str(tmp_path / "s.db"), "--to", to]) == 4      # never over an older copy
    assert cli.main(["restore", to, "--db", str(tmp_path / "new" / "s.db")]) == 0 and runs(tmp_path / "new" / "s.db") == ["r1"]


@pytest.mark.skipif(sys.platform == "win32", reason="Windows keeps permissions another way")
def test_only_this_user_can_read_the_state_file_and_its_copies(live, tmp_path):
    from settlebot.web.workers import Paths
    old = os.umask(0o022)
    try:
        made = back_up(live.path)
        Paths(tmp_path / "console").make()
    finally:
        os.umask(old)
    assert [oct(p.stat().st_mode & 0o777) for p in (Path(live.path), Path(live.path + "-wal"), made)] == ["0o600"] * 3
    assert oct((tmp_path / "console").stat().st_mode & 0o777) == "0o700"


# ---- versions -------------------------------------------------------------------------------------------------
def test_a_state_file_from_before_versions_opens_and_gets_one(live):
    live.conn.execute("PRAGMA user_version=0")
    again = Store(live.path)
    assert again.one("PRAGMA user_version")[0] == backup.VERSION and len(again.q("SELECT 1 FROM runs")) == 3  # ty: ignore[not-subscriptable]


def test_a_state_file_too_old_to_use_says_so_at_once(tmp_path):
    with sqlite3.connect(tmp_path / "old.db") as c:
        c.execute("CREATE TABLE payments (run_id TEXT, item_key TEXT, receipt TEXT)")
    c.close()
    with pytest.raises(SystemExit, match=r"too old to use here \(it has no payments.amount_paise"):
        Store(tmp_path / "old.db")


def test_a_state_file_from_a_newer_version_is_left_alone(live):
    """It opened without a word, and failed with "no such column" in the middle of a run."""
    live.conn.execute("PRAGMA user_version=99")
    with pytest.raises(SystemExit, match="newer SettleBot"):
        Store(live.path)
    with pytest.raises(BackupError, match="newer SettleBot"):
        look(live.path)


def test_a_change_to_the_tables_keeps_a_copy_and_is_all_or_nothing(live, monkeypatch, capsys):
    def add_column(conn):
        conn.execute("ALTER TABLE runs ADD COLUMN note TEXT")

    def broken(conn):
        add_column(conn)
        raise RuntimeError("cut off half-way")

    monkeypatch.setattr(backup, "VERSION", 2)
    monkeypatch.setitem(backup.MIGRATIONS, 2, broken)
    with pytest.raises(RuntimeError):
        Store(live.path)
    assert live.one("PRAGMA user_version")[0] == 1 and "note" not in live.q("SELECT * FROM runs")[0].keys()  # noqa: SIM118
    monkeypatch.setitem(backup.MIGRATIONS, 2, add_column)
    again = Store(live.path)
    assert "note" in again.q("SELECT * FROM runs")[0].keys() and "A copy from before" in capsys.readouterr().err  # noqa: SIM118
    assert len(list((Path(live.path).parent / "backups").iterdir())) == 2
