"""Operator commands for one SettleBot data folder. Run them on the server. No web page can reach them.

  python -m settlebot.portal.admin check                  look over every database and team folder, changing nothing
  python -m settlebot.portal.admin create-workspace EMAIL NAME  make an owner link with sign-up closed
  python -m settlebot.portal.admin password-link EMAIL    one-hour link for someone locked out, such as an owner or reviewer
  python -m settlebot.portal.admin sign-out-everyone      end every session and unused link, as after a restore

They read SETTLEBOT_HOME and SETTLEBOT_DATABASE_URL, as the site does. `check` prints counts and workspace IDs, never
names, emails or amounts, so its output can go in a release or restore record. It exits with 1 when it finds a problem.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import secrets
import sqlite3
import sys
from pathlib import Path

import sqlalchemy as sa
from fastapi import HTTPException
from pydantic import SecretStr, ValidationError
from sqlalchemy.exc import SQLAlchemyError

from ..vendors import load_vendor_master
from ..web.workers import Paths, Workers
from .accounts import Accounts, Register, orgs, people, schema
from .server import directory_url
from .spaces import SAFE_ID


@contextlib.contextmanager
def reading(path: Path):
    """Open an existing SQLite file without being able to change it. A missing file is an error, not a new one."""
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=30)
    try:
        # Closing the last connection would otherwise fold the -wal file into the database.
        db.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
        yield db
    finally:
        db.close()


def check_team(folder: Path) -> tuple[dict[str, int], list[str]]:
    """Counts and problems for one team folder."""
    paths, found = Paths(folder), {"runs": 0, "payments": 0}
    problems = []
    if (folder / "vendors.json").exists():
        try:
            load_vendor_master({"vendor_master": str(folder / "vendors.json")})
        except (OSError, ValueError, KeyError, TypeError):
            problems.append("the vendor list cannot be read")
    if not paths.db.exists():
        if paths.meta.is_dir() and any(paths.meta.glob("*.json")):
            problems.append("there are runs but no checkpoint database")
        return found, problems
    try:
        with reading(paths.db) as db:
            if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                return found, [*problems, "the checkpoint database is damaged"]
            stored = {r[0] for r in db.execute("SELECT run_id FROM runs")}
            paid = {r[0]: r[1] for r in db.execute(
                "SELECT receipt, provider_id FROM payments WHERE status='CREATED' AND provider='fake'")}
    except sqlite3.Error:
        return found, [*problems, "the checkpoint database cannot be read"]
    found.update(runs=len(stored), payments=len(paid))
    workers = Workers(paths, folder / "team.yaml", keyless=True)
    listed = {}
    for path in paths.meta.glob("*.json"):
        try:
            listed[path.stem] = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            problems.append(f"the details of run {path.stem} cannot be read")
    problems += [f"run {r} has checkpoints but no details, so no page lists it" for r in sorted(stored - set(listed))
                 if not (paths.meta / f"{r}.json").exists()]
    for r, meta in sorted(listed.items()):
        lines = workers.input_path(meta)
        # Inside this folder only: on a machine that still has the original, its copy must not hide a missing file.
        if lines.parent != paths.uploads or not lines.is_file():
            problems.append(f"the lines given to run {r} are missing, so it cannot be resumed or settled")
    if paid:
        try:
            with reading(paths.provider_db) as db:
                orders = {r[0]: r[1] for r in db.execute("SELECT receipt, id FROM orders")}
        except sqlite3.Error:
            orders = {}
        lost = sum(orders.get(receipt) != order for receipt, order in paid.items())
        if lost:
            problems.append(f"{lost} recorded payment(s) have no matching receipt at the simulated provider")
    return found, problems


def check(home: Path, url: str) -> tuple[list[str], list[str]]:
    """(what was looked at, problems). Nothing is created, repaired or migrated."""
    lines, problems = [], []
    key = home / ".cookie-key"
    if not key.is_file() or not re.fullmatch(r"[0-9a-f]{64}", key.read_text(encoding="ascii", errors="replace").strip()):
        problems.append("The guest cookie key is missing or damaged. The site will make a new one at its next start.")
    known: set[str] | None = None
    target = sa.engine.make_url(url)
    if target.get_backend_name() == "sqlite" and not Path(target.database or "").is_file():
        problems.append("The directory of people is missing.")
    else:
        engine = sa.create_engine(url)
        try:
            missing = sorted(set(schema.tables) - set(sa.inspect(engine).get_table_names()))
            if missing:
                lines.append(f"Directory tables to be created at the next start: {', '.join(missing)}")
            with engine.connect() as db:
                known = set(db.execute(sa.select(orgs.c.id)).scalars())
                members = db.execute(sa.select(people.c.org, people.c.role).where(people.c.active.is_(True))).all()
            lines.append(f"Directory: {len(known)} workspace(s), {len(members)} active member(s)")
            for org in sorted(known - {m.org for m in members if m.role == "owner"}):
                problems.append(f"Workspace {org} has no active owner.")
        except SQLAlchemyError as e:
            # The class only: the message can hold the connection's address and user.
            problems.append(f"The directory of people cannot be read ({type(e).__name__}).")
        finally:
            engine.dispose()
    totals = {"folders": 0, "runs": 0, "payments": 0}
    team = home / "team"
    for folder in sorted(team.iterdir()) if team.is_dir() else []:
        if not folder.is_dir():
            continue
        if not SAFE_ID.fullmatch(folder.name):
            problems.append("The team folder holds an entry that is not a workspace.")
            continue
        found, wrong = check_team(folder)
        totals["folders"] += 1
        for name, n in found.items():
            totals[name] += n
        if known is not None and folder.name not in known:
            wrong.append("no workspace in the directory matches it, so the two parts may come from different backups")
        problems += [f"Team folder {folder.name}: {w}." for w in wrong]
    lines.append("Team folders: {folders} checked, {runs} run(s), {payments} simulated payment(s)".format(**totals))
    return lines, problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m settlebot.portal.admin", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check", help="look over the data folder and the directory")
    create = commands.add_parser("create-workspace", help="create a workspace and print a one-hour owner link")
    create.add_argument("email")
    create.add_argument("organization")
    link = commands.add_parser("password-link", help="make a one-hour password link")
    link.add_argument("email")
    commands.add_parser("sign-out-everyone", help="end every session, invitation and password link")
    args = parser.parse_args(argv)
    home = Path(os.getenv("SETTLEBOT_HOME", "portal_data")).resolve()
    if not home.is_dir():
        print(f"There is no data folder at {home}. Set SETTLEBOT_HOME.", file=sys.stderr)
        return 1
    url = directory_url(home)
    if args.command == "check":
        lines, problems = check(home, url)
        print("\n".join(lines + [f"PROBLEM {p}" for p in problems] + ([] if problems else ["No problems found."])))
        return 1 if problems else 0
    accounts = Accounts(url)
    try:
        if args.command == "sign-out-everyone":
            print(f"Every session and unused link was ended, in {accounts.revoke_everything()} workspace(s).")
            return 0
        if args.command == "create-workspace":
            try:
                owner = Register(email=args.email, organization=args.organization,
                                 password=SecretStr(secrets.token_urlsafe(32)))
                path = accounts.register(owner, allow_create=True, operator_setup=True)
            except ValidationError:
                print("Check the owner email and workspace name (up to 100 characters).", file=sys.stderr)
                return 1
            except HTTPException as exc:
                print(exc.detail, file=sys.stderr)
                return 1
        else:
            path = accounts.recovery_link(args.email)
    finally:
        accounts.engine.dispose()
    if path is None:
        print("No active member has that email.", file=sys.stderr)
        return 1
    print(os.getenv("PUBLIC_ORIGIN", "").rstrip("/") + path)
    print("It works once, for one hour. Confirm who is asking first, then share it privately.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
