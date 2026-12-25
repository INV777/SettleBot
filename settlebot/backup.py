"""Safe copies of the state file, going back to one, and the state file's version.

Copying state.db by hand loses data: the newest writes are in state.db-wal, and a copy made while SettleBot runs can even
have no tables. These use SQLite's own backup, which takes everything as of one moment while others keep writing.
"""
from __future__ import annotations

import glob
import os
import sqlite3
import sys
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from filelock import Timeout

VERSION = 1   # of the tables in store.SCHEMA. New tables and indexes need no new version; a changed column does.
# version: what brings a state file from the version before up to it, inside one transaction
MIGRATIONS: dict[int, Callable[[sqlite3.Connection], None]] = {}
ACCOUNTS = ("people", "sessions")   # who may sign in to the console, when that is set up. Going back never changes these


class BackupError(ValueError):
    """Nothing was changed. The message is for the person at the terminal."""


def _version(conn: sqlite3.Connection) -> int:
    return conn.execute("PRAGMA user_version").fetchone()[0]


def bring_up_to_date(conn: sqlite3.Connection, path: str) -> None:
    """Called whenever a state file is opened. Refuses one from a newer SettleBot, whose rules this one doesn't know, and
    brings an older one up to date after making a copy of it."""
    found = _version(conn)
    if found == VERSION:
        return
    if found > VERSION:
        raise SystemExit(f"error: {path} was last used by a newer SettleBot (state file version {found}, this one knows "
                         f"{VERSION}). Nothing was changed. Update SettleBot, or restore a copy from before.")
    if found == 0 and (missing := _missing_columns(conn)):
        raise SystemExit(f"error: {path} is from a version of SettleBot too old to use here (it has no {', '.join(missing[:3])}). "
                         "Nothing was changed. Finish its runs with that version, or start a new state file.")
    steps = [v for v in range(max(found, 1) + 1, VERSION + 1) if v in MIGRATIONS]
    if steps and conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone():
        print(f"Updating {path} to version {VERSION}. A copy from before: {back_up(path)}", file=sys.stderr)
    conn.execute("BEGIN IMMEDIATE")
    try:
        if _version(conn) == found:   # else another process has just done it
            for v in steps:
                MIGRATIONS[v](conn)
            conn.execute(f"PRAGMA user_version={VERSION}")
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def _missing_columns(conn: sqlite3.Connection) -> list[str]:
    """Columns this version needs that a file from before versions lacks. Whole tables are no problem: they are added."""
    from .store import SCHEMA
    fresh = sqlite3.connect(":memory:")
    fresh.executescript(SCHEMA)
    columns = lambda c, table: {r[1] for r in c.execute(f"PRAGMA table_info({table})")}  # noqa: E731
    out = []
    for (table,) in fresh.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
        have = columns(conn, table)
        out += [f"{table}.{c}" for c in sorted(columns(fresh, table) - have)] if have else []
    fresh.close()
    return out


def _open(path: Path, what: str) -> sqlite3.Connection:
    if not path.is_file():
        raise BackupError(f"there is no {what} at {path}")
    return sqlite3.connect(path, timeout=30, isolation_level=None)


def look(path: str | Path, what: str = "state file") -> dict[str, Any]:
    """Read a state file through and through. Raises BackupError when it is damaged or isn't one."""
    conn = _open(Path(path), what)
    try:
        damage = [r[0] for r in conn.execute("PRAGMA integrity_check(3)")]
        if damage != ["ok"]:
            raise BackupError(f"the {what} {path} is damaged: {'; '.join(damage)}")
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"runs", "items", "payments", "approvals"} <= tables:
            raise BackupError(f"{path} is not a SettleBot state file, or it is a copy made by hand that missed the data")
        if _version(conn) > VERSION:
            raise BackupError(f"{path} was last used by a newer SettleBot; update SettleBot first")
        holds = "SELECT hold_id, vendor_id, raised_at FROM vendor_holds WHERE cleared_at IS NULL"
        return {"runs": conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0],
                "refusals": {tuple(r) for r in conn.execute("SELECT run_id, item_key, approver FROM approvals WHERE decision='REJECT'")},
                "holds": {tuple(r) for r in conn.execute(holds)} if "vendor_holds" in tables else set(),
                "payments": {tuple(r) for r in conn.execute("SELECT run_id, item_key, receipt FROM payments")}}
    except sqlite3.DatabaseError as e:
        raise BackupError(f"the {what} {path} can't be read: {e}") from e
    finally:
        conn.close()


def _copy(source: Path, target: Path) -> None:
    src, dst = sqlite3.connect(source, timeout=30), sqlite3.connect(target, timeout=30)
    try:
        src.backup(dst)
    finally:
        src.close()
        dst.close()


def _private(path: Path) -> None:
    """An empty file only this user can read. Bank details go in it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))


def back_up(db: str | Path, to: str | Path | None = None, tag: str = "") -> Path:
    """Copy the state file and read the copy back before giving it its name, so a file with that name is a good copy."""
    db = Path(db)
    if not db.is_file():
        raise BackupError(f"there is no state file at {db}")
    target = Path(to) if to else db.parent / "backups" / f"{db.stem}-{tag}{datetime.now():%Y%m%d-%H%M%S-%f}.db"
    if target.exists():
        raise BackupError(f"{target} is already there; choose another name")
    part = target.with_name(target.name + ".part")
    part.unlink(missing_ok=True)
    try:
        _private(part)
        _copy(db, part)
        look(part, "copy")
        with sqlite3.connect(part) as c:   # one file, not three
            c.execute("PRAGMA journal_mode=DELETE")
        c.close()
        os.replace(part, target)
    except sqlite3.DatabaseError as e:
        raise BackupError(f"the state file {db} can't be copied: {e}") from e
    except OSError as e:
        raise BackupError(f"can't write {target}: {e.strerror or e}") from e
    finally:
        part.unlink(missing_ok=True)
    return target


def _hold_workers(db: Path) -> list[Any]:
    """Take the lock of every run of this state file (worker_lock.py), so no payment starts between comparing the payments
    and going back. Raises BackupError when a worker has one."""
    from .worker_lock import _lock
    db, held = db.resolve(), []   # the locks are named after the file itself, not after a link to it
    for path in db.parent.glob(f"{glob.escape(db.name)}.*.lock"):
        lock = _lock(path)
        try:
            lock.acquire(timeout=0)
        except (Timeout, OSError) as e:
            _let_go(held)
            raise BackupError("a worker is running on this state file. Let it finish, then restore") from e
        held.append(lock)
    return held


def _let_go(locks: list[Any]) -> None:
    for lock in locks:
        lock.release()


def _keep_accounts(staged: Path, now: Path | None) -> None:
    """Give a copy the accounts the state file has now, or going back would let someone disabled since sign in again, bring
    back an old password, or turn sign-in off. Without any accounts now, the copy keeps its own, and everyone signs in again."""
    conn = sqlite3.connect(staged, timeout=30)
    try:
        has = lambda db: {r[0]: r[1] for r in conn.execute(f"SELECT name, sql FROM {db}.sqlite_master WHERE type='table'")  # noqa: E731
                          if r[0] in ACCOUNTS}
        current: dict[str, str] = {}
        if now:
            conn.execute("ATTACH DATABASE ? AS now", (str(now),))
            current = has("now")
        if "people" in current and conn.execute("SELECT 1 FROM now.people LIMIT 1").fetchone():
            for table in ACCOUNTS:
                conn.execute(f"DROP TABLE IF EXISTS main.{table}")
                if table in current:
                    conn.execute(current[table])
                    conn.execute(f"INSERT INTO main.{table} SELECT * FROM now.{table}")
        elif "sessions" in has("main"):
            conn.execute("DELETE FROM main.sessions")
        conn.commit()
    finally:
        conn.close()


def restore(copy: str | Path, db: str | Path, forget_payments: bool = False) -> tuple[Path | None, int]:
    """Put a copy back in place of the state file. Returns (the state file as it was, kept beside it; payments forgotten)."""
    copy, db = Path(copy), Path(db)
    kept = look(copy, "copy")
    if db.exists() and copy.resolve() == db.resolve():
        raise BackupError("that is the state file itself, not a copy of it")
    locks = _hold_workers(db)
    try:
        return _go_back(copy, db, kept["payments"], forget_payments)
    finally:
        _let_go(locks)


def _go_back(copy: Path, db: Path, known: set[tuple], forget_payments: bool) -> tuple[Path | None, int]:
    forgotten, before, readable = 0, None, db.exists()
    if db.exists():
        try:
            forgotten = len(look(db)["payments"] - known)
            before = back_up(db, tag="before-restore-")
        except BackupError as e:   # damaged: the reason to restore, most likely. Its payments can't be compared
            if not forget_payments:
                raise BackupError(f"{e}. Payments made since the copy can't be read from it, so SettleBot would forget them and "
                                  "could pay such an invoice again from another file. Check with the payment provider what was "
                                  "paid since the copy, then add --forget-payments") from e
            readable = False
            before = db.with_name(f"{db.name}.damaged-{datetime.now():%Y%m%d-%H%M%S}")
            for end in ("", "-wal", "-shm"):
                if (part := db.with_name(db.name + end)).exists():
                    part.replace(before.with_name(before.name + end))
        if forgotten and not forget_payments:
            Path(before).unlink()
            raise BackupError(f"{forgotten} payment(s) were made or started after this copy. SettleBot would forget them and could "
                              "pay such an invoice again from another file. Nothing was changed. If you have dealt with those "
                              "payments, add --forget-payments")
    if not db.exists():
        _private(db)
    staged = db.with_name(db.name + ".restoring")
    staged.unlink(missing_ok=True)
    try:
        _private(staged)
        _copy(copy, staged)
        _keep_accounts(staged, db if readable else None)
        _copy(staged, db)   # one transaction, so a console that has the file open goes from the old state to the new one
    finally:
        staged.unlink(missing_ok=True)
    look(db)
    return before, forgotten


def _also_forgotten(before: Path, db: str) -> str:
    """Refusals and vendor holds made after the copy. Without them something could be paid that a person or a re-check stopped."""
    try:
        was, now = look(before), look(db)
    except BackupError:   # the file as it was is damaged
        return ""
    lost = [f"{len(gone)} {what}" for key, what in (("refusals", "refusal(s)"), ("holds", "vendor hold(s)")) if (gone := was[key] - now[key])]
    return f"WARNING: {' and '.join(lost)} made after the copy are no longer known here. Make them again before anyone pays\n" if lost else ""


# ---- python main.py backup | restore -------------------------------------------------------------------------------
def add_commands(sub: Any) -> None:
    b = sub.add_parser("backup", help="make a checked copy of the state file, also while SettleBot runs")
    b.add_argument("--db", default="state.db")
    b.add_argument("--to", default=None, metavar="FILE", help="default: backups/ beside the state file, named by time")
    r = sub.add_parser("restore", help="go back to a copy made by `backup`")
    r.add_argument("copy", metavar="FILE")
    r.add_argument("--db", default="state.db")
    r.add_argument("--forget-payments", action="store_true", help="also when payments were made after the copy")


def command(args: Any) -> int:
    try:
        if args.cmd == "backup":
            made = back_up(args.db, args.to)
            has = look(made, "copy")
            print(f"copied and checked: {made} ({has['runs']} runs, {len(has['payments'])} payments)")
        else:
            before, forgotten = restore(args.copy, args.db, args.forget_payments)
            print(f"restored {args.db} from {args.copy}")
            if forgotten:
                print(f"{forgotten} payment(s) made after the copy are no longer known here")
            if before:
                print(f"the state file as it was: {before}")
                print(_also_forgotten(before, args.db), end="")
    except BackupError as e:
        print(f"error: {e}.", file=sys.stderr)
        return 4
    return 0
