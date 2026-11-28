"""Pilot: the registry-then-Sol design against the current design, same guards.

A standalone experiment. It changes no pipeline file. It runs the existing
orchestrator with ONE step swapped, so every rule around that step is the
pipeline's own code:

* preprocessing, ROR, GLEIF, Wikidata, the name gate, the cross-source gate,
  the registry location check, the region refusal, the domain guards and
  ``finalise`` run unchanged;
* the main-model lanes (company canonical, Tier 2, Tier 2A, lab resolver,
  person affiliation, page read, Tier 3) and SerpAPI are switched off;
* a record whose Name 1 the registries left unresolved gets ONE Sol call with
  web search (the VAT search client, with its cache and cost table);
* Sol's answer is checked in code: the pages it cites are fetched here, and
  the name must be written on one of them;
* the checked answer is then handed to the pipeline's own
  ``run_grounded_resolver`` in place of its SERP evidence and its model reply,
  so the address guard, the containment guard, the identity verdict and the
  ROR / GLEIF re-verification are the existing ones, and
  ``Orchestrator._apply_grounded`` writes the result through the name gate.

Department lines (Name 2 to Name 5) get a second Sol call with the WHOLE
record (every name line, the street lines, postal code, e-mail) and the
organisation already resolved. Sol classifies the line and gives the unit's
name and web page; the pipeline's own department lane (``_dept_fallthrough``),
its name gate, its registry anchor test and its department-domain probe then
check and write them. Addresses and casing stay with the current code.

Usage::

    # the new design, live (Sol calls are billed; registry calls are free)
    python tools/pilot_sol_resolver.py run testall100_CLEAN_INPUT.xlsx \
        --json logs/pilot/new.json --max-usd 15

    # compare with an existing run of the current design
    python tools/pilot_sol_resolver.py compare \
        --old logs/new_run.json --new logs/pilot/new.json \
        --reference testall100_SOLVED_REFERENCE_v1.xlsx \
        --out logs/pilot/compare.txt
"""

from __future__ import annotations

import argparse
import asyncio
import contextvars
import json
import logging
import os
import re
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

logger = logging.getLogger("pilot.sol")

PROMPT_VERSION = "pilot-sol-resolver-v3"
PILOT_RULES_VERSION = "v10"
#: Pages of Sol's answer fetched here to check it (the grounded lane's budget).
MAX_VERIFY_FETCHES = 3
#: Characters kept of a page fetched to check Sol's answer. The pipeline's own
#: page budget (3,000) cuts a page off before its footer, which is where a
#: legal name is usually written; VAT reads pages at this size for that reason.
VERIFY_PAGE_CHARS = 200_000
#: Characters of page text kept either side of the name, as the evidence line.
NAME_WINDOW = 120
#: What one live Sol call is assumed to cost while it is in flight, so calls
#: running at the same time cannot overshoot the spend limit together.
RESERVE_PER_CALL_USD = 0.15

SYSTEM_PROMPT = """\
You identify the organisation named in one customer master data record.

Search the web and answer for the ORGANISATION in the record's "Name 1" at the
record's location. Every answer you give is checked afterwards against the
ROR and GLEIF registries and against the organisation's website, so give your
best answer with an honest confidence instead of withholding it.

1. Answer for the entity the record names. Never replace it with its parent
   company, a subsidiary, a successor or a similarly named organisation. When
   the record names a site, plant, office or unit you cannot pin down, answer
   for the organisation that operates it and set confidence to low.
2. "official_name": the organisation's name exactly as it writes it on its own
   website (page title, main heading or footer), copied character for
   character from the page you opened.
3. "registry_name": the organisation's full formal name as a registry would
   list it, spelled out with no abbreviations or acronyms ("National
   Aeronautics and Space Administration", not "NASA"; "Bio-Rad Laboratories,
   Inc.", not "Bio-Rad"). Your own knowledge is enough for this field.
4. "ror_id": the organisation's ROR identifier (https://ror.org/...) when it
   is a university, research institute, hospital or government body and you
   know or find it. "lei": its 20-character Legal Entity Identifier when it is
   a company and you know or find it. Never invent an identifier; null when
   you are not sure of it.
5. "website": the organisation's own homepage. Never a directory, a social
   network, a marketplace, a news article or Wikipedia.
6. "source_url": the page you opened on which "official_name" is written.
7. Return null for every field only when the record names a person or nothing
   identifies an organisation. Otherwise fill what you can and leave the rest
   null.
8. "confidence" is high, medium or low. "reasoning" is one short sentence.

Answer with the JSON object only.
"""

#: The same question with the organisation's standing today added. This is
#: the prompt the design would use from the start; in the pilot it is asked
#: only where the first answer's name was refused, so answers already recorded
#: under SYSTEM_PROMPT stay valid.
SYSTEM_PROMPT_STATUS = SYSTEM_PROMPT.replace("\nAnswer with the JSON object only.\n", """\
9. "relation": what has become of the organisation the record names.
   "same": it still operates under the record's name (a new owner alone, with
   the name still in use, is "same"). "renamed": the same organisation now
   uses another name. "acquired_or_merged": it was taken over by or merged
   into another organisation and now operates under that organisation's name
   or brand. "closed": it has ceased operating and nothing replaced it.
   "unknown" when you cannot tell.
10. "current_name": only for "renamed" and "acquired_or_merged": the name in
   use today, copied character for character from the page you opened, and
   "current_name_url": that page. Null for every other relation.

Answer with the JSON object only.
""")
assert SYSTEM_PROMPT_STATUS != SYSTEM_PROMPT

RELATIONS = ("same", "renamed", "acquired_or_merged", "closed", "unknown")
#: The relations that raise the flag, and how the flag words them.
SUPERSEDING = {"renamed": "renamed", "acquired_or_merged": "acquired or merged"}

USER_PROMPT_TEMPLATE = """\
Name 1: {name1}
City: {city}
State/region: {state}
Country: {country}
"""

DEPT_SYSTEM_PROMPT = """\
You classify ONE further name line of a customer master data record and, when
it names a unit of the organisation, give that unit's proper name.

You are given the whole record (every name line, the address, the e-mail), the
organisation the record belongs to, and the line to judge. Name fields are 40
characters wide, so a long name is often cut and continued on the next line.
Search the web. Every answer is checked afterwards in code.

1. "kind" says what the line is:
   - "continuation_of_name1": the rest of an organisation name that was cut at
     the field width (Name 1 plus this line read as one name);
   - "department": a department, institute, school, lab, division, clinic or
     site that belongs to the organisation;
   - "sub_entity": a separately established body with its own identity that
     sits under or beside the organisation (a hospital of a university, a
     national lab's centre, a subsidiary company);
   - "other_organisation": an organisation that is not part of the one in
     Name 1 at all;
   - "alias_of_name1": another name for the same organisation;
   - "person": a person's name; "care_of": a c/o or attention line;
   - "address": a building, room, street or mail-stop; "noise": nothing usable.
2. "canonical_name": only for department and sub_entity. The unit's name
   exactly as the organisation writes it on its own website, copied character
   for character from the page you opened. Keep the unit the line names: do
   not replace it with its parent unit or a different unit. Null for every
   other kind, and null when you cannot find the unit.
3. "department_url": the unit's own page or site on the organisation's web
   presence. Null when it has none or you are not sure.
4. "source_url": the page you opened on which "canonical_name" is written.
5. "confidence" is high, medium or low. "reasoning" is one short sentence.

Answer with the JSON object only.
"""

DEPT_USER_PROMPT_TEMPLATE = """\
Organisation (resolved): {organisation}
Organisation website: {website}

The record:
Name 1: {name1}
Name 2: {name2}
Name 3: {name3}
Name 4: {name4}
Name 5: {name5}
Street: {street}
Postal code: {zip}
City: {city}
State/region: {state}
Country: {country}
E-mail: {email}

The line to judge ({slot}): {value}
"""

SPELL_SYSTEM_PROMPT = """\
You repair cut-off words in the name lines of a customer master data record.
Name fields are narrow, so a word is often cut at the field width
("Crystallograph", "Laborat") or left as a clipped stub ("Serv").

For each numbered line, return the same line with every such word written out
in full. Change nothing else:
- same words, same order, same number of words, same punctuation and case;
- do not add, remove, translate, reorder or replace a word;
- a word that is already complete, an acronym, a code, a number or a proper
  name stays exactly as it is;
- when you are not sure what the full word is, leave it as it is.

Answer with the JSON object only: "lines" holds one string per input line, in
the same order.
"""

SPELL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {"lines": {"type": "array", "items": {"type": "string"}}},
    "required": ["lines"],
}

#: Width of a name field in the source system. A supplied line this long (or
#: one short of it) was probably cut, so its last word is worth asking about.
#: A completed line may be longer: the current design ships those as well.
NAME_FIELD_WIDTH = 40


def _cut_word_completion(old: str, new: str) -> bool:
    """True when *new* is *old* with one or more cut-off words completed and
    nothing else changed: same number of words, same order, and every changed
    word is the old word plus more letters."""
    a, b = str(old or "").split(), str(new or "").split()
    if not a or len(a) != len(b):
        return False
    changed = False
    for o, n in zip(a, b):
        if o == n:
            continue
        stub = o[:-1] if o.endswith(".") else o
        if not (stub.isalpha() and n.isalpha() and len(stub) >= 3 and len(n) > len(stub)
                and n.casefold().startswith(stub.casefold())):
            return False
        changed = True
    return changed


UNIT_SYSTEM_PROMPT = """\
You judge ONE name from a customer master data record. An organisation has
been proposed as the one it belongs to.

Say what the name is on its own:
- "unit_only": purely a department, laboratory, ward, desk or other internal
  unit. It is not a company or institution in its own right, and nobody could
  tell which organisation is meant from the name alone ("Lab ER STATLAB",
  "Pathology Dept", "Central Receiving").
- "standalone_organisation": a company, institution or other body with its
  own identity, including a subsidiary, a hospital, a school or a brand that
  is known by this name.
- "unclear": you cannot tell.

"confidence" is high, medium or low. "reasoning" is one short sentence.
Answer with the JSON object only.
"""

UNIT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "kind": {"type": "string", "enum": ["unit_only", "standalone_organisation", "unclear"]},
        "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
        "reasoning": {"type": "string"},
    },
    "required": ["kind", "confidence", "reasoning"],
}

DEPT_KINDS = ("continuation_of_name1", "department", "sub_entity", "other_organisation",
              "alias_of_name1", "person", "care_of", "address", "noise")
#: Sol's kinds in the grounded lane's vocabulary. The kinds the lane has no
#: word for are left exactly as found ("person" is the lane's word for that)
#: and reported by the pilot instead of acted on.
_LANE_KIND = {"department": "department", "sub_entity": "sub_entity",
              "alias_of_name1": "alias_of_name1", "noise": "noise"}

DEPT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "kind": {"type": "string", "enum": list(DEPT_KINDS)},
        "canonical_name": {"type": ["string", "null"]},
        "department_url": {"type": ["string", "null"]},
        "source_url": {"type": ["string", "null"]},
        "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
        "reasoning": {"type": "string"},
    },
    "required": ["kind", "canonical_name", "department_url", "source_url", "confidence", "reasoning"],
}

SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "official_name": {"type": ["string", "null"]},
        "registry_name": {"type": ["string", "null"]},
        "ror_id": {"type": ["string", "null"]},
        "lei": {"type": ["string", "null"]},
        "website": {"type": ["string", "null"]},
        "source_url": {"type": ["string", "null"]},
        "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
        "reasoning": {"type": "string"},
    },
    "required": ["official_name", "registry_name", "ror_id", "lei", "website", "source_url", "confidence", "reasoning"],
}

SCHEMA_STATUS: dict[str, Any] = {
    **SCHEMA,
    "properties": {
        **SCHEMA["properties"],
        "relation": {"type": "string", "enum": list(RELATIONS)},
        "current_name": {"type": ["string", "null"]},
        "current_name_url": {"type": ["string", "null"]},
    },
    "required": [*SCHEMA["required"], "relation", "current_name", "current_name_url"],
}


# ---------------------------------------------------------------------------
# One Sol call per distinct organisation
# ---------------------------------------------------------------------------

@dataclass
class SolAnswer:
    """What Sol said about one organisation, and what the code check found."""

    name1: str
    official_name: str | None = None
    registry_name: str | None = None
    ror_id: str | None = None
    lei: str | None = None
    website: str | None = None
    source_url: str | None = None
    confidence: str = "low"
    reasoning: str = ""
    #: ``answered`` | ``no_answer`` | ``budget`` | ``frozen_miss`` | ``error``
    status: str = "answered"
    error: str | None = None
    from_cache: bool = False
    usd: float = 0.0
    usage: dict[str, Any] = field(default_factory=dict)


def _clean(value: Any) -> str | None:
    text = str(value).strip() if value is not None else ""
    return text if text and text.lower() not in {"null", "none", "n/a", "unknown"} else None


def _org_key(name1: str | None, city: str | None, state: str | None, country: str | None) -> tuple[str, ...]:
    fold = lambda v: " ".join(str(v or "").casefold().split())  # noqa: E731
    return (fold(name1), fold(city), fold(state), fold(country))


class SolResolver:
    """Sol with web search, once per distinct (name, city, state, country)."""

    def __init__(self, llm: Any, meter: Any, *, model: str, effort: str = "medium",
                 max_searches: int = 2, max_opens: int = 2, max_output_tokens: int = 1500) -> None:
        from vat.llm_cache import SearchLimits

        self._llm = llm
        self.meter = meter
        self._effort = effort
        self._limits = SearchLimits(
            max_searches=max_searches, max_opens=max_opens,
            max_output_tokens=max_output_tokens, schema=SCHEMA,
            cache_key="enrichment_pilot_sol_resolver",
            # Named explicitly: the pipeline's own deployment may be another model.
            model=model,
        )
        self._dept_limits = SearchLimits(
            max_searches=max_searches, max_opens=max_opens,
            max_output_tokens=max_output_tokens, schema=DEPT_SCHEMA,
            cache_key="enrichment_pilot_sol_department", model=model,
        )
        self._status_limits = SearchLimits(
            max_searches=max_searches, max_opens=max_opens,
            max_output_tokens=max_output_tokens, schema=SCHEMA_STATUS,
            cache_key="enrichment_pilot_sol_resolver_status", model=model,
        )
        self._spell_limits = SearchLimits(
            max_searches=0, max_opens=0, max_output_tokens=max_output_tokens, schema=SPELL_SCHEMA,
            cache_key="enrichment_pilot_sol_spelling", model=model,
        )
        self._unit_limits = SearchLimits(
            max_searches=0, max_opens=0, max_output_tokens=max_output_tokens, schema=UNIT_SCHEMA,
            cache_key="enrichment_pilot_sol_unit_only", model=model,
        )
        self._spell_answers: dict[str, asyncio.Future] = {}
        self.spell_calls: list[dict[str, Any]] = []
        self._answers: dict[tuple[str, ...], asyncio.Future] = {}
        self._dept_answers: dict[str, asyncio.Future] = {}
        self._status_answers: dict[tuple[str, ...], asyncio.Future] = {}
        self.status_calls: list[dict[str, Any]] = []
        #: ``async (url) -> (page, how)`` for the pages Sol cites; set by `install`.
        self.verify_fetch: Any = None
        self._in_flight = 0
        self.calls: list[dict[str, Any]] = []
        self.dept_calls: list[dict[str, Any]] = []

    async def ask_dept(self, user: str) -> dict[str, Any]:
        """One department judgement per distinct prompt (record + line)."""
        pending = self._dept_answers.get(user)
        if pending is None:
            pending = asyncio.ensure_future(self._ask_dept(user))
            self._dept_answers[user] = pending
        return await pending

    async def _ask_dept(self, user: str) -> dict[str, Any]:
        from llm.openai_client import LLMUnavailableFrozen
        from vat.llm_cache import MalformedOutput

        out: dict[str, Any] = {"status": "answered", "from_cache": False, "usd": 0.0, "user_head": user[-160:]}
        key = self._llm._search_key(DEPT_SYSTEM_PROMPT, user, self._effort, self._dept_limits)
        recorded = self._llm._store.get(key)
        cached = isinstance(recorded, dict) and "response" in recorded
        if not cached and self.meter.spent + self._in_flight * RESERVE_PER_CALL_USD >= self.meter.budget:
            out["status"] = "budget"
            self.dept_calls.append(out)
            return out
        if not cached:
            self._in_flight += 1
        try:
            got = await self._llm.search(
                DEPT_SYSTEM_PROMPT, user, reasoning_effort=self._effort, limits=self._dept_limits)
        except LLMUnavailableFrozen:
            out["status"] = "frozen_miss"
            self.dept_calls.append(out)
            return out
        except MalformedOutput as exc:
            out.update(status="error", error=str(exc)[:200])
            out["usd"] = round(self.meter.add(self.meter.counts(exc.usage, label="search_1")), 6)
            self.dept_calls.append(out)
            return out
        except Exception as exc:  # noqa: BLE001
            out.update(status="error", error=f"{type(exc).__name__}: {str(exc)[:200]}")
            self.dept_calls.append(out)
            return out
        finally:
            if not cached:
                self._in_flight -= 1
        counts = self.meter.counts(got.usage, label="search_1", cache_hit=got.from_cache)
        cost = self.meter.cost(counts)
        if not got.from_cache:
            self.meter.spent += cost
        kind = str(got.response.get("kind") or "noise")
        out.update(
            from_cache=got.from_cache, usd=round(cost, 6),
            kind=kind if kind in DEPT_KINDS else "noise",
            canonical_name=_clean(got.response.get("canonical_name")),
            department_url=_clean(got.response.get("department_url")),
            source_url=_clean(got.response.get("source_url")),
            confidence=str(got.response.get("confidence") or "low").lower(),
            reasoning=str(got.response.get("reasoning") or ""),
        )
        self.dept_calls.append(out)
        return out

    async def ask_unit_only(self, name: str, organisation: str, city: str | None) -> dict[str, Any]:
        """Is *name* purely a unit, or an organisation in its own right? A
        plain call, no web search. Recorded with the spelling calls."""
        user = f"Name: {name}\nCity: {city or 'not recorded'}\nProposed organisation: {organisation}\n"
        pending = self._spell_answers.get("unit|" + user)
        if pending is None:
            pending = asyncio.ensure_future(self._ask_plain(UNIT_SYSTEM_PROMPT, user, self._unit_limits))
            self._spell_answers["unit|" + user] = pending
        got = await pending
        return {**got, "kind": str((got.get("response") or {}).get("kind") or "unclear"),
                "confidence": str((got.get("response") or {}).get("confidence") or "low").lower(),
                "reasoning": str((got.get("response") or {}).get("reasoning") or "")}

    async def _ask_plain(self, system: str, user: str, limits: Any) -> dict[str, Any]:
        from llm.openai_client import LLMUnavailableFrozen
        from vat.llm_cache import MalformedOutput

        out: dict[str, Any] = {"status": "answered", "from_cache": False, "usd": 0.0, "user_head": user[-160:]}
        key = self._llm._search_key(system, user, self._effort, limits)
        recorded = self._llm._store.get(key)
        cached = isinstance(recorded, dict) and "response" in recorded
        if not cached and self.meter.spent + self._in_flight * RESERVE_PER_CALL_USD >= self.meter.budget:
            out["status"] = "budget"
            self.spell_calls.append(out)
            return out
        if not cached:
            self._in_flight += 1
        try:
            got = await self._llm.search(system, user, reasoning_effort=self._effort, limits=limits)
        except LLMUnavailableFrozen:
            out["status"] = "frozen_miss"
            self.spell_calls.append(out)
            return out
        except MalformedOutput as exc:
            out.update(status="error", error=str(exc)[:200])
            out["usd"] = round(self.meter.add(self.meter.counts(exc.usage, label="search_1")), 6)
            self.spell_calls.append(out)
            return out
        except Exception as exc:  # noqa: BLE001
            out.update(status="error", error=f"{type(exc).__name__}: {str(exc)[:200]}")
            self.spell_calls.append(out)
            return out
        finally:
            if not cached:
                self._in_flight -= 1
        counts = self.meter.counts(got.usage, label="search_1", cache_hit=got.from_cache)
        cost = self.meter.cost(counts)
        if not got.from_cache:
            self.meter.spent += cost
        out.update(from_cache=got.from_cache, usd=round(cost, 6), usage=dict(got.usage), response=dict(got.response))
        self.spell_calls.append(out)
        return out

    async def ask_spelling(self, organisation: str, lines: list[str]) -> dict[str, Any]:
        """The lines with their cut-off words written out, once per distinct
        prompt. A plain call: no web search."""
        user = f"Organisation: {organisation or 'not known'}\n\nLines:\n" + "\n".join(
            f"{i}. {line}" for i, line in enumerate(lines, start=1)) + "\n"
        pending = self._spell_answers.get(user)
        if pending is None:
            pending = asyncio.ensure_future(self._ask_spelling(user, len(lines)))
            self._spell_answers[user] = pending
        return await pending

    async def _ask_spelling(self, user: str, count: int) -> dict[str, Any]:
        from llm.openai_client import LLMUnavailableFrozen
        from vat.llm_cache import MalformedOutput

        out: dict[str, Any] = {"status": "answered", "from_cache": False, "usd": 0.0, "user_head": user[-160:]}
        key = self._llm._search_key(SPELL_SYSTEM_PROMPT, user, self._effort, self._spell_limits)
        recorded = self._llm._store.get(key)
        cached = isinstance(recorded, dict) and "response" in recorded
        if not cached and self.meter.spent + self._in_flight * RESERVE_PER_CALL_USD >= self.meter.budget:
            out["status"] = "budget"
            self.spell_calls.append(out)
            return out
        if not cached:
            self._in_flight += 1
        try:
            got = await self._llm.search(
                SPELL_SYSTEM_PROMPT, user, reasoning_effort=self._effort, limits=self._spell_limits)
        except LLMUnavailableFrozen:
            out["status"] = "frozen_miss"
            self.spell_calls.append(out)
            return out
        except MalformedOutput as exc:
            out.update(status="error", error=str(exc)[:200])
            out["usd"] = round(self.meter.add(self.meter.counts(exc.usage, label="search_1")), 6)
            self.spell_calls.append(out)
            return out
        except Exception as exc:  # noqa: BLE001
            out.update(status="error", error=f"{type(exc).__name__}: {str(exc)[:200]}")
            self.spell_calls.append(out)
            return out
        finally:
            if not cached:
                self._in_flight -= 1
        counts = self.meter.counts(got.usage, label="search_1", cache_hit=got.from_cache)
        cost = self.meter.cost(counts)
        if not got.from_cache:
            self.meter.spent += cost
        lines = got.response.get("lines")
        lines = [str(x) for x in lines] if isinstance(lines, list) else []
        out.update(from_cache=got.from_cache, usd=round(cost, 6), usage=dict(got.usage),
                   lines=lines if len(lines) == count else [])
        self.spell_calls.append(out)
        return out

    async def ask_status(self, name1: str, city: str | None, state: str | None, country: str | None) -> dict[str, Any]:
        """What has become of the organisation (renamed, acquired, ...), once
        per distinct organisation."""
        key = _org_key(name1, city, state, country)
        pending = self._status_answers.get(key)
        if pending is None:
            pending = asyncio.ensure_future(self._ask_status(name1, city, state, country))
            self._status_answers[key] = pending
        return await pending

    async def _ask_status(self, name1: str, city: str | None, state: str | None, country: str | None) -> dict[str, Any]:
        from llm.openai_client import LLMUnavailableFrozen
        from vat.llm_cache import MalformedOutput

        out: dict[str, Any] = {"status": "answered", "from_cache": False, "usd": 0.0, "name1": name1}
        user = USER_PROMPT_TEMPLATE.format(
            name1=name1, city=city or "not recorded",
            state=state or "not recorded", country=country or "not recorded")
        key = self._llm._search_key(SYSTEM_PROMPT_STATUS, user, self._effort, self._status_limits)
        recorded = self._llm._store.get(key)
        cached = isinstance(recorded, dict) and "response" in recorded
        if not cached and self.meter.spent + self._in_flight * RESERVE_PER_CALL_USD >= self.meter.budget:
            out["status"] = "budget"
            self.status_calls.append(out)
            return out
        if not cached:
            self._in_flight += 1
        try:
            got = await self._llm.search(
                SYSTEM_PROMPT_STATUS, user, reasoning_effort=self._effort, limits=self._status_limits)
        except LLMUnavailableFrozen:
            out["status"] = "frozen_miss"
            self.status_calls.append(out)
            return out
        except MalformedOutput as exc:
            out.update(status="error", error=str(exc)[:200])
            out["usd"] = round(self.meter.add(self.meter.counts(exc.usage, label="search_1")), 6)
            self.status_calls.append(out)
            return out
        except Exception as exc:  # noqa: BLE001
            out.update(status="error", error=f"{type(exc).__name__}: {str(exc)[:200]}")
            self.status_calls.append(out)
            return out
        finally:
            if not cached:
                self._in_flight -= 1
        counts = self.meter.counts(got.usage, label="search_1", cache_hit=got.from_cache)
        cost = self.meter.cost(counts)
        if not got.from_cache:
            self.meter.spent += cost
        relation = str(got.response.get("relation") or "unknown")
        out.update(
            from_cache=got.from_cache, usd=round(cost, 6), usage=dict(got.usage),
            relation=relation if relation in RELATIONS else "unknown",
            current_name=_clean(got.response.get("current_name")),
            current_name_url=_clean(got.response.get("current_name_url")),
            official_name=_clean(got.response.get("official_name")),
            website=_clean(got.response.get("website")),
            source_url=_clean(got.response.get("source_url")),
            confidence=str(got.response.get("confidence") or "low").lower(),
            reasoning=str(got.response.get("reasoning") or ""),
        )
        self.status_calls.append(out)
        return out

    def _cached(self, system: str, user: str) -> bool:
        key = self._llm._search_key(system, user, self._effort, self._limits)
        recorded = self._llm._store.get(key)
        return isinstance(recorded, dict) and "response" in recorded

    async def ask(self, name1: str, city: str | None, state: str | None, country: str | None) -> SolAnswer:
        key = _org_key(name1, city, state, country)
        pending = self._answers.get(key)
        if pending is None:
            pending = asyncio.ensure_future(self._ask(name1, city, state, country))
            self._answers[key] = pending
        return await pending

    async def _ask(self, name1: str, city: str | None, state: str | None, country: str | None) -> SolAnswer:
        from llm.openai_client import LLMUnavailableFrozen
        from vat.llm_cache import MalformedOutput

        answer = SolAnswer(name1=name1)
        user = USER_PROMPT_TEMPLATE.format(
            name1=name1, city=city or "not recorded",
            state=state or "not recorded", country=country or "not recorded",
        )
        cached = self._cached(SYSTEM_PROMPT, user)
        # A limit of 0 means no live Sol call at all (a registry-only run).
        if not cached and (
            self.meter.spent + self._in_flight * RESERVE_PER_CALL_USD >= self.meter.budget
        ):
            answer.status = "budget"
            self.calls.append(asdict(answer))
            return answer
        if not cached:
            self._in_flight += 1
        try:
            got = await self._llm.search(
                SYSTEM_PROMPT, user, reasoning_effort=self._effort, limits=self._limits,
            )
        except LLMUnavailableFrozen:
            answer.status = "frozen_miss"
            self.calls.append(asdict(answer))
            return answer
        except MalformedOutput as exc:
            answer.status, answer.error, answer.usage = "error", str(exc)[:200], dict(exc.usage)
            answer.usd = round(self.meter.add(self.meter.counts(exc.usage, label="search_1")), 6)
            self.calls.append(asdict(answer))
            return answer
        except Exception as exc:  # noqa: BLE001 - a failed call is a record Sol did not answer
            answer.status, answer.error = "error", f"{type(exc).__name__}: {str(exc)[:200]}"
            self.calls.append(asdict(answer))
            return answer
        finally:
            if not cached:
                self._in_flight -= 1

        answer.from_cache = got.from_cache
        answer.usage = dict(got.usage)
        counts = self.meter.counts(got.usage, label="search_1", cache_hit=got.from_cache)
        cost = self.meter.cost(counts)
        if not got.from_cache:
            self.meter.spent += cost
        answer.usd = round(cost, 6)
        answer.official_name = _clean(got.response.get("official_name"))
        answer.registry_name = _clean(got.response.get("registry_name"))
        ror = re.search(r"0[a-z0-9]{8}", str(got.response.get("ror_id") or "").lower())
        answer.ror_id = ror.group(0) if ror else None
        lei = re.fullmatch(r"[A-Z0-9]{20}", str(got.response.get("lei") or "").strip().upper())
        answer.lei = lei.group(0) if lei else None
        answer.website = _clean(got.response.get("website"))
        answer.source_url = _clean(got.response.get("source_url"))
        answer.confidence = str(got.response.get("confidence") or "low").lower()
        answer.reasoning = str(got.response.get("reasoning") or "")
        if not (answer.official_name or answer.registry_name or answer.ror_id or answer.lei or answer.website):
            answer.status = "no_answer"
        self.calls.append(asdict(answer))
        return answer


# ---------------------------------------------------------------------------
# The swap: Sol's checked answer in place of the grounded lane's SERP + model
# ---------------------------------------------------------------------------

#: The evidence for the record this task is resolving. Task-local, so records
#: resolved at the same time cannot read each other's.
_EVIDENCE: contextvars.ContextVar[list[Any] | None] = contextvars.ContextVar("pilot_evidence", default=None)


#: The record this task is enriching, and what the pilot has learnt about it:
#: ``{"record", "result", "dept_mode", "dept_url"}``.
_RECORD: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar("pilot_record", default=None)


class _AnswerAsModelReply:
    """Hands ``run_grounded_resolver`` Sol's answer where it expects its own
    model's reply, in that reply's shape."""

    def __init__(self, extraction: dict[str, Any]) -> None:
        self._extraction = extraction

    async def extract_json(self, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return self._extraction


class _MainModelOff:
    """The orchestrator's model client in the pilot arm.

    Preprocessing must be the same in both designs, and two of its decisions
    are model calls: whether a name overflowed into the next field (UC 0) and
    whether a plain two-or-three-word Name 1 is a person. Those two prompts,
    and the helper-model classifier, still answer. Every other main-model call
    (the resolving lanes) is refused the way a frozen cache miss is, which
    every lane already handles."""

    pilot_arm = True

    def __init__(self, real: Any) -> None:
        from enrichment.preprocess import PERSON_CLASSIFIER_SYSTEM_PROMPT
        from llm.prompts import ADDRESS_RESIDUAL_SYSTEM_PROMPT, OVERFLOW_CHECK_SYSTEM_PROMPT

        self._real = real
        self._preprocessing = {OVERFLOW_CHECK_SYSTEM_PROMPT, PERSON_CLASSIFIER_SYSTEM_PROMPT}
        # The address stage's question about a non-street line in the address
        # block ("is this a department, a building, a mail code?"). It is not a
        # resolving lane: it decides where a street line belongs, and with it
        # off a department label in Street 2 never reached the name block, so
        # the two designs treated street lines differently.
        self._address_stage = {ADDRESS_RESIDUAL_SYSTEM_PROMPT}
        self.refused = 0
        self.preprocessing_calls = 0
        self.address_stage_calls = 0

    async def extract_json(self, system: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
        from llm.openai_client import LLMUnavailableFrozen

        if system in self._preprocessing:
            self.preprocessing_calls += 1
            return await self._real.extract_json(system, *args, **kwargs)
        if system in self._address_stage:
            self.address_stage_calls += 1
            return await self._real.extract_json(system, *args, **kwargs)
        self.refused += 1
        raise LLMUnavailableFrozen("main-model lanes are off in the pilot arm")

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)


class _SearchOff:
    """SerpAPI in the pilot arm: unavailable, so nothing is searched or cached."""

    def __init__(self) -> None:
        self.refused = 0

    async def search(self, query: str = "", *_args: Any, **_kwargs: Any) -> Any:
        from search.base import SearchResult, SearchUnavailable

        # The department-domain probe asks "<unit> site:<domain>". The pilot
        # answers with the page Sol named for this record's unit, and the
        # probe's own host rules and page verification decide whether it ships.
        ctx = _RECORD.get() or {}
        url = ctx.get("dept_url")
        if url and "site:" in str(query):
            self.offered = getattr(self, "offered", 0) + 1
            return [SearchResult(title=str(ctx.get("dept_name") or ""), url=url, snippet="")]
        self.refused += 1
        raise SearchUnavailable("SerpAPI is off in the pilot arm")

    def __getattr__(self, name: str) -> Any:
        raise AttributeError(name)


def _name_window(text: str, name: str) -> str:
    """The passage of *text* that states *name* (case and punctuation
    ignored), or ''. This is the code check "the page names the organisation"."""
    words = [re.escape(w) for w in re.findall(r"\w+", name)]
    if not words or not text:
        return ""
    m = re.search(r"[\W_]*".join(words), text, re.IGNORECASE)
    if not m:
        return ""
    return " ".join(text[max(0, m.start() - NAME_WINDOW):m.end() + NAME_WINDOW].split())


def verification_fetcher(settings: Any) -> Any:
    """``async (url) -> (PageContent | None, how)`` for the pages Sol cites:
    the whole page, a PDF read as text, and one retry with a browser's
    User-Agent when the site refuses the first request (the VAT lookup's
    fetch helpers, reused)."""
    from search.page_fetcher import PageFetcher
    from vat.lookup_grounded import fetch_as_browser, fetch_pdf, is_pdf_url

    fetcher = PageFetcher(
        timeout=getattr(settings, "page_fetch_timeout_seconds", 10),
        max_chars=VERIFY_PAGE_CHARS, store=None,
    )

    async def fetch(url: str) -> tuple[Any, str]:
        loop = asyncio.get_running_loop()
        res = None
        if is_pdf_url(url):
            res = await loop.run_in_executor(None, fetch_pdf, url)
        if res is None:
            res = await fetcher.fetch_page_result(url)
        if res.content is not None and not res.content.is_empty():
            return res.content, f"ok:{res.status}"
        first = res.status or res.error
        res = await loop.run_in_executor(None, fetch_as_browser, url, fetcher)
        if res.content is not None and not res.content.is_empty():
            return res.content, f"browser_retry_ok (first: {first})"
        return None, f"failed (first: {first}, browser retry: {res.status or res.error})"

    return fetch


def install(sol: SolResolver, log: dict[str, dict[str, Any]], fetch_page: Any = None) -> None:
    """Route the pilot arm's grounded lane through Sol. The current design's
    orchestrator, in the same process, is not affected: the swap applies only
    when the lane is called with the pilot arm's model client."""
    from enrichment import grounded_resolver as gr
    from enrichment import orchestrator as orch

    sol.verify_fetch = fetch_page
    original_resolver = gr.run_grounded_resolver
    original_gather = gr._gather_evidence
    if getattr(orch.run_grounded_resolver, "pilot", False):
        return

    async def gather(record_id, query, search_client, page_fetcher, cache, country_code):
        evidence = _EVIDENCE.get()
        if evidence is None:
            return await original_gather(record_id, query, search_client, page_fetcher, cache, country_code)
        return evidence, None

    def noop(reason: str) -> Any:
        result = gr.GroundedResult()
        result.pilot_noop = True
        result.degraded_reason = reason
        return result

    async def fetch_evidence(urls: list[str], name: str, kw: dict[str, Any], fetches: dict[str, str]) -> list[Any]:
        """The pages Sol cited, fetched here, with the passage naming *name*."""
        items: list[Any] = []
        for url in urls[:MAX_VERIFY_FETCHES]:
            try:
                if fetch_page is not None:
                    page, how = await fetch_page(url)
                else:
                    page, how = await kw["page_fetcher"].fetch_page_content(url), "pipeline_fetcher"
            except Exception as exc:  # noqa: BLE001 - a fetch must not fail a record
                page, how = None, f"raised {type(exc).__name__}"
            fetches[url] = how
            text = " ".join(filter(None, (getattr(page, "body_text", ""), getattr(page, "footer_text", "")))) if page else ""
            items.append(gr.EvidenceItem(index=0, url=url, serp_snippet=_name_window(text, name), page=page))
        return items

    def index_of(name: str, evidence: list[Any]) -> int | None:
        return next((i for i, e in enumerate(evidence)
                     if gr._appears_in(name, gr._flatten_for_containment(e.render()))), None)

    async def resolver(record_id: str, **kw: Any) -> Any:
        if not getattr(kw.get("llm_client"), "pilot_arm", False):
            return await original_resolver(record_id, **kw)

        ctx = _RECORD.get() or {}
        entry = log.setdefault(record_id, {})
        name1 = (kw.get("name1") or "").strip()
        name2 = (kw.get("name2") or "").strip()
        dept_mode = bool(ctx.get("dept_mode"))
        evidence: list[Any] = []
        extraction: dict[str, Any] = {
            "name1_canonical": None, "name2_canonical": None, "name2_kind": "person",
            "per_field_confidence": {}, "evidence_index": {}, "reasoning": "",
        }
        fetches = entry.setdefault("fetches", {})

        # ── Name 1: the organisation ────────────────────────────────────────
        if dept_mode:
            pass
        elif not name1:
            entry["outcome"] = "no_name1"
        elif any(kw.get("name1_registry_ids") or ()):
            entry["outcome"] = "name1_already_registry"
        else:
            answer = await sol.ask(name1, kw.get("city"), kw.get("state"), kw.get("country"))
            entry.update(sol_asked=name1,
                         sol_status=answer.status, sol_name=answer.official_name,
                         sol_registry_name=answer.registry_name, sol_ror_id=answer.ror_id, sol_lei=answer.lei,
                         sol_website=answer.website, sol_source_url=answer.source_url,
                         sol_confidence=answer.confidence, sol_reasoning=answer.reasoning)
            if answer.status != "answered":
                entry["outcome"] = f"sol_{answer.status}"
            elif not answer.official_name:
                entry["outcome"] = "no_name_on_a_page"
            else:
                urls = list(dict.fromkeys(u for u in (answer.source_url, answer.website) if u))
                items = await fetch_evidence(urls, answer.official_name, kw, fetches)
                entry["pages_fetched"] = sum(1 for e in items if e.fetched)
                if not any(e.fetched for e in items):
                    entry["outcome"] = "cited_pages_did_not_load"
                else:
                    evidence.extend(items)
                    extraction["name1_canonical"] = answer.official_name
                    extraction["per_field_confidence"]["name1"] = answer.confidence
                    extraction["reasoning"] = answer.reasoning
                    entry["outcome"] = "name1_offered"

        # ── The department line ─────────────────────────────────────────────
        dept: dict[str, Any] | None = None
        unread: str | None = None  # a department name Sol gave whose pages we could not read
        if name2:
            record = ctx.get("record")
            result_now = ctx.get("result") or {}
            slot = next((f"name{n}" for n in (2, 3, 4, 5)
                         if str(result_now.get(f"name{n}_enriched") or "").strip() == name2), "name2")
            ctx["dept_slot"] = slot
            user = DEPT_USER_PROMPT_TEMPLATE.format(
                organisation=name1 or "not resolved",
                website=result_now.get("website_url") or kw.get("domain") or "not known",
                name1=getattr(record, "name1", None) or "", name2=getattr(record, "name2", None) or "",
                name3=getattr(record, "name3", None) or "", name4=getattr(record, "name4", None) or "",
                name5=getattr(record, "name5", None) or "",
                street=" | ".join(filter(None, (getattr(record, f"street{n}", None) for n in range(1, 6)))) or (kw.get("street") or ""),
                zip=getattr(record, "zip", None) or "", city=kw.get("city") or "", state=kw.get("state") or "",
                country=kw.get("country") or "", email=getattr(record, "email", None) or "",
                slot=slot.replace("name", "Name "), value=name2,
            )
            dept = await sol.ask_dept(user)
            dlog = entry.setdefault("dept", {})
            dlog[slot] = {"input": name2, **{k: dept.get(k) for k in (
                "status", "kind", "canonical_name", "department_url", "source_url", "confidence", "reasoning")}}
            if dept["status"] == "answered":
                extraction["name2_kind"] = _LANE_KIND.get(dept["kind"], "person")
                canonical = dept.get("canonical_name")
                if canonical and dept["kind"] in ("department", "sub_entity"):
                    urls = list(dict.fromkeys(u for u in (dept.get("source_url"), dept.get("department_url")) if u))
                    items = await fetch_evidence(urls, canonical, kw, fetches)
                    if any(e.fetched for e in items):
                        evidence.extend(items)
                        extraction["name2_canonical"] = canonical
                        extraction["per_field_confidence"]["name2"] = dept["confidence"]
                    else:
                        unread = canonical
                if slot == "name2" and dept.get("department_url") and dept["kind"] in ("department", "sub_entity"):
                    ctx["dept_url"], ctx["dept_name"] = dept["department_url"], canonical or name2

        if not evidence and extraction["name2_kind"] == "person":
            return noop(entry.get("outcome") or "nothing_to_offer")

        for i, item in enumerate(evidence):
            item.index = i
        for fieldname in ("name1", "name2"):
            value = extraction.get(f"{fieldname}_canonical")
            if value:
                extraction["evidence_index"][fieldname] = index_of(value, evidence)
        token = _EVIDENCE.set(evidence)
        try:
            result = await original_resolver(record_id, **{
                **kw, "name2": name2 or None, "llm_client": _AnswerAsModelReply(extraction)})
        finally:
            _EVIDENCE.reset(token)

        if unread and dept is not None:
            # The lane refuses a name it cannot find on a page before it asks
            # a registry about it. With no page to read, the registry is asked
            # directly — the lane's own lookup, with its own guards — and a
            # match travels as the lane's registry proposal, so the caller's
            # gate and its anchoring check still decide whether it is written.
            slot = ctx.get("dept_slot") or "name2"
            exclude = {str(i) for i in (kw.get("name1_registry_ids") or ()) if i}
            if result.name1 is not None and result.name1.registry_id:
                exclude.add(str(result.name1.registry_id))
            try:
                registry, res = await gr._re_verify(
                    record_id, "name2", unread,
                    routing_type=kw.get("routing_type") or "unknown", country_code=kw.get("country_code"),
                    country=kw.get("country"), city=kw.get("city"), state=kw.get("state"),
                    domain=kw.get("domain"), ror_client=kw["ror_client"], lei_client=kw["lei_client"],
                    exclude_ids=exclude)
            except Exception as exc:  # noqa: BLE001 - a registry failure must not fail the record
                registry, res = None, None
                entry["dept"][slot]["registry_check_error"] = type(exc).__name__
            official = gr._clean((res or {}).get("official_name") or (res or {}).get("legal_name"))
            if registry and res and official and not gr._is_address_like_name(official, kw.get("street")):
                origin = gr.ORIGIN_ROR if registry == "ROR" else gr.ORIGIN_LEI
                result.name2 = gr.GroundedProposal(
                    field="name2", value=official, proposed=unread, origin=origin,
                    self_reported=gr._band(dept.get("confidence")), registry=registry,
                    registry_id=str(res.get("ror_id") if registry == "ROR" else res.get("lei_id")),
                    variants=res.get("name_variants"), website=res.get("website"), registry_response=res,
                    evidence_index=None, source_url=None, verdict="same")
                result.ran = True
                entry["dept"][slot]["outcome"] = f"registry_{origin}_page_did_not_load"
            else:
                entry["dept"][slot]["outcome"] = "cited_pages_did_not_load"

        if extraction["name1_canonical"]:
            proposal = result.name1
            entry.update(
                dropped={k: v for k, v in result.dropped.items() if k == "name1"},
                confirmed=result.confirmed.get("name1"),
                written=proposal.value if proposal else None,
                origin=proposal.origin if proposal else None,
                registry_id=proposal.registry_id if proposal else None,
            )
            entry["outcome"] = (
                f"registry_{proposal.origin}" if proposal and proposal.from_registry
                else "adopted_from_page" if proposal
                else "confirmed_input" if result.confirmed.get("name1")
                else "refused_" + (result.dropped.get("name1") or "unknown")
            )
        if dept is not None and dept.get("status") == "answered":
            slot = ctx.get("dept_slot") or "name2"
            p2 = result.name2
            entry["dept"][slot].setdefault("outcome", (
                "noise_or_alias_left_as_found" if result.clear_name2 and dept_mode
                else "cleared" if result.clear_name2
                else f"registry_{p2.origin}" if p2 and p2.from_registry
                else "offered_from_page" if p2
                else "confirmed_input" if result.confirmed.get("name2")
                else "refused_" + result.dropped["name2"] if result.dropped.get("name2")
                else "left_as_found"
            ))
        if result.degraded:
            return noop(result.degraded_reason or "degraded")
        if not result.settled_anything and not result.suggestions:
            return noop("nothing_established")
        return result

    resolver.pilot = True
    gr._gather_evidence = gather
    orch.run_grounded_resolver = resolver


#: Why a name Sol gave was not written, in the reviewer's words.
_REJECT_WORDS = {
    "not_in_evidence": "not found on the cited page",
    "identity_not_preserved": "does not keep the record's identity",
    "different_entity": "reads as a different organisation",
    "address_like": "reads like an address",
    "cited_pages_did_not_load": "the cited page could not be read",
    "registry_name_refused_different_entity": "registry reads it as a different organisation",
    "ror_by_id_refused_different_name": "ROR lists this identifier under a different name",
    "successor_not_on_a_page": "the new name is not on the cited page",
}


def _reject_words(reason: Any) -> str:
    reason = str(reason or "not written")
    reason = reason[len("refused_"):] if reason.startswith("refused_") else reason
    return _REJECT_WORDS.get(reason, reason.replace("_", " "))


def _final_slot(res: Any, line: Any, fallback: str) -> str:
    """The name line of the finished record that holds *line* (a line can move
    when Name 1 is re-split over the field width)."""
    for n in range(2, 6):
        if _fold(line) and _fold(getattr(res, f"name{n}_enriched", None)) == _fold(line):
            return f"name{n}"
    return fallback


def _label(slot: str) -> str:
    return slot.replace("name", "Name ")


def _suggestion_field(res: Any, entry: dict[str, Any], suggestions: Any) -> Any:
    """Say which name line the pipeline's Suggested Name is for."""
    name = getattr(res, "suggested_name", None)
    source = str(getattr(res, "suggestion_source", None) or "")
    if not name or source.startswith("for "):
        return res
    hit = next((s for s in suggestions or () if _fold(s["value"]) == _fold(name) and str(s["reason"]) in source), None) \
        or next((s for s in suggestions or () if _fold(s["value"]) == _fold(name)), None)
    if hit is None:
        return res
    slot = str(hit["field"])
    if slot != "name1":
        lines = [(d or {}).get("input") for d in (entry.get("dept") or {}).values()]
        slot = next((f for f in (_final_slot(res, line, "") for line in lines) if f), slot)
    return res.model_copy(update={"suggestion_source": f"for {_label(slot)} — {source}"})


def _surface_rejected(res: Any, entry: dict[str, Any], suggestions: Any = ()) -> Any:
    """Everything Sol proposed for this record that did not end up in it, each
    with the guard's reason: ``entry["rejected"]``. Nothing here is written to
    a name or identifier column. The first Name 1 item fills Suggested Name /
    Suggestion Source when the pipeline's own election left them empty, on
    flagged and unflagged rows alike."""
    names = [str(getattr(res, f"name{n}_enriched", None) or "") for n in range(1, 6)]
    shipped_all = _fold(" ".join(names))
    held = lambda value: bool(_fold(value)) and _fold(value) in shipped_all  # noqa: E731
    rejected: list[dict[str, str]] = []

    def add(field: str, value: Any, reason: Any) -> None:
        value = " ".join(str(value or "").split())
        if value and not any(r["field"] == field and _fold(r["value"]) == _fold(value) for r in rejected):
            rejected.append({"field": field, "value": value, "reason": _reject_words(reason)})

    outcome = str(entry.get("outcome") or "")
    has_registry = bool(getattr(res, "ror_id", None) or getattr(res, "lei_id", None))
    # ── Name 1: the name on the organisation's website ──
    sol_name = entry.get("sol_name")
    if sol_name and not held(sol_name) and not entry.get("legal_form_kept"):
        if outcome.startswith("refused_") or outcome == "cited_pages_did_not_load":
            add("Name 1", sol_name, outcome)
        elif outcome.startswith("registry_") or outcome == "name1_already_registry":
            add("Name 1", sol_name, "the registry's name was written instead")
        elif outcome in ("asked_after_registry", "asked_for_identity"):
            add("Name 1", sol_name, "asked for the website only; the name was not checked")
        elif outcome != "confirmed_input":
            add("Name 1", sol_name, "the write gate kept the record's wording")
    # ── Name 1: the formal (registry) form ──
    formal = entry.get("sol_registry_name")
    route = entry.get("registry_route")
    if formal and not held(formal) and _fold(formal) != _fold(sol_name):
        if route and "refused" in str(route):
            add("Name 1 (formal form)", formal, route)
        elif route == "none":
            add("Name 1 (formal form)", formal, "no registry entry matched it")
        elif route is None and not has_registry:
            add("Name 1 (formal form)", formal, "from Sol's knowledge; not checked against a page")
    # ── identifiers ──
    for label, key, have in (("ROR ID", "sol_ror_id", getattr(res, "ror_id", None)),
                             ("LEI", "sol_lei", getattr(res, "lei_id", None))):
        given = entry.get(key)
        if given and str(given).lower() not in str(have or "").lower():
            add(label, given, route if route and "refused" in str(route)
                else "another identifier was written" if have else "not confirmed by the registry")
    # ── the new name of a renamed / acquired organisation, when not flagged ──
    rename = entry.get("rename") or {}
    if rename.get("current_name") and rename.get("relation") in SUPERSEDING \
            and not str(rename.get("outcome") or "").startswith("flagged") and not held(rename["current_name"]):
        add("Name 1 (new name)", rename["current_name"],
            "same as the record's name" if rename.get("outcome") == "same_name" else rename.get("outcome"))
    # ── department lines ──
    for slot, d in (entry.get("dept") or {}).items():
        value = (d or {}).get("canonical_name")
        if not value or held(value):
            continue
        how = str(d.get("outcome") or "")
        final = _final_slot(res, d.get("input"), slot)
        unchanged = _fold(getattr(res, f"{final}_enriched", None)) == _fold(d.get("input"))
        refused = next((s["reason"] for s in suggestions or ()
                        if s["field"] != "name1" and _fold(s["value"]) == _fold(value)), None)
        add(_label(final), value,
            refused if refused
            else "the write gate kept the record's wording" if how in ("offered_from_page", "left_as_found", "")
            else "cited_pages_did_not_load" if "did_not_load" in how
            else "the registry's name for it was not accepted; the line was left as supplied"
            if how.startswith("registry_") and unchanged
            else "the registry's name was written instead" if how.startswith("registry_")
            else how)
        if d.get("department_url") and not getattr(res, "department_domain", None):
            add(_label(final) + " (page)", d["department_url"], "not written as the department's site")
    entry["rejected"] = rejected
    first = next((r for r in rejected if r["field"].startswith("Name 1") and "new name" not in r["field"]), None)
    if first and not getattr(res, "suggested_name", None):
        return res.model_copy(update={
            "suggested_name": first["value"], "suggestion_source": f"for Name 1 — grounded, refused: {first['reason']}"})
    return res


#: A page that answers 200 with a refusal for the caller's location.
_LOCATION_BLOCK = re.compile(r"not available (?:to|in|from) your (?:current )?(?:location|country|region)", re.IGNORECASE)


def _fold_rename_flags(res: Any, host: str) -> Any:
    """A record flagged as renamed / acquired says so once. The two generic
    statements the same doubt also produced are taken out of the reason:
    "Name 1: left exactly as supplied" and, when the successor was read on that
    very site, "Domain: nothing tied it to this organisation". The values and
    their provenance are untouched; a clause carrying a note is left alone."""
    from enrichment import flags as fl

    codes, fields = list(res.flag_codes or []), list(res.flagged_fields or [])
    reason = str(res.flag_reason or "")
    if fl.ENTITY_SUPERSEDED not in codes:
        return res
    end = r"(?=; |$)"

    def cut(text: str, m: Any, replacement: str = "") -> str:
        text = text[:m.start()] + (("; " if m.start() else "") + replacement if replacement else "") + text[m.end():]
        return text[2:] if text.startswith("; ") else text

    low = fl._REASONS[fl.LOW_CONFIDENCE_UNCHANGED]
    m = re.search(r"(?:^|; )((?:Name \d(?:, | and )?)+): " + re.escape(low) + end, reason)
    if m and "Name 1" in m.group(1):
        rest = [x for x in re.findall(r"Name \d", m.group(1)) if x != "Name 1"]
        if rest:
            labels = rest[0] if len(rest) == 1 else ", ".join(rest[:-1]) + " and " + rest[-1]
            reason = cut(reason, m, f"{labels}: {low}")
        else:
            reason = cut(reason, m)
            codes = [c for c in codes if c != fl.LOW_CONFIDENCE_UNCHANGED]
    m = re.search(r"(?:^|; )Domain: the domain shown \(([^)]*)\) was found on the web but nothing "
                  r"independently tied it to this organisation — confirm it" + end, reason)
    if m and host and (m.group(1) == host or m.group(1).endswith("." + host) or host.endswith("." + m.group(1))):
        reason = cut(reason, m)
        codes = [c for c in codes if c != fl.DOMAIN_UNVERIFIED]
        if "Domain:" not in reason:
            fields = [f for f in fields if f != "domain"]
    return res.model_copy(update={"flag_codes": codes, "flagged_fields": fields, "flag_reason": reason})


def build_pilot_orchestrator(settings: Any, sol: SolResolver, log: dict[str, dict[str, Any]], *,
                             page_fetcher: Any = None) -> Any:
    """The current orchestrator with the pilot arm's three substitutions."""
    from enrichment import orchestrator as orch
    from utils.cache import SerpCache

    install(sol, log, None if page_fetcher is not None else verification_fetcher(settings))

    if not getattr(orch._note_suggestion, "pilot", False):
        # The pipeline records which name line a refused name was for and then
        # drops it at the election. The pilot keeps a copy per record.
        original_note = orch._note_suggestion

        def note_suggestion(result: Any, *, field: str, value: Any, lane: str, reason: str) -> None:
            ctx = _RECORD.get()
            if ctx is not None and value and str(value).strip() and reason in orch._IDENTITY_REFUSALS:
                ctx.setdefault("suggestions", []).append(
                    {"field": str(field), "value": str(value).strip(), "lane": lane, "reason": reason})
            original_note(result, field=field, value=value, lane=lane, reason=reason)

        note_suggestion.pilot = True
        orch._note_suggestion = note_suggestion

    class PilotOrchestrator(orch.Orchestrator):
        async def _enrich_single(self, record: Any, options: Any, cache: Any) -> Any:
            # One task per record: the place to say which record the lanes
            # below are working on.
            token = _RECORD.set({"record": record})
            try:
                return await super()._enrich_single(record, options, cache)
            finally:
                _RECORD.reset(token)

        async def _finalise_and_return(self, result: dict[str, Any], start: float, record: Any, cache: Any) -> Any:
            ctx = _RECORD.get()
            if ctx is not None:
                ctx["result"] = result
            out = await super()._finalise_and_return(result, start, record, cache)
            rename = (ctx or {}).get("rename")
            out = _fold_rename_flags(out, rename["domain"]) if rename else out
            entry = log.get(record.record_id)
            suggestions = (ctx or {}).get("suggestions") or []
            out = _suggestion_field(out, entry or {}, suggestions)
            return _surface_rejected(out, entry, suggestions) if entry is not None else out

        async def _corroborate_domain(self, record: Any, result: dict[str, Any]) -> None:
            # After the website paths (Sol's site has been through the guard),
            # before the flags are computed.
            await self._rename_check(record, result)
            await self._parent_above_unit(record, result)
            await self._complete_cut_words(record, result)
            await super()._corroborate_domain(record, result)

        async def _parent_above_unit(self, record: Any, result: dict[str, Any]) -> None:
            """Name 1 names only a unit ("Lab ER STATLAB") and Sol found the
            organisation it belongs to. The organisation goes into Name 1 and
            the unit moves down to Name 2 — always flagged for review.

            All of these must hold:
            * Sol's name was refused only for not keeping the record's words,
              and shares no word with the record (a variant is not a parent);
            * Sol, asked about the record's name alone, says with high
              confidence that it is purely a unit and not an organisation in
              its own right;
            * a page Sol cited states the organisation's name AND the
              record's postal code or street, so the organisation is at this
              address;
            * the last name line is free, so nothing falls off the block."""
            entry = log.get(record.record_id) or {}
            parent = str(entry.get("sol_name") or "").strip()
            unit = str(result.get("name1_enriched") or "").strip()
            if entry.get("outcome") != "refused_identity_not_preserved" or not parent or not unit:
                return
            note = entry["parent"] = {"proposed": parent, "outcome": "not_moved"}
            if (set(_fold(parent).split()) & set(_fold(unit).split())) - {"of", "the", "and", "for"}:
                note["why"] = "shares_words_with_the_record"
                return
            if str(result.get("name5_enriched") or "").strip():
                note["why"] = "no_free_name_line"
                return
            ans = await sol.ask_unit_only(str(entry.get("sol_asked") or unit), parent, record.city)
            note.update(status=ans["status"], kind=ans.get("kind"), confidence=ans.get("confidence"),
                        reasoning=ans.get("reasoning"))
            if ans["status"] != "answered" or ans["kind"] != "unit_only" or ans["confidence"] != "high":
                note["why"] = "not_purely_a_unit"
                return
            street = " ".join(re.findall(r"[a-z0-9]+", str(
                getattr(record, "street", None) or getattr(record, "street1", None) or "").lower())[:2])
            postal = re.sub(r"[^0-9A-Za-z]", "", str(getattr(record, "zip", None) or ""))[:5]
            fetches = entry.setdefault("fetches", {})
            named = located = False
            for url in list(dict.fromkeys(u for u in (entry.get("sol_source_url"), entry.get("sol_website")) if u)):
                try:
                    page, how = await sol.verify_fetch(url)
                except Exception as exc:  # noqa: BLE001
                    page, how = None, f"error:{type(exc).__name__}"
                fetches.setdefault(url, how)
                text = " ".join(filter(None, (getattr(page, "title", "") or "", getattr(page, "body_text", "") or "",
                                              getattr(page, "footer_text", "") or ""))) if page else ""
                if not text:
                    continue
                named = named or bool(_name_window(text, parent))
                flat = " ".join(re.findall(r"[a-z0-9]+", text.lower()))
                located = located or bool((len(postal) == 5 and postal.lower() in flat.split())
                                          or (len(street.split()) == 2 and street in flat))
            note.update(name_on_page=named, address_on_page=located)
            if not (named and located):
                note["why"] = "page_does_not_state_name_and_address"
                return
            lines = [str(result.get(f"name{n}_enriched") or "").strip() or None for n in range(1, 5)]
            for n in range(5, 1, -1):
                if lines[n - 2] != (str(result.get(f"name{n}_enriched") or "").strip() or None):
                    orch._write(result, f"name{n}_enriched", lines[n - 2], orch.deterministic_evidence(
                        "pilot:unit-moved-below-parent", producer="pilot",
                        evidence_ref={"parent": parent}, kind="transform"))
            orch._write(result, "name1_enriched", parent, orch.llm_evidence(
                ("fetch", "llm_grounded"), tier=3, prompt_version=PROMPT_VERSION,
                deployment=str(getattr(sol._limits, "model", "") or ""),
                self_reported=entry.get("sol_confidence"), source_url=entry.get("sol_source_url"),
                rule_id="pilot:parent-above-unit", extra={"input_value": unit}))
            # Always flagged: the existing "was rewritten ... (was '...')" flag.
            result.setdefault("_ev_name_verdict", {})["name1"] = "undecidable"
            note.update(outcome="moved", why=None, name2=unit)

        async def _complete_cut_words(self, record: Any, result: dict[str, Any]) -> None:
            """A word cut at the field width ("Medicin", "Devel", "Housto") or
            left as a stub ("Serv") is written out, on a line no source has
            rewritten. Two sources, in this order:

            1. a name Sol already gave for the line that the guards did not
               write (its page did not load, no registry entry matched) — used
               when it is the record's line with cut words completed and
               nothing else, which needs no page to check;
            2. Sol asked for the spelling only (a plain call, no web search),
               when a supplied line reaches the field width or Sol judged a
               line to be a unit and found no name for it.

            Either way a line is rewritten only under `_cut_word_completion`:
            same words, same order, each changed word the old one plus letters."""
            from utils.text_utils import expand_abbreviations

            entry = log.setdefault(record.record_id, {})
            registry_named = result.get("_registry_name_fields") or set()
            written_by_lane = result.get("_ev_name_verdict") or {}
            merged_names = (result.get("_uc0_merged") or {}).get("names") or {}

            def expanded(value: str) -> str:
                try:
                    return " ".join(str(expand_abbreviations(value)).split())
                except Exception:  # noqa: BLE001
                    return value

            open_slots: list[str] = []
            for n in range(1, 6):
                slot = f"name{n}"
                value = str(result.get(f"{slot}_enriched") or "").strip()
                if not value or slot in registry_named or slot in written_by_lane:
                    continue
                if n == 1:
                    supplied = str(merged_names.get(slot) or result.get("name1_supplied")
                                   or result.get("name1_original") or "").strip()
                    if _fold(expanded(value)) != _fold(expanded(supplied)):
                        continue  # a source rewrote Name 1
                open_slots.append(slot)
            if not open_slots:
                return
            note: dict[str, Any] = {"status": "not_asked", "written": {}}

            def write(slot: str, old: str, new: str, how: str, source_url: Any = None) -> None:
                orch._write(result, f"{slot}_enriched", new, orch.llm_evidence(
                    ("llm_grounded",), tier=3, prompt_version=PROMPT_VERSION,
                    deployment=str(getattr(sol._limits, "model", "") or ""),
                    self_reported="high", source_url=source_url,
                    rule_id="pilot:cut-word-completed", extra={"input_value": old, "how": how}))
                note["written"][slot] = {"from": old, "to": new, "how": how}

            # 1. what Sol already proposed
            offered: list[tuple[str, Any]] = [(str(v), entry.get("sol_source_url"))
                                              for v in (entry.get("sol_registry_name"), entry.get("sol_name")) if v]
            offered += [(str(d["canonical_name"]), d.get("source_url"))
                        for d in (entry.get("dept") or {}).values() if (d or {}).get("canonical_name")]
            for slot in list(open_slots):
                value = str(result[f"{slot}_enriched"]).strip()
                hit = next(((c, u) for c, u in offered if _cut_word_completion(expanded(value), " ".join(c.split()))), None)
                if hit:
                    write(slot, value, " ".join(hit[0].split()), "from_sol_answer", hit[1])
                    open_slots.remove(slot)

            # 2. ask for the spelling
            at_width = any(len(str(result.get(f"name{n}_original") or "").strip()) >= NAME_FIELD_WIDTH - 1
                           for n in range(1, 6))
            unit_without_name = any(
                (d or {}).get("status") == "answered" and d.get("kind") in ("department", "sub_entity")
                and not d.get("canonical_name") for d in (entry.get("dept") or {}).values())
            if open_slots and (at_width or unit_without_name):
                lines = [str(result[f"{slot}_enriched"]).strip() for slot in open_slots]
                ans = await sol.ask_spelling(str(result.get("name1_enriched") or record.name1 or ""), lines)
                note.update(status=ans["status"], asked=lines, answer=ans.get("lines"),
                            why="line_at_field_width" if at_width else "unit_without_a_name")
                if ans["status"] == "answered":
                    for slot, old, new in zip(open_slots, lines, ans.get("lines") or []):
                        new = " ".join(str(new).split())
                        if _cut_word_completion(old, new) or _cut_word_completion(expanded(old), new):
                            write(slot, old, new, "asked")
            if note["written"] or note["status"] != "not_asked":
                entry["spelling"] = note

        async def _rename_check(self, record: Any, result: dict[str, Any]) -> None:
            """Sol's name for the organisation was refused. One reason a right
            answer is refused is that the organisation was renamed or taken
            over: the web states the new name, the record the old one. Sol is
            asked which it is, and a successor name that a fetched page states
            raises `entity-superseded` — the existing flag, with the existing
            rule that Name 1 is NOT rewritten to the successor."""
            from utils.name_identity import introduces_nothing_new, is_pure_repair
            from utils.text_utils import extract_domain

            entry = log.get(record.record_id) or {}
            outcome = str(entry.get("outcome") or "")
            asked = str(entry.get("sol_asked") or "").strip()
            if not asked or not (outcome.startswith("refused_") or outcome == "no_name_on_a_page"):
                return
            ans = await sol.ask_status(asked, record.city, record.state, record.country)
            note = entry["rename"] = {k: ans.get(k) for k in (
                "status", "relation", "current_name", "current_name_url", "confidence", "reasoning")}
            current = ans.get("current_name")
            if ans["status"] != "answered":
                return
            if ans.get("relation") not in SUPERSEDING or not current:
                note["outcome"] = "not_superseded"
                return
            standing = str(result.get("name1_enriched") or asked)
            if _fold(current) == _fold(standing) or is_pure_repair(standing, current) \
                    or introduces_nothing_new(standing, current):
                note["outcome"] = "same_name"
                return
            fetches = entry.setdefault("fetches", {})
            unread: list[str] = []
            read_any = False
            urls = list(dict.fromkeys(u for u in (
                ans.get("current_name_url"), ans.get("website"), entry.get("sol_website"), entry.get("sol_source_url")) if u))
            for url in urls[:MAX_VERIFY_FETCHES + 1]:
                try:
                    if sol.verify_fetch is not None:
                        page, how = await sol.verify_fetch(url)
                    else:
                        page, how = await self._page_fetcher.fetch_page_content(url), "pipeline_fetcher"
                except Exception as exc:  # noqa: BLE001 - a fetch must not fail a record
                    page, how = None, f"raised {type(exc).__name__}"
                fetches.setdefault(url, how)
                text = " ".join(filter(None, (
                    getattr(page, "title", "") or "", getattr(page, "body_text", ""), getattr(page, "footer_text", "")))) if page else ""
                if not page or _LOCATION_BLOCK.search(text[:600]):
                    unread.append(extract_domain(url) or url)
                    continue
                read_any = True
                if not _name_window(text, current):
                    continue
                host = extract_domain(url) or url
                detail = f"{SUPERSEDING[ans['relation']]}: now operates as '{current}', stated on {host}"
                existing = result.get("_ev_entity_superseded")
                parts = [p for p in (existing if isinstance(existing, str) else "", detail) if p]
                result["_ev_entity_superseded"] = "; ".join(dict.fromkeys(parts))
                note.update(outcome="flagged", page=url)
                ctx = _RECORD.get()
                if ctx is not None:
                    ctx["rename"] = {"domain": host}
                return
            if unread and not read_any:
                # No cited page could be read from here (the site refuses this
                # location, or did not load). Nothing was checked, so the flag
                # says so: it reports Sol's finding and stops. The domain's own
                # flag stays, because nothing was read on that site.
                host = unread[0]
                detail = (f"{SUPERSEDING[ans['relation']]}: reported to operate now as '{current}'; "
                          f"{host} could not be read from here to confirm it")
                existing = result.get("_ev_entity_superseded")
                parts = [p for p in (existing if isinstance(existing, str) else "", detail) if p]
                result["_ev_entity_superseded"] = "; ".join(dict.fromkeys(parts))
                note.update(outcome="flagged_unconfirmed", page=None)
                ctx = _RECORD.get()
                if ctx is not None:
                    ctx["rename"] = {"domain": ""}
                return
            note["outcome"] = "successor_not_on_a_page"

        async def _dept_fallthrough(self, result: dict[str, Any], record: Any, cache: Any) -> None:
            # The current department lane, unchanged; the pilot only notes
            # that the calls it makes are about a department, not Name 1.
            ctx = _RECORD.get()
            if ctx is not None:
                ctx["dept_mode"] = True
            try:
                await super()._dept_fallthrough(result, record, cache)
            finally:
                if ctx is not None:
                    ctx["dept_mode"] = False
            if self._split_merged_line(result, record):
                # The two units are judged again, each as its own line.
                result["_dept_lane_ran"] = False
                if ctx is not None:
                    ctx["dept_mode"] = True
                try:
                    await super()._dept_fallthrough(result, record, cache)
                finally:
                    if ctx is not None:
                        ctx["dept_mode"] = False
            for slot, judged in ((log.get(record.record_id) or {}).get("dept") or {}).items():
                self._act_on_line(result, slot, judged)

        def _split_merged_line(self, result: dict[str, Any], record: Any) -> bool:
            """The overflow check joined two name lines that are two units
            ("School of Polymer Science and Polymer Engineering" + "National
            Polymer Innovation Ctr"), and the block would be re-wrapped as one
            text. Undone when two things agree: the unit name Sol read on a
            page is the first part of the joined line, and what is left over
            is exactly a line (or run of lines) the record supplied. The line
            is cut there, in the record's own words; nothing is rewritten."""
            from utils.text_utils import expand_abbreviations

            def words(value: Any) -> list[str]:
                try:
                    value = expand_abbreviations(str(value or ""))
                except Exception:  # noqa: BLE001
                    value = str(value or "")
                # "&" and "and" are one word to a name; `_fold` drops the first.
                return [w for w in _fold(value).split() if w != "and"]

            entry = log.get(record.record_id) or {}
            merged = result.get("_uc0_merged") or {}
            if not merged.get("runs"):
                return False
            supplied = [str(result.get(f"name{n}_original") or "").strip() for n in range(2, 6)]
            supplied = [s for s in supplied if s]
            runs = {tuple(words(" ".join(supplied[i:j])))
                    for i in range(len(supplied)) for j in range(i + 1, len(supplied) + 1)}
            done = False
            for slot, judged in list((entry.get("dept") or {}).items()):
                n = int(slot[-1])
                value = str(result.get(f"{slot}_enriched") or "").strip()
                canonical = judged.get("canonical_name")
                if judged.get("status") != "answered" or judged.get("kind") not in ("department", "sub_entity") \
                        or not canonical or n >= 5 or value.casefold() != str(judged.get("input") or "").strip().casefold():
                    continue
                if slot in (result.get("_ev_name_verdict") or {}) or slot in (result.get("_registry_name_fields") or set()):
                    continue  # the lane wrote the line: nothing is left over
                if any(str(result.get(f"name{m}_enriched") or "").strip() for m in range(n + 1, 6)):
                    continue  # no free line below
                head_words, parts = words(canonical), value.split()
                cut = next((i for i in range(1, len(parts))
                            if words(" ".join(parts[:i])) == head_words
                            and tuple(words(" ".join(parts[i:]))) in runs), None)
                how = "split_at_supplied_line"
                if cut is None and n > 2:
                    # The other shape: the line ends with this unit, and what
                    # stands in front of it completes the unit Sol named for
                    # the line above ("Research Inst" + "Dept of Immunology
                    # and Theranostics" under "Arthur Riggs Diabetes &
                    # Metabolism"). Two answers that agree on where one unit
                    # stops and the next begins.
                    above = (entry.get("dept") or {}).get(f"name{n - 1}") or {}
                    above_line = str(result.get(f"name{n - 1}_enriched") or "").strip()
                    if above.get("canonical_name") and above_line:
                        cut = next((i for i in range(1, len(parts))
                                    if words(" ".join(parts[i:])) == head_words
                                    and words(above_line + " " + " ".join(parts[:i])) == words(above["canonical_name"])),
                                   None)
                        how = "split_where_two_units_meet"
                if cut is None:
                    continue
                head, tail = " ".join(parts[:cut]), " ".join(parts[cut:])
                below = f"name{n + 1}"
                for field_slot, text in ((slot, head), (below, tail)):
                    orch._write(result, f"{field_slot}_enriched", text, orch.deterministic_evidence(
                        "pilot:merged-line-split", producer="pilot",
                        evidence_ref={"joined": value, "unit_on_page": canonical, "source_url": judged.get("source_url")},
                        kind="transform"))
                names = merged.get("names")
                if isinstance(names, dict):
                    names[slot], names[below] = head, tail
                # What the lane concluded about the joined line no longer describes a line of the record.
                (result.get("_ev_name_suggestion") or {}).pop(slot, None)
                if result.get("_ev_suggestions"):
                    result["_ev_suggestions"] = [s for s in result["_ev_suggestions"] if s.get("field") != slot]
                ctx = _RECORD.get()
                if ctx is not None and ctx.get("suggestions"):
                    ctx["suggestions"] = [s for s in ctx["suggestions"] if s.get("field") != slot]
                entry.setdefault("dept_before_split", {})[slot] = {**judged, "action": how,
                                                                    "split_into": [head, tail]}
                entry["dept"].pop(slot, None)
                done = True
            return done

        def _act_on_line(self, result: dict[str, Any], slot: str, judged: dict[str, Any]) -> None:
            """A name line Sol says is not a unit of the organisation.

            * an address line goes back to the address block, before the
              address stage runs, so the existing address routing (building,
              suite, unloading point...) treats it like any other street line;
            * a care-of / attention line goes to Care Of;
            * a line naming a different organisation is not moved and not
              flagged; the judgement is kept in the log.

            Only a high-confidence answer moves anything, and only while the
            slot still holds the value Sol was asked about.
            """
            kind = judged.get("kind")
            if judged.get("status") != "answered" or judged.get("action"):
                return
            if kind not in ("address", "care_of", "other_organisation", "alias_of_name1"):
                return
            # A slot no lane has written yet still holds the supplied value.
            value = str(result.get(f"{slot}_enriched") or result.get(f"{slot}_original") or "").strip()
            if not value or value.casefold() != str(judged.get("input") or "").strip().casefold():
                judged["action"] = "not_acted_line_changed_since_judged"
                return
            if kind == "other_organisation":
                # Noted in the log only. A second organisation in a name line
                # (a hospital and its medical school) is not a reason to send
                # the record to a reviewer.
                judged["action"] = "noted_other_organisation"
                return
            if judged.get("confidence") != "high":
                judged["action"] = "not_acted_confidence_not_high"
                return
            if kind == "alias_of_name1":
                # Another name for the organisation in Name 1 (a former name, a
                # repeat). Deleted only when Name 1 itself is established: a
                # registry wrote it, a lane wrote it, or a lane confirmed it.
                # Otherwise the line is the reviewer's best evidence of who
                # the record is ("MD Anderson Center" / "University of Texas
                # MD Anderson") and stays.
                settled = ("name1" in (result.get("_registry_name_fields") or set())
                           or "name1" in (result.get("_ev_name_verdict") or {})
                           or "name1" in (result.get("_ev_input_confirmed") or set()))
                if not settled:
                    judged["action"] = "not_acted_name1_not_established"
                    return
                judged["action"] = "deleted_alias_of_name1"
            elif kind == "care_of":
                if result.get("care_of_enriched") or result.get("care_of_original"):
                    judged["action"] = "not_acted_care_of_already_filled"
                    return
                result["care_of_enriched"] = value
                result["care_of_changed"] = True
                judged["action"] = "moved_to_care_of"
            elif self._only_repeats_place(result, value):
                # "Ashtabula, OH" under City ASHTABULA, Region OH: the record
                # already states it, in the fields it belongs in. Moving it to
                # a street line would state it twice; it is dropped.
                judged["action"] = "dropped_repeats_city_and_region"
            else:
                streets = result.get("_pp_streets")

                def held(base: str) -> Any:
                    if streets is not None and base in streets:
                        return streets[base]
                    return result.get(f"{base}_enriched") or result.get(f"{base}_original")

                lines = [held(f"street{n}") for n in range(1, 6)]
                kept = [v for v in lines if v]
                if len(kept) >= 5:
                    judged["action"] = "not_acted_no_free_street_line"
                    return
                # A line preprocessing lifted out of the street goes back in
                # front of what is left there (it was the start of that line);
                # a line that was always a name line goes after the street.
                from_street = slot in (result.get("_names_from_street") or {})
                kept = [value, *kept] if from_street else [*kept, value]
                for n in range(1, 6):
                    new = kept[n - 1] if n <= len(kept) else None
                    if new != lines[n - 1]:
                        if streets is not None:
                            streets[f"street{n}"] = new
                        result[f"street{n}_enriched"] = new
                judged["action"] = "returned_to_street" if from_street else "moved_to_street"
            orch._write(result, f"{slot}_enriched", None, orch.llm_evidence(
                ("llm_grounded",), tier=3, prompt_version=PROMPT_VERSION,
                deployment=str(getattr(sol._limits, "model", "") or ""),
                self_reported=judged.get("confidence"), source_url=judged.get("source_url"),
                rule_id=f"pilot:{slot}-{kind}-routed", extra={"moved": value, "to": judged["action"]}))
            (result.get("_names_from_street") or {}).pop(slot, None)
            # The pipeline's own marker for "this slot was emptied on purpose":
            # without it finalise restores the supplied value into the slot.
            result.setdefault("_preprocess_cleared", set()).add(slot)

        @staticmethod
        def _only_repeats_place(result: dict[str, Any], value: str) -> bool:
            """True when every word of *value* is the record's own city, region
            (code or spelled out), country or postal code."""
            from enrichment.locality import place_context

            country = result.get("country_region_key") or result.get("country")
            stated = [*place_context(result.get("city"), result.get("region") or result.get("state"), country),
                      country, result.get("postal_code"), result.get("zip")]
            known = {t for item in stated for t in re.findall(r"[a-z0-9]+", str(item or "").lower())}
            words = re.findall(r"[a-z0-9]+", value.lower())
            return bool(words) and all(w in known for w in words)

        def _apply_grounded(self, result: dict[str, Any], grounded: Any) -> None:
            if getattr(grounded, "pilot_noop", False):
                return  # Sol established nothing: the record stays as the registries left it
            before = result.get("name1_enriched")
            super()._apply_grounded(result, grounded)
            self._keep_record_legal_form(result, grounded, before)

        def _keep_record_legal_form(self, result: dict[str, Any], grounded: Any, before: Any) -> None:
            """A website names a company without its legal form; the record
            states one. "Neptune Benson, Inc." answered with the page's
            "Neptune Benson" is the same name minus information the record had,
            so the record's form stands. Only for a name read from a page — a
            registry's name is the registry's — and only when the legal form is
            the whole difference."""
            from enrichment.registry_match import _legal_forms, name_core

            after = result.get("name1_enriched")
            proposal = getattr(grounded, "name1", None)
            if not after or not before or after == before or proposal is None:
                return
            if getattr(proposal, "registry_id", None) or str(after) != str(getattr(proposal, "value", after)):
                return
            if not _legal_forms(before) or _legal_forms(after):
                return
            if [t.lower() for t in name_core(before)] != [t.lower() for t in name_core(after)]:
                return
            # As the record wrote it ("Inc." with its full stop) when that is the
            # same name; the working value has had its punctuation trimmed.
            supplied = str(result.get("name1_supplied") or result.get("name1_original") or "").strip()
            if supplied and [t.lower() for t in name_core(supplied)] == [t.lower() for t in name_core(before)]                     and _legal_forms(supplied) == _legal_forms(before):
                before = supplied
            orch._write(result, "name1_enriched", before, orch.llm_evidence(
                ("llm_grounded",), tier=3, prompt_version=PROMPT_VERSION,
                deployment=str(getattr(sol._limits, "model", "") or ""),
                self_reported=getattr(proposal, "confidence", None),
                source_url=getattr(proposal, "source_url", None),
                rule_id="pilot:name1-record-legal-form-kept", extra={"page_form": after}))
            log.setdefault(str(result.get("record_id")), {})["legal_form_kept"] = {"page_form": after, "kept": before}

        async def _maybe_resolve_website_bc(self, record: Any, result: dict[str, Any], cache: Any) -> None:
            """Where the current design searches SerpAPI for a website. The
            pilot uses Sol's answer for whatever the record still lacks, and
            every value goes through an existing checked route:

            * an identifier Sol named is looked up in its registry by that
              identifier (the Wikidata crosswalk's route and writes);
            * else Sol's registry name is looked up by name (the existing
              Tier 1 retry, with its guards and the identity check);
            * a website goes through the single domain write path and its
              ownership guard.
            """
            # No test on `enrichment_status`: it reads "failed" for every record
            # no registry has resolved yet, which is exactly the record this
            # step is for.
            name = ((result.get("_lane_inputs") or {}).get("name1") or result.get("_pp_name1") or "").strip()
            if not name:
                return
            has_id = bool(result.get("ror_id") or result.get("lei_id"))
            has_site = bool(result.get("website_url") or result.get("domain_rejected"))
            if has_id and has_site:
                return
            entry = log.setdefault(record.record_id, {})
            answer = await sol.ask(name, record.city, record.state, record.country)
            entry.setdefault("outcome", "asked_after_registry" if has_id else "asked_for_identity")
            entry.update(sol_status=answer.status, sol_name=answer.official_name,
                         sol_registry_name=answer.registry_name, sol_ror_id=answer.ror_id, sol_lei=answer.lei,
                         sol_website=answer.website, sol_source_url=answer.source_url,
                         sol_confidence=answer.confidence, sol_reasoning=answer.reasoning)
            if answer.status != "answered":
                return
            if not has_id:
                entry["registry_route"] = await self._registry_from_sol(record, result, name, answer)
            if answer.website and not (result.get("website_url") or result.get("domain_rejected")):
                decision = orch._apply_domain(result, answer.website, settings=self._settings)
                entry["website_written"] = bool(result.get("domain"))
                entry["website_refused_by"] = getattr(decision, "rejected_by", None)

        async def _registry_from_sol(self, record: Any, result: dict[str, Any], name: str, answer: Any) -> str:
            from types import SimpleNamespace

            from utils.name_identity import DIFFERENT, classify_name_change

            country_code = result.get("_tier1_country_code") or orch.country_to_iso_code(record.country)
            if answer.ror_id:
                # ROR by identifier picks an organisation without reading its
                # name, and this pointer comes from a model: the registry name
                # must not read as a different entity from the record name.
                try:
                    res = await self._ror_client.call_by_id(
                        answer.ror_id, country_code=country_code,
                        country=record.country, city=record.city, state=record.state)
                except Exception:  # noqa: BLE001
                    res = {"matched": False}
                names = [res.get("official_name"), *(res.get("name_variants") or [])]
                context = (record.city, record.state)
                if res.get("matched") and any(
                    n and classify_name_change(name, n, context) != DIFFERENT for n in names
                ):
                    item = SimpleNamespace(ror_id=answer.ror_id, lei_id=None, qid="sol")
                    if await self._crosswalk_to_ror(record, result, item, country_code):
                        return "ror_by_id"
                elif res.get("matched"):
                    return "ror_by_id_refused_different_name"
            if answer.lei and not result.get("ror_id"):
                item = SimpleNamespace(ror_id=None, lei_id=answer.lei, qid="sol")
                if await self._crosswalk_to_gleif(record, result, item, name, country_code):
                    return "lei_by_id"
            if answer.registry_name and not (result.get("ror_id") or result.get("lei_id")):
                # By name, last. Measured the other way round: asked by name
                # first, ROR's match for Michigan Tech wrote an alias
                # ("Michigan Technology University") where the identifier
                # gives the official name. And a registry name the identity
                # check reads as another entity is not looked up at all:
                # "Valero Refinery" must not become "Valero Energy Corporation".
                if classify_name_change(name, answer.registry_name, (record.city, record.state)) == DIFFERENT:
                    return "registry_name_refused_different_entity"
                await self._retry_tier1_after_canonicalisation(record, result, candidate=answer.registry_name)
                if result.get("ror_id") or result.get("lei_id"):
                    return "registry_by_name"
            return "none"

    pilot = PilotOrchestrator(settings)
    pilot._llm_client = _MainModelOff(pilot._llm_client)
    pilot._search_client = _SearchOff()
    pilot._serp_cache = SerpCache(disk=None)
    if page_fetcher is not None:
        pilot._page_fetcher = page_fetcher
    return pilot


# ---------------------------------------------------------------------------
# run
# ---------------------------------------------------------------------------

#: A Sol call that did not get an answer for a reason a retry can cure: the
#: service failed or throttled ("error"), or the spend limit was reached.
_RETRYABLE = ("error", "budget")


def failed_record_ids(log: dict[str, dict[str, Any]]) -> list[str]:
    """Records whose organisation call or any department-line call failed."""
    return [
        rid for rid, entry in log.items()
        if entry.get("sol_status") in _RETRYABLE
        or any((d or {}).get("status") in _RETRYABLE for d in (entry.get("dept") or {}).values())
        or (entry.get("rename") or {}).get("status") in _RETRYABLE
        or (entry.get("spelling") or {}).get("status") in _RETRYABLE
    ]


async def run(args: argparse.Namespace, *, sol_search: Any = None, page_fetcher: Any = None,
              sol_store: Any = None) -> dict[str, Any]:
    if args.frozen:
        os.environ["CACHE_FROZEN"] = "true"

    from dotenv import load_dotenv

    load_dotenv(_ROOT / ".env")

    from api.models import EnrichmentOptions
    from api.routes import _parse_xlsx, _rows_to_records
    from config import Settings
    from vat.costs import PriceTable
    from vat.llm_cache import CostMeter, VatLLM

    settings = Settings()
    headers, row_dicts = _parse_xlsx(Path(args.input).read_bytes())
    if args.limit:
        row_dicts = row_dicts[: args.limit]
    records = _rows_to_records(row_dicts)
    print(f"{len(records)} records parsed from {args.input}")

    log: dict[str, dict[str, Any]] = {}
    meter = CostMeter(PriceTable.load(), deployment=args.model, budget=float(args.max_usd))
    # Built before the orchestrator only to hold the resolver; the store is
    # attached below, once the run's evidence cache exists.
    sol = SolResolver(None, meter, model=args.model, effort=args.effort)
    pilot = build_pilot_orchestrator(settings, sol, log, page_fetcher=page_fetcher)
    cache_dir = Path(args.sol_cache)
    cache_dir = cache_dir if cache_dir.is_absolute() else _ROOT / cache_dir
    store = sol_store or pilot._evidence_cache.namespace("pilot_sol", directory=str(cache_dir))
    sol._llm = VatLLM(store, search=sol_search)

    options = EnrichmentOptions(max_concurrency=args.concurrency)
    model_usage = ModelUsage()
    results: dict[str, dict[str, Any]] = {}
    batch_summary: dict[str, Any] = {}
    prior_seconds = prior_sol_usd = 0.0
    prior_serp = 0
    retry_log: list[dict[str, Any]] = []
    previous = None
    if getattr(args, "retry_failed", None):
        # Start from a finished run: its results, its record log and its calls.
        # Nothing is run again except the records whose Sol call failed.
        prev_path = Path(args.retry_failed)
        previous = json.loads((prev_path if prev_path.is_absolute() else _ROOT / prev_path).read_text(encoding="utf-8"))
        known = {r.record_id for r in records}
        results = {str(r["record_id"]): r for r in previous["results"]}
        if set(results) != known:
            raise SystemExit("--retry-failed: that run is not of this workbook (the record ids differ)")
        batch_summary = previous.get("summary") or {}
        log.update((previous.get("pilot") or {}).get("records") or {})
        sol.calls.extend((previous.get("pilot") or {}).get("sol_calls") or [])
        sol.dept_calls.extend((previous.get("pilot") or {}).get("dept_calls") or [])
        sol.status_calls.extend((previous.get("pilot") or {}).get("status_calls") or [])
        sol.spell_calls.extend((previous.get("pilot") or {}).get("spell_calls") or [])
        prior = (previous.get("pilot") or {}).get("summary") or {}
        prior_seconds = float(prior.get("seconds") or 0.0)
        prior_cost = prior.get("cost") or {}
        prior_sol_usd = float(prior_cost.get("sol_usd") or prior.get("new_spend_usd") or 0.0)
        prior_serp = int(prior_cost.get("serpapi_searches") or 0)
        for deployment, row in (prior_cost.get("models") or {}).items():
            model_usage.by_deployment[deployment] = {
                k: int(row.get(k) or 0) for k in ("calls", "input_tokens", "cached_tokens", "output_tokens")}

    model_usage.install()
    started = time.time()
    try:
        if previous is None:
            response = await pilot.enrich_batch(records, options)
            results = {r.record_id: r.model_dump(by_alias=False) for r in response.results}
            batch_summary = response.summary.model_dump()
        # Retry rounds: only the records whose Sol call failed. A failed call is
        # not recorded, so it goes out again; everything that did answer replays
        # from the cache. The first round of a --retry-failed run does not wait.
        rounds = max(0, int(getattr(args, "retry_rounds", 0) or 0))
        if previous is not None:
            rounds = max(1, rounds)
        for round_no in range(1, rounds + 1):
            failed = set(failed_record_ids(log))
            if not failed:
                break
            if not (previous is not None and round_no == 1):
                await asyncio.sleep(max(0.0, float(getattr(args, "retry_wait", 0) or 0)))
            # The failed calls are replaced by this round's; the in-process memo
            # would otherwise hand the same failure back.
            sol.calls[:] = [c for c in sol.calls if c.get("status") not in _RETRYABLE]
            sol.dept_calls[:] = [c for c in sol.dept_calls if c.get("status") not in _RETRYABLE]
            sol.status_calls[:] = [c for c in sol.status_calls if c.get("status") not in _RETRYABLE]
            sol._answers.clear()
            sol._dept_answers.clear()
            sol._status_answers.clear()
            sol.spell_calls[:] = [c for c in sol.spell_calls if c.get("status") not in _RETRYABLE]
            sol._spell_answers.clear()
            marks = len(sol.calls), len(sol.dept_calls), len(sol.status_calls), len(sol.spell_calls)
            for rid in failed:
                log.pop(rid, None)
            again = await pilot.enrich_batch([r for r in records if r.record_id in failed], options)
            for r in again.results:
                results[r.record_id] = r.model_dump(by_alias=False)
            # A replayed answer of a retried record is already in the lists.
            sol.calls[marks[0]:] = [c for c in sol.calls[marks[0]:] if not c.get("from_cache")]
            sol.dept_calls[marks[1]:] = [c for c in sol.dept_calls[marks[1]:] if not c.get("from_cache")]
            sol.status_calls[marks[2]:] = [c for c in sol.status_calls[marks[2]:] if not c.get("from_cache")]
            sol.spell_calls[marks[3]:] = [c for c in sol.spell_calls[marks[3]:] if not c.get("from_cache")]
            still = failed_record_ids(log)
            retry_log.append({"round": round_no, "records_retried": len(failed), "still_failed": len(still)})
            print(f"retry round {round_no}: {len(failed)} records retried, {len(still)} still failed")
    finally:
        model_usage.uninstall()
        await sol._llm.aclose()
    elapsed = prior_seconds + time.time() - started

    live = [c for c in sol.calls if c["status"] in ("answered", "no_answer", "error") and not c["from_cache"]]
    summary = {
        "prompt_version": PROMPT_VERSION,
        "deployment": args.model,
        "reasoning_effort": args.effort,
        "records": len(records),
        "seconds": round(elapsed, 1),
        "sol_organisations_asked": len(sol.calls),
        "sol_live_calls": len(live),
        "sol_cache_replays": sum(1 for c in sol.calls if c["from_cache"]),
        "sol_skipped_for_budget": sum(1 for c in sol.calls if c["status"] == "budget"),
        "sol_errors": sum(1 for c in sol.calls if c["status"] == "error"),
        "dept_lines_asked": len(sol.dept_calls),
        "dept_live_calls": sum(1 for c in sol.dept_calls
                               if c["status"] in ("answered", "error") and not c["from_cache"]),
        "dept_cache_replays": sum(1 for c in sol.dept_calls if c["from_cache"]),
        "dept_skipped_for_budget": sum(1 for c in sol.dept_calls if c["status"] == "budget"),
        "dept_errors": sum(1 for c in sol.dept_calls if c["status"] == "error"),
        "rename_checks_asked": len(sol.status_calls),
        "rename_live_calls": sum(1 for c in sol.status_calls
                                 if c["status"] in ("answered", "error") and not c["from_cache"]),
        "rename_errors": sum(1 for c in sol.status_calls if c["status"] == "error"),
        "rename_cost_usd": round(sum(c["usd"] for c in sol.status_calls), 4),
        "records_flagged_renamed_or_acquired": sorted(  # confirmed on a page, or reported only
            rid for rid, e in log.items() if str((e.get("rename") or {}).get("outcome") or "").startswith("flagged")),
        "spelling_checks_asked": len(sol.spell_calls),
        "spelling_cost_usd": round(sum(c["usd"] for c in sol.spell_calls), 4),
        "records_with_a_cut_word_completed": sorted(
            rid for rid, e in log.items() if (e.get("spelling") or {}).get("written")),
        "new_spend_usd": round(meter.spent, 4),
        "cost_incl_replays_usd": round(
            sum(c["usd"] for c in sol.calls + sol.dept_calls + sol.status_calls + sol.spell_calls), 4),
        "spend_limit_usd": float(args.max_usd),
        "main_model_calls_refused": pilot._llm_client.refused,
        "preprocessing_model_calls": pilot._llm_client.preprocessing_calls,
        "address_stage_model_calls": pilot._llm_client.address_stage_calls,
        "serpapi_calls_refused": pilot._search_client.refused,
        "price_table": meter.table.stamp,
        "retry_rounds": retry_log,
        "records_with_a_failed_sol_call": sorted(failed_record_ids(log)),
    }
    summary["cost"] = cost_estimate(
        model_usage, records=len(records),
        # The cache counts a search before the pilot refuses it or answers it itself; neither reached SerpAPI.
        serpapi_searches=max(0, int((getattr(pilot._evidence_cache, "network_calls_by_namespace", None) or {}).get("serp", 0)) - int(pilot._search_client.refused) - int(getattr(pilot._search_client, "offered", 0))) + prior_serp,
        sol_new_usd=prior_sol_usd + float(meter.spent), sol_incl_replays_usd=float(summary["cost_incl_replays_usd"]))
    out = {
        # The batch summary is the first pass's; retried records are not re-counted in it.
        "summary": batch_summary,
        "pilot": {"summary": summary, "records": log, "sol_calls": sol.calls, "dept_calls": sol.dept_calls,
                  "status_calls": sol.status_calls, "spell_calls": sol.spell_calls},
        "inputs": [{"record_id": r.record_id, "name1": r.name1, "city": r.city} for r in records],
        "results": [results[r.record_id] for r in records],
    }
    path = Path(args.json_out)
    path = path if path.is_absolute() else _ROOT / path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(out, indent=1, default=str), encoding="utf-8")
    print(json.dumps({k: v for k, v in summary.items() if k != "cost"}, indent=2))
    print("\n".join(_print_cost("COST, NEW DESIGN", summary["cost"])))
    print(f"json -> {path}")
    return out


async def run_old(args: argparse.Namespace) -> dict[str, Any]:
    """The current design, unchanged, on the same workbook, with the count of
    answers it had to fetch (model, SerpAPI, pages, registries)."""
    from api.models import EnrichmentOptions
    from api.routes import _parse_xlsx, _rows_to_records
    from config import Settings, llm_model
    from enrichment.orchestrator import Orchestrator

    settings = Settings()
    _headers, row_dicts = _parse_xlsx(Path(args.input).read_bytes())
    if args.limit:
        row_dicts = row_dicts[: args.limit]
    records = _rows_to_records(row_dicts)
    print(f"{len(records)} records parsed from {args.input}; model {llm_model()}")
    orchestrator = Orchestrator(settings)
    model_usage = ModelUsage()
    model_usage.install()
    started = time.time()
    try:
        response = await orchestrator.enrich_batch(records, EnrichmentOptions(max_concurrency=args.concurrency))
    finally:
        model_usage.uninstall()
    cache = orchestrator._evidence_cache
    summary = {
        "deployment": llm_model(),
        "records": len(records),
        "seconds": round(time.time() - started, 1),
        "network_calls": cache.network_calls,
        "network_calls_by_namespace": dict(cache.network_calls_by_namespace),
        "cache_hits": cache.hits,
    }
    summary["cost"] = cost_estimate(
        model_usage, records=len(records),
        serpapi_searches=int(dict(cache.network_calls_by_namespace).get("serp", 0)))
    out = {
        "summary": response.summary.model_dump(),
        "old": {"summary": summary},
        "inputs": [{"record_id": r.record_id, "name1": r.name1, "city": r.city} for r in records],
        "results": [r.model_dump(by_alias=False) for r in response.results],
    }
    path = Path(args.json_out)
    path = path if path.is_absolute() else _ROOT / path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(out, indent=1, default=str), encoding="utf-8")
    print(json.dumps({k: v for k, v in summary.items() if k != "cost"}, indent=2))
    print("\n".join(_print_cost("COST, OLD DESIGN", summary["cost"])))
    print(f"json -> {path}")
    return out


# ---------------------------------------------------------------------------
# cost estimate (both designs)
# ---------------------------------------------------------------------------

#: USD per 1M tokens (input, cached input, output): OpenAI's published list
#: prices, read 2026-11-24. Matched on the deployment's name, most specific
#: first. Sol is not here: its calls are priced by the VAT price table
#: (config/vat_prices.yaml) through the Sol meter.
MODEL_PRICES_PER_1M: tuple[tuple[str, tuple[float, float, float]], ...] = (
    ("5.4-mini", (0.75, 0.075, 4.50)),
    ("5.4", (2.50, 0.25, 15.00)),
)
#: SerpAPI plan: 15,000 searches for $150.
SERPAPI_USD_PER_SEARCH = 150.0 / 15000


def _model_price(deployment: str) -> tuple[float, float, float] | None:
    name = str(deployment or "").lower()
    return next((price for key, price in MODEL_PRICES_PER_1M if key in name), None)


class ModelUsage:
    """Token counts of every request the pipeline's own model client sends
    (the main model and the helper model), per deployment. Only requests that
    reach the service are counted: an answer replayed from the cache cost
    nothing in this run and is not here."""

    def __init__(self) -> None:
        self.by_deployment: dict[str, dict[str, int]] = {}
        self._restore: Any = None

    def note(self, deployment: str, usage: Any) -> None:
        def get(obj: Any, *names: str) -> int:
            for n in names:
                v = getattr(obj, n, None) if obj is not None else None
                if v is not None:
                    return int(v or 0)
            return 0

        row = self.by_deployment.setdefault(
            str(deployment or "?"), {"calls": 0, "input_tokens": 0, "cached_tokens": 0, "output_tokens": 0})
        row["calls"] += 1
        row["input_tokens"] += get(usage, "prompt_tokens", "input_tokens")
        row["output_tokens"] += get(usage, "completion_tokens", "output_tokens")
        details = (getattr(usage, "prompt_tokens_details", None) or getattr(usage, "input_tokens_details", None)
                   if usage is not None else None)
        row["cached_tokens"] += get(details, "cached_tokens")

    def install(self) -> None:
        from llm.openai_client import OpenAIClient

        original = OpenAIClient._get_client
        usage = self

        def wrap(resource: Any) -> None:
            create = resource.create

            async def metered(*args: Any, **kwargs: Any) -> Any:
                response = await create(*args, **kwargs)
                try:
                    usage.note(kwargs.get("model") or getattr(response, "model", ""), getattr(response, "usage", None))
                except Exception:  # noqa: BLE001 - counting must never fail a call
                    pass
                return response

            resource.create = metered

        def metered_client(self: Any) -> Any:
            client = original(self)
            if not getattr(client, "_pilot_metered", False):
                for resource in (getattr(getattr(client, "chat", None), "completions", None),
                                 getattr(client, "responses", None)):
                    if resource is not None and hasattr(resource, "create"):
                        wrap(resource)
                client._pilot_metered = True
            return client

        OpenAIClient._get_client = metered_client
        self._restore = lambda: setattr(OpenAIClient, "_get_client", original)

    def uninstall(self) -> None:
        if self._restore:
            self._restore()
            self._restore = None


def cost_estimate(usage: ModelUsage, *, records: int, serpapi_searches: int = 0,
                  sol_new_usd: float = 0.0, sol_incl_replays_usd: float = 0.0) -> dict[str, Any]:
    """What this run cost, and what the same work costs with nothing cached.

    * models: tokens the pipeline's own client sent this run, at list price;
    * serpapi: searches that reached SerpAPI this run;
    * sol: the Sol meter's figures (tokens + its web-search tool calls).

    `total_usd` is this run's new spend. `total_if_nothing_cached_usd` swaps
    Sol's new spend for its cost including replayed answers; the other lines
    have no replay price recorded, so on a warm cache they are understated.
    """
    models: dict[str, Any] = {}
    unpriced: list[str] = []
    model_usd = 0.0
    for deployment, row in sorted(usage.by_deployment.items()):
        price = _model_price(deployment)
        usd = None
        if price is None:
            unpriced.append(deployment)
        else:
            fresh = max(0, row["input_tokens"] - row["cached_tokens"])
            usd = (fresh * price[0] + row["cached_tokens"] * price[1] + row["output_tokens"] * price[2]) / 1e6
            model_usd += usd
        models[deployment] = {**row, "usd": None if usd is None else round(usd, 4)}
    serp_usd = serpapi_searches * SERPAPI_USD_PER_SEARCH
    total = model_usd + serp_usd + sol_new_usd
    cold = model_usd + serp_usd + max(sol_new_usd, sol_incl_replays_usd)
    n = max(1, records)
    return {
        "records": records,
        "models": models,
        "models_usd": round(model_usd, 4),
        "serpapi_searches": serpapi_searches,
        "serpapi_usd": round(serp_usd, 4),
        "sol_usd": round(sol_new_usd, 4),
        "sol_incl_replays_usd": round(sol_incl_replays_usd, 4),
        "total_usd": round(total, 4),
        "total_if_nothing_cached_usd": round(cold, 4),
        "usd_per_record": round(cold / n, 4),
        "usd_per_10k_records": round(cold / n * 10000, 2),
        "unpriced_deployments": unpriced,
        "prices": {"per_1m_tokens_input_cached_output": dict(MODEL_PRICES_PER_1M),
                   "serpapi_usd_per_search": SERPAPI_USD_PER_SEARCH, "source": "OpenAI list prices, 2026-11-24"},
    }


def _print_cost(title: str, cost: dict[str, Any]) -> list[str]:
    lines = [title]
    for deployment, row in (cost.get("models") or {}).items():
        usd = "no price" if row.get("usd") is None else f"${row['usd']:.4f}"
        lines.append(f"  {deployment}: {row['calls']} calls, {row['input_tokens']} in "
                     f"({row['cached_tokens']} cached), {row['output_tokens']} out -> {usd}")
    lines.append(f"  SerpAPI: {cost.get('serpapi_searches')} searches -> ${cost.get('serpapi_usd'):.4f}")
    if cost.get("sol_incl_replays_usd"):
        lines.append(f"  Sol: ${cost.get('sol_usd'):.4f} new, ${cost.get('sol_incl_replays_usd'):.4f} including replayed answers")
    lines.append(f"  this run: ${cost.get('total_usd'):.4f}    with nothing cached: ${cost.get('total_if_nothing_cached_usd'):.4f}")
    lines.append(f"  per record: ${cost.get('usd_per_record'):.4f}    per 10,000 records: ${cost.get('usd_per_10k_records'):.2f}")
    if cost.get("unpriced_deployments"):
        lines.append(f"  NOT PRICED (no list price in the script): {', '.join(cost['unpriced_deployments'])}")
    return lines


# ---------------------------------------------------------------------------
# compare
# ---------------------------------------------------------------------------

def _fold(value: Any) -> str:
    return " ".join(re.sub(r"[^\w]+", " ", str(value or "").casefold()).split())


def _expected_names(reference: str | None, column: str = "Name 1") -> dict[str, str]:
    if not reference:
        return {}
    import openpyxl

    ws = openpyxl.load_workbook(reference, read_only=True)["Reference"]
    rows = list(ws.iter_rows(values_only=True))
    head = rows[0]
    out: dict[str, str] = {}
    for row in rows[1:]:
        cells = dict(zip(head, row))
        if cells.get("row_kind") == "EXPECTED" and cells.get("Customer") is not None:
            out[str(cells["Customer"])] = str(cells.get(column) or "")
    return out


def _name1_flagged(result: dict[str, Any]) -> bool:
    return any(str(f).strip().lower() in ("name 1", "name1") for f in result.get("flagged_fields") or [])


def compare(args: argparse.Namespace) -> str:
    old = json.loads(Path(args.old).read_text(encoding="utf-8"))
    new = json.loads(Path(args.new).read_text(encoding="utf-8"))
    expected = _expected_names(args.reference)
    old_by = {str(r["record_id"]): r for r in old["results"]}
    new_by = {str(r["record_id"]): r for r in new["results"]}
    inputs = {str(i["record_id"]): i for i in new.get("inputs") or []}
    ids = [i for i in new_by if i in old_by]
    lines: list[str] = []
    w = lines.append

    w(f"records in both runs: {len(ids)}  (old {len(old_by)}, new {len(new_by)})")
    w(f"old: {args.old}")
    w(f"new: {args.new}")
    old_run = (old.get("old") or {}).get("summary") or {}
    if old_run:
        w("")
        w("CURRENT DESIGN, ANSWERS FETCHED THIS RUN (not replayed from the cache)")
        w(f"  model: {old_run.get('deployment')}   seconds: {old_run.get('seconds')}")
        for key, n in sorted((old_run.get("network_calls_by_namespace") or {}).items()):
            w(f"  {key}: {n}")
    pilot = (new.get("pilot") or {}).get("summary") or {}
    old_cost = ((old.get("old") or {}).get("summary") or {}).get("cost")
    new_cost = pilot.get("cost")
    if old_cost or new_cost:
        w("")
        w("COST ESTIMATE (list prices; a design run before the meter existed has no figures)")
        for title, cost in (("  OLD DESIGN", old_cost), ("  NEW DESIGN", new_cost)):
            if cost:
                for line in _print_cost(title, cost):
                    w("  " + line if line != title else line)
            else:
                w(f"{title}: not measured")
        if old_cost and new_cost:
            a, b = old_cost["usd_per_record"], new_cost["usd_per_record"]
            w(f"  new design per record is {b / a:.2f}x the old design's" if a else "  old design cost is zero (all cached)")
    if pilot:
        w("")
        w("NEW DESIGN, CALLS AND COST")
        for key in ("sol_organisations_asked", "sol_live_calls", "sol_cache_replays", "sol_skipped_for_budget",
                    "sol_errors", "dept_lines_asked", "dept_live_calls", "dept_cache_replays",
                    "dept_skipped_for_budget", "dept_errors", "new_spend_usd", "cost_incl_replays_usd", "main_model_calls_refused",
                    "address_stage_model_calls", "serpapi_calls_refused"):
            w(f"  {key}: {pilot.get(key)}")
        outcomes: dict[str, int] = {}
        for entry in ((new.get("pilot") or {}).get("records") or {}).values():
            outcomes[entry.get("outcome", "?")] = outcomes.get(entry.get("outcome", "?"), 0) + 1
        w("  outcome of the Sol step, per record reaching it:")
        for key, n in sorted(outcomes.items(), key=lambda kv: -kv[1]):
            w(f"    {n:4d}  {key}")
        kinds: dict[str, int] = {}
        dept_outcomes: dict[str, int] = {}
        findings: list[str] = []
        for rid, entry in ((new.get("pilot") or {}).get("records") or {}).items():
            for slot, d in (entry.get("dept") or {}).items():
                kinds[d.get("kind") or d.get("status") or "?"] = kinds.get(d.get("kind") or d.get("status") or "?", 0) + 1
                dept_outcomes[d.get("outcome", d.get("status", "?"))] = dept_outcomes.get(d.get("outcome", d.get("status", "?")), 0) + 1
                if d.get("kind") in ("continuation_of_name1", "other_organisation", "person", "care_of", "address"):
                    findings.append(f"     {rid}  {slot}={d.get('input')!r}  Name 1={inputs.get(rid, {}).get('name1')!r}: "
                                    f"{d.get('kind')} [{d.get('action') or 'reported only'}] ({d.get('reasoning')})")
        if kinds:
            w("  department lines, what Sol said each one is:")
            for key, n in sorted(kinds.items(), key=lambda kv: -kv[1]):
                w(f"    {n:4d}  {key}")
            w("  department lines, what the pipeline's lane did with the answer:")
            for key, n in sorted(dept_outcomes.items(), key=lambda kv: -kv[1]):
                w(f"    {n:4d}  {key}")
            w(f"  lines Sol says are not a department, and what was done with each ({len(findings)}):")
            lines.extend(findings)

    if expected:
        w("")
        w("NAME 1 AGAINST THE REFERENCE (case and punctuation ignored)")
        scored = [i for i in ids if i in expected]
        ok_old = {i for i in scored if _fold(old_by[i].get("name1_enriched")) == _fold(expected[i])}
        ok_new = {i for i in scored if _fold(new_by[i].get("name1_enriched")) == _fold(expected[i])}
        w(f"  scored records: {len(scored)}")
        w(f"  old correct: {len(ok_old)}    new correct: {len(ok_new)}")
        w(f"  both correct: {len(ok_old & ok_new)}   only old: {len(ok_old - ok_new)}   "
          f"only new: {len(ok_new - ok_old)}   neither: {len(set(scored) - ok_old - ok_new)}")
        for title, group in (("only OLD correct", ok_old - ok_new), ("only NEW correct", ok_new - ok_old),
                             ("NEITHER correct", set(scored) - ok_old - ok_new)):
            w(f"  -- {title} ({len(group)})")
            for i in sorted(group):
                w(f"     {i}  input={inputs.get(i, {}).get('name1')!r}")
                w(f"        expected={expected[i]!r}")
                w(f"        old={old_by[i].get('name1_enriched')!r}  new={new_by[i].get('name1_enriched')!r}")

    for column, key in (("Name 2", "name2_enriched"), ("Name 3", "name3_enriched")):
        want = _expected_names(args.reference, column) if args.reference else {}
        if not want:
            continue
        w("")
        w(f"{column.upper()} AGAINST THE REFERENCE (case and punctuation ignored; an empty expected value counts)")
        scored = [i for i in ids if i in want]
        filled = [i for i in scored if _fold(want[i])]
        ok_old = {i for i in scored if _fold(old_by[i].get(key)) == _fold(want[i])}
        ok_new = {i for i in scored if _fold(new_by[i].get(key)) == _fold(want[i])}
        w(f"  scored records: {len(scored)}  (expected value present on {len(filled)})")
        w(f"  old correct: {len(ok_old)}    new correct: {len(ok_new)}")
        w(f"  where a value is expected: old correct {len(ok_old & set(filled))}   new correct {len(ok_new & set(filled))}")
        w(f"  both correct: {len(ok_old & ok_new)}   only old: {len(ok_old - ok_new)}   "
          f"only new: {len(ok_new - ok_old)}   neither: {len(set(scored) - ok_old - ok_new)}")
        for title, group in (("only OLD correct", ok_old - ok_new), ("only NEW correct", ok_new - ok_old),
                             ("NEITHER correct", set(scored) - ok_old - ok_new)):
            w(f"  -- {title} ({len(group)})")
            for i in sorted(group):
                w(f"     {i}  expected={want[i]!r}")
                w(f"        old={old_by[i].get(key)!r}  new={new_by[i].get(key)!r}")

    for label, key in (("ROR ID", "ror_id"), ("LEI", "lei_id"), ("DOMAIN", "domain"),
                       ("DEPARTMENT DOMAIN", "department_domain")):
        w("")
        w(f"{label} (no reference values: the two designs against each other)")
        both = [i for i in ids if old_by[i].get(key) and new_by[i].get(key)]
        same = [i for i in both if _fold(old_by[i][key]) == _fold(new_by[i][key])]
        differ = [i for i in both if i not in same]
        only_old = [i for i in ids if old_by[i].get(key) and not new_by[i].get(key)]
        only_new = [i for i in ids if new_by[i].get(key) and not old_by[i].get(key)]
        w(f"  old has: {len(both) + len(only_old)}   new has: {len(both) + len(only_new)}")
        w(f"  same value: {len(same)}   different value: {len(differ)}   "
          f"only old: {len(only_old)}   only new: {len(only_new)}")
        for title, group in (("different value", differ), ("only OLD", only_old), ("only NEW", only_new)):
            if group:
                w(f"  -- {title} ({len(group)})")
            for i in group:
                w(f"     {i}  {inputs.get(i, {}).get('name1')!r}: old={old_by[i].get(key)!r} new={new_by[i].get(key)!r}")

    w("")
    w("REVIEW LOAD (the new arm leaves departments to no model, so only the Name 1 line is comparable)")
    w(f"  flagged on Name 1: old {sum(_name1_flagged(old_by[i]) for i in ids)}   "
      f"new {sum(_name1_flagged(new_by[i]) for i in ids)}")
    w(f"  flagged for review at all: old {sum(bool(old_by[i].get('flag_for_review')) for i in ids)}   "
      f"new {sum(bool(new_by[i].get('flag_for_review')) for i in ids)}")
    w(f"  failed records: old {sum(old_by[i].get('enrichment_status') == 'failed' for i in ids)}   "
      f"new {sum(new_by[i].get('enrichment_status') == 'failed' for i in ids)}")

    text = "\n".join(lines) + "\n"
    if args.out:
        path = Path(args.out)
        path = path if path.is_absolute() else _ROOT / path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        print(f"report -> {path}")
    return text


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="command", required=True)
    r = sub.add_parser("run", help="Run the new design on a workbook.")
    r.add_argument("input")
    r.add_argument("--json", dest="json_out", required=True)
    r.add_argument("--max-usd", type=float, required=True,
                   help="Spend limit for live Sol calls; no further call is started once it is "
                        "reached. 0: no Sol call at all (registries only, to count what Sol would be asked).")
    r.add_argument("--limit", type=int, default=None, help="Only the first N rows.")
    r.add_argument("--concurrency", type=int, default=4)
    r.add_argument("--effort", default="medium", help="Sol reasoning effort.")
    r.add_argument("--model", default="MDM_gpt-6-sol",
                   help="The deployment for the web-search call. It must be in config/vat_prices.yaml.")
    r.add_argument("--sol-cache", default="logs/pilot/sol_cache",
                   help="Where Sol's answers are recorded, so a re-run replays them at no cost.")
    r.add_argument("--frozen", action="store_true",
                   help="CACHE_FROZEN: no network at all; anything not recorded is a miss.")
    r.add_argument("--retry-rounds", type=int, default=2,
                   help="After the run, retry only the records whose Sol call failed, up to this many times.")
    r.add_argument("--retry-wait", type=float, default=90.0,
                   help="Seconds to wait before a retry round (lets a rate limit or an outage pass).")
    r.add_argument("--retry-failed", default=None, metavar="RUN.json",
                   help="Do not run the workbook: take this earlier run of the same workbook and re-run "
                        "only its records whose Sol call failed, writing the merged result to --json.")
    o = sub.add_parser("old", help="Run the current design, unchanged, on a workbook.")
    o.add_argument("input")
    o.add_argument("--json", dest="json_out", required=True)
    o.add_argument("--limit", type=int, default=None)
    o.add_argument("--concurrency", type=int, default=5)
    c = sub.add_parser("compare", help="Compare a new-design run with a current-design run.")
    c.add_argument("--old", required=True)
    c.add_argument("--new", required=True)
    c.add_argument("--reference", default=None, help="The solved reference workbook (expected Name 1).")
    c.add_argument("--out", default=None)
    return ap


def main() -> None:
    args = _parser().parse_args()
    if args.command == "run":
        asyncio.run(run(args))
    elif args.command == "old":
        asyncio.run(run_old(args))
    else:
        print(compare(args))


if __name__ == "__main__":
    main()
