"""Durable state in SQLite (WAL). Every state change is one transaction, so a kill
at any moment leaves the run either before or after a step, never half-way."""
from __future__ import annotations

import json
import os
import sqlite3
import time
from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import audit

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    input_sha TEXT NOT NULL,
    input_path TEXT,
    started_at TEXT NOT NULL,
    status TEXT NOT NULL,              -- RUNNING | DONE | LIMIT_REACHED
    elapsed_seconds REAL NOT NULL DEFAULT 0,
    config_json TEXT
);
CREATE TABLE IF NOT EXISTS items (
    run_id TEXT NOT NULL,
    item_key TEXT NOT NULL,
    line_no INTEGER NOT NULL,
    kind TEXT NOT NULL,
    raw_json TEXT NOT NULL,
    fingerprint TEXT,
    status TEXT NOT NULL,
    decision_json TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (run_id, item_key)
);
CREATE TABLE IF NOT EXISTS steps (
    run_id TEXT NOT NULL,
    item_key TEXT NOT NULL,
    step TEXT NOT NULL,
    status TEXT NOT NULL,              -- STARTED | DONE
    attempts INTEGER NOT NULL DEFAULT 0,
    output_json TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (run_id, item_key, step)
);
CREATE TABLE IF NOT EXISTS evidence (
    evidence_id TEXT PRIMARY KEY,      -- sha256(run|source|query|body)[:24]
    run_id TEXT NOT NULL,
    source TEXT NOT NULL,
    query_key TEXT NOT NULL,           -- cache key: same source + query reuses the response
    url TEXT,
    retrieved_at TEXT NOT NULL,
    record_date TEXT,
    body_sha256 TEXT NOT NULL,
    body TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS evidence_cache ON evidence (run_id, source, query_key);
CREATE TABLE IF NOT EXISTS journal (
    run_id TEXT NOT NULL,
    entry_id TEXT NOT NULL UNIQUE,     -- one per line of a run; books.py keeps other runs of the file from posting it again
    item_key TEXT NOT NULL,
    line_no INTEGER NOT NULL,
    date TEXT,
    account_code TEXT NOT NULL,
    account_name TEXT,
    payee TEXT,
    amount_paise INTEGER NOT NULL,
    posted_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS approvals (
    run_id TEXT NOT NULL,
    item_key TEXT NOT NULL,
    action TEXT NOT NULL,              -- PAY | RELEASE_HOLD
    approver TEXT NOT NULL,
    decision TEXT NOT NULL,            -- APPROVE | REJECT
    reason TEXT,
    decided_at TEXT NOT NULL,
    PRIMARY KEY (run_id, item_key, action, approver)
);
CREATE TABLE IF NOT EXISTS payments (
    run_id TEXT NOT NULL,
    item_key TEXT NOT NULL,
    receipt TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL,              -- IN_FLIGHT | CREATED | FAILED
    provider TEXT NOT NULL,
    provider_id TEXT,
    amount_paise INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (run_id, item_key)
);
-- Another run's payment of the same line (payments.paid_in_another_run), looked up for every line on each check.
CREATE INDEX IF NOT EXISTS payments_item ON payments (item_key);
CREATE INDEX IF NOT EXISTS journal_item ON journal (item_key);
CREATE INDEX IF NOT EXISTS approvals_item ON approvals (item_key);
CREATE TABLE IF NOT EXISTS order_checks (
    -- How many orders the provider has for a payment's receipt, counted there after paying (payments.count_orders).
    -- More than one is a double payment. The payments table can't show that: it holds one row per line.
    run_id TEXT NOT NULL,
    item_key TEXT NOT NULL,
    orders INTEGER NOT NULL,           -- the most ever seen
    checked_at TEXT NOT NULL,
    PRIMARY KEY (run_id, item_key)
);
CREATE TABLE IF NOT EXISTS account_names (
    -- Bank details whose holder name the bank confirmed as the vendor's: not checked again.
    vendor_id TEXT NOT NULL,
    account_sha TEXT NOT NULL,         -- sha256 of the account number; the number itself is not kept here
    ifsc TEXT NOT NULL,
    holder_name TEXT NOT NULL,
    evidence_id TEXT,
    run_id TEXT NOT NULL,
    checked_at TEXT NOT NULL,
    PRIMARY KEY (vendor_id, account_sha, ifsc)
);
CREATE TABLE IF NOT EXISTS vendor_checks (
    -- Every answer a re-check got about a vendor (rechecks.py). A pass's check_id is also the run_id of its
    -- evidence and ledger rows.
    check_id TEXT NOT NULL,
    vendor_id TEXT NOT NULL,
    status TEXT NOT NULL,              -- active | struck_off | ... | unknown (no record at the provider)
    name TEXT,                         -- the company's name as the provider has it
    record_date TEXT,
    evidence_id TEXT,
    problems TEXT NOT NULL,            -- JSON list of what was wrong: "status:struck_off", "name:...", "gone"
    checked_at TEXT NOT NULL,
    PRIMARY KEY (check_id, vendor_id)
);
CREATE TABLE IF NOT EXISTS vendor_holds (
    -- A re-check found a change for the worse: the vendor's invoices are held and not paid until a person
    -- clears the hold. Rows are never deleted; clearing fills in who, why and when.
    hold_id INTEGER PRIMARY KEY AUTOINCREMENT,
    vendor_id TEXT NOT NULL,
    check_id TEXT NOT NULL,
    status TEXT NOT NULL,
    reason TEXT NOT NULL,
    do_not_pay INTEGER NOT NULL,       -- 1: invoices are HELD_FRAUD; 0: CANNOT_VERIFY
    citation_json TEXT,
    raised_at TEXT NOT NULL,
    cleared_by TEXT,
    cleared_reason TEXT,
    cleared_at TEXT
);
CREATE INDEX IF NOT EXISTS vendor_holds_open ON vendor_holds (vendor_id, cleared_at);
CREATE TABLE IF NOT EXISTS charges (
    -- Outcome billing (billing.py): one row per line finished without a person. Rows are never changed.
    charge_id TEXT PRIMARY KEY,        -- sha256(run|item|charge)[:32]: one per line per run, and the id a billing
                                       -- system drops repeats by
    run_id TEXT NOT NULL,
    item_key TEXT NOT NULL,
    line_no INTEGER NOT NULL,
    kind TEXT NOT NULL,
    outcome TEXT NOT NULL,             -- posted (a bank line) | paid (an invoice)
    reference TEXT NOT NULL,           -- the journal entry, or the payment receipt
    price_paise INTEGER NOT NULL,      -- finance.price_inr_per_line in the config the run was started with
    customer TEXT NOT NULL,            -- client.name in that config
    test INTEGER NOT NULL,             -- 1: recorded or fixture data, or a simulated payment; never invoice it
    charged_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS charges_run ON charges (run_id);
CREATE TABLE IF NOT EXISTS ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    item_key TEXT,
    step TEXT,
    attempt INTEGER,
    provider TEXT NOT NULL,            -- crustdata | anthropic | razorpay | web | fake
    op TEXT NOT NULL,
    units REAL NOT NULL DEFAULT 0,
    unit_type TEXT,                    -- credits | input_tokens+output_tokens | calls
    cost_inr REAL NOT NULL DEFAULT 0,
    latency_ms INTEGER,
    ok INTEGER NOT NULL,
    cache_hit INTEGER NOT NULL DEFAULT 0,
    detail TEXT,
    ts TEXT NOT NULL
);
-- Which runs used recorded or fixture data (books.py), found without reading a long run's whole ledger.
CREATE INDEX IF NOT EXISTS ledger_practice ON ledger (run_id)
    WHERE (provider='fake' OR provider LIKE '%-replay') AND COALESCE(step, '') != 'pay';
"""


def now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class Store:
    def __init__(self, path: str | Path = "state.db", separate_runs: bool = False):
        self.path = str(path)
        # The public demo only: each run starts clean, as if nobody had run its file before. Without it, one visitor paying
        # the sample invoice would leave the next with nothing to try. Only simulated payments work (payments.settle).
        self.separate_runs = separate_runs
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        from .backup import bring_up_to_date
        if self.path != ":memory:" and not Path(self.path).exists():
            try:  # only this user may read it: it holds bank details
                os.close(os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
            except FileExistsError:
                pass  # another process got there first
        self.conn = sqlite3.connect(self.path, isolation_level=None, timeout=30)
        bring_up_to_date(self.conn, self.path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=FULL")
        self.conn.executescript(SCHEMA)
        if not separate_runs:  # the public demo deletes visitors' runs, and with them every trace
            audit.attach(self.conn)
        self._next_export: dict[str, float] = {}

    def delete_run(self, run_id: str) -> None:
        """Remove every row of one run (public demo clean-up)."""
        with self.tx() as c:
            for table in ("ledger", "payments", "approvals", "journal", "evidence", "steps", "items", "runs",
                          "account_names", "charges", "order_checks"):
                c.execute(f"DELETE FROM {table} WHERE run_id=?", (run_id,))

    def close(self) -> None:
        """Release the file (Windows can't delete an open SQLite file)."""
        self.conn.close()

    @contextmanager
    def tx(self) -> Generator[sqlite3.Connection, None, None]:
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield self.conn
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def q(self, sql: str, params: tuple | dict[str, Any] = ()) -> list[sqlite3.Row]:
        return self.conn.execute(sql, params).fetchall()

    def one(self, sql: str, params: tuple | dict[str, Any] = ()) -> sqlite3.Row | None:
        return self.conn.execute(sql, params).fetchone()

    def row(self, sql: str, params: tuple | dict[str, Any] = ()) -> sqlite3.Row:
        """The row a query always returns: a COUNT or SUM with no GROUP BY, or a row the caller knows is there. Where
        `one` would return None, this says which query found nothing, instead of a TypeError on the next line."""
        found = self.one(sql, params)
        if found is None:
            raise LookupError(f"no row for: {sql}")
        return found

    # ---- runs ---------------------------------------------------------------
    def get_run(self, run_id: str) -> sqlite3.Row | None:
        return self.one("SELECT * FROM runs WHERE run_id=?", (run_id,))

    def create_run(self, run_id: str, input_sha: str, input_path: str, cfg: dict) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT OR IGNORE INTO runs (run_id, input_sha, input_path, started_at, status, config_json)"
                " VALUES (?,?,?,?,?,?)",
                (run_id, input_sha, input_path, now_iso(), "RUNNING", json.dumps(cfg, default=str)),
            )

    def set_run_status(self, run_id: str, status: str) -> None:
        with self.tx() as c:
            c.execute("UPDATE runs SET status=? WHERE run_id=?", (status, run_id))

    def add_elapsed(self, run_id: str, seconds: float) -> None:
        with self.tx() as c:
            c.execute("UPDATE runs SET elapsed_seconds = elapsed_seconds + ? WHERE run_id=?", (seconds, run_id))

    # ---- items --------------------------------------------------------------
    def upsert_item(self, run_id: str, item_key: str, line_no: int, kind: str, raw: dict) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT OR IGNORE INTO items (run_id, item_key, line_no, kind, raw_json, status, updated_at)"
                " VALUES (?,?,?,?,?,?,?)",
                (run_id, item_key, line_no, kind, json.dumps(raw, ensure_ascii=False), "PENDING", now_iso()),
            )

    def items(self, run_id: str) -> list[sqlite3.Row]:
        return self.q("SELECT * FROM items WHERE run_id=? ORDER BY line_no", (run_id,))

    # ---- steps --------------------------------------------------------------
    def step_output(self, run_id: str, item_key: str, step: str) -> dict | None:
        row = self.one(
            "SELECT output_json FROM steps WHERE run_id=? AND item_key=? AND step=? AND status='DONE'",
            (run_id, item_key, step),
        )
        return json.loads(row["output_json"]) if row else None

    def begin_step(self, run_id: str, item_key: str, step: str) -> int:
        """Record that a step started; returns the attempt number (1, 2, ...)."""
        with self.tx() as c:
            c.execute(
                "INSERT INTO steps (run_id, item_key, step, status, attempts, updated_at) VALUES (?,?,?,?,1,?)"
                " ON CONFLICT(run_id, item_key, step) DO UPDATE SET attempts = attempts + 1, updated_at=excluded.updated_at",
                (run_id, item_key, step, "STARTED", now_iso()),
            )
            row = c.execute(
                "SELECT attempts FROM steps WHERE run_id=? AND item_key=? AND step=?", (run_id, item_key, step)
            ).fetchone()
            return int(row["attempts"])

    def finish_step(
        self,
        run_id: str,
        item_key: str,
        step: str,
        output: dict,
        effects: list[tuple[str, Any]] | None = None,
    ) -> None:
        """Mark a step DONE and apply its local side effects in the same transaction."""
        with self.tx() as c:
            for sql, params in effects or []:
                c.execute(sql, params)
            c.execute(
                "UPDATE steps SET status='DONE', output_json=?, updated_at=? WHERE run_id=? AND item_key=? AND step=?",
                (json.dumps(output, ensure_ascii=False, default=str), now_iso(), run_id, item_key, step),
            )

    # ---- evidence (also the source cache) -----------------------------------
    def cached_evidence(self, run_id: str, source: str, query_key: str) -> sqlite3.Row | None:
        return self.one(
            "SELECT * FROM evidence WHERE run_id=? AND source=? AND query_key=? ORDER BY retrieved_at DESC LIMIT 1",
            (run_id, source, query_key),
        )

    def evidence(self, evidence_id: str) -> sqlite3.Row | None:
        return self.one("SELECT * FROM evidence WHERE evidence_id=?", (evidence_id,))

    def save_evidence(self, row: dict[str, Any]) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT OR IGNORE INTO evidence (evidence_id, run_id, source, query_key, url, retrieved_at,"
                " record_date, body_sha256, body) VALUES (:evidence_id,:run_id,:source,:query_key,:url,"
                ":retrieved_at,:record_date,:body_sha256,:body)",
                row,
            )

    # ---- ledger -------------------------------------------------------------
    def ledger_add(self, row: dict[str, Any]) -> None:
        row = {"item_key": None, "step": None, "attempt": None, "units": 0, "unit_type": None,
               "cost_inr": 0.0, "latency_ms": None, "cache_hit": 0, "detail": None, "ts": now_iso(), **row}
        with self.tx() as c:
            c.execute(
                "INSERT INTO ledger (run_id, item_key, step, attempt, provider, op, units, unit_type, cost_inr,"
                " latency_ms, ok, cache_hit, detail, ts) VALUES (:run_id,:item_key,:step,:attempt,:provider,:op,"
                ":units,:unit_type,:cost_inr,:latency_ms,:ok,:cache_hit,:detail,:ts)",
                row,
            )

    def total_cost(self, run_id: str) -> float:
        return float(self.row("SELECT COALESCE(SUM(cost_inr),0) AS c FROM ledger WHERE run_id=?", (run_id,))["c"])

    def export_ledger_jsonl(self, run_id: str, path: str | Path) -> None:
        """Write the run's ledger to a file, whole each time. While lines are being checked (status RUNNING) it is written
        less and less often as it grows, never more than about a twentieth of the run's time; the database has every row
        at once. Once the run has ended or stopped at a limit, every call writes it."""
        began = time.monotonic()
        run = self.get_run(run_id)
        if run is not None and run["status"] == "RUNNING" and began < self._next_export.get(run_id, 0.0):
            return
        rows = self.q("SELECT * FROM ledger WHERE run_id=? ORDER BY id", (run_id,))
        tmp = Path(str(path) + ".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            f.writelines(json.dumps(dict(r), ensure_ascii=False) + "\n" for r in rows)
        tmp.replace(path)  # atomic rename: the file is never half-written
        self._next_export[run_id] = time.monotonic() + 20 * (time.monotonic() - began)


def monotonic() -> float:
    return time.monotonic()
