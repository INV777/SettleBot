"""What a check found, in one shape that the console, the terminal and the Excel file all draw from."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any

GOOD, WARN, BAD, NEUTRAL = "good", "warn", "bad", "neutral"
NOT_ADVICE = "A check to help your accountant. It is not tax or legal advice, and it doesn't approve or pay anything."


def grouped(whole: int) -> str:
    """1234567 as 12,34,567."""
    s = str(abs(whole))
    head, tail = s[:-3], s[-3:]
    pairs = [head[max(0, i - 2):i] for i in range(len(head), 0, -2)][::-1]
    return ("-" if whole < 0 else "") + ",".join([*pairs, tail])


def rupees(paise: int, exact: bool = False) -> str:
    """Paise in words for a person: ₹48,000, or ₹48,000.50 when there are paise (or `exact` asks for them)."""
    whole, part = divmod(abs(paise), 100)
    return f"{'-' if paise < 0 else ''}₹{grouped(whole)}{f'.{part:02d}' if part or exact else ''}"


def day_text(d: date) -> str:
    return f"{d.day} {d:%b %Y}"


def count(n: int, one: str, many: str | None = None) -> str:
    return f"{n} {one if n == 1 else many or one + 's'}"


@dataclass(frozen=True)
class Cell:
    """One value to show. kind: text | money (paise) | number | date. `note` is the small text under it."""
    value: Any
    kind: str = "text"
    note: str = ""
    tone: str = ""

    def text(self) -> str:
        if self.value is None or self.value == "":
            return "–"
        if self.kind == "money":
            return rupees(self.value, exact=True)
        return day_text(self.value) if self.kind == "date" else str(self.value)

    def to_dict(self) -> dict[str, Any]:
        value = self.value.isoformat() if isinstance(self.value, date) else self.value
        return {"value": value, "kind": self.kind, "note": self.note, "tone": self.tone}


def money(paise: int | None, note: str = "", tone: str = "") -> Cell:
    return Cell(paise, "money", note, tone)


def day(d: date | None, note: str = "", tone: str = "") -> Cell:
    return Cell(d, "date", note, tone)


def cell(value: Any) -> Cell:
    return value if isinstance(value, Cell) else Cell(value)


@dataclass
class Grid:
    """A plain table: columns are (heading, kind)."""
    title: str
    columns: list[tuple[str, str]]
    rows: list[list[Any]]
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"title": self.title, "note": self.note, "columns": [{"label": c, "kind": k} for c, k in self.columns],
                "rows": [[cell(v).to_dict() for v in r] for r in self.rows]}


@dataclass
class Group:
    """Where lines ended up: a part of the bar at the top, and a filter for the lines. `paise` is its share of the bar,
    or None when it has no amount. `beside` shows the amount next to the bar instead of in it: it isn't part of the total."""
    key: str
    label: str
    tone: str
    paise: int | None = None
    beside: bool = False
    icon: str = ""                  # for its lines' verdicts, when the tone's usual sign says the wrong thing


@dataclass
class Line:
    group: str
    cells: list[Any]
    stamp: str                      # the verdict in a word or two
    stamp_note: str = ""
    why: list[str] = field(default_factory=list)
    next: str = ""                  # what a person does about it
    compare: Grid | None = None     # the papers side by side
    facts: list[tuple[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {"group": self.group, "cells": [cell(c).to_dict() for c in self.cells], "stamp": self.stamp,
                "stamp_note": self.stamp_note, "why": self.why, "next": self.next,
                "compare": self.compare.to_dict() if self.compare else None,
                "facts": [[k, cell(v).to_dict()] for k, v in self.facts]}


@dataclass
class Bar:
    label: str
    paise: int
    tone: str = NEUTRAL
    note: str = ""


@dataclass
class Bars:
    """Amounts side by side, such as what falls due each week."""
    title: str
    bars: list[Bar]
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"title": self.title, "note": self.note, "bars": [vars(b) for b in self.bars]}


@dataclass
class Letter:
    """A message a person can copy and send. SettleBot never sends it."""
    to: str
    subject: str
    body: str


@dataclass
class Result:
    headline: str
    summary: str
    groups: list[Group]
    columns: list[tuple[str, str]]          # the lines' columns, (heading, kind); the verdict is added after them
    lines: list[Line]
    lines_title: str = "Lines"
    tone: str = NEUTRAL                     # of the first amount in the headline
    bars: Bars | None = None
    grids: list[Grid] = field(default_factory=list)
    letters: list[Letter] = field(default_factory=list)
    not_checked: list[str] = field(default_factory=list)   # what this check could not or does not look at
    rules: list[dict[str, Any]] = field(default_factory=list)
    disclaimer: str = NOT_ADVICE
    # filled in by run_check
    check: str = ""
    title: str = ""
    sample: bool = False
    as_of: date | None = None

    def counts(self) -> dict[str, int]:
        out = {g.key: 0 for g in self.groups}
        for ln in self.lines:
            out[ln.group] += 1       # a line in a group that isn't listed is a bug: fail, don't hide it
        return out

    def to_dict(self) -> dict[str, Any]:
        n = self.counts()
        return {"check": self.check, "title": self.title, "sample": self.sample,
                "as_of": self.as_of.isoformat() if self.as_of else None, "headline": self.headline, "tone": self.tone,
                "summary": self.summary, "groups": [{**vars(g), "count": n[g.key]} for g in self.groups],
                "columns": [{"label": c, "kind": k} for c, k in self.columns], "lines_title": self.lines_title,
                "lines": [ln.to_dict() for ln in self.lines], "bars": self.bars.to_dict() if self.bars else None,
                "grids": [g.to_dict() for g in self.grids], "letters": [vars(m) for m in self.letters],
                "not_checked": self.not_checked, "rules": self.rules, "disclaimer": self.disclaimer}
