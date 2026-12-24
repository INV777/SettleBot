"""Account-holder name check: before the first payment to a vendor's bank details, ask the bank whose
account it is, and hold the invoice when the name on the account is not the vendor's.

This protects against a changed vendor master, not just a changed invoice: an invoice's bank details
must already match the vendor master, so the account checked here is the one on file. The holder's
name is compared with the vendor's legal name (which a live source has confirmed), never with the
account name in the vendor master, because whoever edits the bank details can edit that name too.

Providers sit behind one interface (`AccountNameSource`). Only the fake provider exists, for fixtures
and tests; wiring a live account-validation API is a human decision. With `bank_name_check.provider`
set to "off" (the default), nothing changes.
"""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .entities import canonical
from .lookalike import compare_names, core_name
from .models import Citation, sha256
from .pii_guard import mask_account
from .sources.base import Fetched, Source, SourceContext

DEFAULT_FAKE_FIXTURE = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "fake_accounts.json"


def account_and_ifsc(bank: dict[str, Any] | None) -> tuple[str, str]:
    """Account number as digits only, and IFSC in capitals, from a bank_account record."""
    bank = bank if isinstance(bank, dict) else {}  # a file can hold a bare number here: read as no details
    return re.sub(r"\D", "", str(bank.get("account_number", ""))), str(bank.get("ifsc") or "").upper().strip()


@dataclass
class HolderName:
    """What the bank says about one account."""
    status: str                  # "active", or why the account cannot be paid ("not_found", "closed", ...)
    name: str | None             # the account holder's name as the bank has it
    citation: Citation | None    # where that name sits in the stored response


class AccountNameSource(Source):
    """A provider that returns the holder's name for an account number and IFSC. Calls go through
    Source.fetch, so each is cached per run, retried, stored as evidence and priced in the ledger."""

    def holder(self, account: str, ifsc: str, *, item_key: str, step: str, attempt: int) -> HolderName:
        raise NotImplementedError

    def query_key(self, account: str, ifsc: str) -> str:
        # The account number itself never goes into a cache key or a log line.
        return f"account={sha256(account)[:16]}|ifsc={ifsc}"


class FakeAccountNames(AccountNameSource):
    """Fixture-backed provider for tests and demos only. Never used for a real decision."""
    name = "fake_account_names"
    provider = "fake"

    def __init__(self, ctx: SourceContext, fixture: str | Path | None = None):
        super().__init__(ctx)
        data = json.loads(Path(fixture or DEFAULT_FAKE_FIXTURE).read_text(encoding="utf-8"))
        self.accounts: dict[str, Any] = data.get("accounts", {})

    def holder(self, account: str, ifsc: str, *, item_key: str, step: str, attempt: int) -> HolderName:
        rec = self.accounts.get(f"{account}|{ifsc}") or {"status": "not_found"}

        def call() -> Fetched:
            slow = float(self.ctx.options.get("slow", 0))   # kill tests: leave time to land a kill mid-call
            if slow:
                time.sleep(slow)
            body = {"account": mask_account(account), "ifsc": ifsc, "status": rec.get("status", "active"),
                    "name": rec.get("name")}
            return Fetched(body=json.dumps(body, ensure_ascii=False, sort_keys=True),
                           url=f"fake://account-names?ifsc={ifsc}", record_date=None, units=1, unit_type="calls")

        ev = self.fetch(self.query_key(account, ifsc), call, item_key=item_key, step=step, attempt=attempt,
                        op="account_name")
        body = json.loads(ev["body"])
        name = body.get("name")
        cite = None
        if name:
            cite = Citation(source=self.name, source_url=ev["url"], field_or_passage=name, record_date=None,
                            retrieved_at=ev["retrieved_at"], evidence_id=ev["evidence_id"], field="name")
        return HolderName(status=str(body.get("status") or "active"), name=name, citation=cite)


def build_account_names(cfg: dict[str, Any], ctx: SourceContext) -> AccountNameSource | None:
    """The configured provider, or None when the check is off."""
    conf = cfg.get("bank_name_check") or {}
    provider = conf.get("provider")
    if provider in (None, False, "off", ""):
        return None
    if provider == "fake":
        return FakeAccountNames(ctx, conf.get("fake_fixture"))
    raise ValueError(f"bank_name_check.provider '{provider}' is not available. Only 'off' and 'fake' (tests) "
                     "exist; wiring a live account-validation provider is a human decision.")


# ---- comparing the bank's name with the vendor's ---------------------------------------------------
_PREFIX = re.compile(r"^\s*(?:M\s*/\s*S\.?|MESSRS\.?)\s+", re.I)   # "M/s." in front of a firm's name
_P_LTD = re.compile(r"\bP\.?\s*(?:LTD|LIMITED)\b\.?", re.I)          # "P. Ltd" for Private Limited


def _bank_form(name: str) -> str:
    return _P_LTD.sub("PRIVATE LIMITED", _PREFIX.sub("", name or ""))


def compare_holder(holder: str, legal_name: str) -> tuple[str, str]:
    """Is the bank's account-holder name the vendor? Returns ("match" | "unclear" | "mismatch", why).
    Legal forms may be abbreviated or left out, as banks do; a different legal form is a different
    entity. A bank name that is a cut-off start of the legal name is unclear, never a match."""
    h = _bank_form(holder)
    if not core_name(h):
        return "mismatch", "the bank gives no name"
    why = compare_names(legal_name, h)      # a near miss, or the same name with another legal form
    if core_name(h) == core_name(legal_name):
        return ("mismatch", why) if why else ("match", "same name")
    hc, lc = canonical(h), canonical(legal_name)
    if len(hc) >= 10 and lc.startswith(hc):
        return "unclear", "the bank's name looks cut short"
    return "mismatch", why or "a different name"
