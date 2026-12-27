#!/usr/bin/env python3
"""SettleBot CLI.

  python main.py run INPUT.json --run-id oct-2026-run1        # verify and post
  python main.py INPUT.json --run-id oct-2026-run1            # same as `run`
  python main.py report --run-id oct-2026-run1                # print the audit report again
  python main.py recheck                                      # re-check every vendor (run it on a schedule)
  python main.py holds                                        # vendors held by a re-check; --clear one
  python main.py check                                        # checks on your own files; pays nothing

Re-running the same command with the same --run-id resumes after a crash: finished steps are
skipped, cached source responses are reused, and nothing is posted or paid twice.
"""
from __future__ import annotations

import argparse
import getpass
import os
import re
import shlex
import sys
from pathlib import Path

from settlebot import approvals, billing, rechecks, tally
from settlebot.config import ConfigError, load_config, load_dotenv
from settlebot.payments import PaymentError, build_provider, paid_in_another_run
from settlebot.people import People
from settlebot.people import add_commands as add_people_commands
from settlebot.people import command as people_command
from settlebot.report import (
    build_report,
    decisions_text,
    line_outcomes,
    payments_to_resume,
    print_report,
    print_unit_economics,
    ready_to_settle_text,
    settlement_text,
    unit_economics,
    waiting_text,
    write_report,
)
from settlebot.runner import RunError, Runner, settle_run
from settlebot.spreadsheet import results_workbook
from settlebot.store import Store
from settlebot.worker_lock import RunBusy, hold_run, is_held


def _common(p: argparse.ArgumentParser) -> None:
    p.add_argument("--config", default="config.yaml")
    p.add_argument("--db", default="state.db", help="SQLite state file (WAL)")
    p.add_argument("--out", default="out", help="folder for report.json and cost_ledger.jsonl")


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):  # Windows consoles: never crash on a curly quote
        reconfigure = getattr(stream, "reconfigure", None)  # a stream put in place of the console may not have it
        try:
            if reconfigure:
                reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0].endswith(".json"):
        argv = ["run"] + argv
    if argv and argv[0] == "check":  # settlebot/checks: its own options, and no run, database or payment
        from settlebot.checks.cli import main as check_files
        return check_files(argv[1:])

    ap = argparse.ArgumentParser(prog="settlebot", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    run = sub.add_parser("run", help="verify, hold and post a batch")
    run.add_argument("input")
    run.add_argument("--run-id", required=True)
    run.add_argument("--fake", action="store_true", help="use fixture sources (tests only, never a real decision)")
    run.add_argument("--replay", nargs="?", const=True, default=None, metavar="CASSETTE",
                     help="replay Crustdata responses recorded earlier instead of calling the API "
                          "(default cassette: tests/fixtures/crustdata_recorded.json). No keys, no cost, no Claude")
    run.add_argument("--slow", type=float, default=0.0,
                     help="fake and replay sources only: delay per call, for kill tests and demos")
    run.add_argument("--pace", type=float, default=0.0, help="demos only: pause after each step, in seconds")
    run.add_argument("--no-llm", action="store_true", help="rules only, no Claude calls")
    run.add_argument("--pay", action="store_true", help="after verifying, settle approved actions (test mode)")
    run.add_argument("--pay-provider", default=None, help="razorpay_orders (default) | fake (tests only)")
    run.add_argument("--fake-remote-db", default="fake_provider.db", help="fake provider's own state (tests only)")
    run.add_argument("--approver", default=None, help="name recorded with your approvals (default: OS user)")
    run.add_argument("--separate-runs", action="store_true",
                     help="public demo only: ignore what other runs of the same file posted, paid or rejected "
                          "(simulated payments only)")
    _common(run)

    add_people_commands(sub)

    apr = sub.add_parser("approve", help="approve or reject pending actions (decision cards)")
    apr.add_argument("--run-id", required=True)
    apr.add_argument("--approver", default=None)
    apr.add_argument("--line", type=int, help="non-interactive: the line to decide")
    apr.add_argument("--action", choices=["PAY", "RELEASE_HOLD"], help="non-interactive: the action")
    g = apr.add_mutually_exclusive_group()
    g.add_argument("--yes", action="store_true")
    g.add_argument("--no", action="store_true")
    apr.add_argument("--reason", default=None)
    _common(apr)

    sub.add_parser("check", help="compare your own files before paying (python main.py check lists the checks)")

    con = sub.add_parser("console", help="start the web console (http://127.0.0.1:8000)")
    con.add_argument("--host", default="127.0.0.1")
    con.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8000")))
    con.add_argument("--data-dir", default=None, help="where console runs are kept (default: console_data/)")
    con.add_argument("--demo", action="store_true", help="public demo: replay and fixture data only")
    con.add_argument("--config", default="config.yaml")

    rep = sub.add_parser("report", help="print the audit report for a run")
    rep.add_argument("--run-id", required=True)
    rep.add_argument("--excel", metavar="FILE", help="also write the results to this .xlsx file")
    rep.add_argument("--tally", metavar="FILE", help="also write the posted entries to this .xml file, for Tally to import")
    _common(rep)

    from settlebot import backup
    backup.add_commands(sub)

    rc = sub.add_parser("recheck", help="re-check every vendor's status; hold the vendors that changed")
    rc.add_argument("--fake", action="store_true", help="use the fixture provider (tests and demos only)")
    rc.add_argument("--check-id", default=None, help="resume a re-check pass that was cut off")
    _common(rc)

    aud = sub.add_parser("audit", help="check that nothing but SettleBot changed its decisions, postings and payments")
    aud.add_argument("--run-id", default=None, help="also list what happened in this run")
    aud.add_argument("--seen", metavar="SEAL", default=None, help="a last seal you noted earlier; it must still be in the trail")
    aud.add_argument("--accept", metavar="WHY", default=None, help="take every edit found as right, recorded under your name")
    aud.add_argument("--approver", default=None, help="name recorded with --accept (default: OS user)")
    _common(aud)

    hl = sub.add_parser("holds", help="list vendors held by a re-check, or clear one after checking with them")
    hl.add_argument("--clear", metavar="VENDOR_ID", help="clear every open hold on this vendor")
    hl.add_argument("--reason", default=None, help="why the hold can be cleared (required with --clear)")
    hl.add_argument("--approver", default=None, help="name recorded with the clearing (default: OS user)")
    _common(hl)

    args = ap.parse_args(argv)
    if getattr(args, "approver", None) and not approvals.person(args.approver):
        ap.error("--approver needs a name: it is recorded with the decision")
    if args.cmd in ("backup", "restore"):  # before the state file is opened: it may be damaged
        return backup.command(args)
    load_dotenv()
    if args.cmd == "people":
        return people_command(args)
    try:
        if args.cmd == "console":
            return _console(args)
        cfg = load_config(args.config)
    except ConfigError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    store = Store(args.db, separate_runs=getattr(args, "separate_runs", False))
    if (args.cmd == "approve" or getattr(args, "clear", None)) and People(store).sign_in_on():
        print("error: sign-in is on for this state file, and the terminal can't tell who you are. Decide in the web console, "
              "where your name comes from your sign-in.", file=sys.stderr)
        return 4
    if args.cmd == "recheck":
        return _recheck(args, cfg, store)
    if args.cmd == "holds":
        return _holds(args, store)
    if args.cmd == "audit":
        from settlebot import audit
        return audit.command(store.conn, args.run_id, args.seen, args.approver or getpass.getuser(), args.accept)
    if args.cmd != "run":
        return _batch(args, cfg, store)
    try:
        lock = hold_run(args.db, args.run_id)  # until this process ends: one worker per run, even after a console crash
    except RunBusy as e:
        print(f"error: {e}", file=sys.stderr)
        return 5
    try:
        return _batch(args, cfg, store)
    finally:
        lock.release()


def _shell_word(word: str) -> str:
    """One word of a command to copy into this computer's shell. On Windows, double quotes around anything but plain
    path characters, so `&` or a space in a run id stays inside it in cmd and PowerShell (list2cmdline quotes only
    spaces)."""
    if os.name != "nt":
        return shlex.quote(word)
    if re.fullmatch(r"[\w.:\\/-]+", word):
        return word
    return '"' + word.replace('"', '\\"') + '"'


def _decide_with(args, store) -> str:
    """How to decide this run's waiting actions from here: the approve command for the run, with the state file, the
    config (it holds the approval rules) and the report folder this command used when they aren't the defaults. It said
    "python main.py approve --run-id …" alone, which opens state.db, so after a run with --db it answered "no run with
    id". With sign-in on, `approve` refuses at the terminal, so it says that instead."""
    if People(store).sign_in_on():
        return ("sign-in is on for this state file, so approve refuses at the terminal. A run started in the web "
                "console is decided there")
    words = ["python", "main.py", "approve", "--run-id", args.run_id]
    for flag, value, default in (("--db", args.db, "state.db"), ("--config", args.config, "config.yaml"),
                                 ("--out", args.out, "out")):
        if Path(value).resolve() != Path(default).resolve():
            words += [flag, value]
    return " ".join(_shell_word(w) for w in words)


def _batch(args, cfg, store) -> int:
    """The commands about one run: run, approve and report. Each ends by printing the run's report. Exit code 6: the report
    is complete, but a payment was refused or not confirmed, so whatever ran the command can alert."""
    code = 0
    if args.cmd == "run":
        options = {"out_dir": args.out, "slow": args.slow, "no_llm": args.no_llm, "pace": args.pace}
        if args.fake and args.replay:
            print("error: choose --fake or --replay, not both", file=sys.stderr)
            return 2
        if args.fake:
            options["sources"] = ["fake"]
            options["no_llm"] = True
        if args.replay:
            options["replay"] = args.replay
            options["no_llm"] = True  # a replay never mixes in new live calls
        try:
            runner = Runner(store, cfg, args.run_id, args.input, options)
        except RunError as e:
            print(f"error: {e}", file=sys.stderr)
            return 2
        runner.run()
        billing.meter(store, cfg, args.run_id)  # charge what verification finished, before any payment step can fail
        if args.pay:
            from settlebot import audit
            changed = [] if args.separate_runs else audit.check(store.conn)
            if changed:
                print(f"payment error: nothing was paid. The audit trail doesn't match: {changed[0]}. "
                      "See: python main.py audit", file=sys.stderr)
                return 3
            options.update({"pay_provider": args.pay_provider, "fake_remote_db": args.fake_remote_db})
            try:
                provider = build_provider(cfg, options)
            except PaymentError as e:
                print(f"payment error: {e}", file=sys.stderr)
                return 3
            approver = args.approver or getpass.getuser()
            ask = _ask if _has_terminal() and not People(store).sign_in_on() else None
            try:
                counts = settle_run(runner, provider, ask=ask, approver=approver)
            finally:
                billing.meter(store, cfg, args.run_id)  # charge what was paid, even if settling stopped half-way
            print(settlement_text(counts))
            if counts["refused"] or counts["unconfirmed"] or counts["not_tried"]:
                code = 6
                print("To try those again, repeat this command. It asks the provider first, so nothing is paid twice.")
            if counts["waiting"]:
                print(f"To decide: {_decide_with(args, store)}")
            if counts["held"]:
                print("To see the vendor holds: python main.py holds")

    if args.cmd == "approve":
        if store.get_run(args.run_id) is None:
            raise SystemExit(f"no run with id '{args.run_id}'")  # as `report` says it, before any decision text
        approver = args.approver or getpass.getuser()
        pending = approvals.pending_actions(store, cfg, args.run_id)

        def decided(p: dict) -> bool:
            """This approver has already answered this action. A second answer is never recorded (one row per approver),
            so such an action waits for another approver; settle_run's cards and the console skip it too."""
            return approvals.has_decided(p["have"], approver)

        if args.line is not None:
            match = [p for p in pending if p["item"]["line_no"] == args.line and (not args.action or p["action"] == args.action)]
            if not match:
                item = next((it for it in store.items(args.run_id) if it["line_no"] == args.line), None)
                other = paid_in_another_run(store, args.run_id, item["item_key"]) if item else None
                why = ""
                if other and item:
                    same = ("the same line of the same file" if other["item_key"] == item["item_key"]
                            else "the same invoice, in another file")
                    why = (f": run {other['run_id']} {'paid' if other['status'] == 'CREATED' else 'started paying'} it "
                           f"({same}), and it is never paid again")
                refused = approvals.rejected_in_other_runs(store, args.run_id, item["item_key"]) if item else []
                if refused and not why:
                    why = (f": {refused[0]['approver']} rejected this payment in run {refused[0]['run_id']}, of the same file. "
                           "To pay it, correct the invoice and run the new file")
                print(f"nothing pending for line {args.line}{why}", file=sys.stderr)
                return 4
            if not (args.yes or args.no):
                print("pass --yes or --no", file=sys.stderr)
                return 4
            p = match[0]
            if decided(p):  # it printed "approved: ..." here, though nothing was recorded
                print(f"nothing recorded: {approver} has already decided line {args.line} {p['action']}; it waits for "
                      "another approver", file=sys.stderr)
                return 4
            approvals.record(store, args.run_id, p["item"]["item_key"], p["action"], approver, args.yes, args.reason)
            print(f"{'approved' if args.yes else 'rejected'}: line {args.line} {p['action']} by {approver}")
        else:
            recorded = 0
            for p in pending:
                if decided(p):
                    continue
                answer = _ask(approvals.decision_card(p))
                if answer is None:
                    break
                yes, reason = answer
                approvals.record(store, args.run_id, p["item"]["item_key"], p["action"], approver, yes, reason)
                recorded += 1
            # It ended "0 decision(s) recorded by root. Run again with --pay to settle." whatever happened.
            after = approvals.pending_actions(store, cfg, args.run_id)
            print(decisions_text(args.run_id, approver, recorded, left=sum(not decided(p) for p in after),
                                 others=sum(decided(p) for p in after)))
        ready = ready_to_settle_text(line_outcomes(store, cfg, args.run_id, store.items(args.run_id)),
                                     resume=len(payments_to_resume(store, cfg, args.run_id)))
        if ready:
            print(ready)

    if (args.cmd == "report" or (args.cmd == "run" and not args.pay)) and store.get_run(args.run_id) is not None:
        # What waits for a person, and the command for it, as `approve` and `run --pay` already say. Paying and posting
        # are offered only while no worker has the run, as in the console: `run` holds it itself, and `report` asks.
        outcomes = line_outcomes(store, cfg, args.run_id, store.items(args.run_id))
        idle = args.cmd == "run" or not is_held(args.db, args.run_id)
        for text in (waiting_text(outcomes, _decide_with(args, store)),
                     ready_to_settle_text(outcomes, resume=len(payments_to_resume(store, cfg, args.run_id)))
                     if idle else None):
            if text:
                print(text)

    billing.meter(store, cfg, args.run_id)  # charge each line finished without a person, once (billing.py)
    report = build_report(store, args.run_id)
    report["unit_economics"] = unit_economics(report, cfg)
    path = write_report(report, args.out)
    charges = billing.export_jsonl(store, args.run_id, Path(args.out) / args.run_id / "charges.jsonl")
    print_report(report, line_outcomes(store, cfg, args.run_id, store.items(args.run_id)))
    print_unit_economics(report["unit_economics"])
    print(f"report: {path}")
    if getattr(args, "excel", None):
        items = store.items(args.run_id)
        recorded = billing.recorded_data(store, args.run_id)
        facts = [("Run ID", args.run_id), ("Data used", "Recorded responses or test fixtures, not a live check"
                                           if recorded else "Live sources")]
        book = results_workbook(report, line_outcomes(store, cfg, args.run_id, items), items, facts)
        try:
            Path(args.excel).write_bytes(book)
        except OSError as e:
            print(f"error: can't write {args.excel}: {e.strerror}. If it is open in Excel, close it first.", file=sys.stderr)
            return 2
        print(f"excel: {args.excel}")
    if getattr(args, "tally", None):
        try:
            data = tally.build(store, cfg, args.run_id)
            Path(args.tally).write_bytes(tally.to_xml(data))
        except (ValueError, OSError) as e:
            print(f"error: can't write {args.tally}: {e}", file=sys.stderr)
            return 2
        print(f"tally: {args.tally} ({len(data['vouchers'])} optional vouchers, {len(data['left_out'])} lines left out"
              f"{'; sample data, for a test company only' if data['sample'] else ''})")
    print(f"charges: {charges}")
    return code


def _console(args) -> int:
    try:
        import uvicorn

        from settlebot.web.app import create_app
    except ImportError as e:
        print(f"error: the console needs fastapi and uvicorn ({e}). Run: python -m pip install -r requirements.txt",
              file=sys.stderr)
        return 2
    app = create_app(data_dir=args.data_dir, config_path=args.config, demo=True if args.demo else None)
    mode = "public demo" if app.state.demo else "local"
    if not app.state.demo and args.host not in ("127.0.0.1", "localhost", "::1") and not People(
            Store(app.state.paths.db)).sign_in_on():
        print("WARNING: anyone who can reach this computer can open the console and approve payments under any name. Turn "
              "sign-in on first: python main.py people add NAME --role admin", file=sys.stderr)
    print(f"SettleBot console ({mode}) on http://{args.host}:{args.port}  (Ctrl+C to stop)")
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
    return 0


def _recheck(args, cfg, store) -> int:
    """One re-check pass. Exit code 1 when some vendors could not be re-checked, so a scheduler can alert."""
    try:
        res = rechecks.run_recheck(store, cfg, check_id=args.check_id, provider="fake" if args.fake else None)
    except (rechecks.RecheckError, ValueError) as e:
        print(f"error: {e} (--fake tries the fixture provider)", file=sys.stderr)
        return 2
    print(f"Re-check {res['check_id']}: {len(res['vendors'])} vendor(s)")
    for v in res["vendors"]:
        print(f"  {v['vendor_id']:<8} {v['legal_name'][:32]:<32}  {v['result']}")
    print(f"{res['holds_raised']} new hold(s); {res['open_holds']} open in all. List them: python main.py holds")
    if res["not_checked"]:
        print(f"{res['not_checked']} vendor(s) not re-checked; run again to retry: "
              f"python main.py recheck --check-id {res['check_id']}")
        return 1
    return 0


def _holds(args, store) -> int:
    if args.clear:
        approver = args.approver or getpass.getuser()
        try:
            n = rechecks.clear_holds(store, args.clear, approver, args.reason or "")
        except rechecks.RecheckError as e:
            print(f"error: {e}", file=sys.stderr)
            return 4
        if not n:
            print(f"no open hold on vendor {args.clear}", file=sys.stderr)
            return 4
        print(f"cleared {n} hold(s) on vendor {args.clear} by {approver}. Approved invoices that were waiting are "
              "paid by the next run with --pay; invoices a run already held stay held in that run.")
        return 0
    held = rechecks.open_holds(store)
    if not held:
        print("No vendor is on hold.")
        return 0
    for h in held:
        kind = "do not pay" if h["do_not_pay"] else "a person checks"
        print(f"{h['vendor_id']:<8} {kind:<16} raised {h['raised_at']} by {h['check_id']}\n         {h['reason']}")
    print('Clear one after checking with the vendor: python main.py holds --clear VENDOR_ID --reason "..."')
    return 0


def _has_terminal() -> bool:
    """True only when a person can answer prompts.

    On Windows, stdin redirected from NUL (for example by a CI runner or a script) reports
    isatty() == True, so also ask the console whether this handle is really a console."""
    if sys.stdin is None or not sys.stdin.isatty():
        return False
    if sys.platform == "win32":
        import ctypes
        import msvcrt
        mode = ctypes.c_uint32()
        handle = msvcrt.get_osfhandle(sys.stdin.fileno())
        return bool(ctypes.windll.kernel32.GetConsoleMode(handle, ctypes.byref(mode)))
    return True


def _ask(card: str) -> tuple[bool, str | None] | None:
    """Show a decision card and read the answer. None means nobody answered (end of input):
    the action stays pending, which is never the same as approving it."""
    print(card)
    try:
        yes = input("Approve this action? [y/N] ").strip().lower() in ("y", "yes")
        reason = None if yes else (input("Reason (optional): ").strip() or None)
    except EOFError:
        print("\nNo answer; left pending.")
        return None
    return yes, reason


if __name__ == "__main__":
    sys.exit(main())
