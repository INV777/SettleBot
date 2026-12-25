"""The TDS line on a payment waiting for approval: what to deduct and what the vendor should get, before anyone says yes.

It uses the same rules as the TDS check (settlebot/checks/tds.py, rules/tds.yaml) with the vendor's tax details on file
(`vendor_tax_details` in config). It is advice only: it never changes what is approved or paid, and anything missing is said
instead of guessed. SettleBot itself still pays the full invoice, and the line says so."""
from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

from .checks.files import Problem, paise
from .checks.rules import load_rules
from .checks.tds import Deductor, Payee
from .checks.view import rupees
from .registry_ids import compact
from .same_invoice import financial_year
from .vendors import load_vendor_master, pan_on_file


def _details(cfg: dict[str, Any]) -> dict[str, dict[str, Any]]:
    path = cfg.get("vendor_tax_details")
    if not path or not Path(path).exists():
        return {}
    return {str(v["vendor_id"]): v for v in json.loads(Path(path).read_text(encoding="utf-8"))["vendors"]}


def _cannot(why: str) -> dict[str, Any]:
    return {"deduct_paise": None, "pay_paise": None, "head": "TDS not worked out.", "why": f"{why[:1].upper()}{why[1:]} Check it before you approve."}


def _payee(vendor_id: str, details: dict[str, Any], on_file: str | None, first_year: bool) -> Payee:
    """`first_year`: the totals on file are for the tax year the vendor's earliest bill in the run falls in. The next one
    starts at nothing."""
    own, kept = compact(details.get("pan")), on_file or ""
    if own and kept and own != kept:
        raise Problem(f"two different PANs are on file for vendor {vendor_id}.")
    return Payee(vendor_id, own or kept, declared_for=str(details.get("small_transporter_year") or ""),
                 billed=paise(details.get("billed_this_year_inr") or 0) if first_year else 0,
                 untaxed=paise(details.get("without_tds_inr") or 0) if first_year else 0)


def _vendor(it: Any) -> str:
    extra = json.loads(it["decision_json"] or "{}").get("extra") or {}
    return str(extra.get("vendor_id") or json.loads(it["raw_json"]).get("vendor_id") or "")


def for_run(items: list[Any], cfg: dict[str, Any]) -> dict[int, dict[str, Any]]:
    """{line: advice} for a run's verified invoices, taken in line order: an earlier bill in the run counts towards the
    vendor's yearly limit. `head` and `why` say it in words. Never raises: a payment decision must not depend on this."""
    out: dict[int, dict[str, Any]] = {}
    try:
        details, master, rules = _details(cfg), load_vendor_master(cfg), Deductor(load_rules("tds"))
    except (Problem, ValueError, KeyError, TypeError, OSError) as e:
        return {int(it["line_no"]): _cannot(f"{e}.") for it in items if it["kind"] == "invoice" and it["status"] == "VERIFIED"}
    payees: dict[tuple[str, int | None], Payee] = {}   # the yearly limit starts again on 1 April
    first: dict[str, int] = {}
    for it in items:
        if it["kind"] == "invoice" and it["status"] == "VERIFIED":
            try:
                raw, vid = json.loads(it["raw_json"]), _vendor(it)
                if (year := financial_year(raw.get("date"))) is not None:
                    first[vid] = min(year, first.get(vid, year))
            except (ValueError, TypeError, AttributeError):
                continue   # said below, on its own line
    for it in items:
        if it["kind"] != "invoice" or it["status"] != "VERIFIED":
            continue
        line = int(it["line_no"])
        try:
            raw, vid = json.loads(it["raw_json"]), _vendor(it)
            if vid not in details:
                out[line] = _cannot(f"no tax details are on file for vendor {vid or '(none)'}.")
                continue
            key = (vid, financial_year(raw.get("date")))
            if key not in payees:
                payees[key] = _payee(vid, details[vid], pan_on_file(master[vid]) if vid in master else None,
                                     key[1] == first.get(vid))
            whole = paise(raw.get("amount_inr", raw.get("amount")))
            base = paise(raw["taxable_inr"]) if raw.get("taxable_inr") else whole
            if not 0 < base <= whole:
                raise Problem("the value before GST is more than the invoice.")
            a = rules.decide(payees[key], base, date.fromisoformat(str(raw.get("date"))), str(details[vid].get("work") or "Work not recorded"))
        except (Problem, ValueError, KeyError, TypeError, ArithmeticError) as e:
            out[line] = _cannot(str(e) if isinstance(e, Problem) else "the invoice's date or amount can't be read.")
            continue
        out[line] = _advice(a, whole, raw)
        if not a.due and a.covered and not a.exempt:   # a bill missed here is a limit missed
            on_file = details[vid].get("billed_this_year_inr") if key[1] == first.get(vid) else 0
            out[line]["why"] += (f" That counts this run and the {rupees(paise(on_file or 0))} on file from before it, "
                                 "not bills in other runs.")
    return out


def _advice(a: Any, whole: int, raw: dict[str, Any]) -> dict[str, Any]:
    why = " ".join(a.why)
    if not a.covered:
        return _cannot(f"{why} {a.todo}".rstrip(".") + ".")
    if not a.due:
        return {"deduct_paise": 0, "pay_paise": whole, "head": "TDS: nothing to deduct.", "why": why}
    if not raw.get("taxable_inr"):
        why += " The invoice doesn't give its value before GST, so this is on the whole amount."
    return {"deduct_paise": a.due, "pay_paise": whole - a.due,
            "head": f"TDS: deduct {rupees(a.due)} ({a.rate.normalize():f}%), so the vendor gets {rupees(whole - a.due)}.",
            "why": f"{why} {a.todo}".rstrip() + f" SettleBot doesn't take TDS off yet: approving pays the full {rupees(whole)}."}
