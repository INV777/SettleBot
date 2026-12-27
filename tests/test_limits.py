"""Small files that describe huge tables, and the cost of the lists that open pages keep asking for."""
from __future__ import annotations

import io
import json
import time
import zipfile

import pytest

from settlebot import approvals, importer
from settlebot.config import load_config
from settlebot.importer import MAX_COLUMNS, MAX_SHEETS, analyse, read_tables
from settlebot.report import line_outcomes
from settlebot.store import Store, now_iso
from settlebot.web import workers as workers_module
from settlebot.web.workers import Paths, Workers


def workbook(fill) -> bytes:
    import openpyxl
    wb = openpyxl.Workbook()
    fill(wb)
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def test_workbook_that_unpacks_to_far_more_is_refused_unread(monkeypatch):
    data = workbook(lambda wb: wb.active.append(["Date", "Narration", "Withdrawal"]))
    out = io.BytesIO(data)
    with zipfile.ZipFile(out, "a", zipfile.ZIP_DEFLATED) as z, z.open("xl/padding.xml", "w") as f:
        for _ in range(160):
            f.write(b" " * 1_000_000)
    assert len(out.getvalue()) < 2_000_000 < importer.MAX_UNPACKED_BYTES  # it passes the upload size limit
    monkeypatch.setattr("openpyxl.load_workbook", lambda *a, **k: pytest.fail("it must not be opened"))
    with pytest.raises(ValueError, match="unpacks to more than 100 MB"):
        read_tables(out.getvalue(), "bomb.xlsx")


def test_one_cell_in_the_last_column_does_not_widen_every_row():
    def fill(wb):
        for r in range(1, 2001):
            wb.active.cell(row=r, column=16384, value=1)
    began = time.monotonic()
    with pytest.raises(ValueError, match=f"more than {MAX_COLUMNS} columns"):
        read_tables(workbook(fill), "wide.xlsx")
    assert time.monotonic() - began < 20


def test_formatting_out_to_the_last_column_is_not_data():
    """A row formatted from end to end is common in real files, and must still be read."""
    from openpyxl.styles import Font

    def fill(wb):
        for r, row in enumerate([["Date", "Narration", "Withdrawal"], ["03/10/2026", "AWS EMEA", 18500]], start=1):
            wb.active.append(row)
            wb.active.cell(row=r, column=16384).font = Font(bold=True)
    [sheet] = read_tables(workbook(fill), "formatted.xlsx")
    assert [len(r) for r in sheet.rows] == [3, 3]
    assert [ln["description"] for ln in analyse([sheet], "formatted.xlsx").lines] == ["AWS EMEA"]


@pytest.mark.parametrize("data", [
    b"1," * 300 + b"1\n",
    b"<table><tr>" + b"<td>1</td>" * 300 + b"</tr></table>",
])
def test_wide_text_and_web_tables_are_refused(data):
    with pytest.raises(ValueError, match="columns"):
        read_tables(data, "wide")


def test_too_many_sheets_or_tables_are_refused():
    with pytest.raises(ValueError, match=f"more than {MAX_SHEETS} sheets"):
        read_tables(workbook(lambda wb: [wb.create_sheet() for _ in range(MAX_SHEETS)]), "many.xlsx")
    with pytest.raises(ValueError, match="sheets or tables"):
        read_tables(b"<table><tr><td>1</td></tr></table>" * (MAX_SHEETS + 1), "many.xls")
    page = b"<table></table>" * 100 + b"<table><tr><td>Date</td><td>x</td></tr></table>"  # layout only
    assert [s.name for s in read_tables(page, "page.xls")] == ["Table 101"]


def test_many_number_columns_without_headings_ask_a_person_quickly():
    """Guessing among them took time that grew with the cube of their number: minutes for a file under 2 MB."""
    row = "03/10/2026,PAYMENT TO SOMEONE," + ",".join(str(n + 1) for n in range(100))
    began = time.monotonic()
    r = analyse(read_tables(("\n".join([row] * 3000)).encode(), "numbers.csv"), "numbers.csv")
    assert time.monotonic() - began < 20
    assert not r.lines and any("money going out" in p for p in r.problems)
    assert any("100 columns of numbers" in n for n in r.notes)
    chosen = analyse(read_tables(("\n".join([row] * 3)).encode(), "n.csv"), "n.csv",
                     {"mapping": {"date": 0, "description": 1, "amount": 2}})
    assert len(chosen.lines) == 3  # a person's choice still works


def test_run_list_reads_only_files_that_changed(tmp_path, monkeypatch):
    paths = Paths(tmp_path)
    paths.make()
    workers = Workers(paths, tmp_path / "config.yaml")
    for n in range(5):
        workers.save_meta({"run_id": f"r{n}", "created_at": f"2026-10-0{n + 1}", "kills": 0})
    assert [m["run_id"] for m in workers.all_meta()] == ["r4", "r3", "r2", "r1", "r0"]

    read = []
    real = json.loads
    monkeypatch.setattr(workers_module.json, "loads", lambda text: read.append(1) or real(text))
    workers.all_meta()[0]["kills"] = 99  # a caller's change must not leak into the next answer
    assert workers.all_meta()[0]["kills"] == 0 and read == []
    workers.save_meta({"run_id": "r2", "created_at": "2026-10-03", "kills": 1})
    assert {m["run_id"]: m["kills"] for m in workers.all_meta()}["r2"] == 1 and len(read) == 1
    # Another process's change is noticed too, and a deleted run disappears.
    Workers(paths, tmp_path / "config.yaml").save_meta({"run_id": "r1", "created_at": "2026-10-02", "kills": 12})
    workers.meta_path("r0").unlink()
    assert {m["run_id"]: m["kills"] for m in workers.all_meta()} == {"r4": 0, "r3": 0, "r2": 1, "r1": 12}


def test_outcomes_of_a_long_run_take_a_fixed_number_of_queries(tmp_path):
    """The list of runs asks for these for every run it shows, every three seconds on every open page."""
    cfg = load_config()
    store = Store(tmp_path / "s.db")

    def add(run, lines):
        with store.tx() as c:
            for n in range(1, lines + 1):
                c.execute("INSERT INTO items (run_id, item_key, line_no, kind, raw_json, status, decision_json, updated_at)"
                          " VALUES (?,?,?,?,?,?,?,?)",
                          (run, f"{run}-{n}", n, "invoice", json.dumps({"amount_inr": 100}), "VERIFIED",
                           json.dumps({"extra": {"vendor_id": "V1"}}), now_iso()))

    def queries(run):
        items, seen = store.items(run), []
        store.conn.set_trace_callback(seen.append)
        try:
            return line_outcomes(store, cfg, run, items), len(seen)
        finally:
            store.conn.set_trace_callback(None)
    try:
        add("short", 2)
        add("long", 200)
        approvals.record(store, "long", "long-1", "PAY", "a", True)
        approvals.record(store, "long", "long-2", "PAY", "a", False)
        # The first request builds the payment index. Compare both runs with the index warm.
        _, cold = queries("short")
        (_, few), (outcomes, many) = queries("short"), queries("long")
        assert cold == few + 1
        # Includes payments and journal entries in *other* files, plus SQLite's data version.
        assert few == many <= 10
        assert (outcomes[1], outcomes[2], outcomes[3]) == (("verified", "pay"), ("payment_rejected", None),
                                                           ("verified", "decide"))
        with store.tx() as c:  # a vendor put on hold afterwards is still seen
            c.execute("INSERT INTO vendor_holds (vendor_id, check_id, status, reason, do_not_pay, raised_at)"
                      " VALUES ('V1', 'c', 'struck_off', 'x', 1, ?)", (now_iso(),))
        with_holds, count = queries("long")
        assert with_holds[3] == ("held", None)
        assert count == cold  # the new hold invalidates the index
    finally:
        store.close()
