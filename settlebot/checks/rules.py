"""Rates, limits and dates a check uses, from rules/<check>.yaml. Each one says where it comes from and since when, and is
listed under the result, so a person can see the rule behind a number and an old one is easy to spot."""
from __future__ import annotations

from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import yaml

from .files import Problem

RULES = Path(__file__).resolve().parents[2] / "rules"
_NEEDED = ("name", "value", "source", "effective_from", "checked_on")


class Rules:
    """rules["key"] is a rule's value. A rule that is missing, or has no source or dates, stops the check: a rate nobody
    can trace is not used."""

    def __init__(self, data: Any, where: str):
        entries = data.get("rules") if isinstance(data, dict) else None
        if not isinstance(entries, dict) or not entries:
            raise Problem(f"{where} has no rules.")
        for key, r in entries.items():
            gaps = [f for f in _NEEDED if not isinstance(r, dict) or r.get(f) in (None, "")]
            if gaps:
                raise Problem(f"Rule '{key}' in {where} has no {', '.join(gaps)}.")
            for f in ("effective_from", "checked_on"):
                if not isinstance(r[f], date):
                    raise Problem(f"Rule '{key}' in {where}: {f} must be a date such as 2026-04-01.")
        self.entries: dict[str, dict[str, Any]] = entries
        self.where = where

    def __getitem__(self, key: str) -> Any:
        if key not in self.entries:
            raise Problem(f"{self.where} has no rule '{key}'.")
        return self.entries[key]["value"]

    def number(self, key: str) -> Decimal:
        """A rule's value as an exact number, 0 or more."""
        value = self[key]
        try:
            n = Decimal(str(value))
        except InvalidOperation as e:
            raise Problem(f"Rule '{key}' in {self.where} must be a number, not {value!r}.") from e
        if isinstance(value, bool) or not n.is_finite() or n < 0:
            raise Problem(f"Rule '{key}' in {self.where} must be 0 or more, not {value!r}.")
        return n

    def started(self, key: str) -> date:
        self[key]
        return self.entries[key]["effective_from"]

    def cite(self) -> list[dict[str, Any]]:
        """What the page and the Excel file list under "Rules used"."""
        return [{"key": k, "name": r["name"], "value": str(r.get("shown") or r["value"]), "basis": r.get("basis", ""),
                 "source": r["source"], "effective_from": r["effective_from"].isoformat(),
                 "checked_on": r["checked_on"].isoformat()} for k, r in self.entries.items()]


def load_rules(check_id: str, data: dict[str, Any] | None = None) -> Rules:
    path = RULES / f"{check_id}.yaml"
    if data is None:
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError) as e:
            raise Problem(f"The rules file rules/{path.name} can't be read: {e}") from e
    return Rules(data, f"rules/{path.name}")
