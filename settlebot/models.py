"""Core data types. Plain dataclasses so the only runtime deps stay small."""
from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any


class Status(str, Enum):
    PENDING = "PENDING"
    VERIFIED = "VERIFIED"              # payee and account backed by sources
    CANNOT_VERIFY = "CANNOT_VERIFY"    # no source settles it; held for a person
    HELD_DUPLICATE = "HELD_DUPLICATE"  # repeats an earlier line (runner.step_dedupe, runner.same_invoice_hold)
    HELD_FRAUD = "HELD_FRAUD"          # bank details differ from the vendor master
    REJECTED = "REJECTED"              # a person rejected the action


HELD_STATUSES = {Status.CANNOT_VERIFY, Status.HELD_DUPLICATE, Status.HELD_FRAUD}


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


KINDS = ("bank_line", "invoice")
MAX_AMOUNT_INR = 1e12   # above any real payment, and well inside what the database can hold in paise


def _amount(line_no: int, value: Any) -> float:
    """The amount going out: a number of at least one paisa. A negative or zero invoice was verified and "paid"."""
    try:
        amount = math.nan if isinstance(value, bool) else float(value)
    except (TypeError, ValueError, OverflowError):
        amount = math.nan
    if not math.isfinite(amount):
        raise ValueError(f"line {line_no}: amount_inr is {value!r}; write it as a plain number, such as 118500.00")
    if round(amount * 100) < 1:
        raise ValueError(f"line {line_no}: amount_inr is {value!r}; a line is money going out, so it must be more than "
                         "zero. Leave refunds, credit notes and money coming in out of the batch")
    if amount > MAX_AMOUNT_INR:
        raise ValueError(f"line {line_no}: amount_inr is {value!r}, which is too large to be a payment")
    return amount


@dataclass
class LineItem:
    """One bank line or invoice from the input batch."""
    line_no: int
    kind: str                      # "bank_line" | "invoice"
    date: str
    description: str
    amount_inr: float
    raw: dict[str, Any]
    vendor_id: str | None = None   # invoices: key into the vendor master
    invoice_no: str | None = None
    bank_account: dict[str, Any] | None = None  # invoices: {account_number, ifsc, name}

    @property
    def amount_paise(self) -> int:
        return int(round(self.amount_inr * 100))

    def item_key(self, input_sha: str) -> str:
        # Position-based, so two identical lines get two different keys.
        return sha256(f"{input_sha}:{self.line_no}")[:32]

    @classmethod
    def from_dict(cls, line_no: int, d: dict[str, Any], check: bool = True) -> LineItem:
        """`check=False` is for a run started before these checks existed: it is read as it was then, so that it can
        still be resumed and its good invoices paid."""
        if not isinstance(d, dict):
            raise ValueError(f"line {line_no}: expected an object with date, description and amount_inr")  # noqa: TRY004
        amount = d.get("amount_inr", d.get("amount"))
        if amount is None:
            raise ValueError(f"line {line_no}: missing amount_inr")
        amount = _amount(line_no, amount) if check else float(amount)
        kind = d.get("kind") or ("invoice" if ("invoice_no" in d or "vendor_id" in d) else "bank_line")
        # Every invoice check looks for exactly "invoice". "Invoice" used to skip them all, so a changed bank account
        # came back verified.
        kind = re.sub(r"[\s-]+", "_", str(kind).strip().lower())
        kind = "bank_line" if kind == "bank" else kind
        if check and kind not in KINDS:
            raise ValueError(f"line {line_no}: kind is '{d['kind']}'; use {' or '.join(KINDS)}")
        return cls(
            line_no=line_no,
            kind=kind,
            date=str(d.get("date", "")),
            description=str(d.get("description", d.get("narration", ""))).strip(),
            amount_inr=amount,
            raw=d,
            vendor_id=d.get("vendor_id"),
            invoice_no=d.get("invoice_no"),
            bank_account=d.get("bank_account"),
        )


@dataclass
class Citation:
    source: str              # e.g. "crustdata.company_identify", "web_fetch"
    source_url: str
    field_or_passage: str    # exact field path or verbatim passage that states the fact
    record_date: str | None  # date of the record itself, if the source gives one
    retrieved_at: str        # when we fetched it during this run
    evidence_id: str         # row in the evidence table holding the raw response
    field: str | None = None # where in the response the passage sits, e.g. results[2].snippet


@dataclass
class Decision:
    status: Status
    payee: str | None = None
    account_code: str | None = None
    account_name: str | None = None
    explanation: str = ""
    citations: list[Citation] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    related_line: int | None = None   # for duplicates: the earlier line
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["status"] = self.status.value
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> Decision:
        d = dict(d)
        d["status"] = Status(d["status"])
        d["citations"] = [Citation(**c) for c in d.get("citations", [])]
        return cls(**d)

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, sort_keys=True)
