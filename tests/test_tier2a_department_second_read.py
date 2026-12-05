"""Contact lookup, Name 2 empty: when the page read returns a lab or centre,
the same page is read once more for the person's department."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config import Settings
from enrichment.web.tier2a_contact import run_tier2a
from clients.search.base import SearchResult
from clients.search.page_fetcher import PageContent
from cache.evidence import BatchCache

CENTER = "Donna and Benjamin M. Rosen Bioengineering Center"
DIVISION = "Division of Chemistry and Chemical Engineering"
URL = "https://www.example-tech.edu/people/frances-arnold"


class OneResultSearch:
    def __init__(self):
        self.queries: list[str] = []

    async def search(self, query, num_results=5, *, country=None):
        self.queries.append(query)
        return [
            SearchResult(
                title="Frances Arnold | Example Tech",
                url=URL,
                snippet="Frances Arnold, Director of the Rosen Bioengineering Center",
            )
        ]


class OnePage:
    def __init__(self, body):
        self.body = body

    async def fetch_page_content(self, url):
        return PageContent(
            url=url,
            url_path="/people/frances-arnold",
            page_title="Frances Arnold",
            h1="Frances Arnold",
            breadcrumb="People",
            body_text=self.body,
        )


class ScriptedReader:
    """First read: the centre. Second read: whatever the test supplies."""

    def __init__(self, department):
        self.department = department
        self.prompts: list[str] = []

    async def extract_json(self, system_prompt, user_prompt, **kwargs):
        self.prompts.append(user_prompt)
        if user_prompt.startswith("Find the department of:"):
            return {"department": self.department, "confidence": "high", "reasoning": ""}
        return {
            "person_found": True,
            "official_dept": CENTER,
            "official_group": None,
            "title": "Professor",
            "name2_match": "unknown",
            "name2_match_score": 0,
            "confidence": "high",
            "reasoning": "",
        }


async def lookup(reader, body, settings=None):
    search = OneResultSearch()
    result = await run_tier2a(
        record_id="T2A_DEPT",
        contact="Frances Arnold",
        institution="Example Institute of Technology",
        domain="example-tech.edu",
        name2=None,
        name3=None,
        search_client=search,
        page_fetcher=OnePage(body),
        llm_client=reader,
        cache=BatchCache(),
        settings=settings or Settings(),
    )
    return result, search


@pytest.mark.asyncio
async def test_centre_is_followed_by_a_read_for_the_department():
    reader = ScriptedReader(DIVISION)
    result, search = await lookup(
        reader,
        f"Frances Arnold directs the {CENTER}. She is a professor in the {DIVISION}.",
    )
    assert result.success is True
    assert result.name2_enriched == DIVISION
    assert result.source_url == URL
    assert len(reader.prompts) == 2  # one extra read
    assert len(search.queries) == 1  # and no extra search


@pytest.mark.asyncio
async def test_department_not_written_on_the_page_is_not_used():
    """The model may know the department; the page has to state it."""
    reader = ScriptedReader(DIVISION)
    result, _ = await lookup(reader, f"Frances Arnold directs the {CENTER}.")
    assert result.name2_enriched == CENTER  # the first answer, as before


@pytest.mark.asyncio
async def test_second_read_that_names_another_centre_is_not_used():
    reader = ScriptedReader("Resnick Sustainability Center")
    result, _ = await lookup(
        reader,
        f"Frances Arnold directs the {CENTER} and the Resnick Sustainability Center.",
    )
    assert result.name2_enriched == CENTER


@pytest.mark.asyncio
async def test_second_read_can_be_switched_off(monkeypatch):
    monkeypatch.setenv("CONTACT_DEPT_SECOND_READ", "false")
    reader = ScriptedReader(DIVISION)
    result, _ = await lookup(
        reader,
        f"She is a professor in the {DIVISION}.",
        settings=Settings(),
    )
    assert result.name2_enriched == CENTER
    assert len(reader.prompts) == 1
