"""Exactly-once settlement in test mode.

1. Before calling the provider, the payment is written as IN_FLIGHT with a deterministic
   receipt (prefix + 32 hex chars of the item key; Razorpay allows at most 40).
2. On any (re)start, an IN_FLIGHT payment is first looked up at the provider by receipt;
   if it exists it is adopted, and only if it does not is a new order created.
3. The receipt depends only on the file and the line, so a line has one payment across runs: another run of the same
   file finds the first run's payment and never pays or adopts it (paid_in_another_run). The same goes for the same
   invoice in another file, matched on its number and its vendor.
"""
from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Callable
from functools import lru_cache
from pathlib import Path
from typing import Any

import requests

from .config import env
from .ledger import Ledger
from .models import LineItem
from .normalize import financial_year, invoice_number_forms
from .registry_ids import compact, gstin_problem
from .store import Store, now_iso


class PaymentError(Exception):
    pass


class Provider:
    name = "base"

    def find_by_receipt(self, receipt: str) -> dict | None:
        raise NotImplementedError

    def create(self, receipt: str, amount_paise: int, notes: dict[str, str]) -> dict:
        raise NotImplementedError


class RazorpayOrders(Provider):
    """Razorpay Orders API, test mode only."""
    name = "razorpay"
    base = "https://api.razorpay.com/v1"

    def __init__(self, cfg: dict[str, Any]):
        self.key_id, self.secret = env("RAZORPAY_KEY_ID"), env("RAZORPAY_KEY_SECRET")
        if not (self.key_id and self.secret):
            raise PaymentError("RAZORPAY_KEY_ID / RAZORPAY_KEY_SECRET are not set")
        if not self.key_id.startswith("rzp_test_"):
            raise PaymentError("refusing to run with a live Razorpay key: use a rzp_test_ key")
        self.currency = cfg.get("payments", {}).get("currency", "INR")
        self.timeout = float(cfg.get("sources", {}).get("timeout_seconds", 20))

    def _req(self, method: str, path: str, **kw) -> Any:
        r = requests.request(method, self.base + path, auth=(self.key_id, self.secret), timeout=self.timeout, **kw)  # ty: ignore[invalid-argument-type]
        if r.status_code >= 400:
            raise PaymentError(f"razorpay {method} {path}: HTTP {r.status_code} {r.text[:200]}")
        return r.json()

    def find_by_receipt(self, receipt: str) -> dict | None:
        data = self._req("GET", "/orders", params={"receipt": receipt, "count": 5})
        for o in data.get("items", []):
            if o.get("receipt") == receipt:
                return o
        return None

    def create(self, receipt: str, amount_paise: int, notes: dict[str, str]) -> dict:
        return self._req("POST", "/orders", json={"amount": amount_paise, "currency": self.currency,
                                                  "receipt": receipt, "notes": notes})


class FakeProvider(Provider):
    """A separate SQLite file playing the provider's side, for kill tests. Not a payment."""
    name = "fake"

    def __init__(self, path: str | Path, slow: float = 0.0):
        self.conn = sqlite3.connect(str(path), isolation_level=None, timeout=30)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("CREATE TABLE IF NOT EXISTS orders (id TEXT PRIMARY KEY, receipt TEXT UNIQUE, "
                          "amount INTEGER, notes TEXT, created_at TEXT)")
        self.slow = slow

    def find_by_receipt(self, receipt: str) -> dict | None:
        row = self.conn.execute("SELECT id, receipt, amount FROM orders WHERE receipt=?", (receipt,)).fetchone()
        return {"id": row[0], "receipt": row[1], "amount": row[2]} if row else None

    def create(self, receipt: str, amount_paise: int, notes: dict[str, str]) -> dict:
        if self.slow:
            time.sleep(self.slow)  # widen the window between "sent" and "recorded" for kill tests
        oid = "order_fake_" + receipt[-12:]
        self.conn.execute("INSERT INTO orders (id, receipt, amount, notes, created_at) VALUES (?,?,?,?,?)",
                          (oid, receipt, amount_paise, json.dumps(notes), now_iso()))
        if self.slow:
            time.sleep(self.slow)
        return {"id": oid, "receipt": receipt, "amount": amount_paise}


def build_provider(cfg: dict[str, Any], options: dict[str, Any]) -> Provider:
    name = options.get("pay_provider") or cfg.get("payments", {}).get("provider", "razorpay_orders")
    if name == "fake":
        return FakeProvider(options.get("fake_remote_db", "fake_provider.db"), float(options.get("slow", 0)))
    if name == "razorpay_orders":
        return RazorpayOrders(cfg)
    raise PaymentError(f"unknown payment provider '{name}'")


def receipt_for(cfg: dict[str, Any], item_key: str) -> str:
    prefix = cfg.get("payments", {}).get("receipt_prefix", "sb_")
    receipt = prefix + item_key[:32]
    assert len(receipt) <= 40, "Razorpay receipts are at most 40 characters"
    return receipt


@lru_cache(maxsize=65536)
def _invoice_identity(raw_json: str) -> tuple[frozenset[tuple[str, str, str]], int | None]:
    """What makes an invoice the same one in two files: its number with its vendor ID, and with the GSTIN it shows; and
    the financial year it is dated in, as a vendor may start its numbers again each year."""
    raw = json.loads(raw_json)
    numbers = invoice_number_forms(LineItem(line_no=0, kind="invoice", date="", description="", amount_inr=0.0, raw=raw,
                                            invoice_no=raw.get("invoice_no")))
    vendor, gstin = str(raw.get("vendor_id") or "").strip(), compact(raw.get("gstin"))
    keys = set()
    if vendor:
        keys |= {("vendor", vendor, n) for n in numbers}
    if gstin and not gstin_problem(gstin):
        keys |= {("gstin", gstin, n) for n in numbers}
    return frozenset(keys), financial_year(raw.get("date"))


def _same_invoice(a: str, b: str) -> bool:
    """Whether two invoice lines (as stored) are one invoice. A date that can't be read counts as the same year, so a
    doubt stops a payment rather than sending it twice."""
    (keys_a, year_a), (keys_b, year_b) = _invoice_identity(a), _invoice_identity(b)
    return bool(keys_a & keys_b) and (year_a is None or year_b is None or year_a == year_b)


def _other_run_payment(q: Callable[..., Any], run_id: str, item_key: str) -> dict | None:
    """The first payment another run made or started for this line or for the same invoice in another file, the line's
    own first, then the oldest. q runs a query: the store's, or a write transaction's own."""
    row = q("SELECT * FROM payments WHERE item_key=? AND run_id<>? ORDER BY created_at, run_id LIMIT 1",
            (item_key, run_id)).fetchone()
    if row:
        return dict(row)
    mine = q("SELECT raw_json FROM items WHERE run_id=? AND item_key=? AND kind='invoice' AND status='VERIFIED'",
             (run_id, item_key)).fetchone()
    if not mine or not _invoice_identity(mine["raw_json"])[0]:
        return None
    for r in q(_PAID_INVOICES, (run_id,)):
        if _same_invoice(mine["raw_json"], r["invoice_json"]):
            return {k: r[k] for k in r.keys() if k != "invoice_json"}  # noqa: SIM118 (a sqlite3.Row)
    return None


_PAID_INVOICES = ("SELECT p.*, i.raw_json AS invoice_json FROM payments p JOIN items i ON i.run_id = p.run_id "
                  "AND i.item_key = p.item_key WHERE p.run_id <> ? AND i.kind = 'invoice' ORDER BY p.created_at, p.run_id")


def paid_in_another_run(store: Store, run_id: str, item_key: str) -> dict | None:
    """The payment another run made or started for this line, or for the same invoice in another file, when this run has
    none of its own; else None.

    An item key is the line's position in a file of the same bytes (LineItem.item_key), so another run with the same
    key was given the same file: it is the same invoice. Its receipt is the same too, and receipts are unique, so this
    run could never record a payment of its own for it. settle() never pays or adopts such a line: it is paid once,
    by the run that started paying it, whichever provider that run used. Matched on the item key, not only on the
    receipt, so a changed receipt prefix can't turn it into a new order. pending_actions asks no one to approve paying
    it, and line_outcomes, settle_run, build_report and billing all say where it was paid or is being paid.

    The same invoice in another file (a corrected export, overlapping months) has another item key and receipt, so it is
    matched on its number with its vendor ID or GSTIN, in one financial year (_same_invoice). Only a verified line could be
    paid, so only a verified line is matched that way: one held for a reason of its own keeps saying so."""
    if store.one("SELECT 1 FROM payments WHERE run_id=? AND item_key=?", (run_id, item_key)):
        return None
    return _other_run_payment(store.conn.execute, run_id, item_key)


def paid_in_other_runs(store: Store, run_id: str) -> dict[str, dict]:
    """paid_in_another_run for every line of a run at once, by item key: for the report and the console's polls."""
    own = {r["item_key"] for r in store.q("SELECT item_key FROM payments WHERE run_id=?", (run_id,))}
    out: dict[str, dict] = {}
    for r in store.q("SELECT p.* FROM payments p JOIN items i ON i.item_key = p.item_key AND i.run_id = ? "
                     "WHERE p.run_id <> ? ORDER BY p.created_at, p.run_id", (run_id, run_id)):
        if r["item_key"] not in own:
            out.setdefault(r["item_key"], dict(r))
    paid: dict[tuple[str, str, str], list[Any]] = {}
    for r in store.q(_PAID_INVOICES, (run_id,)):
        for k in _invoice_identity(r["invoice_json"])[0]:
            paid.setdefault(k, []).append(r)
    for it in store.q("SELECT item_key, raw_json FROM items WHERE run_id=? AND kind='invoice' AND status='VERIFIED'",
                      (run_id,)) if paid else []:
        if it["item_key"] in own or it["item_key"] in out:
            continue
        same = [r for k in _invoice_identity(it["raw_json"])[0] for r in paid.get(k, [])
                if _same_invoice(it["raw_json"], r["invoice_json"])]
        if same:
            first = min(same, key=lambda r: (r["created_at"], r["run_id"]))
            out[it["item_key"]] = {k: first[k] for k in first.keys() if k != "invoice_json"}  # noqa: SIM118 (sqlite3.Row)
    return out


def _own_row(store: Store, run_id: str, item_key: str) -> dict:
    row = store.one("SELECT * FROM payments WHERE run_id=? AND item_key=?", (run_id, item_key))
    if row is None:  # settle() wrote this row before calling here, and payment rows are never deleted mid-run
        raise PaymentError(f"payment row for line {item_key} of run {run_id} is missing")
    return dict(row)


def settle(store: Store, ledger: Ledger, provider: Provider, cfg: dict[str, Any], run_id: str,
           item_key: str, amount_paise: int, notes: dict[str, str], may_create: bool = True) -> dict | None:
    """Pay once. With may_create=False (the vendor is on hold) nothing new is sent: a payment that was already
    in flight is still looked up and adopted if the provider has it, and otherwise waits. Returns the payment
    row, or None when no payment was ever started.

    A line that another run paid or started paying (paid_in_another_run: the same invoice) is never paid
    or adopted here, and nothing is sent to the provider: the other run's row is returned untouched, so check
    row["run_id"]. A second run of the same file used to crash here, after the provider lookup found the first run's
    order and there was no row of this run's to record it in.

    A payment this run started is looked up by the receipt it was started with, not one made from today's config, so
    a changed receipt prefix finds the order it may already have placed instead of placing another."""
    row = store.one("SELECT * FROM payments WHERE run_id=? AND item_key=?", (run_id, item_key))
    if row and row["status"] == "CREATED":
        return dict(row)
    if row is None:
        other = paid_in_another_run(store, run_id, item_key)
        if other or not may_create:
            return other
        with store.tx() as c:
            # Checked again inside the write transaction that records this payment as started: another run's worker
            # may have started paying the same line since the check above, under any receipt prefix. The write lock
            # (BEGIN IMMEDIATE) leaves no gap between this check and the insert, so only one run ever sends it.
            taken = _other_run_payment(c.execute, run_id, item_key)
            if taken is None:
                c.execute("INSERT OR IGNORE INTO payments (run_id, item_key, receipt, status, provider, amount_paise,"
                          " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
                          (run_id, item_key, receipt_for(cfg, item_key), "IN_FLIGHT", provider.name, amount_paise,
                           now_iso(), now_iso()))
        if taken is not None:
            return taken
        row = _own_row(store, run_id, item_key)
    receipt = row["receipt"]

    t0 = time.monotonic()
    existing = provider.find_by_receipt(receipt)          # reconcile before (re)trying
    ledger.record(provider=provider.name, op="find_by_receipt", ok=True, item_key=item_key, step="pay",
                  latency_ms=int((time.monotonic() - t0) * 1000), detail=receipt)
    if existing is None:
        if not may_create:          # still IN_FLIGHT: nothing is sent while the vendor is on hold
            return _own_row(store, run_id, item_key)
        t0 = time.monotonic()
        existing = provider.create(receipt, amount_paise, notes)
        ledger.record(provider=provider.name, op="create_order", ok=True, item_key=item_key, step="pay",
                      latency_ms=int((time.monotonic() - t0) * 1000), detail=receipt)
    else:
        ledger.record(provider=provider.name, op="adopt_existing_order", ok=True, item_key=item_key, step="pay",
                      detail=f"{receipt} -> {existing.get('id')}")
    with store.tx() as c:
        c.execute("UPDATE payments SET status='CREATED', provider_id=?, updated_at=? WHERE run_id=? AND item_key=?",
                  (existing.get("id"), now_iso(), run_id, item_key))
    return _own_row(store, run_id, item_key)
