"""The console's API for checks. Files are read in memory, checked and dropped: nothing about them is stored."""
from __future__ import annotations

import base64
import binascii
import json
from datetime import date
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, Response

from . import SAMPLES, Check, all_checks, run_check
from .files import Problem, Upload
from .view import Result
from .workbook import workbook

XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
NO_STORE = {"cache-control": "no-store"}


def router(max_bytes: int) -> APIRouter:
    """`max_bytes` is the most all the files of one check may add up to."""
    checks = all_checks()
    api = APIRouter(prefix="/api/checks", tags=["checks"])

    def find(check_id: str) -> Check:
        if check_id not in checks:
            raise HTTPException(404, f"There is no check called '{check_id[:40]}'.")
        return checks[check_id]

    async def body(request: Request) -> dict[str, Any]:
        """The request as JSON. Reading stops as soon as it is longer than the files may be (base64 adds a third)."""
        limit, got = max_bytes * 4 // 3 + 10_000, bytearray()
        async for part in request.stream():
            got += part
            if len(got) > limit:
                raise HTTPException(413, f"Files up to {max_bytes / 1_000_000:g} MB in all can be read here.")
        try:
            data = json.loads(got)
        except ValueError as e:
            raise HTTPException(400, "Send JSON: {\"sample\": true}, or {\"files\": {...}}.") from e
        if not isinstance(data, dict):
            raise HTTPException(400, "Send JSON: {\"sample\": true}, or {\"files\": {...}}.")
        return data

    def result(check: Check, data: dict[str, Any]) -> Result:
        uploads: dict[str, Upload] | None = None
        try:
            if data.get("sample") is not True:
                uploads = {}
                files = data.get("files")
                for key, f in (files.items() if isinstance(files, dict) else ()):
                    if not isinstance(f, dict) or not isinstance(f.get("data"), str):
                        raise HTTPException(400, f"The file '{str(key)[:40]}' has no data.")
                    if f["data"]:
                        uploads[key] = Upload(str(f.get("name") or "file")[:80], base64.b64decode(f["data"], validate=True))
            as_of = date.fromisoformat(str(data["as_of"])) if data.get("as_of") else None
            return run_check(check, uploads, as_of)
        except Problem as e:
            raise HTTPException(400, str(e)) from e
        except binascii.Error as e:
            raise HTTPException(400, "A file didn't arrive whole. Choose it again.") from e
        except ValueError as e:
            raise HTTPException(400, "The date must look like 2026-10-31.") from e

    @api.get("")
    def list_checks() -> list[dict[str, Any]]:
        return [{"id": c.id, "title": c.title, "about": c.about, "icon": c.icon, "sample_as_of": c.sample_as_of,
                 "max_mb": max_bytes / 1_000_000,
                 "files": [{"key": f.key, "label": f.label, "about": f.about, "required": f.required, "sample": f.sample}
                           for f in c.files]} for c in checks.values()]

    @api.get("/{check_id}/samples/{key}")
    def sample_file(check_id: str, key: str) -> FileResponse:
        f = next((f for f in find(check_id).files if f.key == key), None)
        if f is None:
            raise HTTPException(404, "No sample file with that name.")
        return FileResponse(SAMPLES / check_id / f.sample, filename=f.sample)

    @api.post("/{check_id}")
    async def run(check_id: str, request: Request) -> Response:
        check, data = find(check_id), await body(request)
        res = await run_in_threadpool(result, check, data)
        return Response(json.dumps(res.to_dict(), ensure_ascii=False, default=str), media_type="application/json",
                        headers=NO_STORE)

    @api.post("/{check_id}/excel")
    async def excel(check_id: str, request: Request) -> Response:
        check, data = find(check_id), await body(request)
        res = await run_in_threadpool(result, check, data)
        return Response(await run_in_threadpool(workbook, res), media_type=XLSX, headers={
            **NO_STORE, "content-disposition": f'attachment; filename="settlebot-{check_id}.xlsx"'})

    return api
