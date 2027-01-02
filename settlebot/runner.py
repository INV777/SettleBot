"""The step runner. Each line goes through fixed steps; each finished step is checkpointed
with its output, so a restart with the same --run-id skips everything already done."""
from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

from . import books
from .accounts import map_account
from .bank_names import AccountNameSource, account_and_ifsc, build_account_names, compare_holder
from .entities import canonical, corroborates, states_place
from .grounding import name_in_passage, passage_in_body
from .ledger import Guard, Ledger, LimitReached, is_limit_note
from .lookalike import core_name
from .models import Citation, Decision, LineItem, Status, sha256
from .normalize import fingerprint, invoice_number, invoice_number_key, normalize_descriptor, split_place
from .payee_doubt import payee_doubt
from .pii_guard import mask_account
from .rechecks import hold_invoice, holds_for_item, open_holds
from .same_invoice import financial_year, invoice_number_forms
from .sources import SourceContext, build_sources
from .sources.base import PermanentError, source_label, source_record
from .store import Store, now_iso
from .vendors import check_invoice, invoice_gstins, load_vendor_master, shared_gstin

STEPS = ["normalize", "dedupe", "resolve", "decide", "bank_check", "post"]
# What people read for each step: the console's checks column, its crash panel and its list of calls. Paying ("pay")
# and vendor re-checks ("recheck") are not checking steps, but the cost ledger records their calls too. A test checks
# that every step the code records has a name here; cost_ledger.jsonl and the API keep the internal names.
STEP_LABELS = {
    "normalize": "Read descriptor", "dedupe": "Duplicate check", "resolve": "Look up payee", "decide": "Decide",
    "bank_check": "Bank details check", "post": "Post to books", "pay": "Pay", "recheck": "Vendor re-check",
}


class RunError(Exception):
    pass


class BatchError(RunError, ValueError):
    """The input file can't be read as a batch. Raised before a run is created, so nothing is left half-started."""


def load_items(path: str | Path, check: bool = True) -> tuple[list[LineItem], str]:
    try:
        raw = Path(path).read_bytes().decode("utf-8")
        data = json.loads(raw.removeprefix("\ufeff"))
    except OSError as e:
        raise BatchError(f"can't open {path}: {e.strerror or e}") from e
    except ValueError as e:
        raise BatchError(f"{path} is not valid JSON: {e}") from e
    if isinstance(data, dict):  # tolerate {"lines": [...]} / {"items": [...]} wrappers
        data = data.get("lines") or data.get("items") or data.get("bank_lines") or data.get("invoices") or []
    if not isinstance(data, list):
        raise BatchError(f"{path} is not a list of lines")
    try:
        items = [LineItem.from_dict(i + 1, d, check) for i, d in enumerate(data)]
    except ValueError as e:
        raise BatchError(str(e)) from e
    return items, sha256(raw)


class Runner:
    def __init__(self, store: Store, cfg: dict[str, Any], run_id: str, input_path: str | Path,
                 options: dict[str, Any] | None = None, decider=None):
        self.store, self.cfg, self.run_id = store, cfg, run_id
        self.options = options or {}
        existing = store.get_run(run_id)
        self.items, self.input_sha = load_items(input_path, check=existing is None)

        if existing and existing["input_sha"] != self.input_sha:
            raise RunError(f"run-id '{run_id}' was started with a different input file; use a new run-id")
        store.create_run(run_id, self.input_sha, str(input_path), cfg)
        # What a line's key, and so its receipt, is made from. Runs of one file share it, which is how a line is posted
        # and paid once across them; the public demo's runs are kept apart (Store.separate_runs).
        self.key_sha = sha256(f"{run_id}|{self.input_sha}") if store.separate_runs else self.input_sha
        for it in self.items:
            store.upsert_item(run_id, it.item_key(self.key_sha), it.line_no, it.kind, it.raw)

        self.ledger = Ledger(store, run_id, cfg)
        run = store.get_run(run_id)
        if run is None:  # create_run above keeps or writes it
            raise RunError(f"run {run_id} is missing from {store.path}")
        self.t_start = time.monotonic()
        self.guard = Guard(self.ledger, float(cfg["limits"]["max_cost_inr"]),
                           float(cfg["limits"]["max_time_seconds"]),
                           float(run["elapsed_seconds"]), self.t_start)
        self.elapsed_before = float(run["elapsed_seconds"])
        ctx = SourceContext(store, self.ledger, cfg, run_id, self.options)
        names = self.options.get("sources") or cfg.get("sources", {}).get("order", [])
        self.sources = build_sources(names, ctx)
        self.account_names = build_account_names(cfg, ctx)
        if decider is None:
            from .llm import make_decider  # lazy: llm imports this module
            decider = make_decider(cfg, self.options)
        self.decider = decider
        self.limit_hit = False
        self.vendor_master = load_vendor_master(cfg)
        self._gstin_cache: dict[int, tuple[str | None, str | None]] = {}
        self._by_number: dict[str, list[LineItem]] | None = None

    # ---- main loop ------------------------------------------------------------
    def run(self) -> str:
        for item in self.items:
            key = item.item_key(self.key_sha)
            done: dict[str, Any] = {}
            for step in STEPS:
                out = self.store.step_output(self.run_id, key, step)
                if out is not None:
                    done[step] = out
                    continue
                attempt = self.store.begin_step(self.run_id, key, step)
                out, effects = getattr(self, f"step_{step}")(item, key, done, attempt)
                self.store.finish_step(self.run_id, key, step, out, effects)
                self._save_elapsed()
                done[step] = out
                if self.options.get("pace"):  # demos only: let a viewer watch each step land
                    time.sleep(float(self.options["pace"]))
            self.store.export_ledger_jsonl(self.run_id, self.ledger_path())
        status = "LIMIT_REACHED" if self.limit_hit or self._cut_off_earlier() else "DONE"
        self.store.set_run_status(self.run_id, status)
        self.store.export_ledger_jsonl(self.run_id, self.ledger_path())
        return status

    def _cut_off_earlier(self) -> bool:
        """Whether a limit cut off any of the run's lines in an earlier pass. Repeating the run command skips those
        lines (their decision is a finished step), so this process never hits the limit itself, and the run read as
        finished although they were never verified."""
        return any(is_limit_note(note) for it in self.store.items(self.run_id)
                   for note in json.loads(it["decision_json"] or "{}").get("missing", []))

    def ledger_path(self) -> Path:
        p = Path(self.options.get("out_dir", "out")) / self.run_id
        p.mkdir(parents=True, exist_ok=True)
        return p / "cost_ledger.jsonl"

    def _save_elapsed(self) -> None:
        total = self.elapsed_before + (time.monotonic() - self.t_start)
        with self.store.tx() as c:
            c.execute("UPDATE runs SET elapsed_seconds=? WHERE run_id=?", (total, self.run_id))

    # ---- steps ----------------------------------------------------------------
    def step_normalize(self, item: LineItem, key: str, done: dict, attempt: int):
        out = normalize_descriptor(item.description, self.cfg)
        out["fingerprint"] = fingerprint(item, out["descriptor_norm"])
        effects = [("UPDATE items SET fingerprint=? WHERE run_id=? AND item_key=?",
                    (out["fingerprint"], self.run_id, key))]
        return out, effects

    def step_dedupe(self, item: LineItem, key: str, done: dict, attempt: int):
        fp = done["normalize"]["fingerprint"]
        row = self.store.one(
            "SELECT line_no, raw_json FROM items WHERE run_id=? AND fingerprint=? AND line_no < ? ORDER BY line_no LIMIT 1",
            (self.run_id, fp, item.line_no))
        if row:
            return {"duplicate_of_line": row["line_no"], **self._unkeyed(item, row)}, []
        # An invoice number is unique per vendor: the same number with a different amount is a revised
        # or altered invoice, and paying both could pay twice. Hold it for a person.
        inv_key = invoice_number_key(item)
        if inv_key:
            for r in self.store.q("SELECT line_no, raw_json FROM items WHERE run_id=? AND kind='invoice' "
                                  "AND line_no < ? ORDER BY line_no", (self.run_id, item.line_no)):
                earlier = LineItem.from_dict(r["line_no"], json.loads(r["raw_json"]), check=False)
                if invoice_number_key(earlier) == inv_key:
                    return {"duplicate_of_line": r["line_no"], "amount_differs": True,
                            "earlier_amount_inr": earlier.amount_inr, **self._unkeyed(item, r)}, []
            for earlier in self._earlier_with_number(item):  # typed another way: 2026-27/045 and 2026-27/45
                if earlier.vendor_id == item.vendor_id:
                    row = {"line_no": earlier.line_no, "raw_json": json.dumps(earlier.raw)}
                    return {"duplicate_of_line": earlier.line_no, "amount_differs": earlier.amount_paise != item.amount_paise,
                            "earlier_amount_inr": earlier.amount_inr, **self._unkeyed(item, row)}, []
        # The same GSTIN and invoice number under another vendor record (or under none) is found later, by
        # step_bank_check, once this line has been checked in full: see same_invoice_hold.
        return {"duplicate_of_line": None}, []

    def _unkeyed(self, item: LineItem, earlier_row: Any) -> dict[str, Any]:
        """For an invoice held as a repeat of an earlier one's number when neither has a vendor ID: both lines' GSTINs,
        which are all that could tell their vendors apart, so the reason can say whether they do."""
        earlier = LineItem.from_dict(earlier_row["line_no"], json.loads(earlier_row["raw_json"]), check=False)
        if (item.kind != "invoice" or not invoice_number(item) or str(item.vendor_id or "").strip()
                or str(earlier.vendor_id or "").strip()):
            return {}
        return {"no_vendor_id": True, "gstins": [self._gstins(earlier)[0], self._gstins(item)[0]]}

    def _gstins(self, item: LineItem) -> tuple[str | None, str | None]:
        if item.line_no not in self._gstin_cache:
            self._gstin_cache[item.line_no] = invoice_gstins(item, self.vendor_master)
        return self._gstin_cache[item.line_no]

    def _same_invoice(self, item: LineItem) -> dict[str, Any] | None:
        """The first earlier invoice with this one's number and a GSTIN it shares (shared_gstin), entered under another
        vendor record or under none, with where each line's GSTIN comes from and how that line ended. Earlier lines
        are final by now (lines run in order), and this reads only the items table, so a resumed run finds it too."""
        number, mine = invoice_number(item), self._gstins(item)
        if not number or not any(mine):
            return None
        for r in self.store.q("SELECT line_no, raw_json, status FROM items WHERE run_id=? AND kind='invoice' "
                              "AND line_no < ? ORDER BY line_no", (self.run_id, item.line_no)):
            earlier = LineItem.from_dict(r["line_no"], json.loads(r["raw_json"]), check=False)
            if invoice_number(earlier) != number:
                continue
            theirs = self._gstins(earlier)
            g = shared_gstin(mine, theirs)
            if g:
                return {"line": r["line_no"], "gstin": g, "status": r["status"], "amount_inr": earlier.amount_inr,
                        "date": earlier.date, "vendor_id": earlier.vendor_id, "own": mine[0], "their_own": theirs[0]}
        return None

    def _earlier_with_number(self, item: LineItem) -> list[LineItem]:
        """The invoices on earlier lines that share this one's number in any form (invoice_number_forms), in line order.
        From the lines this run was given, which are the ones stored, so a long list isn't read again for every line."""
        if self._by_number is None:
            self._by_number = {}
            for it in self.items:
                for form in invoice_number_forms(it) if it.kind == "invoice" else ():
                    self._by_number.setdefault(form, []).append(it)
        found = {it.line_no: it for form in invoice_number_forms(item) for it in self._by_number.get(form, [])
                 if it.line_no < item.line_no}
        return [found[n] for n in sorted(found)]

    def _same_invoice_by_account(self, item: LineItem) -> dict[str, Any] | None:
        """As _same_invoice, for two more cases: a number typed another way, and two lines that can't be told apart by
        GSTIN because one has none, but that share a bank account and IFSC (one vendor set up twice)."""
        mine, account = self._gstins(item), account_and_ifsc(item.bank_account)
        for earlier in self._earlier_with_number(item):
            theirs = self._gstins(earlier)
            g = shared_gstin(mine, theirs)
            if g or (not (any(mine) and any(theirs)) and account[0] and account == account_and_ifsc(earlier.bank_account)):
                row = self.store.one("SELECT status FROM items WHERE run_id=? AND line_no=?", (self.run_id, earlier.line_no))
                return {"line": earlier.line_no, "gstin": g, "status": row["status"] if row else None,
                        "amount_inr": earlier.amount_inr, "date": earlier.date, "vendor_id": earlier.vendor_id,
                        "own": mine[0], "their_own": theirs[0]}
        return None

    def step_resolve(self, item: LineItem, key: str, done: dict, attempt: int):
        if done["dedupe"]["duplicate_of_line"] is not None:
            return {"hits": [], "problems": [], "skipped": "duplicate"}, []
        query = {"merchant": done["normalize"]["merchant"], "descriptor": item.description,
                 "city": done["normalize"]["city"], "processor": done["normalize"]["processor"]}
        out = self._search(query, key, attempt)
        # An invoice states its vendor's name, so only a bank line's text can carry a place the bank added.
        place = split_place(query["merchant"], self.cfg) if item.kind == "bank_line" else None
        if place and not out["hits"] and not out.get("limit"):
            self._without_place(out, query, *place, key, attempt)
        return out, []

    def _without_place(self, out: dict, query: dict, merchant: str, place: str, key: str, attempt: int) -> None:
        """Nothing was found for a bank line that ends in a listed place: look it up again without the place. The place
        is not ignored. A hit is kept only if the source names exactly this company and states the same place
        (_grounded checks both, here and again when deciding), so another firm with that name elsewhere is not matched.
        Otherwise the first answer stands, with a note of what was found for the person who checks the line."""
        again = self._search({**{k: query[k] for k in ("descriptor", "processor")}, "merchant": merchant, "city": place},
                             key, attempt)
        if again.get("limit"):
            out["limit"] = again["limit"]
            return
        named = {canonical(h["legal_name"]): h for h in again["hits"] if self._grounded(h, merchant)}
        for h in again["hits"]:
            h["extra"] = {**(h.get("extra") or {}), "without_place": {"merchant": merchant, "place": place}}
        if len(named) > 1:
            names = "; ".join(sorted(h["legal_name"] for h in named.values()))
            out["problems"].append(f"Without '{place}', more than one possible payee fits '{merchant}': {names}.")
        elif any(self._grounded(h, query["merchant"]) for h in again["hits"]):
            out.update({k: again[k] for k in ("hits", "problems", "evidence_ids", "not_recorded")})
        elif named:
            name = next(iter(named.values()))["legal_name"]
            out["problems"].append(f"A source names {name} for '{merchant}', but does not mention {place} with that exact "
                                   "company name, so it was not matched to this line.")

    def _search(self, query: dict, key: str, attempt: int) -> dict[str, Any]:
        """Ask each source in order until one names the payee with a passage that can be checked."""
        hits, problems, tried = [], [], []
        for src in self.sources:
            try:
                self.guard.check(time.monotonic())
            except LimitReached as e:
                self.limit_hit = True
                return {"hits": [h.to_dict() for h in hits], "problems": problems, "limit": str(e),
                        "evidence_ids": query.get("_evidence", [])}
            tried.append(src.name)
            try:
                h, p = src.lookup(query, item_key=key, step="resolve", attempt=attempt)
            except PermanentError as e:
                h, p = [], [f"{source_label(src.name)}: {e}"]
            hits.extend(h)
            problems.extend(p)
            if any(self._grounded(x.to_dict(), query["merchant"]) for x in h):
                break  # first source that names the payee with a verifiable passage wins
        # A replay with nothing recorded for any source tried: the payee was never really looked up (see
        # _CrustdataSource._not_recorded), and the line's explanation says so instead of implying a search found nothing.
        missed = query.get("_not_recorded", [])
        return {"hits": [h.to_dict() for h in hits], "problems": problems,
                "evidence_ids": query.get("_evidence", []),
                "not_recorded": bool(tried) and all(name in missed for name in tried)}

    def step_decide(self, item: LineItem, key: str, done: dict, attempt: int):
        dup = done["dedupe"]["duplicate_of_line"]
        res = done["resolve"]
        if dup is not None:
            if done["dedupe"].get("no_vendor_id"):
                why = _unkeyed_duplicate_why(dup, done["dedupe"], item)
            elif done["dedupe"].get("amount_differs"):
                why = (f"Same vendor and invoice number as line {dup}, but the amount is INR {item.amount_inr:,.2f} "
                       f"instead of INR {done['dedupe']['earlier_amount_inr']:,.2f}. A revised or altered invoice: "
                       "held for a person, so the same invoice is not paid twice.")
            elif item.kind == "invoice" and invoice_number(item):  # an invoice without a number matches as a bank line
                why = (f"Same vendor, invoice number and amount as line {dup}. "
                       "Held for approval as a possible duplicate invoice.")
            else:
                why = (f"Same date, descriptor and amount as line {dup}. "
                       "Held for approval as a possible duplicate charge.")
            d = Decision(status=Status.HELD_DUPLICATE, related_line=dup, explanation=why)
        elif res.get("limit"):
            self.limit_hit = True
            d = Decision(status=Status.CANNOT_VERIFY, missing=[res["limit"]],
                         explanation="Stopped before verifying this line because a run limit was reached.")
        else:
            try:
                self.guard.check(time.monotonic())
                d = self.decider.decide(item, done["normalize"], res, self, key, attempt)
            except LimitReached as e:
                self.limit_hit = True
                d = Decision(status=Status.CANNOT_VERIFY, missing=[str(e)],
                             explanation="Stopped before deciding this line because a run limit was reached.")
        if d.status == Status.CANNOT_VERIFY and not d.payee:
            note = self._lookalike_note(done["normalize"]["merchant"])
            if note:
                d.missing.append(note)
        effects = [("UPDATE items SET status=?, decision_json=?, updated_at=datetime('now') WHERE run_id=? AND item_key=?",
                    (d.status.value, d.to_json(), self.run_id, key))]
        return d.to_dict(), effects

    def _lookalike_note(self, merchant: str) -> str | None:
        """Say so when an unverified descriptor resembles a payee we already know."""
        from .lookalike import compare_names
        known = {r["payee"] for r in self.store.q("SELECT DISTINCT payee FROM journal WHERE run_id=? AND payee IS NOT NULL",
                                                   (self.run_id,))}
        known |= {v["legal_name"] for v in self.vendor_master.values()}
        for name in sorted(known):
            why = compare_names(name, merchant)
            if why:
                return (f"The descriptor '{merchant}' resembles known payee '{name}' ({why}); it is treated as a "
                        "different payee, not matched to it.")
        return None

    def step_bank_check(self, item: LineItem, key: str, done: dict, attempt: int):
        d = check_invoice(item, Decision.from_dict(done["decide"]), self.vendor_master)
        effects: list = []
        if item.kind == "invoice" and d.status == Status.VERIFIED:
            vid = d.extra.get("vendor_id")
            holds = open_holds(self.store, vid) if vid else []   # a re-check found the vendor changed
            if holds:
                d = hold_invoice(d, holds)
        if self.account_names and item.kind == "invoice" and d.status == Status.VERIFIED:
            d, effects = self._account_holder(self.account_names, key, d, attempt)
        if item.kind == "invoice" and d.status == Status.VERIFIED:  # last, so it never replaces a stronger hold
            if not invoice_number_forms(item):
                d = Decision(status=Status.CANNOT_VERIFY, payee=d.payee, citations=d.citations, extra=d.extra,
                             missing=["The invoice has no invoice number, so there is no telling whether it was paid before."],
                             explanation="No invoice number. Held for a person.")
            twin = None if d.status != Status.VERIFIED else self._same_invoice(item) or self._same_invoice_by_account(item)
            if twin:
                d = same_invoice_hold(d, twin, item)
            # vendors.check_invoice: a sender's domain never compared with the vendor's. Last, so a duplicate keeps its
            # hold and the line it repeats.
            unreadable = d.extra.get("sender_domain_unreadable")
            if unreadable and d.status == Status.CANNOT_VERIFY:
                d.missing.append(unreadable)
            elif unreadable and d.status == Status.VERIFIED:
                d = Decision(status=Status.CANNOT_VERIFY, payee=d.payee, citations=d.citations, extra=d.extra,
                             missing=[unreadable], explanation="The sender's domain can't be read. Held for a person.")
        # Bank lines only: a verified invoice's payee has just been matched to the vendor master's legal name.
        doubt = d.extra.get("payee_doubt")
        if doubt and d.status == Status.VERIFIED and item.kind != "invoice":
            d = Decision(status=Status.CANNOT_VERIFY, citations=d.citations, missing=[doubt], extra=d.extra,
                         explanation="No source clearly names the payee. Held for a person.")
        effects.append(("UPDATE items SET status=?, decision_json=?, updated_at=datetime('now') WHERE run_id=? "
                        "AND item_key=?", (d.status.value, d.to_json(), self.run_id, key)))
        return d.to_dict(), effects

    def _account_holder(self, names: AccountNameSource, key: str, d: Decision, attempt: int) -> tuple[Decision, list]:
        """Before the first payment to a vendor's bank details, the bank must name the vendor as the holder."""
        vendor = self.vendor_master[d.extra["vendor_id"]]
        account, ifsc = account_and_ifsc(vendor.get("bank_account"))
        shown = f"account {mask_account(account)} (IFSC {ifsc})"
        acc_sha = sha256(account)

        def hold(status: Status, explanation: str, missing: list[str] | None = None) -> tuple[Decision, list]:
            d.status, d.explanation, d.missing = status, explanation, missing or []
            return d, []

        prior = self.store.one("SELECT holder_name, checked_at FROM account_names WHERE vendor_id=? AND account_sha=? "
                               "AND ifsc=?", (vendor["vendor_id"], acc_sha, ifsc))
        if prior:
            d.explanation += (f" The bank confirmed '{prior['holder_name']}' as the holder of {shown} on "
                              f"{prior['checked_at'][:10]}.")
            return d, []
        try:
            self.guard.check(time.monotonic())
            got = names.holder(account, ifsc, item_key=key, step="bank_check", attempt=attempt)
        except LimitReached as e:
            self.limit_hit = True
            return hold(Status.CANNOT_VERIFY, "Stopped before asking the bank who holds the account, because a run "
                        "limit was reached.", [str(e)])
        except PermanentError as e:
            return hold(Status.CANNOT_VERIFY, "The account holder's name could not be checked. Held for a person.",
                        [f"The bank could not say who holds {shown}: {e}. A person confirms the account with the "
                         "vendor before the first payment to it."])
        if got.status != "active":
            return hold(Status.CANNOT_VERIFY, "The bank account on file cannot be paid. Held for a person.",
                        [f"The bank reports {shown} as {got.status.replace('_', ' ')}. Check the vendor master's bank "
                         "details with the vendor through a contact on file."])
        if got.citation:
            d.citations.append(got.citation)
        d.extra["account_holder"] = got.name
        verdict, why = compare_holder(got.name or "", vendor["legal_name"])
        if verdict == "unclear":
            return hold(Status.CANNOT_VERIFY, "The account holder's name may not be the vendor's. Held for a person.",
                        [f"The bank names '{got.name}' as the holder of {shown}; {why}, so a person compares it "
                         f"with '{vendor['legal_name']}' before the first payment."])
        if verdict == "mismatch":
            return hold(Status.HELD_FRAUD, f"The bank names '{got.name}' as the holder of {shown}, not vendor "
                        f"{vendor['vendor_id']} '{vendor['legal_name']}' ({why}). Payment blocked; confirm the "
                        "vendor's bank details through a contact on file.")
        d.explanation += f" The bank names '{got.name}' as the holder of {shown}, which is the vendor."
        return d, [("INSERT OR IGNORE INTO account_names (vendor_id, account_sha, ifsc, holder_name, evidence_id, "
                    "run_id, checked_at) VALUES (?,?,?,?,?,?,?)",
                    (vendor["vendor_id"], acc_sha, ifsc, got.name,
                     got.citation.evidence_id if got.citation else None, self.run_id, now_iso()))]

    def step_post(self, item: LineItem, key: str, done: dict, attempt: int):
        d = Decision.from_dict(done["bank_check"])
        if d.status != Status.VERIFIED:
            return {"posted": False, "reason": d.status.value}, []
        if books.posted_in_another_run(self.store, self.run_id, key):
            return {"posted": False, "reason": "posted in another run"}, []
        entry_id = sha256(f"{self.run_id}|{key}|post")[:32]
        return {"posted": True, "entry_id": entry_id}, [books.entry(
            run=self.run_id, entry_id=entry_id, key=key, line_no=item.line_no, date=item.date, account_code=d.account_code,
            account_name=d.account_name, payee=d.payee, amount_paise=item.amount_paise)]

    # ---- helpers --------------------------------------------------------------
    def _grounded(self, hit: dict, merchant: str | None = None) -> bool:
        """Passage is in the stored response, names the payee, and ties it to the descriptor."""
        ev = self.store.evidence(hit["evidence_id"])
        if not (ev and hit.get("legal_name") and passage_in_body(hit["passage"], ev["body"])
                and name_in_passage(hit["legal_name"], hit["passage"])):
            return False
        cut = (hit.get("extra") or {}).get("without_place")
        if cut:  # found only after leaving a place out (_without_place): the source has to account for both parts
            if (merchant != f"{cut['merchant']} {cut['place']}"
                    or core_name(hit["legal_name"]) != core_name(cut["merchant"])
                    or not states_place(hit["passage"], hit["legal_name"], cut["place"])):
                return False
            merchant = cut["merchant"]
        if merchant is None or hit.get("source") == "fake":
            return True
        ident = (hit.get("extra") or {}).get("identify") or {}
        keys = [merchant] + ([ident["name"]] if ident.get("name") else [])
        return any(corroborates(k, hit["legal_name"], hit["passage"]) for k in keys)


def _vendor_words(vendor_id: Any) -> str:
    vid = str(vendor_id or "").strip()
    return f"vendor {vid}" if vid else "no vendor ID"


def _amount_change(now: float, then: float) -> str:
    return f"INR {now:,.2f} instead of INR {then:,.2f}"


_HELD_WORDS = {"HELD_FRAUD": "do not pay", "CANNOT_VERIFY": "cannot verify", "HELD_DUPLICATE": "as a duplicate"}


def same_invoice_hold(d: Decision, twin: dict, item: LineItem) -> Decision:
    """A line that passed every check but has the invoice number of an earlier line entered under another vendor record
    (or under none), and a GSTIN they share (vendors.shared_gstin) or, with no GSTIN to compare, a bank account: the same invoice entered twice. Held as a duplicate
    of that line, so it is never paid; a person may release it, which posts it and pays nothing (settle_run). Only a
    VERIFIED decision comes here, so a fraud hold or a "cannot verify" the line earns on its own is never replaced."""
    n, g = twin["line"], twin["gstin"]

    def has_it(own: str | None) -> str:
        if own == g:
            return "on the invoice"
        return "on file for its vendor" + (f" (the invoice itself shows {own})" if own else "")

    differs = round(twin["amount_inr"] * 100) != item.amount_paise
    why = (f"Same GSTIN ({g}), invoice number{'' if differs else ' and amount'} as line {n}, under another vendor "
           f"record: this line ({_vendor_words(item.vendor_id)}) has the GSTIN {has_it(twin['own'])}, "
           f"line {n} ({_vendor_words(twin.get('vendor_id'))}) {has_it(twin['their_own'])}.")
    if not g:
        why = (f"Same bank account, invoice number{'' if differs else ' and amount'} as line {n}, under another vendor "
               f"record: this line is under {_vendor_words(item.vendor_id)}, line {n} under "
               f"{_vendor_words(twin.get('vendor_id'))}, and there is no GSTIN on both to tell them apart.")
    if differs:
        why += f" The amount is {_amount_change(item.amount_inr, twin['amount_inr'])}."
    years = {financial_year(item.date), financial_year(twin.get("date"))}
    if None not in years and len(years) == 2:
        why += (" The two dates fall in different financial years, and a supplier may start its invoice numbers again "
                "in a new one, so this may be a new invoice; a person checks.")
    else:
        why += (f" A supplier uses an invoice number only once{' per GSTIN' if g else ''} in a financial year, so this is "
                + ("a revised or altered copy of the same invoice." if differs
                   else "most likely the same invoice entered twice."))
    if twin.get("status") == "VERIFIED":
        why += (" Held for a person, so the same invoice is not paid twice." if differs
                else " Held for approval as a possible duplicate invoice, so it is not paid twice.")
    else:
        why += (f" Line {n} is held too ({_HELD_WORDS.get(twin.get('status') or '', 'not verified')}), so a person "
                "checks which copy, if either, is genuine before anything is paid.")
    why += (f" Checked on its own, this line passed: payee {d.payee}, and the bank details on file for vendor "
            f"{d.extra.get('vendor_id')}.")
    return Decision(status=Status.HELD_DUPLICATE, related_line=n, explanation=why, citations=d.citations,
                    extra={**d.extra, "same_invoice_as": {"line": n, "gstin": g}})


def _unkeyed_duplicate_why(dup: int, dd: dict, item: LineItem) -> str:
    """The reason for holding an invoice that repeats an earlier one's number when neither has a vendor ID. Both stay
    held, whoever issued them; the reason says what their GSTINs show, so a person can tell two suppliers' invoices
    from one invoice entered twice."""
    then, now = (dd.get("gstins") or [None, None])[:2]
    differs = bool(dd.get("amount_differs"))
    change = _amount_change(item.amount_inr, dd["earlier_amount_inr"]) if differs else ""
    held = ("Held for a person, so the same invoice is not paid twice." if differs
            else "Held for approval as a possible duplicate invoice.")
    if then and now and then == now:
        if differs:
            return (f"Same GSTIN ({now}) and invoice number as line {dup}, but the amount is {change}; neither line "
                    "has a vendor ID. A revised or altered invoice: held for a person, so the same invoice is not "
                    "paid twice.")
        return f"Same GSTIN ({now}), invoice number and amount as line {dup}; neither line has a vendor ID. {held}"
    same = f"Same invoice number as line {dup}, for {change}" if differs else f"Same invoice number and amount as line {dup}"
    if then and now:
        return (f"{same}, but under another GSTIN ({now}; line {dup} has {then}), and neither line has a vendor ID. "
                f"Invoices under two GSTINs can share a number, so a person checks whether these are two invoices. "
                f"{held}")
    return (f"{same}. Neither line has a vendor ID, and without a valid GSTIN on both, their vendors can't be told "
            f"apart. {held}")


def citation_for(h: dict) -> Citation:
    return Citation(source=h["source"], source_url=h["url"], field_or_passage=h["passage"],
                    record_date=h.get("record_date"), retrieved_at=h["retrieved_at"],
                    evidence_id=h["evidence_id"], field=h.get("field"))


def says(h: dict) -> str:
    """How an explanation brings in a hit's passage, with the source in plain words: "A Crustdata web search result
    states". The source's internal name and the field path stay in the citation, which the console shows as Evidence."""
    rec = source_record(h["source"])
    # "is titled" only when the passage is the whole page title: Claude may quote just part of one.
    title = ((h.get("extra") or {}).get("title") or "").strip()
    whole_title = (h.get("field") or "").endswith(".title") and h["passage"].strip() == title
    return f"{rec[:1].upper()}{rec[1:]} {'is titled' if whole_title else 'states'}"


def shorten(passage: str, limit: int = 160) -> str:
    """A passage cut for an explanation says it was cut ("…"), so it never reads as the whole quote, and ends at a
    whole word when there is one to end at. The citation keeps the passage in full."""
    if len(passage) <= limit:
        return passage
    cut = passage[:limit]
    if not passage[limit].isspace():       # the cut fell inside a word: drop that part-word
        cut = re.sub(r"\S*$", "", cut)
    cut = cut.rstrip().rstrip(",;:").rstrip()
    return (cut or passage[:limit]) + "…"  # one long word, or nothing but spaces before it: a plain cut


def cannot_verify_no_payee(item: LineItem, norm: dict, res: dict) -> Decision:
    missing = [f"No source names a payee for descriptor '{item.description}' (merchant '{norm['merchant']}')."]
    missing += res.get("problems", [])
    if res.get("not_recorded"):
        # Recorded responses only: nothing was recorded for this payee, so nothing was searched. Saying "no source
        # identifies the payee" alone reads as if Crustdata had been asked and found nothing.
        return Decision(status=Status.CANNOT_VERIFY, missing=missing,
                        explanation=f"Not looked up: the recorded responses have no answer for '{norm['merchant']}', "
                                    "and they never search anew. A live run would look it up. Held for a person.")
    return Decision(status=Status.CANNOT_VERIFY, missing=missing,
                    explanation="No source identifies the payee. Held for a person.")


def grounded_by_name(runner: Runner, norm: dict, res: dict) -> dict[str, list[dict]]:
    """Grounded hits grouped by canonical legal name."""
    groups: dict[str, list[dict]] = {}
    for h in res.get("hits", []):
        if runner._grounded(h, norm["merchant"]):
            groups.setdefault(canonical(h["legal_name"]), []).append(h)
    return groups


def ambiguous(groups: dict[str, list[dict]]) -> Decision:
    names = sorted({g[0]["legal_name"] for g in groups.values()})
    return Decision(status=Status.CANNOT_VERIFY, citations=[citation_for(g[0]) for g in groups.values()][:3],
                    missing=[f"Sources name more than one possible payee: {'; '.join(names)}."],
                    explanation="More than one legal entity fits this descriptor. Held for a person.")


class RulesDecider:
    """No-LLM decision: one grounded legal name, account mapped by keyword."""

    def __init__(self, cfg: dict[str, Any]):
        self.cfg = cfg

    def decide(self, item: LineItem, norm: dict, res: dict, runner: Runner, key: str, attempt: int) -> Decision:
        groups = grounded_by_name(runner, norm, res)
        if not groups:
            return cannot_verify_no_payee(item, norm, res)
        if len(groups) > 1:
            return ambiguous(groups)
        hits = next(iter(groups.values()))
        h = hits[0]
        cites = [citation_for(x) for x in hits[:2]]
        doubt = payee_doubt(hits, norm["merchant"], item.description)
        extra = {"payee_doubt": doubt} if doubt else {}   # step_bank_check holds a bank line for it
        acct = None
        hint = item.raw.get("account_code")
        if hint:
            from .accounts import account_by_code
            a = account_by_code(str(hint), self.cfg)
            if a and a[0] != "9999":
                acct = (a[0], a[1], f"invoice coding gives account {a[0]}")
        acct = acct or map_account([norm["merchant"], h["legal_name"], (h.get("extra") or {}).get("category_hint") or "",
                                    (h.get("extra") or {}).get("title") or ""], self.cfg)
        if not acct:
            return Decision(status=Status.CANNOT_VERIFY, payee=h["legal_name"], citations=cites, extra=extra,
                            missing=["No chart-of-accounts rule matches this payee."],
                            explanation=f"Payee identified as {h['legal_name']}, but no account rule applies. "
                                        "Held for a person.")
        code, name, kw = acct
        if kw.startswith("invoice coding"):
            kw_text = kw
        else:
            kw_text = f"'{kw}' matches the chart of accounts"
        cut = (h.get("extra") or {}).get("without_place")
        merchant = (f"'{cut['merchant']}' in {cut['place']}, and the source states both" if cut
                    else f"'{norm['merchant']}'")
        expl = (f"Descriptor '{item.description}' points to merchant {merchant}. "
                f"{says(h)} \"{shorten(h['passage'])}\", naming the payee {h['legal_name']}. "
                f"Posted to {name} because {kw_text}.")
        return Decision(status=Status.VERIFIED, payee=h["legal_name"], account_code=code, account_name=name,
                        explanation=expl, citations=cites, extra=extra)


# ---- settlement: approvals + exactly-once payment / release ----------------------
PROVIDER_DOWN_AFTER = 3   # each call can wait for a timeout, so a long batch must not try every line of it


def settle_run(runner: Runner, provider, ask=None, approver: str | None = None) -> dict[str, int]:
    """Pay approved invoices and post approved duplicate releases. `ask(card) -> (yes, reason)`
    is called for pending actions when a person is at the terminal; otherwise they wait."""
    from . import approvals
    from .payments import PaymentFailed, count_orders, paid_in_another_run, settle

    store, cfg, run_id = runner.store, runner.cfg, runner.run_id
    counts = {"paid": 0, "paid_elsewhere": 0, "paying_elsewhere": 0, "released": 0, "waiting": 0, "rejected": 0,
              "held": 0, "refused": 0, "unconfirmed": 0, "not_tried": 0}
    silent = 0  # calls in a row the provider gave no usable answer to

    def pay(key: str, amount: float, notes: dict[str, str], may_create: bool, otherwise: str) -> None:
        """Settle one line and count how it ended. One the provider refuses or doesn't answer about never stops the
        others, but a provider that has failed PROVIDER_DOWN_AFTER lines in a row is not asked about new ones."""
        nonlocal silent
        if silent >= PROVIDER_DOWN_AFTER and not store.one(
                "SELECT 1 FROM payments WHERE run_id=? AND item_key=? AND status='CREATED'", (run_id, key)):
            counts["not_tried"] += 1
            return
        try:
            row = settle(store, runner.ledger, provider, cfg, run_id, key, int(round(amount * 100)), notes,
                         may_create=may_create)
        except PaymentFailed as e:
            silent = 0 if e.refused else silent + 1
            counts["refused" if e.refused else "unconfirmed"] += 1
            return
        silent = 0 if silent < PROVIDER_DOWN_AFTER else silent
        if row and row["run_id"] != run_id:  # another run's worker started paying it a moment ago
            counts["paid_elsewhere" if row["status"] == "CREATED" else "paying_elsewhere"] += 1
        else:
            counts["paid" if row and row["status"] == "CREATED" else otherwise] += 1

    if ask and approver:
        for p in approvals.pending_actions(store, cfg, run_id):
            if approvals.has_decided(p["have"], approver):
                continue
            answer = ask(approvals.decision_card(p))
            if answer is None:  # nobody answered: leave this and the rest pending
                break
            yes, reason = answer
            approvals.record(store, run_id, p["item"]["item_key"], p["action"], approver, yes, reason)

    for it in store.items(run_id):
        raw = json.loads(it["raw_json"])
        amount = float(raw.get("amount_inr", raw.get("amount", 0)))
        key = it["item_key"]
        other = paid_in_another_run(store, run_id, key) if it["kind"] == "invoice" else None
        if other:
            # The same line of the same file was paid (or its payment started) in another run: it is never paid here,
            # and nobody is asked to approve it (pending_actions), whatever this run's approvals or checks say.
            counts["paid_elsewhere" if other["status"] == "CREATED" else "paying_elsewhere"] += 1
        elif it["kind"] == "invoice" and round(amount * 100) < 1:
            counts["rejected"] += 1  # only in a run from before batches were checked: nothing of zero or less is ever sent
        elif it["kind"] == "invoice" and it["status"] == "VERIFIED":
            st, _ = approvals.state(store, cfg, run_id, key, "PAY", amount)
            # A re-check hold raised on the vendor after this invoice was verified (or approved) stops any new
            # payment until a person clears it. A payment already sent before the hold is still looked up.
            held = bool(holds_for_item(store, it))
            if st == "APPROVED":
                notes = {"run_id": run_id, "line": str(it["line_no"]), "invoice_no": str(raw.get("invoice_no", "")),
                         "vendor_id": str(raw.get("vendor_id", ""))}
                pay(key, amount, notes, may_create=not held, otherwise="held")
            elif st == "PENDING" and store.one("SELECT 1 FROM payments WHERE run_id=? AND item_key=?", (run_id, key)):
                # Started when its approvals were enough, and they no longer are (one person's two spellings counted as
                # two people). An order the provider already has is recorded; nothing new is sent.
                pay(key, amount, {}, may_create=False, otherwise="waiting")
            elif held and st == "PENDING":
                counts["held"] += 1
            else:
                counts["waiting" if st == "PENDING" else "rejected"] += 1
        elif it["status"] == "HELD_DUPLICATE" and not books.posted_in_another_run(store, run_id, key):
            st, rows = approvals.state(store, cfg, run_id, key, "RELEASE_HOLD", amount)
            if st == "APPROVED":
                dec = json.loads(it["decision_json"])
                orig = store.one("SELECT decision_json FROM items WHERE run_id=? AND line_no=?",
                                 (run_id, dec.get("related_line")))
                od = json.loads(orig["decision_json"]) if orig and orig["decision_json"] else {}
                if od.get("status") == "VERIFIED":
                    entry_id = sha256(f"{run_id}|{key}|release")[:32]
                    with store.tx() as c:
                        c.execute(*books.entry(run=run_id, entry_id=entry_id, key=key, line_no=it["line_no"],
                                               date=raw.get("date"), account_code=od["account_code"],
                                               account_name=od["account_name"], payee=od["payee"],
                                               amount_paise=int(round(amount * 100))))
                    counts["released"] += 1
            elif st == "PENDING":
                counts["waiting"] += 1
            else:
                counts["rejected"] += 1
    if silent < PROVIDER_DOWN_AFTER:  # else the next payment run counts them
        count_orders(store, runner.ledger, provider, run_id)
    store.export_ledger_jsonl(run_id, runner.ledger_path())
    return counts
