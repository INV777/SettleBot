"""python main.py check: run one check on files from the terminal."""
from __future__ import annotations

import argparse
import json
import sys
import textwrap
from datetime import date
from pathlib import Path

from . import Check, all_checks, run_check
from .files import Problem, Upload
from .view import Result, cell, rupees
from .workbook import workbook

WIDTH = 110


def main(argv: list[str]) -> int:
    checks = all_checks()
    ap = argparse.ArgumentParser(prog="settlebot check", description="Check your own files. Nothing is approved, "
                                 "posted, paid or stored. With no check named, lists them.")
    sub = ap.add_subparsers(dest="check", metavar="CHECK")
    for c in checks.values():
        p = sub.add_parser(c.id, help=c.title, description=c.about)
        for f in c.files:
            p.add_argument(f"--{f.key}", metavar="FILE", help=f"{f.label}{'' if f.required else ' (optional)'}: {f.about}")
        p.add_argument("--sample", action="store_true", help="use the invented sample files")
        p.add_argument("--as-of", type=date.fromisoformat, metavar="YYYY-MM-DD", help="count days up to this date (today)")
        p.add_argument("--excel", metavar="FILE", help="also write the result to this .xlsx file")
        p.add_argument("--json", action="store_true", help="print the whole result as JSON instead")
        p.add_argument("--details", action="store_true", help="say why, and what to do next, under every line")
    args = ap.parse_args(argv)
    if not args.check:
        for c in checks.values():
            print(f"{c.id:<12} {c.title}\n{'':<12} {c.about}")
        print("\nTry one on its invented sample files: python main.py check " + (next(iter(checks), "CHECK")) + " --sample")
        return 0
    check = checks[args.check]
    paths = {f.key: getattr(args, f.key) for f in check.files if getattr(args, f.key)}
    if bool(paths) == args.sample:
        print("error: give either --sample or your own files: " + " ".join(
            f"--{f.key} FILE" if f.required else f"[--{f.key} FILE]" for f in check.files), file=sys.stderr)
        return 2
    try:
        uploads = None if args.sample else {k: Upload(Path(p).name, Path(p).read_bytes()) for k, p in paths.items()}
        res = run_check(check, uploads, args.as_of)
    except (Problem, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    print(json.dumps(res.to_dict(), indent=2, ensure_ascii=False, default=str) if args.json
          else "\n".join(as_text(check, res, args.details)))
    if args.excel:
        try:
            Path(args.excel).write_bytes(workbook(res))
        except OSError as e:
            print(f"error: can't write {args.excel}: {e.strerror}. If it is open in Excel, close it first.", file=sys.stderr)
            return 2
        print(f"excel: {args.excel}", file=sys.stderr if args.json else sys.stdout)
    return 0


def _wrap(text: str, indent: str = "") -> list[str]:
    return textwrap.wrap(text, WIDTH, initial_indent=indent, subsequent_indent=indent) or [""]


def _table(headings: list[tuple[str, str]], rows: list[list[str]]) -> list[str]:
    widths = [min(34, max(len(h), *(len(r[i]) for r in rows))) if rows else len(h) for i, (h, _) in enumerate(headings)]

    def line(values: list[str]) -> str:
        return "  ".join(v[:w].rjust(w) if k in ("money", "number") else v[:w].ljust(w)
                         for v, w, (_, k) in zip(values, widths, headings, strict=True)).rstrip()
    return [line([h for h, _ in headings]), *(line(r) for r in rows)]


def as_text(check: Check, res: Result, details: bool = False) -> list[str]:
    out = ["", check.title + (" (invented sample data)" if res.sample else "")]
    out += [*_wrap(res.headline), *_wrap(res.summary), "-" * WIDTH]
    n = res.counts()
    out += [f"{g.label:<44} {n[g.key]:>4}  {rupees(g.paise, exact=True) if g.paise is not None else '':>18}"
            for g in res.groups if n[g.key]]
    out += ["", res.lines_title]
    heads = [*res.columns, ("Result", "text")]
    if not details:
        out += _table(heads, [[*(cell(c).text() for c in ln.cells), f"{ln.stamp}{': ' + ln.stamp_note if ln.stamp_note else ''}"]
                              for ln in res.lines])
    else:
        for ln in res.lines:
            out += _table(heads, [[*(cell(c).text() for c in ln.cells), ln.stamp]])[1:]
            for w in [*ln.why, *([f"Next: {ln.next}"] if ln.next else [])]:
                out += _wrap(w, "    ")
    if res.bars:
        out += ["", res.bars.title, *(f"{b.label:<24} {rupees(b.paise, exact=True):>18}  {b.note}" for b in res.bars.bars)]
    for g in res.grids:
        out += ["", g.title, *_table(g.columns, [[cell(v).text() for v in r] for r in g.rows])]
        out += _wrap(g.note) if g.note else []
    if res.letters:
        out += ["", f"{len(res.letters)} message(s) ready to send, in the console and the Excel file (--excel)."]
    if res.not_checked:
        out += ["", "Not checked"] + [x for t in res.not_checked for x in _wrap("- " + t)]
    out += ["", "Rules used"]
    out += [f"- {r['name']}: {r['value']} (from {r['effective_from']}, last checked {r['checked_on']})\n  {r['source']}"
            for r in res.rules]
    return [*out, "-" * WIDTH, res.disclaimer]
