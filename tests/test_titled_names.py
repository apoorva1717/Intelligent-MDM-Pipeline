"""A title does not make a person.

"Dr. Maisch GmbH", "MS Technologies Inc" and "MS Core Facility" all match the
title-plus-name pattern, and the pattern alone used to move them to Contact.
Three rules now:

1. a legal form or an organisation word settles it with no call;
2. what is left goes to the helper model (enrichment/person_classifier.py),
   and only a confident PERSON moves to Contact;
3. no usable answer leaves the value in place, flagged `person-unclassified`.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from api.models import EnrichmentOptions, EnrichmentRecord
from config import Settings
from enrichment import person_classifier
from enrichment.orchestrator import Orchestrator
from enrichment.preprocess import find_titled_names, preprocess_record
from tests.mocks.lei_mock import MockLEIClient
from tests.mocks.page_mock import MockPageFetcher


def _pre(name1, name2=None, **kw):
    return preprocess_record(name1, name2, None, None, None, "100 Main St", None, None, **kw)


# ---------------------------------------------------------------------------
# 1 — the organisation rule
# ---------------------------------------------------------------------------

class TestTitledOrganisationIsNotAPerson:
    """Settled with or without a model, and whatever a model said."""

    @pytest.mark.parametrize("verdicts", [None, {}, {"dr. maisch gmbh": "person"}])
    @pytest.mark.parametrize("name1", [
        "Dr. Maisch GmbH", "MS Technologies Inc", "Prof. Schmidt Laboratories",
        "Dr. Reddy Laboratories Ltd",
    ])
    def test_name1_keeps_the_company(self, name1, verdicts):
        res = _pre(name1, titled_person_verdicts=verdicts)
        assert res.name1 == name1
        assert res.contact is None
        assert res.name1_was_person is False
        assert res.person_unclassified == []

    def test_a_unit_in_name2_is_not_a_contact(self):
        res = _pre("University X", "MS Core Facility")
        assert res.name2 == "MS Core Facility"
        assert res.contact is None

    def test_the_model_is_asked_about_none_of_them(self):
        assert find_titled_names(
            "Dr. Maisch GmbH", "MS Core Facility", "MS Technologies Inc",
        ) == []


# ---------------------------------------------------------------------------
# 2 and 3 — the verdicts
# ---------------------------------------------------------------------------

class TestTitledNameVerdicts:
    def test_candidates(self):
        assert find_titled_names(
            "Dr. Hollis", "Dr. Jane Smith, PhD", "Acme Corp", None, "Dr. Hollis",
        ) == ["Dr. Hollis", "Dr. Jane Smith"]

    def test_without_a_model_the_pattern_still_decides(self):
        res = _pre("Northfield University", "Dr. Jane Smith")
        assert res.contact == "Dr. Jane Smith"
        assert res.name2 is None

    def test_a_person_moves_to_contact(self):
        res = _pre("Northfield University", "Dr. Jane Smith",
                   titled_person_verdicts={"dr. jane smith": "person"})
        assert res.contact == "Dr. Jane Smith"
        assert res.name2 is None
        assert res.person_unclassified == []

    @pytest.mark.parametrize("verdict", ["organisation", "person_business"])
    def test_an_organisation_or_a_practice_stays(self, verdict):
        res = _pre("Dr. Brenner Analytik",
                   titled_person_verdicts={"dr. brenner analytik": verdict})
        assert res.name1 == "Dr. Brenner Analytik"
        assert res.contact is None
        assert res.person_unclassified == []

    @pytest.mark.parametrize("verdicts", [{}, {"dr. hollis": "unsure"}])
    def test_no_answer_leaves_it_in_place_and_says_so(self, verdicts):
        res = _pre("Dr. Hollis", titled_person_verdicts=verdicts)
        assert res.name1 == "Dr. Hollis"
        assert res.contact is None
        assert res.name1_was_person is False
        assert res.person_unclassified == ["Dr. Hollis"]


class TestPersonClassifier:
    @pytest.mark.parametrize("answer,expected", [
        ({"class": "PERSON", "confidence": 0.95, "reason": ""}, "person"),
        ({"class": "PERSON_BUSINESS", "confidence": 0.9, "reason": ""}, "person_business"),
        ({"class": "ORGANISATION", "confidence": 0.8, "reason": ""}, "organisation"),
        ({"class": "PERSON", "confidence": 0.6, "reason": ""}, "unsure"),
        ({"class": "PERSON", "confidence": "high"}, "unsure"),
        ({"class": "COMPANY", "confidence": 0.9}, "unsure"),
        ({}, "unsure"), (None, "unsure"), ("PERSON", "unsure"),
    ])
    def test_verdict_of(self, answer, expected):
        assert person_classifier.verdict_of(answer) == expected

    @pytest.mark.asyncio
    async def test_it_asks_the_helper_model(self):
        calls: list[dict[str, Any]] = []

        class _Client:
            async def classify_json(self, system, user, **kw):
                calls.append({"user": user, **kw})
                return {"class": "ORGANISATION", "confidence": 0.9, "reason": ""}

            async def extract_json(self, system, user, **kw):
                raise AssertionError("the helper model, not the main one")

        out = await person_classifier.classify_titled_names(
            _Client(), ["Dr. Brenner Analytik"],
            names=["Dr. Brenner Analytik", "HPLC"], city="TUEBINGEN", model="mini",
        )
        assert out == {"dr. brenner analytik": "organisation"}
        assert calls[0]["model"] == "mini"
        assert calls[0]["reasoning_effort"] == "none"
        assert calls[0]["user"].endswith(
            "Record: Dr. Brenner Analytik | HPLC | TUEBINGEN\n"
            "Value: Dr. Brenner Analytik\nAnswer:"
        )

    @pytest.mark.asyncio
    async def test_a_failed_call_is_unsure_not_missing(self):
        class _Client:
            async def classify_json(self, system, user, **kw):
                raise RuntimeError("429")

        out = await person_classifier.classify_titled_names(
            _Client(), ["Dr. Hollis"], names=["Dr. Hollis"], city=None, model="mini",
        )
        assert out == {"dr. hollis": "unsure"}

    @pytest.mark.asyncio
    async def test_no_candidates_no_call(self):
        assert await person_classifier.classify_titled_names(
            object(), [], names=[], city=None, model="mini",
        ) == {}

    def test_the_prompt_renders(self):
        user = person_classifier.USER_PROMPT_TEMPLATE.format(
            record="A {x} | B", value="Dr. {y}",
        )
        assert '"class": "PERSON"' in user
        assert user.endswith("Record: A {x} | B\nValue: Dr. {y}\nAnswer:")


# ---------------------------------------------------------------------------
# Through the pipeline
# ---------------------------------------------------------------------------

class _NoSearch:
    async def search(self, q, num_results=5, *, country=None):
        return []


class _NoROR:
    async def call(self, name, country_code=None, country=None,
                   city=None, state=None, **_ctx) -> dict[str, Any]:
        return {"matched": False, "score": 0.0}


class _TitledLLM:
    """Answers the titled-name prompt with *answer*, everything else with
    nothing."""

    def __init__(self, answer) -> None:
        self.answer = answer
        self.asked: list[str] = []

    async def extract_json(self, system, user, **k):
        if system == person_classifier.SYSTEM_PROMPT:
            self.asked.append(user.rsplit("Value: ", 1)[1].split("\n")[0])
            return self.answer
        return {}

    async def aclose(self):
        pass


async def _enrich(llm, **fields):
    st = Settings()
    orch = Orchestrator(st, mock_clients={
        "ror": _NoROR(), "lei": MockLEIClient(st), "search": _NoSearch(),
        "page_fetcher": MockPageFetcher(), "llm": llm,
    })
    rec = EnrichmentRecord.model_validate(
        {"Customer": "T1", "Country/Region Key": "US", "City": "Toledo", **fields},
    )
    resp = await orch.enrich_batch([rec], EnrichmentOptions(max_concurrency=1))
    return resp.results[0]


class TestThroughThePipeline:
    @pytest.mark.asyncio
    async def test_no_answer_keeps_the_name_and_flags_it(self):
        llm = _TitledLLM({})
        r = await _enrich(llm, **{"Name 1": "Dr. Hollis"})
        assert r.error is None
        assert llm.asked == ["Dr. Hollis"]
        assert r.name1_enriched == "Dr. Hollis"
        assert not r.contact_enriched
        assert "person-unclassified" in r.flag_codes
        assert "name1" in r.flagged_fields
        assert r.flag_for_review is True

    @pytest.mark.asyncio
    async def test_an_organisation_verdict_raises_no_such_flag(self):
        llm = _TitledLLM({"class": "ORGANISATION", "confidence": 0.9, "reason": ""})
        r = await _enrich(llm, **{"Name 1": "Dr. Brenner Analytik"})
        assert r.error is None
        assert r.name1_enriched == "Dr. Brenner Analytik"
        assert "person-unclassified" not in r.flag_codes

    @pytest.mark.asyncio
    async def test_a_person_verdict_moves_it_to_contact(self):
        llm = _TitledLLM({"class": "PERSON", "confidence": 0.95, "reason": ""})
        r = await _enrich(llm, **{"Name 1": "Northfield Institute",
                                   "Name 2": "Dr. Jane Whitfield"})
        assert r.error is None
        assert r.contact_enriched == "Dr. Jane Whitfield"
        assert "person-unclassified" not in r.flag_codes

    @pytest.mark.asyncio
    async def test_a_titled_company_is_never_asked_about(self):
        llm = _TitledLLM({"class": "PERSON", "confidence": 0.99, "reason": ""})
        r = await _enrich(llm, **{"Name 1": "Dr. Maisch GmbH"})
        assert r.error is None
        assert llm.asked == []
        assert r.name1_enriched == "Dr. Maisch GmbH"
        assert not r.contact_enriched


# ---------------------------------------------------------------------------
# The helper-model request
# ---------------------------------------------------------------------------

class TestClassifyJsonRequest:
    @pytest.mark.asyncio
    async def test_the_request_and_the_recording(self, tmp_path, monkeypatch):
        import llm.openai_client as mod
        from utils.cache import DiskCache

        sent: list[dict[str, Any]] = []

        class _Response:
            output_text = '{"class": "PERSON", "confidence": 0.9, "reason": "x"}'

        class _Responses:
            async def create(self, **kw):
                sent.append(kw)
                return _Response()

        class _SDK:
            responses = _Responses()

        class _Cache:
            def __init__(self, replay_only=False):
                self.store = DiskCache(tmp_path, prefix="llm", replay_only=replay_only)

            def namespace(self, name):
                return self.store

        live, frozen = _Cache(), _Cache(replay_only=True)
        monkeypatch.setattr(mod, "llm_provider", lambda: mod.AZURE)
        monkeypatch.setattr(mod, "active_evidence_cache", lambda: live)
        client = mod.OpenAIClient()
        monkeypatch.setattr(client, "_get_client", lambda: _SDK())

        kw = dict(model="mini", schema=person_classifier.SCHEMA, schema_name="titled_name")
        first = await client.classify_json("sys", "user", **kw)
        again = await client.classify_json("sys", "user", **kw)
        assert first == again == {"class": "PERSON", "confidence": 0.9, "reason": "x"}
        assert len(sent) == 1  # the second was the recording
        assert sent[0]["model"] == "mini"
        assert sent[0]["reasoning"] == {"effort": "none"}
        assert sent[0]["max_output_tokens"] == 150
        assert sent[0]["text"]["format"]["strict"] is True
        assert "temperature" not in sent[0]

        # Another deployment is another question.
        await client.classify_json("sys", "user", **{**kw, "model": "other"})
        assert len(sent) == 2

        # A frozen run does not call.
        monkeypatch.setattr(mod, "active_evidence_cache", lambda: frozen)
        with pytest.raises(mod.LLMUnavailableFrozen):
            await client.classify_json("sys", "unrecorded", **kw)
        assert len(sent) == 2
