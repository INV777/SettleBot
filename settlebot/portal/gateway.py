"""One browser origin, two strictly separate console namespaces."""
from __future__ import annotations

import csv
import io
import ipaddress
import json
import re
import time
from collections import defaultdict, deque

from fastapi import HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response
from itsdangerous import BadData, URLSafeTimedSerializer
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .accounts import Accounts, Member
from .spaces import SAFE_ID, TTL, Spaces


class BrowserGuard:
    """Bound requests before parsing files. The deployment has one web process."""
    def __init__(self, app: ASGIApp, origin: str | None):
        self.app = app
        self.origin = origin
        self.windows: dict[tuple[str, str], deque[float]] = defaultdict(deque)

    @staticmethod
    def source(ip: str) -> str:
        """One visitor per limit. An IPv6 connection usually comes with a whole /64 of addresses, so counting each
        address would let one visitor skip every limit and fill the table that everyone shares."""
        try:
            address = ipaddress.ip_address(ip.split("%")[0])
        except ValueError:
            return ip
        if isinstance(address, ipaddress.IPv6Address):
            if address.ipv4_mapped:
                return str(address.ipv4_mapped)
            return str(ipaddress.ip_network((address, 64), strict=False))
        return str(address)

    def limited(self, ip: str, bucket: str, limit: int):
        current = time.monotonic()
        if len(self.windows) >= 4096:
            self.windows = defaultdict(deque, {k: v for k, v in self.windows.items() if v and v[-1] > current-60})
            if len(self.windows) >= 4096 and (ip, bucket) not in self.windows:
                return True
        queue = self.windows[ip, bucket]
        while queue and queue[0] <= current-60:
            queue.popleft()
        if len(queue) >= limit:
            return True
        queue.append(current)
        return False

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        request = Request(scope, receive)
        path = scope["path"]
        ip = self.source(request.client.host) if request.client else "local"

        async def headers(event: Message):
            if event["type"] == "http.response.start":
                fields = event.setdefault("headers", [])
                fields.extend([(b"x-content-type-options", b"nosniff"), (b"x-frame-options", b"DENY"),
                               (b"referrer-policy", b"no-referrer"),
                               (b"permissions-policy", b"camera=(), microphone=(), geolocation=()")])
                policy = ("default-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'; "
                          "form-action 'self'; style-src 'self' 'unsafe-inline'; font-src 'self' data:; "
                          "img-src 'self' data: blob:; media-src 'self' blob:; connect-src 'self' blob: data:; "
                          "worker-src 'self' blob:; script-src 'self'")
                fields.append((b"content-security-policy", policy.encode()))
                fields.append((b"cache-control", b"public, max-age=3600" if path.startswith(("/assets/", "/static/"))
                               else b"no-store"))
            await send(event)

        async def reject(status, text):
            await JSONResponse({"detail": text}, status_code=status)(scope, receive, headers)

        if request.method not in ("GET", "HEAD"):
            expected = self.origin or str(request.base_url).rstrip("/")
            if (request.headers.get("x-settlebot") != "1" or request.headers.get("origin", expected) != expected
                    or request.headers.get("sec-fetch-site", "same-origin") != "same-origin"):
                return await reject(403, "Open this action from the SettleBot website.")
            account = path.startswith("/auth/")
            if self.limited(ip, "auth" if account else "write", 12 if account else 48):
                return await reject(429, "Please wait a minute before trying again.")
            uploading = path.endswith("/api/imports")
            if uploading and self.limited(ip, "upload", 20):
                return await reject(429, "Too many files at once. Please wait a minute before uploading another.")
            maximum = 2_000_000 if uploading else 700_000 if "/api/checks/" in path else (
                320_000 if path.endswith("/api/runs") else 16384)
            content = bytearray()
            async for chunk in request.stream():
                if len(content) + len(chunk) > maximum:
                    return await reject(413, "This request exceeds the size limit.")
                content.extend(chunk)
            original = receive
            sent = False

            async def replay() -> Message:
                nonlocal sent
                if sent:
                    return await original()
                sent = True
                return {"type": "http.request", "body": bytes(content), "more_body": False}
            receive = replay
        elif "/api/" in path and self.limited(ip, "read", 600):
            return await reject(429, "Too many requests. Try again shortly.")
        await self.app(scope, receive, headers)


def guest_id(request: Request, signer: URLSafeTimedSerializer) -> str | None:
    try:
        value = signer.loads(request.cookies.get("sb_demo", ""), max_age=TTL)
    except BadData:
        return None
    return value if isinstance(value, str) and SAFE_ID.fullmatch(value) else None


def export_rows(payload: dict) -> str:
    stream = io.StringIO()
    writer = csv.writer(stream)
    writer.writerow(["Line", "Description", "Amount (INR)", "Payee", "Verdict", "Outcome", "Action needed"])
    for row in payload["lines"]:
        fields = [row.get(k) for k in ("line", "description", "amount_inr", "payee", "status", "outcome", "waiting")]
        # Never let imported text turn into a spreadsheet formula.
        writer.writerow(["'" + s if isinstance(s, str) and s.lstrip().startswith(("=", "+", "-", "@")) else s
                         for s in fields])
    return "\ufeff" + stream.getvalue()


class Gateway:
    """Dispatch only the existing JSON API. Never expose the standalone console root."""
    def __init__(self, section: str, spaces: Spaces, accounts: Accounts, signer: URLSafeTimedSerializer):
        self.section, self.spaces, self.accounts, self.signer = section, spaces, accounts, signer

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] != "http":
            return await send({"type": "websocket.close", "code": 1008})
        request = Request(scope, receive)
        path = scope["path"].removeprefix(scope["root_path"])
        if not re.fullmatch(r"/api/(?:info|holds|checks(?:/[\w-]+(?:/samples/[\w.-]+|/excel)?)?|"
                            r"sample-files/[\w.-]+|imports(?:/[a-f0-9]{16}/preview)?|"
                            r"runs(?:/[\w-]+(?:/(?:kill|resume|decisions|settle|ledger|export|tally(?:\.xml)?|results\.xlsx|evidence/[\w.-]+))?)?)",
                            path):
            raise HTTPException(404, "Unknown workspace route.")
        write = request.method != "GET"
        action = path.split("/")[-1]
        member: Member | None = None
        if self.section == "demo":
            key = guest_id(request, self.signer)
            if not key:
                raise HTTPException(401, "This demo has expired. Reload the page to start a new session.")
        else:
            member = await run_in_threadpool(self.accounts.current, request.cookies.get("sb_session", ""))
            if not member:
                raise HTTPException(401, "Sign in to open this workspace.")
            key = member.org
            if write:
                if action in ("decisions", "settle"):
                    member.require("owner", "reviewer")
                elif action in ("kill", "resume"):
                    member.require("owner")
                else:
                    member.require("owner", "analyst", "reviewer")
        exporting = path.endswith("/export") and not write
        actual = path.removesuffix("/export") if exporting else path
        clean = [(k, v) for k, v in scope["headers"] if k.lower() != b"x-settlebot-owner"]
        clean.append((b"x-settlebot-owner", key.encode()))
        inner = {**scope, "root_path": "", "path": actual, "raw_path": actual.encode(),
                 "headers": clean, "state": {"member": member}}
        launching = write and action in ("runs", "resume", "settle")
        if launching or (write and action == "imports"):
            self.spaces.need_storage(self.section)
        async with self.spaces.use(self.section, key, write, launching) as space:
            # Buffer JSON responses for CSV and audit metadata, never the sample file downloads.
            if path.startswith(("/api/sample-files/", "/api/checks/")) or path.endswith(("/results.xlsx", "/tally.xml")):
                return await space.app(inner, receive, send)
            parts: list[Message] = []

            async def collect(message: Message):
                parts.append(message)

            await space.app(inner, receive, collect)
            code = parts[0]["status"]
            if code == 422:
                raise HTTPException(422, "Check the submitted fields and try again.")
            if code < 300 and (exporting or (write and member)):
                result = json.loads(b"".join(p.get("body", b"") for p in parts[1:]))
                name = result.get("run_id") or (path.split("/")[3] if path.startswith("/api/runs/") else "")
                if exporting and (result["worker"]["running"] or not result["lines"]):
                    raise HTTPException(409, "Wait for the run to finish before exporting.")
                if member:
                    label = {"runs": "Started check", "decisions": "Recorded decision", "kill": "Stopped worker",
                             "resume": "Resumed check", "settle": "Started simulated settlement",
                             "imports": "Uploaded file", "preview": "Reviewed import", "export": "Exported report"}
                    if action == "decisions":
                        label[action] = "Approved" if result["state"] == "APPROVED" else "Recorded decision"
                    await run_in_threadpool(self.accounts.record, member, label.get(action, "Updated workspace"), name)
                if exporting:
                    return await Response(export_rows(result), media_type="text/csv",
                        headers={"Content-Disposition": f'attachment; filename="settlebot-{name}.csv"'})(scope, receive, send)
            for part in parts:
                await send(part)
