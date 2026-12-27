"""SettleBot web console (FastAPI). Start it with `python main.py console`.

Reads go straight to the SQLite store; every run and settlement is a separate worker process
(see workers.py). Set SETTLEBOT_DEMO=1 for a public demo: replay and fixture data only (so nothing is
ever spent: no Crustdata calls, no Claude calls), the simulated payment provider, capped uploads and at
most a few workers at once. In the demo, runs from a visitor's own file are visible only to that
browser and are deleted after an hour.

Uploaded files are read by settlebot.importer: offline rules, no network, no AI.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, cast

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .. import approvals, billing, rechecks
from ..checks.web import router as checks_router
from ..config import env, load_config, load_dotenv
from ..importer import MAX_CELLS, analyse, read_apart, read_tables
from ..ledger import CALL_LABELS
from ..normalize import normalize_descriptor
from ..people import People
from ..pii_guard import mask_account
from ..report import build_report, line_outcomes, payments_to_resume, unit_economics
from ..runner import STEP_LABELS, STEPS, load_items
from ..sources.base import LABELS
from ..sources.crustdata import DEFAULT_CASSETTE, ReplayClient, search_name
from ..spreadsheet import results_workbook
from ..store import Store
from ..tally import build as tally_entries
from ..tally import file_name as tally_file_name
from ..tally import to_json as tally_json
from ..tally import to_xml as tally_xml
from ..vendors import load_vendor_master, vendors_by_name
from .guard import DOCS_PAGE, Guard, allowed_hosts
from .workers import MODES, ROOT, Paths, Workers

STATIC = Path(__file__).resolve().parent / "static"
SAMPLES: dict[str, dict[str, Any]] = {
    "bank-lines": {
        "path": ROOT / "tests" / "fixtures" / "pdf_example_bank_lines.json",
        "title": "Bank lines from the problem statement",
        "about": "A Swiggy card charge, an AWS charge and its duplicate, and an unknown Paytm payee.",
        "mode": "replay",
    },
    "invoices": {
        "path": ROOT / "tests" / "fixtures" / "invoices_sample.json",
        "title": "Freight vendor invoices",
        "about": "A clean freight bill, changed bank details, a re-sent invoice, an unknown vendor "
                 "and two lookalike senders.",
        "mode": "fixtures",
    },
}
DEMO_MAX_IMPORTS = 20
READERS = {'guest': threading.BoundedSemaphore(1), 'team': threading.BoundedSemaphore(2)}
DEMO_MAX_LINES = 300
DEMO_MAX_BYTES = 200_000          # a JSON batch posted directly
DEMO_MAX_FILE_BYTES = 2_000_000   # an uploaded export
DEMO_MAX_CELLS = 100_000
LOCAL_MAX_FILE_BYTES = 25_000_000
LOCAL_UPLOAD_TTL_SECONDS = 86_400  # an upload nobody started a run from
FILE_WAIT_SECONDS = 20             # for another file being read: one at a time, as each can take 100 MB of memory
DEMO_MAX_WORKERS = 3
DEMO_PRIVATE_TTL_SECONDS = 3600   # runs and uploads from a visitor's own file
IMPORT_SAMPLES = ROOT / "tests" / "fixtures" / "imports"
SAMPLE_FILES = {
    "statement_withdrawal_deposit.xls": "A bank statement (old Excel, account details on top, totals below)",
    "statement_drcr_semicolon.csv": "A bank statement (semicolon CSV with a Dr/Cr column)",
    "invoice_register.xlsx": "A list of bills (Excel)",
}


class ImportChoices(BaseModel):
    """A person's corrections in the preview. Anything left out is chosen automatically."""
    sheet: str | None = None
    header_row: int | None = Field(default=None, ge=0)   # 0 means the table has no header row
    kind: str | None = None
    mapping: dict[str, int | None] | None = None
    amount_mode: str | None = None
    day_first: bool | None = None

    def as_dict(self) -> dict[str, Any]:
        return {k: v for k, v in self.model_dump().items() if v is not None}


class NewRun(BaseModel):
    sample: str | None = None
    lines: list[dict[str, Any]] | None = None
    import_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{16}$")
    choices: ImportChoices | None = None
    mode: str = "replay"
    slow: bool = False
    label: str | None = Field(default=None, max_length=80)


class Decision(BaseModel):
    line: int
    action: str
    approve: bool
    approver: str = Field(default="", max_length=60)   # not read when someone is signed in: it is their name
    reason: str | None = Field(default=None, max_length=300)


class ClearHolds(BaseModel):
    vendor_id: str                           # in the body, as an ID may contain a slash
    holds: list[int] = Field(min_length=1)   # the holds the person was shown
    approver: str = Field(default="", max_length=60)
    reason: str = Field(min_length=1, max_length=300)


def _can_pay_live() -> bool:
    return (env("RAZORPAY_KEY_ID") or "").startswith("rzp_test_") and bool(env("RAZORPAY_KEY_SECRET"))


def create_app(data_dir: str | Path | None = None, config_path: str | Path | None = None,
               demo: bool | None = None, seed: bool | None = None, *, workspace: bool = False) -> FastAPI:
    load_dotenv()
    demo = (os.environ.get("SETTLEBOT_DEMO") == "1") if demo is None else demo
    seed = (os.environ.get("SETTLEBOT_DEMO_SEED", "1") == "1") if seed is None else seed
    paths = Paths(Path(data_dir or os.environ.get("SETTLEBOT_DATA_DIR") or ROOT / "console_data"))
    paths.make()
    config_path = Path(config_path or ROOT / "config.yaml")
    cfg = load_config(config_path)
    if workspace and not demo:
        raise ValueError("Team workspaces require simulated payments.")
    if config_path == ROOT / "config.yaml" and cfg.get("vendor_master"):
        cfg["vendor_master"] = str(ROOT / cfg["vendor_master"])
    workers = Workers(paths, config_path, keyless=demo, workspace=workspace)
    Store(paths.db, separate_runs=demo and not workspace).close()  # create the schema once, before any request
    local = threading.local()  # SQLite connections can't cross threads; FastAPI serves from a pool

    class _StorePerThread:
        def __getattr__(self, name):
            s = getattr(local, "store", None)
            if s is None:
                s = local.store = Store(paths.db, separate_runs=demo and not workspace)
            return getattr(s, name)

    store = cast(Store, _StorePerThread())  # it hands every attribute on to this thread's Store
    vendor_master = load_vendor_master(cfg)
    vendor_names = {vid: v["legal_name"] for vid, v in vendor_master.items()}
    known_vendors = vendors_by_name(vendor_master)
    recorded = ReplayClient(DEFAULT_CASSETTE)  # what the "Recorded responses" mode can answer, for upload previews

    def owner_dep(x_settlebot_owner: str | None = Header(default=None)) -> str | None:
        """Who is asking, as far as the demo's privacy goes: a random token kept in that browser."""
        if not x_settlebot_owner or len(x_settlebot_owner) < 16:
            return None
        return hashlib.sha256(x_settlebot_owner.encode()).hexdigest()[:24]

    def need_owner(owner: str | None) -> None:
        if demo and owner is None:
            raise HTTPException(400, "Send an X-SettleBot-Owner header (any random text of 16 or more characters). "
                                     "In the public demo, runs from your own data are visible only to it.")

    def visible(meta: dict[str, Any], owner: str | None) -> bool:
        return not demo or meta.get("owner") is None or meta.get("owner") == owner

    def purge_expired() -> None:
        """Delete uploads no run was started from: after an hour in the demo, a day elsewhere. In the demo, delete the runs
        made from visitors' own files after an hour too."""
        now = time.time()
        for m in workers.all_meta() if demo else ():
            if m.get("owner") and now - float(m.get("created_ts", now)) > DEMO_PRIVATE_TTL_SECONDS:
                worker = workers.state(m["run_id"])
                if worker["running"] and not worker["ours"]:
                    continue  # it can't be stopped from here, so its rows go once it has ended
                workers.forget(m["run_id"])
                store.delete_run(m["run_id"])
                Path(m["input_path"]).unlink(missing_ok=True)
        for p in paths.imports.glob("*.json"):
            try:
                created = float(json.loads(p.read_text(encoding="utf-8")).get("created_ts", 0))
            except (OSError, ValueError):
                created = 0
            if now - created > (DEMO_PRIVATE_TTL_SECONDS if demo else LOCAL_UPLOAD_TTL_SECONDS):
                p.with_suffix(".bin").unlink(missing_ok=True)
                p.unlink(missing_ok=True)

    def drop_oldest_imports(owner: str | None) -> None:
        """Make room for one more file from this visitor or team. Only previews nobody started are here, and the ones
        left behind an hour ago are gone already, so the oldest is the one least likely to be wanted."""
        waiting = []
        for p in paths.imports.glob("*.json"):
            try:
                meta = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if meta.get("owner") == owner:
                waiting.append((float(meta.get("created_ts", 0)), p))
        for _, p in sorted(waiting, key=lambda w: w[0])[:max(0, len(waiting) - DEMO_MAX_IMPORTS + 1)]:
            p.with_suffix(".bin").unlink(missing_ok=True)
            p.unlink(missing_ok=True)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if demo and seed and not workers.all_meta():
            # A visitor's first look should be finished runs they can open, not an empty list.
            for key in SAMPLES:
                try:
                    start_run(NewRun(sample=key, mode=SAMPLES[key]["mode"]))
                except HTTPException:
                    pass
        yield
        workers.stop_all()

    app = FastAPI(title="SettleBot console", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.add_middleware(Guard, hosts=allowed_hosts(cfg), any_host=demo)
    app.state.workers, app.state.paths, app.state.demo = workers, paths, demo
    if not demo:  # the public demo has no accounts
        from .sign_in import add_sign_in
        add_sign_in(app, People(store))

    def decided_by(request: Request, typed: str) -> str:
        """The name a decision is recorded under: whoever is signed in, else the name typed on the page."""
        if workspace:
            return request.state.member.email
        person = getattr(request.state, "person", None)
        return person.name if person else typed.strip()

    def worker_state(run_id: str, run: Any) -> dict[str, Any]:
        """Workers.state, saying what a worker this console did not start is doing, from the run's own status: a run is
        RUNNING until every line is checked, and only a payment worker starts on it after that."""
        worker = workers.state(run_id)
        if worker["running"] and not worker["ours"]:
            worker["kind"] = "settle" if run and run["status"] != "RUNNING" else "run"
        return worker

    def live_allowed() -> bool:
        return not demo and bool(env("CRUSTDATA_API_KEY"))

    def meta_or_404(run_id: str, owner: str | None) -> dict[str, Any]:
        meta = workers.load_meta(run_id)
        if not meta or not visible(meta, owner):
            raise HTTPException(404, f"No run called {run_id}." + (
                " In the public demo, a run from someone's own file opens only in the browser that started it, "
                "and is deleted after an hour." if demo else ""))
        return meta

    def import_or_404(import_id: str, owner: str | None) -> dict[str, Any]:
        p = paths.imports / f"{import_id}.json"
        if not re.fullmatch(r"[0-9a-f]{16}", import_id) or not p.exists():
            raise HTTPException(404, "That upload has expired or was already used. Upload the file again.")
        meta = json.loads(p.read_text(encoding="utf-8"))
        if not visible(meta, owner):
            raise HTTPException(404, "That upload has expired or was already used. Upload the file again.")
        return meta

    one_file = READERS["team" if workspace else "guest"] if demo else threading.Lock()

    def read_import(meta: dict[str, Any], choices: dict[str, Any]):
        if not one_file.acquire(timeout=FILE_WAIT_SECONDS):
            raise HTTPException(503, "SettleBot is still reading another file. Try again in a minute.")
        try:
            data = (paths.imports / f"{meta['import_id']}.bin").read_bytes()
            if demo:
                return read_apart(data, meta["filename"], choices, known_vendors, DEMO_MAX_CELLS)
            sheets = read_tables(data, meta["filename"], MAX_CELLS)
            return analyse(sheets, meta["filename"], choices, known_vendors)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        except Exception as e:  # a corrupt or unusual workbook
            raise HTTPException(400, "SettleBot couldn't find a table in this file. It reads Excel (.xlsx, .xls), "
                                     f"CSV and text exports. ({type(e).__name__})") from e
        finally:
            one_file.release()

    def import_view(meta: dict[str, Any], res) -> dict[str, Any]:
        d = res.to_dict()
        if demo and len(res.lines) > DEMO_MAX_LINES:
            d["problems"].append(f"The demo takes up to {DEMO_MAX_LINES} lines per file.")
        for ln in d["lines"]:  # account numbers never come back in full
            if ln.get("bank_account"):
                ln["bank_account"] = _masked_bank(ln["bank_account"])
            for f in ("description", "reference"):
                if ln.get(f):
                    ln[f] = _mask_long_numbers(ln[f])
        for c in d["columns"]:
            c["sample"] = _mask_long_numbers(c["sample"])
        for r in d["skipped"]:
            r["text"] = _mask_long_numbers(r.get("text"))
        # Lines whose payee the recorded responses have no answer for. Run with "Recorded responses", they are not
        # looked up and can't be verified; the page says so before the run, while the data choice can still change.
        # Up to 3 examples, one per payee: numbers are left out of the comparison, so UPI or NEFT lines to one payee,
        # each with its own reference number, give one example, not three.
        lines_left, examples, more = 0, {}, False
        for ln in res.lines if not d["problems"] else ():  # it is said only when the run could start
            desc = str(ln.get("description") or "")
            merchant = normalize_descriptor(desc, cfg)["merchant"]
            if not recorded.covers(search_name(desc, cfg)):
                lines_left += 1
                payee = re.sub(r"\d+", "", merchant)
                if payee in examples:
                    continue
                if len(examples) < 3:
                    examples[payee] = _mask_long_numbers(desc)
                else:
                    more = True
        d["not_recorded"] = {"lines": lines_left, "examples": list(examples.values()), "other_payees": more}
        return {"import_id": meta["import_id"], **d}

    # ---- info -----------------------------------------------------------------
    @app.get("/api/info")
    def info():
        modes = {k: {"about": v, "available": (live_allowed() if k == "live" else True)} for k, v in MODES.items()}
        return {
            "demo": demo,
            "modes": modes,
            "samples": {k: {kk: vv for kk, vv in s.items() if kk != "path"} for k, s in SAMPLES.items()},
            "limits": cfg.get("limits", {}),
            "approval_rules": cfg.get("approvals", {}).get("rules", []),
            "price_inr_per_line": cfg.get("finance", {}).get("price_inr_per_line"),
            "payments": "Razorpay test mode" if (not demo and _can_pay_live()) else "simulated provider",
            "steps": STEPS,
            "source_labels": {name: label for name, (label, _) in LABELS.items()},  # what the page calls each source
            "step_labels": STEP_LABELS,   # ... each step (the checks, the crash panel, the list of calls)
            "call_labels": CALL_LABELS,   # ... each call in the list of calls
            "sample_files": [{"name": n, "title": t} for n, t in SAMPLE_FILES.items()],
            "upload_max_mb": (DEMO_MAX_FILE_BYTES if demo else LOCAL_MAX_FILE_BYTES) // 1_000_000,
            "private_hours": DEMO_PRIVATE_TTL_SECONDS // 3600 if demo else None,
        }

    @app.get("/api/sample-files/{name}")
    def sample_file(name: str):
        if name not in SAMPLE_FILES:
            raise HTTPException(404, "No sample file with that name.")
        return FileResponse(IMPORT_SAMPLES / name, filename=name)

    # ---- uploads: read any export, show what was read, let a person correct it ----------
    @app.post("/api/imports", status_code=201)
    async def create_import(request: Request, filename: str = "upload", owner: str | None = Depends(owner_dep)):
        need_owner(owner)
        await run_in_threadpool(purge_expired)
        data = await request.body()
        limit = DEMO_MAX_FILE_BYTES if demo else LOCAL_MAX_FILE_BYTES
        if not data:
            raise HTTPException(400, "The file is empty.")
        if len(data) > limit:
            raise HTTPException(413, f"Files up to {limit // 1_000_000} MB can be read here.")
        if data[:5] == b"%PDF-":
            raise HTTPException(400, "PDFs can't be read yet. Download the statement from your bank's website as "
                                     "Excel or CSV instead.")
        if demo:
            await run_in_threadpool(drop_oldest_imports, owner)
        import_id = secrets.token_hex(8)
        name = re.sub(r"[^\w.\- ()]", "_", Path(filename).name)[:80] or "upload"
        meta = {"import_id": import_id, "filename": name, "bytes": len(data), "owner": owner if demo else None,
                "sha256": hashlib.sha256(data).hexdigest(), "created_ts": time.time()}
        (paths.imports / f"{import_id}.bin").write_bytes(data)
        (paths.imports / f"{import_id}.json").write_text(json.dumps(meta), encoding="utf-8")
        try:
            res = await run_in_threadpool(read_import, meta, {})
        except HTTPException:
            for suffix in (".bin", ".json"):
                (paths.imports / f"{import_id}{suffix}").unlink(missing_ok=True)
            raise
        return import_view(meta, res)

    @app.post("/api/imports/{import_id}/preview")
    def preview_import(import_id: str, choices: ImportChoices, owner: str | None = Depends(owner_dep)):
        meta = import_or_404(import_id, owner)
        return import_view(meta, read_import(meta, choices.as_dict()))

    # ---- runs -----------------------------------------------------------------
    @app.get("/api/runs")
    def list_runs(owner: str | None = Depends(owner_dep)):
        purge_expired()
        out = []
        for m in [m for m in workers.all_meta() if visible(m, owner)][:100]:
            run = store.get_run(m["run_id"])
            items = store.items(m["run_id"])
            counts: dict[str, int] = {}
            for it in items:
                counts[it["status"]] = counts.get(it["status"], 0) + 1
            worker = worker_state(m["run_id"], run)
            outcomes, waiting = _run_outcomes(store, cfg, m["run_id"], items, idle=not worker["running"])
            out.append({**_public_meta(m), "status": run["status"] if run else "STARTING",
                        "counts": counts, "outcomes": outcomes, "waiting": waiting, "worker": worker,
                        "payments_in_flight": [] if worker["running"] else payments_to_resume(store, cfg, m["run_id"])})
        return out

    @app.post("/api/runs", status_code=201)
    def new_run(body: NewRun, request: Request, owner: str | None = Depends(owner_dep)):
        purge_expired()
        return start_run(body, owner, decided_by(request, ""))

    def start_run(body: NewRun, owner: str | None = None, started_by: str = "") -> dict[str, str]:
        if body.mode not in MODES:
            raise HTTPException(400, f"Unknown data mode '{body.mode}'. Use replay, fixtures or live.")
        if body.mode == "live" and not live_allowed():
            raise HTTPException(400, "Live mode is off here. It needs CRUSTDATA_API_KEY in .env, and is never "
                                     "available in the public demo.")
        if demo and workers.running_count() >= DEMO_MAX_WORKERS:
            raise HTTPException(429, "The demo is busy with other runs. Try again in a few seconds.")
        if sum(bool(x) for x in (body.sample, body.lines, body.import_id)) != 1:
            raise HTTPException(400, "Send one of: a sample name, your own lines, or an uploaded file.")
        source, imported = None, None
        if body.sample:
            if body.sample not in SAMPLES:
                raise HTTPException(400, f"Unknown sample '{body.sample}'.")
            raw = SAMPLES[body.sample]["path"].read_text(encoding="utf-8")
            label = body.label or SAMPLES[body.sample]["title"]
        elif body.import_id:
            imported = import_or_404(body.import_id, owner)
            res = read_import(imported, body.choices.as_dict() if body.choices else {})
            if res.problems:
                raise HTTPException(400, res.problems[0])
            if demo and len(res.lines) > DEMO_MAX_LINES:
                raise HTTPException(413, f"The demo takes up to {DEMO_MAX_LINES} lines per file.")
            raw = json.dumps(res.lines, ensure_ascii=False, indent=1)
            label = body.label or imported["filename"]
            source = {"file": imported["filename"], "sha256": imported["sha256"], "sheet": res.sheet,
                      "header_row": res.header_row, "kind": res.kind, "money_in_left_out": res.money_in,
                      "rows_skipped": len(res.skipped)}
        else:
            lines = body.lines or []  # never empty here: exactly one of sample, lines and import_id was sent
            raw = json.dumps(lines, ensure_ascii=False, indent=1)
            label = body.label or "Uploaded batch"
            if demo and (len(lines) > DEMO_MAX_LINES or len(raw.encode()) > DEMO_MAX_BYTES):
                raise HTTPException(413, f"The demo takes up to {DEMO_MAX_LINES} lines per batch.")
        # A portal workspace has its own database and authenticated team members.
        # Only the original visitor-specific uploads use the per-run expiry rule.
        private = demo and not workspace and not body.sample
        if private:
            need_owner(owner)
        run_id = time.strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(2)
        sha = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
        input_path = paths.uploads / (f"{run_id}.json" if private else f"{sha}.json")
        if not input_path.exists():
            # Named by its content and reused by later runs of the same lines, so it must never exist half-written.
            tmp = input_path.with_name(f"{run_id}.tmp")
            tmp.write_text(raw, encoding="utf-8")
            tmp.replace(input_path)
        try:
            items, _ = load_items(input_path)
        except (ValueError, KeyError, TypeError) as e:
            raise HTTPException(400, f"That batch could not be read: {e}") from e
        if not items:
            raise HTTPException(400, "That batch has no lines.")
        meta = {
            "run_id": run_id, "label": label, "mode": body.mode, "slow": body.slow and body.mode != "live",
            "input_path": str(input_path), "lines": len(items),
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"), "kills": 0, "resumes": 0,
            "pay_provider": "razorpay" if (body.mode == "live" and _can_pay_live()) else "fake",
            "created_ts": time.time(), "owner": owner if private else None, "source": source,
            "started_by": started_by or None,
        }
        workers.save_meta(meta)
        workers.start(meta)
        if imported:  # the lines are saved; the uploaded file itself is no longer kept
            for suffix in (".bin", ".json"):
                (paths.imports / f"{imported['import_id']}{suffix}").unlink(missing_ok=True)
        return {"run_id": run_id}

    @app.get("/api/runs/{run_id}")
    def get_run(run_id: str, owner: str | None = Depends(owner_dep)):
        meta = meta_or_404(run_id, owner)
        worker = worker_state(run_id, store.get_run(run_id))
        run = store.get_run(run_id)  # read again: a worker that ended in between has recorded everything by now
        if run is None:  # the worker has not created the run yet
            return {"meta": _public_meta(meta), "status": "STARTING", "worker": worker, "lines": [], "outcomes": {},
                    "pending": [], "totals": None, "unit_economics": None, "log": workers.log_tail(run_id),
                    "recovery": {"can_resume": not worker["running"], "cut_off_steps": [], "payments_in_flight": []}}
        if not worker["running"]:
            # A worker killed after finishing a line, or after a payment, never reached its own metering, and the page
            # may offer nothing to run again. Charge what is finished; charges are once per line, so this is safe.
            billing.meter(store, cfg, run_id)
        report = build_report(store, run_id)
        steps: dict[str, dict[str, dict]] = {}
        for r in store.q("SELECT item_key, step, status, attempts FROM steps WHERE run_id=?", (run_id,)):
            steps.setdefault(r["item_key"], {})[r["step"]] = {"status": r["status"], "attempts": r["attempts"]}
        items = store.items(run_id)
        keys = {it["line_no"]: it["item_key"] for it in items}
        by_line = {it["line_no"]: it for it in items}
        # Where each line ended up and what it waits for, as the list of runs counts them. The page stamps each line and
        # lists "ready" items from these, rather than working them out again from the approvals.
        outcomes = line_outcomes(store, cfg, run_id, items)
        lines = []
        for row in report["lines"]:
            item = by_line[row["line"]]
            raw = json.loads(item["raw_json"])
            if row["status"] == "HELD_FRAUD":
                # Only the two strings behind a lookalike warning belong in the comparison.
                # Other decision metadata can contain private vendor details.
                extra = json.loads(item["decision_json"] or "{}").get("extra", {})
                for kind, received, known in (("domain", "lookalike_domain", "domain_on_file"),
                                               ("name", "invoice_name", "name_on_file")):
                    if extra.get(received) and extra.get(known):
                        row["comparison"] = {"kind": kind, "received": extra[received], "known": extra[known]}
                        break
            st = steps.get(keys[row["line"]], {})
            outcome, waiting = outcomes[row["line"]]
            for f in ("paid_in", "posted_in"):
                if row[f]:
                    # The run that paid or posted this line, named only when this browser may open it; else the page
                    # says "another run".
                    other = workers.load_meta(row[f]["run_id"])
                    if other is not None and not visible(other, owner):
                        other = None
                    row = {**row, f: {**row[f], "run_id": other["run_id"] if other else None,
                                      "label": other.get("label") if other else None,
                                      "created_at": other.get("created_at") if other else None}}
            lines.append({**row, "outcome": outcome, "waiting": waiting,
                          "steps": [{"step": s, **st.get(s, {"status": "WAITING", "attempts": 0})} for s in STEPS],
                          "invoice_no": raw.get("invoice_no"), "vendor_id": raw.get("vendor_id"),
                          "sender_email": raw.get("sender_email"), "gstin": raw.get("gstin"),
                          "bank_account": _masked_bank(raw.get("bank_account"))})
        # What a crash left unfinished, read from the run's own rows so it survives a console restart. Only with no
        # worker running: while one runs, a started step or payment is simply in progress. A payment still
        # IN_FLIGHT was started and its outcome never recorded; resuming settles it, asking the provider first.
        idle = not worker["running"]
        counts, _ = _count_outcomes(outcomes, idle)  # the counts at the top of the page, as the list of runs has them
        cut_off = [{"line": no, "step": s} for no, key in keys.items() for s in STEPS
                   if idle and steps.get(key, {}).get(s, {}).get("status") == "STARTED"]
        in_flight = payments_to_resume(store, cfg, run_id) if idle else []
        recovery = {"can_resume": idle and (run["status"] == "RUNNING" or bool(in_flight)),
                    "cut_off_steps": cut_off, "payments_in_flight": in_flight}
        # A release says where it would be posted, or that it can't be (approvals.release_target, which the terminal's
        # decision card shows too).
        pending = [{"line": p["item"]["line_no"], "action": p["action"], "amount_inr": p["amount_inr"],
                    "need": p["need"],
                    "have": [{"approver": h["approver"], "decision": h["decision"]} for h in p["have"]]}
                   | ({"posts_to": p["posts_to"]} if p["action"] == "RELEASE_HOLD" else {"tds": p.get("tds")})
                   for p in approvals.pending_actions(store, cfg, run_id)]
        ue = unit_economics(report, cfg)
        retried = store.row("SELECT COALESCE(SUM(attempts - 1), 0) AS n FROM steps WHERE run_id=?", (run_id,))["n"]
        adopted = store.row("SELECT COUNT(*) AS n FROM ledger WHERE run_id=? AND op='adopt_existing_order'",
                            (run_id,))["n"]
        return {
            "meta": _public_meta(meta), "status": run["status"], "worker": worker,
            "lines": lines, "outcomes": counts, "pending": pending, "unit_economics": ue, "recovery": recovery,
            "totals": {k: report[k] for k in ("elapsed_seconds", "total_cost_inr", "ledger_calls", "cache_hits",
                                              "replay")}
            | {"steps_redone_after_crash": retried, "orders_adopted_after_crash": adopted,
               "posted": store.row("SELECT COUNT(*) AS n FROM journal WHERE run_id=?", (run_id,))["n"],
               # Measured, not assumed: lines with more than one journal entry, or more than one order at the provider
               # (counted there after paying). A payment not counted yet is said to be, never taken as fine.
               "posted_twice": store.row("SELECT COUNT(*) AS n FROM (SELECT item_key FROM journal WHERE run_id=? "
                                         "GROUP BY item_key HAVING COUNT(*) > 1)", (run_id,))["n"],
               "paid_twice": sum(((row["payment"] or {}).get("orders") or 0) > 1 for row in report["lines"]),
               # ... only those this run's provider can count.
               "payments_not_counted": sum(bool(row["payment"]) and row["payment"]["status"] == "CREATED"
                                           and row["payment"]["provider"] == meta.get("pay_provider")
                                           and row["payment"]["orders"] is None for row in report["lines"])},
            "log": workers.log_tail(run_id) if worker["exit_code"] not in (None, 0) else "",
        }

    @app.post("/api/runs/{run_id}/kill")
    def kill(run_id: str, owner: str | None = Depends(owner_dep)):
        meta = meta_or_404(run_id, owner)
        if not workers.kill(run_id):
            if workers.state(run_id)["running"]:
                raise HTTPException(409, "This worker was started outside this console, from a terminal or before the "
                                         "console restarted, so it can't be crashed from here.")
            raise HTTPException(409, "No worker is running for this run, so there is nothing to crash.")
        meta["kills"] = int(meta.get("kills", 0)) + 1
        meta["killed_last"] = True  # the latest worker was stopped by a kill, not by an error; cleared on the next start
        workers.save_meta(meta)
        return {"killed": True, "kills": meta["kills"]}

    @app.post("/api/runs/{run_id}/resume")
    def resume(run_id: str, owner: str | None = Depends(owner_dep)):
        meta = meta_or_404(run_id, owner)
        if workers.state(run_id)["running"]:
            raise HTTPException(409, "This run is already running.")
        if demo and workers.running_count() >= DEMO_MAX_WORKERS:
            raise HTTPException(429, "The demo is busy with other runs. Try again in a few seconds.")
        meta["resumes"] = int(meta.get("resumes", 0)) + 1
        meta["killed_last"] = False
        workers.save_meta(meta)
        workers.start(meta, settle=bool(store.q("SELECT 1 FROM payments WHERE run_id=? LIMIT 1", (run_id,))))
        return {"resumed": True}

    @app.post("/api/runs/{run_id}/decisions")
    def decide(run_id: str, body: Decision, request: Request, owner: str | None = Depends(owner_dep)):
        meta_or_404(run_id, owner)
        pending = approvals.pending_actions(store, cfg, run_id)
        match = [p for p in pending if p["item"]["line_no"] == body.line and p["action"] == body.action]
        if not match:
            raise HTTPException(409, f"Line {body.line} has no {body.action} waiting for a decision.")
        p = match[0]
        name = decided_by(request, body.approver)
        if not approvals.person(name):
            raise HTTPException(400, "Type your name. It is recorded with the decision.")
        if approvals.has_decided(p["have"], name):
            raise HTTPException(409, f"{name} has already decided this. A second approval must come from "
                                     "someone else.")
        approvals.record(store, run_id, p["item"]["item_key"], p["action"], name, body.approve,
                         (body.reason or "").strip() or None)
        st, rows = approvals.state(store, cfg, run_id, p["item"]["item_key"], p["action"], p["amount_inr"])
        return {"state": st, "approvals": len(approvals.approved_by(rows)), "need": p["need"]}

    @app.post("/api/runs/{run_id}/settle")
    def settle(run_id: str, owner: str | None = Depends(owner_dep)):
        meta = meta_or_404(run_id, owner)
        run = store.get_run(run_id)
        if not run or run["status"] == "RUNNING" or workers.state(run_id)["running"]:
            raise HTTPException(409, "Let the run finish before paying.")
        if demo and workers.running_count() >= DEMO_MAX_WORKERS:
            raise HTTPException(429, "The demo is busy with other runs. Try again in a few seconds.")
        if meta.get("killed_last"):
            meta["killed_last"] = False
            workers.save_meta(meta)
        workers.start(meta, settle=True)
        return {"started": True, "provider": meta.get("pay_provider")}

    # ---- vendor holds: what `main.py holds` lists and clears ------------------------
    @app.get("/api/holds")
    def list_holds():
        by_vendor: dict[str, dict[str, Any]] = {}
        for h in rechecks.open_holds(store):
            v = by_vendor.setdefault(h["vendor_id"], {"vendor_id": h["vendor_id"], "do_not_pay": False, "holds": [],
                                                      "name": vendor_names.get(h["vendor_id"])})
            v["do_not_pay"] = v["do_not_pay"] or bool(h["do_not_pay"])
            v["holds"].append({k: h[k] for k in ("hold_id", "reason", "raised_at")})
        return {"vendors": list(by_vendor.values()), "can_clear": not demo}

    @app.post("/api/holds/clear")
    def clear_hold(body: ClearHolds, request: Request):
        if demo:
            raise HTTPException(403, "Holds can't be cleared in the public demo, where every visitor shares them.")
        name = decided_by(request, body.approver)
        if not name:
            raise HTTPException(400, "Type your name. It is recorded with the decision.")
        try:
            n = rechecks.clear_holds(store, body.vendor_id, name, body.reason, seen=set(body.holds))
        except rechecks.RecheckError as e:
            raise HTTPException(400 if not body.reason.strip() else 409, str(e)) from e
        return {"cleared": n}

    @app.get("/api/runs/{run_id}/ledger")
    def ledger(run_id: str, owner: str | None = Depends(owner_dep)):
        meta_or_404(run_id, owner)
        lines = {it["item_key"]: it["line_no"] for it in store.items(run_id)}
        rows = store.q("SELECT ts, item_key, step, attempt, provider, op, units, unit_type, cost_inr, latency_ms, ok, "
                       "cache_hit, detail FROM ledger WHERE run_id=? ORDER BY id", (run_id,))
        # r.keys(), not r: iterating a sqlite3.Row gives its values, not its column names.
        return [{**{k: r[k] for k in r.keys() if k != "item_key"}, "line": lines.get(r["item_key"])} for r in rows]  # noqa: SIM118

    @app.get("/api/runs/{run_id}/evidence/{evidence_id}")
    def evidence(run_id: str, evidence_id: str, owner: str | None = Depends(owner_dep)):
        meta_or_404(run_id, owner)
        row = store.evidence(evidence_id)
        if not row or row["run_id"] != run_id:
            raise HTTPException(404, "No stored response with that id in this run.")
        return {"evidence_id": evidence_id, "source": row["source"], "url": row["url"],
                "retrieved_at": row["retrieved_at"], "body_sha256": row["body_sha256"], "body": row["body"][:400_000]}

    def tally_for(run_id: str, owner: str | None) -> dict[str, Any]:
        meta_or_404(run_id, owner)
        try:
            return tally_entries(store, cfg, run_id)
        except ValueError as e:
            raise HTTPException(409, str(e)) from e

    @app.get("/api/runs/{run_id}/tally")
    def tally_preview(run_id: str, owner: str | None = Depends(owner_dep)):
        data = tally_for(run_id, owner)
        return {**tally_json(data), "file_name": tally_file_name(run_id, data["sample"])}

    @app.get("/api/runs/{run_id}/tally.xml")
    def tally_file(run_id: str, owner: str | None = Depends(owner_dep)):
        data = tally_for(run_id, owner)
        return Response(tally_xml(data), media_type="application/xml", headers={"cache-control": "no-store",
                        "content-disposition": f'attachment; filename="{tally_file_name(run_id, data["sample"])}"'})

    @app.get("/api/runs/{run_id}/results.xlsx")
    def results(run_id: str, owner: str | None = Depends(owner_dep)):
        meta = meta_or_404(run_id, owner)
        items = store.items(run_id)
        if len(items) < (meta.get("lines") or 1):     # the worker saves them one by one as it starts
            raise HTTPException(409, "This run's lines are still being loaded. Try again in a moment.")
        facts = [("Run", meta.get("label") or run_id), ("Run ID", run_id), ("Started", meta.get("created_at")),
                 ("Data used", MODES.get(meta["mode"], meta["mode"]))]
        body = results_workbook(build_report(store, run_id), line_outcomes(store, cfg, run_id, items), items, facts)
        return Response(body, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        headers={"content-disposition": f'attachment; filename="settlebot-{run_id}.xlsx"',
                                 "cache-control": "no-store"})

    app.include_router(checks_router(DEMO_MAX_FILE_BYTES // 4 if demo else LOCAL_MAX_FILE_BYTES))  # settlebot/checks

    # ---- page -------------------------------------------------------------------
    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.get("/", include_in_schema=False)
    def index():
        return FileResponse(STATIC / "index.html")

    @app.get("/api/docs", include_in_schema=False)
    def api_docs():
        return HTMLResponse(DOCS_PAGE)

    @app.get("/healthz", include_in_schema=False)
    def health():
        return {"ok": True}

    from .body_limit import BodyLimit
    # An upload has the file's own limit. Anything else has room for the largest batch of lines, or a file sent inside JSON.
    file, other = (DEMO_MAX_FILE_BYTES, 5 * DEMO_MAX_BYTES) if demo else (LOCAL_MAX_FILE_BYTES, LOCAL_MAX_FILE_BYTES * 3 // 2)
    app.add_middleware(BodyLimit, limit=lambda path: file if path == "/api/imports" else other)

    return app


def _public_meta(m: dict[str, Any]) -> dict[str, Any]:
    out = {k: m.get(k) for k in ("run_id", "label", "mode", "slow", "lines", "created_at", "kills", "resumes",
                                 "pay_provider", "source", "started_by")}
    # Runs saved before this flag existed: any kill counts, as the page assumed then.
    out["killed_last"] = bool(m.get("killed_last", bool(m.get("kills"))))
    out["private"] = bool(m.get("owner"))
    if m.get("owner") and m.get("created_ts"):
        out["deleted_after_ts"] = float(m["created_ts"]) + DEMO_PRIVATE_TTL_SECONDS
    return out


def _run_outcomes(store: Store, cfg: dict[str, Any], run_id: str, items: list[Any],
                  idle: bool) -> tuple[dict[str, int], dict[str, int]]:
    """For the list of runs: how many lines ended up where, and what in the run is waiting for a person, counted from
    report.line_outcomes. Pay and post count only while no worker is running for the run: with one running, they are
    being settled or have to wait."""
    return _count_outcomes(line_outcomes(store, cfg, run_id, items), idle)


def _count_outcomes(lines: dict[int, tuple[str, str | None]],
                    idle: bool) -> tuple[dict[str, int], dict[str, int]]:
    """Counts report.line_outcomes' answers. The list of runs and the counts at the top of a run's page both come from
    here, so the two always say the same."""
    outcomes: dict[str, int] = {}
    waiting: dict[str, int] = {}
    for outcome, wait in lines.values():
        outcomes[outcome] = outcomes.get(outcome, 0) + 1
        if wait == "decide" or (wait and idle):
            waiting[wait] = waiting.get(wait, 0) + 1
    return outcomes, waiting


def _mask_long_numbers(text: str | None) -> str | None:
    """Card and account numbers in a preview show only their last 4 digits."""
    return re.sub(r"\d{9,}", lambda m: mask_account(m.group()), text) if text else text


def _masked_bank(b: dict[str, Any] | None) -> dict[str, Any] | None:
    if not b:
        return None
    return {"account": mask_account(b.get("account_number")), "ifsc": b.get("ifsc"), "name": b.get("name")}
