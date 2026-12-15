"""Audit report: one row per line with status, payee, account, reasons and sources."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from . import billing
from .rechecks import holds_for_item
from .store import Store


def _posted_to(entry: dict[str, Any] | None) -> dict[str, Any] | None:
    """The payee and account of a line's journal entry, written as a report row writes its own account."""
    if not entry:
        return None
    return {"payee": entry["payee"],
            "account": " ".join(str(x) for x in (entry["account_code"], entry["account_name"]) if x) or None}


def build_report(store: Store, run_id: str) -> dict[str, Any]:
    run = store.get_run(run_id)
    if run is None:
        raise SystemExit(f"no run with id '{run_id}'")
    posted = {r["item_key"]: dict(r) for r in store.q("SELECT * FROM journal WHERE run_id=?", (run_id,))}
    paid = {r["item_key"]: dict(r) for r in store.q("SELECT * FROM payments WHERE run_id=?", (run_id,))}
    appr: dict[str, list] = {}
    for r in store.q("SELECT * FROM approvals WHERE run_id=? ORDER BY decided_at", (run_id,)):
        appr.setdefault(r["item_key"], []).append({"action": r["action"], "approver": r["approver"],
                                                   "decision": r["decision"], "reason": r["reason"],
                                                   "decided_at": r["decided_at"]})
    charged = billing.charges(store, run_id)
    rows = []
    for it in store.items(run_id):
        raw = json.loads(it["raw_json"])
        dec = json.loads(it["decision_json"]) if it["decision_json"] else {}
        rows.append({
            "line": it["line_no"],
            "kind": it["kind"],
            "date": raw.get("date"),
            "description": raw.get("description"),
            "amount_inr": raw.get("amount_inr", raw.get("amount")),
            "status": it["status"],
            "payee": dec.get("payee"),
            "account": (f"{dec['account_code']} {dec['account_name']}" if dec.get("account_code") else None),
            "explanation": dec.get("explanation"),
            "missing": dec.get("missing", []),
            "related_line": dec.get("related_line"),
            "citations": dec.get("citations", []),
            "posted_entry": posted.get(it["item_key"], {}).get("entry_id"),
            # Where the line is in the books. A verified line is posted under its own payee and account; a released
            # duplicate under those of the line it repeats (runner.settle_run), so its payee and account above stay
            # empty: checking never names one for a duplicate.
            "posted_to": _posted_to(posted.get(it["item_key"])),
            "approvals": appr.get(it["item_key"], []),
            "payment": ({k: paid[it["item_key"]][k] for k in ("status", "provider", "provider_id", "receipt")}
                        if it["item_key"] in paid else None),
            # Held now by a vendor re-check made after this line was verified: not paid until a person clears it.
            "vendor_hold": (" ".join(h["reason"] for h in holds_for_item(store, it)) or None
                            if it["status"] == "VERIFIED" else None),
            # The charge for this line, once it was finished without a person (billing.py); never more than one.
            "charge": charged.get(it["item_key"]),
        })
    cost = store.total_cost(run_id)
    calls = store.one("SELECT COUNT(*) AS n, SUM(cache_hit) AS c FROM ledger WHERE run_id=?", (run_id,))
    replayed = store.one("SELECT COUNT(*) AS n, COALESCE(SUM(units), 0) AS credits FROM ledger WHERE run_id=? "
                         "AND provider LIKE '%-replay' AND ok=1 AND cache_hit=0", (run_id,))
    return {
        "run_id": run_id,
        "status": run["status"],
        "elapsed_seconds": round(float(run["elapsed_seconds"]), 2),
        "total_cost_inr": round(cost, 4),
        "cost_per_line_inr": round(cost / len(rows), 4) if rows else 0.0,
        "ledger_calls": calls["n"], "cache_hits": calls["c"] or 0,  # ty: ignore[not-subscriptable]
        # Replayed calls cost nothing; keep their credits so the live cost can still be estimated.
        "replay": ({"calls": replayed["n"], "credits": round(float(replayed["credits"]), 4)}  # ty: ignore[not-subscriptable]
                   if replayed["n"] else None),  # ty: ignore[not-subscriptable]
        "billing": billing.summary(store, run_id, charged),
        "lines": rows,
    }


def unit_economics(report: dict[str, Any], cfg: dict[str, Any]) -> dict[str, Any]:
    f = cfg.get("finance", {})
    n = len(report["lines"])
    bill = report.get("billing") or {}
    done = int(bill.get("charged_lines", 0))     # lines finished without a person, each charged once (billing.py)
    price = float(f.get("price_inr_per_line") or 0)
    cost = report["total_cost_inr"]
    revenue = float(bill.get("charged_inr", 0))  # what was charged, at the price of the day each charge was made
    bench = f.get("benchmark_inr_per_line")
    replay = report.get("replay")
    live_est = None
    basis = cost
    if replay:  # nothing was spent; estimate what the same calls cost live, and judge the margin on that
        live_est = round(replay["credits"] * float(cfg.get("crustdata", {}).get("inr_per_credit", 0)), 4)
        basis = cost + live_est
    return {
        "replay": bool(replay), "live_cost_estimate_inr": live_est,
        "lines": n, "finished_lines": done, "measured_cost_inr": round(report["total_cost_inr"], 4),
        "measured_cost_per_line_inr": round(cost / n, 4) if n else 0.0,
        "price_inr_per_line": price, "revenue_inr": round(revenue, 2),
        "margin_pct": round(100 * (revenue - basis) / revenue, 1) if revenue else None,
        "benchmark_inr_per_line": bench, "benchmark_source_url": f.get("benchmark_source_url"),
        "not_charged_yet": int(bill.get("not_charged_yet", 0)), "never_charged": int(bill.get("never_charged", 0)),
        "test_charges": int(bill.get("test_lines", 0)),
    }


def print_unit_economics(ue: dict[str, Any]) -> None:
    m = f"{ue['margin_pct']}%" if ue["margin_pct"] is not None else "n/a"
    if ue.get("replay"):
        print(f"Replay: recorded responses, nothing spent. The same calls live: about INR "
              f"{ue['live_cost_estimate_inr']:.2f} at crustdata.inr_per_credit (margin below uses that).")
    print(f"Unit economics: {ue['finished_lines']}/{ue['lines']} lines finished | measured cost INR "
          f"{ue['measured_cost_inr']:.2f} ({ue['measured_cost_per_line_inr']:.2f}/line) | price INR "
          f"{ue['price_inr_per_line']:.2f}/finished line | revenue INR {ue['revenue_inr']:.2f} | margin {m}")
    later = []
    if ue.get("not_charged_yet"):
        later.append(f"{ue['not_charged_yet']} not finished yet (an invoice is charged once it is paid)")
    if ue.get("never_charged"):
        later.append(f"{ue['never_charged']} needed a person, never charged")
    if later:
        print("Not charged: " + "; ".join(later))
    if ue.get("test_charges"):
        print(f"Test charges: {ue['test_charges']} of the {ue['finished_lines']} (recorded or fixture data, or a "
              "simulated payment); counted in revenue above, never invoiced")
    if ue["benchmark_inr_per_line"] and ue["benchmark_source_url"]:
        print(f"Outsourced benchmark: INR {ue['benchmark_inr_per_line']}/line ({ue['benchmark_source_url']})")
    else:
        print("Outsourced benchmark: not sourced yet (set finance.benchmark_* in config.yaml)")


def write_report(report: dict[str, Any], out_dir: str | Path) -> Path:
    p = Path(out_dir) / report["run_id"]
    p.mkdir(parents=True, exist_ok=True)
    path = p / "report.json"
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)
    return path


def print_report(report: dict[str, Any]) -> None:
    print(f"\nRun {report['run_id']}  status={report['status']}  "
          f"cost=INR {report['total_cost_inr']:.2f}  ({report['cost_per_line_inr']:.2f}/line)  "
          f"time={report['elapsed_seconds']:.1f}s  calls={report['ledger_calls']} (cache hits {report['cache_hits']})")
    print("-" * 110)
    for r in report["lines"]:
        what = r["payee"] or "-"
        if r["account"]:
            what += f"  ->  {r['account']}"
        if r["status"] == "HELD_DUPLICATE":
            what = (f"released, posted to line {r['related_line']}'s payee and account" if r.get("posted_to")
                    else f"possible duplicate of line {r['related_line']}")
        elif r["status"] == "HELD_FRAUD":
            what = "blocked: " + (r["explanation"] or "")
        elif r["status"] == "CANNOT_VERIFY":
            what = "cannot verify: " + "; ".join(r["missing"][:1])
        if r.get("payment") and r["payment"]["provider_id"]:
            what += f"  [paid {r['payment']['provider_id']}]"
        elif r.get("vendor_hold"):
            what += "  [payment held: vendor re-check]"
        print(f"{r['line']:>3}  {r['date']!s:<11} {str(r['description'])[:24]:<24} "
              f"{float(r['amount_inr']):>12,.2f}  {r['status']:<15} {what[:60]}")
    print("-" * 110)
