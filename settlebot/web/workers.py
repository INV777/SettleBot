"""Run workers as separate processes, so a crash in one is a real crash.

The console never runs the pipeline inside the web server. Each run (and each settlement) is
`python main.py run ...` in its own process, exactly what you would type at a terminal. Killing it
from the console is a real SIGKILL (TerminateProcess on Windows); resuming starts the same command
again, and the checkpointed steps decide what is redone.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..worker_lock import WAIT_SECONDS, is_held

ROOT = Path(__file__).resolve().parents[2]
MAIN = ROOT / "main.py"

MODES = {
    "replay": "Crustdata responses recorded on 22 Nov 2026 for the sample bank lines' payees (Swiggy, AWS EMEA and a "
              "Paytm payee); other payees are not looked up. No keys, nothing spent.",
    "fixtures": "Invented test data. Shows every kind of hold; never a real check.",
    "live": "Live Crustdata (and Claude, if a key is set). Spends credits.",
}
# Slow motion, so a viewer can crash the worker mid-run: a delay inside each source call (a kill
# there lands mid-step, and that step is redone) plus a short pause after every step.
SLOW_CALL_SECONDS = 0.8
SLOW_STEP_PAUSE_SECONDS = 0.25


@dataclass
class Paths:
    data: Path

    @property
    def db(self) -> Path:
        return self.data / "console.db"

    @property
    def out(self) -> Path:
        return self.data / "out"

    @property
    def uploads(self) -> Path:
        return self.data / "uploads"

    @property
    def meta(self) -> Path:
        return self.data / "runs"

    @property
    def imports(self) -> Path:
        return self.data / "imports"

    @property
    def provider_db(self) -> Path:
        return self.data / "fake_provider.db"

    def make(self) -> None:
        self.data.mkdir(mode=0o700, parents=True, exist_ok=True)   # bank details: only this user may look in
        for p in (self.data, self.out, self.uploads, self.meta, self.imports):
            p.mkdir(parents=True, exist_ok=True)


@dataclass
class Job:
    proc: subprocess.Popen
    kind: str               # "run" | "settle"
    started: float
    log: Any = None


API_KEY_NAMES = ("CRUSTDATA_API_KEY", "ANTHROPIC_API_KEY", "RAZORPAY_KEY_ID", "RAZORPAY_KEY_SECRET")


@dataclass
class Workers:
    paths: Paths
    config_path: Path
    keyless: bool = False  # public demo: workers never see an API key, so they cannot spend anything
    workspace: bool = False  # team runs share previous postings, refusals and simulated payments
    jobs: dict[str, Job] = field(default_factory=dict)
    lock: threading.Lock = field(default_factory=threading.Lock)
    _seen: dict[str, tuple[int, int, dict[str, Any]]] = field(default_factory=dict)  # all_meta's cache, by file name

    # ---- run metadata (survives a console restart) -------------------------
    def meta_path(self, run_id: str) -> Path:
        return self.paths.meta / f"{run_id}.json"

    def input_path(self, meta: dict[str, Any]) -> Path:
        """The lines a run was given. The saved path is absolute, so a workspace restored into another folder has them
        beside it, not where they were first written. Runner refuses a file whose content differs, wherever it is."""
        own = self.paths.uploads / re.split(r"[\\/]", meta["input_path"])[-1]
        return own if own.exists() else Path(meta["input_path"])

    def load_meta(self, run_id: str) -> dict[str, Any] | None:
        p = self.meta_path(run_id)
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None

    def save_meta(self, meta: dict[str, Any]) -> None:
        p = self.meta_path(meta["run_id"])
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, p)
        self._seen.pop(p.name, None)

    def all_meta(self) -> list[dict[str, Any]]:
        """Every run's metadata, newest first. Open pages ask for this every few seconds and a team keeps its runs for
        good, so only files that changed since the last call are read again."""
        found = {}
        with os.scandir(self.paths.meta) as entries:
            for entry in entries:
                if not entry.name.endswith(".json"):
                    continue
                try:
                    st = entry.stat()
                    known = self._seen.get(entry.name)
                    if known is None or known[:2] != (st.st_mtime_ns, st.st_size):
                        known = (st.st_mtime_ns, st.st_size, json.loads(Path(entry.path).read_text(encoding="utf-8")))
                    found[entry.name] = known
                except (OSError, ValueError):
                    continue
        self._seen = found
        return sorted((dict(m) for _, _, m in found.values()), key=lambda m: m.get("created_at", ""), reverse=True)

    # ---- commands ----------------------------------------------------------
    def command(self, meta: dict[str, Any], settle: bool = False) -> list[str]:
        p = self.paths
        cmd = [sys.executable, str(MAIN), "run", str(self.input_path(meta)), "--run-id", meta["run_id"],
               "--db", str(p.db), "--out", str(p.out), "--config", str(self.config_path)]
        mode = meta["mode"]
        if mode == "replay":
            cmd.append("--replay")
        elif mode == "fixtures":
            cmd.append("--fake")
        if self.keyless:
            cmd.append("--no-llm")
            if not self.workspace:
                cmd.append("--separate-runs")
        if meta.get("slow") and mode != "live":
            cmd += ["--slow", str(SLOW_CALL_SECONDS), "--pace", str(SLOW_STEP_PAUSE_SECONDS)]
        if settle:
            cmd += ["--pay", "--approver", "console"]
            if meta.get("pay_provider") == "fake":
                cmd += ["--pay-provider", "fake", "--fake-remote-db", str(p.provider_db)]
        return cmd

    def start(self, meta: dict[str, Any], settle: bool = False) -> None:
        with self.lock:
            self._reap()
            job = self.jobs.get(meta["run_id"])
            if job and job.proc.poll() is None:
                raise RuntimeError("this run already has a worker running")
            # A worker this console didn't start may still have the run (see state). The worker itself refuses then too:
            # it takes the run's lock before it does anything, so two can't pay at once even if they start together.
            # Stays open while the worker writes to it; closed when the job is killed or reaped.
            log = open(self.paths.meta / f"{meta['run_id']}.log", "a", encoding="utf-8")  # noqa: SIM115
            log.write(f"\n--- {'settle' if settle else 'run'} started {time.strftime('%Y-%m-%d %H:%M:%S')}\n")
            log.flush()
            env = dict(os.environ, PYTHONIOENCODING="utf-8")
            if self.keyless:  # set to empty so a .env file can't fill them back in either
                env.update({k: "" for k in API_KEY_NAMES})
                for key in ("DATABASE_URL", "POSTGRES_PASSWORD", "SETTLEBOT_SECRET", "SETTLEBOT_DATABASE_URL"):
                    env.pop(key, None)
            proc = subprocess.Popen(self.command(meta, settle), cwd=str(ROOT), stdin=subprocess.DEVNULL,
                                    stdout=log, stderr=subprocess.STDOUT, env=env)
            self.jobs[meta["run_id"]] = Job(proc, "settle" if settle else "run", time.time(), log)

    def kill(self, run_id: str) -> bool:
        with self.lock:
            job = self.jobs.get(run_id)
            if not job or job.proc.poll() is not None:
                return False
            job.proc.kill()  # SIGKILL on POSIX, TerminateProcess on Windows: no cleanup runs
            job.proc.wait()
            end = time.monotonic() + WAIT_SECONDS
            while is_held(self.paths.db, run_id) and time.monotonic() < end:  # Windows can take a moment to let go
                time.sleep(0.05)
            if job.log:
                job.log.write(f"--- killed from the console {time.strftime('%Y-%m-%d %H:%M:%S')}\n")
                job.log.close()
            return True

    def state(self, run_id: str) -> dict[str, Any]:
        """Whether a worker has this run now. `ours` is False for one this console did not start: from a terminal,
        or by a console that was itself killed. It still holds the run's lock, so this console sees it."""
        with self.lock:
            job = self.jobs.get(run_id)
            code = job.proc.poll() if job else None
            if job and code is None:
                return {"running": True, "ours": True, "kind": job.kind, "exit_code": None}
            if is_held(self.paths.db, run_id):
                return {"running": True, "ours": False, "kind": None, "exit_code": None}
            return {"running": False, "ours": True, "kind": job.kind if job else None, "exit_code": code}

    def running_count(self) -> int:
        with self.lock:
            return sum(1 for j in self.jobs.values() if j.proc.poll() is None)

    def forget(self, run_id: str) -> None:
        """Kill any worker and delete the run's metadata and log (its database rows are the caller's)."""
        self.kill(run_id)
        with self.lock:
            self.jobs.pop(run_id, None)
        for p in (self.meta_path(run_id), self.paths.meta / f"{run_id}.log"):
            p.unlink(missing_ok=True)

    def log_tail(self, run_id: str, chars: int = 1500) -> str:
        p = self.paths.meta / f"{run_id}.log"
        if not p.exists():
            return ""
        text = p.read_text(encoding="utf-8", errors="replace")
        return text[-chars:]

    def _reap(self) -> None:
        for job in self.jobs.values():
            if job.proc.poll() is not None and job.log and not job.log.closed:
                job.log.close()

    def stop_all(self) -> None:
        with self.lock:
            for job in self.jobs.values():
                if job.proc.poll() is None:
                    job.proc.kill()
                    job.proc.wait()
                if job.log and not job.log.closed:
                    job.log.close()
