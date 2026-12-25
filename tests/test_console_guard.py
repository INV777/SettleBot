"""Another web page open in the same browser must not be able to read or drive the console."""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient

from settlebot.config import ConfigError, load_config
from settlebot.web.app import create_app
from settlebot.web.guard import allowed_hosts, host_ok

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "settlebot" / "web" / "static"
EVIL = {"origin": "https://evil.example", "sec-fetch-site": "cross-site"}
STARTS = {"sample": "invoices", "mode": "fixtures"}


def make(tmp_path, monkeypatch, hosts=(), demo=False):
    for k in ("CRUSTDATA_API_KEY", "ANTHROPIC_API_KEY", "RAZORPAY_KEY_ID", "RAZORPAY_KEY_SECRET", "SETTLEBOT_DEMO"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.chdir(tmp_path)
    config = (ROOT / "config.yaml").read_text(encoding="utf-8")
    assert "allowed_hosts: []" in config
    path = tmp_path / "config.yaml"
    path.write_text(config.replace("allowed_hosts: []", f"allowed_hosts: {json.dumps(list(hosts))}")
                    .replace("data/vendor_master.json", (ROOT / "data" / "vendor_master.json").as_posix()), encoding="utf-8")
    return TestClient(create_app(data_dir=tmp_path / "data", config_path=path, demo=demo, seed=False))


@pytest.fixture
def client(tmp_path, monkeypatch):
    with make(tmp_path, monkeypatch) as c:
        yield c


# ---- another page's requests ------------------------------------------------------------------------------
@pytest.mark.parametrize("path", ["/api/runs/x/settle", "/api/runs/x/resume", "/api/runs/x/kill", "/api/runs/x/decisions",
                                  "/api/runs", "/api/imports?filename=a.csv", "/api/holds/clear"])
@pytest.mark.parametrize("headers", [
    EVIL,
    {"sec-fetch-site": "same-site", "origin": "http://localhost:3000"},     # another program's page on this computer
    {"origin": "https://evil.example"},                                     # a browser too old for Sec-Fetch-Site
    {"origin": "null"},                                                     # a sandboxed frame
    {"origin": "http://testserver.evil.example"},
])
def test_a_request_from_another_page_changes_nothing(client, path, headers):
    r = client.post(path, content=b"{}", headers=headers)
    assert r.status_code == 403 and "another web page" in r.json()["detail"]
    assert client.get("/api/runs").json() == [] and not list(client.app.state.paths.imports.iterdir())


@pytest.mark.parametrize("headers", [
    {},                                                                     # curl, a script
    {"origin": "http://testserver"},
    {"sec-fetch-site": "same-origin", "origin": "http://testserver"},
    {"sec-fetch-site": "same-origin", "origin": "https://a-proxy.example"},  # the browser knows best
])
def test_the_consoles_own_page_and_scripts_still_work(client, headers):
    r = client.post("/api/runs", json=STARTS, headers=headers)
    assert r.status_code == 201
    client.app.state.workers.kill(r.json()["run_id"])


# ---- a domain pointed at this computer (DNS rebinding) ----------------------------------------------------
def test_another_name_for_this_computer_is_refused_even_for_reading(client):
    for path in ("/api/runs", "/", "/healthz", "/openapi.json"):
        r = client.get(path, headers={"host": "evil.example:8000"})
        assert r.status_code == 421 and "evil.example" in r.json()["detail"]
    assert client.get("/api/runs", headers={"host": "127.0.0.1:8000"}).status_code == 200


@pytest.mark.parametrize("host, ok", [
    ("127.0.0.1:8000", True), ("[::1]:8000", True), ("192.168.1.5", True), ("localhost:8000", True), ("accounts-pc", True),
    ("Settlebot.Example.com:443", True), ("settlebot.example.com.", True),
    ("evil.example", False), ("127.0.0.1.evil.example", False), ("evil.settlebot.example.com", False),
    ("localhost.evil.example", False), ("", False), ("[::1", False), ("user@evil.example", False),
])
def test_which_names_the_console_answers_to(host, ok):
    assert host_ok(host, {"settlebot.example.com"}) is ok


def test_a_name_from_the_config_works(tmp_path, monkeypatch):
    with make(tmp_path, monkeypatch, hosts=["settlebot.example.com"]) as c:
        assert c.get("/api/runs", headers={"host": "settlebot.example.com"}).status_code == 200
        assert c.get("/api/runs", headers={"host": "other.example.com"}).status_code == 421


def test_the_public_demo_answers_to_any_name_but_not_to_other_pages(tmp_path, monkeypatch):
    with make(tmp_path, monkeypatch, demo=True) as c:
        assert c.get("/api/runs", headers={"host": "settlebot-demo.onrender.com"}).status_code == 200
        assert c.post("/api/runs", json=STARTS, headers=EVIL).status_code == 403


@pytest.mark.parametrize("bad", ["settlebot.example.com", ["https://settlebot.example.com"], ["a.example:8000"], ["*.example"],
                                 [""], [5]])
def test_a_host_list_that_would_not_do_what_it_says_is_refused(bad):
    with pytest.raises(ConfigError, match="allowed_hosts"):
        allowed_hosts({"console": {"allowed_hosts": bad}})


def test_a_config_from_before_this_setting_still_works():
    cfg = load_config(ROOT / "config.yaml")
    assert allowed_hosts(cfg) == set()
    cfg.pop("console")
    assert allowed_hosts(cfg) == set()


# ---- headers -----------------------------------------------------------------------------------------------
def test_every_answer_says_what_a_browser_may_do_with_it(client):
    for r in (client.get("/"), client.get("/static/app.js"), client.get("/api/runs"), client.get("/api/runs/none"),
              client.post("/api/runs", json=STARTS, headers=EVIL)):
        assert "script-src 'self';" in r.headers["content-security-policy"]
        assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
        assert (r.headers["x-content-type-options"], r.headers["x-frame-options"]) == ("nosniff", "DENY")
        assert r.headers["referrer-policy"] == "no-referrer"
    assert client.get("/api/runs").headers["cache-control"] == "no-store"
    assert "cache-control" not in client.get("/static/app.js").headers


def test_the_page_needs_nothing_its_policy_forbids(client):
    """An inline script, an inline style or a file from another site would silently stop working."""
    page, script = client.get("/").text, (STATIC / "app.js").read_text(encoding="utf-8")
    for text in (page, script):
        assert not re.search(r"\sstyle=|\son[a-z]+=\"|<style|<script(?![^>]*\ssrc=\"/static/)", text)
        assert not re.search(r"(src|href)=\"(https?:)?//[^\"]+\.(js|css|woff2?|png|svg)\"", text)


def test_the_api_page_loads_one_checked_version_of_its_viewer(client):
    r = client.get("/api/docs")
    tags = re.findall(r"<(?:script|link rel=\"stylesheet\")[^>]*cdn\.jsdelivr\.net/npm/swagger-ui-dist@[\d.]+/[^>]*>", r.text)
    assert len(tags) == 2 and all('integrity="sha384-' in t and 'crossorigin="anonymous"' in t for t in tags)
    assert "cdn.jsdelivr.net" in r.headers["content-security-policy"]
    assert "cdn.jsdelivr.net" not in client.get("/").headers["content-security-policy"]
