"""Crustdata adapters: company identify (brand + domain) and live web search (legal name).

Docs: POST /company/identify, POST /web/search/live, Bearer key + x-api-version header.
Every call is cached per run, retried on 429/5xx/timeouts, and written to the cost ledger.
"""
from __future__ import annotations

import json
import re
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import requests

from ..config import env
from ..entities import canonical, defined_term_names, token_names
from ..llm import masked_merchant_words
from ..pii_guard import TAG, mask
from .base import Fetched, PermanentError, Source, SourceHit, TransientError, source_label

DEFAULT_CREDITS = {"/company/identify": 0.2, "/web/search/live": 1.0}
_MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct",
                                       "nov", "dec"], start=1)}


class CrustdataClient:
    def __init__(self, cfg: dict[str, Any]):
        c = cfg.get("crustdata", {})
        self.base = c.get("base_url", "https://api.crustdata.com").rstrip("/")
        self.version = c.get("api_version", "2025-11-01")
        self.timeout = float(cfg.get("sources", {}).get("timeout_seconds", 20))
        self.key = env("CRUSTDATA_API_KEY")

    def post(self, path: str, body: dict[str, Any]) -> tuple[Any, float]:
        if not self.key:
            raise PermanentError("CRUSTDATA_API_KEY is not set")
        try:
            r = requests.post(self.base + path, json=body, timeout=self.timeout, headers={
                "authorization": f"Bearer {self.key}", "content-type": "application/json",
                "x-api-version": self.version})
        except (requests.Timeout, requests.ConnectionError) as e:
            raise TransientError(f"{path}: {type(e).__name__}") from e
        if r.status_code == 429 or r.status_code >= 500:
            raise TransientError(f"{path}: HTTP {r.status_code}")
        if r.status_code >= 400:
            raise PermanentError(f"{path}: HTTP {r.status_code} {r.text[:200]}")
        credits = r.headers.get("x-credits-used") or r.headers.get("X-Credits-Used")
        return r.json(), float(credits) if credits else DEFAULT_CREDITS.get(path, 0.0)


def _snippet_date(snippet: str) -> str | None:
    """Search snippets often start with the page date: 'Jan 8, 2025 —' or '26 Feb 2024 —'."""
    m = re.match(r"\s*([A-Z][a-z]{2})\w*\s+(\d{1,2}),\s+(\d{4})\s+—", snippet) or None
    if m:
        mon, day, year = m.group(1).lower(), int(m.group(2)), int(m.group(3))
    else:
        m = re.match(r"\s*(\d{1,2})\s+([A-Z][a-z]{2})\w*\s+(\d{4})\s+—", snippet)
        if not m:
            return None
        day, mon, year = int(m.group(1)), m.group(2).lower(), int(m.group(3))
    if mon not in _MONTHS:
        return None
    return f"{year:04d}-{_MONTHS[mon]:02d}-{day:02d}"


_LEGAL_WORDS = ("legal name", "listed entity", "registered", "incorporated", "cin", "lei", "gstin",
                "company limited", "private limited", "sarl", "marketplace operator", "is the")


def _legal_signal(text: str) -> int:
    """How strongly a sentence reads as a statement of the legal entity's name."""
    t = text.casefold()
    return sum(w in t for w in _LEGAL_WORDS)


def _clean_snippet(s: str) -> str:
    return re.sub(r"\s*(?:\.\.\.)?Read more\s*$", "", s or "").strip()


DEFAULT_CASSETTE = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "crustdata_recorded.json"


def _match_text(path: str, body: dict[str, Any]) -> str:
    if path == "/company/identify":
        return " ".join(str(n) for n in body.get("names", [])).upper()
    return str(body.get("query", "")).upper()


def _web_query(merchant: str) -> str:
    """The first web search for a merchant (CrustdataWeb.lookup), also used to tell whether a replay has it."""
    return f'"{merchant}" company legal name'


# Words for how money moved, not who got it. Alone, they would search for a company called "UPI" or "NEFT".
_CHANNEL_WORDS = {"UPI", "NEFT", "RTGS", "IMPS", "ACH", "NACH", "ECS", "P2P", "P2M", "P2A", "CR", "DR", "TO", "BY", "FROM",
                  "PAY", "PAYMENT", "TRANSFER", "TRF", "TXN", "REF", "NO"}
# Nine or more digits, also in groups: a card or account number that mask() doesn't take, such as 4111-1111-1111-1111.
# Only searches use it, because in the text of an answer it could be a date next to a number.
_LONG_NUMBER = re.compile(r"\d(?:[ -]?\d){8,}")


def _upi_fields(descriptor: str) -> str:
    """Some banks write UPI-SWIGGY-SWIGGY8@YBL-IFSC-reference. A UPI ID may contain hyphens too, so without spaces
    between the fields the payee's name would be taken for part of the ID."""
    return descriptor.replace("-", " ") if re.match(r"\s*UPI-.*@", descriptor, re.I) else descriptor


def search_name(descriptor: str, cfg: dict[str, Any]) -> str:
    """The merchant words that may leave the machine in a search: those of the masked descriptor, without the [TAG]s.
    The same as the normalised merchant when there is nothing to mask, and "" when leaving the identifiers out leaves
    no name. Only the request is cut down: answers are still matched against the full merchant words."""
    masked = masked_merchant_words(_upi_fields(descriptor), cfg)
    kept = _LONG_NUMBER.sub(" ", TAG.sub(" ", masked))
    if kept == masked:
        return masked
    words = [w for w in (w.strip(".-&") for w in kept.split()) if w]
    return "" if all(w in _CHANNEL_WORDS for w in words) else " ".join(words)


def unsearched_handle(descriptor: str, brand: str) -> bool:
    """Whether the descriptor has an email or UPI ID, left out of the search, that doesn't carry the brand's name.
    'SWIGGY ravi@ybl' is searched as SWIGGY, and the confident answer to that says nothing about ravi."""
    if not re.search(r"\[(?:EMAIL|UPI)\]", mask(descriptor)):
        return False
    plain = lambda s: re.sub(r"[\W_]", "", s).casefold()  # noqa: E731
    return any(plain(brand) not in plain(h) for h in re.findall(r"([\w.+-]+)@", _upi_fields(descriptor)))


class ReplayClient:
    """Serves real Crustdata responses recorded earlier, instead of calling the API.

    Cassette format: {"_recorded_at": "...", "<path>": {"<KEY>": <response>, ...}}. A request matches
    the longest KEY found as whole words in its company name or search query (upper case): SWIGGY matches
    "SWIGGY" and "SWIGGY FOODS", never "SWIGGYX", whose answer nobody recorded. Unmatched requests get
    an empty answer, so the line fails closed; the sources then say the request was not in the recordings
    rather than passing the empty answer off as Crustdata's (answer() tells them apart).
    Replays cost nothing and are never presented as a new live check."""

    base = "https://api.crustdata.com"

    def __init__(self, cassette: str | Path, slow: float = 0.0):
        self.path = Path(cassette)
        self.data = json.loads(self.path.read_text(encoding="utf-8"))
        self.recorded_at = self.data.get("_recorded_at")
        self.slow = slow

    def answer(self, path: str, body: dict[str, Any]) -> Any | None:
        """The recorded response for this request, or None when nothing was recorded for it."""
        text = _match_text(path, body)
        recorded = self.data.get(path, {})
        keys = sorted((k for k in recorded if not k.startswith("_")
                       and re.search(rf"(?<![A-Z0-9]){re.escape(k)}(?![A-Z0-9])", text)), key=len, reverse=True)
        return recorded[keys[0]] if keys else None

    def covers(self, merchant: str) -> bool:
        """Whether the recordings answer a merchant's first lookups (company identify, then web search), so a
        replay can check it at all. The console's upload preview uses this to warn before a run."""
        return (self.answer("/company/identify", {"names": [merchant]}) is not None
                or self.answer("/web/search/live", {"query": _web_query(merchant)}) is not None)

    def post(self, path: str, body: dict[str, Any]) -> tuple[Any, float]:
        if self.slow:
            time.sleep(self.slow)
        data = self.answer(path, body)
        if data is None:
            data = {"results": []} if "search" in path else []
        return data, DEFAULT_CREDITS.get(path, 0.0)


class _CrustdataSource(Source):
    provider = "crustdata"

    def __init__(self, ctx):
        super().__init__(ctx)
        replay = ctx.options.get("replay")
        if replay:
            self.client = ReplayClient(DEFAULT_CASSETTE if replay is True else replay,
                                       slow=float(ctx.options.get("slow", 0)))
            self.provider = "crustdata-replay"
        else:
            self.client = CrustdataClient(ctx.cfg)

    def _not_recorded(self, path: str, body: dict[str, Any], query: dict[str, Any]) -> bool:
        """Replay only: nothing was recorded for this request, so the empty answer it got is not Crustdata's. Notes it
        on the query (the runner's explanation says so), and the caller's note says "not looked up", never that
        Crustdata found nothing. Worked out from the request alone, so a resume that reuses the stored answer agrees."""
        if not isinstance(self.client, ReplayClient) or self.client.answer(path, body) is not None:
            return False
        query.setdefault("_not_recorded", []).append(self.name)
        return True

    def _nothing_to_search(self) -> list[str]:
        return [f"{source_label(self.name)}: nothing was searched, because the descriptor names nobody apart from "
                "numbers or IDs that are never sent out"]

    def _call(self, path: str, body: dict[str, Any]):
        replay = isinstance(self.client, ReplayClient)

        def call() -> Fetched:
            data, credits = self.client.post(path, body)
            return Fetched(body=json.dumps(data, ensure_ascii=False, sort_keys=True), url=self.client.base + path,
                           record_date=None, units=credits, unit_type="credits",
                           cost_inr=0.0 if replay else self.ctx.ledger.crustdata_inr(credits),
                           retrieved_at=self.client.recorded_at if isinstance(self.client, ReplayClient) else None)
        return call


class CrustdataIdentify(_CrustdataSource):
    """Brand name and primary domain. Gives context, never a legal name on its own."""
    name = "crustdata_identify"

    def lookup(self, query, *, item_key, step, attempt):
        merchant = query["merchant"]
        name = search_name(query["descriptor"], self.ctx.cfg)
        if not name:
            return [], self._nothing_to_search()
        body = {"names": [name]}
        ev = self.fetch(f"names={name.upper()}", self._call("/company/identify", body),
                        item_key=item_key, step=step, attempt=attempt, op="company_identify")
        data = json.loads(ev["body"])
        best = None
        for block in data if isinstance(data, list) else []:
            for i, m in enumerate(block.get("matches", [])):
                score = float(m.get("confidence_score") or 0)
                info = (m.get("company_data") or {}).get("basic_info") or {}
                if score >= 0.9 and info.get("name") and (best is None or score > best[0]):
                    best = (score, i, info)
        if best is None:
            if self._not_recorded("/company/identify", body, query):
                return [], [f"{source_label(self.name)}: '{merchant}' is not in the recorded responses, "
                            "so it was not looked up"]
            return [], [f"{source_label(self.name)}: no confident company match for '{merchant}'"]
        score, i, info = best
        if unsearched_handle(query["descriptor"], info["name"]):
            return [], [f"{source_label(self.name)}: '{name}' matches {info['name']}, but the descriptor also has an "
                        "email or UPI ID that doesn't carry that name, so the match is not used"]
        query["identify"] = {"name": info.get("name"), "domain": info.get("primary_domain"), "confidence": score,
                             "evidence_id": ev["evidence_id"], "field": f"[0].matches[{i}].company_data.basic_info.name"}
        return [], []  # context only: the legal name must come from a source that states it


class CrustdataWeb(_CrustdataSource):
    """Live web search; keeps only legal names the result text ties to the descriptor."""
    name = "crustdata_web"

    def _search(self, q: str, *, item_key, step, attempt) -> dict:
        return self.fetch(f"q={q}", self._call("/web/search/live", {"query": q}),
                          item_key=item_key, step=step, attempt=attempt, op="web_search_live")

    def lookup(self, query, *, item_key, step, attempt):
        merchant = query["merchant"]
        searched = search_name(query["descriptor"], self.ctx.cfg)
        if not searched:
            return [], self._nothing_to_search()
        # Each search with what it looked for, in words: a note quoted the query itself, quotes and all
        # ("Crustdata web search for '"SHARMA TRD" company legal name': no result names a legal entity for …").
        queries = [(_web_query(searched), f"the legal name of '{searched}'")]
        ident = query.get("identify")
        if ident and ident.get("name") and canonical(ident["name"]) != canonical(searched):
            queries.append((f'"{ident["name"]}" legal entity name',
                            f"the legal name of '{ident['name']}', the company matched to the descriptor"))
        problems: list[str] = []
        for q, what in queries:
            ev = self._search(q, item_key=item_key, step=step, attempt=attempt)
            query.setdefault("_evidence", []).append(ev["evidence_id"])
            hits = self._extract(ev, merchant, ident)
            if hits:
                return hits, problems
            if self._not_recorded("/web/search/live", {"query": q}, query):
                problems.append(f"{source_label(self.name)} for {what}: not in the recorded responses, so it was "
                                "not searched")
            else:
                problems.append(f"{source_label(self.name)} for {what}: no result names one")
        return [], problems

    def _extract(self, ev: dict, merchant: str, ident: dict | None) -> list[SourceHit]:
        data = json.loads(ev["body"])
        retrieved = ev["retrieved_at"]
        if isinstance(data, dict) and data.get("timestamp"):
            retrieved = datetime.fromtimestamp(int(data["timestamp"]) / 1000, tz=UTC).strftime(
                "%Y-%m-%dT%H:%M:%SZ")
        # Names that match the merchant directly; the brand from identify is a second key.
        keys = [merchant] + ([ident["name"]] if ident and ident.get("name") else [])
        tier1, tier2 = [], []  # defined-term matches beat token matches
        for idx, r in enumerate((data or {}).get("results", []) if isinstance(data, dict) else []):
            for fld in ("snippet", "title"):  # a sentence beats a page title
                text = _clean_snippet(r.get(fld) or "")
                if not text:
                    continue
                for key in keys:
                    for name in defined_term_names(text, key):
                        tier1.append((idx, fld, name, text, r))
                    for name in token_names(text, key):
                        tier2.append((idx, fld, name, text, r))
        chosen = sorted(tier1 or tier2, key=lambda x: (x[1] == "title", -_legal_signal(x[3]), x[0]))
        hits, seen = [], set()
        for idx, fld, name, text, r in chosen:
            k = (canonical(name), idx)
            if k in seen:
                continue
            seen.add(k)
            hits.append(SourceHit(
                source=self.name, url=r.get("url") or ev["url"], legal_name=name, passage=text,
                field=f"results[{idx}].{fld}", record_date=_snippet_date(r.get("snippet") or ""),
                retrieved_at=retrieved, evidence_id=ev["evidence_id"],
                domain=(ident or {}).get("domain"),
                extra={"title": r.get("title"), "tier": "defined_term" if tier1 else "name_match",
                       "identify": ident},
            ))
        return hits
