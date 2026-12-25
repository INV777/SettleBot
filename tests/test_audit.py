"""The audit trail: everything SettleBot writes is in it, and an edit by anything else shows."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

import main as cli
from settlebot import approvals, audit, books, rechecks
from settlebot.store import Store, now_iso

ROOT = Path(__file__).resolve().parents[1]
INVOICES = ROOT / "tests" / "fixtures" / "invoices_sample.json"   # line 1 is verified, line 2 has changed bank details


@pytest.fixture
def paid(tmp_path):
    """A finished run whose line 1 was approved and paid through the CLI. Returns (run the CLI, the state file)."""
    db = tmp_path / "s.db"
    common = ["--db", str(db), "--out", str(tmp_path / "out"), "--config", str(ROOT / "config.yaml")]
    pay = ["run", str(INVOICES), "--run-id", "r1", "--fake", "--pay", "--pay-provider", "fake", "--fake-remote-db",
           str(tmp_path / "remote.db"), *common]
    assert cli.main(["run", str(INVOICES), "--run-id", "r1", "--fake", *common]) == 0
    assert cli.main(["approve", "--run-id", "r1", "--line", "1", "--action", "PAY", "--yes", "--approver", "asha",
                     "--reason", "matches the order", *common]) == 0
    assert cli.main(pay) == 0
    return (lambda *a: cli.main(pay if a == ("pay",) else [*a, *common])), db


def edit(db, *statements):
    """Another program: a plain connection, which keeps no trail."""
    with sqlite3.connect(db) as c:
        for s in statements:
            c.execute(s)
    c.close()


def problems(db, seen=None):
    store = Store(db)
    try:
        return audit.check(store.conn, seen)
    finally:
        store.close()


def test_a_normal_run_leaves_a_whole_trail_that_tells_the_story(paid, capsys):
    run, db = paid
    capsys.readouterr()
    assert run("audit", "--run-id", "r1") == 0
    out = capsys.readouterr().out
    told = [line.split("Z  ", 1)[1] for line in out.splitlines() if "Z  " in line]
    assert "line 2 checked: HELD_FRAUD" in told and "line 2 checked: VERIFIED" not in told
    assert told[-3:-1] == ["asha approved paying line 1: matches the order", "line 1 payment started, INR 48,000.00, fake, "
                           + Store(db).one("SELECT receipt FROM payments")["receipt"]]  # ty: ignore[not-subscriptable]
    assert told[-1].startswith("line 1 paid, INR 48,000.00, fake, order_fake_")
    assert "The audit trail is whole" in out


def test_a_held_invoice_marked_verified_by_hand_is_not_paid(paid, capsys, tmp_path):
    """The attack this is for: line 2 was held for changed bank details. Marked VERIFIED and approved straight in the
    database, it was paid, and nothing showed it."""
    run, db = paid
    edit(db, "UPDATE items SET status='VERIFIED', decision_json=(SELECT decision_json FROM items WHERE line_no=1) WHERE line_no=2",
         "INSERT INTO approvals SELECT run_id, item_key, 'PAY', 'CFO', 'APPROVE', NULL, '2026-12-25T00:00:00Z' FROM items WHERE line_no=2")
    capsys.readouterr()
    assert run("pay") == 3
    err = capsys.readouterr().err
    assert "nothing was paid" in err and "line 2" in err and "status was HELD_FRAUD, now VERIFIED" in err
    assert sqlite3.connect(tmp_path / "remote.db").execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 1   # line 1's own
    assert run("audit") == 1
    out = capsys.readouterr().out
    assert "First: a line was changed without SettleBot" in out and "a decision was added without SettleBot" in out and "CFO" in out


@pytest.mark.parametrize("sql, says", [
    ("UPDATE approvals SET approver='ravi'", "decision was added without SettleBot"),
    ("UPDATE approvals SET decided_at='2020-01-01T00:00:00Z'", "decided_at was"),
    ("DELETE FROM approvals", "decision was deleted without SettleBot"),
    ("UPDATE journal SET amount_paise=1", "amount_paise was 4800000, now 1"),
    ("UPDATE journal SET payee='Someone Else'", "payee was VRL Logistics Limited, now Someone Else"),
    ("DELETE FROM payments", "payment was deleted without SettleBot"),
    ("UPDATE payments SET provider_id='order_other'", "provider_id was"),
    ("UPDATE items SET raw_json=replace(raw_json, '50100123450001', '999988887777') WHERE line_no=1", "raw_json was changed"),
    ("INSERT INTO vendor_holds (vendor_id, check_id, status, reason, do_not_pay, raised_at) VALUES ('V001','x','x','x',1,'x')",
     "vendor hold was added without SettleBot"),
])
def test_every_kind_of_edit_shows(paid, sql, says):
    _, db = paid
    assert problems(db) == []
    edit(db, sql)
    found = problems(db)
    assert found and any(says in p for p in found), found


def test_the_first_broken_record_is_named(paid):
    """Hiding an edit by editing the trail too breaks every seal after it."""
    _, db = paid
    with sqlite3.connect(db) as c:
        n = c.execute("SELECT n FROM audit WHERE what='approvals'").fetchone()[0]
        last = c.execute("SELECT MAX(n) FROM audit").fetchone()[0]
    assert n < last
    edit(db, "UPDATE approvals SET reason='forged'", "UPDATE audit SET row=replace(row, 'matches the order', 'forged') WHERE what='approvals'")
    (first,) = problems(db)
    assert first.startswith(f"record {n} (decision, run r1, by asha, ") and "was changed after it was written" in first


@pytest.mark.parametrize("sql, says", [
    ("DELETE FROM audit WHERE n=5", "record 5 is missing from the trail, before record 6"),
    ("DELETE FROM audit WHERE n BETWEEN 5 AND 7", "records 5 to 7 are missing"),
    ("DELETE FROM audit WHERE n=(SELECT MAX(n) FROM audit)", "the last ones were removed"),
    ("UPDATE audit SET at='2020-01-01T00:00:00Z' WHERE n=3", "record 3 (line, run r1, line 3, 2020-01-01T00:00:00Z) was changed"),
])
def test_editing_the_trail_itself_shows(paid, sql, says):
    _, db = paid
    edit(db, sql)
    assert says in problems(db)[0]


def test_a_trail_rebuilt_from_scratch_shows_only_against_a_seal_kept_elsewhere(paid, capsys):
    """The limit docs/audit-trail.md states: whoever can write the file can start the trail again."""
    run, db = paid
    seal = audit.last_seal(Store(db).conn)
    assert problems(db, seal) == []
    edit(db, "UPDATE approvals SET approver='ravi'", "DROP TABLE audit", "PRAGMA application_id=0")
    assert problems(db) == []
    assert "the trail was rebuilt since" in problems(db, seal)[0]
    assert run("audit", "--seen", seal or "") == 1 and run("audit") == 0
    assert "for rows that were there before it began" in capsys.readouterr().out
    for nonsense in ("", "x", "3", "3:", "99999:ab"):
        assert bool(problems(db, nonsense)) is bool(nonsense)


def test_dropping_the_whole_trail_with_the_edit_does_not_get_it_paid(paid, capsys, tmp_path):
    """The attack above with one more line. The next command quietly began a new trail, called every row found, and paid."""
    run, db = paid
    edit(db, "UPDATE items SET status='VERIFIED', decision_json=(SELECT decision_json FROM items WHERE line_no=1) WHERE line_no=2",
         "INSERT INTO approvals SELECT run_id, item_key, 'PAY', 'CFO', 'APPROVE', NULL, '2026-12-25T00:00:00Z' FROM items WHERE line_no=2",
         "DROP TABLE audit")
    for _ in range(2):   # the new trail remembers it
        capsys.readouterr()
        assert run("pay") == 3
        assert "the whole trail was removed" in capsys.readouterr().err
    assert sqlite3.connect(tmp_path / "remote.db").execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 1   # line 1's own
    assert run("audit") == 1
    assert run("audit", "--accept", "restored by hand", "--approver", "asha") == 0   # a person can still settle it
    assert problems(db) == [] and "accepted by asha: the whole trail was removed" in capsys.readouterr().out
    edit(db, "UPDATE approvals SET approver='ravi'")
    assert problems(db)


def test_a_state_file_from_before_the_trail_is_taken_as_it_is(tmp_path):
    old = Store(tmp_path / "old.db", separate_runs=True)          # keeps no trail, like an older version
    old.create_run("r", "x", "x", {})
    for n in range(1, 4):
        old.upsert_item("r", f"k{n}", n, "invoice", {"amount_inr": n})
    old.close()
    store = Store(tmp_path / "old.db")
    assert [(r["n"], r["change"]) for r in store.q("SELECT n, change FROM audit")] == [(1, "found"), (2, "found"), (3, "found")]
    assert audit.check(store.conn) == []
    approvals.record(store, "r", "k1", "PAY", "asha", True)
    assert audit.check(store.conn) == [] and Store(tmp_path / "old.db").one("SELECT COUNT(*) FROM audit")[0] == 4  # ty: ignore[not-subscriptable]


def test_a_write_that_is_rolled_back_leaves_no_record(tmp_path):
    store = Store(tmp_path / "s.db")
    with pytest.raises(RuntimeError), store.tx() as c:
        c.execute("INSERT INTO approvals VALUES ('r','k','PAY','asha','APPROVE',NULL,'x')")
        raise RuntimeError
    assert store.q("SELECT 1 FROM audit") == [] and audit.check(store.conn) == []


def test_ignored_and_repeated_writes_add_nothing(tmp_path):
    store = Store(tmp_path / "s.db")
    approvals.record(store, "r", "k", "PAY", "asha", True)
    approvals.record(store, "r", "k", "PAY", "asha", False)        # one answer per person: this one is ignored
    entry = {"run": "r", "entry_id": "e", "key": "k", "line_no": 1, "date": None, "account_code": "1", "account_name": None,
             "payee": "P", "amount_paise": 1}
    for _ in range(2):
        store.conn.execute(*books.entry(**entry))
    assert [r["what"] for r in store.q("SELECT what FROM audit")] == ["approvals", "journal"] and audit.check(store.conn) == []


def test_raising_and_clearing_a_vendor_hold_is_in_the_trail(tmp_path):
    store = Store(tmp_path / "s.db")
    store.conn.execute("INSERT INTO vendor_holds (vendor_id, check_id, status, reason, do_not_pay, raised_at) VALUES "
                       "('V001','c','struck_off','x',1,?)", (now_iso(),))
    assert rechecks.clear_holds(store, "V001", "asha", "phoned them") == 1
    rows = [json.loads(r["row"]) for r in store.q("SELECT row FROM audit ORDER BY n")]
    assert [r["cleared_by"] for r in rows] == [None, "asha"] and audit.check(store.conn) == []


def test_two_processes_share_one_chain(tmp_path):
    a, b = Store(tmp_path / "s.db"), Store(tmp_path / "s.db")
    for n in range(20):
        approvals.record((a, b)[n % 2], "r", f"k{n}", "PAY", "asha", True)
    assert audit.check(a.conn) == [] and a.one("SELECT COUNT(*) FROM audit")[0] == 20  # ty: ignore[not-subscriptable]


def test_an_edit_that_was_right_can_be_accepted_and_stays_on_record(paid, capsys):
    """Without this, a repair by hand, or a day on an older version, would block payments for good."""
    run, db = paid
    edit(db, "UPDATE journal SET account_name='Freight'", "DELETE FROM approvals",
         "INSERT INTO approvals SELECT run_id, item_key, 'PAY', 'ravi', 'REJECT', NULL, 'x' FROM items WHERE line_no=2")
    assert run("pay") == 3 and run("audit", "--accept", " ") == 4 and len(problems(db)) == 3
    assert run("audit", "--accept", "repaired after a disk error", "--approver", "Asha") == 0
    assert capsys.readouterr().out.count("accepted by Asha") == 3 and problems(db) == []
    note = json.loads(Store(db).one("SELECT row FROM audit WHERE what='note'")["row"])  # ty: ignore[not-subscriptable]
    assert (note["by"], note["why"], len(note["edits"])) == ("Asha", "repaired after a disk error", 3)
    edit(db, "UPDATE audit SET row='{}' WHERE what='note'")
    assert run("audit", "--accept", "nothing to see") == 1 and "can't be accepted" not in capsys.readouterr().out
    assert run("pay") == 3


def test_the_demo_console_starts_no_trail(tmp_path, monkeypatch):
    pytest.importorskip("fastapi")
    from settlebot.web.app import create_app
    monkeypatch.chdir(tmp_path)
    for demo in (True, False):
        app = create_app(data_dir=tmp_path / str(demo), config_path=ROOT / "config.yaml", demo=demo, seed=False)
        with sqlite3.connect(app.state.paths.db) as c:
            assert bool(c.execute("SELECT 1 FROM sqlite_master WHERE name='audit'").fetchone()) is not demo


def test_the_public_demo_keeps_none_so_a_visitors_run_is_gone_when_deleted(tmp_path):
    demo = Store(tmp_path / "d.db", separate_runs=True)
    demo.upsert_item("r", "k", 1, "invoice", {})
    assert demo.q("SELECT 1 FROM sqlite_master WHERE name='audit'") == []


def test_every_watched_column_exists_and_the_money_tables_are_watched_whole(tmp_path):
    """A column added to one of these tables later must be added to the trail too, or an edit to it would not show."""
    store = Store(tmp_path / "s.db")
    left_out = {"items": {"fingerprint", "updated_at"}}
    for table, (names, kept, hashed) in audit.WATCHED.items():
        columns = {r["name"] for r in store.q(f"PRAGMA table_info({table})")}
        assert columns - set(names + kept + hashed) == left_out.get(table, set()), table
