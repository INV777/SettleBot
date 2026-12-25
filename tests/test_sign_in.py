"""Sign-in for the console: off until the first person is added, and then every request needs someone who may make it."""
from __future__ import annotations

import re
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient

import main as cli
from settlebot import people as people_module
from settlebot.config import load_config
from settlebot.people import People, PeopleError, Tries, hash_password, password_matches
from settlebot.store import Store
from settlebot.web.app import create_app
from settlebot.web.sign_in import role_needed

ROOT = Path(__file__).resolve().parents[1]
PAGE = {"x-settlebot-owner": "a" * 32}          # the console's page sends this with every request
PASSWORDS = {"Asha Rao": "correct horse battery", "Ravi": "seven purple lorries", "Vera": "quiet mango orchard"}


@pytest.fixture(autouse=True)
def quick_hashes(monkeypatch):
    monkeypatch.setitem(people_module.SCRYPT, "n", 2**10)


@pytest.fixture
def app(tmp_path, monkeypatch):
    for k in ("CRUSTDATA_API_KEY", "ANTHROPIC_API_KEY", "RAZORPAY_KEY_ID", "RAZORPAY_KEY_SECRET", "SETTLEBOT_DEMO"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.chdir(tmp_path)
    return create_app(data_dir=tmp_path / "data", config_path=ROOT / "config.yaml", demo=False)


@pytest.fixture
def staff(app):
    people = People(Store(app.state.paths.db))
    for name, role in (("Asha Rao", "admin"), ("Ravi", "approver"), ("Vera", "viewer")):
        people.add(name, role, PASSWORDS[name])
    return people


def enter(app, name, password=None):
    c = TestClient(app, headers=PAGE)
    r = c.post("/api/session", json={"name": name, "password": password or PASSWORDS[name]})
    assert r.status_code == 200, r.text
    return c


def finished(c, sample="invoices", mode="fixtures"):
    run = c.post("/api/runs", json={"sample": sample, "mode": mode}).json()["run_id"]
    end = time.time() + 90
    while time.time() < end:
        d = c.get(f"/api/runs/{run}").json()
        if d["status"] == "DONE" and not d["worker"]["running"]:
            return run
        time.sleep(0.2)
    raise AssertionError("the run did not finish")


def approve(c, run, **body):
    return c.post(f"/api/runs/{run}/decisions", json={"line": 1, "action": "PAY", "approve": True, **body})


# ---- off, as before --------------------------------------------------------------------------------------
def test_without_people_nothing_changes(app):
    c = TestClient(app)
    assert c.get("/api/session").json() == {"sign_in": False, "name": None, "role": None}
    run = finished(c)
    assert approve(c, run).status_code == 400                       # nobody signed in and no name typed
    assert approve(c, run, approver="Asha").json()["state"] == "APPROVED"
    assert c.post("/api/session", json={"name": "a", "password": "b"}).status_code == 409


def test_the_public_demo_never_asks(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    demo = create_app(data_dir=tmp_path / "d", config_path=ROOT / "config.yaml", demo=True, seed=False)
    People(Store(demo.state.paths.db)).add("Asha Rao", "admin", PASSWORDS["Asha Rao"])
    c = TestClient(demo)
    assert c.get("/api/runs").status_code == 200 and c.get("/api/session").status_code == 404


# ---- on --------------------------------------------------------------------------------------------------
def test_every_address_of_the_api_needs_a_session(app, staff):
    """Read from the app itself, so an address added later is covered too."""
    c, checked = TestClient(app, headers=PAGE), 0
    for template, methods in app.openapi()["paths"].items():
        path = re.sub(r"\{[^}]+\}", "x", template)
        for method in methods:
            if path == "/api/session":
                continue
            assert c.request(method.upper(), path).status_code == 401, (method, path)
            checked += 1
    assert checked > 15
    assert c.get("/").status_code == c.get("/healthz").status_code == c.get("/static/app.js").status_code == 200
    assert c.get("/static/../api/runs").status_code in (401, 404) and c.get("/api/runs/").status_code == 401
    assert c.get("/openapi.json").status_code == 401


def test_a_decision_carries_the_name_of_whoever_is_signed_in(app, staff):
    """Anyone could type any name before, so one person could also be both approvers of a large payment."""
    ravi = enter(app, " RAVI ", PASSWORDS["Ravi"])                  # however the name is typed
    run = finished(ravi)
    assert approve(ravi, run, approver="The CFO").json()["state"] == "APPROVED"
    (row,) = staff.store.q("SELECT approver FROM approvals")
    assert row["approver"] == "Ravi"
    assert ravi.get(f"/api/runs/{run}").json()["meta"]["started_by"] == "Ravi"


def test_a_large_payment_needs_two_people_not_two_names(app, staff, tmp_path, monkeypatch):
    config = tmp_path / "two.yaml"
    config.write_text((ROOT / "config.yaml").read_text(encoding="utf-8")
                      .replace("{action: PAY, min_amount_inr: 100000, approvers: 2}", "{action: PAY, min_amount_inr: 1, approvers: 2}")
                      .replace("data/vendor_master.json", (ROOT / "data" / "vendor_master.json").as_posix()), encoding="utf-8")
    assert load_config(config)["approvals"]["rules"][1]["min_amount_inr"] == 1
    app = create_app(data_dir=tmp_path / "data", config_path=config, demo=False)
    ravi, asha = enter(app, "Ravi"), enter(app, "Asha Rao")
    run = finished(ravi)
    assert approve(ravi, run).json()["state"] == "PENDING"
    assert approve(ravi, run, approver="Asha Rao").status_code == 409
    assert approve(asha, run).json()["state"] == "APPROVED"


@pytest.mark.parametrize("method, path, role", [
    ("GET", "/api/runs/x/results.xlsx", "viewer"), ("POST", "/api/runs", "approver"), ("POST", "/api/imports", "approver"),
    ("POST", "/api/runs/x/decisions", "approver"), ("POST", "/api/runs/x/settle", "approver"),
    ("POST", "/api/runs/x/resume", "approver"), ("POST", "/api/runs/x/kill", "admin"), ("POST", "/api/holds/clear", "admin"),
    ("DELETE", "/api/anything-new", "approver"),
])
def test_what_each_role_may_do(app, staff, method, path, role):
    assert role_needed(method, path) == role
    for name, has in (("Vera", "viewer"), ("Ravi", "approver"), ("Asha Rao", "admin")):
        allowed = people_module.ROLES.index(has) >= people_module.ROLES.index(role)
        r = enter(app, name).request(method, path, json={})
        assert (r.status_code == 403) is not allowed, (name, r.status_code)
        if not allowed:
            assert f"signed in as {has}" in r.json()["detail"]


def test_a_request_without_the_pages_own_header_is_refused(app, staff):
    """A page on another port of this computer is "same site", so the browser sends it the cookie. It can't add a header."""
    c = enter(app, "Ravi")
    del c.headers["x-settlebot-owner"]
    r = c.post("/api/runs/x/settle")
    assert r.status_code == 403 and "didn't come from the console's page" in r.json()["detail"]
    assert c.post("/api/session", content=b'{"name":"Ravi","password":"x"}', headers={"content-type": "text/plain"}).status_code == 422
    preflight = c.options("/api/runs/x/settle", headers={"origin": "http://localhost:3000", "access-control-request-method": "POST",
                                                         "access-control-request-headers": "x-settlebot-owner"})
    assert "access-control-allow-origin" not in preflight.headers


# ---- sessions ---------------------------------------------------------------------------------------------
def test_the_cookie_is_out_of_reach_and_the_store_keeps_only_its_hash(app, staff):
    r = TestClient(app).post("/api/session", json={"name": "Ravi", "password": PASSWORDS["Ravi"]})
    cookie = r.headers["set-cookie"]
    assert "HttpOnly" in cookie and "SameSite=strict" in cookie and "Secure" not in cookie
    token = r.cookies["settlebot_session"]
    assert token not in " ".join(str(tuple(x)) for x in staff.store.q("SELECT * FROM sessions"))
    behind_https = TestClient(app).post("/api/session", json={"name": "Ravi", "password": PASSWORDS["Ravi"]},
                                        headers={"x-forwarded-proto": "https"})
    assert "Secure" in behind_https.headers["set-cookie"]


def test_a_session_ends_when_it_should(app, staff):
    def works(c):
        return c.get("/api/runs").status_code == 200

    c = enter(app, "Ravi")
    token = c.cookies["settlebot_session"]
    c.delete("/api/session")
    assert not works(TestClient(app, cookies={"settlebot_session": token}))        # signing out ends it on the server
    c = enter(app, "Ravi")
    with staff.store.tx() as db:
        db.execute("UPDATE sessions SET expires_at=?", (time.time() - 1,))
    assert not works(c)
    for change in ({"password": "another long password"}, {"role": "viewer"}, {"active": False}):
        c = enter(app, "Vera")
        staff.change("Vera", **change)
        assert not works(c), change
        staff.change("Vera", active=True, password=PASSWORDS["Vera"])


def test_guessing_is_slowed_down_and_says_nothing_about_who_exists(app, staff, monkeypatch):
    c = TestClient(app)
    known, unknown = (c.post("/api/session", json={"name": n, "password": "wrong"}) for n in ("Ravi", "Nobody"))
    assert (known.status_code, known.json()) == (unknown.status_code, unknown.json()) and known.status_code == 401
    for _ in range(9):
        c.post("/api/session", json={"name": " RAVI ", "password": "wrong"})
    right = c.post("/api/session", json={"name": "Ravi", "password": PASSWORDS["Ravi"]})
    assert right.status_code == 429
    enter(app, "Asha Rao")                                           # others are not held up
    now = time.monotonic()
    monkeypatch.setattr(people_module.time, "monotonic", lambda: now + 301)
    enter(app, "Ravi")


def test_guesses_sent_all_at_once_are_counted_too(app, staff):
    """80 at once had 49 of them checked, because each was counted only after its password had been."""
    with ThreadPoolExecutor(16) as pool:
        codes = list(pool.map(lambda n: TestClient(app).post("/api/session", json={"name": "Ravi", "password": f"guess {n}"})
                              .status_code, range(16)))
    assert (codes.count(401), codes.count(429)) == (10, 6)
    for _ in range(12):   # signing in is no wrong try, however often
        enter(app, "Asha Rao")


def test_tries_forget_old_names():
    tries = Tries()
    assert not tries.must_wait("x" * 10_000)
    assert max(map(len, tries.failed)) == 60


# ---- people and passwords ---------------------------------------------------------------------------------
def test_passwords_are_salted_hashes():
    a, b = hash_password("correct horse battery"), hash_password("correct horse battery")
    assert a != b and "correct" not in a and password_matches("correct horse battery", a) and not password_matches("Correct horse battery", a)


@pytest.mark.parametrize("name, role, password, says", [
    ("ASHA  rao", "viewer", "another long password", "already there"),        # one person, however the name is typed
    ("Mina", "owner", "another long password", "role must be"),
    ("Mina", "viewer", "short", "at least 12"), ("Mina", "viewer", "aaaaaaaaaaaaaa", "too easy"),
    ("Mina Shah", "viewer", "mina shah 2026", "too easy"), ("\u200b", "viewer", "another long password", "1 to 60"),
])
def test_who_can_be_added(staff, name, role, password, says):
    with pytest.raises(PeopleError, match=says):
        staff.add(name, role, password)


def test_there_is_always_an_admin_while_sign_in_is_on(app, staff):
    for change in ({"role": "approver"}, {"active": False}):
        with pytest.raises(PeopleError, match="only admin"):
            staff.change("Asha Rao", **change)
    staff.change("Ravi", active=False)
    staff.change("Vera", active=False)
    assert staff.sign_in_on()
    staff.change("Asha Rao", active=False)                          # the last one left: this turns sign-in off
    assert not staff.sign_in_on() and TestClient(app).get("/api/runs").status_code == 200
    with pytest.raises(PeopleError, match="must be an admin"):
        staff.change("Vera", active=True)


# ---- the terminal ------------------------------------------------------------------------------------------
def test_the_people_command(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(people_module.getpass, "getpass", lambda prompt: "correct horse battery")
    data = ["--data-dir", str(tmp_path / "data")]
    assert cli.main(["people", "add", "Vera", "--role", "viewer", *data]) == 4
    assert "Add an admin first" in capsys.readouterr().err
    assert cli.main(["people", "add", "Asha", "--role", "admin", *data]) == 0
    out = capsys.readouterr().out
    assert "Sign-in is on" in out and str(tmp_path / "data" / "console.db") in out   # a mistyped folder shows
    assert cli.main(["people", "set-role", "Nobody", "--role", "admin", *data]) == 4
    assert cli.main(["people", "disable", "Asha", *data]) == 0
    assert "Sign-in is off" in capsys.readouterr().out
    kept = sqlite3.connect(tmp_path / "data" / "console.db").execute("SELECT password FROM people").fetchone()[0]
    assert kept.startswith("scrypt$")


def test_the_terminal_does_not_get_round_sign_in(app, staff, tmp_path, capsys):
    """`approve --approver Asha` on the console's own state file would sign as anyone."""
    run = finished(enter(app, "Ravi"))
    db = ["--db", str(app.state.paths.db), "--out", str(tmp_path / "out"), "--config", str(ROOT / "config.yaml")]
    assert cli.main(["approve", "--run-id", run, "--line", "1", "--yes", "--approver", "Asha Rao", *db]) == 4
    assert cli.main(["holds", "--clear", "V001", "--reason", "x", "--approver", "Asha Rao", *db]) == 4
    assert "Decide in the web console" in capsys.readouterr().err
    assert staff.store.q("SELECT 1 FROM approvals") == []
    assert cli.main(["holds", *db]) == 0 and cli.main(["report", "--run-id", run, *db]) == 0


def test_opening_the_console_to_the_network_without_sign_in_warns(tmp_path, monkeypatch, capsys):
    import uvicorn
    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: None)
    monkeypatch.chdir(tmp_path)
    args = ["console", "--data-dir", str(tmp_path / "data"), "--config", str(ROOT / "config.yaml")]
    cli.main([*args, "--host", "0.0.0.0"])
    assert "WARNING" in capsys.readouterr().err
    cli.main(args)
    assert capsys.readouterr().err == ""
    People(Store(tmp_path / "data" / "console.db")).add("Asha", "admin", "correct horse battery")
    cli.main([*args, "--host", "0.0.0.0"])
    assert capsys.readouterr().err == ""
