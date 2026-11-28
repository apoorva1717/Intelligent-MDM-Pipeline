"""A failure must not destroy data or be remembered as an answer.

Four paths, one rule each:

* a record whose enrichment raised is returned as it arrived — the Legacy
  merge overwrites every column, so a blank here is a blank in the table;
* a SerpAPI error body is a failed search, not a search with no results;
* a page fetch the server never answered (or answered 408 / 429 / 5xx) is not
  recorded in the durable cache;
* a cache entry that could not be written is logged.
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path
from typing import Any

import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from api.models import EnrichmentOptions, EnrichmentRecord
from config import Settings
from enrichment.orchestrator import Orchestrator
from enrichment.page_corroborator import fetch_pages
from search.base import SearchUnavailable
from search.page_fetcher import PageContent, PageFetcher, PageFetchResult
from tests.mocks.lei_mock import MockLEIClient
from tests.mocks.page_mock import MockPageFetcher
from utils.cache import DiskCache, PageCache


# ---------------------------------------------------------------------------
# A failed record is returned as it arrived
# ---------------------------------------------------------------------------

class _NoSearch:
    async def search(self, q, num_results=5, *, country=None):
        return []


class _EmptyLLM:
    async def extract_json(self, s, u, **k):
        return {}

    async def aclose(self):
        pass


class _NoROR:
    async def call(self, name, country_code=None, country=None,
                   city=None, state=None, **_ctx) -> dict[str, Any]:
        return {"matched": False, "score": 0.0}


class _BoomROR:
    async def call(self, *a, **k):
        raise RuntimeError("ROR exploded")


def _orch(ror=None):
    st = Settings()
    return Orchestrator(st, mock_clients={
        "ror": ror if ror is not None else _NoROR(),
        "lei": MockLEIClient(st),
        "search": _NoSearch(),
        "page_fetcher": MockPageFetcher(),
        "llm": _EmptyLLM(),
    })


_INPUT = {
    "Customer": "F1", "Country/Region Key": "US",
    "Name 1": "ACME CORP GMBH", "Name 2": "RESEARCH LAB",
    "Street 1": "450 INDUSTRIAL WAY MS-4", "House Number": "450",
    "PO Box": "1234", "City": "GAINESVILLE", "Postal Code": "32601",
    "Search Term 1": "ACME",
    # Output-only columns a row enriched on an earlier run already carries.
    "Domain": "acme.com", "Suite": "100", "ROR ID": "https://ror.org/00hx57361",
}


def _assert_returned_as_sent(r) -> None:
    assert r.error
    assert r.enriched is False
    assert r.enrichment_status == "failed"
    assert r.name1_enriched == "ACME CORP GMBH"
    assert r.name2_enriched == "RESEARCH LAB"
    assert r.street_cleaned == "450 INDUSTRIAL WAY MS-4"
    assert r.house_number == "450"
    assert r.po_box_extracted == "1234"
    assert r.city == "GAINESVILLE"
    assert r.postal_code == "32601"
    assert r.search_term_1 == "ACME"
    assert r.domain == "acme.com"
    assert r.suite == "100"
    assert r.ror_id == "https://ror.org/00hx57361"
    # Nothing a half-finished run produced is left on the row.
    assert r.mail_stop is None
    assert r.provenance == []


class TestFailedRecordIsReturnedAsSent:
    @pytest.mark.asyncio
    async def test_a_task_that_raised_outright(self):
        orch = _orch()

        async def _explode(record, options, cache):
            raise RuntimeError("task died")

        orch._enrich_single = _explode  # type: ignore[assignment]
        rec = EnrichmentRecord.model_validate(_INPUT)
        resp = await orch.enrich_batch([rec], EnrichmentOptions(max_concurrency=1))
        _assert_returned_as_sent(resp.results[0])
        assert resp.results[0].error == "task died"
        assert resp.summary.failed == 1

    @pytest.mark.asyncio
    async def test_a_tier_that_raised_inside_the_pipeline(self):
        """This path used to return the half-processed record: the address
        stage's split kept, Name 1 empty."""
        rec = EnrichmentRecord.model_validate(_INPUT)
        resp = await _orch(ror=_BoomROR()).enrich_batch(
            [rec], EnrichmentOptions(max_concurrency=1),
        )
        _assert_returned_as_sent(resp.results[0])
        assert resp.summary.failed == 1

    @pytest.mark.asyncio
    async def test_a_failed_record_takes_no_part_in_batch_consensus(self):
        """Two rows naming one organisation: the one that failed is neither
        rewritten from its neighbour nor a donor to it."""
        orch = _orch()
        real = orch._enrich_single

        async def _second_fails(record, options, cache):
            if record.record_id == "F2":
                raise RuntimeError("task died")
            return await real(record, options, cache)

        orch._enrich_single = _second_fails  # type: ignore[assignment]
        a = EnrichmentRecord.model_validate({**_INPUT, "Customer": "F1"})
        b = EnrichmentRecord.model_validate({**_INPUT, "Customer": "F2"})
        resp = await orch.enrich_batch([a, b], EnrichmentOptions(max_concurrency=1))
        failed = next(r for r in resp.results if r.record_id == "F2")
        _assert_returned_as_sent(failed)


# ---------------------------------------------------------------------------
# SerpAPI: an error body is not an empty result
# ---------------------------------------------------------------------------

def _serp_client(monkeypatch, body: dict):
    import search.serpapi_client as mod

    seen: dict[str, Any] = {}

    class _FakeGoogleSearch:
        def __init__(self, params):
            seen["search"] = self

        def get_dict(self):
            return body

    monkeypatch.setattr(mod, "GoogleSearch", _FakeGoogleSearch)
    return mod.SerpAPIClient("secret-key"), seen


class TestSerpApiErrorBody:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("message", [
        "Invalid API key. Your API key should be here: https://serpapi.com/manage-api-key",
        "Your account has run out of searches.",
        "We couldn't process your request.",
    ])
    async def test_an_error_body_raises(self, monkeypatch, message):
        client, _ = _serp_client(monkeypatch, {"error": message})
        with pytest.raises(SearchUnavailable):
            await client.search("acme official website")

    @pytest.mark.asyncio
    async def test_no_results_is_still_an_empty_list(self, monkeypatch):
        """SerpAPI reports a search Google answered with nothing in the same
        `error` field. That one IS an answer."""
        client, _ = _serp_client(monkeypatch, {
            "search_metadata": {"status": "Success"},
            "error": "Google hasn't returned any results for this query.",
        })
        assert await client.search("zzqx no such organisation") == []

    @pytest.mark.asyncio
    async def test_an_error_is_not_recorded(self, monkeypatch, tmp_path):
        from utils.cache import BatchCache, SerpCache, cached_serp

        client, _ = _serp_client(monkeypatch, {"error": "Invalid API key."})
        disk = DiskCache(tmp_path, prefix="serp")
        cache = BatchCache(SerpCache(disk))
        assert await cached_serp(cache, client, "acme official website") == []
        assert list(tmp_path.iterdir()) == []
        assert cache.get_serp("acme official website") is None

    @pytest.mark.asyncio
    async def test_the_request_has_a_real_timeout(self, monkeypatch):
        client, seen = _serp_client(monkeypatch, {"organic_results": []})
        await client.search("q")
        # The library default is 60000 seconds.
        assert seen["search"].timeout <= 60

    @pytest.mark.asyncio
    async def test_the_api_key_is_not_in_the_raised_message(self, monkeypatch):
        import search.serpapi_client as mod

        class _Dies:
            def __init__(self, params):
                pass

            def get_dict(self):
                raise requests.exceptions.ConnectionError(
                    "https://serpapi.com/search?q=x&api_key=secret-key",
                )

        monkeypatch.setattr(mod, "GoogleSearch", _Dies)
        with pytest.raises(SearchUnavailable) as err:
            await mod.SerpAPIClient("secret-key").search("x")
        assert "secret-key" not in str(err.value)


# ---------------------------------------------------------------------------
# Page fetches: only an answer is recorded
# ---------------------------------------------------------------------------

def _content(url: str) -> PageContent:
    return PageContent(
        url=url, url_path="/", page_title="Acme", h1="", breadcrumb="",
        body_text="Acme Laboratories Inc",
    )


def _http_error(status: int) -> requests.exceptions.HTTPError:
    resp = requests.Response()
    resp.status_code = status
    return requests.exceptions.HTTPError(response=resp)


def _fetcher(tmp_path) -> PageFetcher:
    return PageFetcher(store=DiskCache(tmp_path, prefix="fetch"))


def _recorded(tmp_path) -> int:
    return len(list(tmp_path.iterdir()))


class TestTransientFetchIsNotRecorded:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("result", [
        PageFetchResult(url="https://acme.com/", error="ConnectTimeout"),
        PageFetchResult(url="https://acme.com/", error="SSLError"),
        PageFetchResult(url="https://acme.com/", status=429),
        PageFetchResult(url="https://acme.com/", status=503),
    ])
    async def test_fetch_page_result(self, tmp_path, result):
        first = _fetcher(tmp_path)
        first._sync_fetch_result = lambda url, timeout=None: result
        got = await first.fetch_page_result("https://acme.com/")
        assert not got.ok
        assert _recorded(tmp_path) == 0

        # The next process looks again, and sees the page.
        ok = PageFetchResult(
            url="https://acme.com/", status=200,
            content=_content("https://acme.com/"),
        )
        second = _fetcher(tmp_path)
        second._sync_fetch_result = lambda url, timeout=None: ok
        assert (await second.fetch_page_result("https://acme.com/")).ok

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [403, 404])
    async def test_an_answer_is_still_recorded(self, tmp_path, status):
        first = _fetcher(tmp_path)
        first._sync_fetch_result = lambda url, timeout=None: PageFetchResult(
            url=url, status=status,
        )
        await first.fetch_page_result("https://acme.com/x")
        assert _recorded(tmp_path) == 1

        second = _fetcher(tmp_path)

        def _must_not_run(url, timeout=None):
            raise AssertionError("served from the cache, not fetched")

        second._sync_fetch_result = _must_not_run
        assert (await second.fetch_page_result("https://acme.com/x")).status == status

    @pytest.mark.asyncio
    async def test_a_failure_is_not_retried_within_the_same_run(self, tmp_path):
        """Not recording must not turn one dead host into a timeout per record."""
        calls = {"n": 0}
        fetcher = _fetcher(tmp_path)

        def _dead(url, timeout=None):
            calls["n"] += 1
            return PageFetchResult(url=url, error="ConnectTimeout")

        fetcher._sync_fetch_result = _dead
        await fetcher.fetch_page_result("https://acme.com/")
        await fetcher.fetch_page_result("https://acme.com/")
        assert calls["n"] == 1

    @pytest.mark.asyncio
    async def test_fetch_page_content(self, tmp_path):
        def _timeout(url):
            raise requests.exceptions.Timeout()

        def _gone(url):
            raise _http_error(404)

        fetcher = _fetcher(tmp_path)
        fetcher._sync_fetch_structured = _timeout
        assert await fetcher.fetch_page_content("https://acme.com/a") is None
        assert _recorded(tmp_path) == 0

        fetcher._sync_fetch_structured = _gone
        assert await fetcher.fetch_page_content("https://acme.com/b") is None
        assert _recorded(tmp_path) == 1

    @pytest.mark.asyncio
    async def test_subdomain_exists(self, tmp_path, monkeypatch):
        import search.page_fetcher as mod

        def _head(status=None, exc=None):
            def head(url, **kw):
                if exc is not None:
                    raise exc
                resp = requests.Response()
                resp.status_code = status
                return resp
            return head

        fetcher = _fetcher(tmp_path)
        monkeypatch.setattr(mod.requests, "head", _head(exc=requests.exceptions.ConnectionError()))
        assert await fetcher.subdomain_exists("chem.acme.edu") is False
        monkeypatch.setattr(mod.requests, "head", _head(status=503))
        assert await fetcher.subdomain_exists("bio.acme.edu") is False
        assert _recorded(tmp_path) == 0

        monkeypatch.setattr(mod.requests, "head", _head(status=404))
        assert await fetcher.subdomain_exists("phys.acme.edu") is False
        monkeypatch.setattr(mod.requests, "head", _head(status=200))
        assert await fetcher.subdomain_exists("math.acme.edu") is True
        assert _recorded(tmp_path) == 2

    @pytest.mark.asyncio
    async def test_resolve_final_url(self, tmp_path):
        fetcher = _fetcher(tmp_path)
        fetcher._sync_resolve_final_url = lambda url, timeout: None
        assert await fetcher.resolve_final_url("https://dur.ac.uk/") is None
        assert _recorded(tmp_path) == 0

    @pytest.mark.asyncio
    async def test_fetch_outgoing_links(self, tmp_path):
        def _timeout(url, base):
            raise requests.exceptions.Timeout()

        def _gone(url, base):
            raise _http_error(404)

        fetcher = _fetcher(tmp_path)
        fetcher._sync_fetch_outgoing_links = _timeout
        assert await fetcher.fetch_outgoing_links("https://acme.edu/a", "acme.edu") == []
        assert _recorded(tmp_path) == 0

        fetcher._sync_fetch_outgoing_links = _gone
        assert await fetcher.fetch_outgoing_links("https://acme.edu/b", "acme.edu") == []
        assert _recorded(tmp_path) == 1

    @pytest.mark.asyncio
    async def test_a_frozen_run_is_unchanged(self, tmp_path):
        fetcher = PageFetcher(
            store=DiskCache(tmp_path, prefix="fetch", replay_only=True),
        )

        def _must_not_run(url, timeout=None):
            raise AssertionError("a frozen run makes no request")

        fetcher._sync_fetch_result = _must_not_run
        got = await fetcher.fetch_page_result("https://acme.com/")
        assert got.error == "frozen_miss"


class _OneRoot:
    def __init__(self, result: PageFetchResult) -> None:
        self.result = result

    async def fetch_page_result(self, url, timeout=None):
        return self.result


class TestCorroboratorDomainRead:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("result", [
        PageFetchResult(url="https://acme.com/", error="ConnectTimeout"),
        PageFetchResult(url="https://acme.com/", status=502),
    ])
    async def test_a_transient_root_failure_is_not_recorded(self, tmp_path, result):
        payload = await fetch_pages("acme.com", _OneRoot(result), PageCache(tmp_path))
        assert payload["paths"] == []
        assert payload["status"] == result.status
        assert _recorded(tmp_path) == 0

    @pytest.mark.asyncio
    async def test_a_refusal_is_still_recorded(self, tmp_path):
        result = PageFetchResult(url="https://acme.com/", status=403)
        payload = await fetch_pages("acme.com", _OneRoot(result), PageCache(tmp_path))
        assert payload["blocked"] is True
        assert _recorded(tmp_path) == 1


# ---------------------------------------------------------------------------
# A cache entry that could not be written says so
# ---------------------------------------------------------------------------

class TestCacheWriteFailureIsLogged:
    def test_warning_names_the_key(self, tmp_path, caplog):
        # A file where the directory should be: every write fails.
        blocker = tmp_path / "not-a-directory"
        blocker.write_text("x", encoding="utf-8")
        cache = DiskCache(blocker / "fetch", prefix="fetch")
        with caplog.at_level(logging.WARNING, logger="utils.cache"):
            cache.set("acme.com", {"status": 200})
        assert "acme.com" in caplog.text
        assert cache.recorded == 0
        assert cache.write_failures == 1
        # The value is still served for the life of the process.
        assert cache.get("acme.com") == {"status": 200}
