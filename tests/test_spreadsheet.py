"""The Excel file of a run's results: the same lines and outcomes as the console, safe to open."""
from __future__ import annotations

import io
import json
import time
from datetime import datetime
from pathlib import Path

import openpyxl
from fastapi.testclient import TestClient

import main
from settlebot import approvals
from settlebot.config import load_config
from settlebot.payments import FakeProvider
from settlebot.report import build_report, line_outcomes
from settlebot.runner import Runner, settle_run
from settlebot.spreadsheet import results_workbook
from settlebot.store import Store
from settlebot.web.app import create_app

ROOT = Path(__file__).resolve().parents[1]
INVOICES = ROOT / "tests" / "fixtures" / "invoices_sample.json"


def rows_of(data):
    sheet = openpyxl.load_workbook(io.BytesIO(data))["Lines"]
    head, *rest = sheet.iter_rows(values_only=True)
    return [dict(zip(head, r, strict=True)) for r in rest]


def run(tmp_path, batch, run_id="r"):
    cfg = {**load_config(ROOT / "config.yaml"), "vendor_master": str(ROOT / "data" / "vendor_master.json")}
    store = Store(tmp_path / "s.db")
    runner = Runner(store, cfg, run_id, batch, {"sources": ["fake"], "no_llm": True, "out_dir": str(tmp_path / "o")})
    runner.run()
    return cfg, store, runner


def book(cfg, store, run_id="r", facts=()):
    items = store.items(run_id)
    return results_workbook(build_report(store, run_id), line_outcomes(store, cfg, run_id, items), items, list(facts))


def test_every_line_with_what_happened_to_it(tmp_path):
    cfg, store, runner = run(tmp_path, INVOICES)
    key = store.items("r")[0]["item_key"]
    assert rows_of(book(cfg, store))[0]["Waiting for"] == "A person's approval"
    approvals.record(store, "r", key, "PAY", "asha", True, "Checked with stores")
    settle_run(runner, FakeProvider(tmp_path / "p.db"))
    rows = rows_of(book(cfg, store))
    report = build_report(store, "r")["lines"]
    assert [r["Line"] for r in rows] == [r["line"] for r in report]
    first = rows[0]
    assert first["Result"] == "Paid" and first["Waiting for"] in (None, "") and first["In the books"] == "Yes"
    assert first["Amount (INR)"] == 48000 and isinstance(first["Date"], datetime)
    assert first["Decisions"] == "Approved by asha: Checked with stores"
    assert first["Payment"].startswith("Order ") and "(simulated)" in first["Payment"]
    held = next(r for r, src in zip(rows, report, strict=True) if src["status"] == "HELD_FRAUD")
    assert held["Result"] == "Held" and held["Why"] and held["In the books"] == "No" and not held["Payment"]


def test_text_from_a_file_is_never_a_formula_and_odd_values_still_save(tmp_path):
    lines = [{"date": "2026-10-03", "description": '=HYPERLINK("https://example.com","Pay here")', "amount_inr": 10},
             {"date": "03/10/2026", "description": "+91 bell \x07 \u0915\u092e\u0932", "amount_inr": 11.005},
             {"date": "", "description": "x" * 40_000, "amount_inr": 12},
             {"date": "", "description": "#N/A", "amount_inr": 13}, {"date": "", "description": "odd \uffff end", "amount_inr": 14}]
    (tmp_path / "b.json").write_text(json.dumps(lines), encoding="utf-8")
    cfg, store, _ = run(tmp_path, tmp_path / "b.json")
    data = book(cfg, store, facts=[("Run", "=1+1")])
    wb = openpyxl.load_workbook(io.BytesIO(data))
    assert not [c for ws in wb for row in ws.iter_rows() for c in row if c.data_type in ("f", "e")]
    rows = rows_of(data)
    assert rows[0]["Description"] == lines[0]["description"] and rows[1]["Description"] == "+91 bell  \u0915\u092e\u0932"
    assert rows[1]["Date"] == "03/10/2026" and len(rows[2]["Description"]) == 32_000
    assert rows[3]["Description"] == "#N/A" and rows[4]["Description"] == "odd  end"


def test_the_terminal_writes_it_and_says_the_data_was_not_live(tmp_path, capsys):
    db, out, target = str(tmp_path / "s.db"), str(tmp_path / "o"), tmp_path / "results.xlsx"
    common = ["--db", db, "--out", out, "--config", str(ROOT / "config.yaml")]
    main.main(["run", str(INVOICES), "--run-id", "t", "--fake", *common])
    assert main.main(["report", "--run-id", "t", "--excel", str(target), *common]) == 0
    about = dict(openpyxl.load_workbook(target)["About this run"].iter_rows(values_only=True))
    assert "not a live check" in about["Data used"] and about["Run ID"] == "t"
    assert main.main(["report", "--run-id", "t", "--excel", str(tmp_path), *common]) == 2      # a folder can't be written
    assert "can't write" in capsys.readouterr().err


def test_the_console_gives_a_private_run_only_to_its_owner(tmp_path, monkeypatch):
    for k in ("CRUSTDATA_API_KEY", "ANTHROPIC_API_KEY", "RAZORPAY_KEY_ID", "RAZORPAY_KEY_SECRET"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.chdir(tmp_path)
    app = create_app(data_dir=tmp_path / "data", config_path=ROOT / "config.yaml", demo=True)
    mine, other = {"x-settlebot-owner": "a" * 20}, {"x-settlebot-owner": "b" * 20}
    line = {"date": "2026-10-03", "description": "SWIGGY", "amount_inr": 10}
    with TestClient(app) as c:
        r = c.post("/api/runs", json={"lines": [line], "mode": "replay", "label": "Mine"}, headers=mine)
        assert r.status_code == 201, r.text
        url = f"/api/runs/{r.json()['run_id']}/results.xlsx"
        assert c.get(url, headers=other).status_code == c.get(url).status_code == 404
        for _ in range(100):
            got = c.get(url, headers=mine)
            if got.status_code == 200:
                break
            assert got.status_code == 409     # the worker has not created the run yet
            time.sleep(0.1)
        assert got.headers["content-disposition"].endswith('.xlsx"') and rows_of(got.content)[0]["Description"] == "SWIGGY"
        assert c.get("/api/runs/none/results.xlsx", headers=mine).status_code == 404


def test_the_file_waits_until_every_line_of_the_run_is_saved(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("settlebot.web.workers.Workers.start", lambda *a, **k: None)     # the test plays the worker
    app = create_app(data_dir=tmp_path / "data", config_path=ROOT / "config.yaml", demo=False)
    lines = [{"date": "2026-10-03", "description": f"SWIGGY {n}", "amount_inr": 10} for n in (1, 2)]
    with TestClient(app) as c:
        run_id = c.post("/api/runs", json={"lines": lines, "mode": "replay"}).json()["run_id"]
        url, store = f"/api/runs/{run_id}/results.xlsx", Store(app.state.paths.db)
        assert c.get(url).status_code == 409
        store.create_run(run_id, "sha", "in.json", {})
        for n, line in enumerate(lines, 1):
            assert c.get(url).status_code == 409           # an Excel file with lines missing would look complete
            store.upsert_item(run_id, f"key{n}", n, "bank_line", line)
        assert [r["Description"] for r in rows_of(c.get(url).content)] == ["SWIGGY 1", "SWIGGY 2"]
