"""Web console: the API drives real worker processes (main.py run), offline, with no keys."""
from __future__ import annotations

import json
import sqlite3
import time
from collections import Counter
from pathlib import Path

import pytest

fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from settlebot import rechecks  # noqa: E402
from settlebot.config import load_config  # noqa: E402
from settlebot.store import Store, now_iso  # noqa: E402
from settlebot.vendors import load_vendor_master  # noqa: E402
from settlebot.web.app import _run_outcomes, create_app  # noqa: E402
from settlebot.web.workers import Paths, Workers  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]


class ConsoleClient(TestClient):
    data_dir: Path   # where the console keeps its state file and uploads


@pytest.fixture
def client(tmp_path, monkeypatch):
    for k in ("CRUSTDATA_API_KEY", "ANTHROPIC_API_KEY", "RAZORPAY_KEY_ID", "RAZORPAY_KEY_SECRET", "SETTLEBOT_DEMO"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.chdir(tmp_path)  # no .env here
    app = create_app(data_dir=tmp_path / "data", config_path=ROOT / "config.yaml", demo=False)
    with ConsoleClient(app) as c:
        c.data_dir = tmp_path / "data"
        yield c


def wait_idle(c, run_id, timeout=90):
    end = time.time() + timeout
    while time.time() < end:
        d = c.get(f"/api/runs/{run_id}").json()
        if not d["worker"]["running"] and d["status"] in ("DONE", "LIMIT_REACHED"):
            return d
        time.sleep(0.3)
    raise AssertionError(f"run {run_id} did not finish: {d['status']} {d['worker']}")


def start(c, **body):
    r = c.post("/api/runs", json=body)
    assert r.status_code == 201, r.text
    return r.json()["run_id"]


def statuses(d):
    return {l["line"]: l["status"] for l in d["lines"]}


def test_bank_lines_replay_end_to_end(client):
    run = start(client, sample="bank-lines", mode="replay")
    d = wait_idle(client, run)
    assert statuses(d) == {1: "VERIFIED", 2: "VERIFIED", 3: "HELD_DUPLICATE", 4: "CANNOT_VERIFY"}
    assert d["totals"]["total_cost_inr"] == 0 and d["totals"]["replay"]["credits"] > 0
    assert d["unit_economics"]["live_cost_estimate_inr"] > 0
    assert d["unit_economics"]["finished_lines"] == 2 and d["unit_economics"]["revenue_inr"] == 24.0

    # Every cited passage is in the stored response the API hands back.
    cite = d["lines"][0]["citations"][0]
    ev = client.get(f"/api/runs/{run}/evidence/{cite['evidence_id']}").json()
    assert cite["field_or_passage"][:40] in ev["body"]
    assert client.get(f"/api/runs/{run}/evidence/nope").status_code == 404
    # The page names the source in plain words: in the explanation, and (from /api/info) above the stored response.
    assert "A Crustdata web search result states" in d["lines"][0]["explanation"]
    assert client.get("/api/info").json()["source_labels"][ev["source"]] == "Crustdata web search"

    calls = client.get(f"/api/runs/{run}/ledger").json()
    assert calls and {c["provider"] for c in calls} == {"crustdata-replay"}
    # The list of calls names each step and call in plain words (from /api/info), not "resolve" / "web_search_live".
    info = client.get("/api/info").json()
    assert Counter((info["step_labels"][c["step"]], info["call_labels"][c["op"]]) for c in calls) == {
        ("Look up payee", "Company identify"): 3, ("Look up payee", "Web search"): 3}

    # Release the duplicate: it is posted once, by a settle worker. Before anyone approves, the page is told where:
    # under the payee and account of line 2, which it repeats.
    aws = {"payee": "Amazon Web Services EMEA SARL", "account": "6420 Cloud hosting"}
    assert d["pending"] == [{"line": 3, "action": "RELEASE_HOLD", "amount_inr": 18500.0, "need": 1, "have": [],
                             "posts_to": aws}]
    r = client.post(f"/api/runs/{run}/decisions",
                    json={"line": 3, "action": "RELEASE_HOLD", "approve": True, "approver": "Asha"})
    assert r.json()["state"] == "APPROVED"
    assert client.post(f"/api/runs/{run}/settle").status_code == 200
    d = wait_idle(client, run)
    assert d["totals"]["posted"] == 3 and d["totals"]["posted_twice"] == 0
    # A person released line 3, so it is posted but never charged.
    assert d["lines"][2]["charge"] is None and d["unit_economics"]["finished_lines"] == 2
    # It is in the books where the page said it would be, line 2's payee and account, and the page gets them to show
    # on its row.
    assert d["lines"][2]["posted_to"] == aws == {"payee": d["lines"][1]["payee"], "account": d["lines"][1]["account"]}
    assert d["lines"][2]["payee"] is None and d["lines"][3]["posted_to"] is None   # line 4 was never posted


def test_console_lookalike_comparisons_show_only_the_relevant_pair(client):
    run = start(client, sample="invoices", mode="fixtures")
    lines = wait_idle(client, run)["lines"]
    assert "comparison" not in lines[0]  # clean
    assert "comparison" not in lines[1]  # changed bank details
    assert lines[4]["comparison"] == {"kind": "domain", "received": "vrlgr0up.in", "known": "vrlgroup.in"}
    assert lines[5]["comparison"] == {"kind": "name", "received": "VRL Logistlcs Limited",
                                     "known": "VRL Logistics Limited"}


def test_invoice_is_paid_once_however_often_you_settle(client):
    run = start(client, sample="invoices", mode="fixtures")
    d = wait_idle(client, run)
    assert statuses(d) == {1: "VERIFIED", 2: "HELD_FRAUD", 3: "HELD_DUPLICATE", 4: "CANNOT_VERIFY",
                           5: "HELD_FRAUD", 6: "HELD_FRAUD"}
    # Bank account numbers never leave the server unmasked.
    line1 = d["lines"][0]
    assert line1["bank_account"]["account"].endswith("0001") and "50100123450001" not in str(d)

    assert client.post(f"/api/runs/{run}/settle").status_code == 200   # nothing approved: nothing paid
    d = wait_idle(client, run)
    assert d["lines"][0]["payment"] is None

    ok = client.post(f"/api/runs/{run}/decisions", json={"line": 1, "action": "PAY", "approve": True, "approver": "Asha"})
    assert ok.json()["state"] == "APPROVED"
    again = client.post(f"/api/runs/{run}/decisions", json={"line": 1, "action": "PAY", "approve": True, "approver": "Asha"})
    assert again.status_code == 409
    for _ in range(2):
        assert client.post(f"/api/runs/{run}/settle").status_code == 200
        d = wait_idle(client, run)
    assert d["lines"][0]["payment"]["status"] == "CREATED" and d["totals"]["paid_twice"] == 0
    orders = sqlite3.connect(client.data_dir / "fake_provider.db").execute("SELECT COUNT(*) FROM orders").fetchone()[0]
    assert orders == 1
    # The list of calls says what paying did, in plain words: asked the provider first, placed one order, then counted
    # the orders there. Settling again soon after counts again, in case the provider's list was behind.
    info = client.get("/api/info").json()
    paying = [(info["step_labels"][c["step"]], info["call_labels"][c["op"]], c["provider"])
              for c in client.get(f"/api/runs/{run}/ledger").json() if c["step"] == "pay"]
    assert paying == [("Pay", "Look for an order already placed", "fake"), ("Pay", "Place the order", "fake"),
                      ("Pay", "Count the orders placed", "fake"), ("Pay", "Count the orders placed", "fake")]
    assert d["lines"][0]["payment"]["orders"] == 1 and d["totals"]["payments_not_counted"] == 0
    # Charged once, when it was paid, however often the settle worker ran.
    assert d["lines"][0]["charge"]["outcome"] == "paid" and d["unit_economics"]["finished_lines"] == 1
    db = sqlite3.connect(client.data_dir / "console.db", isolation_level=None)
    assert db.execute("SELECT COUNT(*) FROM charges").fetchone()[0] == 1
    # A worker killed right after paying never reaches its own metering, and the page then offers nothing to run
    # again. Showing the run, with no worker running, charges what is finished.
    db.execute("DELETE FROM charges")
    assert client.get(f"/api/runs/{run}").json()["unit_economics"]["finished_lines"] == 1
    assert db.execute("SELECT COUNT(*) FROM charges").fetchone()[0] == 1
    db.close()


def test_a_real_double_payment_is_reported(client, tmp_path):
    """"paid_twice" counted this run's payment rows per line, which the table's key caps at one, so it could never be
    anything but 0. It now comes from the provider's own orders. Here the provider, like Razorpay, holds two orders with
    one receipt (the simulated provider's own table refuses that)."""
    run = start(client, sample="invoices", mode="fixtures")
    wait_idle(client, run)
    key = Store(tmp_path / "data" / "console.db").items(run)[0]["item_key"]
    con = sqlite3.connect(tmp_path / "data" / "fake_provider.db")
    con.execute("CREATE TABLE orders (id TEXT, receipt TEXT, amount INTEGER, notes TEXT, created_at TEXT)")
    con.executemany("INSERT INTO orders VALUES (?, ?, 4800000, '{}', 'x')", [(i, "sb_" + key[:32]) for i in ("o1", "o2")])
    con.commit()
    con.close()
    client.post(f"/api/runs/{run}/decisions", json={"line": 1, "action": "PAY", "approve": True, "approver": "Asha"})
    assert client.post(f"/api/runs/{run}/settle").status_code == 200
    d = wait_idle(client, run)
    assert d["totals"]["paid_twice"] == 1 and d["lines"][0]["payment"]["orders"] == 2


def test_crash_the_worker_then_resume(client, tmp_path):
    run = start(client, sample="bank-lines", mode="replay", slow=True)
    end = time.time() + 30
    while time.time() < end:  # wait until a lookup is in flight, then kill mid-step
        d = client.get(f"/api/runs/{run}").json()
        if any(s["status"] == "STARTED" and s["step"] == "resolve" for l in d["lines"] for s in l["steps"]):
            break
        time.sleep(0.1)
    killed = client.post(f"/api/runs/{run}/kill")
    if killed.status_code == 200:
        d = client.get(f"/api/runs/{run}").json()
        assert d["status"] == "RUNNING" and not d["worker"]["running"]
        # The page is told what the crash cut off (read here from the steps table itself), which resuming redoes.
        db = sqlite3.connect(tmp_path / "data" / "console.db")
        cut = [{"line": n, "step": s} for n, s in db.execute(
            "SELECT i.line_no, s.step FROM steps s JOIN items i ON i.run_id = s.run_id AND i.item_key = s.item_key "
            "WHERE s.run_id=? AND s.status='STARTED' ORDER BY i.line_no", (run,))]
        db.close()
        assert d["recovery"] == {"can_resume": True, "cut_off_steps": cut, "payments_in_flight": []}
        assert d["meta"]["killed_last"] and d["meta"]["kills"] == 1 and d["meta"]["resumes"] == 0
        assert client.post(f"/api/runs/{run}/kill").status_code == 409     # nothing left to kill
        assert client.post(f"/api/runs/{run}/resume").status_code == 200
    d = wait_idle(client, run)
    assert d["recovery"] == {"can_resume": False, "cut_off_steps": [], "payments_in_flight": []}
    assert not d["meta"]["killed_last"]
    assert statuses(d) == {1: "VERIFIED", 2: "VERIFIED", 3: "HELD_DUPLICATE", 4: "CANNOT_VERIFY"}
    assert d["totals"]["posted"] == 2 and d["totals"]["posted_twice"] == 0
    assert d["unit_economics"]["finished_lines"] == 2 and d["unit_economics"]["revenue_inr"] == 24.0
    # Same calls as a clean run: a cut-off call is made again, nothing finished is repeated.
    fresh = [c for c in client.get(f"/api/runs/{run}/ledger").json() if not c["cache_hit"]]
    assert len(fresh) == 6


def test_a_restarted_console_sees_the_worker_the_old_one_left(client, tmp_path):
    """Workers were tracked in the console's memory only, so a console that was killed and started again offered "Resume"
    and "Pay approved invoices" for a run whose worker was still going, and started a second one beside it."""
    run = start(client, sample="bank-lines", mode="replay", slow=True)
    end = time.time() + 30
    while time.time() < end and client.get(f"/api/runs/{run}").json()["status"] != "RUNNING":
        time.sleep(0.05)
    # A second console on the same data stands in for the restarted one: it knows nothing of the first one's worker.
    with TestClient(create_app(data_dir=tmp_path / "data", config_path=ROOT / "config.yaml", demo=False)) as again:
        d = again.get(f"/api/runs/{run}").json()
        assert d["worker"] == {"running": True, "ours": False, "kind": "run", "exit_code": None}
        assert not d["recovery"]["can_resume"]
        listed = next(r for r in again.get("/api/runs").json() if r["run_id"] == run)
        assert listed["worker"]["running"]
        assert again.post(f"/api/runs/{run}/resume").status_code == 409
        assert again.post(f"/api/runs/{run}/settle").status_code == 409
        refused = again.post(f"/api/runs/{run}/kill")
        assert refused.status_code == 409 and "outside this console" in refused.json()["detail"]
        # Once that worker dies, however it dies, the restarted console can resume the run.
        assert client.post(f"/api/runs/{run}/kill").status_code == 200
        d = again.get(f"/api/runs/{run}").json()
        assert not d["worker"]["running"] and d["recovery"]["can_resume"]
        assert again.post(f"/api/runs/{run}/resume").status_code == 200
        d = wait_idle(again, run)
        assert d["totals"]["posted"] == 2 and d["totals"]["posted_twice"] == 0


def test_payment_cut_off_by_a_crash_can_be_resumed_and_is_paid_once(client, tmp_path):
    """Crashing the worker mid-payment used to leave the console with nothing to press: the run itself was finished,
    so there was no Resume button, and the started payment hid "Pay approved invoices". The run now reports the
    payment as cut off and can be resumed, and resuming adopts the order the provider already has."""
    run = start(client, sample="invoices", mode="fixtures")
    wait_idle(client, run)
    ok = client.post(f"/api/runs/{run}/decisions", json={"line": 1, "action": "PAY", "approve": True, "approver": "Asha"})
    assert ok.json()["state"] == "APPROVED"
    # Pay in slow motion (the console's own option), so the simulated provider holds the order open long enough to
    # crash the worker after the provider has it and before SettleBot has recorded it: the moment a naive retry pays
    # twice. Switched on after checking, so the test doesn't wait through a slow verification as well.
    runs = Workers(Paths(tmp_path / "data"), ROOT / "config.yaml")   # the console's own run files
    meta = runs.load_meta(run)
    assert meta
    runs.save_meta({**meta, "slow": True})
    assert client.post(f"/api/runs/{run}/settle").status_code == 200

    provider_db = tmp_path / "data" / "fake_provider.db"

    def provider_orders():
        if not provider_db.exists():
            return 0
        con = sqlite3.connect(provider_db, timeout=30)
        try:
            return con.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
        except sqlite3.OperationalError:  # the worker hasn't created the table yet
            return 0
        finally:
            con.close()

    end = time.time() + 30
    while time.time() < end and provider_orders() == 0:
        time.sleep(0.02)
    assert provider_orders() == 1
    assert client.post(f"/api/runs/{run}/kill").status_code == 200

    d = client.get(f"/api/runs/{run}").json()
    assert d["status"] == "DONE" and not d["worker"]["running"]
    assert d["lines"][0]["payment"]["status"] == "IN_FLIGHT"
    assert d["recovery"] == {"can_resume": True, "cut_off_steps": [], "payments_in_flight": [1]}
    listed = next(r for r in client.get("/api/runs").json() if r["run_id"] == run)
    assert listed["payments_in_flight"] == [1]   # the list of runs says "Stopped mid-payment", not "Finished"

    # A re-check now puts the vendor on hold. A resumed worker would send nothing for it (settle_run leaves a held
    # vendor's payment in flight), so the page doesn't offer a resume that changes nothing, until a person clears it.
    store, cfg = Store(tmp_path / "data" / "console.db"), load_config(ROOT / "config.yaml")
    vendor = load_vendor_master({**cfg, "vendor_master": ROOT / cfg["vendor_master"]})["V001"]  # relative to the repo
    # Timestamps have one-second resolution, and billing counts a hold raised in the second a payment started as
    # raised before it (never charged). Raise this one in a later second: after the payment started, so still charged.
    started = store.one("SELECT created_at FROM payments WHERE run_id=?", (run,))
    assert started
    while now_iso() <= started["created_at"]:
        time.sleep(0.05)
    struck_off = rechecks.VendorStatus("struck_off", vendor["legal_name"], None, None)
    assert rechecks.record_answer(store, "test-check", vendor, struck_off)["hold"] == "do_not_pay"
    held = client.get(f"/api/runs/{run}").json()
    assert held["recovery"] == {"can_resume": False, "cut_off_steps": [], "payments_in_flight": []}
    assert next(r for r in client.get("/api/runs").json() if r["run_id"] == run)["payments_in_flight"] == []
    assert rechecks.clear_holds(store, "V001", "Asha", "Confirmed with the vendor by phone") == 1
    assert client.get(f"/api/runs/{run}").json()["recovery"]["payments_in_flight"] == [1]

    assert client.post(f"/api/runs/{run}/resume").status_code == 200
    d = wait_idle(client, run)
    assert d["recovery"] == {"can_resume": False, "cut_off_steps": [], "payments_in_flight": []}
    assert d["lines"][0]["payment"]["status"] == "CREATED"
    assert d["totals"]["orders_adopted_after_crash"] == 1 and d["totals"]["paid_twice"] == 0
    assert provider_orders() == 1                # found at the provider and adopted, never placed again
    info = client.get("/api/info").json()        # ... which the list of calls says in plain words
    paying = [info["call_labels"][c["op"]] for c in client.get(f"/api/runs/{run}/ledger").json() if c["step"] == "pay"]
    assert paying[-3:] == ["Look for an order already placed", "Adopt the order already placed",
                           "Count the orders placed"]
    assert d["lines"][0]["charge"]["outcome"] == "paid" and d["unit_economics"]["finished_lines"] == 1
    listed = next(r for r in client.get("/api/runs").json() if r["run_id"] == run)
    assert listed["payments_in_flight"] == []


def test_list_of_runs_says_what_was_paid_released_and_waiting(client, tmp_path):
    """The list of runs used to count only the verdicts from checking: "1 verified, 4 held" after the invoice was
    paid, and the same after a duplicate was released, with nothing to say a run had decisions waiting. It now says
    where each line ended up, and what is waiting for a person, as the run page does."""
    invoices = start(client, sample="invoices", mode="fixtures")
    bank = start(client, sample="bank-lines", mode="replay")
    lines = json.loads((ROOT / "tests" / "fixtures" / "invoices_sample.json").read_text(encoding="utf-8"))
    rejected = start(client, lines=lines, mode="fixtures")   # the same invoices in another file
    for run in (invoices, bank, rejected):
        wait_idle(client, run)

    def listed(run):
        r = next(r for r in client.get("/api/runs").json() if r["run_id"] == run)
        assert client.get(f"/api/runs/{run}").json()["outcomes"] == r["outcomes"]   # the run page counts the same
        return r["outcomes"], r["waiting"]

    def decide(run, line, action, approve):
        r = client.post(f"/api/runs/{run}/decisions",
                        json={"line": line, "action": action, "approve": approve, "approver": "Asha"})
        assert r.status_code == 200, r.text

    # Invoices: line 1 is verified and needs a payment approval, line 3 is a duplicate a person may release.
    assert listed(invoices) == ({"verified": 1, "held": 4, "cannot_verify": 1}, {"decide": 2})

    # A payment a person rejected is not "verified": it will not be paid. (Decided before the first run pays line 1:
    # both runs have the same invoice, so once one of them has paid it, the other is asked nothing about it.)
    decide(rejected, 1, "PAY", False)
    assert listed(rejected) == ({"payment_rejected": 1, "held": 4, "cannot_verify": 1}, {"decide": 1})

    # A re-check puts line 1's vendor on hold: its invoice is held, and no payment approval is asked for it.
    store, cfg = Store(tmp_path / "data" / "console.db"), load_config(ROOT / "config.yaml")
    vendor = load_vendor_master({**cfg, "vendor_master": ROOT / cfg["vendor_master"]})["V001"]
    struck_off = rechecks.VendorStatus("struck_off", vendor["legal_name"], None, None)
    assert rechecks.record_answer(store, "test-check", vendor, struck_off)["hold"] == "do_not_pay"
    assert listed(invoices) == ({"held": 5, "cannot_verify": 1}, {"decide": 1})
    assert rechecks.clear_holds(store, "V001", "Asha", "Confirmed with the vendor by phone") == 1

    decide(invoices, 1, "PAY", True)
    assert listed(invoices) == ({"verified": 1, "held": 4, "cannot_verify": 1}, {"decide": 1, "pay": 1})
    # While a worker runs, an approved invoice is being paid (or has to wait), so it isn't waiting for anyone.
    items = store.items(invoices)
    assert _run_outcomes(store, cfg, invoices, items, idle=False)[1] == {"decide": 1}
    assert client.post(f"/api/runs/{invoices}/settle").status_code == 200
    wait_idle(client, invoices)
    assert listed(invoices) == ({"paid": 1, "held": 4, "cannot_verify": 1}, {"decide": 1})
    decide(invoices, 3, "RELEASE_HOLD", False)    # the duplicate stays held, and nothing is waiting any more
    assert listed(invoices) == ({"paid": 1, "held": 4, "cannot_verify": 1}, {})
    # The other run with this invoice never pays line 1 now: it was paid once, by the first run, whatever this run's
    # own rejection said.
    assert listed(rejected) == ({"paid_elsewhere": 1, "held": 4, "cannot_verify": 1}, {"decide": 1})

    # Bank lines: releasing the duplicate (line 3) leaves it ready to post; once posted it is "released".
    assert listed(bank) == ({"verified": 2, "held": 1, "cannot_verify": 1}, {"decide": 1})
    decide(bank, 3, "RELEASE_HOLD", True)
    assert listed(bank) == ({"verified": 2, "held": 1, "cannot_verify": 1}, {"post": 1})
    assert client.post(f"/api/runs/{bank}/settle").status_code == 200
    wait_idle(client, bank)
    assert listed(bank) == ({"verified": 2, "released": 1, "cannot_verify": 1}, {})



def test_paying_the_invoice_sample_again_in_a_second_run(client, tmp_path):
    """The console's "Pay approved invoices" crashed on any re-run of the invoice sample: both runs share the
    console's database and simulated provider, a receipt depends only on the file and the line, and the second run's
    payment worker died with a TypeError once its line 1 was approved. Now the second run offers no approval for line
    1, its payment worker finishes, nothing is paid twice, and the page says which run paid the line."""
    first = start(client, sample="invoices", mode="fixtures")
    wait_idle(client, first)
    r = client.post(f"/api/runs/{first}/decisions",
                    json={"line": 1, "action": "PAY", "approve": True, "approver": "Asha"})
    assert r.status_code == 200, r.text
    assert client.post(f"/api/runs/{first}/settle").status_code == 200
    wait_idle(client, first)

    second = start(client, sample="invoices", mode="fixtures")
    d = wait_idle(client, second)
    line = d["lines"][0]
    assert (line["status"], line["outcome"], line["waiting"], line["payment"]) == ("VERIFIED", "paid_elsewhere", None,
                                                                                    None)
    assert line["paid_in"]["run_id"] == first and line["paid_in"]["status"] == "CREATED"
    assert line["paid_in"]["label"] == client.get(f"/api/runs/{first}").json()["meta"]["label"]
    assert [p["line"] for p in d["pending"]] == [3]           # line 3, a duplicate, still asks; line 1 doesn't
    assert d["outcomes"] == {"paid_elsewhere": 1, "held": 4, "cannot_verify": 1}
    r = client.post(f"/api/runs/{second}/decisions",
                    json={"line": 1, "action": "PAY", "approve": True, "approver": "Ravi"})
    assert r.status_code == 409
    # Paying the second run (it has line 3 to decide, nothing to pay) runs to the end and pays nothing.
    assert client.post(f"/api/runs/{second}/settle").status_code == 200
    d = wait_idle(client, second)
    assert d["worker"]["exit_code"] == 0 and d["log"] == ""
    assert d["lines"][0]["outcome"] == "paid_elsewhere" and d["unit_economics"]["paid_in_other_runs"] == 1
    remote = sqlite3.connect(tmp_path / "data" / "fake_provider.db")
    assert remote.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 1
    store = Store(tmp_path / "data" / "console.db")
    assert store.row("SELECT COUNT(*) AS n FROM payments")["n"] == 1
    assert client.get(f"/api/runs/{first}").json()["lines"][0]["outcome"] == "paid"  # the first run is unchanged
    js = (ROOT / "settlebot" / "web" / "static" / "app.js").read_text(encoding="utf-8")
    assert "const o = l.paid_in;" in js and "function paidInText(o)" in js and "ue.paid_in_other_runs" in js


def test_run_page_says_where_each_line_ended_up_and_offers_only_what_settling_does(client, tmp_path):
    """The run page used to stamp a verified invoice "Verified, posted" even after a person rejected its payment, and
    worked out its "approved items ready" list from the approvals on its own: any approval counted, so an approved
    payment that a second approver then rejected, an approved invoice whose vendor a re-check had put on hold, and an
    approved release of a duplicate of a line that could not be verified were all offered over a "Pay approved
    invoices" button that settles none of them. Each line now carries where it ended up and what it waits for, as the
    list of runs counts them, and "pay" or "post" only when settling would actually pay or post it."""
    sample = json.loads((ROOT / "tests" / "fixtures" / "invoices_sample.json").read_text(encoding="utf-8"))
    store, cfg = Store(tmp_path / "data" / "console.db"), load_config(ROOT / "config.yaml")

    def page(run):
        d = client.get(f"/api/runs/{run}").json()
        return d, {l["line"]: (l["outcome"], l["waiting"]) for l in d["lines"]}

    def decide(run, line, action, approve, who="Asha"):
        r = client.post(f"/api/runs/{run}/decisions",
                        json={"line": line, "action": action, "approve": approve, "approver": who})
        assert r.status_code == 200, r.text

    def settle(run):
        assert client.post(f"/api/runs/{run}/settle").status_code == 200
        return wait_idle(client, run)

    def agrees_with_list(run, d):
        listed = next(r for r in client.get("/api/runs").json() if r["run_id"] == run)
        assert listed["outcomes"] == dict(Counter(l["outcome"] for l in d["lines"])) == d["outcomes"]

    # The invoice sample, plus a second copy of line 4 (an unknown vendor, which cannot be verified): line 7 is held
    # as its duplicate.
    run = start(client, lines=[*sample, sample[3]], mode="fixtures", label="Invoices")
    d = wait_idle(client, run)
    assert statuses(d) == {1: "VERIFIED", 2: "HELD_FRAUD", 3: "HELD_DUPLICATE", 4: "CANNOT_VERIFY",
                           5: "HELD_FRAUD", 6: "HELD_FRAUD", 7: "HELD_DUPLICATE"}
    assert d["lines"][6]["related_line"] == 4
    d, lines = page(run)
    assert lines == {1: ("verified", "decide"), 2: ("held", None), 3: ("held", "decide"), 4: ("cannot_verify", None),
                     5: ("held", None), 6: ("held", None), 7: ("held", "decide")}
    agrees_with_list(run, d)
    # Before anyone decides, each release says where settling would post it: line 3 under line 1's payee and account;
    # line 7 nowhere, since line 4 was not verified.
    vrl = {"payee": "VRL Logistics Limited", "account": "5110 Freight and carriage"}
    assert {p["line"]: p["posts_to"] for p in d["pending"] if p["action"] == "RELEASE_HOLD"} == {3: vrl, 7: None}
    assert all("posts_to" not in p for p in d["pending"] if p["action"] == "PAY")

    # Releasing line 7 can't be posted: there is no verified line 4 to post it against. It isn't offered as ready.
    decide(run, 7, "RELEASE_HOLD", True)
    assert page(run)[1][7] == ("held", None)

    # Line 1 approved, then its vendor is put on hold by a re-check: held, and not offered for payment.
    decide(run, 1, "PAY", True)
    assert page(run)[1][1] == ("verified", "pay")
    vendor = load_vendor_master({**cfg, "vendor_master": ROOT / cfg["vendor_master"]})["V001"]
    struck_off = rechecks.VendorStatus("struck_off", vendor["legal_name"], None, None)
    assert rechecks.record_answer(store, "test-check", vendor, struck_off)["hold"] == "do_not_pay"
    d, lines = page(run)
    assert lines[1] == ("held", None) and "struck off" in d["lines"][0]["vendor_hold"]
    agrees_with_list(run, d)

    # Settling now pays nothing and posts nothing: what the page offered (nothing) is what happened.
    d = settle(run)
    assert d["lines"][0]["payment"] is None and d["lines"][6]["posted_entry"] is None
    assert page(run)[1][1] == ("held", None) and page(run)[1][7] == ("held", None)

    # Once a person clears the hold, the approved invoice is ready again, and settling pays it.
    assert rechecks.clear_holds(store, "V001", "Asha", "Confirmed with the vendor by phone") == 1
    assert page(run)[1][1] == ("verified", "pay")
    # A payment a person rejects is "payment_rejected", never "verified", and stays so if its vendor is held later:
    # settle_run counts it as rejected, and clearing the hold would not pay it. (Decided before the first run pays: it is
    # the same invoice there, and once it is paid nobody is asked about it here.)
    rejected = start(client, sample="invoices", mode="fixtures")
    wait_idle(client, rejected)
    decide(rejected, 1, "PAY", False)
    d, lines = page(rejected)
    assert lines[1] == ("payment_rejected", None) and d["lines"][0]["posted_entry"]
    agrees_with_list(rejected, d)
    wound_up = rechecks.VendorStatus("under_liquidation", vendor["legal_name"], None, None)   # a new problem, a new hold
    assert rechecks.record_answer(store, "test-check-2", vendor, wound_up)["hold"] == "do_not_pay"
    d, lines = page(rejected)
    assert lines[1] == ("payment_rejected", None) and d["lines"][0]["vendor_hold"]
    agrees_with_list(rejected, d)
    assert rechecks.clear_holds(store, "V001", "Asha", "Confirmed with the vendor by phone") == 1
    # Line 1 is still verified and posted, so a release of its duplicate (line 3) is posted under its payee and account,
    # as settle_run does: what the page says before approval is where the release ends up.
    assert next(p["posts_to"] for p in page(rejected)[0]["pending"] if p["line"] == 3) == vrl
    decide(rejected, 3, "RELEASE_HOLD", True)
    assert settle(rejected)["lines"][2]["posted_to"] == vrl

    d = settle(run)
    assert d["lines"][0]["payment"]["status"] == "CREATED" and page(run)[1][1] == ("paid", None)

    # From ₹1,00,000 two people must approve. One approves and the other rejects: rejected, and not offered.
    big = start(client, lines=[{**sample[0], "invoice_no": "VRL-LARGE", "amount_inr": 150000}], mode="fixtures", label="Large invoice")
    wait_idle(client, big)
    decide(big, 1, "PAY", True, "Asha")
    assert page(big)[1][1] == ("verified", "decide")
    decide(big, 1, "PAY", False, "Ravi")
    d, lines = page(big)
    assert lines[1] == ("payment_rejected", None) and d["pending"] == []
    assert [a["decision"] for a in d["lines"][0]["approvals"]] == ["APPROVE", "REJECT"]
    d = settle(big)
    assert d["lines"][0]["payment"] is None
    orders = sqlite3.connect(client.data_dir / "fake_provider.db").execute("SELECT COUNT(*) FROM orders").fetchone()[0]
    assert orders == 1   # only line 1 of the first run, paid once after its hold was cleared


def test_counts_at_the_top_of_a_run_page_say_where_lines_ended_up(client):
    """The counts at the top of a run's page used to count the verdicts from checking, while each line's stamp and the
    list of runs say where the line ended up: after a person refused an invoice's payment the page read "1 verified"
    next to a line stamped "Rejected", and a released duplicate still counted as held. The page now gets its counts
    from the same server function as the list of runs, one outcome per line."""
    def counts(run):
        d = client.get(f"/api/runs/{run}").json()
        listed = next(r for r in client.get("/api/runs").json() if r["run_id"] == run)
        assert d["outcomes"] == listed["outcomes"] == dict(Counter(l["outcome"] for l in d["lines"]))
        assert sum(d["outcomes"].values()) == len(d["lines"])   # every line counted once
        return d["outcomes"]

    def decide(run, line, action, approve):
        r = client.post(f"/api/runs/{run}/decisions",
                        json={"line": line, "action": action, "approve": approve, "approver": "Asha"})
        assert r.status_code == 200, r.text

    invoices = start(client, sample="invoices", mode="fixtures")
    bank = start(client, sample="bank-lines", mode="replay")
    for run in (invoices, bank):
        wait_idle(client, run)

    assert counts(invoices) == {"verified": 1, "held": 4, "cannot_verify": 1}
    decide(invoices, 1, "PAY", False)    # line 1 was verified; a person refuses to pay it, so it is never paid
    assert counts(invoices) == {"payment_rejected": 1, "held": 4, "cannot_verify": 1}

    assert counts(bank) == {"verified": 2, "held": 1, "cannot_verify": 1}
    decide(bank, 3, "RELEASE_HOLD", True)
    assert client.post(f"/api/runs/{bank}/settle").status_code == 200
    wait_idle(client, bank)
    assert counts(bank) == {"verified": 2, "released": 1, "cannot_verify": 1}   # posted, so no longer held


def _hold(store, vid, status, check_id, name=None):
    cfg = load_config(ROOT / "config.yaml")
    vendor = load_vendor_master({**cfg, "vendor_master": ROOT / cfg["vendor_master"]})[vid]
    return rechecks.record_answer(store, check_id, vendor, rechecks.VendorStatus(status, name or vendor["legal_name"],
                                                                                 None, None))


def test_vendor_holds_are_listed_and_cleared_as_on_the_command_line(client, tmp_path):
    assert client.get("/api/holds").json() == {"vendors": [], "can_clear": True}
    store = Store(tmp_path / "data" / "console.db")
    _hold(store, "V001", "dormant", "c1")
    _hold(store, "V001", "struck_off", "c2")
    _hold(store, "V002", "gstin_cancelled", "c1")
    listed = {v["vendor_id"]: v for v in client.get("/api/holds").json()["vendors"]}
    assert list(listed) == ["V001", "V002"] and "VRL Logistics" in listed["V001"]["holds"][0]["reason"]
    assert listed["V001"]["do_not_pay"] and not listed["V002"]["do_not_pay"]      # its strongest hold decides
    assert [("dormant" in h["reason"], "struck off" in h["reason"]) for h in listed["V001"]["holds"]] == [
        (True, False), (False, True)]
    shown = [h["hold_id"] for h in listed["V001"]["holds"]]

    def clear(**body):
        return client.post("/api/holds/clear", json={"vendor_id": "V001", "holds": shown, "approver": "Asha", "reason": "Phoned them",
                                                          **body})
    # A name and a reason, always; and only the holds the person was shown.
    assert [clear(approver=" ").status_code, clear(reason="  ").status_code, clear(reason="").status_code] == [400, 400, 422]
    stale = clear(holds=shown[:1])
    assert stale.status_code == 409 and "have changed" in stale.json()["detail"]
    assert len(rechecks.open_holds(store)) == 3                                    # nothing cleared so far
    assert clear().json() == {"cleared": 2}
    assert [h["vendor_id"] for h in rechecks.open_holds(store)] == ["V002"]
    # The same record `main.py holds --clear` leaves.
    rows = store.q("SELECT cleared_by, cleared_reason, cleared_at FROM vendor_holds WHERE vendor_id='V001'")
    assert all((r["cleared_by"], r["cleared_reason"]) == ("Asha", "Phoned them") and r["cleared_at"] for r in rows)
    assert clear().status_code == 409                                              # already cleared


def test_the_public_demo_lists_holds_but_never_clears_them(tmp_path):
    app = create_app(data_dir=tmp_path / "d", config_path=ROOT / "config.yaml", demo=True, seed=False)
    with TestClient(app) as c:
        store = Store(tmp_path / "d" / "console.db")
        _hold(store, "V001", "struck_off", "c1")
        assert c.get("/api/holds").json()["can_clear"] is False
        hold = rechecks.open_holds(store)[0]["hold_id"]
        r = c.post("/api/holds/clear", json={"vendor_id": "V001", "holds": [hold], "approver": "Asha", "reason": "x"})
        assert r.status_code == 403 and len(rechecks.open_holds(store)) == 1


def test_bad_requests_are_explained(client):
    assert client.post("/api/runs", json={"sample": "bank-lines", "mode": "live"}).status_code == 400
    assert client.post("/api/runs", json={"sample": "nope", "mode": "replay"}).status_code == 400
    assert client.post("/api/runs", json={"mode": "replay"}).status_code == 400
    r = client.post("/api/runs", json={"lines": [{"amount_inr": "lots"}], "mode": "replay"})
    assert r.status_code == 400 and "could not be read" in r.json()["detail"]
    assert client.get("/api/runs/does-not-exist").status_code == 404
    run = start(client, sample="invoices", mode="fixtures")
    wait_idle(client, run)
    blank = client.post(f"/api/runs/{run}/decisions", json={"line": 1, "action": "PAY", "approve": True, "approver": "  "})
    assert blank.status_code == 400 and "Type your name" in blank.json()["detail"]


def test_demo_mode_never_allows_live(tmp_path, monkeypatch):
    monkeypatch.setenv("CRUSTDATA_API_KEY", "not-a-real-key")
    app = create_app(data_dir=tmp_path / "d", config_path=ROOT / "config.yaml", demo=True, seed=False)
    with TestClient(app) as c:
        info = c.get("/api/info").json()
        assert info["demo"] and not info["modes"]["live"]["available"] and info["payments"] == "simulated provider"
        assert c.post("/api/runs", json={"sample": "bank-lines", "mode": "live"}).status_code == 400
        too_many = [{"date": "2026-10-01", "description": "X", "amount_inr": 1}] * 301
        assert c.post("/api/runs", json={"lines": too_many, "mode": "fixtures"}).status_code == 413
        assert c.get("/").status_code == 200 and "SettleBot" in c.get("/").text


def test_public_demo_starts_with_finished_example_runs(tmp_path, monkeypatch):
    monkeypatch.delenv("CRUSTDATA_API_KEY", raising=False)
    monkeypatch.chdir(tmp_path)
    app = create_app(data_dir=tmp_path / "d", config_path=ROOT / "config.yaml", demo=True)
    with TestClient(app) as c:
        runs = c.get("/api/runs").json()
        assert {r["label"] for r in runs} == {"Bank lines from the problem statement", "Freight vendor invoices"}
        for r in runs:
            d = wait_idle(c, r["run_id"])
            assert d["lines"] and all(l["status"] != "PENDING" for l in d["lines"])
    # A restart with runs already present does not add more.
    with TestClient(create_app(data_dir=tmp_path / "d", config_path=ROOT / "config.yaml", demo=True)) as c:
        assert len(c.get("/api/runs").json()) == 2


def test_a_finished_run_says_it_ran_in_slow_motion():
    """A finished run's header still said "Slow motion is on.", as if it were running. It says so only while the run
    works (checking, or settling), and "Ran in slow motion." once it has finished."""
    js = (ROOT / "settlebot" / "web" / "static" / "app.js").read_text(encoding="utf-8")
    assert '${m.slow ? (finished ? " Ran in slow motion." : " Slow motion is on.") : ""}' in js
    assert "const finished = !data.worker.running && (" in js
