"""Test doubles for the Sol resolver: the record call, the cited pages, and
registries that match exactly what a test says they match."""

from __future__ import annotations

import asyncio
from typing import Any
from collections.abc import Callable
from urllib.parse import urlparse

from enrichment.pipeline.sol_resolver import SolOrgStore, SolResolver
from clients.search.base import SearchClient, SearchResult
from clients.search.page_fetcher import PageContent
from tests.mocks.lei_mock import MockLEIClient
from tests.mocks.ror_mock import MockRORClient
from vat.llm_cache import SearchAnswer


def sol_answer(
    *,
    name1_kind: str = "organisation",
    official_name: str | None = None,
    website: str | None = None,
    source_url: str | None = None,
    relation: str = "same",
    current_name: str | None = None,
    current_name_url: str | None = None,
    confidence: str = "high",
    institution: str | None = None,
    department: str | None = None,
    lines: list[tuple[str, str, str]] | None = None,
    visited: list[str] | None = None,
) -> dict[str, Any]:
    """One record-call answer in the wire shape. *lines* is
    ``[(slot label, kind, confidence), ...]``."""
    out: dict[str, Any] = {
        "name1_kind": name1_kind,
        "organisation": {
            "official_name": official_name,
            "website": website,
            "source_url": source_url,
            "relation": relation if official_name else "unknown",
            "current_name": current_name,
            "current_name_url": current_name_url,
            "confidence": confidence,
        },
        "person_affiliation": {
            "institution": institution,
            "department": department,
            "confidence": confidence if institution else "low",
        },
        "lines": [
            {"slot": slot, "kind": kind, "confidence": conf} for slot, kind, conf in (lines or [])
        ],
        "reasoning": "test double",
    }
    if visited is not None:
        out["_visited"] = visited
    return out


class FakeSolLLM:
    """Stands in for the cached web-search client. ``respond(user, search)``
    returns the answer dict, or an exception to raise."""

    def __init__(self, respond: Callable[[str, bool], Any]) -> None:
        self._respond = respond
        self.calls: list[dict[str, Any]] = []

    @property
    def search_calls(self) -> list[dict[str, Any]]:
        return [c for c in self.calls if c["search"]]

    @property
    def plain_calls(self) -> list[dict[str, Any]]:
        return [c for c in self.calls if not c["search"]]

    async def search(
        self,
        system: str,
        user: str,
        *,
        reasoning_effort: str,
        limits: Any = None,
    ) -> SearchAnswer:
        searching = bool(limits is not None and limits.max_searches)
        # Yield, as a real network call does, so records enriched at the same
        # time really do interleave here.
        await asyncio.sleep(0)
        self.calls.append(
            {
                "system": system,
                "user": user,
                "search": searching,
                "limits": limits,
                "effort": reasoning_effort,
            }
        )
        out = self._respond(user, searching)
        if isinstance(out, BaseException):
            raise out
        out = dict(out)
        visited = list(out.pop("_visited", []) or [])
        return SearchAnswer(
            out,
            visited,
            {"input_tokens": 100, "output_tokens": 50, "search_calls": 2 if searching else 0},
        )


def make_sol(respond: Callable[[str, bool], Any], **kwargs: Any) -> SolResolver:
    """A resolver over :class:`FakeSolLLM`, with an in-memory organisation
    store (so one test's answers never reach another)."""
    kwargs.setdefault("store", SolOrgStore())
    return SolResolver(FakeSolLLM(respond), **kwargs)


def page(url: str, text: str, *, title: str = "") -> PageContent:
    return PageContent(
        url=url,
        url_path=urlparse(url).path or "/",
        page_title=title or text[:80],
        h1=title or "",
        breadcrumb="",
        body_text=text,
    )


def cited_pages(pages: dict[str, str]) -> Callable[[str], Any]:
    """``async (url) -> PageContent | None`` over ``{url: page text}``."""

    async def fetch(url: str) -> PageContent | None:
        text = pages.get(url) or pages.get(url.rstrip("/"))
        return page(url, text) if text else None

    return fetch


class TableROR(MockRORClient):
    """ROR that matches only the names a test lists (lowercased)."""

    def __init__(self, settings: Any, table: dict[str, dict[str, Any]] | None = None) -> None:
        super().__init__(settings)
        self.table = {k.lower(): v for k, v in (table or {}).items()}
        self.queries: list[str] = []

    async def call(
        self,
        name: str,
        country_code: str | None = None,
        country: str | None = None,
        city: str | None = None,
        state: str | None = None,
        *,
        record_domain: str | None = None,
    ) -> dict[str, Any]:
        self.queries.append(name)
        hit = self.table.get((name or "").strip().lower())
        if hit is None:
            return {"matched": False, "score": 0.0}
        return {
            "matched": True,
            "score": 1.0,
            "org_types": ["education"],
            "is_research_institution": True,
            "children": [],
            "parents": [],
            "country": "United States",
            "name_match_tier": "exact",
            "query_used": name,
            "country_filter": country_code,
            **hit,
        }


class TableLEI(MockLEIClient):
    """GLEIF that matches only the names a test lists (lowercased)."""

    def __init__(self, settings: Any, table: dict[str, dict[str, Any]] | None = None) -> None:
        super().__init__(settings)
        self.table = {k.lower(): v for k, v in (table or {}).items()}
        self.queries: list[str] = []

    async def call(
        self,
        name: str,
        country_code: str | None = None,
        *,
        city: str | None = None,
        state: str | None = None,
        record_domain: str | None = None,
    ) -> dict[str, Any]:
        self.queries.append(name)
        hit = self.table.get((name or "").strip().lower())
        if hit is None:
            return {"matched": False, "strategy": "fuzzy", "score": 0.0}
        return {
            "matched": True,
            "strategy": "exact",
            "confidence": "high",
            "score": 100.0,
            "country": "US",
            "status": "ACTIVE",
            "name_match_tier": "exact",
            **hit,
        }


class RecordingSearch(SearchClient):
    """A search client that records every query and answers from a table of
    ``substring of the query -> results``. No match: no results."""

    def __init__(self, table: dict[str, list[dict[str, str]]] | None = None) -> None:
        self.table = table or {}
        self.queries: list[str] = []

    async def search(
        self, query: str, num_results: int = 5, *, country: str | None = None
    ) -> list[SearchResult]:
        self.queries.append(query)
        for fragment, results in self.table.items():
            if fragment.lower() in query.lower():
                return [
                    SearchResult(
                        title=r.get("title", ""), url=r["url"], snippet=r.get("snippet", "")
                    )
                    for r in results
                ]
        return []
