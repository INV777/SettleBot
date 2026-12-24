"""What the console refuses before any request reaches it, and the headers every answer carries.

A console on your own computer is reachable by every web page your browser has open: a page can send requests to
http://127.0.0.1:8000, and one whose own domain name is made to point at 127.0.0.1 (DNS rebinding) can read the answers
too. Without these checks such a page could start a payment run, or read the runs and approve a payment.

- The Host header must name this computer by number (127.0.0.1, 192.168.1.5), by a name without a dot (localhost,
  accounts-pc), or by a name listed in console.allowed_hosts in config.yaml. A page that rebinds its own domain sends
  that domain, which always has a dot. The public demo has nothing private and skips this check.
- A request that changes something must come from the console's own page, or from a program that is no browser. Browsers
  say where a request comes from in Sec-Fetch-Site, and older ones in Origin. This is the check Go's
  net/http.CrossOriginProtection makes; no token is needed.
"""
from __future__ import annotations

import ipaddress
import json
from typing import Any
from urllib.parse import urlsplit

from starlette.datastructures import Headers, MutableHeaders

from ..config import ConfigError

READS = {"GET", "HEAD", "OPTIONS"}
# The page needs its own scripts, styles, fonts and answers, and nothing from anywhere else. No page may frame it.
PAGE_POLICY = ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; font-src 'self'; "
               "connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'")
SWAGGER = "https://cdn.jsdelivr.net/npm/swagger-ui-dist@5.36.0/"   # /api/docs only: one version, checked by its hash
SWAGGER_SCRIPT = "sha384-fUpRgC19yPykTqzdrUbdAg8NTiu16NEKf9U12J+IJWCg8/1mEI8f2+PEIz60Wyd+"
SWAGGER_STYLE = "sha384-z/AtSaOHGn5MJ5auAHXUypohywlIWLBZo1jeGmhdpVIbCnFhxAH92cwdV41oyINc"
DOCS_POLICY = PAGE_POLICY.replace("'self'; style-src 'self'", f"'self' {SWAGGER}; style-src 'self' 'unsafe-inline' {SWAGGER}")
HEADERS = {"x-content-type-options": "nosniff", "x-frame-options": "DENY", "referrer-policy": "no-referrer",
           "cross-origin-opener-policy": "same-origin", "cross-origin-resource-policy": "same-origin"}
DOCS_PAGE = f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>SettleBot console API</title>
<link rel="icon" href="/static/mark.svg" type="image/svg+xml">
<link rel="stylesheet" href="{SWAGGER}swagger-ui.css" integrity="{SWAGGER_STYLE}" crossorigin="anonymous"></head>
<body><div id="swagger-ui"></div>
<script src="{SWAGGER}swagger-ui-bundle.js" integrity="{SWAGGER_SCRIPT}" crossorigin="anonymous"></script>
<script src="/static/api-docs.js"></script></body></html>
"""


def allowed_hosts(cfg: dict[str, Any]) -> set[str]:
    """console.allowed_hosts from the config: the names, besides this computer's own, the console may be opened under."""
    hosts = (cfg.get("console") or {}).get("allowed_hosts") or []
    if not isinstance(hosts, list) or not all(isinstance(h, str) and h.strip() and not set(h) & set("/:* ") for h in hosts):
        raise ConfigError("console.allowed_hosts must be a list of names such as [settlebot.example.com], without "
                          "http://, a port or a *.")
    return {h.lower().rstrip(".") for h in hosts}


def host_name(host: str) -> str:
    """The name in a Host header, without its port: '[::1]:8000' is '::1'. Empty when it can't be read."""
    try:
        return (urlsplit("//" + host).hostname or "").rstrip(".")
    except ValueError:
        return ""


def host_ok(host: str, allowed: set[str]) -> bool:
    name = host_name(host)
    if not name:
        return False
    if "." not in name and ":" not in name:
        return True
    try:
        ipaddress.ip_address(name)
    except ValueError:
        return name in allowed
    return True


def same_origin(headers: Headers) -> bool:
    """Whether a request comes from the console's own page, or from something that is not a browser."""
    site = headers.get("sec-fetch-site")
    if site is not None:
        return site in ("same-origin", "none")   # none: the person, not a page (a bookmark, the address bar)
    origin = headers.get("origin")
    return origin is None or urlsplit(origin).netloc.lower() == headers.get("host", "").lower()


class Guard:
    """ASGI middleware, outermost: it answers a request it refuses itself."""

    def __init__(self, app, hosts: set[str], any_host: bool):
        self.app, self.hosts, self.any_host = app, hosts, any_host

    def problem(self, method: str, headers: Headers) -> tuple[int, str] | None:
        host = headers.get("host", "")
        if not self.any_host and not host_ok(host, self.hosts):
            return 421, (f"This console doesn't answer to the name '{host_name(host)[:80]}'. If you set that name up for it, "
                         "add it to console.allowed_hosts in config.yaml and restart.")
        if method not in READS and not same_origin(headers):
            return 403, "This request came from another web page, so it was refused. Use the console's own page."
        return None

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope["path"]

        async def send_guarded(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in HEADERS.items():
                    headers.setdefault(name, value)
                headers.setdefault("content-security-policy", DOCS_POLICY if path == "/api/docs" else PAGE_POLICY)
                if path.startswith("/api/"):   # invoices, bank details and evidence: never kept by a browser or proxy
                    headers.setdefault("cache-control", "no-store")
            await send(message)

        problem = self.problem(scope["method"], Headers(scope=scope))
        if problem is None:
            await self.app(scope, receive, send_guarded)
            return
        status, detail = problem
        body = json.dumps({"detail": detail}).encode()
        await send_guarded({"type": "http.response.start", "status": status, "headers": [
            (b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
        await send_guarded({"type": "http.response.body", "body": body})
