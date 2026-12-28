"""Workspace directory. This database is separate from verification checkpoints.

A session is an opaque random cookie. Only its digest is stored. Membership and
role are re-read on every request, so removal takes effect on the next request.
Invitations and password links work the same way: the code is shown once and only
its digest is kept.
"""
from __future__ import annotations

import contextlib
import hashlib
import secrets
import threading
import time
from collections import deque
from dataclasses import asdict, dataclass
from typing import Literal

import sqlalchemy as sa
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from fastapi import HTTPException
from pydantic import BaseModel, EmailStr, Field, SecretStr
from sqlalchemy.exc import IntegrityError

schema = sa.MetaData()
orgs = sa.Table("organizations", schema,
    sa.Column("id", sa.String(32), primary_key=True),
    sa.Column("name", sa.String(100), nullable=False))
people = sa.Table("members", schema,
    sa.Column("id", sa.String(32), primary_key=True),
    sa.Column("org", sa.ForeignKey("organizations.id"), nullable=False, index=True),
    sa.Column("email", sa.String(254), nullable=False, unique=True),
    sa.Column("password", sa.Text, nullable=False),
    sa.Column("role", sa.String(16), nullable=False),
    sa.Column("active", sa.Boolean, nullable=False, default=True))
sessions = sa.Table("sessions", schema,
    sa.Column("digest", sa.String(64), primary_key=True),
    sa.Column("member", sa.ForeignKey("members.id"), nullable=False, index=True),
    sa.Column("expires", sa.BigInteger, nullable=False, index=True))
invites = sa.Table("invitations", schema,
    sa.Column("digest", sa.String(64), primary_key=True),
    sa.Column("org", sa.ForeignKey("organizations.id"), nullable=False),
    sa.Column("role", sa.String(16), nullable=False),
    sa.Column("expires", sa.BigInteger, nullable=False))
resets = sa.Table("password_links", schema,
    sa.Column("digest", sa.String(64), primary_key=True),
    sa.Column("member", sa.ForeignKey("members.id"), nullable=False, index=True),
    sa.Column("expires", sa.BigInteger, nullable=False))
events = sa.Table("activity", schema,
    sa.Column("id", sa.Integer, primary_key=True),
    sa.Column("org", sa.ForeignKey("organizations.id"), nullable=False, index=True),
    sa.Column("actor", sa.String(254), nullable=False),
    sa.Column("action", sa.String(120), nullable=False),
    sa.Column("subject", sa.String(254), nullable=False),
    sa.Column("at", sa.BigInteger, nullable=False))

SESSION_SECONDS = 12 * 3600
INVITE_SECONDS = 24 * 3600
RESET_SECONDS = 3600
MAX_INVITES = 50            # unused invitations one workspace may hold at a time
TRY_LIMIT, TRY_SECONDS = 20, 900
OPERATOR = "Server operator"
hash_password = PasswordHasher(time_cost=3, memory_cost=65536, parallelism=2)
# Each hash takes 64 MB, and the server answers up to 40 requests at once. Without this, a burst of sign-ins from many
# addresses could take several gigabytes and end the process along with every running check.
hash_slots = threading.BoundedSemaphore(4)


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def now() -> int:
    return int(time.time())


@contextlib.contextmanager
def hashing():
    if not hash_slots.acquire(timeout=10):
        raise HTTPException(503, "Sign-in is busy. Try again in a few seconds.")
    try:
        yield
    finally:
        hash_slots.release()


def new_hash(password: SecretStr) -> str:
    text = password.get_secret_value()
    if len(text) < 12 or not text.strip():
        raise HTTPException(422, "Use at least 12 characters for your password.")
    with hashing():
        return hash_password.hash(text)


def matches(encoded: str, password: SecretStr) -> bool:
    with hashing(), contextlib.suppress(VerifyMismatchError):
        return hash_password.verify(encoded, password.get_secret_value())
    return False


class Tries:
    """Password attempts per email. The limit per address in BrowserGuard does not stop guesses spread over many
    addresses. An unknown email is counted the same way, so the reply does not reveal who has an account. Existing
    sessions and password links keep working while an email is paused. Lost on a restart, like the other rate limits."""

    def __init__(self, keep: int = 10_000):
        self.keep, self.lock = keep, threading.Lock()
        self.seen: dict[str, deque[float]] = {}

    def start(self, email: str) -> None:
        """Count this attempt before checking it, so parallel guesses cannot slip past the limit."""
        current = time.monotonic()
        with self.lock:
            times = self.seen.pop(email, deque())
            while times and times[0] <= current - TRY_SECONDS:
                times.popleft()
            blocked = len(times) >= TRY_LIMIT
            if not blocked:
                times.append(current)
            self.seen[email] = times            # most recently used last
            while len(self.seen) > self.keep:
                del self.seen[next(iter(self.seen))]
        if blocked:
            raise HTTPException(429, "Too many attempts for this email. Wait 15 minutes or ask for a password link.")

    def clear(self, email: str) -> None:
        with self.lock:
            self.seen.pop(email, None)


@dataclass(frozen=True)
class Member:
    id: str
    org: str
    email: str
    role: str
    name: str

    def public(self):
        return asdict(self)

    def require(self, *roles: str):
        if self.role not in roles:
            raise HTTPException(403, "Your workspace role does not allow this action.")


class Login(BaseModel):
    email: EmailStr
    password: SecretStr = Field(min_length=1, max_length=256)


class Register(Login):
    organization: str = Field(default="", max_length=100, pattern=r"^[^\x00-\x1f\x7f]*$")
    invitation: str = Field(default="", max_length=96)


class Invite(BaseModel):
    role: Literal["reviewer", "analyst", "viewer"]


class Reset(BaseModel):
    code: str = Field(min_length=1, max_length=96)
    password: SecretStr = Field(min_length=1, max_length=256)


class ChangePassword(BaseModel):
    current: SecretStr = Field(min_length=1, max_length=256)
    password: SecretStr = Field(min_length=1, max_length=256)


def audit(db: sa.Connection, org: str, actor: str, action: str, subject: str = ""):
    db.execute(events.insert().values(org=org, actor=actor, action=action, subject=subject, at=now()))


class Accounts:
    def __init__(self, url: str):
        self.engine = sa.create_engine(url, pool_pre_ping=True)
        schema.create_all(self.engine)
        self.dummy = hash_password.hash(secrets.token_urlsafe(32))
        self.tries = Tries()

    def health(self):
        with self.engine.connect() as db:
            db.execute(sa.select(1))

    def record(self, member: Member, action: str, subject: str = ""):
        with self.engine.begin() as db:
            audit(db, member.org, member.email, action, subject)

    def _issue(self, db: sa.Connection, member: str) -> str:
        token = secrets.token_urlsafe(32)
        db.execute(sessions.insert().values(digest=digest(token), member=member, expires=now()+SESSION_SECONDS))
        return token

    def register(self, body: Register, allow_create: bool, *, operator_setup: bool = False):
        email = body.email.lower()
        if not body.invitation:
            if not allow_create:
                raise HTTPException(403, "Use an invitation to join this server.")
            if not body.organization.strip():
                raise HTTPException(422, "Enter your organisation name.")
        encoded = new_hash(body.password)
        try:
            with self.engine.begin() as db:
                if body.invitation:
                    # Atomic consumption also prevents two simultaneous joins with the same link.
                    link = db.execute(invites.delete().where(
                        invites.c.digest == digest(body.invitation), invites.c.expires > now()
                    ).returning(invites.c.org, invites.c.role)).first()
                    if link is None:
                        raise HTTPException(400, "This invitation has expired or was already used.")
                    org, role = link
                else:
                    org, role = secrets.token_hex(16), "owner"
                    db.execute(orgs.insert().values(id=org, name=body.organization.strip()))
                # A removed member may come back. Their old row has no access left, so it takes the new workspace, role
                # and password. An active account never matches, and the insert below then reports the conflict.
                member = db.execute(people.update().where(people.c.email == email, people.c.active.is_(False))
                    .values(org=org, role=role, password=encoded, active=True).returning(people.c.id)).scalar_one_or_none()
                if member is None:
                    member = secrets.token_hex(16)
                    db.execute(people.insert().values(id=member, org=org, email=email, password=encoded, role=role))
                if operator_setup:
                    # The server command hands over a one-use link. There is no browser to sign in here.
                    audit(db, org, OPERATOR, "Created workspace", email)
                    audit(db, org, OPERATOR, "Created password link", email)
                    return self._link(db, member)
                audit(db, org, email, "Joined workspace" if body.invitation else "Created workspace", role)
                return self._issue(db, member)
        except IntegrityError as exc:
            raise HTTPException(409, "Unable to create this account. Try signing in instead.") from exc

    def login(self, body: Login):
        email = body.email.lower()
        self.tries.start(email)
        with self.engine.connect() as db:
            user = db.execute(sa.select(people).where(people.c.email == email, people.c.active.is_(True))).first()
        if matches(user.password if user else self.dummy, body.password) and user:
            with self.engine.begin() as db:
                # Checked again under a lock: the member may have been removed, or the password changed, while the
                # slow comparison ran. Either one ends every session, and this must not add one afterwards. An update
                # that changes nothing takes the lock on both databases. SQLite ignores SELECT ... FOR UPDATE.
                same = db.execute(people.update().where(
                    people.c.id == user.id, people.c.password == user.password, people.c.active.is_(True)
                ).values(active=True).returning(people.c.id)).first()
                if same:
                    self.tries.clear(email)
                    audit(db, user.org, user.email, "Signed in")
                    return self._issue(db, user.id)
        raise HTTPException(401, "Email or password is incorrect.")

    def current(self, token: str) -> Member | None:
        if not token:
            return None
        relation = sessions.join(people).join(orgs, orgs.c.id == people.c.org)
        with self.engine.connect() as db:
            result = db.execute(sa.select(people.c.id, people.c.org, people.c.email, people.c.role, orgs.c.name)
                .select_from(relation).where(sessions.c.digest == digest(token), sessions.c.expires > now(),
                                             people.c.active.is_(True))).first()
        return Member(*result) if result else None

    def logout(self, token: str, member: Member | None):
        with self.engine.begin() as db:
            db.execute(sessions.delete().where(sessions.c.digest == digest(token)))
            if member:
                audit(db, member.org, member.email, "Signed out")

    # ---- passwords ----------------------------------------------------------
    def _set_password(self, db: sa.Connection, person: str, encoded: str, action: str) -> str:
        """Save a password, end every session and unused link of that person, and sign this browser in."""
        row = db.execute(people.update().where(people.c.id == person, people.c.active.is_(True))
            .values(password=encoded).returning(people.c.org, people.c.email)).first()
        if row is None:
            raise HTTPException(400, "This password link has expired or was already used.")
        for table in (sessions, resets):
            db.execute(table.delete().where(table.c.member == person))
        audit(db, row.org, row.email, action)
        self.tries.clear(row.email)
        return self._issue(db, person)

    def change_password(self, member: Member, body: ChangePassword) -> str:
        self.tries.start(member.email)
        with self.engine.connect() as db:
            encoded = db.execute(sa.select(people.c.password).where(people.c.id == member.id)).scalar_one()
        if not matches(encoded, body.current):
            raise HTTPException(400, "Your current password is incorrect.")
        fresh = new_hash(body.password)
        with self.engine.begin() as db:
            return self._set_password(db, member.id, fresh, "Changed password")

    def _link(self, db: sa.Connection, person: str) -> str:
        db.execute(resets.delete().where(resets.c.member == person))  # only the newest link works
        code = secrets.token_urlsafe(32)
        db.execute(resets.insert().values(digest=digest(code), member=person, expires=now()+RESET_SECONDS))
        return "/reset#" + code

    def password_link(self, member: Member, person: str):
        """An owner helps an analyst or a viewer back in. The activity log shows who made the link, because whoever
        opens it can act as that teammate. A reviewer can approve payments, so an owner holding their link could give
        both approvals of a two-person decision. Reviewers and owners go to the server operator (recovery_link)."""
        member.require("owner")
        with self.engine.begin() as db:
            row = db.execute(sa.select(people.c.email, people.c.role).where(
                people.c.id == person, people.c.org == member.org,
                people.c.active.is_(True), people.c.role != "owner")).first()
            if row is None:
                raise HTTPException(404, "No member found.")
            if row.role == "reviewer":
                raise HTTPException(403, "Reviewers approve payments, so their password link comes from whoever runs "
                                         "this server.")
            audit(db, member.org, member.email, "Created password link", row.email)
            return {"url": self._link(db, person), "email": row.email}

    def recovery_link(self, email: str) -> str | None:
        """For settlebot.portal.admin only: no route calls this. The only way back in for an owner or a reviewer."""
        with self.engine.begin() as db:
            row = db.execute(sa.select(people.c.id, people.c.org, people.c.email).where(
                people.c.email == email.strip().lower(), people.c.active.is_(True))).first()
            if row is None:
                return None
            audit(db, row.org, OPERATOR, "Created password link", row.email)
            return self._link(db, row.id)

    def revoke_everything(self) -> int:
        """For settlebot.portal.admin only. End every session and withdraw every unused link, in every workspace."""
        with self.engine.begin() as db:
            affected = db.execute(sa.union(
                sa.select(people.c.org).join(sessions, sessions.c.member == people.c.id),
                sa.select(people.c.org).join(resets, resets.c.member == people.c.id),
                sa.select(invites.c.org))).scalars().all()
            for table in (sessions, invites, resets):
                db.execute(table.delete())
            for org in affected:
                audit(db, org, OPERATOR, "Signed everyone out")
            return len(affected)

    def reset(self, body: Reset) -> str:
        encoded = new_hash(body.password)
        with self.engine.begin() as db:
            person = db.execute(resets.delete().where(
                resets.c.digest == digest(body.code), resets.c.expires > now()
            ).returning(resets.c.member)).scalar_one_or_none()
            return self._set_password(db, person or "", encoded, "Reset password")

    # ---- team ---------------------------------------------------------------
    def team(self, member: Member):
        member.require("owner")
        with self.engine.connect() as db:
            return [dict(r) for r in db.execute(sa.select(people.c.id, people.c.email, people.c.role)
                .where(people.c.org == member.org, people.c.active.is_(True)).order_by(people.c.email)).mappings()]

    def invite(self, member: Member, role: str):
        member.require("owner")
        code = secrets.token_urlsafe(32)
        with self.engine.begin() as db:
            waiting = db.execute(sa.select(sa.func.count()).select_from(invites).where(
                invites.c.org == member.org, invites.c.expires > now())).scalar_one()
            if waiting >= MAX_INVITES:
                raise HTTPException(409, "Too many unused invitations. Withdraw one before creating another.")
            db.execute(invites.insert().values(digest=digest(code), org=member.org, role=role,
                                               expires=now()+INVITE_SECONDS))
            audit(db, member.org, member.email, "Created invitation", role)
        return {"url": "/join#" + code, "role": role}

    def invitations(self, member: Member):
        """Unused invitations. The digest names one for withdrawing and cannot be turned back into its link."""
        member.require("owner")
        with self.engine.connect() as db:
            return [dict(r) for r in db.execute(sa.select(invites.c.digest.label("id"), invites.c.role,
                invites.c.expires).where(invites.c.org == member.org, invites.c.expires > now())
                .order_by(invites.c.expires.desc())).mappings()]

    def withdraw(self, member: Member, key: str):
        member.require("owner")
        with self.engine.begin() as db:
            role = db.execute(invites.delete().where(invites.c.digest == key, invites.c.org == member.org)
                              .returning(invites.c.role)).scalar_one_or_none()
            if not role:
                raise HTTPException(404, "This invitation was already used or withdrawn.")
            audit(db, member.org, member.email, "Withdrew invitation", role)

    def remove(self, member: Member, person: str):
        member.require("owner")
        with self.engine.begin() as db:
            email = db.execute(people.update().where(
                people.c.id == person, people.c.org == member.org,
                people.c.active.is_(True), people.c.role != "owner"
            ).values(active=False).returning(people.c.email)).scalar_one_or_none()
            if not email:
                raise HTTPException(404, "No removable member found.")
            for table in (sessions, resets):
                db.execute(table.delete().where(table.c.member == person))
            audit(db, member.org, member.email, "Removed member", email)

    def history(self, member: Member):
        member.require("owner", "reviewer")
        with self.engine.connect() as db:
            return [dict(row) for row in db.execute(sa.select(events.c.at, events.c.actor, events.c.action,
                events.c.subject).where(events.c.org == member.org).order_by(events.c.id.desc()).limit(200)).mappings()]

    def expire(self):
        with self.engine.begin() as db:
            for table in (sessions, invites, resets):
                db.execute(table.delete().where(table.c.expires <= now()))
