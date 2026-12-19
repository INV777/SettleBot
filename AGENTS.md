# AGENTS.md

Guidance for coding agents (Codex, Claude Code) working in this repo.

## What SettleBot is

SettleBot checks Indian bank-statement lines and vendor invoices against company data (Crustdata), cites the exact passage behind each fact, holds duplicates, changed bank details and lookalike vendors for a person, and pays approved invoices exactly once, even across `kill -9`. Read `README.md`, `docs/how-it-works.md` and `docs/project-notes.md` before changing anything.

Python 3.12. Code lives in `settlebot/`, tests in `tests/`, tunables in `config.yaml`. CI runs on Linux and Windows.

## Checks every change must pass

Everything runs offline on recorded (replay) or fake data. No keys are needed, and none are available.

```bash
python -m pip install -r requirements.txt -r requirements-dev.txt
python -m pytest -q
python scripts/eval.py
python scripts/kill_test.py --rounds 10
python scripts/kill_test.py --rounds 10 --pay
python -m ruff check .
python -m ty check
```

## Rules

- Never weaken a test, eval case, kill test or safety check to make something pass. That covers approval thresholds, duplicate and fraud holds, PII masking and the exactly-once payment logic.
- Don't call live APIs (Crustdata, Anthropic, Razorpay). Use the replay and fake modes. Never add keys, tokens or `.env` files; `tests/test_no_secrets.py` must keep passing.
- Don't change CI permissions or secrets, and don't add deploy steps.
- Keep changes small and in the repo's style: plain-English docs, tunables in `config.yaml`, a test for every new behaviour.
- When a task comes with tests that define done, make them pass without editing them.

## Code Review Rules

### Money moves exactly once
A change that can pay an invoice twice, or pay one that wasn't approved, loses real money. Flag any path in `settlebot/payments.py`, `ledger.py`, `store.py` or `runner.py` that calls the payment provider without first writing the payment as `IN_FLIGHT` with its deterministic receipt, or that creates a new order on restart without first looking the receipt up at the provider. That sequence is what makes a crash between steps safe, and `scripts/kill_test.py --pay` checks it.

### Holds are never released silently
A held line (duplicate, changed bank details, lookalike vendor, vendor re-check) may only be cleared by a person. Flag any change that lets a held line reach payment, approves it automatically, or drops a hold without a recorded human decision. When a check errors, times out or runs over its limits, the line must end up held or `CANNOT_VERIFY`, never paid.

### Personal data stays masked before it reaches a model
Text sent to Claude must go through `settlebot/pii_guard.py` first. Flag any new path that builds a prompt from bank lines, invoices or vendor records without it, and any mask that was narrowed. A proprietor's GSTIN contains their personal PAN, so GSTINs are masked too.
