"""Audit report: one row per line with status, payee, account, reasons and sources."""
from __future__ import annotations

import json
import textwrap
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

from . import approvals, billing
from .books import posted_in_other_runs
from .payments import paid_in_other_runs, payment_problems
from .rechecks import held_vendor, holds_for_item, open_holds
from .store import Store

# The width of the terminal report's last column. Its text is cut to fit; what happened to a line since it was checked
# (_since_checking) follows it, whole, and a blocked or cannot-verify line's whole reason is below the table
# (reasons_in_full).
WHAT_WIDTH = 60
# The width of the rules above and below the terminal report's table, which the reasons below it are wrapped to.
REPORT_WIDTH = 110

# line_outcomes' outcomes in words (one, many), in the order the console's list of runs and run page show them: the
# same list as OUTCOME_WORDS in web/static/app.js, which a test keeps in step with this one.
OUTCOME_WORDS = (("paid", "paid", "paid"), ("paid_elsewhere", "paid in another run", "paid in other runs"),
                 ("verified", "verified", "verified"), ("released", "released", "released"),
                 ("held", "held", "held"), ("payment_rejected", "payment rejected", "payments rejected"),
                 ("cannot_verify", "cannot verify", "cannot verify"), ("paying", "paying", "paying"),
                 ("to_check", "still to check", "still to check"))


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
    order_counts = {r["item_key"]: r["orders"] for r in store.q("SELECT item_key, orders FROM order_checks WHERE "
                                                                 "run_id=?", (run_id,))}
    problems = payment_problems(store, run_id)
    paid_elsewhere = paid_in_other_runs(store, run_id)
    posted_elsewhere = posted_in_other_runs(store, run_id)
    appr: dict[str, list] = {}
    for r in store.q("SELECT * FROM approvals WHERE run_id=? ORDER BY decided_at", (run_id,)):
        appr.setdefault(r["item_key"], []).append({"action": r["action"], "approver": r["approver"],
                                                   "decision": r["decision"], "reason": r["reason"],
                                                   "decided_at": r["decided_at"]})
    for r in approvals.rejected_in_other_runs(store, run_id):
        if r["item_key"] not in paid_elsewhere:
            appr.setdefault(r["item_key"], []).append({k: r[k] for k in ("action", "approver", "decision", "reason",
                                                                         "decided_at", "run_id")})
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
            # empty: a held duplicate carries none of its own.
            "posted_to": _posted_to(posted.get(it["item_key"]) or posted_elsewhere.get(it["item_key"])),
            # The entry another run of the same file made for this line, which this run doesn't make again (books.py).
            "posted_in": ({k: posted_elsewhere[it["item_key"]][k] for k in ("run_id", "entry_id")}
                          if it["item_key"] in posted_elsewhere else None),
            "approvals": appr.get(it["item_key"], []),
            # "orders" is how many the provider itself has for the receipt (payments.count_orders): more than one is a
            # double payment, None is not counted yet. "problem" is why a started payment isn't confirmed
            # (payments.payment_problems), None when it is, or when a crash cut it off.
            "payment": ({k: paid[it["item_key"]][k] for k in ("status", "provider", "provider_id", "receipt")}
                        | {"orders": order_counts.get(it["item_key"]), "problem": problems.get(it["item_key"])}
                        if it["item_key"] in paid else None),
            # The same line of the same file paid (or its payment started) by another run, which this run never pays
            # again (payments.paid_in_another_run); None when this run has a payment of its own, or none was made.
            "paid_in": ({k: paid_elsewhere[it["item_key"]][k]
                         for k in ("run_id", "status", "provider", "provider_id", "receipt")}
                        if it["item_key"] in paid_elsewhere else None),
            # Held now by a vendor re-check made after this line was verified: not paid until a person clears it.
            "vendor_hold": (" ".join(h["reason"] for h in holds_for_item(store, it)) or None
                            if it["status"] == "VERIFIED" else None),
            # The charge for this line, once it was finished without a person (billing.py); never more than one.
            "charge": charged.get(it["item_key"]),
        })
    cost = store.total_cost(run_id)
    calls = store.row("SELECT COUNT(*) AS n, SUM(cache_hit) AS c FROM ledger WHERE run_id=?", (run_id,))
    replayed = store.row("SELECT COUNT(*) AS n, COALESCE(SUM(units), 0) AS credits FROM ledger WHERE run_id=? "
                         "AND provider LIKE '%-replay' AND ok=1 AND cache_hit=0", (run_id,))
    return {
        "run_id": run_id,
        "status": run["status"],
        "elapsed_seconds": round(float(run["elapsed_seconds"]), 2),
        "total_cost_inr": round(cost, 4),
        "cost_per_line_inr": round(cost / len(rows), 4) if rows else 0.0,
        "ledger_calls": calls["n"], "cache_hits": calls["c"] or 0,
        # Replayed calls cost nothing; keep their credits so the live cost can still be estimated.
        "replay": ({"calls": replayed["n"], "credits": round(float(replayed["credits"]), 4)}
                   if replayed["n"] else None),
        "billing": billing.summary(store, run_id, charged),
        "lines": rows,
    }


def line_outcomes(store: Store, cfg: dict[str, Any], run_id: str,
                  items: list[Any]) -> dict[int, tuple[str, str | None]]:
    """Where each line ended up, and what it is waiting for, by line number. The console's list of runs counts these,
    its run page stamps them on each line, and the terminal report tags its lines with them, so all three agree.

    Outcomes, one per line: paid, paid_elsewhere, verified, released, held, payment_rejected, cannot_verify, paying and
    to_check. They follow what settle_run does with each line: "paid" is an order the provider has; "paid_elsewhere" is
    an invoice another run paid (payments.paid_in_another_run),
    which this run never pays and asks no one about, whatever its own checks and approvals say, and one whose payment
    another run started and hasn't confirmed is "paying" here too, never paid by this run; a duplicate is "released"
    once a person's release was posted; an invoice whose payment a person rejected is "payment_rejected", hold or no
    hold; and
    any other invoice whose vendor a re-check has put on hold is held until a person clears the hold, since no payment
    is sent or finished for it until then.
    Waiting, as in the run page's "Waiting for you": decide (a payment or a release that still needs approvals), pay (an
    approved invoice that "Pay approved invoices" would pay) and post (an approved release it would post), else None.
    An approved item that settle_run would not pay or post (a payment someone also rejected, a held vendor's invoice,
    for which nothing new is sent, or a release of a line that duplicates one that was not verified) waits for nothing.
    Reads only; nothing is decided here."""
    payments = {r["item_key"]: r["status"] for r in store.q("SELECT item_key, status FROM payments WHERE run_id=?",
                                                              (run_id,))}
    decided = approvals.by_line(store, run_id)
    held_vendors = {h["vendor_id"] for h in open_holds(store)}
    elsewhere = paid_in_other_runs(store, run_id)
    posted = {r["item_key"] for r in store.q("SELECT item_key FROM journal WHERE run_id=?", (run_id,))}
    posted |= posted_in_other_runs(store, run_id).keys()
    out: dict[int, tuple[str, str | None]] = {}
    for it in items:
        key, status, wait = it["item_key"], it["status"], None
        raw = json.loads(it["raw_json"])
        amount = float(raw.get("amount_inr", raw.get("amount", 0)))
        if payments.get(key) == "CREATED":
            outcome = "paid"
        elif it["kind"] == "invoice" and key in elsewhere:
            outcome = "paid_elsewhere" if elsewhere[key]["status"] == "CREATED" else "paying"
        elif it["kind"] == "invoice" and status == "VERIFIED":
            st = approvals.verdict(cfg, "PAY", amount, decided.get((key, "PAY"), []))
            if st == "REJECTED" and key not in payments:
                # A person refused to pay it, so it is never paid, whatever a re-check finds; settle_run counts it as
                # rejected, not held. (A payment is only ever started once approved.)
                outcome = "payment_rejected"
            elif held_vendor(it) in held_vendors:
                outcome = "held"
            elif payments.get(key) == "IN_FLIGHT":
                outcome = "paying"
            else:
                outcome = "verified"
                wait = "decide" if st == "PENDING" else "pay" if st == "APPROVED" else None
        elif status == "HELD_DUPLICATE":
            if key in posted:
                outcome = "released"
            else:
                outcome = "held"
                st = approvals.verdict(cfg, "RELEASE_HOLD", amount, decided.get((key, "RELEASE_HOLD"), []))
                # settle_run posts an approved release only when the line it duplicates was verified (release_target,
                # which also says where on the release request and the terminal's card).
                postable = approvals.release_target(store, run_id, it) is not None
                wait = ("decide" if st == "PENDING" else "post" if st == "APPROVED" and postable else None)
        else:
            outcome = {"VERIFIED": "verified", "HELD_FRAUD": "held", "CANNOT_VERIFY": "cannot_verify"}.get(
                status, "to_check")
        out[int(it["line_no"])] = (outcome, wait)
    return out


def payments_to_resume(store: Store, cfg: dict[str, Any], run_id: str) -> list[int]:
    """Lines whose payment a crash cut off and a resumed payment worker would finish: started (IN_FLIGHT), never
    recorded, and still payable on the same terms settle_run checks (a verified invoice, approved, vendor not on
    hold). A held vendor's payment waits for a person, so resuming it would change nothing. Call this only while no
    worker is running for the run: with one running, a started payment is simply in progress. The console's
    "Resume paying" and the terminal's "Ready to settle" both count these (moved here from web/app.py)."""
    lines = []
    for it in store.q("SELECT i.* FROM payments p JOIN items i ON i.run_id = p.run_id AND i.item_key = p.item_key "
                      "WHERE p.run_id=? AND p.status='IN_FLIGHT' ORDER BY i.line_no", (run_id,)):
        raw = json.loads(it["raw_json"])
        amount = float(raw.get("amount_inr", raw.get("amount", 0)))
        st, _ = approvals.state(store, cfg, run_id, it["item_key"], "PAY", amount)
        if it["kind"] == "invoice" and it["status"] == "VERIFIED" and st == "APPROVED" and not holds_for_item(store, it):
            lines.append(int(it["line_no"]))
    return lines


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
        "paid_in_other_runs": int(bill.get("paid_in_other_runs", 0)),
        "test_charges": int(bill.get("test_lines", 0)),
    }


def _count(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def about_test_charges(n: int, of: int) -> str:
    """Which of a run's charges are test charges, in words that agree with the count, as the console's cost section has
    it (testChargesText in app.js): "That charge is a test charge" for one, not "Test charges: 1 of the 1"."""
    if n >= of:
        return "That charge is a test charge" if n == 1 else (
            f"{'Both' if n == 2 else f'All {n}'} charges are test charges")
    return f"1 of the {of} charges is a test charge" if n == 1 else f"{n} of the {of} charges are test charges"


def settlement_text(counts: dict[str, int]) -> str:
    """What settle_run did, in words, for the line `run --pay` prints before the report (it printed the counts as a
    Python dict). The counts are of lines as they stand after settling, so an invoice paid in an earlier pass counts
    again in the next: "paid so far", so a second `--pay` doesn't read as a second payment."""
    parts = [text for key, text in (
        ("paid", _count(counts.get("paid", 0), "invoice paid so far", "invoices paid so far")),
        ("paid_elsewhere", _count(counts.get("paid_elsewhere", 0), "invoice already paid in another run",
                                  "invoices already paid in other runs")),
        ("paying_elsewhere", _count(counts.get("paying_elsewhere", 0), "invoice being paid in another run",
                                    "invoices being paid in other runs")),
        ("released", _count(counts.get("released", 0), "duplicate released and posted so far",
                            "duplicates released and posted so far")),
        ("waiting", f"{counts.get('waiting', 0)} waiting for approval"),
        ("rejected", f"{counts.get('rejected', 0)} rejected"),
        ("held", f"{counts.get('held', 0)} not paid (vendor on hold after a re-check)"),
        ("refused", f"{counts.get('refused', 0)} refused by the payment provider"),
        ("unconfirmed", f"{counts.get('unconfirmed', 0)} not confirmed by the payment provider"),
        ("not_tried", f"{counts.get('not_tried', 0)} not tried (the payment provider isn't answering)"),
    ) if counts.get(key)]
    return f"After settling: {', '.join(parts)}." if parts else "After settling: nothing to pay or post."


def decisions_text(run_id: str, approver: str, recorded: int, left: int, others: int) -> str:
    """The line `approve` prints after its decision cards: how many answers it recorded, how many cards it left pending
    because nobody answered (`left`), and how many actions this approver has decided that still wait for another
    approver (`others`). It read "0 decision(s) recorded by root." even when nothing was waiting at all."""
    if not (recorded or left or others):
        return f"Nothing in run {run_id} is waiting for a decision."
    if recorded:
        head = f"{_count(recorded, 'decision', 'decisions')} recorded by {approver}"
    else:
        head = "No decision recorded" if left else f"Nothing for {approver} to decide"
    rest = ([f"{left} left pending"] if left else []) + ([f"{others} waiting for another approver"] if others else [])
    return "; ".join([head, *rest]) + "."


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
    if ue.get("paid_in_other_runs"):
        later.append(f"{ue['paid_in_other_runs']} already paid, being paid or posted by another run, not charged here")
    if later:
        print("Not charged: " + "; ".join(later))
    if ue.get("test_charges"):
        print(f"{about_test_charges(ue['test_charges'], ue['finished_lines'])} (recorded or fixture data, or a "
              "simulated payment): counted in revenue above, never invoiced")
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


def _since_checking(r: dict[str, Any], outcome: str) -> str:
    """What happened to a line since it was checked, where its Status (the verdict from checking, as in report.json)
    no longer tells the whole story: a verified invoice may have been paid, refused by a person, held by a vendor
    re-check or cut off mid-payment, and each still reads VERIFIED. The outcome is line_outcomes', which the console
    stamps on the line, so the terminal and the console say the same."""
    if outcome == "paid":
        order = (r.get("payment") or {}).get("provider_id")
        orders = (r.get("payment") or {}).get("orders")
        twice = ("  [not checked for a second order yet]" if orders is None else
                 f"  [PROBLEM: {orders} orders at the provider for this one payment]" if orders > 1 else "")
        return (f"[paid {order}]" if order else "[paid]") + twice
    # Another run's payment of the same line is not named by its run id here: the public demo's payment workers print
    # this report into a log a crashed run's page shows, and another visitor's run is private. report.json names it.
    if outcome == "paid_elsewhere":
        order = (r.get("paid_in") or {}).get("provider_id")
        return f"[paid in another run{f' ({order})' if order else ''}; never paid again]"
    if outcome == "paying" and r.get("paid_in"):
        return "[payment started in another run, not confirmed yet; this run never pays it]"
    if outcome == "payment_rejected":
        no = [a for a in r["approvals"] if a["action"] == "PAY" and a["decision"] == "REJECT"]
        where = " in another run" if no and all(a.get("run_id") for a in no) else ""
        return f"[payment rejected by {', '.join(dict.fromkeys(a['approver'] for a in no))}{where}]" if no else "[payment rejected]"
    if outcome == "held" and r.get("vendor_hold"):
        return "[payment held: vendor re-check]"
    problem = (r.get("payment") or {}).get("problem")
    if outcome == "paying" and problem:
        text = problem["text"]
        return (f"[not paid: the payment provider refused it: {text}]" if problem["refused"] else
                f"[not confirmed: {text}; the next payment run asks the provider first]")
    if outcome == "paying":
        return "[payment started, not confirmed yet]"
    if r.get("posted_in"):
        return "[already in the books from another run]"
    return ""


def _cut(text: str, width: int) -> str:
    return text if len(text) <= width else text[:width - 3].rstrip() + "..."


def reasons_in_full(report: dict[str, Any], width: int = REPORT_WIDTH) -> list[str]:
    """The lines printed below the terminal report's table: why each line marked "blocked" or "cannot verify" was
    held, whole and in the console's words, which open a line with its explanation and then list "What's missing".
    Empty when no line was blocked or left unverified.

    The table's last column has 60 characters, so a blocked line read "blocked: The invoice was sent from
    'vrlgr0up.in', which i..." and a cannot-verify line "cannot verify: No source names a payee for descriptor 'PA...":
    the cut fell before the reason. A cannot-verify line showed only the first point of what's missing, so an unknown
    vendor's "The name matches vendor V001 …; check whether this is the same vendor under a new ID before paying." never
    reached the terminal, and neither did a line's explanation, such as "Not looked up: the recorded responses have no
    answer for …". The table itself is unchanged. Each reason is wrapped to the width of the table's rules, under its
    line number; each point of what's missing starts with "- ".

    Lines whose reasons are word for word the same share one entry, under the first one's number, which ends "Same for
    lines 9, 12 to 40 and 52.": every line left after a run stopped at a limit gives the same reason, and so does each
    known vendor's bill in a GSTR-2B (it has no bank details), so one file could otherwise repeat it hundreds of times."""
    same: dict[tuple[str, tuple[str, ...]], list[int]] = {}   # in the order the lines come, which the table's is
    for r in report["lines"]:
        if r["status"] in ("HELD_FRAUD", "CANNOT_VERIFY") and (r["explanation"] or r["missing"]):
            same.setdefault((r["explanation"] or "", tuple(r["missing"])), []).append(r["line"])
    out = []
    for (explanation, missing), lines in same.items():
        first, *rest = lines
        lead = f"{first:>3}  "
        pad = " " * len(lead)
        paragraphs = ([(explanation, pad)] if explanation else []) + [(f"- {m}", pad + "  ") for m in missing]
        if rest:
            paragraphs.append((f"Same for line{'s' if len(rest) > 1 else ''} {_line_numbers(rest)}.", pad))
        for n, (text, hang) in enumerate(paragraphs):
            out += textwrap.wrap(text, width, initial_indent=lead if n == 0 else pad, subsequent_indent=hang,
                                 break_on_hyphens=False)
    return ["Why each line above was blocked or could not be verified:", *out] if out else []


def _line_numbers(numbers: list[int]) -> str:
    """Line numbers in words, in the order given, with three or more in a row as a range: "9", "9 and 10",
    "9, 12 to 40 and 52"."""
    runs: list[list[int]] = []
    for n in numbers:
        if runs and n == runs[-1][-1] + 1:
            runs[-1].append(n)
        else:
            runs.append([n])
    parts = [p for run in runs for p in ([f"{run[0]} to {run[-1]}"] if len(run) > 2 else [str(n) for n in run])]
    return parts[0] if len(parts) == 1 else f"{', '.join(parts[:-1])} and {parts[-1]}"


def duration_text(seconds: float) -> str:
    """As the console's durationText: a recorded or fixture run checks a batch in hundredths of a second, which one
    decimal place printed as "0.0s". Rounded half up, as JavaScript's toFixed rounds (1.25 s is "1.3 s" in both)."""
    if seconds < 0.1:
        return "under 0.1 s"
    return f"{Decimal(seconds).quantize(Decimal('0.1'), rounding=ROUND_HALF_UP)} s"


def _calls_text(calls: int, reused: int) -> str:
    """"5 calls (2 reused at no cost)": a reused call was answered from a response the run had already stored, which
    the console's list of calls marks "reused, not paid again". Not those words here: next to "1 paid" they read as if
    they were about the invoice."""
    text = _count(calls, "call", "calls")
    if reused:
        text += f" ({'' if calls == 1 else f'all {reused} ' if reused == calls else f'{reused} '}reused at no cost)"
    return text


def run_header(report: dict[str, Any], outcomes: dict[int, tuple[str, str | None]]) -> list[str]:
    """The two lines above the terminal report's table. They were one debug line, `Run x  status=DONE  cost=INR 0.00
    (0.00/line)  time=0.0s  calls=6 (cache hits 0)`, which read DONE whatever was left for a person to do.

    The first says whether checking finished, as the console's run page does ("Finished in under 0.1 s."). The second
    counts where the lines ended up in the words of the console's list of runs (from line_outcomes, so it agrees with
    each line's tag below), then what was posted to the books and spent, as the counts at the top of the run page do."""
    rid, lines = report["run_id"], _count(len(report["lines"]), "line", "lines")
    if report["status"] == "DONE":
        first = f"Run {rid}: finished checking {lines} in {duration_text(report['elapsed_seconds'])}."
    elif report["status"] == "LIMIT_REACHED":
        first = f"Run {rid}: stopped at a cost or time limit; the remaining lines were left unverified."
    else:  # RUNNING: still being checked, or a crash cut checking off (`report` and `approve` can show such a run)
        first = (f"Run {rid}: checking is not finished (still running, or cut off by a crash). The same run command "
                 "resumes it; finished steps are skipped.")
    counts: dict[str, int] = {}
    for outcome, _ in outcomes.values():
        counts[outcome] = counts.get(outcome, 0) + 1
    where = ", ".join(_count(counts[k], one, many) for k, one, many in OUTCOME_WORDS if counts.get(k))
    posted = sum(1 for r in report["lines"] if r["posted_entry"])
    spent = (f"INR {report['total_cost_inr']:,.2f} spent{' (replay)' if report.get('replay') else ''} on "
             f"{_calls_text(report['ledger_calls'], report['cache_hits'])}")
    return [first, "; ".join(x for x in (where, f"{posted} posted to the books", spent) if x)]


def waiting_text(outcomes: dict[int, tuple[str, str | None]], decide_with: str) -> str | None:
    """After `run` and `report`: the decisions in the run that wait for a person, as the console's "Waiting for you"
    counts them (a payment or a release that still needs an approval), and how to make them, or None. `decide_with` is
    the approve command for this run's state file, or where to decide instead. Both commands said nothing about them,
    so a run that needed a person ended on its report with no word of what was waiting or of `approve`."""
    decide = sum(1 for _, wait in outcomes.values() if wait == "decide")
    if not decide:
        return None
    return f"Waiting for you: {_count(decide, 'decision', 'decisions')}. To decide: {decide_with}"


def ready_to_settle_text(outcomes: dict[int, tuple[str, str | None]], resume: int = 0) -> str | None:
    """After `approve`, `run` without --pay and `report`: what a payment run would now pay, post or finish, or None.
    Pay and post are the console's "Waiting for you" counts; `resume` is payments_to_resume's count, the payments a
    crash cut off that the console offers to finish with "Resume paying". `approve` said "Run again with --pay to
    settle." every time, even when nothing was approved or ready."""
    pay = sum(1 for _, wait in outcomes.values() if wait == "pay")
    post = sum(1 for _, wait in outcomes.values() if wait == "post")
    what = []
    if pay:
        what.append(_count(pay, "invoice to pay", "invoices to pay"))
    if post:
        what.append(_count(post, "release to post", "releases to post"))
    if resume:
        what.append(_count(resume, "payment to finish (started, not confirmed yet)",
                           "payments to finish (started, not confirmed yet)"))
    if not what:
        return None
    # No command to copy: approve doesn't know the run's options, and a fixture or replay run repeated without
    # --fake or --replay would finish any step left unchecked with live sources.
    return (f"Ready to settle: {', '.join(what)}. To settle, repeat the run command with --pay added (the same file, "
            "--run-id and other options).")


def print_report(report: dict[str, Any], outcomes: dict[int, tuple[str, str | None]]) -> None:
    """The audit report as a table, for the terminal. `outcomes` are line_outcomes' answers for the same run."""
    print()
    for line in run_header(report, outcomes):
        print(line)
    print("-" * REPORT_WIDTH)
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
        # What happened since checking goes after the cut. It used to be added before it, so "[paid order_...]" lost
        # its order id, or all of it after a long payee, and "[payment held: vendor re-check]" read "[payment".
        what = _cut(what, WHAT_WIDTH)
        since = _since_checking(r, outcomes.get(r["line"], ("", None))[0])  # a line added since: no outcome yet
        if since:
            what += f"  {since}"
        print(f"{r['line']:>3}  {r['date']!s:<11} {str(r['description'])[:24]:<24} "
              f"{float(r['amount_inr']):>12,.2f}  {r['status']:<15} {what}")
    print("-" * REPORT_WIDTH)
    reasons = reasons_in_full(report)
    for line in reasons:
        print(line)
    if reasons:
        print("-" * REPORT_WIDTH)
