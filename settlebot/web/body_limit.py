"""Stops a request body that is too large while it arrives, before it fills the server's memory."""
from __future__ import annotations

import json
from collections.abc import Callable

from fastapi import HTTPException


class BodyLimit:
    """ASGI middleware. `limit(path)` is the most bytes a request to that path may send."""

    def __init__(self, app, limit: Callable[[str], int]):
        self.app, self.limit = app, limit

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        limit, seen = self.limit(scope["path"]), 0
        too_large = f"Files up to {limit / 1_000_000:g} MB can be read here."
        declared = next((v for k, v in scope["headers"] if k == b"content-length"), b"0")
        if declared.isdigit() and int(declared) > limit:
            body = json.dumps({"detail": too_large}).encode()
            await send({"type": "http.response.start", "status": 413, "headers": [
                (b"content-type", b"application/json"), (b"content-length", str(len(body)).encode()), (b"connection", b"close")]})
            await send({"type": "http.response.body", "body": body})
            return

        async def counted():   # a body sent in chunks has no declared size
            nonlocal seen
            message = await receive()
            seen += len(message.get("body") or b"")
            if seen > limit:
                raise HTTPException(413, too_large)
            return message

        await self.app(scope, counted, send)
