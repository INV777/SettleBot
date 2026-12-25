"""An audit trail that shows when it, or what it describes, was changed by anything but SettleBot.

Every decision, posting, payment and vendor hold SettleBot writes also adds a record to the `audit` table, in the same
transaction, whichever part of the code wrote it. Each record carries the hash of itself and of the record before it, so
changing, removing or reordering one breaks every hash after it.

The records are added by triggers that exist only in SettleBot's own connections. An edit made with any other program is
therefore saved without a record, and `check` finds it by comparing each table with the last record of every row.
`python main.py audit` runs the check, and `run --pay` refuses to pay when it fails.

What it can't do: someone who can write to the file and knows this code can rebuild the whole chain. Only a copy of an
earlier seal, kept somewhere they can't reach, shows that (`audit --seen`). See docs/audit-trail.md.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
from datetime import UTC, datetime
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS audit (
    n INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    what TEXT NOT NULL,                -- the table: approvals | journal | payments | items | vendor_holds
    change TEXT NOT NULL,              -- added | changed | deleted | found (there before the trail began) | accepted
    run_id TEXT,
    row_key TEXT NOT NULL,             -- which row of the table
    row TEXT NOT NULL,                 -- the row as JSON; long or private columns only as their SHA-256
    seal TEXT NOT NULL                 -- sha256 of the seal before it and everything above
);
"""
# table: (columns that name a row, columns kept as they are, columns kept as a hash)
WATCHED: dict[str, tuple[list[str], list[str], list[str]]] = {
    "items": (["run_id", "item_key"], ["line_no", "kind", "status"], ["raw_json", "decision_json"]),
    "approvals": (["run_id", "item_key", "action", "approver"], ["decision", "reason", "decided_at"], []),
    "journal": (["run_id", "entry_id"], ["item_key", "line_no", "date", "account_code", "account_name", "payee",
                                         "amount_paise", "posted_at"], []),
    "payments": (["run_id", "item_key"], ["receipt", "status", "provider", "provider_id", "amount_paise", "created_at",
                                          "updated_at"], []),
    "vendor_holds": (["hold_id"], ["vendor_id", "check_id", "status", "reason", "do_not_pay", "raised_at", "cleared_by",
                                   "cleared_reason", "cleared_at"], ["citation_json"]),
}
TRAIL = 0x5342_4154   # "SBAT", kept in the file's header: a file that carries it had a trail, even when the table is gone
WORDS = {"items": "line", "approvals": "decision", "journal": "journal entry", "payments": "payment", "vendor_holds": "vendor hold"}


def _key(table: str, row: str = "") -> str:
    return "json_array(" + ", ".join(f"{row}{c}" for c in WATCHED[table][0]) + ")"


def _row(table: str, row: str = "") -> str:
    names, kept, hashed = WATCHED[table]
    return "json_object(" + ", ".join([f"'{c}', {row}{c}" for c in names + kept]
                                      + [f"'{c}_sha256', settlebot_sha256({row}{c})" for c in hashed]) + ")"


def _run(table: str, row: str = "") -> str:
    return f"{row}run_id" if "run_id" in WATCHED[table][0] else "NULL"


def _sha(text: str | None) -> str | None:
    return None if text is None else hashlib.sha256(text.encode("utf-8")).hexdigest()


def _seal(before: str | None, *parts: str | None) -> str:
    return hashlib.sha256(json.dumps([before or "", *parts], ensure_ascii=False).encode("utf-8")).hexdigest()


def _add(table: str, change: str, row: str = "", where: str = "") -> str:
    """The statement that adds one record: the values are worked out once, then sealed together with the last seal."""
    source = f" FROM {table} {where} ORDER BY rowid" if not row else ""
    values = (f"SELECT strftime('%Y-%m-%dT%H:%M:%SZ', 'now') AS at, {_run(table, row)} AS run_id, {_key(table, row)} AS row_key, "
              f"{_row(table, row)} AS row{source}")
    return (f"INSERT INTO audit (at, what, change, run_id, row_key, row, seal) SELECT at, '{table}', '{change}', run_id, row_key, "
            f"row, settlebot_seal((SELECT seal FROM audit ORDER BY n DESC LIMIT 1), at, '{table}', '{change}', run_id, row_key, "
            f"row) FROM ({values})")


def attach(conn: sqlite3.Connection) -> None:
    """Make this connection keep the trail. Rows already there when the trail begins are recorded as found. A file that had
    a trail and has lost the whole table gets a new one that says so, or dropping the table would hide any edit."""
    conn.create_function("settlebot_sha256", 1, _sha, deterministic=True)
    conn.create_function("settlebot_seal", -1, _seal, deterministic=True)
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='audit'").fetchone():
        conn.execute("BEGIN IMMEDIATE")
        try:
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='audit'").fetchone():
                conn.execute(SCHEMA)
                if conn.execute("PRAGMA application_id").fetchone()[0] == TRAIL:
                    _write(conn, "trail", "removed", None, "[]", "{}")
                conn.execute(f"PRAGMA application_id={TRAIL}")
                for table in WATCHED:
                    conn.create_function("settlebot_seal", -1, _Chain(conn), deterministic=False)
                    conn.execute(_add(table, "found"))
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.create_function("settlebot_seal", -1, _seal, deterministic=True)
    for table, (names, kept, hashed) in WATCHED.items():
        columns = ", ".join(names + kept + hashed)   # not the others: a line's fingerprint is only a search key
        for change, when, row in (("added", "INSERT", "NEW."), ("changed", f"UPDATE OF {columns}", "NEW."),
                                  ("deleted", "DELETE", "OLD.")):
            really = f"WHEN {_row(table, 'OLD.')} <> {_row(table, 'NEW.')} " if change == "changed" else ""
            conn.execute(f"CREATE TEMP TRIGGER IF NOT EXISTS audit_{table}_{change} AFTER {when} ON main.{table} "
                         f"{really}BEGIN {_add(table, change, row)}; END")


class _Chain:
    """settlebot_seal for a statement that adds many records at once, whose own rows a subquery may not see yet."""

    def __init__(self, conn: sqlite3.Connection):
        last = conn.execute("SELECT seal FROM audit ORDER BY n DESC LIMIT 1").fetchone()
        self.last = last[0] if last else None

    def __call__(self, _before: str | None, *parts: str | None) -> str:
        self.last = _seal(self.last, *parts)
        return self.last


# ---- checking ------------------------------------------------------------------------------------------------
def name(record: Any) -> str:
    """'record 12 (payment, run oct-1, line 3)'."""
    row = json.loads(record["row"])
    where = "".join(f", {word} {row[c]}" for c, word in (("run_id", "run"), ("line_no", "line"), ("vendor_id", "vendor"),
                                                          ("approver", "by")) if row.get(c) is not None)
    return f"record {record['n']} ({WORDS.get(record['what'], record['what'])}{where}, {record['at']})"


def check(conn: sqlite3.Connection, seen: str | None = None) -> list[str]:
    """What is wrong, most telling first, or an empty list. Reads everything from one moment, so a run writing meanwhile
    is no problem. `seen` is a seal noted earlier, as "12:ab34...": it must still be in the trail at that place."""
    conn.create_function("settlebot_sha256", 1, _sha, deterministic=True)
    began = not conn.in_transaction
    if began:
        conn.execute("BEGIN")
    try:
        return _check(conn, seen)
    finally:
        if began:
            conn.execute("COMMIT")


def _check(conn: sqlite3.Connection, seen: str | None) -> list[str]:
    broken, edits = _compare(conn, seen)
    return broken + [text for text, *_ in edits]


def _compare(conn: sqlite3.Connection, seen: str | None) -> tuple[list[str], list[tuple[str, str, str, Any]]]:
    """(what is wrong with the trail itself, the rows that don't match it as (problem, table, row key, last record))."""
    problems: list[str] = []
    edits: list[tuple[str, str, str, Any]] = []
    before, n, last, removed = None, 0, {}, None
    for r in conn.execute("SELECT * FROM audit ORDER BY n"):
        if not problems:   # after the first broken record every later one is broken too
            if r["n"] != n + 1:
                problems.append(f"{'record' if r['n'] == n + 2 else 'records'} {n + 1}{'' if r['n'] == n + 2 else f' to {r['n'] - 1}'} "
                                f"{'is' if r['n'] == n + 2 else 'are'} missing from the trail, before {name(r)}")
            elif r["seal"] != _seal(before, r["at"], r["what"], r["change"], r["run_id"], r["row_key"], r["row"]):
                problems.append(f"{name(r)} was changed after it was written")
        before, n = r["seal"], r["n"]
        last[(r["what"], r["row_key"])] = r
        removed = r if r["what"] == "trail" else None if r["what"] == "note" else removed   # a note: a person accepted it
    if removed:
        edits.append((f"the whole trail was removed, and a new one begun at {removed['at']}: nothing shows what was changed "
                      "before then", "trail", "[]", removed))
    counter = conn.execute("SELECT seq FROM sqlite_sequence WHERE name='audit'").fetchone()
    if counter and counter[0] > n:
        problems.append(f"the trail ends at record {n}, but {counter[0]} were written: the last ones were removed")
    if seen:
        at, _, seal = seen.partition(":")
        kept = conn.execute("SELECT seal FROM audit WHERE n=?", (int(at) if at.isdigit() else -1,)).fetchone()
        if kept is None or not seal or not kept[0].startswith(seal):
            problems.append(f"the seal you noted for record {at} is not the one in the trail: the trail was rebuilt since")
    for table in WATCHED:
        for r in conn.execute(f"SELECT {_key(table)} AS row_key, {_row(table)} AS row FROM {table} ORDER BY rowid"):
            record = last.pop((table, r["row_key"]), None)
            what = WORDS[table]
            if record is None or record["change"] == "deleted":
                edits.append((f"a {what} was added without SettleBot: {_brief(r['row'])}", table, r["row_key"], None))
            elif record["row"] != r["row"]:
                edits.append((f"a {what} was changed without SettleBot since {name(record)}: {_difference(record['row'], r['row'])}",
                              table, r["row_key"], record))
    for (table, key), record in last.items():
        if record["change"] != "deleted" and table in WATCHED:
            edits.append((f"a {WORDS[table]} was deleted without SettleBot: {name(record)}", table, key, record))
    return problems, edits


def accept(conn: sqlite3.Connection, who: str, why: str) -> list[str]:
    """A person has looked at every edit and takes the rows as they are now. Who, why and what stay in the trail for good.
    Returns what was accepted. A trail that is broken itself can't be mended this way."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        broken, edits = _compare(conn, None)
        if broken:
            raise ValueError(f"the trail itself was changed, so nothing can be accepted: {broken[0]}")
        if edits:
            note = json.dumps({"by": who, "why": why, "edits": [text for text, *_ in edits]}, ensure_ascii=False)
            _write(conn, "note", "accepted", None, "[]", note)
        for _, table, key, record in edits:
            if table not in WATCHED:   # the trail itself: the note says it was accepted
                continue
            added = conn.execute(_add(table, "accepted", where=f"WHERE {_key(table)} = ?"), (key,)).rowcount
            if not added:
                _write(conn, table, "deleted", record["run_id"], key, record["row"])
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return [text for text, *_ in edits]


def _write(conn: sqlite3.Connection, what: str, change: str, run_id: str | None, key: str, row: str) -> None:
    at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    before = conn.execute("SELECT seal FROM audit ORDER BY n DESC LIMIT 1").fetchone()
    conn.execute("INSERT INTO audit (at, what, change, run_id, row_key, row, seal) VALUES (?,?,?,?,?,?,?)",
                 (at, what, change, run_id, key, row, _seal(before[0] if before else None, at, what, change, run_id, key, row)))


def _brief(row: str) -> str:
    return ", ".join(f"{k} {v}" for k, v in json.loads(row).items()
                     if v is not None and k in ("run_id", "line_no", "action", "approver", "decision", "status", "payee",
                                                "amount_paise", "receipt", "vendor_id"))


def _difference(then: str, now: str) -> str:
    a, b = json.loads(then), json.loads(now)
    return "; ".join(f"{k.removesuffix('_sha256')} was changed" if k.endswith("_sha256") else f"{k} was {a.get(k)}, now {b[k]}"
                     for k in b if a.get(k) != b[k])


def last_seal(conn: sqlite3.Connection) -> str | None:
    r = conn.execute("SELECT n, seal FROM audit ORDER BY n DESC LIMIT 1").fetchone()
    return f"{r['n']}:{r['seal'][:32]}" if r else None


# ---- python main.py audit --------------------------------------------------------------------------------------
def story(conn: sqlite3.Connection, run_id: str) -> list[str]:
    """What happened in a run, one line per record that a person would care about."""
    lines = {r["item_key"]: r["line_no"] for r in conn.execute("SELECT item_key, line_no FROM items WHERE run_id=?", (run_id,))}
    records, out = conn.execute("SELECT * FROM audit WHERE run_id=? ORDER BY n", (run_id,)).fetchall(), []
    verdicts = {r["row_key"]: r["n"] for r in records if r["what"] == "items"}   # a line's last: checking settles it in steps
    for r in records:
        row = json.loads(r["row"])
        line = f"line {row.get('line_no') or lines.get(row.get('item_key'), '?')}"
        if r["what"] == "items":
            if row["status"] == "PENDING" or verdicts[r["row_key"]] != r["n"]:
                continue
            text = f"{line} checked: {row['status']}"
        elif r["what"] == "approvals":
            text = (f"{row['approver']} {'approved' if row['decision'] == 'APPROVE' else 'rejected'} "
                    f"{'paying' if row['action'] == 'PAY' else 'releasing'} {line}" + (f": {row['reason']}" if row["reason"] else ""))
        elif r["what"] == "journal":
            text = f"{line} posted to {row['account_code']} for {row['payee']}, INR {row['amount_paise'] / 100:,.2f}"
        else:
            text = (f"{line} {'paid' if row['status'] == 'CREATED' else 'payment started'}, INR {row['amount_paise'] / 100:,.2f}, "
                    f"{row['provider']}, {row['provider_id'] or row['receipt']}")
        out.append(f"{r['n']:>6}  {r['at']}  {text}{' (deleted)' if r['change'] == 'deleted' else ''}")
    return out


def command(conn: sqlite3.Connection, run_id: str | None = None, seen: str | None = None, accepted_by: str = "",
            why: str | None = None) -> int:
    if why is not None:
        if not why.strip():
            print("error: say why these edits are right: --accept \"...\"", file=sys.stderr)
            return 4
        try:
            for text in accept(conn, accepted_by, why.strip()):
                print(f"accepted by {accepted_by}: {text}")
        except ValueError as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
    if run_id:
        told = story(conn, run_id)
        print("\n".join(told) if told else f"The trail has nothing about run {run_id}.")
    problems = check(conn, seen)
    if problems:
        print(f"PROBLEM: the audit trail doesn't match. First: {problems[0]}.")
        for p in problems[1:20]:
            print(f"  also: {p}")
        if len(problems) > 20:
            print(f"  and {len(problems) - 20} more")
        print("Nothing will be paid from this state file until it does. Find out who changed it first. If an edit was right, "
              "`python main.py audit --accept \"why\"` records it under your name.")
        return 1
    count, first = conn.execute("SELECT COUNT(*), MIN(at) FROM audit").fetchone()
    found = conn.execute("SELECT COUNT(*) FROM audit WHERE change='found'").fetchone()[0]
    print(f"The audit trail is whole: {count} records" + (f" since {first}" if first else "")
          + (f", {found} of them for rows that were there before it began" if found else "") + ".")
    if count:
        print(f"Last seal: {last_seal(conn)}\nKeep a copy where nobody with access to this computer can change it. Later, "
              "`python main.py audit --seen SEAL` tells whether the trail was rebuilt since.")
    return 0
