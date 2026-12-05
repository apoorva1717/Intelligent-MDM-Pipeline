"""The Sol resolver, end to end with injected clients.

What these tests pin, in the order the design states it:

* rules first — a line the rules settled ("Accounts Payable" in Name 2) is
  never offered to the record call and never changed by its answer;
* references next — a record the registries resolve makes no call at all;
* then ONE record call — with web search only when the organisation is
  unknown; its answer is checked in code before anything is written;
* an organisation is answered once and reused;
* a decision the rules left open (a split name, a person) restarts the record
  so the registries are asked about the right name;
* a failed call changes nothing and leaves the record to be asked again.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from api.models.enrichment import EnrichmentOptions, EnrichmentRecord
from config import Settings
from enrichment.pipeline.orchestrator import Orchestrator
from tests.mocks.openai_mock import MockOpenAIClient
from tests.mocks.page_mock import MockPageFetcher
from tests.mocks.sol_mock import (
    RecordingSearch,
    TableLEI,
    TableROR,
    cited_pages,
    make_sol,
    sol_answer,
)
from tests.mocks.wikidata_mock import MockWikidataClient

MIT = {
    "ror_id": "https://ror.org/042nb2s44",
    "official_name": "Massachusetts Institute of Technology",
    "domain": "mit.edu",
    "website": "https://www.mit.edu",
    "children": [{"name": "Department of Chemistry", "ror_id": "https://ror.org/0child"}],
}


@pytest.fixture(autouse=True)
def _own_evidence_cache(monkeypatch, tmp_path):
    """Every test here gets an empty evidence cache of its own. The suite's
    shared cache directory outlives a test, and these tests reuse the same
    organisations: a search one test recorded would be replayed to the next
    instead of reaching its search double."""
    root = tmp_path / "evidence"
    monkeypatch.setenv("EVIDENCE_CACHE_DIR", str(root))
    monkeypatch.setenv("PAGE_FIXTURE_DIR", str(root / "page_reads"))
    monkeypatch.setenv("WIKIDATA_FIXTURE_DIR", str(root / "wikidata"))


@pytest.fixture
def settings(monkeypatch) -> Settings:
    monkeypatch.setenv("ENRICHMENT_RESOLVER", "sol")
    return Settings()


@pytest.fixture
def options() -> EnrichmentOptions:
    return EnrichmentOptions(max_concurrency=1)


def build(
    settings,
    respond,
    *,
    ror=None,
    lei=None,
    pages=None,
    search=None,
    llm=None,
    **sol_kwargs,
):
    """An orchestrator on the Sol resolver with everything injected. Returns
    ``(orchestrator, the fake record-call client, clients)``."""
    resolver = make_sol(respond, **sol_kwargs)
    clients = {
        "ror": TableROR(settings, ror),
        "lei": TableLEI(settings, lei),
        "search": search or RecordingSearch(),
        "page_fetcher": MockPageFetcher(),
        "llm": llm or MockOpenAIClient(),
        "wikidata": MockWikidataClient(settings),
        "sol": resolver,
        "sol_fetch": cited_pages(pages or {}),
    }
    return Orchestrator(settings, mock_clients=clients), resolver._llm, clients


def never(user, search):  # a record call that must not happen
    raise AssertionError(f"unexpected record call:\n{user}")


async def run(orchestrator, options, **fields):
    fields.setdefault("record_id", "SOL_001")
    fields.setdefault("country", "US")
    response = await orchestrator.enrich_batch([EnrichmentRecord(**fields)], options)
    return response.results[0], response.summary


# ── References first ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_registry_resolved_record_makes_no_call(settings, options):
    """ROR matches Name 1 and its child matches Name 2: nothing is open."""
    orch, llm, _ = build(settings, never, ror={"massachusetts institute of technology": MIT})
    result, summary = await run(
        orch,
        options,
        name1="Massachusetts Institute of Technology",
        name2="Department of Chemistry",
        city="Cambridge",
        state="MA",
    )
    assert llm.calls == []
    assert result.name1_enriched == "Massachusetts Institute of Technology"
    assert result.ror_id == MIT["ror_id"]
    assert result.resolver_call is None
    assert result.enriched is True
    assert summary.resolver == "sol"
    assert summary.sol_calls == 0


@pytest.mark.asyncio
async def test_rule_joins_a_split_name_without_a_call(settings, options):
    """ "of Technology" cannot stand alone: the rule joins it, and the
    registries are asked about the joined name."""
    orch, llm, clients = build(
        settings,
        never,
        ror={"massachusetts institute of technology": MIT},
    )
    result, summary = await run(
        orch,
        options,
        name1="Massachusetts Institute",
        name2="of Technology",
        city="Cambridge",
        state="MA",
    )
    assert llm.calls == []
    assert "Massachusetts Institute of Technology" in clients["ror"].queries
    assert result.ror_id == MIT["ror_id"]
    assert summary.sol_outcomes["overflow_by_rule"] == 1


# ── Rules first: locked lines ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_accounts_payable_in_name2_is_never_changed(settings, options):
    """The pilot moved "Accounts Payable" to Care Of on the model's say-so.
    Here the line is locked: it is shown as context, not offered for
    judgement, and an answer about it is dropped."""

    def respond(user, search):
        # A model that ignores the instruction and judges the locked line.
        return sol_answer(
            official_name="Squibb Analytical LLC",
            source_url="https://squibb.example/about",
            website="https://squibb.example",
            lines=[("Name 2", "care_of", "high")],
        )

    orch, llm, _ = build(
        settings,
        respond,
        pages={"https://squibb.example/about": "Welcome to Squibb Analytical LLC, Princeton."},
    )
    result, summary = await run(
        orch,
        options,
        name1="Squibb Analytical LLC",
        name2="Accounts Payable",
        city="Princeton",
        state="NJ",
    )
    assert len(llm.calls) == 1
    prompt = llm.calls[0]["user"]
    judged, settled = prompt.split("Settled by rules")
    assert "- Name 2: Accounts Payable" in settled
    assert "Accounts Payable" not in judged.split("Lines to judge:")[1]
    assert result.name2_enriched == "Accounts Payable"
    assert not result.care_of_enriched
    assert summary.sol_outcomes["lines_acted"] == 0


@pytest.mark.asyncio
async def test_locked_line_alone_needs_no_call(settings, options):
    """Registry-resolved organisation + an admin desk: nothing to ask."""
    orch, llm, _ = build(settings, never, ror={"massachusetts institute of technology": MIT})
    result, _ = await run(
        orch,
        options,
        name1="Massachusetts Institute of Technology",
        name2="Accounts Payable",
        city="Cambridge",
        state="MA",
    )
    assert llm.calls == []
    assert result.name2_enriched == "Accounts Payable"


# ── The record call: the organisation ───────────────────────────────────────


@pytest.mark.asyncio
async def test_unknown_organisation_is_identified_and_checked_on_its_page(settings, options):
    def respond(user, search):
        assert search, "the organisation is unknown: web search must be on"
        assert "not identified by the registries" in user
        return sol_answer(
            official_name="Zenith Analytical Laboratories",
            website="https://zenithanalytical.example",
            source_url="https://zenithanalytical.example/about",
        )

    orch, llm, _ = build(
        settings,
        respond,
        pages={
            "https://zenithanalytical.example/about": "About us. Zenith Analytical Laboratories has served Tampa since 1990."
        },
    )
    result, summary = await run(
        orch,
        options,
        name1="Zenith Analytical Labs",
        city="Tampa",
        state="FL",
    )
    assert len(llm.search_calls) == 1 and not llm.plain_calls
    assert llm.calls[0]["limits"].max_searches == 2
    assert llm.calls[0]["limits"].max_opens == 2
    assert result.name1_enriched == "Zenith Analytical Laboratories"
    assert result.resolver_call == "answered"
    assert result.enriched is True
    assert summary.sol_search_calls == 1
    assert summary.sol_outcomes["org_adopted"] == 1


@pytest.mark.asyncio
async def test_answer_without_the_legal_form_never_removes_it(settings, options):
    """A website shows the trading name. An answer that is the supplied name
    minus its legal form confirms the record; it does not rewrite it."""

    def respond(user, search):
        return sol_answer(
            official_name="Quillon Biotech",
            website="https://quillonbiotech.example",
            source_url="https://quillonbiotech.example/about",
        )

    orch, _, _ = build(
        settings,
        respond,
        pages={
            "https://quillonbiotech.example/about": "Quillon Biotech clones companion animals in Cedar Park, Texas."
        },
    )
    result, summary = await run(
        orch,
        options,
        name1="Quillon Biotech Inc",
        city="Cedar Park",
        state="TX",
    )
    assert "inc" in result.name1_enriched.lower()
    assert summary.sol_outcomes["org_adopted"] == 0
    assert summary.sol_outcomes["org_confirmed"] == 1
    assert not result.suggested_name


# A name no page of ours states. The previous design wrote its own model's
# names with no page at all, under the identity gate; the record call's name
# gets that standing, and nothing more.


def _zenith_without_a_page(user, search):
    return sol_answer(
        official_name="Zenith Analytical Laboratories",
        source_url="https://zenithanalytical.example/about",
        visited=["https://zenithanalytical.example/about"],
    )


@pytest.mark.asyncio
async def test_name_the_page_does_not_state_is_written_as_a_model_only_name(settings, options):
    """The cited page loads but does not carry the name. The name is the same
    organisation, expanded, so it is written, as unverified."""
    orch, _, _ = build(
        settings,
        _zenith_without_a_page,
        pages={"https://zenithanalytical.example/about": "A page about something else entirely."},
    )
    result, summary = await run(
        orch,
        options,
        name1="Zenith Analytical Labs",
        city="Tampa",
        state="FL",
    )
    assert result.name1_enriched == "Zenith Analytical Laboratories"
    assert result.name1_provenance == "llm:provisional"  # never page-verified
    assert summary.sol_outcomes["org_adopted_unverified"] == 1
    assert summary.sol_outcomes["org_adopted"] == 0


@pytest.mark.asyncio
async def test_name_whose_cited_page_does_not_load_is_written_as_a_model_only_name(
    settings, options
):
    orch, _, _ = build(settings, _zenith_without_a_page, pages={})
    result, summary = await run(
        orch,
        options,
        name1="Zenith Analytical Labs",
        city="Tampa",
        state="FL",
    )
    assert result.name1_enriched == "Zenith Analytical Laboratories"
    assert result.name1_provenance == "llm:provisional"
    assert summary.sol_outcomes["org_pages_did_not_load"] == 1
    assert summary.sol_outcomes["org_adopted_unverified"] == 1


@pytest.mark.asyncio
async def test_registry_confirms_a_name_whose_cited_page_did_not_load(settings, options):
    """The page is blocked, the name passes the gate, and ROR, asked about
    it, has the organisation: the registry's name and identifier are written."""

    def respond(user, search):
        return sol_answer(
            official_name="Massachusetts Institute of Technology",
            source_url="https://www.mit.edu/about",
        )

    orch, _, _ = build(
        settings,
        respond,
        pages={},
        ror={"massachusetts institute of technology": MIT},
    )
    result, _ = await run(
        orch,
        options,
        name1="Mass Inst of Technology",
        city="Cambridge",
        state="MA",
    )
    assert result.name1_enriched == "Massachusetts Institute of Technology"
    assert result.ror_id == MIT["ror_id"]


@pytest.mark.asyncio
async def test_another_organisation_without_a_page_is_only_a_suggestion(settings, options):
    """The gate is identity: a different organisation is never written on the
    model's word. The reviewer is shown what the call found."""

    def respond(user, search):
        return sol_answer(
            official_name="Liberty Science Center",
            source_url="https://lsc.example/about",
        )

    orch, _, _ = build(settings, respond, pages={})
    result, summary = await run(
        orch,
        options,
        name1="Liberty Health Sciences",
        city="Jersey City",
        state="NJ",
    )
    assert result.name1_enriched == "Liberty Health Sciences"
    assert result.suggested_name == "Liberty Science Center"
    # The source says which name line the suggestion is for.
    assert result.suggestion_source.startswith("Name 1: ")
    assert summary.sol_outcomes["org_adopted_unverified"] == 0
    assert summary.sol_outcomes["org_refused"] == 1


def _standards_completed(user, search):
    return sol_answer(
        official_name="Northfield Institute of Standards and Metrology",
        source_url="https://nism.example/about",
    )


@pytest.mark.asyncio
async def test_refused_name_that_only_completes_the_supplied_one_is_written(settings, options):
    """The gate refuses an added word; a name that keeps every supplied word
    and adds no place is the record's own name completed. It is written as a
    model-only name and flagged, and is no longer a suggestion."""
    orch, _, _ = build(settings, _standards_completed, pages={})
    result, _ = await run(
        orch,
        options,
        name1="Northfield Institute of Standards",
        city="Tampa",
        state="FL",
    )
    assert result.name1_enriched == "Northfield Institute of Standards and Metrology"
    assert result.flag_for_review is True
    assert "unverified-inference" in result.flag_codes
    assert "name1" in result.flagged_fields
    assert (result.name1_provenance or "").startswith("llm:")
    assert not result.suggested_name
    assert not result.ror_id and not result.lei_id


@pytest.mark.asyncio
async def test_refused_name_that_adds_a_place_stays_a_suggestion(settings, options):
    """An added place narrows the record to one site of the organisation,
    which the name alone cannot establish."""

    def respond(user, search):
        return sol_answer(
            official_name="Northfield Institute of Standards at Denver",
            source_url="https://nism.example/about",
        )

    orch, _, _ = build(settings, respond, pages={})
    result, _ = await run(
        orch,
        options,
        name1="Northfield Institute of Standards",
        city="Tampa",
        state="FL",
    )
    assert result.name1_enriched == "Northfield Institute of Standards"
    assert result.suggested_name == "Northfield Institute of Standards at Denver"


@pytest.mark.asyncio
async def test_completed_names_can_be_kept_as_suggestions(monkeypatch, options):
    """Setting off: every refused name stays in Suggested Name."""
    monkeypatch.setenv("ENRICHMENT_RESOLVER", "sol")
    monkeypatch.setenv("ENRICHMENT_SOL_PROMOTE_COMPLETED_NAME", "false")
    orch, _, _ = build(Settings(), _standards_completed, pages={})
    result, _ = await run(
        orch,
        options,
        name1="Northfield Institute of Standards",
        city="Tampa",
        state="FL",
    )
    assert result.name1_enriched == "Northfield Institute of Standards"
    assert result.suggested_name == "Northfield Institute of Standards and Metrology"


@pytest.mark.asyncio
async def test_unverified_names_can_be_kept_as_suggestions_only(monkeypatch, options):
    """Setting off: a name no page of ours states is never written."""
    monkeypatch.setenv("ENRICHMENT_RESOLVER", "sol")
    monkeypatch.setenv("ENRICHMENT_SOL_ACCEPT_UNVERIFIED_NAME", "false")
    settings = Settings()
    for pages in (
        {},
        {"https://zenithanalytical.example/about": "A page about something else entirely."},
    ):
        orch, _, _ = build(settings, _zenith_without_a_page, pages=pages)
        result, summary = await run(
            orch,
            options,
            name1="Zenith Analytical Labs",
            city="Tampa",
            state="FL",
        )
        assert result.name1_enriched == "Zenith Analytical Labs"
        assert result.suggested_name == "Zenith Analytical Laboratories"
        assert summary.sol_outcomes["org_adopted_unverified"] == 0


@pytest.mark.asyncio
async def test_page_the_model_opened_counts_only_when_the_setting_says_so(
    monkeypatch,
    options,
):
    monkeypatch.setenv("ENRICHMENT_RESOLVER", "sol")
    monkeypatch.setenv("ENRICHMENT_SOL_TRUST_MODEL_OPENED_PAGE", "true")
    settings = Settings()

    def respond(user, search):
        return sol_answer(
            official_name="Zenith Analytical Laboratories",
            source_url="https://zenithanalytical.example/about",
            visited=["https://zenithanalytical.example/about"],
        )

    orch, _, _ = build(settings, respond, pages={})
    result, _ = await run(
        orch,
        options,
        name1="Zenith Analytical Labs",
        city="Tampa",
        state="FL",
    )
    assert result.name1_enriched == "Zenith Analytical Laboratories"


@pytest.mark.asyncio
async def test_answer_about_another_organisation_is_refused(settings, options):
    """The grounded lane's identity guard is unchanged: a different company is
    never written, even when its own page states its name."""

    def respond(user, search):
        return sol_answer(
            official_name="Liberty Science Center",
            source_url="https://lsc.example/about",
            website="https://lsc.example",
        )

    orch, _, _ = build(
        settings,
        respond,
        pages={"https://lsc.example/about": "Liberty Science Center is a museum."},
    )
    result, summary = await run(
        orch,
        options,
        name1="Liberty Health Sciences",
        city="Jersey City",
        state="NJ",
    )
    assert result.name1_enriched == "Liberty Health Sciences"
    assert summary.sol_outcomes["org_refused"] == 1
    assert not result.domain


@pytest.mark.asyncio
async def test_registry_confirms_the_name_the_call_found(settings, options):
    """The registries missed the abbreviated name; the call reads the full
    name off the organisation's page; ROR is asked again with it and its
    name and identifier are what is written."""

    def respond(user, search):
        return sol_answer(
            official_name="Massachusetts Institute of Technology",
            source_url="https://www.mit.edu/about",
            website="https://www.mit.edu",
        )

    orch, _, clients = build(
        settings,
        respond,
        ror={"massachusetts institute of technology": MIT},
        pages={"https://www.mit.edu/about": "Massachusetts Institute of Technology, Cambridge MA."},
    )
    result, summary = await run(
        orch,
        options,
        name1="Mass Inst of Technology",
        city="Cambridge",
        state="MA",
    )
    assert "Massachusetts Institute of Technology" in clients["ror"].queries
    assert result.name1_enriched == "Massachusetts Institute of Technology"
    assert result.ror_id == MIT["ror_id"]
    assert summary.sol_outcomes["org_registry"] == 1


# ── One answer per organisation ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_organisation_is_answered_once_and_reused(settings, options):
    """Two records of one organisation: the second costs no search. Its own
    open line is asked about with search off."""

    def respond(user, search):
        if search:
            return sol_answer(
                official_name="Zenith Analytical Laboratories",
                source_url="https://zenithanalytical.example/about",
            )
        assert 'already identified as "Zenith Analytical Laboratories"' in user
        return sol_answer(lines=[("Name 2", "department", "high")])

    orch, llm, _ = build(
        settings,
        respond,
        pages={"https://zenithanalytical.example/about": "Zenith Analytical Laboratories, Tampa."},
    )
    first, _ = await run(
        orch, options, record_id="A", name1="Zenith Analytical Labs", city="Tampa", state="FL"
    )
    second, summary = await run(
        orch,
        options,
        record_id="B",
        name1="Zenith Analytical Labs",
        name2="Mass Spectrometry",
        city="Tampa",
        state="FL",
    )
    assert len(llm.search_calls) == 1
    assert len(llm.plain_calls) == 1
    assert first.name1_enriched == second.name1_enriched == "Zenith Analytical Laboratories"
    assert summary.sol_outcomes["org_from_store"] == 1


@pytest.mark.asyncio
async def test_known_organisation_with_no_open_line_costs_nothing(settings, options):
    def respond(user, search):
        return sol_answer(
            official_name="Zenith Analytical Laboratories",
            source_url="https://zenithanalytical.example/about",
        )

    orch, llm, _ = build(
        settings,
        respond,
        pages={"https://zenithanalytical.example/about": "Zenith Analytical Laboratories, Tampa."},
    )
    await run(
        orch, options, record_id="A", name1="Zenith Analytical Labs", city="Tampa", state="FL"
    )
    await run(
        orch,
        options,
        record_id="B",
        name1="ZENITH ANALYTICAL LABS",
        name2="Dept of Chemistry",
        city="Tampa",
        state="FL",
    )
    assert len(llm.calls) == 1


@pytest.mark.asyncio
async def test_records_of_one_organisation_enriched_together_share_one_search(settings):
    """ADF sends records ordered by customer code, so an organisation's
    records arrive together and are enriched concurrently."""

    def respond(user, search):
        return sol_answer(
            official_name="Zenith Analytical Laboratories",
            source_url="https://zenithanalytical.example/about",
        )

    orch, llm, _ = build(
        settings,
        respond,
        pages={"https://zenithanalytical.example/about": "Zenith Analytical Laboratories, Tampa."},
    )
    records = [
        EnrichmentRecord(
            record_id=f"C{i}",
            name1="Zenith Analytical Labs",
            city="Tampa",
            state="FL",
            country="US",
        )
        for i in range(5)
    ]
    response = await orch.enrich_batch(records, EnrichmentOptions(max_concurrency=5))
    assert len(llm.search_calls) == 1
    assert {r.name1_enriched for r in response.results} == {"Zenith Analytical Laboratories"}
    assert response.summary.sol_outcomes["org_from_store"] == 4


@pytest.mark.asyncio
async def test_organisation_nobody_could_identify_is_not_searched_for_again(settings, options):
    def respond(user, search):
        return sol_answer(name1_kind="unknown")  # nothing found

    orch, llm, _ = build(settings, respond)
    first, _ = await run(orch, options, record_id="A", name1="Qzx Holdings 77", city="Tampa")
    second, _ = await run(orch, options, record_id="B", name1="Qzx Holdings 77", city="Tampa")
    assert len(llm.calls) == 1
    assert first.name1_enriched == second.name1_enriched == "Qzx Holdings 77"
    assert first.flag_for_review and second.flag_for_review


# ── Decisions the rules left open ───────────────────────────────────────────


@pytest.mark.asyncio
async def test_undecided_split_is_joined_by_the_call_and_the_registries_reasked(
    settings,
    options,
):
    """ "Adams Air" / "Hydraulics Inc": no rule can tell. The call says the
    second line continues the first; the record starts again and GLEIF is
    asked about the joined name."""
    adams = {"lei_id": "5493001ADAMSAIRHYD01", "legal_name": "ADAMS AIR & HYDRAULICS, INC."}

    def respond(user, search):
        return sol_answer(
            official_name="Adams Air & Hydraulics, Inc.",
            source_url="https://adamsair.example",
            website="https://adamsair.example",
            lines=[("Name 2", "continuation", "high")],
        )

    orch, llm, clients = build(
        settings,
        respond,
        lei={"adams air hydraulics inc": adams},
        pages={"https://adamsair.example": "Adams Air & Hydraulics, Inc. Tampa."},
    )
    result, summary = await run(
        orch,
        options,
        name1="Adams Air",
        name2="Hydraulics Inc",
        city="Tampa",
        state="FL",
    )
    assert len(llm.calls) == 1, "one record call, not one per pass"
    assert "Adams Air Hydraulics Inc" in clients["lei"].queries
    assert result.lei_id == adams["lei_id"]
    assert summary.sol_outcomes["records_restarted"] == 1
    assert summary.sol_outcomes["overflow_by_call"] == 1
    assert 0 in result.use_cases_triggered


@pytest.mark.asyncio
async def test_undecided_pair_the_call_does_not_join_stays_apart(settings, options):
    def respond(user, search):
        return sol_answer(
            official_name="Baylor College of Medicine",
            source_url="https://bcm.example",
            lines=[("Name 2", "sub_entity", "high")],
        )

    orch, llm, _ = build(
        settings,
        respond,
        pages={"https://bcm.example": "Baylor College of Medicine, Houston."},
    )
    result, summary = await run(
        orch,
        options,
        name1="Baylor College of Medicine",
        name2="Texas Heart Inst",
        city="Houston",
        state="TX",
    )
    assert len(llm.calls) == 1
    assert summary.sol_outcomes["records_restarted"] == 0
    assert result.name1_enriched == "Baylor College of Medicine"
    assert result.name2_enriched  # kept as a line of its own


@pytest.mark.asyncio
async def test_person_in_name1_goes_to_contact_and_ror_confirms_the_employer(
    settings,
    options,
):
    def respond(user, search):
        assert search
        return sol_answer(
            name1_kind="person",
            institution="Massachusetts Institute of Technology",
            department="Department of Chemistry",
        )

    orch, llm, clients = build(
        settings,
        respond,
        ror={"massachusetts institute of technology": MIT},
    )
    result, summary = await run(
        orch,
        options,
        name1="Priya Raghavan",
        city="Cambridge",
        state="MA",
    )
    assert len(llm.calls) == 1
    assert result.contact_enriched == "Priya Raghavan"
    assert result.name1_enriched == "Massachusetts Institute of Technology"
    assert result.ror_id == MIT["ror_id"]
    assert result.enrichment_status == "enriched"
    assert summary.sol_outcomes["persons_by_call"] == 1


@pytest.mark.asyncio
async def test_person_the_rules_recognise_needs_no_restart(settings, options):
    """A title settles it by rule ("Dr."): the call is asked only for the
    employer, with search on, and the record is run once."""

    def respond(user, search):
        assert search
        assert "held only a person's name" in user
        return sol_answer(
            name1_kind="person",
            institution="Massachusetts Institute of Technology",
        )

    orch, llm, _ = build(settings, respond, ror={"massachusetts institute of technology": MIT})
    result, summary = await run(
        orch,
        options,
        name1="Dr. Priya Raghavan",
        city="Cambridge",
        state="MA",
    )
    assert len(llm.calls) == 1
    assert summary.sol_outcomes["records_restarted"] == 0
    assert result.name1_enriched == "Massachusetts Institute of Technology"
    assert "Priya Raghavan" in (result.contact_enriched or "")


@pytest.mark.asyncio
async def test_person_whose_employer_ror_cannot_confirm_stays_unresolved(settings, options):
    """ROR must confirm in the record's country. Nothing invents an employer."""

    def respond(user, search):
        return sol_answer(name1_kind="person", institution="Institute Nobody Lists")

    orch, _, _ = build(settings, respond)
    result, _ = await run(orch, options, name1="Priya Raghavan", city="Cambridge", state="MA")
    assert result.contact_enriched == "Priya Raghavan"
    assert not result.name1_enriched
    assert "person-unresolved" in (result.flag_codes or [])
    assert result.enrichment_status == "unresolved"


# ── Name lines ──────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_line_question_alone_is_asked_without_web_search(settings, options):
    """The organisation is in ROR; only a line no rule can read is open."""

    def respond(user, search):
        assert not search, "nothing needs the web: search must be off"
        assert 'already identified as "Massachusetts Institute of Technology"' in user
        return sol_answer(lines=[("Name 2", "address", "high")])

    orch, llm, _ = build(settings, respond, ror={"massachusetts institute of technology": MIT})
    result, summary = await run(
        orch,
        options,
        name1="Massachusetts Institute of Technology",
        name2="Hanscom Air Force Base",
        street1="77 Massachusetts Ave",
        city="Cambridge",
        state="MA",
    )
    assert len(llm.plain_calls) == 1 and not llm.search_calls
    assert not result.name2_enriched
    assert summary.sol_plain_calls == 1
    assert summary.sol_outcomes["lines_acted"] == 1


@pytest.mark.asyncio
async def test_alias_of_name1_is_cleared(settings, options):
    def respond(user, search):
        return sol_answer(lines=[("Name 2", "alias_of_name1", "high")])

    orch, _, _ = build(settings, respond, ror={"massachusetts institute of technology": MIT})
    result, _ = await run(
        orch,
        options,
        name1="Massachusetts Institute of Technology",
        name2="M I T Campus",
        city="Cambridge",
        state="MA",
    )
    assert not result.name2_enriched


@pytest.mark.asyncio
async def test_medium_confidence_judgement_moves_nothing(settings, options):
    def respond(user, search):
        return sol_answer(lines=[("Name 2", "address", "medium")])

    orch, _, _ = build(settings, respond, ror={"massachusetts institute of technology": MIT})
    result, summary = await run(
        orch,
        options,
        name1="Massachusetts Institute of Technology",
        name2="Hanscom Air Force Base",
        city="Cambridge",
        state="MA",
    )
    assert result.name2_enriched == "Hanscom Air Force Base"
    assert summary.sol_outcomes["lines_acted"] == 0


@pytest.mark.asyncio
async def test_line_actions_can_be_switched_off(monkeypatch, options):
    monkeypatch.setenv("ENRICHMENT_RESOLVER", "sol")
    monkeypatch.setenv("ENRICHMENT_SOL_LINE_ACTIONS", "false")
    settings = Settings()

    def respond(user, search):
        return sol_answer(lines=[("Name 2", "address", "high")])

    orch, _, _ = build(settings, respond, ror={"massachusetts institute of technology": MIT})
    result, _ = await run(
        orch,
        options,
        name1="Massachusetts Institute of Technology",
        name2="Hanscom Air Force Base",
        city="Cambridge",
        state="MA",
    )
    assert result.name2_enriched == "Hanscom Air Force Base"


# ── Departments keep the search lane ────────────────────────────────────────


@pytest.mark.asyncio
async def test_open_department_line_is_searched_on_the_organisations_own_site(settings, options):
    """The organisation and its website come from the record call; the
    department line then goes to the SerpAPI lane, on that site first."""

    def respond(user, search):
        return sol_answer(
            official_name="Zenith Analytical Laboratories",
            website="https://zenithanalytical.example",
            source_url="https://zenithanalytical.example/about",
            lines=[("Name 2", "department", "high")],
        )

    search = RecordingSearch()
    orch, _, _ = build(
        settings,
        respond,
        search=search,
        pages={
            "https://zenithanalytical.example/about": "About Zenith Analytical Laboratories, Tampa FL"
        },
    )
    result, _ = await run(
        orch,
        options,
        name1="Zenith Analytical Labs",
        name2="Mass Spectrometry",
        city="Tampa",
        state="FL",
    )
    assert result.domain == "zenithanalytical.example"
    assert search.queries[0] == "Mass Spectrometry site:zenithanalytical.example"
    # Nothing on the site: the open web is asked next, as before.
    assert search.queries[1].startswith('"Zenith Analytical Laboratories" Mass Spectrometry')
    assert result.name2_enriched == "Mass Spectrometry"


@pytest.mark.asyncio
async def test_locked_and_moved_lines_are_never_searched(settings, options):
    def respond(user, search):
        return sol_answer(lines=[("Name 3", "address", "high")])

    search = RecordingSearch()
    orch, _, _ = build(
        settings,
        respond,
        search=search,
        ror={"massachusetts institute of technology": MIT},
    )
    result, _ = await run(
        orch,
        options,
        name1="Massachusetts Institute of Technology",
        name2="Accounts Payable",
        name3="Hanscom Air Force Base",
        city="Cambridge",
        state="MA",
    )
    assert result.name2_enriched == "Accounts Payable"
    assert not result.name3_enriched
    assert not any("Accounts Payable" in q or "Hanscom" in q for q in search.queries)


# ── A department sitting in a street line ───────────────────────────────────


class StreetLineLLM(MockOpenAIClient):
    """The reader client, answering the address stage's street-line question
    from a table (``leftover text -> class``) and counting how often it was
    asked."""

    def __init__(self, table):
        self.table = {k.lower(): v for k, v in table.items()}
        self.asked: list[str] = []

    async def extract_json(self, system_prompt, user_prompt, **kwargs):
        if user_prompt.startswith("Classify this value from a street address field"):
            value = user_prompt.split('Value: "', 1)[1].split('"', 1)[0]
            self.asked.append(value)
            return {
                "classification": self.table.get(value.lower(), "STREET_ADDRESS"),
                "confidence": 0.95,
            }
        return await super().extract_json(system_prompt, user_prompt, **kwargs)


@pytest.mark.asyncio
async def test_department_in_a_street_line_is_moved_before_the_lookups(settings, options):
    """Only the address stage can tell that this Street 2 line is a
    department. It is put in the name block before the lanes run, so the
    department search looks it up on the organisation's site; the street line
    is asked about once and does not stay behind."""
    llm = StreetLineLLM({"Mass Spectrometry": "DEPARTMENT"})
    search = RecordingSearch()
    orch, sol_llm, _ = build(
        settings,
        never,
        search=search,
        llm=llm,
        ror={"massachusetts institute of technology": MIT},
    )
    result, _ = await run(
        orch,
        options,
        name1="Massachusetts Institute of Technology",
        street="77 Massachusetts Ave",
        street2="Mass Spectrometry",
        city="Cambridge",
        state="MA",
    )
    assert sol_llm.calls == []  # no record call for it
    assert result.name2_enriched == "Mass Spectrometry"
    assert "Mass Spectrometry site:mit.edu" in search.queries
    assert llm.asked == ["Mass Spectrometry"]  # once, not once per run
    streets = [
        result.street_cleaned,
        result.street_2_cleaned,
        result.street_3_cleaned,
    ]
    assert not any(s and "spectrometry" in s.lower() for s in streets)
    assert not result.name3_enriched  # not placed a second time


@pytest.mark.asyncio
async def test_street_department_move_can_be_left_at_the_end(monkeypatch, options):
    """Setting off: the previous order. The line still reaches Name 2, at the
    end of the record, and nothing looks it up."""
    monkeypatch.setenv("ENRICHMENT_RESOLVER", "sol")
    monkeypatch.setenv("ENRICHMENT_STREET_DEPT_EARLY", "false")
    settings = Settings()
    llm = StreetLineLLM({"Mass Spectrometry": "DEPARTMENT"})
    search = RecordingSearch()
    orch, _, _ = build(
        settings,
        never,
        search=search,
        llm=llm,
        ror={"massachusetts institute of technology": MIT},
    )
    result, _ = await run(
        orch,
        options,
        name1="Massachusetts Institute of Technology",
        street="77 Massachusetts Ave",
        street2="Mass Spectrometry",
        city="Cambridge",
        state="MA",
    )
    assert result.name2_enriched == "Mass Spectrometry"
    assert not any("Mass Spectrometry" in q for q in search.queries)
    assert llm.asked == ["Mass Spectrometry"]


@pytest.mark.asyncio
async def test_street_line_that_is_not_a_department_stays_a_street_line(settings, options):
    llm = StreetLineLLM({})  # everything is a street line
    orch, _, _ = build(
        settings,
        never,
        llm=llm,
        ror={"massachusetts institute of technology": MIT},
    )
    result, _ = await run(
        orch,
        options,
        name1="Massachusetts Institute of Technology",
        street="77 Massachusetts Ave",
        street2="Mass Spectrometry",
        city="Cambridge",
        state="MA",
    )
    assert not result.name2_enriched
    assert result.street_2_cleaned == "Mass Spectrometry"
    assert llm.asked == ["Mass Spectrometry"]


# ── Failure ─────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_failed_call_keeps_the_record_and_leaves_it_to_be_asked_again(settings, options):
    def respond(user, search):
        return RuntimeError("web search call failed: 503")

    orch, _, _ = build(settings, respond)
    result, summary = await run(
        orch,
        options,
        name1="Zenith Analytical Labs",
        city="Tampa",
        state="FL",
    )
    assert result.name1_enriched == "Zenith Analytical Labs"
    assert result.error is None
    assert result.resolver_call == "failed"
    assert result.enriched is False, "the next run must ask again"
    assert result.flag_for_review is True
    assert summary.sol_calls_failed == 1


@pytest.mark.asyncio
async def test_spend_limit_stops_live_calls(settings, options):
    def respond(user, search):
        return sol_answer(official_name="Whatever Inc", source_url="https://w.example")

    orch, llm, clients = build(settings, respond, budget_usd=0.01)
    clients["sol"].spent_usd = 0.02  # the limit was reached earlier
    result, _ = await run(orch, options, name1="Zenith Analytical Labs", city="Tampa")
    assert llm.calls == []
    assert result.resolver_call == "budget"
    assert result.enriched is False


# ── The previous design is untouched ────────────────────────────────────────


@pytest.mark.asyncio
async def test_legacy_resolver_never_builds_or_calls_the_record_call(monkeypatch, options):
    monkeypatch.setenv("ENRICHMENT_RESOLVER", "legacy")
    settings = Settings()
    resolver = make_sol(never)
    orch = Orchestrator(
        settings,
        mock_clients={
            "ror": TableROR(settings),
            "lei": TableLEI(settings),
            "search": RecordingSearch(),
            "page_fetcher": MockPageFetcher(),
            "llm": MockOpenAIClient(),
            "wikidata": MockWikidataClient(settings),
            "sol": resolver,
        },
    )
    result, summary = await run(orch, options, name1="Zenith Analytical Labs", city="Tampa")
    assert resolver._llm.calls == []
    assert summary.resolver == "legacy"
    assert result.resolver_call is None
