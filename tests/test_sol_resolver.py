"""The record call's own pieces: the locks, the overflow rule gate, the
prompt, the answer parser, the organisation store, and the department
search asked on the organisation's own site first."""

from __future__ import annotations

import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config import Settings
from enrichment.pipeline import locks
from enrichment.pipeline import sol_resolver as sol
from enrichment.web.grounded_resolver import build_site_query, run_grounded_resolver
from enrichment.output.overflow_check import (
    RULE_NOT_SPLIT,
    RULE_SPLIT,
    RULE_UNDECIDED,
    block_from_decisions,
    rule_gate,
    rule_verdict,
)
from tests.mocks.sol_mock import RecordingSearch, TableLEI, TableROR, make_sol, sol_answer


def test_trailing_article_is_put_back_in_reading_order():
    assert sol.article_first("Christ Hospital Microbiology Laboratory, the") == (
        "The Christ Hospital Microbiology Laboratory"
    )
    assert sol.article_first("Christ Hospital, The") == "The Christ Hospital"
    assert sol.article_first("The Christ Hospital") == "The Christ Hospital"
    assert sol.article_first("Smith, Kline & French") == "Smith, Kline & French"
    assert sol.article_first(None) == ""


from cache.evidence import BatchCache


# ── Locks ───────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "value",
    [
        "Accounts Payable",
        "Accounts Payable Department",
        "Account Payable",
        "Central Receiving",
        "Receiving",
        "Office of Purchasing",
        "Procurement Services",
    ],
)
def test_admin_desks_are_locked(value):
    assert locks.lock_reason("name2", value) == locks.LOCK_ADMIN_DESK
    assert value not in locks.open_lines({"name2": value}).values()


def test_dba_line_is_locked():
    assert locks.lock_reason("name2", "DBA Microsemi Lowell") == locks.LOCK_DBA


def test_registry_written_line_is_locked():
    result = {"_registry_name_fields": {"name2"}}
    assert locks.lock_reason("name2", "Department of Chemistry", result) == locks.LOCK_REGISTRY


@pytest.mark.parametrize(
    "value",
    [
        "Texas Heart Inst",
        "Hanscom Air Force Base",
        "Mass Spectrometry",
        "Bertozzi Lab Group X",
    ],
)
def test_ordinary_lines_are_open(value):
    assert locks.lock_reason("name2", value) is None


def test_name1_is_never_locked_as_an_admin_desk():
    """The desk rule is about the lines below Name 1."""
    assert locks.lock_reason("name1", "Accounts Payable") is None


@pytest.mark.parametrize(
    "value,expected",
    [
        ("Dept of Chemistry", True),
        ("Department of Genetics", True),
        ("School of Medicine", True),
        ("Chemistry Department", True),
        ("Materials Sciences Div", True),
        ("Institute for Memory Impairments", True),
        ("Texas Heart Inst", False),
        ("Hanscom Air Force Base", False),
        ("Mass Spectrometry", False),
    ],
)
def test_unit_lines_are_read_by_rule(value, expected):
    assert locks.reads_as_unit(value) is expected


def test_open_lines_excludes_locked_and_rule_read_lines():
    names = {
        "name1": "Stanford University",
        "name2": "Accounts Payable",
        "name3": "Dept of Chemistry",
        "name4": "Hanscom Air Force Base",
        "name5": None,
    }
    assert locks.open_lines(names) == {"name4": "Hanscom Air Force Base"}
    assert locks.locked_lines(names) == {"name2": locks.LOCK_ADMIN_DESK}


# ── The overflow rule gate ──────────────────────────────────────────────────


@pytest.mark.parametrize(
    "upper,lower,expected",
    [
        # The lower line cannot stand alone.
        ("Massachusetts Institute", "of Technology", RULE_SPLIT),
        ("Acme Biotech", "Inc.", RULE_SPLIT),
        ("Smith", "& Sons Ltd", RULE_SPLIT),
        ("Maier", "GmbH & Co. KG", RULE_SPLIT),
        # The lower line is plainly its own thing.
        ("Stanford University", "Dept of Genetics", RULE_NOT_SPLIT),
        ("MIT", "Chemistry Department", RULE_NOT_SPLIT),
        ("E.R. Squibb & Sons LLC", "Accounts Payable", RULE_NOT_SPLIT),
        ("Stanford University", "Attn: John Smith", RULE_NOT_SPLIT),
        ("Stanford University", "c/o Jane Doe", RULE_NOT_SPLIT),
        ("Stanford University", "orders@stanford.edu", RULE_NOT_SPLIT),
        ("Harris County Hosp District", "600 N Main St", RULE_NOT_SPLIT),
        ("Value Plastics Inc", "dba Nordson Medical", RULE_NOT_SPLIT),
        ("Stanford University", "Dr. Jane Whitfield", RULE_NOT_SPLIT),
        # The upper line is plainly complete.
        ("Neptune Benson, Inc.", "an Evoqua Company", RULE_NOT_SPLIT),
        # Same value twice, or a blank.
        ("Stanford University", "STANFORD  UNIVERSITY", RULE_NOT_SPLIT),
        ("Stanford University", "", RULE_NOT_SPLIT),
        # No rule can tell: the record call is asked.
        ("Adams Air", "HYDRAULICS INC", RULE_UNDECIDED),
        ("US Army", "Corps of Engineers", RULE_UNDECIDED),
        ("Baylor College of Medicine", "Texas Heart Inst", RULE_UNDECIDED),
        ("Novartis Inst for BioMedical", "Research Inc", RULE_UNDECIDED),
    ],
)
def test_rule_verdict(upper, lower, expected):
    assert rule_verdict(upper, lower) == expected


def test_rule_gate_reports_only_pairs_with_something_to_check():
    gate = rule_gate(
        {
            "name1": "Massachusetts Institute",
            "name2": "of Technology",
            "name3": "Dept of Chemistry",
            "name4": None,
            "name5": "Building 5",
        }
    )
    assert gate == {("name1", "name2"): RULE_SPLIT, ("name2", "name3"): RULE_NOT_SPLIT}


def test_block_from_decisions_chains_like_the_model_check_did():
    names = {
        "name1": "US Army",
        "name2": "Corps of",
        "name3": "Engineers",
        "name4": None,
        "name5": None,
    }
    block = block_from_decisions(names, {("name1", "name2"): True, ("name2", "name3"): True})
    assert block.is_overflow
    assert block.pairs == [("name1", "name2"), ("name2", "name3")]
    assert not block_from_decisions(names, {("name1", "name2"): False}).is_overflow


# ── The prompt ──────────────────────────────────────────────────────────────


def _view(**kw):
    base = dict(
        names={
            "name1": "Squibb Analytical LLC",
            "name2": "Accounts Payable",
            "name3": "Hanscom Air Force Base",
            "name4": None,
            "name5": None,
        },
        streets=["1 Main St"],
        postal_code="08540",
        city="Princeton",
        state="NJ",
        country="US",
        identify_organisation=True,
        judge={"name3": "Hanscom Air Force Base"},
        locked={"name2": "admin_desk"},
    )
    base.update(kw)
    return sol.RecordView(**base)


def test_prompt_offers_only_open_lines_and_shows_locked_ones_as_context():
    prompt = sol.build_user_prompt(_view())
    judged = prompt.split("Lines to judge:")[1].split("Settled by rules")[0]
    assert "- Name 3: Hanscom Air Force Base" in judged
    assert "Accounts Payable" not in judged
    assert "- Name 2: Accounts Payable" in prompt.split("Settled by rules")[1]


def test_prompt_is_stable_for_the_same_record():
    assert sol.build_user_prompt(_view()) == sol.build_user_prompt(_view())


def test_prompt_says_whether_to_search():
    assert "not identified by the registries" in sol.build_user_prompt(_view())
    known = sol.build_user_prompt(
        _view(
            identify_organisation=False,
            known_organisation="Squibb Analytical LLC",
            known_website="https://squibb.example",
        )
    )
    assert 'already identified as "Squibb Analytical LLC"' in known
    assert "Do not search for it" in known
    assert _view().search is True
    assert _view(identify_organisation=False).search is False
    assert _view(identify_organisation=False, find_affiliation=True).search is True


# ── The answer parser ───────────────────────────────────────────────────────


def test_parser_drops_judgements_of_lines_that_were_not_offered():
    """Rules first, enforced where the answer enters: a locked line cannot
    acquire a judgement whatever the model returned."""
    raw = sol_answer(
        official_name="Squibb Analytical LLC",
        source_url="https://squibb.example",
        lines=[
            ("Name 2", "care_of", "high"),
            ("Name 3", "address", "high"),
            ("Name 5", "noise", "high"),
        ],
    )
    answer = sol.parse_answer(raw, _view())
    assert set(answer.lines) == {"name3"}
    assert answer.lines["name3"].kind == sol.KIND_ADDRESS
    assert answer.lines["name3"].value == "Hanscom Air Force Base"
    assert answer.line_for_value("hanscom  AIR force base").slot == "name3"
    assert answer.line_for_value("Accounts Payable") is None


def test_parser_ignores_an_organisation_it_did_not_ask_for():
    raw = sol_answer(official_name="Somebody Else Inc", source_url="https://x.example")
    answer = sol.parse_answer(raw, _view(identify_organisation=False))
    assert answer.org is None


def test_parser_normalises_unknown_values():
    raw = sol_answer(lines=[("Name 3", "something new", "certain")])
    raw["name1_kind"] = "robot"
    answer = sol.parse_answer(raw, _view())
    assert answer.name1_kind == "unknown"
    assert answer.lines["name3"].kind == sol.KIND_UNKNOWN
    assert answer.lines["name3"].confidence == "low"


# ── The organisation store ──────────────────────────────────────────────────


def test_org_key_ignores_case_punctuation_and_spacing():
    a = sol.org_key("Adams Air & Hydraulics, Inc.", "Tampa", "FL", "US")
    b = sol.org_key("ADAMS AIR  HYDRAULICS INC", "tampa", "fl", "us")
    assert a == b
    assert a != sol.org_key("Adams Air", "Tampa", "FL", "US"), (
        "half of a split name is another key: it is not the organisation"
    )
    assert a != sol.org_key("Adams Air & Hydraulics, Inc.", "Orlando", "FL", "US")


def test_org_store_round_trip_on_disk(tmp_path):
    key = sol.org_key("Zenith Analytical Labs", "Tampa", "FL", "US")
    org = sol.SolOrg(
        official_name="Zenith Analytical Laboratories",
        website="https://zenith.example",
        source_url="https://zenith.example/about",
    )
    sol.SolOrgStore(tmp_path).put(key, org)
    again = sol.SolOrgStore(tmp_path).get(key)  # a new process
    assert again is not None and again.from_store
    assert again.official_name == "Zenith Analytical Laboratories"
    assert sol.SolOrgStore(tmp_path).get(sol.org_key("Other", "Tampa", "FL", "US")) is None


def test_org_store_entry_expires_and_is_replaced(tmp_path):
    key = sol.org_key("Zenith Analytical Labs", "Tampa", "FL", "US")
    old = (date.today() - timedelta(days=400)).isoformat()
    store = sol.SolOrgStore(tmp_path, ttl_days=270)
    store.put(key, sol.SolOrg(official_name="Old Name Inc", asked_on=old))
    assert sol.SolOrgStore(tmp_path, ttl_days=270).get(key) is None, "expired: ask again"
    assert sol.SolOrgStore(tmp_path, ttl_days=0).get(key) is not None, "0 = never expires"
    store.put(key, sol.SolOrg(official_name="New Name Inc"))
    assert sol.SolOrgStore(tmp_path, ttl_days=270).get(key).official_name == "New Name Inc"


def test_frozen_org_store_reads_and_never_writes(tmp_path):
    key = sol.org_key("Zenith Analytical Labs", "Tampa", "FL", "US")
    frozen = sol.SolOrgStore(tmp_path, replay_only=True)
    frozen.put(key, sol.SolOrg(official_name="Zenith Analytical Laboratories"))
    assert not list(tmp_path.iterdir())
    assert frozen.get(key) is None


def test_org_store_remembers_an_organisation_nobody_could_identify(tmp_path):
    """So its other records do not each pay for the same fruitless search."""
    sol.SolOrgStore(tmp_path).put("a|b|c|d", sol.SolOrg())
    again = sol.SolOrgStore(tmp_path).get("a|b|c|d")
    assert again is not None and again.empty and again.from_store


# ── The call itself ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_search_is_off_unless_the_organisation_or_an_employer_is_wanted():
    resolver = make_sol(lambda user, search: sol_answer())
    await resolver.ask(_view(identify_organisation=False))
    await resolver.ask(_view(identify_organisation=True))
    plain, searching = resolver._llm.calls
    assert plain["search"] is False and plain["limits"].max_searches == 0
    assert searching["search"] is True
    assert (searching["limits"].max_searches, searching["limits"].max_opens) == (2, 2)
    assert resolver.counts["plain_calls"] == 1 and resolver.counts["search_calls"] == 1


@pytest.mark.asyncio
async def test_a_failing_call_is_reported_and_never_raised():
    resolver = make_sol(lambda user, search: RuntimeError("503"))
    answer = await resolver.ask(_view())
    assert answer.status == sol.FAILED and not answer.ok
    assert resolver.counts["failed"] == 1


# ── Department search: the organisation's own site first ────────────────────


def test_site_query():
    assert build_site_query("Dept of Chemistry", "stanford.edu") == (
        "Department of Chemistry site:stanford.edu"
    )
    assert build_site_query("Dept of Chemistry", None) is None
    assert build_site_query(None, "stanford.edu") is None


class _Pages:
    """Every URL loads, and says what the test put behind it."""

    def __init__(self, pages):
        self.pages = pages

    async def fetch_page_content(self, url):
        from tests.mocks.sol_mock import page

        text = self.pages.get(url)
        return page(url, text, title=text) if text else None


class _Reader:
    """The lane's reader: returns the first page title as the department."""

    def __init__(self):
        self.prompts = []

    async def extract_json(self, system, user, **kwargs):
        self.prompts.append(user)
        title = user.split("page title tag: ")[1].splitlines()[0]
        return {
            "name1_canonical": None,
            "name2_canonical": title,
            "name2_kind": "department",
            "per_field_confidence": {"name2": "high"},
            "evidence_index": {"name2": 0},
            "reasoning": "",
        }


async def _dept(search, pages, *, prefer_domain):
    settings = Settings()
    return await run_grounded_resolver(
        "R1",
        name1="Stanford University",
        name2="Dept of Chemistry",
        street=None,
        city="Stanford",
        state="CA",
        country="US",
        country_code="US",
        routing_type="research_institution",
        domain=prefer_domain,
        search_client=search,
        page_fetcher=_Pages(pages),
        llm_client=_Reader(),
        ror_client=TableROR(settings),
        lei_client=TableLEI(settings),
        cache=BatchCache(),
        settings=settings,
        prefer_domain=prefer_domain,
    )


@pytest.mark.asyncio
async def test_department_is_searched_on_the_organisations_own_site_first():
    search = RecordingSearch(
        {
            "site:stanford.edu": [
                {"url": "https://chemistry.stanford.edu/", "title": "Department of Chemistry"},
                # A result the engine returned for the site query but that is not on the site.
                {
                    "url": "https://elsewhere.example/chem",
                    "title": "Chemistry Department Elsewhere",
                },
            ],
        }
    )
    result = await _dept(
        search,
        {
            "https://chemistry.stanford.edu/": "Department of Chemistry",
            "https://elsewhere.example/chem": "Chemistry Department Elsewhere",
        },
        prefer_domain="stanford.edu",
    )
    assert search.queries == ["Department of Chemistry site:stanford.edu"], (
        "one search, on the site"
    )
    assert [e.url for e in result.evidence] == ["https://chemistry.stanford.edu/"]
    assert result.query == "Department of Chemistry site:stanford.edu"
    assert result.name2 is not None and result.name2.value == "Department of Chemistry"


@pytest.mark.asyncio
async def test_open_search_runs_when_the_site_has_nothing():
    """A unit with its own website is still found."""
    search = RecordingSearch(
        {
            '"Stanford University"': [
                {"url": "https://texasheart.example/", "title": "Department of Chemistry"},
            ],
        }
    )
    result = await _dept(
        search,
        {
            "https://texasheart.example/": "Department of Chemistry",
        },
        prefer_domain="stanford.edu",
    )
    assert search.queries[0] == "Department of Chemistry site:stanford.edu"
    assert search.queries[1].startswith('"Stanford University"')
    assert len(search.queries) == 2
    assert not result.degraded


@pytest.mark.asyncio
async def test_without_a_domain_the_search_is_exactly_the_open_one():
    search = RecordingSearch(
        {
            '"Stanford University"': [
                {"url": "https://a.example/", "title": "Department of Chemistry"}
            ],
        }
    )
    await _dept(search, {"https://a.example/": "Department of Chemistry"}, prefer_domain=None)
    assert len(search.queries) == 1
    assert "site:" not in search.queries[0]
