"""Checks a person runs on their own files, beside the runs that verify and pay.

A check reads the files it asks for, compares them and says what to look at, with the rupees. It never holds, approves,
posts or pays anything, and nothing it reads is stored. Rates and limits live in rules/<check>.yaml with their sources.

Every module in this folder that defines CHECK is one check. It then has a page in the console (#/checks/<id>), a
command (python main.py check <id>) and an Excel download, with nothing else to register.
"""
from __future__ import annotations

import importlib
import pkgutil
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from .files import Problem, Upload
from .rules import Rules, load_rules
from .view import Result

ROOT = Path(__file__).resolve().parents[2]
SAMPLES = ROOT / "data" / "check_samples"
_BASE = {"files", "rules", "view", "cli", "web", "workbook"}   # what every check shares; anything else here is a check


@dataclass(frozen=True)
class FileInput:
    """One file a check reads. `sample` is its invented example, in data/check_samples/<check id>/."""
    key: str
    label: str
    about: str
    sample: str
    required: bool = True


@dataclass(frozen=True)
class Check:
    id: str
    title: str
    about: str                    # one line, for the list of checks
    icon: str                     # a name in ICONS (web/static/checks.js)
    files: tuple[FileInput, ...]
    run: Callable[[dict[str, Upload], Rules, date], Result]
    sample_as_of: date            # the day the samples are read as of, so they always tell the same story
    order: int = 100

    def samples(self) -> dict[str, Upload]:
        out = {}
        for f in self.files:
            path = SAMPLES / self.id / f.sample
            out[f.key] = Upload(path.name, path.read_bytes())
        return out


def all_checks() -> dict[str, Check]:
    found = []
    for m in pkgutil.iter_modules(__path__):
        if m.name not in _BASE:
            check = getattr(importlib.import_module(f"{__name__}.{m.name}"), "CHECK", None)
            if check is not None:
                found.append(check)
    return {c.id: c for c in sorted(found, key=lambda c: (c.order, c.id))}


def run_check(check: Check, uploads: dict[str, Upload] | None, as_of: date | None = None,
              rules: dict[str, Any] | None = None) -> Result:
    """Run one check on files, or on its samples when there are none. Raises Problem, in words for the person."""
    sample = uploads is None
    given = check.samples() if uploads is None else uploads
    unknown = sorted(given.keys() - {f.key for f in check.files})
    if unknown:
        raise Problem(f"This check has no file called '{unknown[0]}'.")
    missing = [f.label for f in check.files if f.required and f.key not in given]
    if missing:
        raise Problem(f"Still needed: {', '.join(missing)}.")
    day = as_of or (check.sample_as_of if sample else date.today())
    used = load_rules(check.id, rules)
    result = check.run(given, used, day)
    result.rules = used.cite()
    result.check, result.title, result.sample, result.as_of = check.id, check.title, sample, day
    return result
