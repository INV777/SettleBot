"""One worker per run, enforced by the operating system.

`main.py run` holds a lock file for its whole life, so two workers can never check, post or pay the same run at once.
Two payment workers could both ask the provider for a receipt, both find no order, and both place one: Razorpay does
not refuse a second order with the same receipt.

The operating system drops the lock the moment the process ends, `kill -9` included, so a crash never leaves a stale
lock and the next worker can resume at once. The file itself stays, empty; only a lock held on it means anything.
Nothing may delete it while a worker runs: on Linux the next worker would then lock a new file beside the old one.
It works between processes on one computer. A state file shared over a network drive is not covered.
"""
from __future__ import annotations

import re
from pathlib import Path

from filelock import FileLock, Timeout

from .models import sha256

# Windows may take a moment to drop a killed process's lock, and the console tests a lock by briefly taking it.
WAIT_SECONDS = 3.0


class RunBusy(Exception):
    """Another worker has this run, or its lock can't be used, so nobody can tell."""


def lock_path(db: str | Path, run_id: str) -> Path:
    """Next to the state file, so everyone who opens that file agrees on it. The hash keeps apart run ids that look the
    same once characters a file name can't have are replaced."""
    db = Path(db).resolve()
    name = re.sub(r"[^\w.-]", "_", run_id, flags=re.ASCII)[:60]
    return db.with_name(f"{db.name}.{name}-{sha256(run_id)[:8]}.lock")


def _lock(path: Path) -> FileLock:
    # preserve_lock_file: never delete the file (a worker could then lock the deleted one while another locks a new
    # one), and never fall back to a marker file, which a kill -9 would leave behind.
    return FileLock(path, preserve_lock_file=True)


def hold_run(db: str | Path, run_id: str, wait: float = WAIT_SECONDS) -> FileLock:
    """Take the run for this process, or raise RunBusy. Release it, or just exit."""
    path = lock_path(db, run_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = _lock(path)
    try:
        lock.acquire(timeout=wait)
    except Timeout:
        raise RunBusy(f"run '{run_id}' already has a worker running, started from another terminal or the console. "
                      "Nothing was done here. Let it finish, then run this again.") from None
    except OSError as e:  # another user's file, a read-only folder, or a file system without locks
        raise RunBusy(f"can't lock run '{run_id}', so another worker could be on it. Nothing was done here. Check that "
                      f"you can write to {path} ({e.strerror or e}).") from e
    return lock


def is_held(db: str | Path, run_id: str) -> bool:
    """Whether some process is working on this run now, whoever started it. A lock that can't be tested counts as held,
    so nothing is offered that might start a second worker. Tests the lock by taking it for an instant,
    so callers in one process must not test the same run at the same time (Workers holds its own lock around this)."""
    path = lock_path(db, run_id)
    if not path.exists():
        return False
    lock = _lock(path)
    try:
        lock.acquire(timeout=0)
    except (Timeout, OSError):
        return True
    lock.release()
    return False
