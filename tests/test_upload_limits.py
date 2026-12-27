"""A small file must not be able to tie up the server or fill its memory, and a real export must still be read."""
from __future__ import annotations

import io
import json
import threading
import time
import zipfile
from pathlib import Path

import openpyxl
import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient

from settlebot import importer
from settlebot.importer import SYNONYMS, TooBig, _field_scores, analyse, norm_header, parse_amount, read_tables
from settlebot.web import app as console
from settlebot.web.app import create_app

ROOT = Path(__file__).resolve().parents[1]
NS = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
OWNER = {"x-settlebot-owner": "a" * 32}


def workbook(sheet_rows: str, dimension: str = "", strings: bytes = b"") -> bytes:
    """A one-sheet workbook with the sheet's XML as given: openpyxl would never write these."""
    out = io.BytesIO()
    wb = openpyxl.Workbook()
    wb.active.append(["Date"])
    wb.save(out)
    done = io.BytesIO()
    with zipfile.ZipFile(out) as src, zipfile.ZipFile(done, "w", zipfile.ZIP_DEFLATED) as z:
        for part in src.namelist():
            body = src.read(part)
            if part == "xl/worksheets/sheet1.xml":
                body = f"<worksheet {NS}>{dimension}<sheetData>{sheet_rows}</sheetData></worksheet>".encode()
            z.writestr(part, body)
        if strings:
            z.writestr("xl/sharedStrings.xml", strings)
    return done.getvalue()


def cell(ref: str, value: str) -> str:
    return f'<c r="{ref}" t="inlineStr"><is><t>{value}</t></is></c>'


def quickly(work, seconds=20):
    """Run work in a thread: on main some of these never end, and a test must not hang on them."""
    out: list = []

    def go():
        try:
            out.append(work())
        except Exception as e:  # noqa: BLE001 - handed to the test
            out.append(e)

    t = threading.Thread(target=go, daemon=True)
    t.start()
    t.join(seconds)
    assert out, f"still working after {seconds} seconds"
    return out[0]


@pytest.mark.parametrize("rows, dimension", [
    (f'<row r="1">{cell("A1", "Date")}</row><row r="1048576">{cell("XFD1048576", "x")}</row>', '<dimension ref="A1:XFD1048576"/>'),
    ("".join(f'<row r="{i}">{cell(f"XFD{i}", "x")}</row>' for i in range(1, 3000)), ""),
    (f'<row r="1">{cell("A1", "Date")}</row><row r="999999999999">{cell("A999999999999", "x")}</row>', ""),
])
def test_a_tiny_workbook_that_claims_a_huge_sheet_is_refused(rows, dimension):
    """Under 30 KB each. The first two kept a server thread busy for more than 90 seconds."""
    data = workbook(rows, dimension)
    assert len(data) < 30_000
    assert isinstance(quickly(lambda: read_tables(data, "x.xlsx")), TooBig)


def test_a_workbook_that_unpacks_to_too_much_is_refused_before_it_is_unpacked(monkeypatch):
    monkeypatch.setattr(importer, "MAX_UNPACKED_BYTES", 5_000_000)
    data = workbook(f'<row r="1">{cell("A1", "Date")}</row>', strings=f"<sst {NS}>".encode() + b" " * 6_000_000 + b"</sst>")
    assert len(data) < 30_000
    monkeypatch.setattr(openpyxl, "load_workbook", lambda *a, **k: pytest.fail("unpacked"))
    with pytest.raises(TooBig, match="unpacks to more than 5 MB"):
        read_tables(data, "x.xlsx")


def test_a_wrong_sheet_size_no_longer_hides_the_data():
    """Some programs write A1:A1 whatever the sheet holds. Every column but the first was lost."""
    rows = (f'<row r="1">{cell("A1", "Date")}{cell("B1", "Narration")}{cell("C1", "Withdrawal")}</row>'
            f'<row r="2">{cell("A2", "01/10/2026")}{cell("B2", "UPI SWIGGY")}{cell("C2", "500.00")}</row>')
    (line,) = analyse(read_tables(workbook(rows, '<dimension ref="A1:A1"/>'), "x.xlsx"), "x.xlsx").lines
    assert (line["description"], line["amount_inr"]) == ("UPI SWIGGY", 500.0)


@pytest.mark.parametrize("data, says", [
    (("a," * 300 + "b\n").encode(), "more than 200 columns"),
    (b"<html>" + b"<table><tr><td>date</td></tr></table>" * 300, "more than 200 sheets"),
    (b"a,b,c,d,e\n" * 250_000, None),                      # rows past the limit are not even counted: `cut` says so
])
def test_the_same_limits_hold_for_text_files(data, says):
    if says:
        with pytest.raises(TooBig, match=says):
            read_tables(data, "x.csv")
    else:
        assert read_tables(data, "x.csv")[0].cut


def test_cells_are_counted_across_sheets_and_long_text_counts_more():
    rows = "a,b\n" * 60
    assert len(read_tables(rows.encode(), "x.csv", max_cells=120)) == 1
    with pytest.raises(TooBig, match="more than 119 cells"):
        read_tables(rows.encode(), "x.csv", max_cells=119)
    with pytest.raises(TooBig):
        read_tables(("x" * 450 + ",b\n").encode() * 60, "x.csv", max_cells=300)


def test_a_very_long_description_is_shortened_and_said_to_be():
    csv = f"Date,Narration,Withdrawal\n01/10/2026,{'NEFT ' * 200},500\n02/10/2026,UPI SWIGGY,600\n"
    res = analyse(read_tables(csv.encode(), "x.csv"), "x.csv")
    assert [len(ln["description"]) <= 501 for ln in res.lines] == [True, True] and res.lines[0]["description"].endswith("…")
    assert any("1 cell is longer than 500 characters" in n for n in res.notes)


def test_an_amount_cut_short_is_never_read_as_an_amount():
    csv = f"Date,Narration,Withdrawal\n01/10/2026,UPI A,1{' ' * 600}99\n02/10/2026,UPI B,{'1' * 600}\n03/10/2026,UPI C,5\n"
    assert [ln["amount_inr"] for ln in analyse(read_tables(csv.encode(), "x.csv"), "x.csv").lines] == [5.0]


# ---- rules that took minutes on a crafted cell or sheet --------------------------------------------------
def test_an_amount_full_of_spaces_is_read_at_once():
    assert quickly(lambda: parse_amount("1" + " " * 60_000 + "x"), 5) == (None, None)


@pytest.mark.parametrize("text, want", [
    ("500.00 Dr", (500.0, "DR")), ("500.00Dr", (500.0, "DR")), ("500.00(Dr)", (500.0, "DR")), ("500.00 (Cr.)", (500.0, "CR")),
    ("(860.50) CR", (-860.5, "CR")), ("1,18,500.00  dr.", (118500.0, "DR")), ("DR", (None, None)), ("ABCDR", (None, None)),
    ("500 USDR", (None, None)), ("5-DR", (None, None)), ("500.00", (500.0, None)),
])
def test_debit_and_credit_markers_are_read_as_before(text, want):
    assert parse_amount(text) == want


def test_headings_are_matched_as_whole_words():
    assert all(norm_header(s) == s for syns in SYNONYMS.values() for s in syns)   # so a plain search for " word " is enough
    assert _field_scores("Withdrawal Amt. (INR)")["debit"] == 100
    assert _field_scores("Total Amount Due")["amount"] < 100 and "amount" not in _field_scores("Amounts")
    assert _field_scores("amount " * 100) == {}


def test_many_number_columns_without_headings_are_left_to_a_person():
    csv = "\n".join(",".join([f"{i % 28 + 1:02d}/10/2026", "x"] + [str((i * 7 + c * 13) % 991) for c in range(40)]) for i in range(3000))
    res = quickly(lambda: analyse(read_tables(csv.encode(), "x.csv"), "x.csv"))
    assert res.problems == ["Choose the column with the money going out (withdrawals or amount)."]


# ---- the console ------------------------------------------------------------------------------------------
@pytest.fixture(params=[False, True], ids=["local", "demo"])
def client(request, tmp_path, monkeypatch):
    for k in ("CRUSTDATA_API_KEY", "ANTHROPIC_API_KEY", "RAZORPAY_KEY_ID", "RAZORPAY_KEY_SECRET", "SETTLEBOT_DEMO"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(console, "LOCAL_MAX_FILE_BYTES", 3_000_000)
    with TestClient(create_app(data_dir=tmp_path / "data", config_path=ROOT / "config.yaml", demo=request.param, seed=False)) as c:
        yield c


@pytest.mark.parametrize("path", ["/api/imports?filename=x.csv", "/api/runs", "/api/runs/x/settle", "/nowhere"])
@pytest.mark.parametrize("declared", [True, False], ids=["declared", "chunked"])
def test_a_body_over_the_limit_is_stopped_while_it_arrives(client, path, declared):
    """The whole body was read into memory first: 400 MB took the server from 74 to 834 MB before it was refused."""
    sent = []

    def chunks():
        for _ in range(200):
            sent.append(1)
            yield b"x" * 100_000

    r = client.post(path, headers=OWNER, **({"content": b"x" * 4_600_000} if declared else {"content": chunks()}))
    if path in ("/api/imports?filename=x.csv", "/api/runs") or declared:
        assert r.status_code == 413 and "MB can be read here" in r.json()["detail"]
    else:
        assert r.status_code in (404, 409, 413)          # nothing reads this body, so nothing keeps it
    assert not list(client.app.state.paths.imports.iterdir())


def test_a_file_within_the_limits_still_becomes_a_run(client):
    csv = b"Date,Narration,Withdrawal\n01/10/2026,RAZ*SWIGGY BLR,500\n"
    imp = client.post("/api/imports?filename=s.csv", content=csv, headers=OWNER).json()
    assert imp["line_count"] == 1 and imp["problems"] == []
    r = client.post("/api/runs", json={"import_id": imp["import_id"], "mode": "replay"}, headers=OWNER)
    assert r.status_code == 201
    client.app.state.workers.kill(r.json()["run_id"])


def test_the_page_says_why_a_file_was_refused(client):
    r = client.post("/api/imports?filename=x.xlsx", content=workbook(f'<row r="1">{cell("ZZ1", "x")}</row>'), headers=OWNER)
    assert r.status_code == 400 and "more than 200 columns" in r.json()["detail"]
    assert not list(client.app.state.paths.imports.iterdir())


def test_an_upload_nobody_used_is_deleted(client):
    """It holds bank details. Outside the demo it stayed on disk for good."""
    imports, demo = client.app.state.paths.imports, client.app.state.demo
    csv = b"Date,Narration,Withdrawal\n01/10/2026,RAZ*SWIGGY BLR,500\n"
    old = client.post("/api/imports?filename=old.csv", content=csv, headers=OWNER).json()["import_id"]
    new = client.post("/api/imports?filename=new.csv", content=csv, headers=OWNER).json()["import_id"]
    meta = json.loads((imports / f"{old}.json").read_text(encoding="utf-8"))
    meta["created_ts"] = time.time() - (3700 if demo else 86_500)
    (imports / f"{old}.json").write_text(json.dumps(meta), encoding="utf-8")
    client.get("/api/runs", headers=OWNER)
    assert {p.stem for p in imports.iterdir()} == {new}


def test_files_are_read_one_at_a_time(client, monkeypatch):
    busy, go = threading.Event(), threading.Event()
    reader = "read_apart" if client.app.state.demo else "read_tables"
    real = getattr(console, reader)

    def slow(*a, **k):
        busy.set()
        go.wait(20)
        return real(*a, **k)

    monkeypatch.setattr(console, reader, slow)
    monkeypatch.setattr(console, "FILE_WAIT_SECONDS", 0.2)
    csv = b"Date,Narration,Withdrawal\n01/10/2026,RAZ*SWIGGY BLR,500\n"
    first: list = []
    t = threading.Thread(target=lambda: first.append(client.post("/api/imports?filename=a.csv", content=csv, headers=OWNER)))
    t.start()
    assert busy.wait(20)
    second = client.post("/api/imports?filename=b.csv", content=csv, headers=OWNER)
    go.set()
    t.join()
    assert second.status_code == 503 and "still reading another file" in second.json()["detail"]
    assert first[0].status_code == 201


def test_the_demo_says_before_the_run_that_a_file_is_too_long(client):
    csv = b"Date,Narration,Withdrawal\n" + b"".join(b"01/10/2026,UPI SHOP %d,100\n" % i for i in range(301))
    imp = client.post("/api/imports?filename=s.csv", content=csv, headers=OWNER).json()
    assert imp["line_count"] == 301
    assert imp["problems"] == (["The demo takes up to 300 lines per file."] if client.app.state.demo else [])
