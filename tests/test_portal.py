"""Portal integration tests. Real local workers, fictional or recorded data, simulated settlement only."""
from __future__ import annotations

import asyncio
import csv
import hashlib
import io
import json
import os
import re
import secrets
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

fastapi = pytest.importorskip("fastapi")
import sqlalchemy as sa  # noqa: E402
from fastapi.concurrency import run_in_threadpool  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from settlebot import approvals  # noqa: E402
from settlebot.config import load_config  # noqa: E402
from settlebot.portal import accounts, gateway  # noqa: E402
from settlebot.portal.server import create_site  # noqa: E402
from settlebot.portal.spaces import TTL  # noqa: E402
from settlebot.store import Store  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
PASSWORD = "fictional-passphrase-42"
SAMPLE_CSV = "statement_drcr_semicolon.csv"
VENDOR = {"vendor_id": "FICT-01", "name": "Fictional Freight", "domain": "fictional.example",
          "account": "123456789012", "ifsc": "FICT0000001"}
PAY_LINE_1 = {"line": 1, "action": "PAY", "approve": True, "approver": "Someone Else"}


@dataclass
class Portal:
    site: Any
    loop: Any

    def browser(self, guarded: bool = True) -> TestClient:
        """A separate cookie jar on the site's own event loop, which also owns the workspace lock."""
        browser = TestClient(self.site, headers={"X-SettleBot": "1"} if guarded else {})
        browser.portal = self.loop
        return browser

    def guest(self) -> TestClient:
        browser = self.browser()
        assert browser.get("/demo/").status_code == 200
        assert browser.cookies.get("sb_demo")
        return browser

    def owner(self, email: str = "owner@example.com", organization: str = "Fictional Traders") -> TestClient:
        browser = self.browser()
        r = register(browser, email, organization=organization)
        assert r.status_code == 201, r.text
        return browser

    def join(self, owner: TestClient, role: str) -> TestClient:
        browser = self.browser()
        r = register(browser, f"{role}@example.com", invitation=invitation(owner, role))
        assert r.status_code == 201, r.text
        return browser

    def sweep(self) -> None:
        """Run one cleanup pass under the lock, as the site's background task does."""
        spaces = self.site.state.spaces

        async def locked():
            async with spaces.lock:
                await run_in_threadpool(spaces.cleanup)
        self.loop.call(locked)


@pytest.fixture
def database():
    """A SQLite file in the data folder, as in a local preview. Set SETTLEBOT_TEST_POSTGRES to the address of an empty
    test server to run every portal test on PostgreSQL instead. Each test then gets its own new database there."""
    server = os.getenv("SETTLEBOT_TEST_POSTGRES")
    if not server:
        yield None
        return
    engine, name = sa.create_engine(server, isolation_level="AUTOCOMMIT"), "test_" + secrets.token_hex(8)
    with engine.connect() as db:
        db.execute(sa.text(f"CREATE DATABASE {name}"))
        try:
            yield engine.url.set(database=name).render_as_string(hide_password=False)
        finally:
            db.execute(sa.text(f"DROP DATABASE {name} WITH (FORCE)"))
    engine.dispose()


@pytest.fixture
def portal(tmp_path, monkeypatch, database):
    for name in ("CRUSTDATA_API_KEY", "ANTHROPIC_API_KEY", "RAZORPAY_KEY_ID", "RAZORPAY_KEY_SECRET",
                 "SETTLEBOT_DEMO", "SETTLEBOT_HOME", "SETTLEBOT_DATABASE_URL", "PUBLIC_ORIGIN", "ALLOW_SIGNUP"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)  # no .env here
    site = create_site(data_dir=tmp_path / "portal", database_url=database, allow_create=True)
    with TestClient(site) as running:
        yield Portal(site, running.portal)


def register(browser, email, **fields):
    return browser.post("/auth/register", json={"email": email, "password": PASSWORD, **fields})


def login(browser, email, password=PASSWORD):
    return browser.post("/auth/login", json={"email": email, "password": password})


def invitation(owner, role) -> str:
    r = owner.post("/team/invite", json={"role": role})
    assert r.status_code == 201, r.text
    path, token = r.json()["url"].split("#")
    assert path == "/join" and token
    return token


def me(browser):
    return browser.get("/auth/me").json()["user"]


def refused(response, status):
    assert response.status_code == status, response.text
    detail = response.json()["detail"]
    assert isinstance(detail, str) and detail
    return detail


def sample_bytes(browser, section) -> bytes:
    r = browser.get(f"{section}/api/sample-files/{SAMPLE_CSV}")
    assert r.status_code == 200 and r.content
    return r.content


def upload(browser, section) -> str:
    r = browser.post(f"{section}/api/imports", params={"filename": "data.csv"},
                     content=sample_bytes(browser, section))
    assert r.status_code == 201, r.text
    assert r.json()["lines"]
    return r.json()["import_id"]


def preview(browser, section, import_id):
    return browser.post(f"{section}/api/imports/{import_id}/preview", json={})


def start(browser, section, **body) -> str:
    r = browser.post(f"{section}/api/runs", json=body)
    assert r.status_code == 201, r.text
    return r.json()["run_id"]


def until(check, message, timeout=20.0):
    end = time.monotonic() + timeout
    while True:
        value = check()
        if value:
            return value
        assert time.monotonic() < end, message
        time.sleep(0.1)


def finish(browser, section, run_id, timeout=90.0):
    end = time.monotonic() + timeout
    while True:
        r = browser.get(f"{section}/api/runs/{run_id}")
        assert r.status_code == 200, r.text
        d = r.json()
        if not d["worker"]["running"]:
            if d["status"] in ("DONE", "LIMIT_REACHED"):
                return d
            assert d["worker"]["exit_code"] in (None, 0), d["log"]
        assert time.monotonic() < end, f"run {run_id} is still {d['status']} with worker {d['worker']}"
        time.sleep(0.25)


# ---- public site ------------------------------------------------------------

def test_public_routes_and_headers(portal):
    visitor = portal.browser()
    for path in ("/", "/demo", "/demo/", "/demo/challenge", "/demo/challenge/", "/docs", "/login", "/join", "/reset"):
        r = visitor.get(path)
        assert r.status_code == 200, path
        assert r.headers["content-type"].startswith("text/html")
        assert r.headers["x-content-type-options"] == "nosniff"
        assert r.headers["x-frame-options"] == "DENY"
        assert r.headers["cache-control"] == "no-store"
        assert "default-src 'self'" in r.headers["content-security-policy"]
    for path in ("/static/mark.svg", "/static/ledger.svg"):
        r = visitor.get(path)
        assert r.status_code == 200 and "max-age" in r.headers["cache-control"]
    tour = visitor.get("/tour.mp4", headers={"Range": "bytes=0-99"})
    assert tour.status_code in (200, 206) and tour.headers["content-type"] == "video/mp4"
    assert visitor.get("/healthz").json() == {"ok": True}
    assert visitor.get("/auth/me").json() == {"user": None, "signup": True}
    assert visitor.get("/login", headers={"Host": "elsewhere.example"}).status_code == 400


def test_challenge_is_a_page_and_not_a_payment_route(portal):
    visitor = portal.browser()
    page = visitor.get("/demo/challenge")
    assert "sb_demo" not in page.cookies  # it runs in the browser, so it needs no guest workspace
    assert "A simulation with made-up companies. No money moves." in page.text
    # The site's policy allows scripts only from its own files, so an inline one would silently never run.
    assert re.findall(r"<script[^>]*>", page.text) == ['<script src="/assets/challenge.js">']
    assert not re.search(r"\son\w+=", page.text)
    script = visitor.get("/assets/challenge.js")
    assert script.status_code == 200 and not re.search(r"fetch\(|XMLHttpRequest|sendBeacon|WebSocket", script.text)
    refused(visitor.post("/demo/challenge"), 404)
    refused(portal.guest().get("/demo/challenge/anything"), 404)
    for path in ("/", "/docs"):
        assert 'href="/demo/challenge"' in visitor.get(path).text


def test_private_routes_need_a_session(portal):
    guest = portal.guest()
    for path in ("/app", "/app/", "/app/checks"):
        r = guest.get(path, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/login"
    for path in ("/team", "/vendors", "/activity", "/app/api/info", "/app/api/runs"):
        refused(guest.get(path), 401)
    refused(guest.post("/app/api/runs", json={"sample": "bank-lines"}), 401)
    # The standalone engine is reachable only through the two workspace namespaces.
    for path in ("/api/runs", "/openapi.json", "/demo/healthz", "/demo/api/docs"):
        assert guest.get(path).status_code == 404, path

    owner = portal.owner()
    for path in ("/app", "/app/checks"):
        assert owner.get(path, follow_redirects=False).status_code == 200
    refused(owner.get("/demo/api/runs"), 401)  # signing in alone does not create a guest session


def test_hosted_configuration_is_checked_before_start(portal, tmp_path):
    with pytest.raises(ValueError, match="HTTPS"):
        create_site(data_dir=tmp_path / "a", origin="http://portal.example")
    with pytest.raises(ValueError, match="PostgreSQL"):
        create_site(data_dir=tmp_path / "b", origin="https://portal.example")
    with pytest.raises(ValueError, match="origin"):
        create_site(data_dir=tmp_path / "c", origin="http://localhost/path")


def test_signup_can_be_closed(portal, tmp_path):
    with TestClient(create_site(data_dir=tmp_path / "closed", allow_create=False),
                    headers={"X-SettleBot": "1"}) as visitor:
        assert visitor.get("/auth/me").json() == {"user": None, "signup": False}
        refused(register(visitor, "owner@example.com", organization="Fictional Traders"), 403)
        assert me(visitor) is None



def test_operator_creates_owner_without_opening_signup(tmp_path, database, monkeypatch, capsys):
    from settlebot.portal import admin

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SETTLEBOT_HOME", str(tmp_path / "closed"))
    monkeypatch.setenv("SETTLEBOT_DATABASE_URL", database or "")
    monkeypatch.setenv("ALLOW_SIGNUP", "0")
    monkeypatch.delenv("PUBLIC_ORIGIN", raising=False)
    site = create_site()
    with TestClient(site, headers={"X-SettleBot": "1"}) as browser:
        monkeypatch.setenv("PUBLIC_ORIGIN", "http://127.0.0.1:8788/")
        command = ["create-workspace", "Owner@Example.com", " Fictional Traders "]
        for invalid in (["create-workspace", "bad", "Company"], [*command[:2], "  "]):
            assert admin.main(invalid) == 1 and capsys.readouterr().out == ""
        assert admin.main(command) == 0
        link = capsys.readouterr().out.strip()
        assert link.startswith("http://127.0.0.1:8788/reset#")
        assert admin.main(command) == 1 and capsys.readouterr().out == ""
        directory = site.state.directory
        with directory.engine.connect() as db:
            assert db.scalar(sa.select(sa.func.count()).select_from(accounts.orgs)) == 1
            assert db.scalar(sa.select(sa.func.count()).select_from(accounts.sessions)) == 0
        denied = register(browser, "other@example.com", organization="Public", operator_setup=True)
        refused(denied, 403)
        payload = {"code": link.split("#")[1], "password": PASSWORD}
        assert browser.post("/auth/reset", json=payload).status_code == 200
        person = me(browser)
        assert (person["email"], person["role"], person["name"]) == ("owner@example.com", "owner", "Fictional Traders")
        assert browser.get("/auth/me").json()["signup"] is False
        refused(browser.post("/auth/reset", json=payload), 400)
        assert ("Server operator", "Created workspace") in {
            (e["actor"], e["action"]) for e in browser.get("/activity").json()}
        assert browser.post("/auth/logout").status_code == 200
        assert login(browser, "owner@example.com").status_code == 200


# ---- accounts and sessions --------------------------------------------------

def test_account_and_session_lifecycle(portal, monkeypatch):
    browser = portal.browser()
    short = browser.post("/auth/register", json={"email": "owner@example.com", "password": "short",
                                                 "organization": "Fictional Traders"})
    refused(short, 422)
    r = register(browser, "Owner@Example.com", organization="Fictional Traders")
    assert r.status_code == 201 and r.json() == {"ok": True}
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie
    user = me(browser)
    assert set(user) == {"id", "org", "email", "role", "name"}
    assert (user["email"], user["role"], user["name"]) == ("owner@example.com", "owner", "Fictional Traders")
    refused(register(portal.browser(), "owner@example.com", organization="Second"), 409)

    token = browser.cookies["sb_session"]
    assert browser.post("/auth/logout").status_code == 200
    assert browser.cookies.get("sb_session") is None and me(browser) is None
    refused(portal.browser().get("/team", headers={"Cookie": f"sb_session={token}"}), 401)

    # The same reply for a wrong password and an unknown address.
    wrong = refused(login(browser, "owner@example.com", "another-passphrase"), 401)
    assert refused(login(browser, "unknown@example.com"), 401) == wrong
    assert login(browser, "OWNER@example.com").status_code == 200
    assert me(browser) == user

    later = int(time.time()) + accounts.SESSION_SECONDS + 60
    with monkeypatch.context() as clock:
        clock.setattr(accounts, "now", lambda: later)
        refused(browser.get("/team"), 401)
        assert me(browser) is None


def test_changes_require_the_site_header_and_origin(portal):
    body = {"email": "owner@example.com", "password": PASSWORD, "organization": "Fictional Traders"}
    plain = portal.browser(guarded=False)
    refused(plain.post("/auth/register", json=body), 403)
    browser = portal.browser()
    for headers in ({"Origin": "https://elsewhere.example"}, {"Sec-Fetch-Site": "cross-site"}):
        refused(browser.post("/auth/register", json=body, headers=headers), 403)
    # Had any refused request created the account, this one would conflict.
    allowed = {"Origin": "http://testserver", "Sec-Fetch-Site": "same-origin"}
    assert browser.post("/auth/register", json=body, headers=allowed).status_code == 201

    # A valid session still needs the header for every kind of change.
    assert login(browser, "owner@example.com").status_code == 200
    session = {"Cookie": f"sb_session={browser.cookies['sb_session']}"}
    assert plain.get("/team", headers=session).status_code == 200
    refused(plain.post("/app/api/runs", json={"sample": "bank-lines"}, headers=session), 403)
    refused(plain.post("/vendors", json=VENDOR, headers=session), 403)
    refused(plain.delete("/vendors/FICT-01", headers=session), 403)
    refused(plain.post("/auth/logout", headers=session), 403)
    assert browser.get("/app/api/runs").json() == []
    assert me(browser)


def test_account_requests_are_rate_limited(portal):
    browser = portal.browser()
    for _ in range(12):
        assert browser.post("/auth/logout").status_code == 200
    refused(browser.post("/auth/logout"), 429)
    assert browser.get("/login").status_code == 200


# ---- team -------------------------------------------------------------------

def test_invitation_works_once_and_expires(portal, monkeypatch):
    owner = portal.owner()
    refused(owner.post("/team/invite", json={"role": "owner"}), 422)
    token = invitation(owner, "reviewer")
    joining = portal.browser()
    # A failed join leaves the invitation available.
    refused(register(joining, "owner@example.com", invitation=token), 409)
    assert register(joining, "reviewer@example.com", invitation=token).status_code == 201
    assert me(joining)["role"] == "reviewer" and me(joining)["org"] == me(owner)["org"]

    late = portal.browser()
    refused(register(late, "second@example.com", invitation=token), 400)
    refused(register(late, "second@example.com", invitation="unknown-invitation"), 400)
    expiring = invitation(owner, "viewer")
    tomorrow = int(time.time()) + 86_400 + 60
    with monkeypatch.context() as clock:
        clock.setattr(accounts, "now", lambda: tomorrow)
        refused(register(late, "second@example.com", invitation=expiring), 400)
    assert me(late) is None
    assert {p["email"] for p in owner.get("/team").json()} == {"owner@example.com", "reviewer@example.com"}


def test_removal_ends_every_session(portal):
    owner = portal.owner()
    laptop = portal.join(owner, "analyst")
    phone = portal.browser()
    assert login(phone, "analyst@example.com").status_code == 200
    person = me(laptop)["id"]
    refused(owner.delete(f"/team/{me(owner)['id']}"), 404)  # the owner stays
    assert owner.delete(f"/team/{person}").status_code == 200
    for browser in (laptop, phone):
        assert me(browser) is None
        refused(browser.get("/app/api/runs"), 401)
    refused(login(phone, "analyst@example.com"), 401)
    refused(owner.delete(f"/team/{person}"), 404)
    assert [p["email"] for p in owner.get("/team").json()] == ["owner@example.com"]
    event = owner.get("/activity").json()[0]
    assert (event["action"], event["subject"]) == ("Removed member", "analyst@example.com")


def test_roles_are_enforced_by_the_server(portal):
    owner = portal.owner()
    team = {"owner": owner, **{role: portal.join(owner, role) for role in ("reviewer", "analyst", "viewer")}}
    missing = "/app/api/runs/missing"
    for role, browser in team.items():
        assert browser.get("/app/api/runs").status_code == 200
        assert browser.get("/vendors").status_code == 200
        reads_log = role in ("owner", "reviewer")
        assert browser.get("/activity").status_code == (200 if reads_log else 403)
        assert browser.get("/team").status_code == (200 if role == "owner" else 403)
        # An allowed role gets past the role check and learns that this run does not exist.
        may_decide = 404 if reads_log else 403
        refused(browser.post(f"{missing}/decisions", json=PAY_LINE_1), may_decide)
        refused(browser.post(f"{missing}/settle"), may_decide)
        for action in ("kill", "resume"):
            refused(browser.post(f"{missing}/{action}"), 404 if role == "owner" else 403)
        # An empty request is invalid for people who may start a check and forbidden for a viewer.
        may_start = 403 if role == "viewer" else 400
        refused(browser.post("/app/api/runs", json={}), may_start)
        refused(browser.post("/app/api/imports", params={"filename": "data.csv"}), may_start)
        if role != "owner":
            refused(browser.post("/team/invite", json={"role": "viewer"}), 403)
            refused(browser.delete(f"/team/{me(browser)['id']}"), 403)
            refused(browser.post("/vendors", json=VENDOR), 403)
            refused(browser.delete("/vendors/FICT-01"), 403)


def test_only_the_owner_stops_and_resumes_a_worker(portal):
    owner = portal.owner()
    analyst = portal.join(owner, "analyst")
    run = start(analyst, "/app", sample="bank-lines", mode="replay", slow=True)
    path = f"/app/api/runs/{run}"
    refused(owner.get(f"{path}/export"), 409)  # still working
    refused(analyst.post(f"{path}/kill"), 403)
    r = owner.post(f"{path}/kill")
    assert r.status_code == 200 and r.json() == {"killed": True, "kills": 1}
    assert owner.get("/app/api/runs").json()[0]["killed_last"] is True
    until(lambda: not owner.get(path).json()["worker"]["running"], "the stopped worker is still running")
    refused(analyst.post(f"{path}/resume"), 403)
    assert owner.post(f"{path}/resume").status_code == 200
    assert owner.get("/app/api/runs").json()[0]["killed_last"] is False
    actions = [(e["actor"], e["action"]) for e in owner.get("/activity").json() if e["subject"] == run]
    assert ("analyst@example.com", "Started check") in actions
    assert ("owner@example.com", "Stopped worker") in actions
    assert ("owner@example.com", "Resumed check") in actions


# ---- vendors ----------------------------------------------------------------

def test_vendor_list_is_masked_shared_and_owner_managed(portal):
    owner = portal.owner()
    viewer = portal.join(owner, "viewer")
    assert owner.get("/app/api/runs").status_code == 200  # creates the workspace and its first vendor file
    built_in = next(v for v in owner.get("/vendors").json() if v["sample"])
    assert owner.post("/vendors", json=VENDOR).status_code == 201
    r = viewer.get("/vendors")
    added = next(v for v in r.json() if v["id"] == "FICT-01")
    assert (added["name"], added["domains"], added["sample"]) == ("Fictional Freight", ["fictional.example"], False)
    assert VENDOR["account"] not in r.text and added["account"].endswith("9012")
    refused(owner.post("/vendors", json=VENDOR), 409)
    refused(owner.post("/vendors", json={**VENDOR, "vendor_id": "FICT-02", "ifsc": "wrong"}), 422)
    refused(owner.delete(f"/vendors/{built_in['id']}"), 409)
    assert owner.get("/app/api/runs").status_code == 200  # the console reopens with the updated list

    assert owner.delete("/vendors/FICT-01").status_code == 200
    refused(owner.delete("/vendors/FICT-01"), 404)
    assert "FICT-01" not in {v["id"] for v in viewer.get("/vendors").json()}
    changes = [(e["action"], e["subject"]) for e in owner.get("/activity").json()][:2]
    assert changes == [("Removed vendor", "FICT-01"), ("Added vendor", "FICT-01")]


# ---- isolation --------------------------------------------------------------

def test_organisations_cannot_see_each_other(portal):
    first = portal.owner()
    second = portal.owner("other@example.com", "Imaginary Imports")
    member = portal.join(first, "viewer")
    uploaded = upload(first, "/app")
    assert first.post("/vendors", json=VENDOR).status_code == 201
    run = start(first, "/app", sample="bank-lines", mode="replay")

    assert [r["run_id"] for r in member.get("/app/api/runs").json()] == [run]
    assert second.get("/app/api/runs").json() == []
    for suffix in ("", "/export", "/ledger", "/evidence/unknown"):
        refused(second.get(f"/app/api/runs/{run}{suffix}"), 404)
    for action in ("kill", "resume", "settle"):
        refused(second.post(f"/app/api/runs/{run}/{action}"), 404)
    assert preview(first, "/app", uploaded).status_code == 200
    refused(preview(second, "/app", uploaded), 404)
    assert "FICT-01" not in {v["id"] for v in second.get("/vendors").json()}
    refused(second.delete(f"/team/{me(member)['id']}"), 404)
    assert me(member)
    assert [p["email"] for p in second.get("/team").json()] == ["other@example.com"]
    assert {e["actor"] for e in second.get("/activity").json()} == {"other@example.com"}


def test_two_guests_can_check_the_same_file_separately(portal):
    guests = [portal.guest(), portal.guest()]
    assert guests[0].cookies["sb_demo"] != guests[1].cookies["sb_demo"]
    info = guests[0].get("/demo/api/info").json()
    assert info["demo"] is True and info["payments"] == "simulated provider"
    sha = hashlib.sha256(sample_bytes(guests[0], "/demo")).hexdigest()
    uploads = [upload(guest, "/demo") for guest in guests]
    refused(preview(guests[1], "/demo", uploads[0]), 404)
    runs = []
    for guest, import_id in zip(guests, uploads, strict=True):
        assert preview(guest, "/demo", import_id).status_code == 200
        runs.append(start(guest, "/demo", import_id=import_id, mode="replay"))
        refused(preview(guest, "/demo", import_id), 404)  # the source file is removed once its lines are saved
    for guest, own, other in ((guests[0], *runs), (guests[1], *reversed(runs))):
        finished = finish(guest, "/demo", own)
        assert finished["lines"]
        listed = guest.get("/demo/api/runs").json()
        assert [r["run_id"] for r in listed] == [own]
        assert listed[0]["source"]["file"] == "data.csv" and listed[0]["source"]["sha256"] == sha
        assert guest.get(f"/demo/api/runs/{own}/export").status_code == 200
        refused(guest.get(f"/demo/api/runs/{other}"), 404)
        refused(guest.get(f"/demo/api/runs/{other}/export"), 404)


def test_signing_in_keeps_the_guest_workspace_separate(portal):
    browser = portal.guest()
    cookie = browser.cookies["sb_demo"]
    guest_file = upload(browser, "/demo")
    assert register(browser, "owner@example.com", organization="Fictional Traders").status_code == 201
    team_file = upload(browser, "/app")
    assert browser.get("/demo/").status_code == 200
    assert browser.cookies["sb_demo"] == cookie
    assert preview(browser, "/demo", guest_file).status_code == 200
    assert preview(browser, "/app", team_file).status_code == 200
    refused(preview(browser, "/app", guest_file), 404)
    refused(preview(browser, "/demo", team_file), 404)
    assert browser.post("/auth/logout").status_code == 200
    assert browser.cookies["sb_demo"] == cookie
    assert preview(browser, "/demo", guest_file).status_code == 200
    refused(preview(browser, "/app", team_file), 401)


# ---- demo expiry ------------------------------------------------------------

def test_expired_demo_cookie_is_replaced_on_reload(portal, monkeypatch):
    refused(portal.browser().get("/demo/api/info"), 401)
    refused(portal.browser().get("/demo/api/info", headers={"Cookie": "sb_demo=unsigned"}), 401)
    guest = portal.guest()
    before = guest.cookies["sb_demo"]
    assert guest.get("/demo/api/info").status_code == 200
    with monkeypatch.context() as limit:
        limit.setattr(gateway, "TTL", -1)
        refused(guest.get("/demo/api/info"), 401)
        assert guest.get("/demo/").status_code == 200
    assert guest.cookies["sb_demo"] != before
    assert guest.get("/demo/api/info").status_code == 200


def test_cleanup_removes_only_expired_data(portal):
    root = portal.site.state.spaces.root
    expired = portal.guest()
    old_file = upload(expired, "/demo")
    [old_dir] = (root / "demo").iterdir()
    current = portal.guest()
    current_file = upload(current, "/demo")
    unrelated = root / "demo" / "unrelated"
    unrelated.mkdir()
    (unrelated / "note.txt").write_text("keep", encoding="utf-8")
    owner = portal.owner()
    abandoned, recent = upload(owner, "/app"), upload(owner, "/app")
    team_dir = root / "team" / me(owner)["org"]
    past = time.time() - 2 * TTL
    os.utime(team_dir / "imports" / f"{abandoned}.json", (past, past))
    (old_dir / ".expires").write_text("0", encoding="utf-8")

    def removed():
        portal.sweep()
        return not old_dir.exists()
    until(removed, "the expired demo directory was not removed")

    assert (unrelated / "note.txt").read_text(encoding="utf-8") == "keep"
    assert preview(current, "/demo", current_file).status_code == 200
    assert preview(owner, "/app", recent).status_code == 200
    refused(preview(owner, "/app", abandoned), 404)
    assert not (team_dir / "imports" / f"{abandoned}.bin").exists()
    refused(preview(expired, "/demo", old_file), 404)


# ---- approvals, reports and audit -------------------------------------------

def test_invoice_approval_uses_the_signed_in_member(portal):
    owner = portal.owner()
    reviewer = portal.join(owner, "reviewer")
    run = start(owner, "/app", sample="invoices", mode="fixtures")
    path = f"/app/api/runs/{run}"
    d = finish(owner, "/app", run)
    assert d["lines"][0]["status"] == "VERIFIED"
    payment = next(p for p in d["pending"] if p["line"] == 1 and p["action"] == "PAY")

    r = reviewer.post(f"{path}/decisions", json={**PAY_LINE_1, "approver": "owner@example.com",
                                                 "actor": "owner@example.com"})
    assert r.status_code == 200 and r.json()["state"] == "APPROVED", r.text
    space = portal.site.state.spaces.cache[("team", me(owner)["org"])]
    store = Store(space.app.state.paths.db)
    try:
        item = next(i for i in store.items(run) if i["line_no"] == 1)
        _, rows = approvals.state(store, load_config(ROOT / "config.yaml"), run, item["item_key"], "PAY",
                                  payment["amount_inr"])
        assert [row["approver"] for row in rows] == ["reviewer@example.com"]
    finally:
        store.close()
    approved = [e for e in owner.get("/activity").json() if e["action"] == "Approved"]
    assert [(e["actor"], e["subject"]) for e in approved] == [("reviewer@example.com", run)]

    r = reviewer.post(f"{path}/settle")
    assert r.status_code == 200 and r.json()["provider"] == "fake"
    d = finish(owner, "/app", run)
    assert d["lines"][0]["payment"]["status"] == "CREATED" and d["totals"]["paid_twice"] == 0


def large_invoice(browser) -> str:
    """A finished run whose only line needs two people, because it is over INR 1,00,000."""
    lines = json.loads((ROOT / "tests" / "fixtures" / "invoices_sample.json").read_text(encoding="utf-8"))[:1]
    lines[0]["amount_inr"] = 148000
    run = start(browser, "/app", lines=lines, mode="fixtures")
    [payment] = finish(browser, "/app", run)["pending"]
    assert payment["action"] == "PAY" and payment["need"] == 2
    return f"/app/api/runs/{run}"


def test_one_person_never_counts_twice_toward_two_approvals(portal):
    owner = portal.owner()
    reviewer = portal.join(owner, "reviewer")
    directory, person = portal.site.state.directory, me(reviewer)["id"]
    path = large_invoice(owner)

    def decide(browser):
        # The name in the body is what a forged request would change. The server uses the session instead.
        return browser.post(f"{path}/decisions", json={**PAY_LINE_1, "approver": "somebody.else@example.com"})

    def nothing_paid():
        [line] = owner.get(path).json()["lines"]
        return line["payment"] is None
    r = decide(reviewer)
    assert r.json() == {"state": "PENDING", "approvals": 1, "need": 2}
    refused(decide(reviewer), 409)
    second = portal.browser()
    assert login(second, "Reviewer@Example.com").status_code == 200
    refused(decide(second), 409)                                   # another browser

    # The owner cannot become the reviewer with a password link. The operator's link keeps the same identity.
    refused(owner.post(f"/team/{person}/password"), 403)
    code = directory.recovery_link("reviewer@example.com").split("#")[1]
    again = portal.browser()
    assert again.post("/auth/reset", json={"code": code, "password": NEW_PASSWORD}).status_code == 200
    refused(decide(again), 409)                                    # after a reset

    assert owner.delete(f"/team/{person}").status_code == 200
    refused(decide(again), 401)                                    # removed
    back = portal.browser()
    r = register(back, "REVIEWER@example.com", invitation=invitation(owner, "reviewer"))
    assert r.status_code == 201 and me(back)["id"] == person
    refused(decide(back), 409)                                     # removed, then invited again
    assert nothing_paid()

    r = decide(owner)
    assert r.json() == {"state": "APPROVED", "approvals": 2, "need": 2}
    log = [e["actor"] for e in owner.get("/activity").json() if e["action"] in ("Approved", "Recorded decision")]
    assert log == ["owner@example.com", "reviewer@example.com"]
    assert owner.post(f"{path}/settle").status_code == 200
    [line] = finish(owner, "/app", path.rsplit("/", 1)[1])["lines"]
    assert line["payment"]["status"] == "CREATED"


def test_csv_report_and_activity(portal):
    owner = portal.owner()
    viewer = portal.join(owner, "viewer")
    run = start(owner, "/app", sample="bank-lines", mode="replay", label="Fictional month end")
    d = finish(owner, "/app", run)
    r = viewer.get(f"/app/api/runs/{run}/export")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
    assert f"settlebot-{run}.csv" in r.headers["content-disposition"]
    rows = list(csv.DictReader(io.StringIO(r.content.decode("utf-8-sig"), newline="")))
    assert list(rows[0]) == ["Line", "Description", "Amount (INR)", "Payee", "Verdict", "Outcome", "Action needed"]
    assert {row["Line"]: row["Verdict"] for row in rows} == {
        "1": "VERIFIED", "2": "VERIFIED", "3": "HELD_DUPLICATE", "4": "CANNOT_VERIFY"}
    assert [row["Outcome"] for row in rows] == [line["outcome"] for line in d["lines"]]

    [listed] = viewer.get("/app/api/runs").json()
    assert listed["label"] == "Fictional month end" and listed["lines"] == 4 and listed["private"] is False
    history = owner.get("/activity").json()
    assert all(set(e) == {"at", "actor", "action", "subject"} for e in history)
    assert [(e["actor"], e["action"]) for e in history if e["subject"] == run] == [
        ("viewer@example.com", "Exported report"), ("owner@example.com", "Started check")]
    assert history[-1]["action"] == "Created workspace"


def test_csv_text_cannot_become_a_formula():
    line = {"line": 1, "description": "=1+1", "amount_inr": -5, "payee": " @name", "status": "VERIFIED",
            "outcome": "posted", "waiting": None}
    text = gateway.export_rows({"lines": [line]}).removeprefix("﻿")
    row = list(csv.reader(io.StringIO(text, newline="")))[1]
    assert row == ["1", "'=1+1", "-5", "' @name", "VERIFIED", "posted", ""]


# ---- uploads and invalid requests -------------------------------------------

def test_invalid_uploads_are_explained(portal):
    guest = portal.guest()
    for content, status in ((b"", 400), (b"%PDF-1.7 fictional", 400), (b"x" * 2_000_001, 413)):
        refused(guest.post("/demo/api/imports", params={"filename": "data.csv"}, content=content), status)
    [space] = [p for p in (portal.site.state.spaces.root / "demo").iterdir() if p.is_dir()]
    assert list((space / "imports").iterdir()) == []
    refused(preview(guest, "/demo", "0" * 16), 404)


def test_invalid_bodies_and_paths(portal):
    owner = portal.owner()
    json_type = {"Content-Type": "application/json"}
    refused(owner.post("/auth/login", content=b"{", headers=json_type), 422)
    secret = "private-value-" * 30
    r = owner.post("/auth/login", json={"email": "owner@example.com", "password": secret})
    refused(r, 422)
    assert "private-value" not in r.text
    refused(owner.post("/auth/login", content=b" " * 16_385, headers=json_type), 413)

    for body in ({}, {"sample": "unknown"}, {"sample": "bank-lines", "mode": "live"},
                 {"sample": "bank-lines", "mode": "unknown"}, {"sample": "bank-lines", "lines": [{"line": 1}]}):
        refused(owner.post("/app/api/runs", json=body), 400)
    refused(owner.post("/app/api/runs", json={"import_id": "wrong"}), 422)
    refused(owner.post("/app/api/runs", content=b"{", headers=json_type), 422)
    for path in ("/app/api/unknown", "/app/api/runs/missing", "/app/api/runs/missing/export",
                 "/app/api/runs/missing/unknown", "/app/api/sample-files/unknown.csv",
                 "/app/api/sample-files/folder%2Fdata.csv"):
        refused(owner.get(path), 404)
    refused(owner.post("/app/api/imports/wrong/preview", json={}), 404)
    assert owner.get("/app/api/runs").json() == []


def test_workspace_writes_are_independent_and_launch_slots_are_reserved(portal, monkeypatch):
    """Waiting for an upload in A should not stall B or overbook the last worker."""
    from fastapi import HTTPException

    from settlebot.portal import spaces

    monkeypatch.setattr(spaces, "MAX_PROCESSES", 1)
    registry = portal.site.state.spaces

    async def exercise():
        async with asyncio.timeout(8):
            async with registry.use("team", "a" * 32, write=True, launching=True):
                async with registry.use("team", "b" * 32, write=True, launching=False):
                    assert registry.starting == 1
                with pytest.raises(HTTPException) as refused_launch:
                    async with registry.use("team", "b" * 32, write=True, launching=True):
                        pytest.fail("A reservation for A must count towards the worker limit")
                assert refused_launch.value.status_code == 429
            async with registry.use("team", "b" * 32, write=True, launching=True):
                assert registry.starting == 1
            assert registry.starting == 0
            assert all(space.active == 0 for space in registry.cache.values())

    portal.loop.call(exercise)


# ---- passwords, links and coming back ---------------------------------------

NEW_PASSWORD = "another-fictional-phrase-7"


def password_link(owner, person) -> str:
    r = owner.post(f"/team/{person}/password")
    assert r.status_code == 201, r.text
    path, code = r.json()["url"].split("#")
    assert path == "/reset" and code
    return code


def test_password_link_lets_a_teammate_back_in_and_ends_old_sessions(portal):
    owner = portal.owner()
    lost = portal.join(owner, "analyst")
    person = me(lost)["id"]
    first, code = password_link(owner, person), password_link(owner, person)
    assert me(lost), "making a link changes nothing until it is used"

    fresh = portal.browser()
    refused(fresh.post("/auth/reset", json={"code": first, "password": NEW_PASSWORD}), 400)  # only the newest works
    refused(fresh.post("/auth/reset", json={"code": code, "password": "short"}), 422)        # and this didn't use it up
    r = fresh.post("/auth/reset", json={"code": code, "password": NEW_PASSWORD})
    assert r.status_code == 200 and r.json() == {"ok": True}
    assert me(fresh)["id"] == person and me(fresh)["role"] == "analyst"
    assert me(lost) is None
    refused(login(portal.browser(), "analyst@example.com"), 401)
    assert login(portal.browser(), "analyst@example.com", NEW_PASSWORD).status_code == 200
    refused(portal.browser().post("/auth/reset", json={"code": code, "password": NEW_PASSWORD}), 400)
    # Whoever opens a link can act as that teammate, so the log shows who made it and that it was used.
    log = [(e["actor"], e["action"], e["subject"]) for e in owner.get("/activity").json()]
    assert ("owner@example.com", "Created password link", "analyst@example.com") in log
    assert ("analyst@example.com", "Reset password", "") in log


def test_password_links_stay_inside_the_team_and_expire(portal, monkeypatch):
    owner = portal.owner()
    analyst = portal.join(owner, "analyst")
    other = portal.owner("other@example.com", "Imaginary Imports")
    person = me(analyst)["id"]
    refused(other.post(f"/team/{person}/password"), 404)
    refused(analyst.post(f"/team/{person}/password"), 403)
    refused(portal.browser().post(f"/team/{person}/password"), 401)
    refused(owner.post(f"/team/{me(owner)['id']}/password"), 404)  # an owner's own link comes from the server operator
    refused(owner.post("/team/not-an-id/password"), 422)

    late, code = portal.browser(), password_link(owner, person)
    with monkeypatch.context() as clock:
        clock.setattr(accounts, "now", lambda: int(time.time()) + accounts.RESET_SECONDS + 1)
        refused(late.post("/auth/reset", json={"code": code, "password": NEW_PASSWORD}), 400)
    code = password_link(owner, person)
    assert owner.delete(f"/team/{person}").status_code == 200
    refused(late.post("/auth/reset", json={"code": code, "password": NEW_PASSWORD}), 400)  # removal withdraws it
    assert me(late) is None


def test_changing_a_password_needs_the_current_one(portal):
    laptop, phone = portal.owner(), portal.browser()
    assert login(phone, "owner@example.com").status_code == 200
    change = {"current": PASSWORD, "password": NEW_PASSWORD}
    refused(portal.browser().post("/auth/password", json=change), 401)
    refused(laptop.post("/auth/password", json={**change, "current": "a-wrong-guess-here"}), 400)
    refused(laptop.post("/auth/password", json={**change, "password": "short"}), 422)
    assert me(phone)
    assert laptop.post("/auth/password", json=change).status_code == 200
    assert me(laptop) and me(phone) is None
    refused(login(phone, "owner@example.com"), 401)
    assert login(phone, "owner@example.com", NEW_PASSWORD).status_code == 200


def test_waiting_invitations_can_be_seen_and_withdrawn(portal, monkeypatch):
    owner = portal.owner()
    viewer = portal.join(owner, "viewer")
    other = portal.owner("other@example.com", "Imaginary Imports")
    token = invitation(owner, "analyst")
    r = owner.get("/team/invites")
    [waiting] = r.json()  # the viewer's used invitation is not listed
    assert waiting["role"] == "analyst" and token not in r.text
    assert other.get("/team/invites").json() == []
    refused(other.delete(f"/team/invites/{waiting['id']}"), 404)
    refused(viewer.get("/team/invites"), 403)
    refused(viewer.delete(f"/team/invites/{waiting['id']}"), 403)
    assert owner.delete(f"/team/invites/{waiting['id']}").status_code == 200
    refused(owner.delete(f"/team/invites/{waiting['id']}"), 404)
    refused(register(portal.browser(), "analyst@example.com", invitation=token), 400)
    assert owner.get("/activity").json()[0]["action"] == "Withdrew invitation"

    monkeypatch.setattr(accounts, "MAX_INVITES", 1)
    invitation(owner, "viewer")
    refused(owner.post("/team/invite", json={"role": "viewer"}), 409)
    invitation(other, "viewer")  # each workspace has its own allowance


def test_removed_member_comes_back_only_through_a_new_invitation(portal):
    owner = portal.owner()
    analyst = portal.join(owner, "analyst")
    person = me(analyst)["id"]
    assert owner.delete(f"/team/{person}").status_code == 200
    refused(login(analyst, "analyst@example.com"), 401)

    back = portal.browser()
    r = back.post("/auth/register", json={"email": "Analyst@Example.com", "password": NEW_PASSWORD,
                                          "invitation": invitation(owner, "viewer")})
    assert r.status_code == 201, r.text
    assert me(back)["role"] == "viewer" and me(back)["org"] == me(owner)["org"]
    assert me(analyst) is None  # the old session did not come back with the account
    refused(login(portal.browser(), "analyst@example.com"), 401)  # nor did the old password
    assert [p["email"] for p in owner.get("/team").json()] == ["analyst@example.com", "owner@example.com"]
    # An active account can never be taken over this way.
    refused(register(portal.browser(), "analyst@example.com", invitation=invitation(owner, "reviewer")), 409)
    assert me(back)["role"] == "viewer"


def test_guesses_are_limited_per_email_from_any_address(portal, monkeypatch):
    monkeypatch.setattr(accounts, "TRY_LIMIT", 3)
    owner = portal.owner()
    directory = portal.site.state.directory
    for email in ("owner@example.com", "unknown@example.com"):
        for _ in range(3):
            refused(login(portal.browser(), email, "a-wrong-guess-here"), 401)
        # The right password is not checked either, and an unknown email gets the same answer.
        assert "Too many attempts" in refused(login(portal.browser(), email), 429)
    assert me(owner), "people who are signed in are not affected"
    code = directory.recovery_link("owner@example.com").split("#")[1]
    assert portal.browser().post("/auth/reset", json={"code": code, "password": NEW_PASSWORD}).status_code == 200
    assert login(portal.browser(), "owner@example.com", NEW_PASSWORD).status_code == 200


def test_tries_table_stays_small():
    tries = accounts.Tries(keep=5)
    for n in range(50):
        tries.start(f"{n}@example.com")
    assert list(tries.seen) == [f"{n}@example.com" for n in range(45, 50)]


def test_sign_in_that_overlaps_a_removal_or_new_password_gets_no_session(portal, monkeypatch):
    owner = portal.owner()
    analyst = portal.join(owner, "analyst")
    person, directory, real = me(analyst)["id"], portal.site.state.directory, accounts.matches

    def slow(change):
        def compare(encoded, password):
            answer = real(encoded, password)
            change()  # lands after the password was read and before the session is made
            return answer
        return compare
    code = password_link(owner, person)
    body = accounts.Reset(code=code, password=NEW_PASSWORD)
    monkeypatch.setattr(accounts, "matches", slow(lambda: directory.reset(body)))
    refused(login(portal.browser(), "analyst@example.com"), 401)
    owner_member = directory.current(owner.cookies["sb_session"])
    monkeypatch.setattr(accounts, "matches", slow(lambda: directory.remove(owner_member, person)))
    refused(login(portal.browser(), "analyst@example.com", NEW_PASSWORD), 401)


def in_parallel(count, call):
    """Run call(n) on separate threads at once. Returns each result, or the status code it was refused with."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    gate = Barrier(count)

    def one(n):
        gate.wait(20)
        try:
            return call(n)
        except fastapi.HTTPException as e:
            return e.status_code
    with ThreadPoolExecutor(count) as pool:
        return list(pool.map(one, range(count)))


def test_one_time_links_have_one_winner(portal):
    owner = portal.owner()
    person, directory = me(portal.join(owner, "viewer"))["id"], portal.site.state.directory
    code, token = password_link(owner, person), invitation(owner, "viewer")
    resets = in_parallel(5, lambda n: directory.reset(accounts.Reset(code=code, password=f"{NEW_PASSWORD}-{n}")))
    assert resets.count(400) == 4 and sum(isinstance(r, str) for r in resets) == 1
    joins = in_parallel(5, lambda n: directory.register(accounts.Register(
        email=f"racer{n}@example.com", password=PASSWORD, invitation=token), False))
    assert joins.count(400) == 4 and sum(isinstance(r, str) for r in joins) == 1
    assert len(owner.get("/team").json()) == 3


@pytest.mark.parametrize("change", ["removal", "reset"])
def test_sign_ins_racing_a_removal_or_reset_leave_no_old_session(portal, monkeypatch, change):
    """The slow hash is replaced, so the sign-ins and the change meet inside the database many times over."""
    monkeypatch.setattr(accounts, "matches", lambda encoded, password: encoded == password.get_secret_value())
    monkeypatch.setattr(accounts, "new_hash", lambda password: password.get_secret_value())
    monkeypatch.setattr(accounts, "TRY_LIMIT", 10_000)
    owner = portal.owner()
    directory = portal.site.state.directory
    boss = directory.current(owner.cookies["sb_session"])
    signed_in = 0
    for n in range(25):
        email, old = f"racer{n}@example.com", accounts.Login(email=f"racer{n}@example.com", password=PASSWORD)
        directory.register(accounts.Register(email=email, password=PASSWORD, invitation=invitation(owner, "analyst")),
                           False)
        [person] = [p["id"] for p in directory.team(boss) if p["email"] == email]
        code = directory.password_link(boss, person)["url"].split("#")[1]

        def act(i, n=n, person=person, code=code, old=old):
            if i:
                return directory.login(old)
            time.sleep(n % 5 / 250)     # a sign-in takes one more query, so also let some of them get there first
            if change == "removal":
                return directory.remove(boss, person)
            return directory.reset(accounts.Reset(code=code, password=NEW_PASSWORD))
        first, *tokens = in_parallel(5, act)
        tokens = [t for t in tokens if isinstance(t, str)]
        signed_in += len(tokens)
        assert [t for t in tokens if directory.current(t)] == [], f"round {n}: a session outlived the {change}"
        with directory.engine.connect() as db:
            left = db.execute(sa.select(sa.func.count()).select_from(accounts.sessions).where(
                accounts.sessions.c.member == person)).scalar_one()
        assert left == (change == "reset"), f"round {n}: only the browser that used the link may stay signed in"
        if change == "removal":
            continue
        assert directory.current(first).id == person
        directory.remove(boss, person)
    assert signed_in, "no sign-in ever won the race, so this tested nothing"


def test_password_hashing_is_bounded(portal, monkeypatch):
    """Each hash takes 64 MB. Forty sign-ins at once must not take 2.5 GB."""
    from threading import Lock
    portal.owner()
    lock, now, peak = Lock(), [0], [0]

    class Slow:
        def verify(self, encoded, password):
            with lock:
                now[0] += 1
                peak[0] = max(peak[0], now[0])
            time.sleep(0.05)
            with lock:
                now[0] -= 1
            return True
    monkeypatch.setattr(accounts, "hash_password", Slow())
    directory = portal.site.state.directory
    results = in_parallel(12, lambda n: directory.login(accounts.Login(email="owner@example.com", password="x")))
    assert all(isinstance(r, str) for r in results) and 1 < peak[0] <= 4


# ---- limits that keep the server up -----------------------------------------

def test_ipv6_visitors_are_counted_by_network():
    source = gateway.BrowserGuard.source
    assert source("2001:db8:1:2::1") == source("2001:db8:1:2:ffff::9") != source("2001:db8:1:3::1")
    assert source("::ffff:192.0.2.7") == source("192.0.2.7") == "192.0.2.7"
    assert source("192.0.2.8") != source("192.0.2.7")
    assert source("testclient") == "testclient"


def test_refused_requests_carry_the_security_headers_too(portal):
    r = portal.browser(guarded=False).post("/auth/logout")
    assert r.status_code == 403 and r.headers["cache-control"] == "no-store"
    assert r.headers["x-content-type-options"] == "nosniff" and "default-src" in r.headers["content-security-policy"]


def test_uploads_have_their_own_rate_limit(portal):
    guest = portal.guest()
    for _ in range(20):
        refused(guest.post("/demo/api/imports", content=b""), 400)
    refused(guest.post("/demo/api/imports", content=b""), 429)
    refused(guest.post("/demo/api/runs", json={}), 400)  # other changes still go through


def test_guests_cannot_take_every_worker(portal, monkeypatch):
    from settlebot.portal import spaces
    monkeypatch.setattr(spaces, "MAX_PROCESSES", 2)
    monkeypatch.setattr(spaces, "MAX_GUEST_PROCESSES", 1)
    registry = portal.site.state.spaces

    async def exercise():
        async with asyncio.timeout(8), registry.use("demo", "a" * 32, write=True, launching=True):
            with pytest.raises(fastapi.HTTPException) as busy:
                async with registry.use("demo", "b" * 32, write=True, launching=True):
                    pytest.fail("the last worker is for teams")
            assert busy.value.status_code == 429
            async with registry.use("team", "c" * 32, write=True, launching=True):
                assert (registry.starting, registry.starting_guests) == (2, 1)
        assert (registry.starting, registry.starting_guests) == (0, 0)
    portal.loop.call(exercise)


def test_guest_folders_are_capped_without_affecting_teams(portal, monkeypatch):
    from settlebot.portal import spaces
    monkeypatch.setattr(spaces, "MAX_GUEST_SPACES", 1)
    first, second = portal.guest(), portal.guest()
    run = start(first, "/demo", sample="bank-lines", mode="replay")
    refused(second.get("/demo/api/info"), 503)
    assert [r["run_id"] for r in first.get("/demo/api/runs").json()] == [run]
    assert portal.owner().get("/app/api/runs").status_code == 200
    assert len([p for p in (portal.site.state.spaces.root / "demo").iterdir() if p.is_dir()]) == 1


def test_unused_guest_folder_makes_room_and_comes_back(portal, monkeypatch):
    from settlebot.portal import spaces
    monkeypatch.setattr(spaces, "MAX_GUEST_SPACES", 2)
    keeper, idle, late = portal.guest(), portal.guest(), portal.guest()
    run = start(keeper, "/demo", sample="bank-lines", mode="replay")
    assert idle.get("/demo/api/info").status_code == 200
    assert late.get("/demo/api/info").status_code == 200    # takes the place of the folder nobody used
    assert idle.get("/demo/api/runs").json() == []          # and the visitor who had it just gets another
    assert [r["run_id"] for r in keeper.get("/demo/api/runs").json()] == [run]
    root = portal.site.state.spaces.root / "demo"
    assert len([p for p in root.iterdir() if spaces.SAFE_ID.fullmatch(p.name)]) == 2


def test_awkward_file_is_stopped_without_holding_up_others(portal, monkeypatch):
    from settlebot import importer
    from settlebot.web import app as console
    guest, owner = portal.guest(), portal.owner()
    data = sample_bytes(guest, "/demo")

    def send(browser, section):
        return browser.post(f"{section}/api/imports", params={"filename": "data.csv"}, content=data)
    with console.READERS["guest"]:      # another guest's file is being read
        assert send(owner, "/app").status_code == 201
    monkeypatch.setattr(importer, "READ_SECONDS", 0.001)
    assert "too large to read" in refused(send(guest, "/demo"), 400)
    monkeypatch.undo()
    assert send(guest, "/demo").status_code == 201           # its place was given back


def test_low_storage_stops_guests_first_and_keeps_results_open(portal, monkeypatch):
    from types import SimpleNamespace

    from settlebot.portal import spaces
    guest, owner = portal.guest(), portal.owner()
    data = sample_bytes(guest, "/demo")

    def send(browser, section):
        return browser.post(f"{section}/api/imports", params={"filename": "data.csv"}, content=data)
    free = [600 << 20]
    monkeypatch.setattr(spaces.shutil, "disk_usage", lambda path: SimpleNamespace(free=free[0]))
    refused(send(guest, "/demo"), 503)
    refused(guest.post("/demo/api/runs", json={"sample": "bank-lines"}), 503)
    assert send(owner, "/app").status_code == 201
    free[0] = 100 << 20
    refused(send(owner, "/app"), 503)
    assert owner.get("/app/api/runs").status_code == 200 and guest.get("/demo/api/runs").status_code == 200


def test_oldest_waiting_upload_makes_room(portal, monkeypatch):
    from settlebot.web import app as console
    monkeypatch.setattr(console, "DEMO_MAX_IMPORTS", 2)
    guest = portal.guest()
    first, second, third = (upload(guest, "/demo") for _ in range(3))
    refused(preview(guest, "/demo", first), 404)
    assert preview(guest, "/demo", second).status_code == preview(guest, "/demo", third).status_code == 200
    [space] = [p for p in (portal.site.state.spaces.root / "demo").iterdir() if p.is_dir()]
    assert len(list((space / "imports").iterdir())) == 4


def test_vendor_list_is_capped(portal, monkeypatch):
    from settlebot.portal import spaces
    owner = portal.owner()
    monkeypatch.setattr(spaces, "MAX_VENDORS", len(owner.get("/vendors").json()) + 1)
    assert owner.post("/vendors", json=VENDOR).status_code == 201
    refused(owner.post("/vendors", json={**VENDOR, "vendor_id": "FICT-02"}), 409)


def test_half_made_guest_folder_gets_an_hour_and_then_goes(portal):
    root = portal.site.state.spaces.root / "demo"
    for name, marker in (("d" * 32, None), ("e" * 32, "")):
        (root / name).mkdir()
        if marker is not None:
            (root / name / ".expires").write_text(marker, encoding="utf-8")
    portal.sweep()
    for name in ("d" * 32, "e" * 32):
        assert float((root / name / ".expires").read_text(encoding="utf-8")) > time.time() + TTL - 60
        (root / name / ".expires").write_text("0", encoding="utf-8")
    portal.sweep()
    assert not any(p.name.endswith(("d" * 32, "e" * 32)) for p in root.iterdir())


def test_damaged_cookie_key_is_replaced_and_a_good_one_kept(tmp_path):
    from settlebot.portal.server import cookie_secret
    path = tmp_path / ".cookie-key"
    key = cookie_secret(path)
    assert len(key) == 64 and cookie_secret(path) == key
    path.write_text("", encoding="ascii")  # an empty key would let anyone sign a guest cookie
    assert len(cookie_secret(path)) == 64 and cookie_secret(path) != key


def test_export_rejected_during_check_creates_no_activity(portal):
    owner = portal.owner()
    run = start(owner, "/app", sample="bank-lines", mode="replay", slow=True)
    refused(owner.get(f"/app/api/runs/{run}/export"), 409)
    assert all(e["action"] != "Exported report" for e in owner.get("/activity").json())


def test_teams_keep_payment_history_but_private_practice_can_repeat(portal):
    owner = portal.owner()
    first = start(owner, "/app", sample="invoices", mode="fixtures")
    path = f"/app/api/runs/{first}"
    finish(owner, "/app", first)
    assert owner.post(f"{path}/decisions", json=PAY_LINE_1).json()["state"] == "APPROVED"
    assert owner.post(f"{path}/settle").status_code == 200
    assert finish(owner, "/app", first)["lines"][0]["payment"]["status"] == "CREATED"
    second = start(owner, "/app", sample="invoices", mode="fixtures")
    replayed = finish(owner, "/app", second)
    assert replayed["lines"][0]["outcome"] == "paid_elsewhere"
    refused(owner.post(f"/app/api/runs/{second}/decisions", json=PAY_LINE_1), 409)
    guest = portal.guest()
    for _ in range(2):
        demo = start(guest, "/demo", sample="invoices", mode="fixtures")
        finish(guest, "/demo", demo)
        base = f"/demo/api/runs/{demo}"
        assert guest.post(f"{base}/decisions", json={**PAY_LINE_1, "approver": "Demo"}).status_code == 200
        assert guest.post(f"{base}/settle").status_code == 200
        assert finish(guest, "/demo", demo)["lines"][0]["payment"]["status"] == "CREATED"


def test_team_refusal_survives_a_rerun(portal):
    owner = portal.owner()
    first = start(owner, "/app", sample="invoices", mode="fixtures")
    finish(owner, "/app", first)
    refused_payment = owner.post(f"/app/api/runs/{first}/decisions",
                                 json={**PAY_LINE_1, "approve": False, "reason": "Wrong amount"})
    assert refused_payment.json()["state"] == "REJECTED"
    second = start(owner, "/app", sample="invoices", mode="fixtures")
    assert finish(owner, "/app", second)["lines"][0]["outcome"] == "payment_rejected"
    refused(owner.post(f"/app/api/runs/{second}/decisions", json=PAY_LINE_1), 409)


def test_portal_downloads_and_paper_checks_stay_in_their_workspace(portal):
    owner = portal.owner()
    viewer = portal.join(owner, "viewer")
    other = portal.owner("other@example.com")
    run = start(owner, "/app", sample="invoices", mode="fixtures")
    finish(owner, "/app", run)
    for suffix in ("tally", "tally.xml", "results.xlsx", "export"):
        path = f"/app/api/runs/{run}/{suffix}"
        refused(other.get(path), 404)
        response = viewer.get(path)
        assert response.status_code == 200, response.content[:200]
        if suffix == "results.xlsx":
            assert response.content.startswith(b"PK")
    assert viewer.get("/app/api/holds").status_code == 200
    checks = viewer.get("/app/api/checks").json()
    assert checks
    for check in checks:
        target = f"/app/api/checks/{check['id']}"
        refused(viewer.post(target, json={"sample": True}), 403)
        assert owner.post(target, json={"sample": True}).status_code == 200
        assert owner.post(f"{target}/excel", json={"sample": True}).content.startswith(b"PK")
        for item in check["files"]:
            if item.get("sample"):
                assert viewer.get(f"{target}/samples/{item['key']}").status_code == 200
    assert owner.get("/tour.vtt").text.startswith("WEBVTT")
