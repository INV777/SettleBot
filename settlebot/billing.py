"""Outcome billing: one charge for each line finished without a person, and never two in a run.

A line is finished, and charged `finance.price_inr_per_line`, when
  - a bank line is verified and posted, or
  - an invoice is verified, posted and paid (its order exists at the payment provider).
Nothing else is charged. A line held for a person (duplicate, do not pay, cannot verify) is never charged, not even
after a person releases it. Neither is an invoice whose payment a person rejected, nor one whose vendor a re-check put
on hold after the invoice was checked and before its payment started: a person had to clear that hold. A verified
invoice waiting for approval or payment is charged when it is paid.

Each charge is one row in `charges`, with a fixed id made from the run and the line, written with INSERT OR IGNORE.
Metering again (the next command, a restart after a crash, the console showing the run) finds the row and adds
nothing, so a line is charged at most once in a run. Each run is billed on its own: the same file run again under a new
run id is charged again, except for an invoice another run paid or started paying: this run never pays it
(payments.paid_in_another_run), so it never charges it either. The price and the customer come from the config the run
was started with, so a later config or command can't change them, and a row is never changed once written.

`out/<run-id>/charges.jsonl` has one CloudEvents 1.0 record per charge. Its `id` is the charge id, so a billing system
can drop repeats. A charge is a test when the run used recorded or fixture data, or the invoice was paid through a
simulated or test-mode provider: its event type ends in `.test` and `data.test` is true. Never invoice a test charge.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .models import sha256
from .payments import paid_in_another_run
from .store import Store, now_iso

# Payment providers that move no real money. Razorpay is listed because payments.py accepts only test keys; take it
# out only when production payments are switched on (a human decision).
SIMULATED_PAYMENTS = {"fake", "razorpay"}
EVENT_TYPE = "settlebot.line.finished"


def charge_id(run_id: str, item_key: str) -> str:
    return sha256(f"{run_id}|{item_key}|charge")[:32]


def classify(store: Store, run_id: str, item: Any) -> tuple[str, dict[str, Any] | None]:
    """("charge", {outcome, reference, simulated}) for a line finished without a person, ("later", None) for one that
    may still be, ("never", None) for one a person had to handle or said no to, and ("elsewhere", None) for an invoice
    another run paid or started paying (the same line of the same file), which this run never pays."""
    if item["kind"] == "invoice" and paid_in_another_run(store, run_id, item["item_key"]):
        return "elsewhere", None                 # the same line of the same file is paid by another run, never here
    if item["status"] == "PENDING":
        return "later", None                     # the run hasn't finished this line
    if item["status"] != "VERIFIED":
        return "never", None                     # held for a person: duplicate, do not pay, cannot verify
    key = item["item_key"]
    post = store.step_output(run_id, key, "post")
    if not (post and post.get("posted")):        # posted by SettleBot itself; a person's release never counts
        return "later", None
    if item["kind"] != "invoice":
        return "charge", {"outcome": "posted", "reference": post["entry_id"], "simulated": False}
    pay = store.one("SELECT receipt, provider, status, created_at FROM payments WHERE run_id=? AND item_key=?",
                    (run_id, key))
    if _vendor_held(store, run_id, item, pay["created_at"] if pay else None):
        return "never", None
    if pay is not None and pay["status"] == "CREATED":
        return "charge", {"outcome": "paid", "reference": pay["receipt"],
                          "simulated": pay["provider"] in SIMULATED_PAYMENTS}
    if store.one("SELECT 1 FROM approvals WHERE run_id=? AND item_key=? AND action='PAY' AND decision='REJECT'",
                 (run_id, key)):
        return "never", None                     # a person rejected the payment
    return "later", None                         # waiting for approval or payment


def _vendor_held(store: Store, run_id: str, item: Any, payment_started: str | None) -> bool:
    """A re-check held the invoice's vendor after the invoice was checked, and before its payment started (or at any
    time, if no payment has started). Only a person can clear such a hold."""
    vendor_id = (json.loads(item["decision_json"] or "{}").get("extra") or {}).get("vendor_id")
    checked = store.one("SELECT updated_at FROM steps WHERE run_id=? AND item_key=? AND step='bank_check' "
                        "AND status='DONE'", (run_id, item["item_key"]))
    if not (vendor_id and checked):
        return False
    sql, params = "SELECT 1 FROM vendor_holds WHERE vendor_id=? AND raised_at >= ?", [str(vendor_id), checked[0]]
    if payment_started:
        sql, params = sql + " AND raised_at <= ?", params + [payment_started]
    return store.one(sql + " LIMIT 1", tuple(params)) is not None


def recorded_data(store: Store, run_id: str) -> bool:
    """True when the run checked lines against recorded or fixture data instead of live sources. Payment calls don't
    count here: a simulated payment marks only the invoice it paid (SIMULATED_PAYMENTS)."""
    return store.one("SELECT 1 FROM ledger WHERE run_id=? AND (provider='fake' OR provider LIKE '%-replay') "
                     "AND COALESCE(step, '') != 'pay' LIMIT 1", (run_id,)) is not None


def terms(store: Store, run_id: str, cfg: dict[str, Any]) -> tuple[int, str]:
    """(price in paise, customer) from the config the run was started with; `cfg` only if the run kept none."""
    run = store.get_run(run_id)
    started = json.loads(run["config_json"]) if run is not None and run["config_json"] else cfg
    price = float((started.get("finance") or {}).get("price_inr_per_line") or 0)
    return int(round(price * 100)), str((started.get("client") or {}).get("name") or "")


def meter(store: Store, cfg: dict[str, Any], run_id: str) -> int:
    """Charge every finished line of the run that has no charge yet. Returns how many charges were added. Reads and
    writes happen in one transaction, so a process changing the run at the same moment can't mislabel a charge."""
    with store.tx() as c:
        price_paise, customer = terms(store, run_id, cfg)
        test_data = recorded_data(store, run_id)
        rows = []
        for it in store.items(run_id):
            verdict, done = classify(store, run_id, it)
            if verdict == "charge" and done:
                rows.append((charge_id(run_id, it["item_key"]), run_id, it["item_key"], it["line_no"], it["kind"],
                             done["outcome"], done["reference"], price_paise, customer,
                             int(test_data or done["simulated"]), now_iso()))
        before = c.total_changes
        c.executemany("INSERT OR IGNORE INTO charges (charge_id, run_id, item_key, line_no, kind, outcome, reference,"
                      " price_paise, customer, test, charged_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)", rows)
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
    counts = {"charge": 0, "later": 0, "never": 0, "elsewhere": 0}
    for it in store.items(run_id):
        if it["item_key"] not in by_item:
            # A finished line not metered yet (the run is still going) is charged by the next meter: "later".
            verdict, _ = classify(store, run_id, it)
            counts["later" if verdict == "charge" else verdict] += 1
    return {"charged_lines": len(by_item),
            "charged_inr": round(sum(c["amount_inr"] for c in by_item.values()), 2),
            "test_lines": sum(1 for c in by_item.values() if c["test"]),
            "not_charged_yet": counts["later"], "never_charged": counts["never"],
            "paid_in_other_runs": counts["elsewhere"]}


def export_jsonl(store: Store, run_id: str, path: str | Path) -> Path:
    """Write the run's charges as CloudEvents 1.0 records, one per line of the file (atomic rename)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        for r in store.q("SELECT * FROM charges WHERE run_id=? ORDER BY line_no", (run_id,)):
            inr = r["price_paise"] / 100
            event = {"specversion": "1.0", "type": EVENT_TYPE + (".test" if r["test"] else ""), "source": "settlebot",
                     "id": r["charge_id"], "time": r["charged_at"]}
            if r["customer"]:  # CloudEvents: a subject, when present, is never empty
                event["subject"] = r["customer"]
            event["datacontenttype"] = "application/json"
            event["data"] = {"run_id": run_id, "line": r["line_no"], "kind": r["kind"], "outcome": r["outcome"],
                             "reference": r["reference"], "quantity": 1, "unit_price_inr": inr, "amount_inr": inr,
                             "currency": "INR", "test": bool(r["test"])}
            f.write(json.dumps(event, ensure_ascii=False) + "\n")
    tmp.replace(path)
    return path
