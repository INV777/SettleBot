"""Rehearse a backup and restore of the portal's data folder, offline and without Docker.

deploy/backup.sh stops the app, dumps PostgreSQL and archives this folder. Here the directory of people is the local
SQLite file inside the folder, so one archive holds both parts. This proves what the archive carries and that a site
started on a copy works. It does not exercise pg_dump, age or the scripts themselves: see deploy/DEPLOY.md.
"""
from __future__ import annotations

import gc
import io
import shutil
import tarfile
from contextlib import contextmanager

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient
from test_portal import (
    PASSWORD,
    PAY_LINE_1,
    VENDOR,
    Portal,
    finish,
    invitation,
    login,
    me,
    register,
    start,
    until,
)

from settlebot.portal import admin
from settlebot.portal.server import create_site, directory_url


@pytest.fixture(autouse=True)
def clean(tmp_path, monkeypatch):
    for name in ("CRUSTDATA_API_KEY", "ANTHROPIC_API_KEY", "RAZORPAY_KEY_ID", "RAZORPAY_KEY_SECRET", "SETTLEBOT_DEMO",
                 "SETTLEBOT_HOME", "SETTLEBOT_DATABASE_URL", "PUBLIC_ORIGIN", "ALLOW_SIGNUP"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)  # no .env here


@contextmanager
def running(folder):
    site = create_site(data_dir=folder, allow_create=True)
    with TestClient(site) as client:
        yield Portal(site, client.portal)


def look(folder):
    return admin.check(folder, directory_url(folder))


def test_restored_copy_keeps_people_reports_receipts_and_unfinished_work(tmp_path):
    live, restored = tmp_path / "live", tmp_path / "restored"
    with running(live) as portal:
        owner = portal.owner()
        reviewer = portal.join(owner, "reviewer")
        assert owner.post("/vendors", json=VENDOR).status_code == 201
        paid = start(owner, "/app", sample="invoices", mode="fixtures")
        finish(owner, "/app", paid)
        assert reviewer.post(f"/app/api/runs/{paid}/decisions", json=PAY_LINE_1).json()["state"] == "APPROVED"
        assert reviewer.post(f"/app/api/runs/{paid}/settle").status_code == 200
        before = finish(owner, "/app", paid)
        assert before["lines"][0]["payment"]["status"] == "CREATED"
        cut = start(owner, "/app", sample="bank-lines", mode="replay", slow=True)
        until(lambda: owner.get(f"/app/api/runs/{cut}").json()["lines"], "the slow run never started")
        session, history = owner.cookies["sb_session"], owner.get("/activity").json()

    # The app is stopped, as backup.sh does. The original then goes away, so nothing can lean on its paths.
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w:gz") as tar:
        tar.add(live, arcname=".")
    del portal, owner, reviewer

    def moved():
        gc.collect()  # Windows cannot rename a folder until the stopped site's database handles are closed
        try:
            return bool(live.rename(tmp_path / "gone"))
        except OSError:
            return False
    until(moved, "the stopped site still holds its files")
    restored.mkdir()
    archive.seek(0)
    with tarfile.open(fileobj=archive) as tar:
        tar.extractall(restored, filter="data")

    lines, problems = look(restored)
    assert problems == []
    assert "Directory: 1 workspace(s), 2 active member(s)" in lines
    assert "Team folders: 1 checked, 2 run(s), 1 simulated payment(s)" in lines

    with running(restored) as portal:
        owner = portal.browser()
        owner.cookies.set("sb_session", session)
        assert me(owner)["email"] == "owner@example.com"
        assert login(portal.browser(), "reviewer@example.com", PASSWORD).status_code == 200
        assert owner.get("/activity").json()[1:] == history  # one more entry: the sign-in just now
        assert "FICT-01" in {v["id"] for v in owner.get("/vendors").json()}
        after = owner.get(f"/app/api/runs/{paid}").json()
        assert (after["lines"], after["totals"]) == (before["lines"], before["totals"])
        # Settling again from the copy finds the same receipt and pays nothing more.
        assert owner.post(f"/app/api/runs/{paid}/settle").status_code == 200
        again = finish(owner, "/app", paid)
        assert again["lines"][0]["payment"] == before["lines"][0]["payment"] and again["totals"]["paid_twice"] == 0
        # The check that was cut off carries on from its saved steps.
        assert owner.post(f"/app/api/runs/{cut}/resume").status_code == 200
        done = finish(owner, "/app", cut)
        assert [ln["status"] for ln in done["lines"]] == ["VERIFIED", "VERIFIED", "HELD_DUPLICATE", "CANNOT_VERIFY"]
        assert done["totals"]["posted"] == 2 and done["totals"]["posted_twice"] == 0
    assert look(restored)[1] == []


def test_check_reports_damage_and_mismatched_parts_without_repairing_them(tmp_path):
    home = tmp_path / "home"
    with running(home) as portal:
        owner = portal.owner()
        run = start(owner, "/app", sample="invoices", mode="fixtures")
        finish(owner, "/app", run)
        assert owner.post(f"/app/api/runs/{run}/decisions", json=PAY_LINE_1).status_code == 200
        assert owner.post(f"/app/api/runs/{run}/settle").status_code == 200
        finish(owner, "/app", run)
        org = me(owner)["org"]
    team = home / "team" / org
    assert look(home)[1] == []

    def problems_after(change) -> str:
        copy = tmp_path / "copy"
        shutil.copytree(home, copy)
        try:
            change(copy)
            before = {p: p.read_bytes() for p in copy.rglob("*") if p.is_file() and not p.name.endswith(("-wal", "-shm"))}
            text = "\n".join(look(copy)[1])
            assert {p: p.read_bytes() for p in before} == before, "check must not change anything"
            assert "example.com" not in text and "Fictional" not in text
            return text
        finally:
            shutil.rmtree(copy, ignore_errors=True)

    folder = team.relative_to(home)
    assert "no matching receipt" in problems_after(lambda c: (c / folder / "fake_provider.db").unlink())
    assert "damaged" in problems_after(lambda c: (c / ".cookie-key").write_text(""))
    assert "missing" in problems_after(lambda c: (c / "directory.db").unlink())
    assert "vendor list" in problems_after(lambda c: (c / folder / "vendors.json").write_text("{"))
    assert "cannot be resumed" in problems_after(lambda c: shutil.rmtree(c / folder / "uploads"))
    assert "no checkpoint database" in problems_after(
        lambda c: [p.unlink() for p in (c / folder).glob("console.db*")])
    assert "different backups" in problems_after(lambda c: (c / folder).rename(c / "team" / ("f" * 32)))
    assert "checkpoint database" in problems_after(
        lambda c: (c / folder / "console.db").write_bytes(b"not a database" * 500))


def test_operator_can_let_a_locked_out_owner_back_in(tmp_path, monkeypatch, capsys):
    home = tmp_path / "home"
    monkeypatch.setenv("SETTLEBOT_HOME", str(home))
    assert admin.main(["check"]) == 1 and "no data folder" in capsys.readouterr().err
    with running(home) as portal:
        owner = portal.owner()
        assert admin.main(["password-link", "nobody@example.com"]) == 1
        capsys.readouterr()
        monkeypatch.setenv("PUBLIC_ORIGIN", "http://127.0.0.1:8788/")
        assert admin.main(["password-link", " Owner@Example.com "]) == 0
        address = capsys.readouterr().out.strip()
        assert address.startswith("http://127.0.0.1:8788/reset#")
        fresh = portal.browser()
        r = fresh.post("/auth/reset", json={"code": address.split("#")[1], "password": "new-fictional-phrase"})
        assert r.status_code == 200 and me(fresh)["role"] == "owner" and me(owner) is None
        log = [(e["actor"], e["action"]) for e in fresh.get("/activity").json()]
        assert ("Server operator", "Created password link") in log
        # A restored backup brings back sessions and links that were ended after it was made. This ends them all.
        token = invitation(fresh, "viewer")
        assert admin.main(["sign-out-everyone"]) == 0 and "in 1 workspace(s)" in capsys.readouterr().out
        assert me(fresh) is None
        assert register(portal.browser(), "late@example.com", invitation=token).status_code == 400
        assert login(fresh, "owner@example.com", "new-fictional-phrase").status_code == 200
        assert "Signed everyone out" in {e["action"] for e in fresh.get("/activity").json()}
    assert admin.main(["check"]) == 0 and "No problems found." in capsys.readouterr().out
