"""The record call: one model call per record, with web search when needed.

The design (``ENRICHMENT_RESOLVER=sol``):

1. Rules first. Preprocessing settles what it can and marks those lines
   locked (``enrichment.pipeline.locks``).
2. References next. ROR, GLEIF and Wikidata are asked, with every guard.
3. Only then, and only when something is still open, ONE call to the web
   search model for the record. The same prompt and the same answer shape
   cover everything a model used to be asked in separate calls:

   * who the organisation in Name 1 is (official name, website, the page that
     states the name, whether it was renamed or taken over);
   * whether Name 1 is a person, and if so where that person works;
   * what each open name line is (the rest of a name cut at the field width,
     a department, an address, a care-of line, another name for Name 1 ...).

   Web search is switched on only when the organisation itself is unknown or
   a person's employer has to be found. A record whose organisation a
   registry already identified, and that only has a line to classify, gets
   the same call with search off.
4. Every answer is checked in code before it is written (the caller does
   that: the cited page is fetched and must state the name, then the
   pipeline's own guards and the registries are asked again).

What is stored and reused:

* the organisation part of an answer, under the name as it stands after the
  rules (overflow joined) + city + region + country, for
  ``ENRICHMENT_SOL_ORG_TTL_DAYS``. A later record of the same organisation
  costs no search;
* every call, under its exact prompt (the web-search client's own cache), so a
  re-run replays instead of paying again.

This module asks and parses. It writes nothing to a record.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from enrichment.names.name_slots import DEPT_SLOTS, NAME_SLOTS

logger = logging.getLogger(__name__)

PROMPT_VERSION = "sol-record-call-v1"

# ── Vocabulary ──────────────────────────────────────────────────────────────

KIND_CONTINUATION = "continuation"
KIND_DEPARTMENT = "department"
KIND_SUB_ENTITY = "sub_entity"
KIND_OTHER_ORG = "other_organisation"
KIND_ALIAS = "alias_of_name1"
KIND_PERSON = "person"
KIND_CARE_OF = "care_of"
KIND_ADDRESS = "address"
KIND_NOISE = "noise"
KIND_UNKNOWN = "unknown"

LINE_KINDS: tuple[str, ...] = (
    KIND_CONTINUATION,
    KIND_DEPARTMENT,
    KIND_SUB_ENTITY,
    KIND_OTHER_ORG,
    KIND_ALIAS,
    KIND_PERSON,
    KIND_CARE_OF,
    KIND_ADDRESS,
    KIND_NOISE,
    KIND_UNKNOWN,
)
NAME1_KINDS: tuple[str, ...] = ("organisation", "person", "unknown")
RELATIONS: tuple[str, ...] = (
    "same",
    "renamed",
    "acquired_or_merged",
    "closed",
    "unknown",
)
#: The relations that mean the record's name is no longer the one in use.
SUPERSEDING: dict[str, str] = {
    "renamed": "renamed",
    "acquired_or_merged": "acquired or merged",
}
BANDS: tuple[str, ...] = ("high", "medium", "low")

#: ``SolAnswer.status`` values.
ANSWERED = "answered"
FAILED = "failed"
FROZEN_MISS = "frozen_miss"
BUDGET = "budget"

SYSTEM_PROMPT = """\
You help clean one customer master data record. The record has up to five
name lines and an address. "Name 1" should hold the organisation; the lines
below it hold departments, sites and whatever else was typed there. Name
fields are narrow, so a long name is often cut and continued on the next line.

Rules and registries have already been applied. You are asked only what they
left open; the user message says exactly what that is. Every answer you give
is checked afterwards in code against the page you cite and against the ROR
and GLEIF registries, so give your best answer with an honest confidence
instead of withholding it. "confidence" is always high, medium or low.

A. "name1_kind": what Name 1 is. "organisation", "person" (Name 1 is only a
   person's name), or "unknown".

B. "organisation": only when the user message asks you to identify the
   organisation. Otherwise every field in it is null and "relation" is
   "unknown".
   1. Answer for the entity the record names, at the record's location. Never
      replace it with its parent company, a subsidiary, a successor or a
      similarly named organisation.
   2. "official_name": the organisation's name exactly as it writes it on its
      own website (page title, main heading or footer), copied character for
      character from a page you opened. When a line below Name 1 continues
      the name, the official name is the name of the whole thing.
   3. "website": the organisation's own homepage. Never a directory, a social
      network, a marketplace, a news article or Wikipedia.
   4. "source_url": the page you opened on which "official_name" is written.
   5. "relation": what has become of the organisation the record names.
      "same": it still operates under the record's name (a new owner alone,
      with the name still in use, is "same"). "renamed": the same organisation
      now uses another name. "acquired_or_merged": it was taken over by or
      merged into another organisation and now operates under that
      organisation's name. "closed": it ceased operating and nothing replaced
      it. "unknown" when you cannot tell.
   6. "current_name" and "current_name_url": only for "renamed" and
      "acquired_or_merged": the name in use today, copied from the page you
      opened, and that page. Null for every other relation.
   7. Leave every field null when Name 1 is a person or nothing identifies an
      organisation.

C. "person_affiliation": only when Name 1 is a person. "institution": the
   organisation that person works for at the record's location, by its full
   official name. "department": their department there, when a page states
   it. Null when Name 1 is not a person or you cannot find it. Never guess an
   employer from the name alone.

D. "lines": one entry for each line the user message lists under "Lines to
   judge", and for no other line. "slot" is the line's label exactly as
   given. "kind" is what the line is:
   - "continuation": the line continues the name line directly above it (one
     name cut at the field width; the two lines read as one name);
   - "department": a department, institute, school, lab, division, clinic or
     site that belongs to the organisation in Name 1;
   - "sub_entity": a separately established body with its own identity that
     sits under or beside the organisation (a hospital of a university, a
     national lab's centre, a subsidiary company);
   - "other_organisation": an organisation that is not part of the one in
     Name 1;
   - "alias_of_name1": another name for the same organisation (a former name,
     a repeat, an abbreviation of it);
   - "person": a person's name;
   - "care_of": a c/o or attention line;
   - "address": a building, room, street, mail stop, site or delivery point,
     not a named unit;
   - "noise": nothing usable;
   - "unknown": you cannot tell.
   Lines listed under "Settled by rules" are context only. Never return an
   entry for them.

E. "reasoning": one short sentence.

Answer with the JSON object only.
"""

_NULLABLE_STRING = {"type": ["string", "null"]}
_BAND = {"type": "string", "enum": list(BANDS)}

SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "name1_kind": {"type": "string", "enum": list(NAME1_KINDS)},
        "organisation": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "official_name": _NULLABLE_STRING,
                "website": _NULLABLE_STRING,
                "source_url": _NULLABLE_STRING,
                "relation": {"type": "string", "enum": list(RELATIONS)},
                "current_name": _NULLABLE_STRING,
                "current_name_url": _NULLABLE_STRING,
                "confidence": _BAND,
            },
            "required": [
                "official_name",
                "website",
                "source_url",
                "relation",
                "current_name",
                "current_name_url",
                "confidence",
            ],
        },
        "person_affiliation": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "institution": _NULLABLE_STRING,
                "department": _NULLABLE_STRING,
                "confidence": _BAND,
            },
            "required": ["institution", "department", "confidence"],
        },
        "lines": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "slot": {"type": "string"},
                    "kind": {"type": "string", "enum": list(LINE_KINDS)},
                    "confidence": _BAND,
                },
                "required": ["slot", "kind", "confidence"],
            },
        },
        "reasoning": {"type": "string"},
    },
    "required": [
        "name1_kind",
        "organisation",
        "person_affiliation",
        "lines",
        "reasoning",
    ],
}


# ── What the model is shown ─────────────────────────────────────────────────


def slot_label(slot: str) -> str:
    """``name2`` -> ``Name 2``."""
    return f"Name {slot[-1]}" if slot.startswith("name") and slot[-1].isdigit() else slot


@dataclass
class RecordView:
    """One record as the call sees it: the supplied values, and what the rules
    and registries have already settled."""

    names: dict[str, str | None]
    streets: list[str] = field(default_factory=list)
    postal_code: str | None = None
    city: str | None = None
    state: str | None = None
    country: str | None = None
    email: str | None = None
    contact: str | None = None
    #: The organisation is to be identified on the web (search is on).
    identify_organisation: bool = False
    #: Name 1 is a person (the rules said so) and the employer is wanted.
    find_affiliation: bool = False
    #: The organisation, when a registry or an earlier answer identified it.
    known_organisation: str | None = None
    known_website: str | None = None
    #: ``slot -> value``: the lines the model is asked about.
    judge: dict[str, str] = field(default_factory=dict)
    #: ``slot -> reason``: lines the rules settled (context only).
    locked: dict[str, str] = field(default_factory=dict)
    #: Whether Name 1 itself may be a person (a plain two or three word name
    #: the rules could not classify).
    name1_may_be_person: bool = False

    @property
    def search(self) -> bool:
        return self.identify_organisation or self.find_affiliation


def _shown(value: Any) -> str:
    text = " ".join(str(value or "").split())
    return text if text else "not recorded"


def build_user_prompt(view: RecordView) -> str:
    """The user message. Built only from the record and the rule state, in a
    fixed order, so the same record always renders the same prompt (the cache
    key is the prompt)."""
    lines: list[str] = ["The record:"]
    for slot in NAME_SLOTS:
        lines.append(f"{slot_label(slot)}: {_shown(view.names.get(slot))}")
    street = " | ".join(s.strip() for s in view.streets if s and s.strip())
    lines += [
        f"Street: {_shown(street)}",
        f"Postal code: {_shown(view.postal_code)}",
        f"City: {_shown(view.city)}",
        f"State/region: {_shown(view.state)}",
        f"Country: {_shown(view.country)}",
        f"E-mail: {_shown(view.email)}",
        f"Contact: {_shown(view.contact)}",
        "",
    ]

    if view.find_affiliation:
        lines.append(
            "Organisation: the record's Name 1 held only a person's name "
            '(shown under Contact). Set "name1_kind" to "person", search '
            "the web and give that person's employer in "
            '"person_affiliation". Leave "organisation" null.'
        )
    elif view.identify_organisation:
        lines.append(
            "Organisation: not identified by the registries. Search the web "
            'and identify it in "organisation".'
            + (
                ' Name 1 may instead be a person\'s name; say so in "name1_kind".'
                if view.name1_may_be_person
                else ""
            )
        )
    elif view.known_organisation:
        lines.append(
            f'Organisation: already identified as "{view.known_organisation}"'
            + (f" (website {view.known_website})" if view.known_website else "")
            + '. Do not search for it. Leave "organisation" null.'
        )
    else:
        lines.append('Organisation: not asked. Leave "organisation" null.')

    lines.append("")
    lines.append("Lines to judge:")
    if view.judge:
        for slot in DEPT_SLOTS:
            if slot in view.judge:
                lines.append(f"- {slot_label(slot)}: {view.judge[slot]}")
    else:
        lines.append("- none")

    if view.locked:
        lines.append("")
        lines.append("Settled by rules (context only, do not judge):")
        for slot in DEPT_SLOTS:
            if slot in view.locked:
                lines.append(f"- {slot_label(slot)}: {_shown(view.names.get(slot))}")
    return "\n".join(lines) + "\n"


# ── What comes back ─────────────────────────────────────────────────────────


def _clean(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text or text.lower() in {"null", "none", "n/a", "na", "unknown", "not recorded"}:
        return None
    return text


def _band(value: Any) -> str:
    band = str(value or "").strip().lower()
    return band if band in BANDS else "low"


@dataclass
class SolOrg:
    """The organisation part of an answer: what is stored and reused."""

    official_name: str | None = None
    website: str | None = None
    source_url: str | None = None
    relation: str = "unknown"
    current_name: str | None = None
    current_name_url: str | None = None
    confidence: str = "low"
    #: Pages the model's own search opened or listed (from the API response).
    visited: list[str] = field(default_factory=list)
    #: UTC ISO date the answer was obtained.
    asked_on: str | None = None
    #: True when this came out of the organisation store, not a call.
    from_store: bool = False

    @property
    def empty(self) -> bool:
        return not (self.official_name or self.website)

    def to_json(self) -> dict[str, Any]:
        data = asdict(self)
        data.pop("from_store", None)
        return data

    @classmethod
    def from_json(cls, raw: Mapping[str, Any]) -> SolOrg:
        relation = str(raw.get("relation") or "unknown")
        return cls(
            official_name=_clean(raw.get("official_name")),
            website=_clean(raw.get("website")),
            source_url=_clean(raw.get("source_url")),
            relation=relation if relation in RELATIONS else "unknown",
            current_name=_clean(raw.get("current_name")),
            current_name_url=_clean(raw.get("current_name_url")),
            confidence=_band(raw.get("confidence")),
            visited=[str(u) for u in (raw.get("visited") or []) if u],
            asked_on=_clean(raw.get("asked_on")),
        )


@dataclass
class SolLine:
    slot: str
    #: The value the model was asked about. An answer is applied only while
    #: the record still holds this value in the line.
    value: str
    kind: str = KIND_UNKNOWN
    confidence: str = "low"


@dataclass
class SolAffiliation:
    institution: str | None = None
    department: str | None = None
    confidence: str = "low"


@dataclass
class SolAnswer:
    status: str = ANSWERED
    error: str | None = None
    searched: bool = False
    from_cache: bool = False
    name1_kind: str = "unknown"
    org: SolOrg | None = None
    affiliation: SolAffiliation = field(default_factory=SolAffiliation)
    lines: dict[str, SolLine] = field(default_factory=dict)
    reasoning: str = ""
    usage: dict[str, Any] = field(default_factory=dict)
    usd: float | None = None
    #: The call was asked to identify the organisation (whatever it found).
    asked_identify: bool = False

    @property
    def ok(self) -> bool:
        return self.status == ANSWERED

    def line_for_value(self, value: str | None) -> SolLine | None:
        """The judgement of the line that held *value* (case and spacing
        ignored), wherever that value now sits in the block."""
        want = _fold(value)
        if not want:
            return None
        return next((l for l in self.lines.values() if _fold(l.value) == want), None)


def parse_answer(raw: Mapping[str, Any], view: RecordView) -> SolAnswer:
    """The model's JSON as a :class:`SolAnswer`. Entries for lines that were
    not offered are dropped here: a locked line can never acquire a
    judgement, whatever the model returned."""
    answer = SolAnswer(searched=view.search, asked_identify=view.identify_organisation)
    kind = str(raw.get("name1_kind") or "unknown").strip().lower()
    answer.name1_kind = kind if kind in NAME1_KINDS else "unknown"
    answer.reasoning = str(raw.get("reasoning") or "")

    org_raw = raw.get("organisation")
    if view.identify_organisation and isinstance(org_raw, Mapping):
        org = SolOrg.from_json(org_raw)
        if not org.empty:
            answer.org = org

    aff = raw.get("person_affiliation")
    if isinstance(aff, Mapping):
        answer.affiliation = SolAffiliation(
            institution=_clean(aff.get("institution")),
            department=_clean(aff.get("department")),
            confidence=_band(aff.get("confidence")),
        )

    offered = {slot_label(slot).lower(): slot for slot in view.judge}
    offered.update({slot: slot for slot in view.judge})
    for entry in raw.get("lines") or []:
        if not isinstance(entry, Mapping):
            continue
        slot = offered.get(str(entry.get("slot") or "").strip().lower())
        if slot is None or slot in view.locked or slot in answer.lines:
            continue
        line_kind = str(entry.get("kind") or "").strip().lower()
        answer.lines[slot] = SolLine(
            slot=slot,
            value=view.judge[slot],
            kind=line_kind if line_kind in LINE_KINDS else KIND_UNKNOWN,
            confidence=_band(entry.get("confidence")),
        )
    return answer


# ── The organisation store ──────────────────────────────────────────────────


def _fold(value: Any) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", str(value or "").casefold()))


_TRAILING_ARTICLE_RE = re.compile(r"^(?P<body>.+?),\s*(?P<article>the)\s*$", re.IGNORECASE)


def article_first(name: str | None) -> str:
    """An index-style name with its article at the end, put back in reading
    order: "Christ Hospital, The" -> "The Christ Hospital". Anything else is
    returned as it is. Directories sort names this way; a record does not."""
    text = str(name or "").strip()
    match = _TRAILING_ARTICLE_RE.match(text)
    if not match:
        return text
    return f"The {match.group('body').strip()}"


def org_key(
    name: str | None,
    city: str | None,
    state: str | None,
    country: str | None,
) -> str:
    """The key an organisation's answer is stored under: its name as it stands
    after the rules (a split name joined), with its city, region and country.
    Case, punctuation and spacing do not matter."""
    return "|".join(_fold(part) for part in (name, city, state, country))


class SolOrgStore:
    """Organisation answers, one JSON file each, reused for ``ttl_days``.

    Not a ``DiskCache``: those entries are immutable by design, and an
    organisation's answer has to be replaced when it expires (organisations
    are renamed and acquired). With no directory the store lives in memory.
    ``replay_only`` (a frozen run) reads and never writes.
    """

    def __init__(
        self,
        directory: str | Path | None = None,
        *,
        ttl_days: int = 270,
        replay_only: bool = False,
    ) -> None:
        self._dir = Path(directory) if directory else None
        self._ttl_days = int(ttl_days)
        self.replay_only = replay_only
        self._memory: dict[str, dict[str, Any]] = {}
        self.hits = 0
        self.writes = 0

    def _path(self, key: str) -> Path:
        digest = hashlib.sha1(
            f"{PROMPT_VERSION}|{key}".encode(),
        ).hexdigest()[:16]
        safe = re.sub(r"[^a-z0-9]+", "_", key)[:60].strip("_")
        return self._dir / f"org_{safe}-{digest}.json"  # type: ignore[operator]

    def _fresh(self, asked_on: str | None) -> bool:
        if self._ttl_days <= 0:
            return True  # no expiry
        if not asked_on:
            return False
        try:
            age = (date.today() - date.fromisoformat(asked_on[:10])).days
        except ValueError:
            return False
        return age <= self._ttl_days

    def get(self, key: str) -> SolOrg | None:
        if not key.replace("|", "").strip():
            return None
        raw = self._memory.get(key)
        if raw is None and self._dir is not None:
            path = self._path(key)
            if path.is_file():
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
                except Exception:  # noqa: BLE001 - a corrupt entry is a miss
                    logger.debug("SolOrgStore.get: exception ignored", exc_info=True)
                    data = None
                if isinstance(data, dict) and data.get("key") == key:
                    raw = data.get("organisation")
                    if isinstance(raw, dict):
                        self._memory[key] = raw
        if not isinstance(raw, dict):
            return None
        org = SolOrg.from_json(raw)
        # A frozen run replays what was recorded, however old: its purpose is
        # to reproduce a run, and expiring an entry would make a network call.
        #
        # An EMPTY entry is returned too. It records that the organisation
        # was searched for and nobody could identify it, so its other records
        # do not each pay for the same fruitless search (callers read
        # ``org.empty``). It expires like any other entry.
        if not (self.replay_only or self._fresh(org.asked_on)):
            return None
        org.from_store = True
        self.hits += 1
        return org

    def put(self, key: str, org: SolOrg) -> None:
        if self.replay_only or not key.replace("|", "").strip():
            return
        if not org.asked_on:
            org.asked_on = datetime.now(timezone.utc).date().isoformat()
        payload = org.to_json()
        self._memory[key] = payload
        self.writes += 1
        if self._dir is None:
            return
        try:
            self._dir.mkdir(parents=True, exist_ok=True)
            self._path(key).write_text(
                json.dumps(
                    {"key": key, "prompt_version": PROMPT_VERSION, "organisation": payload},
                    indent=1,
                ),
                encoding="utf-8",
            )
        except Exception as exc:  # noqa: BLE001 - a store we cannot write is not fatal
            logger.warning("Sol organisation store: could not write %s: %s", key, exc)


# ── The call ────────────────────────────────────────────────────────────────


class SolResolver:
    """One record call at a time, through the cached web-search client."""

    def __init__(
        self,
        llm: Any,
        *,
        model: str | None = None,
        effort: str = "medium",
        max_searches: int = 2,
        max_opens: int = 2,
        max_output_tokens: int = 2000,
        store: SolOrgStore | None = None,
        meter: Any = None,
        budget_usd: float = 0.0,
    ) -> None:
        from vat.llm_cache import SearchLimits

        self._llm = llm
        self.model = model or None
        self.effort = effort
        self.max_searches = int(max_searches)
        self.max_opens = int(max_opens)
        self.store = store or SolOrgStore()
        self.meter = meter
        self.budget_usd = float(budget_usd or 0.0)
        common = dict(
            max_output_tokens=int(max_output_tokens),
            schema=SCHEMA,
            model=self.model,
        )
        self._search_limits = SearchLimits(
            max_searches=self.max_searches,
            max_opens=self.max_opens,
            cache_key="enrichment_sol_record",
            **common,
        )
        #: The same call with the search tool off (max_searches 0).
        self._plain_limits = SearchLimits(
            max_searches=0,
            max_opens=0,
            cache_key="enrichment_sol_record_plain",
            **common,
        )
        self.counts: dict[str, Any] = self.new_counts()
        #: USD spent on live calls by this resolver since it was built. The
        #: spend limit is checked against this; `counts` is per batch.
        self.spent_usd = 0.0

    @staticmethod
    def new_counts() -> dict[str, Any]:
        return {
            "calls": 0,
            "search_calls": 0,
            "plain_calls": 0,
            "live_calls": 0,
            "cache_replays": 0,
            "failed": 0,
            "budget_refused": 0,
            "org_store_hits": 0,
            "cost_usd": 0.0,
        }

    def reset_counts(self) -> None:
        self.counts = self.new_counts()

    @classmethod
    def from_settings(cls, settings: Any, evidence_cache: Any) -> SolResolver:
        """The production resolver: the web-search client on the ``sol``
        namespace of the evidence cache, the organisation store beside it."""
        from vat.llm_cache import VatLLM

        llm = VatLLM(evidence_cache.namespace("sol"))
        root = getattr(evidence_cache, "root", None)
        store = SolOrgStore(
            (Path(root) / "sol_org") if root else None,
            ttl_days=getattr(settings, "sol_org_ttl_days", 270),
            replay_only=bool(getattr(evidence_cache, "frozen", False)),
        )
        return cls(
            llm,
            model=(getattr(settings, "sol_model", "") or None),
            effort=getattr(settings, "sol_reasoning_effort", "medium"),
            max_searches=getattr(settings, "sol_max_searches", 2),
            max_opens=getattr(settings, "sol_max_opens", 2),
            max_output_tokens=getattr(settings, "sol_max_output_tokens", 2000),
            store=store,
            meter=_build_meter(settings),
            budget_usd=getattr(settings, "sol_budget_usd", 0.0),
        )

    @property
    def deployment(self) -> str:
        from config import llm_model

        return self.model or llm_model()

    def _cost(self, usage: Mapping[str, Any], *, cache_hit: bool) -> float | None:
        if self.meter is None or not usage:
            return None
        try:
            counts = self.meter.counts(dict(usage), label="sol_record", cache_hit=cache_hit)
            return float(self.meter.cost(counts))
        except Exception:  # noqa: BLE001 - cost is telemetry, never a failure
            logger.debug("SolResolver._cost: exception ignored", exc_info=True)
            return None

    async def ask(self, view: RecordView) -> SolAnswer:
        """One call for one record. Never raises: a call that fails comes back
        as a :class:`SolAnswer` whose ``status`` says why, and the record
        keeps what the rules and registries gave it."""
        from clients.llm.openai_client import LLMUnavailableFrozen

        limits = self._search_limits if view.search else self._plain_limits
        user = build_user_prompt(view)
        self.counts["calls"] += 1
        self.counts["search_calls" if view.search else "plain_calls"] += 1

        if self.budget_usd > 0 and self.spent_usd >= self.budget_usd:
            key = (
                self._llm._search_key(SYSTEM_PROMPT, user, self.effort, limits)
                if hasattr(self._llm, "_search_key")
                else None
            )
            recorded = self._llm._store.get(key) if key and hasattr(self._llm, "_store") else None
            if not (isinstance(recorded, dict) and "response" in recorded):
                self.counts["budget_refused"] += 1
                return SolAnswer(
                    status=BUDGET, searched=view.search, error="ENRICHMENT_SOL_BUDGET_USD reached"
                )

        started = time.perf_counter()
        try:
            got = await self._llm.search(
                SYSTEM_PROMPT,
                user,
                reasoning_effort=self.effort,
                limits=limits,
            )
        except LLMUnavailableFrozen:
            self.counts["failed"] += 1
            return SolAnswer(
                status=FROZEN_MISS, searched=view.search, error="no recorded answer (cache frozen)"
            )
        except Exception as exc:  # noqa: BLE001 - a failed call is a record not answered
            self.counts["failed"] += 1
            usage = dict(getattr(exc, "usage", None) or {})
            usd = self._cost(usage, cache_hit=False)
            if usd:
                self.counts["cost_usd"] += usd
                self.spent_usd += usd
            logger.warning("Sol record call failed: %s: %s", type(exc).__name__, str(exc)[:300])
            return SolAnswer(
                status=FAILED,
                searched=view.search,
                usage=usage,
                usd=usd,
                error=f"{type(exc).__name__}: {str(exc)[:200]}",
            )

        answer = parse_answer(got.response or {}, view)
        answer.from_cache = bool(got.from_cache)
        answer.usage = dict(got.usage or {})
        answer.usage.setdefault("seconds_wall", round(time.perf_counter() - started, 2))
        answer.usd = self._cost(answer.usage, cache_hit=answer.from_cache)
        if answer.from_cache:
            self.counts["cache_replays"] += 1
        else:
            self.counts["live_calls"] += 1
            if answer.usd:
                self.counts["cost_usd"] += answer.usd
                self.spent_usd += answer.usd
        if answer.org is not None:
            answer.org.visited = [str(u) for u in (got.visited or []) if u]
        return answer

    async def aclose(self) -> None:
        close = getattr(self._llm, "aclose", None)
        if callable(close):
            try:
                await close()
            except Exception:  # noqa: BLE001
                logger.debug("SolResolver.aclose: exception ignored", exc_info=True)
                pass


def _build_meter(settings: Any) -> Any:
    """A cost meter for the record call, or None when the deployment has no
    price in the table (the call still runs; only the cost figure is absent)."""
    try:
        from config import llm_model
        from vat.costs import PriceTable
        from vat.llm_cache import CostMeter

        table = PriceTable.load(getattr(settings, "vat_prices_file", "") or None)
        deployment = (getattr(settings, "sol_model", "") or "") or llm_model()
        return CostMeter(table, deployment=deployment)
    except Exception as exc:  # noqa: BLE001
        logger.info("Sol record call: no cost meter (%s)", exc)
        return None
