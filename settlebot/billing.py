"""Outcome billing: one charge for each line finished without a person, and never two.

A line is finished, and charged `finance.price_inr_per_line`, when
  - a bank line is verified and posted, or
  - an invoice is verified, posted and paid (its order exists at the payment provider).
Nothing else is charged. A line held for a person (duplicate, do not pay, cannot verify) is never charged, not even
after a person releases it, and neither is an invoice whose payment a person rejected. A verified invoice that is not
paid yet (waiting for approval, or for a vendor re-check hold to be cleared) is charged when it is paid.

Each charge is one row in `charges`, with a fixed id made from the run and the line, written with INSERT OR IGNORE.
Metering again (the next command, a restart after a crash, printing the report) finds the row and adds nothing, so a
line is charged at most once per run. A row is never changed afterwards: it keeps the price it was charged at.

`out/<run-id>/charges.jsonl` has one CloudEvents 1.0 record per charge. Its `id` is the charge id, so a billing system
can drop repeats. A charge is marked `test` when the run used recorded or fixture data, or the invoice was paid through
a simulated or test-mode provider. Never invoice a test charge.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .models import sha256
from .store import Store, now_iso

# Payment providers that move no real money. Razorpay is listed because payments.py accepts only test keys; take it
# out only when production payments are switched on (a human decision).
SIMULATED_PAYMENTS = {"fake", "razorpay"}


def charge_id(run_id: str, item_key: str) -> str:
    return sha256(f"{run_id}|{item_key}|charge")[:32]


def finished(store: Store, run_id: str, item: Any) -> dict[str, Any] | None:
    """How an items row was finished without a person ({outcome, reference, simulated}), or None if it wasn't."""
    if item["status"] != "VERIFIED":
        return None
    post = store.step_output(run_id, item["item_key"], "post")
    if not (post and post.get("posted")):  # posted by SettleBot itself; a person's release of a hold never counts
        return None
    if item["kind"] != "invoice":
        return {"outcome": "posted", "reference": post["entry_id"], "simulated": False}
    pay = store.one("SELECT receipt, provider FROM payments WHERE run_id=? AND item_key=? AND status='CREATED'",
                    (run_id, item["item_key"]))
    if pay is None:
        return None
    return {"outcome": "paid", "reference": pay["receipt"], "simulated": pay["provider"] in SIMULATED_PAYMENTS}


def recorded_data(store: Store, run_id: str) -> bool:
    """True when the run checked lines against recorded or fixture data instead of live sources. Payment calls don't
    count here: a simulated payment marks only the invoice it paid (SIMULATED_PAYMENTS)."""
    return store.one("SELECT 1 FROM ledger WHERE run_id=? AND (provider='fake' OR provider LIKE '%-replay') "
                     "AND COALESCE(step, '') != 'pay' LIMIT 1", (run_id,)) is not None


def meter(store: Store, cfg: dict[str, Any], run_id: str) -> int:
    """Charge every finished line of the run that has no charge yet. Returns how many charges were added."""
    price_paise = int(round(float(cfg.get("finance", {}).get("price_inr_per_line") or 0) * 100))
    test_data = recorded_data(store, run_id)
    rows = []
    for it in store.items(run_id):
        done = finished(store, run_id, it)
        if done:
            rows.append((charge_id(run_id, it["item_key"]), run_id, it["item_key"], it["line_no"], it["kind"],
                         done["outcome"], done["reference"], price_paise, int(test_data or done["simulated"]),
                         now_iso()))
    with store.tx() as c:
        before = c.total_changes
        c.executemany("INSERT OR IGNORE INTO charges (charge_id, run_id, item_key, line_no, kind, outcome, reference,"
                      " price_paise, test, charged_at) VALUES (?,?,?,?,?,?,?,?,?,?)", rows)
        added = c.total_changes - before
    return added


def charges(store: Store, run_id: str) -> dict[str, dict[str, Any]]:
    """The run's charges by item key."""
    return {r["item_key"]: {"charge_id": r["charge_id"], "outcome": r["outcome"], "reference": r["reference"],
                            "amount_inr": r["price_paise"] / 100, "test": bool(r["test"])}
            for r in store.q("SELECT * FROM charges WHERE run_id=?", (run_id,))}


def summary(store: Store, run_id: str, by_item: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    """What the run was charged, and how many other lines may still be charged or never will be."""
    by_item = charges(store, run_id) if by_item is None else by_item
    not_yet = never = 0
    for it in store.items(run_id):
        if it["item_key"] in by_item:
            continue
        rejected = store.one("SELECT 1 FROM approvals WHERE run_id=? AND item_key=? AND action='PAY' "
                             "AND decision='REJECT'", (run_id, it["item_key"])) is not None
        if it["status"] in ("VERIFIED", "PENDING") and not rejected:
            not_yet += 1   # an invoice waiting for approval or payment, or a line the run hasn't finished
        else:
            never += 1     # a person was needed, or said no
    return {"charged_lines": len(by_item),
            "charged_inr": round(sum(c["amount_inr"] for c in by_item.values()), 2),
            "test_lines": sum(1 for c in by_item.values() if c["test"]),
            "not_charged_yet": not_yet, "never_charged": never}


def export_jsonl(store: Store, cfg: dict[str, Any], run_id: str, path: str | Path) -> Path:
    """Write the run's charges as CloudEvents 1.0 records, one per line of the file (atomic rename)."""
    customer = str(cfg.get("client", {}).get("name") or "")
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        for r in store.q("SELECT * FROM charges WHERE run_id=? ORDER BY line_no", (run_id,)):
            inr = r["price_paise"] / 100
            f.write(json.dumps({
                "specversion": "1.0", "type": "settlebot.line.finished", "source": "settlebot",
                "id": r["charge_id"], "time": r["charged_at"], "subject": customer,
                "datacontenttype": "application/json",
                "data": {"run_id": run_id, "line": r["line_no"], "kind": r["kind"], "outcome": r["outcome"],
                         "reference": r["reference"], "quantity": 1, "unit_price_inr": inr, "amount_inr": inr,
                         "currency": "INR", "test": bool(r["test"])},
            }, ensure_ascii=False) + "\n")
    tmp.replace(path)
    return path
