"""Sign-in for the web console, when it is on (settlebot/people.py). Everything is refused until someone signs in, and
each request is checked against their role here, in one place, so a new address in the API is covered from the start."""
from __future__ import annotations

import json
import re

from fastapi import FastAPI, HTTPException, Request, Response
from pydantic import BaseModel, Field
from starlette.requests import HTTPConnection

from ..people import SESSION_SECONDS, People, Person, Tries

COOKIE = "settlebot_session"
OPEN = re.compile(r"/|/static/.*|/healthz|/api/session")     # the page itself, and signing in
ADMIN = re.compile(r"/api/runs/[^/]+/kill|/api/holds/clear")   # besides everything an approver may do
READS = {"GET", "HEAD", "OPTIONS"}


def role_needed(method: str, path: str) -> str:
    if method in READS:
        return "viewer"
    return "admin" if ADMIN.fullmatch(path) else "approver"


def signed_in(request: Request) -> Person | None:
    """Who is asking, or None while sign-in is off."""
    return getattr(request.state, "person", None)


class SignInGate:
    """ASGI middleware."""

    def __init__(self, app, people: People):
        self.app, self.people = app, people

    def refuse(self, request: HTTPConnection) -> tuple[int, str] | None:
        scope = request.scope
        path = scope["path"]
        if not self.people.sign_in_on():
            return None
        person = self.people.who(request.cookies.get(COOKIE))
        scope.setdefault("state", {})["person"] = person
        if OPEN.fullmatch(path):
            return None
        if person is None:
            return 401, "Sign in first."
        role = role_needed(scope["method"], path)
        if not person.may(role):
            return 403, f"{person.name} is signed in as {person.role}, and this needs {'an' if role[0] == 'a' else 'a'} {role}."
        # A cookie goes along with requests other pages make. Only the console's own page can add a header of its own:
        # a browser asks the console before letting another page do it, and the console never agrees.
        if scope["method"] not in READS and "x-settlebot-owner" not in request.headers:
            return 403, "This request didn't come from the console's page."
        return None

    async def __call__(self, scope, receive, send):
        problem = self.refuse(HTTPConnection(scope)) if scope["type"] == "http" else None
        if problem is None:
            await self.app(scope, receive, send)
            return
        status, detail = problem
        body = json.dumps({"detail": detail}).encode()
        await send({"type": "http.response.start", "status": status, "headers": [
            (b"content-type", b"application/json"), (b"content-length", str(len(body)).encode()), (b"cache-control", b"no-store")]})
        await send({"type": "http.response.body", "body": body})


class Credentials(BaseModel):
    name: str = Field(max_length=60)
    password: str = Field(max_length=200)


def add_sign_in(app: FastAPI, people: People) -> None:
    tries = Tries()
    app.add_middleware(SignInGate, people=people)

    @app.get("/api/session")
    def session(request: Request):
        """Whether sign-in is on, and who is signed in. The page asks this before anything else."""
        person = signed_in(request)
        return {"sign_in": people.sign_in_on(), "name": person and person.name, "role": person and person.role}

    @app.post("/api/session")
    def sign_in(body: Credentials, request: Request, response: Response):
        if not people.sign_in_on():
            raise HTTPException(409, "Sign-in is off for this console.")
        if tries.must_wait(body.name):
            raise HTTPException(429, "Too many wrong passwords for this name. Wait five minutes, then try again.")
        token = people.sign_in(body.name, body.password)
        if token is None:
            tries.wrong(body.name)
            raise HTTPException(401, "That name and password don't match.")
        if old := request.cookies.get(COOKIE):
            people.sign_out(old)
        https = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
        response.set_cookie(COOKIE, token, max_age=SESSION_SECONDS, httponly=True, samesite="strict", secure=https)
        return {"signed_in": True}

    @app.delete("/api/session")
    def sign_out(request: Request, response: Response):
        if token := request.cookies.get(COOKIE):
            people.sign_out(token)
        response.delete_cookie(COOKIE, httponly=True, samesite="strict")
        return {"signed_in": False}
