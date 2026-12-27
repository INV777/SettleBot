"""Translate a browser demo or an authenticated organisation into one engine.

The existing worker CLI expects a SQLite file and local input/output paths.
Separate directories isolate those files, provider receipts and worker handles.
A single web process owns the worker registry. Never start multiple replicas
against the same volume.
"""
from __future__ import annotations

import asyncio
import contextlib
import gc
import json
import os
import re
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path

import yaml
from fastapi import FastAPI, HTTPException
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field

from ..config import load_config
from ..pii_guard import mask_account
from ..vendors import load_vendor_master
from ..web.app import create_app
from ..web.workers import ROOT, Workers

TTL = 3600
MAX_PROCESSES = 6
MAX_GUEST_PROCESSES = 4     # anyone can start a guest check, so two workers are always left for teams
MAX_RESIDENT = 64
MAX_GUEST_SPACES = 400      # guest folders on disk; each one is deleted an hour after it was made
MAX_VENDORS = 1000
# Free space below which new files and checks are refused. Guests stop first, so they cannot use the room that a team's
# approvals and checkpoints need.
MIN_FREE_BYTES = {"demo": 1 << 30, "team": 256 << 20}
SAFE_ID = re.compile("[0-9a-f]{32}")


class Vendor(BaseModel):
    vendor_id: str = Field(pattern=r"^[A-Z0-9][A-Z0-9_-]{1,23}$")
    name: str = Field(min_length=2, max_length=110, pattern=r"^[^<>\r\n]+$")
    domain: str = Field(max_length=120, pattern=r"^[a-z0-9][a-z0-9.-]*\.[a-z]{2,24}$")
    account: str = Field(pattern=r"^[0-9]{6,20}$")
    ifsc: str = Field(pattern=r"^[A-Z]{4}0[A-Z0-9]{6}$")

    def row(self):
        if not self.name.strip() or ".." in self.domain:
            raise HTTPException(422, "Check the vendor name and domain.")
        return {"vendor_id": self.vendor_id, "legal_name": self.name.strip(), "domains": [self.domain],
                "bank_account": {"name": self.name.strip(), "account_number": self.account, "ifsc": self.ifsc}}


def save(path: Path, content: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        f.write(content)
        f.flush()
        os.fsync(f.fileno())  # else a power cut can leave the new name on an empty file
    os.replace(tmp, path)


def made(path: Path) -> float:
    try:
        return (path / ".expires").stat().st_mtime
    except OSError:
        return 0


@dataclass
class Space:
    app: FastAPI
    touched: float
    active: int = 0
    writes: asyncio.Lock = field(default_factory=asyncio.Lock)

    @property
    def workers(self) -> Workers:
        return self.app.state.workers


class Spaces:
    def __init__(self, root: Path):
        self.root = root.resolve()
        self.cache: dict[tuple[str, str], Space] = {}
        self.lock = asyncio.Lock()
        self.starting = 0
        self.starting_guests = 0
        self.initial = load_config(ROOT / "config.yaml")
        self.initial["vendor_master"] = str(ROOT / self.initial["vendor_master"])
        self.base_vendors = load_vendor_master(self.initial)
        for section in ("demo", "team"):
            (self.root / section).mkdir(parents=True, exist_ok=True)

    def directory(self, section: str, key: str) -> Path:
        if section not in ("demo", "team") or not SAFE_ID.fullmatch(key):
            raise ValueError("Bad space identifier")
        path = self.root / section / key
        if path.resolve() != path:
            raise ValueError("Unexpected storage location")
        return path

    def _vendors(self, org: str):
        path = self.directory("team", org) / "vendors.json"
        return load_vendor_master({"vendor_master": str(path)}) if path.exists() else self.base_vendors.copy()

    def vendor_list(self, org: str):
        return [{"id": key, "name": v["legal_name"], "domains": v.get("domains", []),
                 "account": mask_account((v.get("bank_account") or {}).get("account_number") or ""),
                 "sample": key in self.base_vendors} for key, v in self._vendors(org).items()]

    def change_vendor(self, org: str, key: str, vendor: Vendor | None):
        space = self.cache.get(("team", org))
        if space and (space.active or space.workers.running_count()):
            raise HTTPException(409, "Wait until the current check finishes.")
        rows = self._vendors(org)
        if key in self.base_vendors:
            raise HTTPException(409, "The built-in examples are read-only.")
        if vendor is None:
            if not rows.pop(key, None):
                raise HTTPException(404, "Vendor not found.")
        elif key in rows:
            raise HTTPException(409, "This identifier already exists.")
        elif len(rows) >= MAX_VENDORS:
            raise HTTPException(409, f"A workspace can hold up to {MAX_VENDORS} vendors.")
        else:
            rows[key] = vendor.row()
        path = self.directory("team", org)
        path.mkdir(exist_ok=True)
        save(path / "vendors.json", json.dumps({"vendors": list(rows.values())}, ensure_ascii=False))
        # Refresh the preview's name index on the next request.
        self.cache.pop(("team", org), None)

    def need_storage(self, section: str) -> None:
        if shutil.disk_usage(self.root).free < MIN_FREE_BYTES[section]:
            raise HTTPException(503, "The server is short of storage, so new files and checks are paused. "
                                     "Finished results are still available.")

    def _create(self, section: str, key: str) -> Space:
        path = self.directory(section, key)
        # Every visit without a cookie gets a new guest ID, so a script could otherwise fill the disk with folders.
        # The folders are counted last, and only for a guest who has none yet. When they run out, the oldest one that
        # nobody has used makes room. Its visitor loses nothing, because their next click makes the folder again.
        if section == "demo" and not path.exists():
            folders = [p for p in path.parent.iterdir() if SAFE_ID.fullmatch(p.name)]
            if len(folders) >= MAX_GUEST_SPACES and not any(map(self._retire_unused, sorted(folders, key=made))):
                raise HTTPException(503, "The guest demo is full. Please try again later.")
        path.mkdir(exist_ok=True)
        config = ROOT / "config.yaml"
        if section == "team":
            master = path / "vendors.json"
            if not master.exists():
                save(master, json.dumps({"vendors": list(self.base_vendors.values())}))
            config = path / "team.yaml"
            save(config, yaml.safe_dump({**self.initial, "vendor_master": str(master)}))
        elif not (path / ".expires").exists():
            save(path / ".expires", str(time.time()+TTL))
        app = create_app(data_dir=path, config_path=config, demo=True, seed=False, workspace=section == "team")
        return Space(app, time.monotonic())

    def _space(self, section: str, key: str):
        index = (section, key)
        if index not in self.cache:
            if len(self.cache) >= MAX_RESIDENT:
                idle = [k for k, v in self.cache.items() if not v.active and not v.workers.running_count()]
                if not idle:
                    raise HTTPException(503, "All workspaces are busy. Please retry shortly.")
                old = min(idle, key=lambda k: self.cache[k].touched)
                self.cache.pop(old).workers.stop_all()
            self.cache[index] = self._create(section, key)
        return self.cache[index]

    @contextlib.asynccontextmanager
    async def use(self, section: str, key: str, write: bool, launching: bool):
        # Pin this engine until the request finishes, including any wait for a write.
        async with self.lock:
            item = await run_in_threadpool(self._space, section, key)
            item.touched = time.monotonic()
            item.active += 1
        try:
            if not write:
                yield item
                return
            # An upload in one workspace must not delay writes in another.
            async with item.writes:
                guest = section == "demo"
                if launching:
                    async with self.lock:
                        counts = {k: v.workers.running_count() for k, v in self.cache.items()}
                        guests = sum(n for k, n in counts.items() if k[0] == "demo")
                        if (self.starting + sum(counts.values()) >= MAX_PROCESSES
                                or (guest and self.starting_guests + guests >= MAX_GUEST_PROCESSES)):
                            raise HTTPException(429, "All check workers are busy. Try again in a few seconds.")
                        self.starting += 1
                        self.starting_guests += guest
                try:
                    yield item
                finally:
                    if launching:
                        self.starting -= 1
                        self.starting_guests -= guest
        finally:
            item.active -= 1

    def cleanup(self):
        """Both halves at once. The site's own sweep holds the lock for the first half only."""
        self.retire()
        self.delete_retired()

    def delete_retired(self):
        """Delete renamed guest folders. No request can reach one, so this needs no lock. On Windows a database file
        may still be closing, and a renamed folder is recognised again on the next sweep."""
        for path in (self.root / "demo").iterdir():
            if (path.name.startswith(".expired-") and SAFE_ID.fullmatch(path.name[9:])
                    and path.is_dir() and path.resolve() == path):
                with contextlib.suppress(OSError):
                    shutil.rmtree(path)

    def _set_aside(self, path: Path) -> bool:
        """Under the lock: rename one guest folder out of reach, unless a request is using it."""
        entry = self.cache.get(("demo", path.name))
        if entry and entry.active:
            return False
        if entry:
            entry.workers.stop_all()
            del self.cache[("demo", path.name)]
            del entry
            gc.collect()
        # Only marked demo directories under this instance's own root expire.
        path.rename(path.with_name(".expired-" + path.name))
        return True

    def _retire_unused(self, path: Path) -> bool:
        try:
            if any(any((path / name).iterdir()) for name in ("runs", "imports")):
                return False
            if not self._set_aside(path):
                return False
        except OSError:  # half made, or a file still closing on Windows
            return False
        # Deleted now, not at the next sweep: a script asking for folder after folder would pile these up on the disk.
        shutil.rmtree(path.with_name(".expired-" + path.name), ignore_errors=True)
        return True

    def retire(self):
        """Under the lock: rename expired guest folders out of reach and drop abandoned team uploads."""
        for path in (self.root / "demo").iterdir():
            if not SAFE_ID.fullmatch(path.name) or path.resolve() != path or not path.is_dir():
                continue
            marker = path / ".expires"
            try:
                try:
                    expires = float(marker.read_text(encoding="utf-8"))
                except (FileNotFoundError, ValueError):
                    # A crash while the folder was being made. It would never expire, so it gets its hour from now.
                    save(marker, str(time.time()+TTL))
                    continue
                if expires > time.time():
                    continue
                self._set_aside(path)
            except OSError:
                # A file may still be closing on Windows. Retry on the next sweep.
                continue
        # Abandoned team previews are temporary even when completed runs are permanent.
        for meta in (self.root / "team").glob("*/imports/*.json"):
            if meta.resolve() != meta or not SAFE_ID.fullmatch(meta.parent.parent.name):
                continue
            space = self.cache.get(("team", meta.parent.parent.name))
            if space and space.active:
                continue
            try:
                if meta.stat().st_mtime < time.time()-TTL:
                    meta.with_suffix(".bin").unlink(missing_ok=True)
                    meta.unlink(missing_ok=True)
            except OSError:
                continue

    def shutdown(self):
        for item in self.cache.values():
            item.workers.stop_all()
        self.cache.clear()
