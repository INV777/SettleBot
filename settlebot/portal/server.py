"""Build the first-party site. No external identity or payment service required."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import secrets
from pathlib import Path
from typing import Annotated
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi import Path as UrlPart
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from itsdangerous import URLSafeTimedSerializer
from starlette.middleware.trustedhost import TrustedHostMiddleware

from ..web.app import STATIC
from ..web.workers import ROOT
from .accounts import SESSION_SECONDS, Accounts, ChangePassword, Invite, Login, Member, Register, Reset
from .gateway import BrowserGuard, Gateway, guest_id
from .spaces import TTL, Spaces, Vendor, save

SITE = ROOT / "site"
logger = logging.getLogger("uvicorn.error")
PersonId = Annotated[str, UrlPart(pattern=r"^[0-9a-f]{32}$")]
InviteId = Annotated[str, UrlPart(pattern=r"^[0-9a-f]{64}$")]


def directory_url(directory: Path, url: str | None = None) -> str:
    """The database of people: PostgreSQL when hosted, else a file in the data folder. Shared with admin.py."""
    return url or os.getenv("SETTLEBOT_DATABASE_URL") or f"sqlite:///{(directory/'directory.db').as_posix()}"


def cookie_secret(path: Path) -> str:
    """The guest cookie key, created on first start. A crash or a bad copy can leave an empty file, and an empty key
    would let anyone sign a guest cookie, so a damaged one is replaced. Only guest sessions are lost."""
    key = path.read_text(encoding="ascii", errors="replace").strip() if path.exists() else ""
    if not re.fullmatch(r"[0-9a-f]{64}", key):
        if path.exists():
            logger.warning("The guest cookie key was damaged and has been replaced. Guest sessions start again.")
        key = secrets.token_hex(32)
        save(path, key)
        path.chmod(0o600)
    return key


def create_site(data_dir: Path | None = None, database_url: str | None = None,
                origin: str | None = None, allow_create: bool | None = None) -> FastAPI:
    directory = Path(data_dir or os.getenv("SETTLEBOT_HOME", "portal_data")).resolve()
    directory.mkdir(exist_ok=True, parents=True)
    origin = (origin or os.getenv("PUBLIC_ORIGIN", "")).rstrip("/")
    host = urlsplit(origin)
    if origin and (host.scheme not in ("https", "http") or not host.hostname or host.path or host.query
                   or host.fragment or host.username):
        raise ValueError("PUBLIC_ORIGIN must be a complete origin without a path.")
    if origin and host.scheme != "https" and host.hostname not in ("localhost", "127.0.0.1"):
        raise ValueError("Public sites require an HTTPS origin.")
    secure = host.scheme == "https"
    if allow_create is None:
        allow_create = os.getenv("ALLOW_SIGNUP", "0" if secure else "1") == "1"
    database_url = directory_url(directory, database_url)
    if secure and not database_url.startswith("postgresql+psycopg://"):
        raise ValueError("Hosted workspaces require PostgreSQL. Set SETTLEBOT_DATABASE_URL before publishing.")
    accounts = Accounts(database_url)
    signer = URLSafeTimedSerializer(cookie_secret(directory / ".cookie-key"), salt="settlebot-demo")
    spaces = Spaces(directory)

    async def sweep():
        while True:
            try:
                async with spaces.lock:
                    await run_in_threadpool(spaces.retire)
                # Deleting many files takes a while, and nobody can reach a retired folder, so requests carry on.
                await run_in_threadpool(spaces.delete_retired)
                await run_in_threadpool(accounts.expire)
            except Exception:
                logger.exception("Workspace cleanup failed")
            await asyncio.sleep(60)

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        janitor = asyncio.create_task(sweep())
        try:
            yield
        finally:
            janitor.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await janitor
            spaces.shutdown()
            accounts.engine.dispose()

    site = FastAPI(title="SettleBot", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    site.state.directory, site.state.spaces = accounts, spaces
    site.add_middleware(BrowserGuard, origin=origin or None)
    site.add_middleware(TrustedHostMiddleware, allowed_hosts=[host.hostname] if host.hostname else
                        ["localhost", "127.0.0.1", "testserver"], www_redirect=False)

    @site.exception_handler(RequestValidationError)
    async def invalid(request, error):
        # Never echo credentials or one-time invitation secrets in a validation error.
        return JSONResponse({"detail": "Check the submitted fields and try again."}, status_code=422)

    def current(request: Request) -> Member | None:
        return accounts.current(request.cookies.get("sb_session", ""))

    active_member = Depends(current)

    def signed_in(member: Member | None = active_member) -> Member:
        if member is None:
            raise HTTPException(401, "Sign in to open this workspace.")
        return member

    required_member = Depends(signed_in)

    def page_with_demo(request: Request, path: Path):
        response = FileResponse(path)
        if not guest_id(request, signer):
            response.set_cookie("sb_demo", signer.dumps(secrets.token_hex(16)), max_age=TTL,
                                httponly=True, secure=secure, samesite="lax")
        return response

    @site.get("/")
    def home(request: Request):
        return page_with_demo(request, SITE / "index.html")

    @site.get("/demo")
    @site.get("/demo/")
    def demo(request: Request):
        return page_with_demo(request, STATIC / "index.html")

    @site.get("/demo/challenge")
    @site.get("/demo/challenge/")
    def challenge():
        """A simulation that runs in the browser. It needs no guest workspace, so it makes no guest cookie."""
        return FileResponse(SITE / "challenge.html")

    @site.get("/docs")
    def docs():
        return FileResponse(SITE / "guide.html")

    @site.get("/tour.mp4")
    def tour():
        return FileResponse(ROOT / "docs" / "media" / "settlebot-film.mp4", media_type="video/mp4")

    @site.get("/tour.vtt")
    def captions():
        return FileResponse(ROOT / "docs" / "media" / "settlebot-film.vtt", media_type="text/vtt")

    @site.get("/login")
    @site.get("/join")
    @site.get("/reset")
    def login_page():
        return FileResponse(SITE / "account.html")

    @site.get("/app")
    @site.get("/app/")
    @site.get("/app/checks")
    def workspace(request: Request, member: Member | None = active_member):
        if not member:
            return RedirectResponse("/login", 303)
        return FileResponse(STATIC / "index.html" if request.url.path == "/app/checks" else SITE / "account.html")

    @site.get("/auth/me")
    def me(member: Member | None = active_member):
        return {"user": member.public() if member else None, "signup": allow_create}

    def attach(response: Response, token: str):
        response.set_cookie("sb_session", token, httponly=True, samesite="lax",
                            secure=secure, max_age=SESSION_SECONDS)
        return {"ok": True}

    @site.post("/auth/register", status_code=201)
    def register(body: Register, response: Response):
        return attach(response, accounts.register(body, bool(allow_create)))

    @site.post("/auth/login")
    def login(body: Login, response: Response):
        return attach(response, accounts.login(body))

    @site.post("/auth/logout")
    def logout(request: Request, response: Response, member: Member | None = active_member):
        accounts.logout(request.cookies.get("sb_session", ""), member)
        response.delete_cookie("sb_session", secure=secure, httponly=True, samesite="lax")
        return {"ok": True}

    @site.post("/auth/reset")
    def reset(body: Reset, response: Response):
        return attach(response, accounts.reset(body))

    @site.post("/auth/password")
    def change_password(body: ChangePassword, response: Response, member: Member = required_member):
        return attach(response, accounts.change_password(member, body))

    @site.get("/team")
    def team(member: Member = required_member):
        return accounts.team(member)

    @site.get("/team/invites")
    def invitations(member: Member = required_member):
        return accounts.invitations(member)

    @site.delete("/team/invites/{key}")
    def withdraw(key: InviteId, member: Member = required_member):
        accounts.withdraw(member, key)
        return {"ok": True}

    @site.post("/team/{person}/password", status_code=201)
    def password_link(person: PersonId, member: Member = required_member):
        return accounts.password_link(member, person)

    @site.post("/team/invite", status_code=201)
    def invite(body: Invite, member: Member = required_member):
        return accounts.invite(member, body.role)

    @site.delete("/team/{person}")
    def remove(person: PersonId, member: Member = required_member):
        accounts.remove(member, person)
        return {"ok": True}

    @site.get("/activity")
    def activity(member: Member = required_member):
        return accounts.history(member)

    @site.get("/vendors")
    async def vendors(member: Member = required_member):
        async with spaces.lock:
            return await run_in_threadpool(spaces.vendor_list, member.org)

    @site.post("/vendors", status_code=201)
    async def add_vendor(body: Vendor, member: Member = required_member):
        member.require("owner")
        async with spaces.lock:
            await run_in_threadpool(spaces.change_vendor, member.org, body.vendor_id, body)
        await run_in_threadpool(accounts.record, member, "Added vendor", body.vendor_id)
        return {"ok": True}

    @site.delete("/vendors/{key}")
    async def remove_vendor(key: str, member: Member = required_member):
        member.require("owner")
        async with spaces.lock:
            await run_in_threadpool(spaces.change_vendor, member.org, key, None)
        await run_in_threadpool(accounts.record, member, "Removed vendor", key)
        return {"ok": True}

    @site.get("/healthz")
    def health():
        accounts.health()
        return {"ok": True}

    site.mount("/assets", StaticFiles(directory=SITE / "assets"), name="visuals")
    site.mount("/static", StaticFiles(directory=STATIC), name="console")
    for section, path in (("demo", "/demo"), ("team", "/app")):
        site.mount(path, Gateway(section, spaces, accounts, signer))
    return site
