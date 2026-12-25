"""What every check shares: finding them, reading files, sourced rules, and the command, console and Excel views."""
from __future__ import annotations

import base64
import io
import json
from datetime import date
from decimal import Decimal
from pathlib import Path

import openpyxl
import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient

from settlebot.checks import SAMPLES, all_checks, cli, run_check
from settlebot.checks.files import Column, Problem, Upload, paise, read
from settlebot.checks.rules import Rules, load_rules
from settlebot.checks.view import Group, Line, Result, money, rupees
from settlebot.checks.workbook import workbook
from settlebot.web.app import create_app

ROOT = Path(__file__).resolve().parents[1]
CHECKS = all_checks()
COLUMNS = (Column("no", "Bill number", ("bill no", "bill number")), Column("day", "Bill date", ("bill date",), "date"),
           Column("amount", "Amount", ("total", "amount"), "money"), Column("ok", "Approved", ("approved",), "yesno", False))


def table(text: str, **kw):
    return read(Upload("bills.csv", text.encode()), "Bills", COLUMNS, **kw)


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for k in ("CRUSTDATA_API_KEY", "ANTHROPIC_API_KEY", "SETTLEBOT_DEMO"):
        monkeypatch.delenv(k, raising=False)
    with TestClient(create_app(data_dir=tmp_path / "data", config_path=ROOT / "config.yaml", demo=True, seed=False)) as c:
        yield c


def test_there_is_a_check_and_its_samples_say_they_are_invented():
    assert CHECKS
    for c in CHECKS.values():
        assert {f.name for f in (SAMPLES / c.id).iterdir()} == {f.sample for f in c.files}


@pytest.mark.parametrize("check", CHECKS.values(), ids=lambda c: c.id)
def test_every_check_runs_on_its_samples_and_shows_everywhere(check, client, capsys, tmp_path):
    res = run_check(check, None)
    d = json.loads(json.dumps(res.to_dict(), default=str))
    assert d["sample"] and d["lines"] and d["headline"] and d["rules"] and d["as_of"] == check.sample_as_of.isoformat()
    assert sum(g["count"] for g in d["groups"]) == len(d["lines"])
    assert all(len(ln["cells"]) == len(d["columns"]) for ln in d["lines"]) and all(ln["why"] for ln in d["lines"])
    assert "not tax or legal advice" in d["disclaimer"]

    assert client.post(f"/api/checks/{check.id}", json={"sample": True}).json() == d
    listed = next(c for c in client.get("/api/checks").json() if c["id"] == check.id)
    for f in listed["files"]:
        assert client.get(f"/api/checks/{check.id}/samples/{f['key']}").content == check.samples()[f["key"]].data

    # The same files sent as someone's own give the same lines, without the "sample" mark.
    files = {k: {"name": u.name, "data": base64.b64encode(u.data).decode()} for k, u in check.samples().items()}
    own = client.post(f"/api/checks/{check.id}", json={"files": files, "as_of": d["as_of"]}).json()
    assert own["lines"] == d["lines"] and not own["sample"]
    book = client.post(f"/api/checks/{check.id}/excel", json={"files": files, "as_of": d["as_of"]})
    wb = openpyxl.load_workbook(io.BytesIO(book.content))
    assert len(list(wb.worksheets[0].iter_rows())) == len(d["lines"]) + 1 and {"Rules used", "About"} <= set(wb.sheetnames)
    assert not list((tmp_path / "data").rglob("*.bin")) and client.get("/api/runs").json() == []   # nothing is kept

    assert cli.main([check.id, "--sample", "--details", "--excel", str(tmp_path / "out.xlsx")]) == 0
    out = capsys.readouterr().out
    assert "invented sample data" in out and "Rules used" in out and (tmp_path / "out.xlsx").exists()


@pytest.mark.parametrize("check", CHECKS.values(), ids=lambda c: c.id)
def test_every_rule_has_a_source_and_dates(check):
    for r in load_rules(check.id).cite():
        assert r["source"].startswith(("https://", "Your own setting")) and r["basis"], r
        assert date(2000, 1, 1) < date.fromisoformat(r["effective_from"]) <= date.fromisoformat(r["checked_on"]), r


def test_a_rule_without_a_source_or_date_stops_the_check():
    good = {"name": "Rate", "value": 2, "source": "https://example.org", "effective_from": date(2026, 4, 1), "checked_on": date(2026, 12, 1)}
    assert Rules({"rules": {"rate": good}}, "x").number("rate") == 2
    for broken in ({**good, "source": ""}, {**good, "effective_from": "soon"}, {k: v for k, v in good.items() if k != "checked_on"}):
        with pytest.raises(Problem):
            Rules({"rules": {"rate": broken}}, "x")
    with pytest.raises(Problem):
        Rules({"rules": {"rate": good}}, "x")["other"]
    for value in (-1, True, "lots", float("nan")):
        with pytest.raises(Problem):
            Rules({"rules": {"rate": {**good, "value": value}}}, "x").number("rate")


def test_files_are_read_by_their_headings_and_bad_cells_never_count_as_zero():
    t = table("Statement of bills,,,\nBill No,Bill Date,Amount (₹),Approved\nA-1,25-12-2026,\"1,18,000.50\",Yes\nA-2,31/12/2026,12O00,no\n"
              ",,,\nTotal,,118000.50,\n")
    assert [r.no for r in t.rows] == [3, 4]
    assert (t.rows[0]["amount"], t.rows[0]["day"], t.rows[0]["ok"]) == (11800050, date(2026, 12, 25), True)
    assert t.rows[1]["amount"] is None and t.rows[1].bad == {"amount": "12O00"} and t.rows[1]["ok"] is False


def test_a_missing_column_or_an_empty_file_is_named():
    with pytest.raises(Problem, match="no column for Bill date, Amount"):
        table("Bill No,Name\nA-1,x\n")
    with pytest.raises(Problem, match="no rows"):
        table("Bill No,Bill Date,Amount\n")
    assert table("Bill No,Bill Date,Amount\n", empty_ok=True).rows == []
    for junk in (b"", b"PK\x03\x04 not a workbook"):
        with pytest.raises(Problem):
            read(Upload("x.xlsx", junk), "Bills", COLUMNS)


def test_money_is_exact_and_written_the_indian_way():
    assert (paise("1.005"), paise(Decimal("2.675")), paise(0.1 + 0.2)) == (101, 268, 30)
    assert [rupees(p) for p in (0, 99900, 123456789, -5000000)] == ["₹0", "₹999", "₹12,34,567.89", "-₹50,000"]


def test_excel_never_runs_text_from_a_file():
    res = Result("x", "y", [Group("a", "A", "good")], [("Bill", "text"), ("Amount", "money")], [Line("a", ["=HYPERLINK(1)", money(150)], "ok")])
    ws = openpyxl.load_workbook(io.BytesIO(workbook(res))).worksheets[0]
    assert (ws["A2"].data_type, ws["A2"].value, ws["B2"].value) == ("s", "=HYPERLINK(1)", 1.5)


def test_the_api_refuses_what_it_cannot_use(client):
    first = next(iter(CHECKS))
    url = f"/api/checks/{first}"
    assert client.post("/api/checks/nothing", json={"sample": True}).status_code == 404
    assert client.get(f"{url}/samples/..%2f..%2fconfig").status_code == 404
    for body in ({}, {"files": {}}, {"files": {"other": {"name": "x", "data": "QQ=="}}}, {"files": {"other": "x"}}, {"sample": True, "as_of": "x"}, []):
        assert client.post(url, json=body).status_code == 400, body
    assert client.post(url, content=b"not json").status_code == 400
    assert client.post(url, content=b"x" * 3_000_000).status_code == 413


def test_the_command_lists_checks_and_explains_what_it_needs(capsys):
    assert cli.main([]) == 0
    listed = capsys.readouterr().out
    assert all(c in listed for c in CHECKS)
    first = next(iter(CHECKS.values()))
    assert cli.main([first.id]) == 2 and f"--{first.files[0].key} FILE" in capsys.readouterr().err
    assert cli.main([first.id, f"--{first.files[0].key}", "no-such-file.csv"]) == 2
