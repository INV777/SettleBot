"""Continuous re-checks: re-verify every vendor in the vendor master on a schedule, so a vendor that has been
struck off, is being wound up or has lost its GSTIN is held before the next payment run, not after it.

`python main.py recheck`, run from cron or Task Scheduler, asks a status provider about each vendor. Each
answer is stored as evidence (through `Source.fetch`, so it is cached, retried and priced in the cost ledger
like any other call) and compared with the last answer for that vendor. When the answer changes to anything
other than an active company under the vendor master's legal name, the vendor gets a hold:

- every run holds that vendor's invoices at step 5 (bank_check), and
- `settle_run` sends no payment for them, not even for invoices verified and approved before the hold.

A hold stays until a person clears it (`python main.py holds --clear V001 --reason "..."`), even when a later
re-check finds the vendor active again: the person decides, not the provider. Only a problem the last answer
didn't show raises a hold, so a hold that was cleared is not raised again by the same news.

Providers sit behind one interface (`VendorStatusSource`), designed for a Crustdata Watch on the vendor list:
each record a watch run delivers becomes the same `VendorStatus` a poll gives, and goes through the same
`record_answer`. Only a fake provider exists; wiring a live one is a later step. With `rechecks.provider` set
to "off" (the default), no re-checks run, and holds raised earlier still apply until a person clears them.
"""
from __future__ import annotations

import json
import re
import secrets
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .entities import canonical
from .ledger import Guard, Ledger, LimitReached
from .models import Citation, Decision, Status
from .sources.base import Fetched, PermanentError, Source, SourceContext
from .store import Store, now_iso
from .vendors import load_vendor_master

DEFAULT_FAKE_FIXTURE = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "fake_vendor_status.json"

# Statuses a provider may report, as words that follow "found it". Any status other than "active" holds the
# vendor's invoices, including statuses not listed here.
STATUS_WORDS = {
    "active": "active",
    "struck_off": "struck off the register of companies",
    "striking_off": "being struck off the register of companies",
    "under_liquidation": "being wound up (under liquidation)",
    "dissolved": "dissolved",
    "amalgamated": "amalgamated into another company",
    "dormant": "dormant",
    "gstin_cancelled": "with its GSTIN cancelled",
    "gstin_suspended": "with its GSTIN suspended",
}
# The company on file no longer exists as it was, or its payments now go to a liquidator: never paid
# (HELD_FRAUD). Any other change goes to a person first (CANNOT_VERIFY).
DO_NOT_PAY = {"struck_off", "striking_off", "under_liquidation", "dissolved", "amalgamated"}
UNKNOWN, ERROR = "unknown", "error"   # the provider has no record of the vendor; the provider failed


class RecheckError(Exception):
    pass


def normalize_status(raw: Any) -> str:
    """'Strike Off' style text to a status code ('strike_off'); empty means unknown."""
    return re.sub(r"[\s\-]+", "_", str(raw or "").strip().lower()) or UNKNOWN


def status_words(status: str) -> str:
    return STATUS_WORDS.get(status, f"reported as '{status}'")


@dataclass
class VendorStatus:
    """What a provider says about one vendor now."""
    status: str                   # "active", another status (see STATUS_WORDS), or "unknown" (no record)
    name: str | None              # the company's name as the provider has it
    record_date: str | None       # date of the provider's record, when it gives one
    citation: Citation | None     # where the status sits in the stored response
    evidence_id: str | None = None


class VendorStatusSource(Source):
    """A provider that says whether a vendor is still an active company, and under what name. Calls go through
    Source.fetch, so each is cached per pass, retried, stored as evidence and priced in the ledger."""

    def status(self, vendor: dict[str, Any], *, item_key: str, step: str, attempt: int) -> VendorStatus:
        raise NotImplementedError


class FakeVendorStatus(VendorStatusSource):
    """Fixture-backed provider for tests and demos only. Never used for a real decision."""
    name = "fake_vendor_status"
    provider = "fake"

    def __init__(self, ctx: SourceContext, fixture: str | Path | None = None):
        super().__init__(ctx)
        data = json.loads(Path(fixture or DEFAULT_FAKE_FIXTURE).read_text(encoding="utf-8"))
        self.vendors: dict[str, Any] = data.get("vendors", {})

    def status(self, vendor: dict[str, Any], *, item_key: str, step: str, attempt: int) -> VendorStatus:
        vid = str(vendor["vendor_id"])
        rec = self.vendors.get(vid)

        def call() -> Fetched:
            body = {"vendor_id": vid, **rec} if rec else {"vendor_id": vid, "results": []}
            return Fetched(body=json.dumps(body, ensure_ascii=False, sort_keys=True),
                           url=f"fake://vendor-status/{vid}", record_date=(rec or {}).get("record_date"),
                           units=1, unit_type="calls")

        ev = self.fetch(f"vendor={vid}", call, item_key=item_key, step=step, attempt=attempt, op="vendor_status")
        body = json.loads(ev["body"])
        if "status" not in body:
            return VendorStatus(UNKNOWN, None, None, None, ev["evidence_id"])
        cite = Citation(source=self.name, source_url=ev["url"], field_or_passage=str(body["status"]),
                        record_date=ev["record_date"], retrieved_at=ev["retrieved_at"],
                        evidence_id=ev["evidence_id"], field="status")
        return VendorStatus(normalize_status(body["status"]), body.get("name"), ev["record_date"], cite,
                            ev["evidence_id"])


def build_status_source(cfg: dict[str, Any], ctx: SourceContext,
                        provider: str | None = None) -> VendorStatusSource | None:
    """The configured provider (or `provider`), or None when re-checks are off."""
    conf = cfg.get("rechecks") or {}
    provider = provider or conf.get("provider")
    if provider in (None, False, "off", ""):
        return None
    if provider == "fake":
        return FakeVendorStatus(ctx, conf.get("fake_fixture"))
    raise ValueError(f"rechecks.provider '{provider}' is not available. Only 'off' and 'fake' (tests) exist; "
                     "a live provider (Crustdata Watch) is not wired yet.")


# ---- comparing an answer with the last one ------------------------------------------------------------
def what_changed(vendor: dict[str, Any], now: VendorStatus, before: dict | None) -> tuple[dict[str, str], bool]:
    """What is wrong with the vendor in this answer, as {problem: phrase that follows "found it"}, and whether
    it means do-not-pay. Empty when the vendor is active under its legal name on file, or was never on record."""
    found: dict[str, str] = {}
    if now.status == UNKNOWN:
        if before and before["status"] != UNKNOWN:
            found["gone"] = (f"no longer on record at the provider (it was {status_words(before['status'])} on "
                             f"{before['checked_at'][:10]})")
        return found, False
    if now.status != "active":
        found[f"status:{now.status}"] = status_words(now.status)
    if now.name and canonical(now.name) != canonical(vendor["legal_name"]):
        found[f"name:{canonical(now.name)}"] = f"under the name '{now.name}'"
    return found, now.status in DO_NOT_PAY


def record_answer(store: Store, check_id: str, vendor: dict[str, Any], now: VendorStatus) -> dict[str, Any]:
    """Store one answer about one vendor, and raise a hold when it shows a problem the last answer didn't. One
    transaction, so a kill leaves the answer recorded with its hold, or not recorded at all. A Crustdata Watch
    adapter would call this for each record of a watch run."""
    vid = str(vendor["vendor_id"])
    with store.tx() as c:
        before = c.execute("SELECT * FROM vendor_checks WHERE vendor_id=? ORDER BY rowid DESC LIMIT 1",
                           (vid,)).fetchone()
        before = dict(before) if before else None
        found, do_not_pay = what_changed(vendor, now, before)
        # Only a new problem raises a hold. The same problem again, a field missing from one answer, or a change
        # for the better raises none, so a hold a person cleared is not raised again by the same news.
        new = set(found) - set(json.loads(before["problems"]) if before else [])
        at = now_iso()
        cur = c.execute("INSERT OR IGNORE INTO vendor_checks (check_id, vendor_id, status, name, record_date, "
                        "evidence_id, problems, checked_at) VALUES (?,?,?,?,?,?,?,?)",
                        (check_id, vid, now.status, now.name, now.record_date, now.evidence_id,
                         json.dumps(sorted(found)), at))
        result = {"vendor_id": vid, "legal_name": vendor["legal_name"], "status": now.status, "hold": None}
        if cur.rowcount == 0:      # already answered in this pass (a resumed pass): nothing new
            result["result"] = "already re-checked in this pass"
            return result
        parts = list(found.values())
        if not parts:
            result["result"] = ("not on record at the provider, so not watched" if now.status == UNKNOWN
                                else status_words(now.status))
            return result
        if not new:
            result["result"] = f"{'; '.join(parts)}: unchanged since the last re-check, so no new hold"
            return result
        reason = (f"The re-check on {at[:10]} found vendor {vid} '{vendor['legal_name']}' " + " and ".join(parts)
                  + (f" (record dated {now.record_date})." if now.record_date else "."))
        c.execute("INSERT INTO vendor_holds (vendor_id, check_id, status, reason, do_not_pay, citation_json, "
                  "raised_at) VALUES (?,?,?,?,?,?,?)",
                  (vid, check_id, now.status, reason, int(do_not_pay),
                   json.dumps(asdict(now.citation), ensure_ascii=False) if now.citation else None, at))
        result.update(result=f"{'; '.join(parts)}: HOLD ({'do not pay' if do_not_pay else 'a person checks'})",
                      hold="do_not_pay" if do_not_pay else "check")
        return result


def run_recheck(store: Store, cfg: dict[str, Any], *, check_id: str | None = None, provider: str | None = None,
                options: dict[str, Any] | None = None) -> dict[str, Any]:
    """One re-check pass over the vendor master. Rerunning the same check_id resumes it: vendors already
    answered are skipped, and stored responses are reused."""
    check_id = check_id or f"recheck-{now_iso().replace('-', '').replace(':', '')}-{secrets.token_hex(3)}"
    ledger = Ledger(store, check_id, cfg)
    src = build_status_source(cfg, SourceContext(store, ledger, cfg, check_id, options or {}), provider)
    if src is None:
        raise RecheckError("Re-checks are off: set rechecks.provider in config.yaml.")
    guard = Guard(ledger, float(cfg["limits"]["max_cost_inr"]), float(cfg["limits"]["max_time_seconds"]), 0.0,
                  time.monotonic())
    vendors, stopped = [], None
    for vid, vendor in sorted(load_vendor_master(cfg).items()):
        base = {"vendor_id": vid, "legal_name": vendor["legal_name"], "status": None, "hold": None}
        done = store.one("SELECT status FROM vendor_checks WHERE check_id=? AND vendor_id=?", (check_id, vid))
        if done:
            vendors.append({**base, "status": done["status"], "result": "already re-checked in this pass"})
            continue
        if stopped is None:
            try:
                guard.check(time.monotonic())
            except LimitReached as e:
                stopped = str(e)
        if stopped is not None:
            vendors.append({**base, "result": f"not re-checked: {stopped}", "not_checked": True})
            continue
        try:
            now = src.status(vendor, item_key=vid, step="recheck", attempt=1)
        except PermanentError as e:
            # Not an answer, so not compared or stored as one (the failed call is in the cost ledger), and a
            # resumed pass asks again. The vendor keeps whatever holds it already has.
            vendors.append({**base, "status": ERROR, "result": f"not re-checked: {e}", "not_checked": True})
            continue
        vendors.append(record_answer(store, check_id, vendor, now))
    return {"check_id": check_id, "vendors": vendors,
            "holds_raised": sum(1 for v in vendors if v["hold"]),
            "not_checked": sum(1 for v in vendors if v.get("not_checked")),
            "open_holds": len(open_holds(store))}


# ---- holds ----------------------------------------------------------------------------------------------
def open_holds(store: Store, vendor_id: str | None = None) -> list[dict[str, Any]]:
    sql, params = "SELECT * FROM vendor_holds WHERE cleared_at IS NULL", ()
    if vendor_id is not None:
        sql, params = sql + " AND vendor_id=?", (str(vendor_id),)
    return [dict(r) for r in store.q(sql + " ORDER BY hold_id", params)]


def held_vendor(item: Any) -> str | None:
    """Use the matched vendor, never a vendor supplied only in the input file."""
    if item["kind"] != "invoice" or not item["decision_json"]:
        return None
    vid = (json.loads(item["decision_json"]).get("extra") or {}).get("vendor_id")
    return str(vid) if vid else None


def holds_for_item(store: Store, item: Any) -> list[dict[str, Any]]:
    """Open holds on the vendor of an invoice (an items row), by the vendor its decision was matched to."""
    vid = held_vendor(item)
    return open_holds(store, vid) if vid else []


def clear_holds(store: Store, vendor_id: str, cleared_by: str, reason: str, seen: set[int] | None = None) -> int:
    """A person clears every open hold on a vendor, after checking with the vendor. Returns how many.

    `seen` is the holds the person was shown, when they were shown some (the console). If a re-check has raised or
    someone has cleared one since, nothing is cleared: nobody clears a hold they haven't read."""
    if not (reason or "").strip():
        raise RecheckError("Say why the hold can be cleared (--reason), for the audit trail.")
    with store.tx() as c:
        if seen is not None:
            now = {r["hold_id"] for r in c.execute("SELECT hold_id FROM vendor_holds WHERE vendor_id=? AND cleared_at "
                                                   "IS NULL", (str(vendor_id),))}
            if now != seen:
                raise RecheckError("The holds on this vendor have changed since you opened this page. Read them again "
                                   "before you clear them.")
        cur = c.execute("UPDATE vendor_holds SET cleared_by=?, cleared_reason=?, cleared_at=? WHERE vendor_id=? "
                        "AND cleared_at IS NULL", (cleared_by, reason.strip(), now_iso(), str(vendor_id)))
        return cur.rowcount


def hold_invoice(decision: Decision, holds: list[dict[str, Any]]) -> Decision:
    """Hold a verified invoice whose vendor has open re-check holds."""
    vid = holds[0]["vendor_id"]
    reasons = " ".join(h["reason"] for h in holds)
    for h in holds:
        if h["citation_json"]:
            decision.citations.append(Citation(**json.loads(h["citation_json"])))
    decision.extra["vendor_holds"] = [h["hold_id"] for h in holds]
    if any(h["do_not_pay"] for h in holds):
        decision.status, decision.missing = Status.HELD_FRAUD, []
        decision.explanation = (f"{reasons} Payment blocked; confirm the vendor's status through a contact on file "
                                "and update the vendor master before a person clears the hold.")
    else:
        decision.status = Status.CANNOT_VERIFY
        decision.missing = [f"{reasons} A person checks with the vendor through a contact on file, then clears "
                            f"the hold (on the console's first page, or python main.py holds --clear {vid} --reason "
                            "\"...\")."]
        decision.explanation = "The vendor's status changed at its last re-check. Held for a person."
    return decision
