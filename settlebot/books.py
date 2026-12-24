"""The books. A line of a file is posted once, however many runs check that file.

An item key is the line's position in a file of the same bytes (LineItem.item_key), so another run with the same key was
given the same file. A changed file is a new file, and its lines are posted as new ones."""
from __future__ import annotations

from typing import Any

from .store import Store

# Any call answered from recorded or fixture data. Payment calls don't count: a simulated payment marks only its invoice.
_PRACTICE = ("SELECT 1 FROM ledger l WHERE l.run_id={run} AND (l.provider='fake' OR l.provider LIKE '%-replay') "
             "AND COALESCE(l.step, '') != 'pay'")
# Entries that other runs (not :run) made for the same line. A practice run's entries don't count for a live run, or trying
# a file on recorded data first would keep it out of the books for good.
_ELSEWHERE = ("j.run_id<>:run AND (EXISTS (" + _PRACTICE.format(run=":run") + ") OR NOT EXISTS ("
              + _PRACTICE.format(run="j.run_id") + "))")


def recorded_data(store: Store, run_id: str) -> bool:
    """True when the run checked lines against recorded or fixture data instead of live sources."""
    return store.one(_PRACTICE.format(run="?") + " LIMIT 1", (run_id,)) is not None


def posted_in_another_run(store: Store, run_id: str, item_key: str) -> dict | None:
    """The entry another run made for this line, when this run has none of its own; else None."""
    if store.one("SELECT 1 FROM journal WHERE run_id=? AND item_key=?", (run_id, item_key)):
        return None
    row = store.one(f"SELECT j.* FROM journal j WHERE j.item_key=:key AND {_ELSEWHERE} ORDER BY j.posted_at, j.run_id",
                    {"key": item_key, "run": run_id})
    return dict(row) if row else None


def posted_in_other_runs(store: Store, run_id: str) -> dict[str, dict]:
    """posted_in_another_run for every line of a run at once, by item key."""
    out: dict[str, dict] = {}
    for r in store.q("SELECT j.* FROM items i JOIN journal j ON j.item_key = i.item_key WHERE i.run_id=:run AND "
                     f"{_ELSEWHERE} AND NOT EXISTS (SELECT 1 FROM journal o WHERE o.run_id=:run AND o.item_key=i.item_key) "
                     "ORDER BY j.posted_at, j.run_id", {"run": run_id}):
        out.setdefault(r["item_key"], dict(r))
    return out


def entry(**row: Any) -> tuple[str, dict[str, Any]]:
    """The statement that posts a line, unless another run has. The check is part of the statement, so two runs of one
    file that reach a line at the same moment can't both post it."""
    return ("INSERT OR IGNORE INTO journal (run_id, entry_id, item_key, line_no, date, account_code, account_name, payee,"
            " amount_paise, posted_at) SELECT :run, :entry_id, :key, :line_no, :date, :account_code, :account_name, :payee,"
            f" :amount_paise, datetime('now') WHERE NOT EXISTS (SELECT 1 FROM journal j WHERE j.item_key=:key AND {_ELSEWHERE})",
            row)
