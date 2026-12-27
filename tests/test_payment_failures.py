"""A payment the provider refuses, or never answers about, must not stop the other approved invoices, must say what
happened, and must never lead to a second order."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
import requests
from fastapi.testclient import TestClient

import main as cli
from settlebot import approvals, payments
from settlebot.config import load_config
from settlebot.payments import FakeProvider, PaymentError, RazorpayOrders
from settlebot.report import build_report, line_outcomes, print_report, settlement_text
from settlebot.runner import Runner, settle_run
from settlebot.store import Store

ROOT = Path(__file__).resolve().parents[1]
INVOICE = json.loads((ROOT / "tests" / "fixtures" / "invoices_sample.json").read_text(encoding="utf-8"))[0]


class Provider(FakeProvider):
    """The simulated provider, with `trouble` called before (and `after` once) each order for the invoice's line."""
    def __init__(self, path, trouble=None, after=None):
        super().__init__(path)
        self.trouble, self.after, self.asked, self.sent = trouble or {}, after or {}, [], []

    def find_by_receipt(self, receipt):
        self.asked.append(receipt)
        return super().find_by_receipt(receipt)

    def create(self, receipt, amount_paise, notes):
        line = int(notes["line"])
        self.sent.append(line)
        if line in self.trouble:
            raise self.trouble[line]
        order = super().create(receipt, amount_paise, notes)
        if line in self.after:
            raise self.after.pop(line)
        return order

    def orders(self):
        return self.conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0]


REFUSED = PaymentError("Amount exceeds maximum amount allowed.", refused=True)
NO_ANSWER = PaymentError("no answer (ConnectionError)")


@pytest.fixture
def batch(tmp_path):
    """batch(n) is a finished run of n clean invoices, every one approved."""
    def make(n):
        cfg = load_config(ROOT / "config.yaml")
        path = tmp_path / "in.json"
        path.write_text(json.dumps([{**INVOICE, "invoice_no": f"T/{i}", "amount_inr": 1000 + i} for i in range(1, n + 1)]))
        store = Store(tmp_path / "s.db")
        runner = Runner(store, cfg, "f1", path, {"sources": ["fake"], "no_llm": True, "out_dir": str(tmp_path / "out")})
        runner.run()
        for it in store.items("f1"):
            approvals.record(store, "f1", it["item_key"], "PAY", "asha", True)
        return store, cfg, runner
    return make


def _pay_rows(store):
    return [(r["line_no"], r["status"]) for r in store.q(
        "SELECT i.line_no, p.status FROM payments p JOIN items i USING (run_id, item_key) ORDER BY i.line_no")]


def test_one_refused_payment_does_not_stop_the_others(batch, tmp_path):
    """Line 1 was refused every time, the worker ended in a traceback, and lines 2 and 3 were never paid."""
    store, _, runner = batch(3)
    provider = Provider(tmp_path / "p.db", {1: REFUSED})
    counts = settle_run(runner, provider)
    assert (counts["paid"], counts["refused"]) == (2, 1) and provider.orders() == 2
    assert _pay_rows(store) == [(1, "IN_FLIGHT"), (2, "CREATED"), (3, "CREATED")]
    failed = store.q("SELECT op, detail FROM ledger WHERE step='pay' AND ok=0")
    assert [(r["op"], "Amount exceeds" in r["detail"]) for r in failed] == [("create_order", True)]
    # Once the provider takes it (its limit was raised, say), the next payment run pays it, and only it.
    provider.trouble.clear()
    assert settle_run(runner, provider)["paid"] == 3 and provider.orders() == 3 and provider.sent == [1, 2, 3, 1]


def test_an_order_placed_before_the_connection_dropped_is_adopted_not_repeated(batch, tmp_path):
    store, _, runner = batch(3)
    provider = Provider(tmp_path / "p.db", after={1: requests.ConnectionError("connection reset by peer")})
    counts = settle_run(runner, provider)
    assert (counts["paid"], counts["unconfirmed"], counts["refused"]) == (2, 1, 0)
    assert provider.orders() == 3 and provider.sent == [1, 2, 3]   # the order is there; SettleBot doesn't know yet
    assert settle_run(runner, provider)["paid"] == 3
    assert provider.orders() == 3 and provider.sent == [1, 2, 3]   # found by its receipt, not sent again
    assert _pay_rows(store) == [(1, "CREATED"), (2, "CREATED"), (3, "CREATED")]


def test_when_the_provider_is_down_it_stops_asking(batch, tmp_path):
    """Each attempt can wait for a timeout, so a long batch would hang for hours against a provider that is down."""
    store, _, runner = batch(6)
    provider = Provider(tmp_path / "p.db", {n: NO_ANSWER for n in range(1, 7)})
    counts = settle_run(runner, provider)
    assert (counts["unconfirmed"], counts["not_tried"], counts["paid"]) == (3, 3, 0)
    assert provider.sent == [1, 2, 3] and len(_pay_rows(store)) == 3   # lines 4 to 6 were never started
    provider.trouble.clear()
    assert settle_run(runner, provider)["paid"] == 6 and provider.orders() == 6


def test_refusals_are_about_one_invoice_and_never_stop_the_batch(batch, tmp_path):
    _, _, runner = batch(6)
    provider = Provider(tmp_path / "p.db", {n: REFUSED for n in range(1, 6)})
    counts = settle_run(runner, provider)
    assert (counts["refused"], counts["not_tried"], counts["paid"]) == (5, 0, 1)


@pytest.mark.parametrize("found", [{"amount": 1}, {"amount": 100100, "currency": "USD"}])
def test_an_order_for_another_amount_is_never_taken_as_the_payment(batch, tmp_path, monkeypatch, found):
    store, _, runner = batch(2)
    provider = Provider(tmp_path / "p.db")
    first = store.items("f1")[0]["item_key"][:32]
    look = provider.find_by_receipt
    monkeypatch.setattr(provider, "find_by_receipt", lambda r: {"id": "order_x", "receipt": r, **found} if r.endswith(first) else look(r))
    counts = settle_run(runner, provider)
    assert (counts["paid"], counts["unconfirmed"]) == (1, 1) and provider.sent == [2]
    assert _pay_rows(store) == [(1, "IN_FLIGHT"), (2, "CREATED")]
    assert "order_x" in build_report(store, "f1")["lines"][0]["payment"]["problem"]["text"]
    assert not store.q("SELECT 1 FROM ledger WHERE op='adopt_existing_order'")   # the run page counts these as adopted


def test_the_report_says_what_went_wrong_until_it_is_paid(batch, tmp_path, capsys):
    store, cfg, runner = batch(3)
    provider = Provider(tmp_path / "p.db", {1: REFUSED, 2: NO_ANSWER})
    text = settlement_text(settle_run(runner, provider))
    assert text == ("After settling: 1 invoice paid so far, 1 refused by the payment provider, 1 not confirmed by the payment "
                    "provider.")
    report = build_report(store, "f1")
    assert [(r["payment"] or {}).get("problem") for r in report["lines"]] == [
        {"refused": True, "text": "Amount exceeds maximum amount allowed."},
        {"refused": False, "text": "no answer (ConnectionError)"}, None]
    print_report(report, line_outcomes(store, cfg, "f1", store.items("f1")))
    out = capsys.readouterr().out
    assert "[not paid: the payment provider refused it: Amount exceeds maximum amount allowed.]" in out
    assert "[not confirmed: no answer (ConnectionError); the next payment run asks the provider first]" in out
    provider.trouble.clear()
    settle_run(runner, provider)
    assert [r["payment"]["problem"] for r in build_report(store, "f1")["lines"]] == [None, None, None]


def test_the_command_ends_with_its_own_exit_code(batch, tmp_path, monkeypatch, capsys):
    batch(2)
    provider = Provider(tmp_path / "p.db", {1: REFUSED})
    monkeypatch.setattr(cli, "build_provider", lambda cfg, options: provider)
    pay = ["run", str(tmp_path / "in.json"), "--run-id", "f1", "--fake", "--pay", "--db", str(tmp_path / "s.db"),
           "--out", str(tmp_path / "out"), "--config", str(ROOT / "config.yaml")]
    assert cli.main(pay) == 6
    provider.trouble.clear()
    assert cli.main(pay) == 0


# ---- Razorpay's answers ----------------------------------------------------------------------------------
class _Reply:
    def __init__(self, status, body):
        self.status_code, self.body, self.text = status, body, body if isinstance(body, str) else json.dumps(body)

    def json(self):
        if isinstance(self.body, str):
            raise requests.exceptions.JSONDecodeError("Expecting value", self.body, 0)
        return self.body


@pytest.mark.parametrize("reply, refused, says", [
    (_Reply(400, {"error": {"code": "BAD_REQUEST_ERROR", "description": "Amount exceeds maximum amount allowed."}}), True,
     "Amount exceeds maximum amount allowed."),
    (_Reply(401, {"error": {"description": "Authentication failed"}}), False, "Authentication failed"),
    (_Reply(429, "slow down"), False, "HTTP 429"),
    (_Reply(502, "<html>Bad gateway</html>"), False, "HTTP 502"),
    (_Reply(200, "<html>a proxy's page</html>"), False, "could not be read"),
    (requests.ConnectTimeout("timed out"), False, "no answer"),
])
def test_only_a_bad_request_counts_as_a_refusal(monkeypatch, reply, refused, says):
    """Anything else may be about the provider, or may hide an order that was placed."""
    monkeypatch.setenv("RAZORPAY_KEY_ID", "rzp_test_x")
    monkeypatch.setenv("RAZORPAY_KEY_SECRET", "not-a-real-secret")

    def request(*a, **k):
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(payments.requests, "request", request)
    with pytest.raises(PaymentError, match=says) as e:
        RazorpayOrders({}).create("sb_1", 100, {})
    assert e.value.refused is refused


@pytest.mark.parametrize("key_id, secret, says", [
    (None, None, "are not set"),
    ("rzp_test_x", None, "are not set"),
    (None, "not-a-real-secret", "are not set"),
    ("rzp_live_x", "not-a-real-secret", "refusing to run with a live Razorpay key"),
])
def test_razorpay_needs_both_test_keys(monkeypatch, key_id, secret, says):
    """No order is ever sent without a key id and secret, or with a live key."""
    for name, value in (("RAZORPAY_KEY_ID", key_id), ("RAZORPAY_KEY_SECRET", secret)):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    monkeypatch.setattr(payments.requests, "request", lambda *a, **k: pytest.fail("a request was sent"))
    with pytest.raises(PaymentError, match=says):
        RazorpayOrders({})


def test_razorpay_signs_each_request_with_the_test_keys(monkeypatch):
    monkeypatch.setenv("RAZORPAY_KEY_ID", "rzp_test_x")
    monkeypatch.setenv("RAZORPAY_KEY_SECRET", "not-a-real-secret")
    sent = []
    monkeypatch.setattr(payments.requests, "request", lambda *a, **k: (sent.append(k["auth"]), _Reply(200, {"items": []}))[1])
    RazorpayOrders({}).find_by_receipt("sb_1")
    assert sent == [("rzp_test_x", "not-a-real-secret")]


@pytest.mark.parametrize("answer", ["{}", "[]", '{"items": null}', '{"items": [1]}', '{"entity": "order"}'])
def test_an_order_list_that_cannot_be_read_never_means_no_order(monkeypatch, answer):
    """Read as "none", it placed a second order after an answer that was lost."""
    monkeypatch.setenv("RAZORPAY_KEY_ID", "rzp_test_x")
    monkeypatch.setenv("RAZORPAY_KEY_SECRET", "not-a-real-secret")
    monkeypatch.setattr(payments.requests, "request", lambda *a, **k: _Reply(200, json.loads(answer)))
    for ask in (RazorpayOrders({}).find_by_receipt, RazorpayOrders({}).order_count):
        with pytest.raises(PaymentError, match="could not be read") as e:
            ask("sb_1")
        assert e.value.refused is False


def test_an_answer_of_the_wrong_shape_is_no_answer(batch, tmp_path, monkeypatch):
    _, _, runner = batch(2)
    provider = Provider(tmp_path / "p.db")
    real = provider.create
    monkeypatch.setattr(provider, "create", lambda r, a, n: [] if n["line"] == "1" else real(r, a, n))
    counts = settle_run(runner, provider)
    assert (counts["paid"], counts["unconfirmed"]) == (1, 1)


def test_a_refused_lookup_is_not_a_refused_payment(batch, tmp_path, monkeypatch):
    """The lookup failing says nothing about whether an order exists, so it is never reported as "refused"."""
    store, _, runner = batch(1)
    provider = Provider(tmp_path / "p.db")

    def refuse(receipt):
        raise REFUSED

    monkeypatch.setattr(provider, "find_by_receipt", refuse)
    assert settle_run(runner, provider)["unconfirmed"] == 1 and provider.sent == []
    assert build_report(store, "f1")["lines"][0]["payment"]["problem"]["refused"] is False


# ---- the console -----------------------------------------------------------------------------------------
def test_the_console_names_the_problem_instead_of_a_crash(batch, tmp_path):
    from settlebot.web.app import create_app
    store, _, runner = batch(2)
    settle_run(runner, Provider(tmp_path / "p.db", {1: REFUSED}))
    (tmp_path / "console").mkdir()
    store.conn.execute("VACUUM INTO ?", (str(tmp_path / "console" / "console.db"),))
    app = create_app(data_dir=tmp_path / "console", demo=False, seed=False)
    app.state.workers.save_meta({"run_id": "f1", "label": "x", "mode": "fixtures", "input_path": str(tmp_path / "in.json"),
                                 "lines": 2, "created_at": "2026-12-25T00:00:00", "pay_provider": "fake"})
    with TestClient(app) as client:
        d = client.get("/api/runs/f1").json()
    assert d["lines"][0]["payment"]["problem"] == {"refused": True, "text": "Amount exceeds maximum amount allowed."}
    assert d["recovery"] == {"can_resume": True, "cut_off_steps": [], "payments_in_flight": [1]}
