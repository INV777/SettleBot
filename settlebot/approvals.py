"""Human approval for actions that cannot be undone. Decisions live in the database,
so a pending approval survives a kill and is never asked twice."""
from __future__ import annotations

import json
import unicodedata
from typing import Any

from . import books, tds_advice
from .payments import paid_in_another_run
from .pii_guard import mask_account
from .rechecks import holds_for_item
from .store import Store, now_iso


def required_approvers(cfg: dict[str, Any], action: str, amount_inr: float) -> int:
    """The matching rule with the highest threshold wins, so rule order in config doesn't matter."""
    best = None
    for r in cfg.get("approvals", {}).get("rules", []):
        if r.get("action") == action and amount_inr >= float(r.get("min_amount_inr", 0)):
            if best is None or float(r.get("min_amount_inr", 0)) >= float(best.get("min_amount_inr", 0)):
                best = r
    return int(best["approvers"]) if best else 1


def person(name: str) -> str:
    """One spelling per approver, for counting people: "Asha", "asha" and "Asha " are one, and so is a name pasted with an
    invisible character in it. The name is stored as typed. Empty for a name with nothing to see in it."""
    seen = "".join(ch for ch in unicodedata.normalize("NFKC", name) if unicodedata.category(ch) != "Cf")
    return " ".join(seen.casefold().split())


def approved_by(rows: list[dict]) -> set[str]:
    """The different people who approved. A blank name is nobody."""
    return {person(r["approver"]) for r in rows if r["decision"] == "APPROVE"} - {""}


def has_decided(rows: list[dict], approver: str) -> bool:
    """Whether this person has already answered, however they typed their name then."""
    return any(person(r["approver"]) == person(approver) for r in rows)


def record(store: Store, run_id: str, item_key: str, action: str, approver: str, approve: bool,
           reason: str | None = None) -> None:
    if not person(approver):
        raise ValueError("a decision needs the name of the person who made it")
    with store.tx() as c:
        c.execute("INSERT OR IGNORE INTO approvals (run_id, item_key, action, approver, decision, reason, decided_at)"
                  " VALUES (?,?,?,?,?,?,?)",
                  (run_id, item_key, action, approver, "APPROVE" if approve else "REJECT", reason, now_iso()))


def rejected_in_other_runs(store: Store, run_id: str, item_key: str | None = None) -> list[dict]:
    """Refusals, made in other runs of the same file, to pay a line of this run (one line, or all). They hold here too, or
    running the file again would get round them. To pay after all, the invoice is corrected and uploaded: a new file.
    A line this run has started paying is left out: its order may exist already, and only finishing it will tell."""
    return [dict(r) for r in store.q(
        "SELECT a.* FROM approvals a JOIN items i ON i.item_key = a.item_key AND i.run_id = :run WHERE a.run_id <> :run "
        "AND a.action='PAY' AND a.decision='REJECT' AND (:key IS NULL OR a.item_key = :key) AND NOT EXISTS (SELECT 1 FROM "
        "payments p WHERE p.run_id = :run AND p.item_key = a.item_key) ORDER BY a.decided_at, a.run_id",
        {"run": run_id, "key": item_key})]


def state(store: Store, cfg: dict[str, Any], run_id: str, item_key: str, action: str,
          amount_inr: float) -> tuple[str, list[dict]]:
    """('APPROVED' | 'REJECTED' | 'PENDING', approvals so far)."""
    rows = [dict(r) for r in store.q("SELECT * FROM approvals WHERE run_id=? AND item_key=? AND action=? "
                                     "ORDER BY decided_at", (run_id, item_key, action))]
    if action == "PAY":
        rows += rejected_in_other_runs(store, run_id, item_key)
    return verdict(cfg, action, amount_inr, rows), rows


def verdict(cfg: dict[str, Any], action: str, amount_inr: float, rows: list[dict]) -> str:
    """Use the same identity rules for the run list and a single decision."""
    if any(r["decision"] == "REJECT" for r in rows):
        return "REJECTED"
    need = required_approvers(cfg, action, amount_inr)
    return "APPROVED" if len(approved_by(rows)) >= need else "PENDING"


def by_line(store: Store, run_id: str) -> dict[tuple[str, str], list[dict]]:
    """Include previous refusals, just as state() does, without a query per invoice."""
    out: dict[tuple[str, str], list[dict]] = {}
    for r in store.q("SELECT * FROM approvals WHERE run_id=? ORDER BY decided_at", (run_id,)):
        out.setdefault((r["item_key"], r["action"]), []).append(dict(r))
    for refusal in rejected_in_other_runs(store, run_id):
        out.setdefault((refusal["item_key"], "PAY"), []).append(refusal)
    return out


def release_target(store: Store, run_id: str, item: Any) -> dict[str, Any] | None:
    """Where settling would post a release of this held duplicate, so a person is told before approving it: under the
    payee and account of the line it repeats when that line was verified, as runner.settle_run posts it, else nowhere
    (None). A release is never paid. Reads only; settle_run makes its own check when it posts."""
    dec = json.loads(item["decision_json"] or "{}")
    orig = store.one("SELECT decision_json FROM items WHERE run_id=? AND line_no=?", (run_id, dec.get("related_line")))
    od = json.loads(orig["decision_json"]) if orig and orig["decision_json"] else {}
    if od.get("status") != "VERIFIED":
        return None
    return {"payee": od.get("payee"),
            "account": " ".join(str(x) for x in (od.get("account_code"), od.get("account_name")) if x) or None}


def pending_actions(store: Store, cfg: dict[str, Any], run_id: str) -> list[dict]:
    """Every action waiting for a person: PAY for verified invoices, RELEASE_HOLD for duplicates. An invoice
    whose vendor a re-check has put on hold gets no PAY action until a person clears the hold. A release carries
    `posts_to` (release_target), which the console and the terminal's decision card show before anyone decides.
    An invoice another run paid or started paying (the same invoice) gets no action at all: it is never
    paid again (payments.paid_in_another_run), so there is nothing to decide. Neither does a payment someone refused in
    another run of the same file, nor a duplicate another run has released and posted."""
    out = []
    items = store.items(run_id)
    tds: dict[int, dict[str, Any]] | None = None
    for it in items:
        raw = json.loads(it["raw_json"])
        amount = float(raw.get("amount_inr", raw.get("amount", 0)))
        action = None
        if it["kind"] == "invoice" and paid_in_another_run(store, run_id, it["item_key"]):
            continue
        if it["kind"] == "invoice" and it["status"] == "VERIFIED":
            if holds_for_item(store, it) or store.one("SELECT 1 FROM payments WHERE run_id=? AND item_key=? AND "
                                                      "status='CREATED'", (run_id, it["item_key"])):
                continue  # paid already: there is nothing left to decide, however its approvals are counted now
            action = "PAY"
        elif it["status"] == "HELD_DUPLICATE" and not books.posted_in_another_run(store, run_id, it["item_key"]):
            action = "RELEASE_HOLD"
        if not action:
            continue
        st, rows = state(store, cfg, run_id, it["item_key"], action, amount)
        if st == "PENDING":
            p = {"item": it, "raw": raw, "action": action, "amount_inr": amount,
                 "need": required_approvers(cfg, action, amount), "have": rows}
            if action == "RELEASE_HOLD":
                p["posts_to"] = release_target(store, run_id, it)
            else:  # what to deduct and what the vendor should get: advice, which changes nothing
                tds = tds_advice.for_run(items, cfg) if tds is None else tds
                p["tds"] = tds.get(it["line_no"])
            out.append(p)
    return out


def decision_card(p: dict) -> str:
    it, raw = p["item"], p["raw"]
    dec = json.loads(it["decision_json"] or "{}")
    lines = [
        "=" * 72,
        f"{p['action']}  line {it['line_no']}  INR {p['amount_inr']:,.2f}  ({it['kind']}, {raw.get('date')})",
        f"Descriptor : {raw.get('description')}",
    ]
    if p["action"] == "RELEASE_HOLD":
        lines += _release_lines(p, raw, dec.get("related_line"))
    else:
        lines.append(f"Payee      : {dec.get('payee') or '-'}")
        lines.append(f"Account    : {(dec.get('account_code') or '') + ' ' + (dec.get('account_name') or '')}".rstrip())
        if raw.get("bank_account"):
            b = raw["bank_account"]
            lines.append(f"Pay to     : account {mask_account(b.get('account_number'))}, IFSC {b.get('ifsc')}")
        if p.get("tds"):
            lines.append(f"TDS        : {p['tds']['head'].removeprefix('TDS: ')} {p['tds']['why']}")
    lines.append(f"Why        : {dec.get('explanation', '')}")
    for c in dec.get("citations", [])[:2]:
        lines.append(f"Source     : {c.get('source_url')}  [{c.get('field') or 'passage'}]  "
                     f"retrieved {c.get('retrieved_at')}")
    lines.append(f"Approvals  : {len(approved_by(p['have']))} of {p['need']}")
    lines.append("=" * 72)
    return "\n".join(lines)


def _release_lines(p: dict, raw: dict, repeats: Any) -> list[str]:
    """A duplicate has no payee or account of its own (checking stops at the duplicate, or a line found to repeat an
    earlier invoice's GSTIN and number is held without the payee it was checked against). Releasing it posts it under
    those of the line it repeats, only when that line was verified, and never pays it, so the card says which before
    anyone approves. `posts_to` comes from pending_actions; a card without it fails rather than guess."""
    to, invoice = p["posts_to"], p["item"]["kind"] == "invoice"
    if to:
        out = [f"Payee      : {to['payee'] or '-'} (same as line {repeats})",
               f"Account    : {to['account'] or '-'} (same as line {repeats})"]
    else:
        out = ["Payee      : -", "Account    : -"]
    if raw.get("bank_account"):  # what the line gives, not where anything goes: a release pays nothing
        b = raw["bank_account"]
        # A repeat of an earlier invoice's GSTIN and number under another vendor record is checked in full before it
        # is held (runner.same_invoice_hold), so its bank details are the vendor master's; any other duplicate's are not.
        extra = json.loads(p["item"]["decision_json"] or "{}").get("extra") or {}
        checked = (f"checked: on file for vendor {extra.get('vendor_id')}" if extra.get("same_invoice_as")
                   else "not checked: a duplicate is never looked up")
        out.append(f"{'On invoice' if invoice else 'On line':<11}: account {mask_account(b.get('account_number'))},"
                   f" IFSC {b.get('ifsc')} ({checked})")
    if to:
        out.append(f"If released: posted under line {repeats}'s payee and account"
                   + (", not paid (settling never pays a duplicate)" if invoice else ""))
    else:
        out.append(f"If released: not posted{' or paid' if invoice else ''}. Line {repeats}, which this line repeats, "
                   "has not been verified, so there is no payee or account to post it under")
    return out
