"""A run's posted entries as a file TallyPrime can import (Alt+O, Import, Transactions).

Only what this run posted to the books goes in, once each: a bill as a Journal (the expense against the vendor), a bank line as
a Payment (the expense against the bank). A bill someone refused, or whose vendor is on hold, stays out. Every voucher is
optional, so nothing touches the Tally company's balances until a person opens it and makes it regular. Payments are left out:
today every payment SettleBot makes is simulated or in test mode.

The layout follows Tally's own samples: https://help.tallysolutions.com/sample-xml and
https://help.tallysolutions.com/developer-reference/case-studies/case-study-1 (a debit is a negative amount with
ISDEEMEDPOSITIVE Yes). Each voucher keeps one REMOTEID for good, so Tally can tell a voucher it has seen before.
"""
from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from datetime import date
from typing import Any

from .approvals import state
from .books import posted_in_other_runs, recorded_data
from .rechecks import holds_for_item
from .same_invoice import invoice_key, same_invoice
from .store import Store

SAMPLE = "SAMPLE DATA, NOT A REAL ENTRY. "
_ILLEGAL = re.compile("[^\t\n\r -\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")   # characters XML can't hold
_WHY_NOT = {"HELD_DUPLICATE": "Held as a possible duplicate", "HELD_FRAUD": "Held: do not pay", "CANNOT_VERIFY": "Cannot verify",
            "VERIFIED": "Not posted yet", "PENDING": "Not checked yet"}


def _clean(value: Any, limit: int = 0) -> str:
    text = re.sub(r"\s+", " ", _ILLEGAL.sub("", str("" if value is None else value))).strip()
    return text[:limit].rstrip() if limit else text


def _day(value: Any) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _stopped(store: Store, cfg: dict[str, Any], run_id: str, item: Any) -> str | None:
    """Why a bill that was posted must not reach Tally's list of bills to pay: a person said no to it, or a re-check has put
    its vendor on hold since."""
    if item["kind"] != "invoice":
        return None
    if state(store, cfg, run_id, item["item_key"], "PAY", 0)[0] == "REJECTED":
        return "Someone refused to pay it"
    return "Its vendor is on hold since a re-check" if holds_for_item(store, item) else None


def _sent_already(store: Store, cfg: dict[str, Any], run_id: str, item: Any, entry: Any, posted: dict[str, list[Any]],
                  sample: bool) -> str | None:
    """The run whose file carries this invoice, when an earlier run posted it from another file. A sample run's entry
    doesn't count for a live run, nor the other way round, and neither does one that is left out of its own file."""
    if item["kind"] != "invoice" or store.separate_runs:
        return None
    for r in posted.get(invoice_key(item["raw_json"]), []):
        if (r["posted_at"], r["run_id"]) < (entry["posted_at"], run_id) and _day(r["date"]) and same_invoice(r["raw_json"], item["raw_json"]) \
                and not _stopped(store, cfg, r["run_id"], r) and recorded_data(store, r["run_id"]) == sample:
            return r["run_id"]
    return None


def build(store: Store, cfg: dict[str, Any], run_id: str) -> dict[str, Any]:
    """What would go to Tally and what would not, for the page and the file: {vouchers, ledgers, left_out, sample}."""
    settings = cfg.get("tally") or {}
    names = {str(k): _clean(v) for k, v in (settings.get("ledgers") or {}).items()}
    bank = _clean(settings.get("bank_ledger"))
    if not bank:
        raise ValueError("config.yaml has no tally.bank_ledger: name the bank ledger as it is in Tally.")
    sample = recorded_data(store, run_id)
    entries = {r["item_key"]: r for r in store.q("SELECT * FROM journal WHERE run_id=? ORDER BY line_no", (run_id,))}
    elsewhere = posted_in_other_runs(store, run_id)
    posted: dict[str, list[Any]] = {}       # the invoices other files put in the books, by number, oldest first
    for r in store.q("SELECT i.*, j.posted_at, j.date FROM journal j JOIN items i ON i.run_id=j.run_id AND i.item_key=j.item_key "
                     "WHERE i.kind='invoice' AND i.run_id<>? ORDER BY j.posted_at, j.run_id", (run_id,)):
        posted.setdefault(invoice_key(r["raw_json"]), []).append(r)
    vouchers, left = [], []
    for it in store.items(run_id):
        raw, e = json.loads(it["raw_json"]), entries.get(it["item_key"])
        what = _clean(raw.get("description")) or f"Line {it['line_no']}"
        if e is None:
            why = "Another run posted it, so it is in that run's file" if it["item_key"] in elsewhere else _WHY_NOT.get(it["status"], it["status"])
            left.append({"line": it["line_no"], "what": what, "why": why})
            continue
        day, payee = _day(e["date"]), _clean(e["payee"])
        if day is None or e["amount_paise"] <= 0 or not payee:
            left.append({"line": it["line_no"], "what": what, "why": "Its date, payee or amount can't be read"})
            continue
        why = _stopped(store, cfg, run_id, it)
        if not why and (other := _sent_already(store, cfg, run_id, it, e, posted, sample)):
            why = f"The same invoice is in run {other}'s file"
        if why:
            left.append({"line": it["line_no"], "what": what, "why": why})
            continue
        bill = it["kind"] == "invoice"
        number = _clean(raw.get("invoice_no")) if bill else ""
        vouchers.append({
            "line": it["line_no"], "id": f"settlebot-{e['entry_id']}", "type": "Journal" if bill else "Payment", "date": day,
            "debit": names.get(e["account_code"]) or _clean(e["account_name"]) or e["account_code"],
            "credit": (names.get(payee) or payee) if bill else bank, "party": bill, "reference": number, "paise": e["amount_paise"],
            "narration": (SAMPLE if sample else "") + (f"Bill {number} from {payee}" if number else f"{payee}: {what}")
            + f". SettleBot run {_clean(run_id)}, line {it['line_no']}. GST and TDS are not split out."})
    ledgers = sorted({(v["debit"], "Expense") for v in vouchers} | {(v["credit"], "Vendor" if v["party"] else "Bank") for v in vouchers},
                     key=lambda x: (x[1], x[0]))
    return {"vouchers": vouchers, "left_out": left, "sample": sample, "ledgers": [{"name": n, "kind": k} for n, k in ledgers]}


def to_json(data: dict[str, Any]) -> dict[str, Any]:
    return {**data, "vouchers": [{**v, "date": v["date"].isoformat(), "amount_inr": v["paise"] / 100} for v in data["vouchers"]]}


def to_xml(data: dict[str, Any]) -> bytes:
    """The import file. Built as a tree, so a name with & or < in it can't break it."""
    envelope = ET.Element("ENVELOPE")
    ET.SubElement(ET.SubElement(envelope, "HEADER"), "TALLYREQUEST").text = "Import Data"
    request = ET.SubElement(ET.SubElement(envelope, "BODY"), "IMPORTDATA")
    ET.SubElement(ET.SubElement(request, "REQUESTDESC"), "REPORTNAME").text = "Vouchers"
    messages = ET.SubElement(request, "REQUESTDATA")

    def put(parent: ET.Element, tag: str, text: str) -> None:
        ET.SubElement(parent, tag).text = text

    for v in data["vouchers"]:
        x = ET.SubElement(ET.SubElement(messages, "TALLYMESSAGE"), "VOUCHER", {
            "REMOTEID": v["id"], "VCHTYPE": v["type"], "ACTION": "Create", "OBJVIEW": "Accounting Voucher View"})
        put(x, "DATE", f"{v['date']:%Y%m%d}")
        put(x, "VOUCHERTYPENAME", v["type"])
        if v["reference"]:
            put(x, "REFERENCE", v["reference"])
        put(x, "NARRATION", v["narration"])
        put(x, "PARTYLEDGERNAME", v["credit"] if v["party"] else v["debit"])
        put(x, "PERSISTEDVIEW", "Accounting Voucher View")
        put(x, "ISINVOICE", "No")
        put(x, "ISOPTIONAL", "Yes")
        rupees = f"{v['paise'] // 100}.{v['paise'] % 100:02d}"
        for ledger, debit in ((v["debit"], True), (v["credit"], False)):
            e = ET.SubElement(x, "ALLLEDGERENTRIES.LIST")
            put(e, "LEDGERNAME", ledger)
            put(e, "ISDEEMEDPOSITIVE", "Yes" if debit else "No")
            put(e, "ISPARTYLEDGER", "Yes" if v["party"] and not debit else "No")
            put(e, "AMOUNT", f"-{rupees}" if debit else rupees)
            if v["party"] and not debit and v["reference"]:   # so the bill shows in Tally's list of bills to pay
                bill = ET.SubElement(e, "BILLALLOCATIONS.LIST")
                put(bill, "NAME", v["reference"])
                put(bill, "BILLTYPE", "New Ref")
                put(bill, "AMOUNT", rupees)
    ET.indent(envelope, " ")
    # Plain ASCII with character references, so names in any script survive whatever encoding Tally expects.
    return b'<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(envelope, encoding="us-ascii", xml_declaration=False)


def file_name(run_id: str, sample: bool) -> str:
    return f"settlebot-{'SAMPLE-' if sample else ''}{re.sub(r'[^A-Za-z0-9_-]', '-', run_id)}-tally.xml"
