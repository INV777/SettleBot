"""The people who may use the web console, when sign-in is on: their names, roles, passwords and sessions.

Sign-in is on for a state file as soon as someone active is in it (`python main.py people add asha --role admin`), and
off otherwise, as in the public demo. A decision then carries the name of whoever is signed in, so nobody can approve
under another name, and one person can't be the two approvers a large payment needs.

Passwords are kept only as scrypt hashes, and a session only as the hash of its token, so a copy of the state file
signs nobody in. Whoever can write to the state file can still change anything in it, this table included.
"""
from __future__ import annotations

import base64
import getpass
import hashlib
import hmac
import os
import secrets
import sys
import threading
import time
import unicodedata
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any

from .approvals import person
from .store import Store, now_iso

ROLES = ("viewer", "approver", "admin")   # each may do what the ones before it may
MIN_PASSWORD = 12
SESSION_SECONDS = 8 * 3600                # a working day, whether or not the page stays open
TRIES, TRIES_SECONDS = 10, 300            # wrong passwords for one name before it has to wait
SCRYPT = {"n": 2**15, "r": 8, "p": 3}     # OWASP's setting for 32 MB of memory per check

SCHEMA = """
CREATE TABLE IF NOT EXISTS people (
    person TEXT PRIMARY KEY,           -- approvals.person(name): Asha, asha and " ASHA " are one
    name TEXT NOT NULL,                -- as shown, and as recorded with decisions
    role TEXT NOT NULL,
    password TEXT NOT NULL,            -- scrypt$n$r$p$salt$hash
    active INTEGER NOT NULL DEFAULT 1,
    added_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    token_sha TEXT PRIMARY KEY,
    person TEXT NOT NULL,
    expires_at REAL NOT NULL
);
"""


class PeopleError(ValueError):
    """Something the person can put right. The message is shown to them."""


@dataclass(frozen=True)
class Person:
    name: str
    role: str

    def may(self, role: str) -> bool:
        return ROLES.index(self.role) >= ROLES.index(role)


# ---- passwords ------------------------------------------------------------------------------------------
_hashing = threading.Lock()   # each check takes 32 MB, so many at once can't fill the memory


def _scrypt(password: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    with _hashing:
        return hashlib.scrypt(unicodedata.normalize("NFKC", password).encode(), salt=salt, n=n, r=r, p=p,
                              maxmem=256 * n * r, dklen=32)


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    b64 = lambda b: base64.b64encode(b).decode()  # noqa: E731
    return "$".join(["scrypt", *(str(v) for v in SCRYPT.values()), b64(salt), b64(_scrypt(password, salt, **SCRYPT))])


def password_matches(password: str, kept: str) -> bool:
    _, n, r, p, salt, want = kept.split("$")
    return hmac.compare_digest(_scrypt(password, base64.b64decode(salt), int(n), int(r), int(p)), base64.b64decode(want))


def check_new_password(password: str, name: str) -> None:
    if len(password) < MIN_PASSWORD:
        raise PeopleError(f"A password needs at least {MIN_PASSWORD} characters. A few unrelated words work well.")
    if person(name) in person(password) or len(set(password)) < 5:
        raise PeopleError("That password is too easy to guess. Leave the name out and use a few unrelated words.")


# ---- people -----------------------------------------------------------------------------------------------
class People:
    def __init__(self, store: Store):
        self.store = store
        store.conn.executescript(SCHEMA)

    def sign_in_on(self) -> bool:
        return self.store.one("SELECT 1 FROM people WHERE active=1 LIMIT 1") is not None

    def all(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self.store.q("SELECT name, role, active, added_at FROM people ORDER BY person")]

    def _row(self, name: str) -> dict[str, Any]:
        row = self.store.one("SELECT * FROM people WHERE person=?", (person(name),))
        if row is None:
            raise PeopleError(f"There is nobody called '{name}'. See: python main.py people list")
        return dict(row)

    def add(self, name: str, role: str, password: str) -> None:
        name = " ".join(name.split())
        if not person(name) or len(name) > 60:
            raise PeopleError("A name needs 1 to 60 characters.")
        if role not in ROLES:
            raise PeopleError(f"The role must be one of {', '.join(ROLES)}.")
        if role != "admin" and not self.sign_in_on():
            raise PeopleError("Add an admin first: whoever is added first turns sign-in on, and only an admin can do everything.")
        check_new_password(password, name)
        kept = hash_password(password)
        with self.store.tx() as c:
            if not c.execute("INSERT OR IGNORE INTO people (person, name, role, password, added_at) VALUES (?,?,?,?,?)",
                             (person(name), name, role, kept, now_iso())).rowcount:
                raise PeopleError(f"'{name}' is already there. To change them, use set-role, set-password or enable.")

    def change(self, name: str, *, role: str | None = None, password: str | None = None, active: bool | None = None) -> None:
        """Change someone. It ends their sessions, so a new role or password, or being disabled, counts at once."""
        row = self._row(name)
        if password is not None:
            check_new_password(password, row["name"])
        new = {"role": role or row["role"], "password": hash_password(password) if password is not None else row["password"],
               "active": int(row["active"] if active is None else active)}
        with self.store.tx() as c:
            admins = {r[0] for r in c.execute("SELECT person FROM people WHERE active=1 AND role='admin'")}
            others = c.execute("SELECT 1 FROM people WHERE active=1 AND person<>?", (row["person"],)).fetchone()
            if others and admins == {row["person"]} and not (new["active"] and new["role"] == "admin"):
                raise PeopleError(f"{row['name']} is the only admin. Make someone else an admin first.")
            if not others and new["active"] and new["role"] != "admin":
                raise PeopleError(f"{row['name']} would be the only one left, so they must be an admin.")
            c.execute("UPDATE people SET role=:role, password=:password, active=:active WHERE person=:person",
                      {**new, "person": row["person"]})
            c.execute("DELETE FROM sessions WHERE person=?", (row["person"],))

    # ---- sessions ---------------------------------------------------------------------------------------
    def sign_in(self, name: str, password: str) -> str | None:
        """A new session's token, or None. Takes as long for an unknown name as for a wrong password."""
        row = self.store.one("SELECT * FROM people WHERE person=? AND active=1", (person(name),))
        ok = password_matches(password, row["password"] if row else _nobody())
        if row is None or not ok:
            return None
        token = secrets.token_urlsafe(32)
        with self.store.tx() as c:
            c.execute("DELETE FROM sessions WHERE expires_at < ?", (time.time(),))
            c.execute("INSERT INTO sessions (token_sha, person, expires_at) VALUES (?,?,?)",
                      (_sha(token), row["person"], time.time() + SESSION_SECONDS))
        return token

    def who(self, token: str | None) -> Person | None:
        """Whose session this is, with the role they have now."""
        row = self.store.one("SELECT p.name, p.role FROM sessions s JOIN people p ON p.person = s.person WHERE s.token_sha=? "
                             "AND s.expires_at > ? AND p.active=1", (_sha(token), time.time())) if token else None
        return Person(row["name"], row["role"]) if row else None

    def sign_out(self, token: str) -> None:
        with self.store.tx() as c:
            c.execute("DELETE FROM sessions WHERE token_sha=?", (_sha(token),))


def _sha(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@cache
def _nobody() -> str:
    return hash_password(secrets.token_urlsafe())


class Tries:
    """Slows down guessing. Counted per name and in memory: a restart forgets it, and 10 wrong tries make a name wait."""

    def __init__(self) -> None:
        self.failed: dict[str, list[float]] = {}
        self.lock = threading.Lock()

    def must_wait(self, name: str) -> bool:
        """False starts a try, counted as wrong until `right` says otherwise: checking a password takes a moment, and many
        sent at once would all get in before the first was counted."""
        with self.lock:
            now = time.monotonic()
            self.failed = {k: kept for k, v in self.failed.items() if (kept := [t for t in v if now - t < TRIES_SECONDS])}
            tried = self.failed.setdefault(person(name)[:60], [])
            if len(tried) >= TRIES:
                return True
            tried.append(now)
            return False

    def right(self, name: str) -> None:
        with self.lock:
            if tried := self.failed.get(person(name)[:60]):
                tried.pop()


# ---- python main.py people ... ------------------------------------------------------------------------------
def console_db(data_dir: str | None) -> Path:
    """The console's state file, found as the console finds it."""
    root = Path(__file__).resolve().parents[1]
    return Path(data_dir or os.environ.get("SETTLEBOT_DATA_DIR") or root / "console_data") / "console.db"


def add_commands(sub: Any) -> None:
    p = sub.add_parser("people", help="who may use the web console; adding the first person turns sign-in on")
    p.add_argument("do", choices=["list", "add", "set-role", "set-password", "disable", "enable"])
    p.add_argument("name", nargs="?")
    p.add_argument("--role", choices=ROLES)
    p.add_argument("--data-dir", default=None, help="the console's folder (default: console_data/)")


def _ask_password(name: str) -> str:
    first = getpass.getpass(f"New password for {name} (at least {MIN_PASSWORD} characters): ")
    if getpass.getpass("The same again: ") != first:
        raise PeopleError("The two passwords differ. Nothing was changed.")
    return first


def command(args: Any) -> int:
    people = People(Store(console_db(args.data_dir)))
    was_on = people.sign_in_on()
    try:
        if args.do != "list" and not args.name:
            raise PeopleError(f"Say who: python main.py people {args.do} NAME")
        if args.do in ("add", "set-role") and not args.role:
            raise PeopleError(f"Say what they may do: --role {', '.join(ROLES)}")
        if args.do == "add":
            people.add(args.name, args.role, _ask_password(args.name))
        elif args.do == "set-role":
            people.change(args.name, role=args.role)
        elif args.do == "set-password":
            people.change(args.name, password=_ask_password(people._row(args.name)["name"]))
        elif args.do in ("disable", "enable"):
            people.change(args.name, active=args.do == "enable")
    except (PeopleError, EOFError) as e:
        print(f"error: {e or 'no password was given'}", file=sys.stderr)
        return 4
    for p in people.all():
        print(f"{p['name']:<30} {p['role']:<9} {'' if p['active'] else 'disabled'}".rstrip())
    now_on = people.sign_in_on()
    if now_on != was_on or args.do == "list":
        print(f"Sign-in is {'on' if now_on else 'off'} for {console_db(args.data_dir)}: "
              + ("the console asks for a name and password." if now_on else
                 "anyone who can open the console can approve, under any name."))
    return 0
