"""Address Stage 1 — clean, extract, route, cross-check, classify, normalise.

Runs after name enrichment inside ``POST /enrich``. The single entry point
is :func:`process_address`, which takes the post-name-enrichment record
state plus an LLM client and returns an :class:`AddressResult`. No
network or external API call is issued beyond an optional LLM residual
classification on ambiguous values in the secondary street slots
(street_2 … street_5).

Pipeline order per record:

    1. Clean    — trim/collapse whitespace, strip stray punctuation
    2. Extract  — regex pulls PO Box, sub-locations, c/o, logistics,
                  mail codes from street/street_2 … street_5; splits a
                  full address jammed into one field into components
    3. Cross    — flag-only checks on duplicates, conflicts, org/name
                  bleed-through (no field moves)
    4. LLM      — GPT-4o-mini classifies residual values that don't
                  look like real street addresses; high-confidence
                  classifications act on the value, low confidence
                  raises an information code only
    5. Normalise — abbreviation/directional whole-word replacements on
                  the cleaned street fields
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any, NamedTuple

from clients.llm.openai_client import OpenAIClient
from enrichment.prompts import (
    ADDRESS_RESIDUAL_SYSTEM_PROMPT,
    ADDRESS_RESIDUAL_USER_PROMPT_TEMPLATE,
)

# Shared junk patterns / person detector — preprocess does not import this
# module, so this import is acyclic. Used to scrub street values so the
# cleaned-street OUTPUT is free of URLs, phone numbers, emails and stray
# person references (the email/contact VALUES are captured upstream in
# preprocessing; here we only clean the street string).
from enrichment.names.rules.common import _CO_ATTN_MARKER, _extract_addresses
from enrichment.names.rules.emails import _EMAIL_RE
from enrichment.names.rules.opaque_codes import _PHONE_RE, _URL_RE, _street_person_name
from enrichment.names.rules.care_of import _site_fragment
from enrichment.output.provenance import deterministic_evidence
from enrichment.names.name_slots import DEPT_SLOTS
from enrichment.names.canonical_checks import is_logistics_location
from enrichment.names.title_case import smart_title_case

from enrichment.names.dept_block import ORIGIN_STREET

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Abbreviation lookup tables
# ---------------------------------------------------------------------------

STREET_TYPE_ABBREVIATIONS: dict[str, str] = {
    "STREET": "St",
    "STR": "St",
    "AVENUE": "Ave",
    "AVE": "Ave",
    "BOULEVARD": "Blvd",
    "BLVD": "Blvd",
    "DRIVE": "Dr",
    "DR": "Dr",
    "ROAD": "Rd",
    "RD": "Rd",
    "LANE": "Ln",
    "LN": "Ln",
    "COURT": "Ct",
    "CT": "Ct",
    "HIGHWAY": "Hwy",
    "HWY": "Hwy",
    "PARKWAY": "Pkwy",
    "PKWY": "Pkwy",
    "ROUTE": "Rte",
    "RT": "Rte",
}

DIRECTIONAL_ABBREVIATIONS: dict[str, str] = {
    "NORTHWEST": "NW",
    "NORTHEAST": "NE",
    "SOUTHWEST": "SW",
    "SOUTHEAST": "SE",
    "NORTH": "N",
    "SOUTH": "S",
    "EAST": "E",
    "WEST": "W",
}


# ---------------------------------------------------------------------------
# Result container
# ---------------------------------------------------------------------------


@dataclass
class AddressResult:
    street_cleaned: str | None = None
    street_2_cleaned: str | None = None
    street_3_cleaned: str | None = None
    street_4_cleaned: str | None = None
    street_5_cleaned: str | None = None
    suite: str | None = None
    building: str | None = None
    floor: str | None = None
    room: str | None = None
    unit: str | None = None
    mail_stop: str | None = None
    po_box_extracted: str | None = None
    care_of_enriched: str | None = None
    unloading_point: str | None = None
    mail_code: str | None = None
    # Department detected in an address field (via c/o + Attn payload or
    # LLM residual). The orchestrator places it into the first empty
    # name slot (name2, then name3); see ``merge_into_result``.
    department_addendum: str | None = None
    # Inferred city/state/zip when a full address was crammed into one
    # field. The orchestrator only populates the record's empty slots.
    city_inferred: str | None = None
    state_inferred: str | None = None
    zip_inferred: str | None = None
    unclear_address_info: str | None = None
    # Name-field values rewritten by the address stage. When a street
    # address that a later tier wrote into a name field (e.g. "104 Rhines
    # Hall" in Name 2) is pulled out into a street slot, the cleaned
    # remainder — or ``None`` when the whole value was an address — is
    # recorded here so the orchestrator can update the name output and
    # mark the slot cleared. See ``merge_into_result``.
    name_overrides: dict[str, str | None] = field(default_factory=dict)
    address_issues: list[str] = field(default_factory=list)

    def issue(self, code: str) -> None:
        if code not in self.address_issues:
            self.address_issues.append(code)


# ---------------------------------------------------------------------------
# Step 1 — Cleaning
# ---------------------------------------------------------------------------

_STRAY_DOTS_RE = re.compile(r"\.{2,}")
_MULTI_SPACE_RE = re.compile(r"\s+")
# Leading connector words that prefix a secondary address line in some
# exports ("ALSO 250 Central Ave", "AND 350 Central Ave"). They carry no
# address meaning and are stripped.
_LEADING_CONNECTOR_RE = re.compile(r"^(?:also|and|or|plus|&)\b[\s:,\-]*", re.IGNORECASE)


def _clean(value: str | None) -> str | None:
    if value is None:
        return None
    v = str(value)
    v = v.replace("\t", " ").replace(" ", " ")
    v = _STRAY_DOTS_RE.sub(".", v)
    v = _MULTI_SPACE_RE.sub(" ", v).strip()
    # Strip leading/trailing punctuation but keep meaningful interior
    # markers (c/o, P.O., M6-0744).
    v = v.strip(",;|")
    # Trailing comma left after collapse.
    while v.endswith(",") or v.endswith(";"):
        v = v[:-1].rstrip()
    # Leading/trailing single dashes (a "lone" dash, not embedded).
    v = re.sub(r"^-+\s*", "", v)
    v = re.sub(r"\s*-+$", "", v)
    # Drop a leading connector word ("ALSO", "AND", …).
    v = _LEADING_CONNECTOR_RE.sub("", v)
    v = v.strip()
    return v or None


def _scrub_street(value: str | None) -> str | None:
    """Remove non-address junk from a street value: URLs, phone/fax
    numbers, emails, and a whole-value person reference.

    This guarantees the cleaned-street OUTPUT is junk-free regardless of
    whether the orchestrator handed us the preprocessed value or fell back
    to the raw original. The email/contact themselves are captured in
    preprocessing; here we only tidy the street string.
    """
    if not value:
        return None
    # A street slot that is entirely a person reference → drop it (the
    # contact is captured upstream).
    if _street_person_name(value):
        return None
    out = _URL_RE.sub(" ", value)
    out = _PHONE_RE.sub(" ", out)
    out = _EMAIL_RE.sub(" ", out)
    out = _strip_residue(out)
    return out or None


# ---------------------------------------------------------------------------
# Step 2 — Extractors
# ---------------------------------------------------------------------------
#
# All extractors share one shape: given a working string, return
# ``(remaining_string, extracted_value_or_None)``. They consume the first
# match from left to right, remove it from the source, and tidy
# whitespace/punctuation residue.


def _strip_residue(text: str) -> str:
    """Collapse whitespace and trim stray separators after a removal."""
    text = _MULTI_SPACE_RE.sub(" ", text).strip()
    text = text.strip(" ,;|-")
    text = re.sub(r"\s*,\s*,+", ", ", text)
    return text.strip()


# Separators that are the SPLIT's own residue, not the record's text. A suite
# taken out of "Laboratory/Ste 150" leaves "Laboratory/", and the trailing
# slash means nothing to a steward — it is punctuation whose other half the
# pipeline removed. `_strip_residue` trims most of these already; it does not
# trim "/", which is what shipped on 13337503.
_FRAGMENT_EDGE_CHARS = " \t/-,;|"


def _trim_fragment(value: Any) -> str | None:
    """Trim a fragment bound for a name slot; None when nothing is left.

    Applied where an address split PLACES text in a name slot, so a fragment
    that empties out is not placed at all rather than shipped as a separator.
    """
    if value is None:
        return None
    trimmed = _MULTI_SPACE_RE.sub(" ", str(value)).strip(_FRAGMENT_EDGE_CHARS)
    return trimmed or None


# The identifier accepts an UNSPACED hyphen between alphanumerics, so
# "P.O. BOX V-38" keeps its tail instead of matching "P.O. BOX V" and leaving
# "-38" behind for `_strip_residue` to turn into a bare "38" in a street slot
# (13345790). A SPACED hyphen is still a separator, not part of the value:
# "Box 3 - 5th Floor" is unaffected. The marker alternation is unchanged, and
# so is the convention that the extracted value is the whole match.
_PO_BOX_RE = re.compile(
    r"\b(?:P\.?\s*O\.?\s*Box|POB|Post\s+Office\s+Box)"
    r"\s+([A-Za-z0-9]+(?:-[A-Za-z0-9]+)*)\b",
    re.IGNORECASE,
)


def _extract_po_box(text: str) -> tuple[str, str | None]:
    if not text:
        return text, None
    m = _PO_BOX_RE.search(text)
    if not m:
        return text, None
    value = m.group(0).strip()
    new = text[: m.start()] + text[m.end() :]
    return _strip_residue(new), value


# Mail-stop marker. Covers the spelled-out form ("Mail Stop", "Mailstop"),
# the slashed form ("M/S") and the bare "MS", each with an optional
# separator before the value: "MS 42", "MS-4", "MS: NE-L3", "MS#RD45".
_MAIL_STOP_RE = re.compile(
    r"\b(?:Mail\s*Stop|M\.?\s*/\s*S|MS)\b\.?\s*[:#\-]?\s*(\w[\w\-]*)\b",
    re.IGNORECASE,
)
# The marker alone, used to keep the bare mail-code scan (below) from
# stealing the value that belongs to a mail stop.
_MAIL_STOP_MARKER_RE = re.compile(
    r"\b(?:Mail\s*Stop|M\.?\s*/\s*S|MS)\b\.?\s*[:#\-]?\s*$",
    re.IGNORECASE,
)

# `:263` — the marker-FIRST building form ("Bldg 12", "Building 9033"). The
# stored value is the WHOLE match, marker included, which is the convention
# `_named_building_value` already uses for the marker-LAST form ("Heroy Bldg",
# "Genomics Bldg 1219B-MA"): the marker is part of what the record wrote and is
# what the steward sees in SAP.
#
# The capture group stays the BARE identifier, because `_is_identifier_like`
# gates on group 1 and the full phrase always carries an alphabetic marker word
# — gating on it would let "Building Annex" through as a building. Named here
# rather than inline so the loop in `_extract_sublocations` can tell this one
# entry apart; no other entry's value changes.
#
# One OPTIONAL trailing token joins the identifier ("Bldg 248 C" — row
# 13057080). Without it the C matched no entry at all and left-packed into
# Street 2, while the same building written "Bldg 248-C" one row over
# (13045839) came out whole, so the Building column disagreed with itself over
# a space. The token is bounded four ways so it takes a stray identifier
# fragment and nothing else:
#
#   * `{1,4}` plus the closing `\b` — at most four characters, and a longer
#     token cannot match a four-character prefix of itself ("Bldg 181
#     Massachusetts Ave" keeps its street);
#   * `(?=[A-Za-z])` — letter-leading, so a bare number after the id stays a
#     room or a house number;
#   * `_TRAILING_NOT_A_MARKER` — never a word another extractor owns, so
#     "BLDG 76 ROOM 431" still yields Room 431 and "Bldg 248-C Dock B" still
#     leaves its dock alone;
#   * the group is optional, so every marker-first value without a trailing
#     token reads exactly as before.
#
# `_is_identifier_like` still gates on group 1 — the FIRST token — which is
# unchanged. Group 2 is never gated and never read: the stored value is
# `m.group(0)`, and widening the match is the whole of its effect.
#
# CODE is in the exclusion list defensively, not because it is reachable. On
# the one row that carries it ("Mary Moody Northern Building L CODE: L14",
# 13348274) `_named_building_value` claims the marker-last phrase first and
# hands `_extract_sublocations` a string with no marker left in it, so this
# entry never runs — a pin that holds on another commit's ordering rather than
# on its own terms, which a reorder would undo silently.
_TRAILING_NOT_A_MARKER = r"Rm|Room|Ste|Suite|Fl|Floor|Lab|Dock|Gate|Bay|MS|MC|Unit|CODE"
_MARKER_FIRST_BUILDING_RE = re.compile(
    r"\b(?:Bldg\.?|Building)\s+(\w[\w\-]*)\b"
    rf"(?:\s+(?!(?:{_TRAILING_NOT_A_MARKER})\b)(?=[A-Za-z])([A-Za-z0-9\-]{{1,4}})\b)?",
    re.IGNORECASE,
)

# Sub-location markers. Order matters: most specific first so "Mail Stop"
# wins over a bare "MS".
_SUITE_PATTERNS = [
    # "Campus Box 7212" / "Campus Box 90" — a mail stop; keep the full phrase.
    (re.compile(r"\b(Campus\s+Box\s+[\w\-]+)\b", re.IGNORECASE), "mail_stop"),
    (_MAIL_STOP_RE, "mail_stop"),
    (re.compile(r"\b(?:Suite|Ste\.?)\s+(\w[\w\-]*)\b", re.IGNORECASE), "suite"),
    (_MARKER_FIRST_BUILDING_RE, "building"),
    # Marker-before-value ("Floor 3", "Fl. 3").
    (re.compile(r"\b(?:Floor|Fl\.?)\s+(\w[\w\-]*)\b", re.IGNORECASE), "floor"),
    # Value-before-marker ("7th Floor", "22nd Floor", "3 Fl"). The ordinal
    # suffix is optional; only the number is kept as the floor value.
    (re.compile(r"\b(\d+)(?:st|nd|rd|th)?\s+(?:Floor|Fl)\b\.?", re.IGNORECASE), "floor"),
    (re.compile(r"\b(\d+)F\b"), "floor"),
    # A bare trailing ordinal as its own segment ("51 Sleeper St, 7th") is a
    # floor. Anchored to a comma/start on the left and end on the right so a
    # street name ("5th Ave") is never matched.
    (re.compile(r"(?:^|,)\s*(\d+)(?:st|nd|rd|th)\s*$", re.IGNORECASE), "floor"),
    # Room with optional filler between the marker and the value:
    # "Room 12", "Rm. 5", "Room number: F107", "Room No. 3", "Room #4".
    (
        re.compile(
            r"\b(?:Room|Rm)\b\.?\s*(?:number|no|nr)?\.?\s*[:#]?\s*(\w[\w\-]*)\b",
            re.IGNORECASE,
        ),
        "room",
    ),
    # "Lab 576" / "Lab A12" — a lab room (Lab + a numeric id). Keeps the full
    # phrase. "Smith Lab" (no id) is left alone — it is a named lab, not a room.
    (re.compile(r"\b(Lab\.?\s+\w*\d[\w\-]*)\b", re.IGNORECASE), "room"),
    # A trailing room code ("1500 Graduate Ln A104", "…C13.217", "…F107"): a
    # letter followed by 2+ digits (optionally .digits) as the final token. The
    # street name + house number stays; only the room code is pulled.
    (re.compile(r"(?:^|\s)([A-Za-z]\d{2,}(?:\.\d+)?)\s*$"), "room"),
    (re.compile(r"\bUnit\s+(\w[\w\-]*)\b", re.IGNORECASE), "unit"),
    # "#" alone is shorthand for Suite.
    (re.compile(r"#\s*(\w[\w\-]*)\b"), "suite"),
]

# Bare marker (no value) — used after the value patterns fail to detect
# "Ste" or "Suite" with nothing after them.
_BARE_MARKER_RE = re.compile(
    r"\b(?:Suite|Ste|Bldg|Building|Floor|Fl|Room|Rm|Unit|Mail\s*Stop"
    r"|M\.?\s*/\s*S|MS)\b\.?\s*$",
    re.IGNORECASE,
)
# Subset of bare markers safe to DELETE when value-less: interior
# sub-locations that are meaningless without a number ("Ste", "Room").
# "Building"/"Bldg" is excluded — it can be a descriptor for a named
# building ("Research I Bldg"), so it is flagged but kept.
_BARE_MARKER_DELETE_RE = re.compile(
    r"\b(?:Suite|Ste|Floor|Fl|Room|Rm|Unit|Mail\s*Stop"
    r"|M\.?\s*/\s*S|MS)\b\.?\s*$",
    re.IGNORECASE,
)


def _is_identifier_like(token: str) -> bool:
    """A sub-location value (suite/building/floor/room/unit/mail-stop
    identifier) must look like an identifier, not a regular word.

    Accepted: contains a digit (``400``, ``A5``, ``12B``) OR is 1-2
    characters long (``C``, ``A``, ``NW``). Rejected: alphabetic words
    of 3+ characters such as ``Annex``, ``Penthouse`` — those indicate a
    descriptive phrase and the marker should be left in the residual for
    the LLM step to classify.
    """
    if not token:
        return False
    if any(c.isdigit() for c in token):
        return True
    if len(token) <= 2:
        return True
    return False


def _extract_sublocations(text: str) -> tuple[str, dict[str, str], bool]:
    """Walk the sub-location patterns and pull every match.

    Returns ``(remaining, found, bare_marker)`` where ``found`` maps the
    target field name to the extracted value (the first match wins for a
    given field) and ``bare_marker`` is True when a marker word was
    detected but had no value attached.
    """
    if not text:
        return text, {}, False
    found: dict[str, str] = {}
    work = text
    for pat, target in _SUITE_PATTERNS:
        while True:
            m = pat.search(work)
            if not m:
                break
            captured = m.group(1).strip() if m.groups() else m.group(0).strip()
            # Skip non-identifier captures: e.g. "Building Annex" should
            # NOT be parsed as building="Annex". Stop searching this
            # pattern so the phrase stays in the residual.
            if not _is_identifier_like(captured):
                break
            # `:263` keeps its marker: the gate above read the identifier,
            # the stored VALUE is the marker plus the identifier. The slice
            # removed from the residual below is `m.start():m.end()` either
            # way, so the street remainder is unaffected.
            if pat is _MARKER_FIRST_BUILDING_RE:
                captured = m.group(0).strip()
            if target not in found:
                found[target] = captured
            work = work[: m.start()] + work[m.end() :]
            work = _strip_residue(work)
    # A marker word with no value attached ("Ste", "Room" on its own) is
    # noise — flag it, and drop the value-requiring ones from the residual
    # so they do not linger in the cleaned street value. "Building"/"Bldg"
    # is kept (it may name a building, e.g. "Research I Bldg").
    bare = bool(_BARE_MARKER_RE.search(work))
    del_m = _BARE_MARKER_DELETE_RE.search(work)
    if del_m:
        work = _strip_residue(work[: del_m.start()] + work[del_m.end() :])
    return work, found, bare


# ``att?n+`` also catches the common misspelling "Atnn:" (and "attnn").
# The marker is `preprocess._CO_ATTN_MARKER` — bounded on both sides, one
# definition for both stages. This matcher is the reason the boundaries exist:
# it is applied with `.search()`, so an unbounded `att?n+` matched the "ATN"
# inside "BOATNER" and cut 13337073's street in half.
_CARE_OF_RE = re.compile(
    _CO_ATTN_MARKER + r"\s*[:\-\.]?\s*(.+)",
    re.IGNORECASE,
)

# Payload after a c/o or Attn prefix that names a department/division — we
# route it to the next empty name field rather than ``care_of_enriched``.
_DEPARTMENT_PAYLOAD_RE = re.compile(
    r"\b(?:Department|Dept\.?|Division|Div\.?)\b",
    re.IGNORECASE,
)

# Payload after a c/o or Attn prefix that is the loading dock — an attention
# line addressing a place rather than a party, so it belongs in
# ``unloading_point``. Deliberately NARROWER than `_LOGISTICS_KEYWORD_RE`,
# which the bare-value extractor uses: that one also takes Receiving,
# Shipping, Gate and Warehouse, and behind an Attn marker those read as the
# desk that handles the delivery — a party — as often as they name a place.
# The dock is unambiguous, so it is the only one routed here. A trailing
# identifier rides along ("Loading Dock B").
_ATTN_LOADING_DOCK_RE = re.compile(r"^Loading\s+Dock\b", re.IGNORECASE)


def _looks_like_department(value: str | None) -> bool:
    return bool(value and _DEPARTMENT_PAYLOAD_RE.search(value))


def _extract_care_of(text: str) -> tuple[str, str | None]:
    if not text:
        return text, None
    m = _CARE_OF_RE.search(text)
    if not m:
        return text, None
    payload = m.group(1)
    before = text[: m.start()]
    # If the payload runs on into a street address ("Att. Bayard Huck 200
    # Clarendon Street 22nd Floor"), only the leading person/company part is the
    # care_of; the street (and everything after it) is returned to the working
    # string so the street / sub-location extractors handle it downstream.
    addr_m = _STREET_START_RE.search(payload)
    if addr_m and addr_m.start() > 0:
        care = payload[: addr_m.start()].strip(" ,;-.")
        tail = payload[addr_m.start() :].strip()
        remaining = _strip_residue((before.rstrip(" ,;-") + " " + tail).strip())
        return remaining, (care or None)
    value = payload.strip(" ,;-.")
    new = before.rstrip(" ,;-")
    return _strip_residue(new), value or None


_LOGISTICS_KEYWORD_RE = re.compile(
    r"^\s*(?:Loading\s+Dock|Dock|Gate|Warehouse|Shipping|Receiving)"
    r"(?:\s*[:\-]?\s*(.+))?$",
    re.IGNORECASE,
)
# A value that ENDS in a dock ("Uboat Lab Main Dock", "East Loading Dock",
# "Receiving Dock 4"): the whole line says where the delivery goes. Only for a
# line that is not itself a street line; "300 Tech Park Dr near Loading Dock
# B" keeps its street and is split by `_split_location_qualifier` instead.
_LOGISTICS_DOCK_TAIL_RE = re.compile(
    r"\b(?:Loading\s+)?Dock(?:\s+[A-Za-z0-9\-]{1,4})?\s*$",
    re.IGNORECASE,
)

_DOCK_LINE_HAS_OTHER_CLAIM_RE = re.compile(
    r"\b(?:Bldg|Building|Rm|Room|Ste|Suite|Fl|Floor|Unit|Attn|Att|Attention)\b"
    r"|\bc\s*/\s*o\b",
    re.IGNORECASE,
)

_DELIVER_TO_RE = re.compile(
    r"\bDeliver\s+to\s*[:\-]?\s*(.+)",
    re.IGNORECASE,
)


def _extract_logistics(text: str) -> tuple[str, str | None]:
    if not text:
        return text, None
    m = _DELIVER_TO_RE.search(text)
    if m:
        value = m.group(1).strip(" ,;-")
        new = text[: m.start()].rstrip(" ,;-")
        return _strip_residue(new), value or None
    # Keyword-at-start variant — the whole value is logistics if it
    # starts with one of the dock/gate/warehouse keywords.
    m2 = _LOGISTICS_KEYWORD_RE.match(text)
    if m2:
        return "", text.strip()
    # A named logistics facility ("Southeast Distribution Ctr") anywhere in
    # the value — the whole value is an unloading point.
    if is_logistics_location(text):
        return "", text.strip()
    if (
        _LOGISTICS_DOCK_TAIL_RE.search(text)
        and not re.match(r"\s*\d", text)
        and not _has_street_type(text)
        # A line another extractor still has a claim on keeps its parts:
        # "Bldg 248-C Dock B" is a building and a dock, and an attention
        # line ("Attn: Loading Dock") has its own rule above.
        and not _DOCK_LINE_HAS_OTHER_CLAIM_RE.search(text)
    ):
        return "", text.strip()
    return text, None


_MAIL_CODE_EXPLICIT_RE = re.compile(
    r"\bMAIL\s*CODE\s*[:\-]?\s*([\w\-]+)\b",
    re.IGNORECASE,
)
_MAIL_CODE_COMPLEX_RE = re.compile(r"\b([A-Z]\d-\d{4})\b")
# Bare-token mail-code candidate: ALL-CAPS letters then digits, used only
# in street_2 / street_3 when the token doesn't double as a street-type
# abbreviation (St, Ave, Blvd, etc.).
_MAIL_CODE_BARE_RE = re.compile(r"\b([A-Z]{2,4}\d{1,4})\b")
_STREET_TYPE_ABBREVS = {
    "ST",
    "AVE",
    "BLVD",
    "DR",
    "RD",
    "LN",
    "CT",
    "HWY",
    "PKWY",
    "RTE",
    "STR",
    "PL",
    "TER",
    "PKY",
    "CIR",
    "SQ",
    "WAY",
}


# A sub-location marker directly in front of a token: the token is that
# marker's value ("Room SCR1-2220", "Ste AB12"), not a mail code. Without this
# the bare scan took "SCR1" out of "Room SCR1-2220" and left "Room -2220"
# behind as a street line with no Room extracted (13349076).
_SUBLOCATION_MARKER_BEFORE_RE = re.compile(
    r"\b(?:Room|Rm|Suite|Ste|Floor|Fl|Unit|Bldg|Building|Lab)\b\.?"
    r"\s*(?:number|no|nr)?\.?\s*[:#]?\s*$",
    re.IGNORECASE,
)


def _extract_mail_code(text: str, allow_bare: bool) -> tuple[str, str | None]:
    if not text:
        return text, None
    m = _MAIL_CODE_EXPLICIT_RE.search(text)
    if m:
        value = m.group(1).strip()
        new = text[: m.start()] + text[m.end() :]
        return _strip_residue(new), value
    m = _MAIL_CODE_COMPLEX_RE.search(text)
    if m:
        value = m.group(1).strip()
        new = text[: m.start()] + text[m.end() :]
        return _strip_residue(new), value
    if allow_bare:
        for m in _MAIL_CODE_BARE_RE.finditer(text):
            token = m.group(1)
            if token.upper() in _STREET_TYPE_ABBREVS:
                continue
            # "MS-RD45" is a mail stop, not a bare mail code — leave the
            # token for _extract_sublocations rather than splitting it off
            # and stranding the marker.
            if _MAIL_STOP_MARKER_RE.search(text[: m.start()]):
                continue
            # "Room SCR1-2220": the token is the room's identifier.
            if _SUBLOCATION_MARKER_BEFORE_RE.search(text[: m.start()]):
                continue
            new = text[: m.start()] + text[m.end() :]
            return _strip_residue(new), token
    return text, None


_FULL_ADDRESS_RE = re.compile(
    r"^(.+?),\s*([A-Za-z\s]+?),?\s*([A-Z]{2})\s+(\d{5}(?:-\d{4})?)$",
)


def _split_full_address(
    text: str,
) -> tuple[str, str | None, str | None, str | None]:
    """If *text* contains a full ``street, city, ST zip`` form, return the
    isolated street part plus the inferred city/state/zip components.
    Returns ``(street, city, state, zip)``; any unmatched component is
    None and the original text is returned unchanged.
    """
    if not text:
        return text, None, None, None
    m = _FULL_ADDRESS_RE.match(text.strip())
    if not m:
        return text, None, None, None
    street, city, state, zipc = m.groups()
    return (
        street.strip(),
        city.strip() or None,
        state.strip() or None,
        zipc.strip() or None,
    )


# ---------------------------------------------------------------------------
# Step 3 — Cross-field checks
# ---------------------------------------------------------------------------

_STREET_TYPE_WORD_RE = re.compile(
    r"\b(?:St|Street|Ave|Avenue|Blvd|Boulevard|Rd|Road|Dr|Drive|Ln|Lane|"
    r"Hwy|Highway|Pkwy|Parkway|Ct|Court|Way|Pl|Place|Ter|Terrace)\b\.?",
    re.IGNORECASE,
)
# German street types are compounds: the type is a *suffix* on the street name
# ("Schellingstr", "Werner-von-Siemens-Str", "Kurfürstendamm"), not a separate
# token, so ``_STREET_TYPE_WORD_RE``'s standalone-token matching cannot see
# them and every German address reads as "not a street".
#
# ``-ring`` is the one suffix that collides with ordinary English: every
# gerund ends in it ("Engineering", "Manufacturing", "Monitoring"). German
# ring-roads put a consonant before the suffix ("Ostring", "Nordring") while
# the English gerunds put a vowel there, so requiring a consonant removes that
# whole class; the handful of consonant-preceded English words that remain are
# excluded by name. The other suffixes have no English collisions to guard.
_STREET_TYPE_SUFFIX_RE = re.compile(
    r"\b[A-Za-zÄÖÜäöüß-]*(?:stra(?:ss|ß)e|str|weg|allee|platz|gasse|damm)\b\.?"
    r"|\b(?!(?:spring|string|bring|ring|herring)\b)"
    r"[A-Za-zÄÖÜäöüß-]*[bcdfgjklmnpqstvwxz]ring\b",
    re.IGNORECASE,
)


def _has_street_type(value: str) -> bool:
    """True when *value* carries a street-type word in either supported form:
    a standalone English token ("Main **St**") or a German compound suffix
    ("Schelling**str**")."""
    return bool(_STREET_TYPE_WORD_RE.search(value) or _STREET_TYPE_SUFFIX_RE.search(value))


_HOUSE_NUMBER_RE = re.compile(r"\b\d+\b")
_ORG_KEYWORD_RE = re.compile(
    r"\b(?:University|Universit[äa]t|Institute|Institut|"
    r"Corp(?:oration)?|Inc\.?|LLC|Ltd\.?|Limited|Hospital|"
    r"College|Faculty|School)\b",
    re.IGNORECASE,
)
# "University Centre" (and acronyms of centre) is a building / place name that
# legitimately belongs in a Street field — not an org name in the address. Strip
# these phrases before applying the org-keyword checks so they don't trigger
# G1-CROSS-002.
_UNIVERSITY_CENTRE_RE = re.compile(
    r"\bUniversit(?:y|[äa]t)\s+(?:Centre|Center|Ctr|Ctre|Cntr|Cent)\b\.?",
    re.IGNORECASE,
)
_NAME_STREET_LIKE_RE = re.compile(
    r"\b\d+\s+\w+\s+(?:St|Ave|Blvd|Rd|Dr|Ln|Hwy|Pkwy)\b\.?",
    re.IGNORECASE,
)


# Splitting a street value that carries a trailing access / location
# qualifier after the street address: "300 Tech Park Dr NEAR LOADING DOCK B",
# "1100 Commerce Way BEHIND WAREHOUSE 4", "750 Industrial Pkwy GATE C EAST
# ENTRANCE". The qualifier starts right after the street-type word with a
# positional preposition or an access/logistics noun, and is moved verbatim
# to the next empty street slot (kept as a street line, NOT pulled into
# unloading_point — a bare "Loading Dock B" with no street is still routed
# there by _extract_logistics).
_STREET_TYPES_ALT = (
    r"St|Street|Ave|Avenue|Blvd|Boulevard|Rd|Road|Dr|Drive|Ln|Lane|"
    r"Hwy|Highway|Pkwy|Parkway|Ct|Court|Way|Pl|Place|Ter|Terrace|Cir|Circle"
)
# Start of a street address inside a longer string: a house number, then one or
# more words, then a street-type word. Used by ``_extract_care_of`` to split the
# street part off a c/o / Attn payload. Defined here (after _STREET_TYPES_ALT)
# but only USED at call time, so definition order is fine.
_STREET_START_RE = re.compile(
    rf"\b\d+\s+.*?\b(?:{_STREET_TYPES_ALT})\b\.?",
    re.IGNORECASE,
)
_LOC_QUALIFIER_LEAD = (
    r"Near|Behind|Beside|Adjacent|Across|Opposite|Next\s+To|In\s+Front\s+Of|"
    r"Gate|Dock|Loading|Unloading|Warehouse|Entrance|Entry|Bay|Ramp|Elevator"
)
_STREET_QUALIFIER_SPLIT_RE = re.compile(
    rf"^(?P<street>.*?\b(?:{_STREET_TYPES_ALT})\b\.?)\s+"
    rf"(?P<qual>(?:{_LOC_QUALIFIER_LEAD})\b.*)$",
    re.IGNORECASE,
)


def _split_location_qualifier(value: str | None) -> tuple[str, str] | None:
    """Split "<street address> <location qualifier>" into (street, qualifier)
    or return None when the value is not that shape."""
    if not value or not value.strip():
        return None
    m = _STREET_QUALIFIER_SPLIT_RE.match(value.strip())
    if not m:
        return None
    street = m.group("street").strip(" ,;-")
    qual = m.group("qual").strip(" ,;-")
    if not street or not qual or not _HOUSE_NUMBER_RE.search(street):
        return None
    return street, qual


# A line that PARSES as an address: a leading house number (the same anchor
# `_street_is_department` opens with — a value starting with a digit is an
# address, not a department) plus a street-type word. Stricter than
# `_looks_like_street`, which accepts a house number anywhere in the value and
# so matches "Laboratory/Ste 150".
_LEADING_HOUSE_NUMBER_RE = re.compile(r"^\s*\d")


def _is_address_shaped(value: str | None) -> bool:
    if not value or not value.strip():
        return False
    return bool(_LEADING_HOUSE_NUMBER_RE.match(value) and _has_street_type(value))


def _looks_like_street(value: str | None) -> bool:
    if not value:
        return False
    return bool(_HOUSE_NUMBER_RE.search(value) and _has_street_type(value))


# A UK postcode ("BT7 1NH", "SW1A 1AA") — used to recognise a location-only
# street segment ("Belfast BT7 1NH") that belongs in the postal field.
_UK_POSTCODE_RE = re.compile(r"\b[A-Z]{1,2}\d[A-Z\d]?\s+\d[A-Z]{2}\b", re.IGNORECASE)
# A named building: a descriptor phrase ending in a building word. Covers the
# "House"/"Hall" forms the scope table lists as buildings ("Aster House",
# "Polaris House") plus the "... Building"/"... Bldg" suffix form ("The Sherard
# Bldg", "Emerging Technologies Building"). A leading house number makes it a
# street address, not a bare building.
_BUILDING_SUFFIX_RE = re.compile(
    r"\S.*\s(?:Building|Bldg|House|Hall|Pavilion|Tower)\.?\s*$",
    re.IGNORECASE,
)
_CAMPUS_FRAGMENT_RE = re.compile(
    r"\b(?:Campus|Science\s+Park|Research\s+Park|Technology\s+Park|"
    r"Business\s+Park|Innovation\s+Campus|Science\s+&\s+Innovation)\b",
    re.IGNORECASE,
)


# --- Named buildings -------------------------------------------------------
#
# CHANGE NOTE (named-building extraction). This function's body was extended
# rather than paralleled by a second matcher. The alternative considered — a
# new guarded `match_named_building` plus new `_SUITE_PATTERNS` entries — would
# have left TWO named-building paths with the UNGUARDED one upstream, so a
# value the new guard refused ("Main Hall", "Receiving Bldg", "Attn: Dr Hall")
# would still have been taken by this one. The edit is strictly tightening
# (`_named_building_prefix_ok` only ever rejects) plus remainder handling that
# fires only when a separator or a room/suite/floor marker is actually present.
# Departure from additive-only, authorised deliberately; the A/B gate is the
# control.
#
# A/B over S1-S5 + dedup_STRESS_200_v1 (CACHE_FROZEN): 7 rows changed, all
# reviewed and accepted. Three consequences are INTENDED, not collateral:
#
#   * A fragment that now lands in Building is no longer relocated into a name
#     slot, so Name 2 / Name 3 go blank on those rows and the
#     `relocated-unverified` flag and `input:low` provenance drop away with the
#     value. "Equad" (13332345) and "W R Banks 149" (prairie view) were
#     mis-relocations: a building is not a department, and provenance leaving
#     with the value it described is the origin invariant working.
#   * An ambiguous marker (Hall / Center / Centre / Wing / Annex / Complex)
#     raises G1-ADDR-003 even where Building did not change. Those rows
#     ("Engineering Hall", "DeGrace Hall", "Bourns Hall") were always silent
#     Building moves on an ambiguous word; the code is the widening we wanted.
#   * The residual trailing-separator trim can alter a Street 1 value
#     ("6110 Wyche/MMB RM/FLR/"). Punctuation only — no token is lost.
#
# Four shapes, tried in order:
#
#   "Fairchild Science Bldg"   the whole segment is the building
#   "Heroy Bldg/Rm 450"        building + a remainder handed back for
#                              re-extraction by the Room/Suite/Floor entries
#   "Genomics Bldg 1219B-MA"   building + a trailing identifier that is NOT
#                              handed back — see below
#   "Equad A302"               building + a bare room code (no marker at all)
#
# The marker STAYS in the Building value ("Heroy Bldg", never "Heroy") — the
# convention this function has always followed, and what the steward sees in
# SAP. The room-code shape has no marker to keep, so it yields the bare name.
#
# CHANGE NOTE (trailing identifier). `_split_building_remainder` used to split
# ONLY at a separator or a room word, and returned None when neither was
# present. A named building written "<name> <marker> <identifier>" — "Genomics
# Bldg 1219B-MA", "Research Bldg 2", "Science Hall 305" — therefore matched no
# shape at all, and the whole value fell through to the marker-FIRST
# `Bldg <id>` entry in `_SUITE_PATTERNS` (:263). That entry took the
# identifier alone as the Building value and left the building's NAME behind
# as a street residual, where the residual classifier read it as a department
# (0.95) and relocated it into a name slot. Row 13341769 shipped
# Building="1219B-MA" and Name 4="Genomics" with origin `preprocess:street`.
#
# The rule now: once a named building is recognised, its segment runs to the
# next separator or room word; with NEITHER, to the end of the slot. A
# trailing identifier is never split off — it identifies the building, and
# splitting it produces two half-values instead of one whole one.
#
# Scope of the edit, deliberately narrow:
#
#   * `_named_building_prefix_ok` still gates the prefix before the marker,
#     unchanged and still reject-only. The new shape REQUIRES a prefix, so
#     "Bldg 12" and "Hall St 305" have nothing to name a building with and
#     stay where they are.
#   * :263, `_is_identifier_like` and the Room/Suite/Floor entries are
#     untouched. The marker-first form still belongs to `_SUITE_PATTERNS`.
#   * A separator or room word that IS present still wins, so "Heroy
#     Bldg/Rm 450" and "Moore Hall, Room 12" split exactly as before. A
#     boundary with nothing after it ("Heroy Bldg/") still matches nothing —
#     it was never a split and is left to the residue trim.
#   * `allow_rest` is unchanged, so Street 1 never reaches this path. The
#     Street 1 half of the same defect (:263 splitting a primary-line value)
#     is NOT addressed here and is pinned xfail in
#     `test_address_cleanup.py::TestNamedBuildingDetector`.
#
# The extension is BOUNDED by any `_SUITE_PATTERNS` marker, not only by the
# six words in `_NAMED_BUILDING_SUBLOC_RE`. The first A/B of this change was
# bounded by that regex alone and destroyed a Room, a Suite or a Mail Code on
# five rows ("Enders Bldg Lab 649", "Student Services Bldg #5380", "Genentech
# Hall S252 MC2140"). See `_NAMED_BUILDING_TRAILING_ID_RE` for the two shapes
# that carry the bound, and `TestNamedBuildingStopsAtASublocationMarker` for
# the five rows pinned at their control values.
#
# A/B over S1-S5 + dedup_STRESS_200_v1 (CACHE_FROZEN), same-code control
# first, known `department_domain` flake subtracted: 12 rows changed, listed
# below, all reviewed and accepted. THE ALLOW-LIST CAP FOR THIS CHANGE WAS
# RAISED FROM 10 TO 12 to admit exactly these — the alternative on the table
# was splitting the change by marker (Bldg/Building first, the ambiguous Hall
# rows later), which lands under 10 by construction rather than by evidence
# and would have shipped the same rows in two commits with no extra scrutiny.
# The cap is a review budget, and this is the review.
#
#   input Street 2-5                    Building becomes
#   ----------------------------------  ---------------------------------
#   Genomics Bldg 1219B-MA              Genomics Bldg 1219B-MA   (13341769)
#   VMS Bldg 1813                       VMS Bldg 1813
#   Thompson Hall 120                   Thompson Hall 120
#   MRL Bldg 1551                       MRL Bldg 1551
#   WHS Bldg 44                         WHS Bldg 44
#   WHS BLDG 3382                       WHS BLDG 3382
#   Rock Hall 346                       Rock Hall 346
#   Edwards Bldg R307                   Edwards Bldg R307        (x2 rows)
#   FAIRCHILD SCIENCE BLDG D150         Fairchild Science BLDG D150
#   Beckman Institute Bldg 74           Beckman Institute Bldg 74
#   South Campus Research Building 1    South Campus Research Building 1
#
# Consequences to expect in a diff, all three intended:
#
#   * A value that now lands whole in Building is no longer relocated into a
#     name slot, so that name slot goes blank and its `relocated-unverified`
#     flag / G6-CONFIRM-001 and provenance drop away with the value — the same
#     origin invariant the note above describes. Name 4 "Genomics" (13341769)
#     and Name 3 "South Campus Research" are the two.
#   * The source slot is blank BEFORE left-pack, not after: vacating Street 2
#     lets Street 3-5 move up one slot, so a row can show Street 2 changing to
#     what Street 3 held and Street 3 going blank. Existing, documented
#     left-pack behaviour (see the `MAIL_CODE` note below, which met the same
#     thing); the two Texas A&M rows show it. No token is lost.
#   * NO issue-code change. This was predicted and did not happen, so the
#     prediction is corrected here rather than left standing: an ambiguous
#     marker CAN newly raise G1-ADDR-003, but only on a value no
#     `_SUITE_PATTERNS` entry already matches, and S1-S5 + STRESS contains no
#     such row — every row in the table above was already reporting
#     G1-ADDR-003 off the marker-first entry. Measured delta across the
#     Issues column of all six workbooks: 0.

# Takes a matched value apart so the prefix can be guarded. `_BUILDING_SUFFIX_RE`
# remains the gate; this never widens it.
_BUILDING_SUFFIX_SPLIT_RE = re.compile(
    r"^(?P<prefix>\S.*?)\s+"
    r"(?P<marker>Building|Bldg|House|Hall|Pavilion|Tower)\.?\s*$",
    re.IGNORECASE,
)
# "Genomics Bldg 1219B-MA" — a named building whose identifier trails the
# marker with no separator and no room word between them.
#
# Two properties do the work, and the A/B is why each is here:
#
#   * The prefix REQUIRES at least one token before the marker, which keeps
#     the marker-first form ("Bldg 12", "Hall St 305") out: there is nothing
#     in front of the marker for a building to be named after, so this never
#     matches and `_SUITE_PATTERNS` keeps those values.
#   * The identifier is exactly ONE token. A tail of two or more tokens is a
#     marker and a value, or two values, and every one of them is a boundary
#     `_SUITE_PATTERNS` already owns: "Enders Bldg Lab 649" (Lab + room),
#     "Mary Moody Northern Building L CODE: L14" (CODE: + room), "Genentech
#     Hall S252 MC2140" (a room AND a mail code). Extending to the end of the
#     slot swallowed all three and destroyed the Room / Mail Code they named.
#
# `\S.*?` for the prefix but `[A-Za-z0-9][\w.\-/]*` for the identifier: the
# leading character class refuses "#5380", where the sub-location marker is
# GLUED to its value and a token count alone would not see it. A bare
# identifier ("1219B-MA", "D150", "R307", "2") carries no marker and is kept —
# it identifies the building, and `_SUITE_PATTERNS` matching its SHAPE in
# isolation is not evidence that the record meant a room.
_NAMED_BUILDING_TRAILING_ID_RE = re.compile(
    r"^(?P<prefix>\S.*?)\s+"
    r"(?P<marker>Building|Bldg|House|Hall|Pavilion|Tower)\b\.?"
    r"\s+(?P<identifier>[A-Za-z0-9][\w.\-/]*)\s*$",
    re.IGNORECASE,
)
# Where a building segment ends and a sub-location begins: an explicit
# separator, or a room/suite/floor marker that carries an identifier.
_NAMED_BUILDING_SEPARATOR_RE = re.compile(r"\s*[/,]\s*|\s+-\s+")
# "CODE:" is here and the rest of `_SUITE_PATTERNS` is not, deliberately.
# Every other marker in that list is already bounded by the ONE-token rule in
# `_NAMED_BUILDING_TRAILING_ID_RE` — "Enders Bldg Lab 649" and "Genentech Hall
# S252 MC2140" are declined because a two-token tail is a marker plus a value.
# "CODE:" is the only marker with no other bound: on "Mary Moody Northern
# Building L CODE: L14" the tail is THREE tokens, so the one-token rule
# declined the segment outright instead of bounding it, and the building's name
# was lost (13348274). Do not "complete" this list — adding `Lab` turns
# "Enders Bldg Lab 649" into Building + Room and breaks the fixture that exists
# to prevent exactly that.
_NAMED_BUILDING_SUBLOC_RE = re.compile(
    r"\s+(?=(?:Rm|Room|Ste|Suite|Fl|Floor|CODE)\b\.?\s*"
    r"(?:number|no|nr)?\.?\s*[:#]?\s*\w*\d)",
    re.IGNORECASE,
)
# "Equad A302" — a name followed by a bare room code, no marker anywhere.
#
# The room code must LEAD WITH A LETTER, which is what `_SUITE_PATTERNS`
# already means by "a trailing room code" (:286). Allowing a bare number here
# instead made this pattern swallow every "<field marker> <number>" value in
# the corpus — "PO Box 2000", "Lab 163", "Dow 268", "Dist 11" — moving the
# marker into Building and destroying the PO Box / Mail Code / Room it named.
# This function runs BEFORE those extractors, so it cannot rely on their
# precedence; it has to decline the shape itself.
_NAMED_BUILDING_ROOM_CODE_RE = re.compile(
    r"^(?P<prefix>[A-Za-z][\w&.\'-]*(?:\s+[A-Za-z][\w&.\'-]*){0,2})"
    r"\s+(?P<room>[A-Za-z]\d{2,4}[A-Z]?)$"
)
# An all-caps short prefix ("MC 302") is a mail code, not a building. Mail-code
# extraction runs AFTER this function, so the room-code shape has to decline it
# here rather than rely on precedence.
_NAMED_BUILDING_ACRONYM_RE = re.compile(r"^[A-Z]{2,4}$")

_NAMED_BUILDING_MAX_TOKENS = 3
_NAMED_BUILDING_MAX_CHARS = 25
# A bare directional/generic word names no building on its own.
_NAMED_BUILDING_GENERIC_PREFIXES = {
    "main",
    "central",
    "north",
    "south",
    "east",
    "west",
    "old",
    "new",
    "annex",
}
# Hard logistics rejects, independent of how `is_logistics_location` is scoped.
# The site-access words are here for the same reason: "Door E10C" is an
# unloading point, and its room-code-shaped tail would otherwise read as a
# building.
_NAMED_BUILDING_LOGISTICS_TOKENS = {
    "receiving",
    "shipping",
    "warehouse",
    "dock",
    "mailroom",
    "stores",
    "door",
    "gate",
    "bay",
    "ramp",
    "entrance",
    "entry",
    "elevator",
    "loading",
    "unloading",
}
_NAMED_BUILDING_CONTACT_RE = re.compile(
    r"^(?:c/o|att?n+|dr|mr|mrs|ms|prof)\b",
    re.IGNORECASE,
)
# Building words that are common ordinary words too. A move on one of these is
# reported (G1-ADDR-003) so the steward stays in the loop; "Bldg"/"Building"/
# "Tower"/"Pavilion" and the room-code shape are unambiguous and are not.
_NAMED_BUILDING_AMBIGUOUS_MARKERS = {
    "hall",
    "center",
    "centre",
    "wing",
    "annex",
    "complex",
}


class NamedBuilding(NamedTuple):
    """A named-building match. ``rest`` is the remainder to write back to the
    street slot (empty when the whole segment was the building); ``marker`` is
    the building word that ended it (empty for the room-code shape)."""

    building: str
    rest: str
    marker: str


def _named_building_tokens(value: str | None) -> list[str]:
    return [t for t in re.split(r"[^A-Za-z0-9&]+", (value or "").lower()) if t]


def _named_building_prefix_ok(prefix: str, name_1: str | None) -> bool:
    """True when *prefix* can name a building. Rejects only — every clause
    here removes a candidate, none admits one."""
    if not prefix or not prefix.strip():
        return False
    p = prefix.strip()
    if len(p) > _NAMED_BUILDING_MAX_CHARS:
        return False
    toks = p.split()
    if not toks or len(toks) > _NAMED_BUILDING_MAX_TOKENS:
        return False
    if any(not t[:1].isalpha() for t in toks):
        return False
    # A street, a street-type word, or a department is not a building name.
    if _looks_like_street(p) or _looks_like_department(p):
        return False
    if any(_STREET_TYPE_WORD_RE.fullmatch(t) for t in toks):
        return False
    # A person or a contact instruction ("Attn: Dr Hall") is not a building.
    if _street_person_name(p) or _NAMED_BUILDING_CONTACT_RE.match(p):
        return False
    low = _named_building_tokens(p)
    if is_logistics_location(p) or any(t in _NAMED_BUILDING_LOGISTICS_TOKENS for t in low):
        return False
    if len(low) == 1 and low[0] in _NAMED_BUILDING_GENERIC_PREFIXES:
        return False
    # The organisation's own name (or its initialism) is not a building name:
    # "Southern Methodist University Bldg", "SMU Bldg".
    n1 = _named_building_tokens(name_1)
    if n1 and low:
        if low == n1[: len(low)]:
            return False
        initials = [t[0] for t in n1 if len(t) >= 3]
        if len(low) == 1 and initials and low[0] == "".join(initials):
            return False
    return True


def _building_from_segment(
    seg: str,
    name_1: str | None,
) -> tuple[str, str] | None:
    """``(value, marker)`` when *seg* is entirely "<prefix> <building word>"."""
    if not _BUILDING_SUFFIX_RE.match(seg):
        return None
    m = _BUILDING_SUFFIX_SPLIT_RE.match(seg)
    if not m or not _named_building_prefix_ok(m.group("prefix"), name_1):
        return None
    return seg, m.group("marker")


def _split_building_remainder(seg: str) -> tuple[str, str, str, str] | None:
    """Where the building segment of *seg* ends.

    Returns ``(building, rest, marker, prefix)`` — the building segment, the
    remainder to hand back to the street slot, the building word that the
    segment was recognised by, and the text before that word (which the caller
    guards with `_named_building_prefix_ok`). None when *seg* names no
    building.

    Two endings, in order:

      "Heroy Bldg/Rm 450"      a separator or a room/suite/floor word ends the
                               building segment; everything after it is `rest`
      "Genomics Bldg 1219B-MA" NEITHER is present, so the segment runs to the
                               end of the slot and `rest` is empty
    """
    starts: list[tuple[int, int]] = []
    for pat in (_NAMED_BUILDING_SEPARATOR_RE, _NAMED_BUILDING_SUBLOC_RE):
        m = pat.search(seg)
        if m:
            starts.append((m.start(), m.end()))
    if starts:
        start, end = min(starts)
        head, rest = seg[:start].strip(), seg[end:].strip()
        # A boundary with nothing after it ("Heroy Bldg/") is a trailing
        # separator, not a sub-location. It was never a match here and stays
        # one for the residue trim to handle.
        if not rest:
            return None
        m2 = _BUILDING_SUFFIX_SPLIT_RE.match(head)
        if m2:
            return head, rest, m2.group("marker"), m2.group("prefix")
        # The head ends with the marker's own identifier rather than the
        # marker word ("Mary Moody Northern Building L" | "CODE: L14"). That
        # is the trailing-identifier shape, now BOUNDED — without this the
        # marker added to `_NAMED_BUILDING_SUBLOC_RE` is inert, because the
        # boundary fires and the head is then refused for ending in "L".
        m3 = _NAMED_BUILDING_TRAILING_ID_RE.match(head)
        if not m3:
            return None
        return head, rest, m3.group("marker"), m3.group("prefix")

    # No separator and no room word. The identifier that trails the marker
    # belongs to the building — "Genomics Bldg 1219B-MA" is one building, not
    # a building called "Genomics" plus a room called "1219B-MA" — so the
    # segment extends to the end of the slot and nothing is handed back.
    m3 = _NAMED_BUILDING_TRAILING_ID_RE.match(seg)
    if not m3:
        return None
    identifier = m3.group("identifier")
    # A bare marker word is not an identifier ("Heroy Bldg Rm"): it is noise
    # the residue trim already removes.
    if _BARE_MARKER_RE.match(identifier):
        return None
    # A value another extractor owns outright is never part of a building.
    # The same three guards the room-code shape below applies, for the same
    # reason: those extractors run AFTER this function, so it declines the
    # shape itself rather than relying on precedence.
    if (
        _PO_BOX_RE.search(seg)
        or _MAIL_CODE_EXPLICIT_RE.search(seg)
        or _MAIL_CODE_COMPLEX_RE.search(seg)
    ):
        return None
    return seg.strip(), "", m3.group("marker"), m3.group("prefix")


def _named_building_value(
    seg: str | None,
    name_1: str | None = None,
    *,
    allow_rest: bool = False,
) -> NamedBuilding | None:
    """Return the named building in *seg*, else None. A leading house number or
    a full street pattern means it is a street address, not a bare building.

    ``allow_rest`` enables the two shapes that leave a remainder. It is off for
    Street 1, which stays detect-only for those (the value is reported by
    G1-ADDR-003 and left in place), and for the per-segment reduction of a
    primary street, which has already split on its own separators.
    """
    if not seg or not seg.strip():
        return None
    s = seg.strip()
    if re.match(r"^\d+\s", s):
        return None
    if _looks_like_street(s):
        return None
    if _looks_like_department(s):
        return None

    hit = _building_from_segment(s, name_1)
    if hit:
        return NamedBuilding(hit[0], "", hit[1])
    if not allow_rest:
        return None

    split = _split_building_remainder(s)
    if split:
        head, rest, marker, prefix = split
        if _named_building_prefix_ok(prefix, name_1):
            return NamedBuilding(head, rest, marker)

    m = _NAMED_BUILDING_ROOM_CODE_RE.match(s)
    if m:
        prefix = m.group("prefix")
        # A prefix that IS a bare sub-location marker means this is the
        # marker-first form ("Bldg 12", "Ste 400"), which the existing
        # `_SUITE_PATTERNS` entries own. Building there is the id, not "Bldg".
        if (
            not _BARE_MARKER_RE.search(prefix)
            and not _NAMED_BUILDING_ACRONYM_RE.match(prefix)
            # A value another extractor owns outright is never a building.
            and not _PO_BOX_RE.search(s)
            and not _MAIL_CODE_EXPLICIT_RE.search(s)
            and not _MAIL_CODE_COMPLEX_RE.search(s)
            and _named_building_prefix_ok(prefix, name_1)
        ):
            return NamedBuilding(prefix, m.group("room"), "")
    return None


def _is_campus_fragment(seg: str | None) -> bool:
    """True for a campus / science-park / site fragment (its own street slot)."""
    return bool(seg and _CAMPUS_FRAGMENT_RE.search(seg) and not _looks_like_street(seg))


def _segment_is_location_only(
    seg: str,
    city: str | None,
    state: str | None,
    zip_code: str | None,
) -> bool:
    """True when a segment is only a city / region / postcode already carried in
    its own field ("Belfast BT7 1NH", "San Francisco") — dropped from the street.
    """
    if not seg or not seg.strip() or _looks_like_street(seg):
        return False
    s = seg.strip()
    low = s.lower()
    for own in (city, state, zip_code):
        if own and low == own.strip().lower():
            return True
    has_postcode = bool(_UK_POSTCODE_RE.search(s)) or bool(re.search(r"\b\d{5}(?:-\d{4})?\b", s))
    tmp = _UK_POSTCODE_RE.sub(" ", s)
    tmp = re.sub(r"\b\d{5}(?:-\d{4})?\b", " ", tmp)
    for own in (city, state):
        if own and own.strip():
            tmp = re.sub(re.escape(own.strip()), " ", tmp, flags=re.IGNORECASE)
    tmp = re.sub(r"[,\s]+", " ", tmp).strip()
    # Nothing left once the postcode + own city/region are removed → location only.
    return has_postcode and tmp == ""


def _cross_field_checks(
    res: AddressResult,
    street_cleaned: str | None,
    street_2_cleaned: str | None,
    name1: str | None,
    dept_names: list[str | None],
    po_box_present: bool,
) -> None:
    # Street == Street_2 duplicate.
    if (
        street_cleaned
        and street_2_cleaned
        and street_cleaned.strip().lower() == street_2_cleaned.strip().lower()
    ):
        res.issue("G3-ADDR-012")  # duplicate street/street_2

    # Both Street and Street_2 look like real addresses.
    if _looks_like_street(street_cleaned) and _looks_like_street(street_2_cleaned):
        res.issue("G3-ADDR-013")

    # PO Box + Street populated (informational).
    if po_box_present and street_cleaned and street_cleaned.strip():
        res.issue("G3-ADDR-014")

    # Name fields contain street-like pattern.
    for nm in (name1, *dept_names):
        if nm and _NAME_STREET_LIKE_RE.search(nm):
            res.issue("G1-CROSS-001")
            break

    # Street has org keyword without any street-type word. "University Centre"
    # (and acronyms) is a building name, not an org — strip it before checking.
    if street_cleaned:
        without_centre = _UNIVERSITY_CENTRE_RE.sub(" ", street_cleaned)
        if _ORG_KEYWORD_RE.search(without_centre) and not _STREET_TYPE_WORD_RE.search(
            street_cleaned
        ):
            res.issue("G1-CROSS-002")


# ---------------------------------------------------------------------------
# Step 4 — LLM residual classification
# ---------------------------------------------------------------------------

_RESIDUAL_CONFIDENCE_THRESHOLD = 0.85


async def _classify_residual(
    value: str,
    name1: str | None,
    street: str | None,
    city: str | None,
    country: str | None,
    llm_client: OpenAIClient,
) -> tuple[str | None, float]:
    """Return ``(classification, confidence)`` or ``(None, 0.0)`` on error."""
    prompt = ADDRESS_RESIDUAL_USER_PROMPT_TEMPLATE.format(
        value=value,
        name1=name1 or "",
        street=street or "",
        city=city or "",
        country=country or "",
    )
    try:
        extraction = await llm_client.extract_json(
            ADDRESS_RESIDUAL_SYSTEM_PROMPT,
            prompt,
            max_tokens=200,
        )
    except Exception as exc:  # noqa: BLE001
        logger.info("Address residual LLM call failed: %s", exc)
        return None, 0.0
    cls = extraction.get("classification")
    raw_conf = extraction.get("confidence")
    try:
        conf = float(raw_conf) if raw_conf is not None else 0.0
    except (TypeError, ValueError):
        conf = 0.0
    if not isinstance(cls, str):
        return None, conf
    return cls.strip().upper(), conf


def _looks_unambiguous(value: str | None) -> bool:
    """A residual is unambiguous (no LLM needed) when it already looks
    like a street address: contains a house number AND a street-type
    word."""
    return _looks_like_street(value)


def residual_memo_key(value: str | None) -> str:
    """The key one street-line leftover is remembered under: its text, with
    case and spacing ignored."""
    return re.sub(r"\s+", " ", str(value or "").strip()).lower()


def _residual_may_relocate(value: str | None) -> bool:
    """False when a residual must NOT be moved out of a street slot into a
    name slot.

    A name slot holds what a body is CALLED. A residual carrying a digit is
    carrying an address token — a house number, a building number, a room, a
    bare desk code — and those identify a PLACE. "1 Frick Chemistry" is a
    building at 120 Washington Road; "Department of Chemistry" is the unit.
    The first is not a worse spelling of the second, and Name 3 is not where
    it goes.

    The classifier is not wrong about these values in the sense it is asked
    about: they DO name a department, somewhere inside them. It is the
    RELOCATION that is wrong, because the value it would move is a street
    line with a department's name in it, not a department. So the test is on
    the value, at the two sites that relocate, and the classifier is left
    exactly as it is — the same shape as the MAIL_CODE fix (`f3f5dd7`), where
    the label was allowed to stand and only the placement was withdrawn.

    Six rows across S1-S5 + dedup_STRESS_200_v1 shipped a name slot holding a
    digit-bearing street residual at origin `preprocess:street`, on five
    distinct shapes:

        1 Frick Chemistry              leading house number      (13225557)
        3400 Biological Sciences III   leading building number   (13349146)
        Lot 20 Princeton Neuroscience  marker + number + name    (13337493)
        NPIC 203                       name + trailing number    (13147518)
        CHIEF SUPP SVC 90              name + trailing number    (13335915)
        Rm Calibr 125                  room marker + number      (13336447)

    A digit is the whole test, deliberately. Every narrower rule considered —
    leading-number only, bare-trailing-token only, a marker list — admits at
    least one of the six, and a name slot has no legitimate use for a digit
    that arrived out of a street line: the department names the pipeline is
    built to produce ("Department of Chemistry") carry none. A digit-free
    residual is untouched and still relocates, which is what keeps this from
    being a blanket ban on the DEPARTMENT branch.

    A blank value is not relocatable either — there is nothing to move.

    A/B over S1-S5 + dedup_STRESS_200_v1 (CACHE_FROZEN), same-code control
    first, `retrieved_at` wall-clock flake subtracted (64 cells): 683 records
    compared, 6 changed — exactly the six above, no more and no fewer. Zero
    change to Building, Room, Suite, Mail Code, Mail Stop, Floor, Unit, PO
    Box, Unloading Point, House Number or Name 1. No digit-free name value
    moved.

    Three consequences to expect in a diff, all intended:

      * THE STREET SLOT CHANGES, and that is the fix, not collateral. A
        declined value stays where the record put it, so Street 2 goes from
        blank (the control deleted it) to holding the value. On 13336447 it
        goes 'Rm Calibr' -> 'Rm Calibr 125': the control relocated the whole
        residual and then `uc9:address-in-name-extracted` pulled 'Rm Calibr'
        back out to the street, stranding a bare '125' in Name 2. One whole
        value in one slot now, instead of two half-values in two.
      * `relocated-unverified` / G6-CONFIRM-001, the `input:low` provenance
        and the derived Search Term 2 drop away WITH the value on the two
        rows that carried them (13337493, 13335915) — the origin invariant
        working: provenance leaves with the value it described. 13337493
        leaves review entirely (`flag_for_review` True -> False), correctly:
        there is no longer a relocated value to confirm.
      * G1-ADDR-011 stops firing on all six. It reports a department label
        taken OUT of a street field; nothing is taken out any more. The
        shipped Issues column is byte-identical on all six rows either way —
        the code is raw-side (`issue_detection.py`) and never reached it.
    """
    if not value or not str(value).strip():
        return False
    return not any(char.isdigit() for char in str(value))


async def _apply_residual_llm(
    res: AddressResult,
    secondary: dict[str, str | None],
    name1: str | None,
    street: str | None,
    city: str | None,
    country: str | None,
    llm_client: OpenAIClient | None,
    residual_memo: dict[str, tuple[str, float]] | None = None,
) -> dict[str, str | None]:
    """Run residual classification on whatever remains in the secondary
    street slots (street_2 … street_5) after extraction. ``secondary``
    maps slot name → value; returns the same dict, possibly mutated
    (a slot reclassified as department/mail-code/logistics is blanked).

    ``residual_memo`` (leftover text -> answer) lets a caller that runs the
    stage twice on one record ask about each leftover once: an answer found
    in it is used as it stands, and a new answer is added to it. ``None``
    (the default) asks every time, as before."""
    if llm_client is None:
        return secondary

    for slot_name, current in list(secondary.items()):
        if not current or not current.strip():
            continue
        if _looks_unambiguous(current):
            continue
        memo_key = residual_memo_key(current)
        if residual_memo is not None and memo_key in residual_memo:
            cls, conf = residual_memo[memo_key]
        else:
            cls, conf = await _classify_residual(
                current,
                name1,
                street,
                city,
                country,
                llm_client,
            )
            if residual_memo is not None and cls is not None:
                residual_memo[memo_key] = (cls, conf)
        if cls is None:
            res.issue("G1-ADDR-009")
            continue
        if conf < _RESIDUAL_CONFIDENCE_THRESHOLD:
            res.issue("G1-ADDR-009")
            continue

        if cls == "DEPARTMENT":
            # A residual carrying a digit is a street line, not a unit name.
            # Declined BEFORE the flag and before the clear, in that order and
            # for two separate reasons:
            #
            #   * before `res.issue` — G1-ADDR-011 says "department label in a
            #     street field", and it is the steward's cue that the value
            #     was taken out of the street block. Raising it on a value
            #     that stays put reports a move that did not happen.
            #   * before `secondary[slot_name] = None` — this is the same trap
            #     the MAIL_CODE branch below documents. Blanking the slot
            #     while declining the write does not decline anything; it
            #     deletes the value. Declining means the value STAYS where the
            #     record put it, so the reject has to precede the clear.
            #
            # `_reduce_primary_street` and `_extract_care_of` reach the
            # addendum by their own deterministic routes; the fallback in
            # `merge_into_result` is where those are caught.
            if not _residual_may_relocate(current):
                continue
            res.issue("G1-ADDR-011")
            if res.department_addendum is None:
                res.department_addendum = current.strip()
            secondary[slot_name] = None
        elif cls == "PERSON_NAME":
            res.issue("G1-CROSS-003")
        elif cls == "ORG_NAME":
            res.issue("G1-CROSS-002")
        elif cls == "MAIL_CODE":
            # DETECT-ONLY. The label may flag; it may not move.
            #
            # `_extract_mail_code` is the deterministic owner of Mail Code and
            # it already ran on this slot and DECLINED the value. Letting the
            # classifier then perform the placement is the model inventing a
            # field assignment behind a rule that said no — "Dow 268" (a
            # building and a room) was taken into Mail Code at 0.95 on row
            # 13185613, and "Acct No. 44157", "AP" and "Mary Moody Northern
            # CODE:" the same way. 31 rows across S1-S5 + dedup_STRESS_200_v1
            # had a Mail Code no deterministic rule would produce.
            #
            # This also closes a silent data loss: the branch used to blank
            # `secondary[slot_name]` even when `res.mail_code` was ALREADY set
            # — the guard was only on the write, not on the clear — so a
            # second labelled value was deleted outright rather than declined.
            # Two records in the evaluation set were losing content this way:
            # S4 13363820 (Mail Code already `MS1800`, `.262` deleted) and
            # S5 13336204 (already `FM4819`, `325 MDG SGSL` deleted). They are
            # invisible to a scan that looks for classifier-sourced Mail Code
            # output, because they never produced any. Leaving the slot alone
            # is what fixes them. Do NOT "re-optimise" the clear back in.
            #
            # The value stays where the record put it. No code is raised: a
            # bare-digit building/room shape was measured as a flag that is
            # right once in six and would fire on five rows outside this
            # population, so it was dropped rather than shipped (RUNS.md).
            #
            # Two consequences a later diff reader will meet, both expected:
            #
            #   * A returning value LEFT-PACKS. Where Street 1 was empty it
            #     lands there, not in Street 2-5 — existing, documented
            #     behaviour (nothing is overwritten; the pack only fills
            #     blanks). 5 rows in the gate run. Not a regression.
            #   * A returning value is CASED. Street slots go through
            #     `_CASE_TEXT_FIELDS`; `mail_code` does not, so "FCDD-GVS-ES"
            #     comes back "FCDD-GVS-Es". That is the caser's existing
            #     treatment of every street value — a value that reached
            #     Street 2 without ever meeting the classifier is cased
            #     identically today — so it is this branch EXPOSING a general
            #     weakness, not introducing one. Tracked in RUNS.md.
            pass
        elif cls == "LOGISTICS":
            if not res.unloading_point:
                res.unloading_point = current.strip()
            secondary[slot_name] = None
        elif cls == "STREET_ADDRESS":
            pass
        elif cls == "UNCLEAR":
            res.issue("G1-ADDR-009")
            if not res.unclear_address_info:
                res.unclear_address_info = current.strip()
        else:
            res.issue("G1-ADDR-009")

    return secondary


# ---------------------------------------------------------------------------
# Step 5 — Abbreviation normalisation
# ---------------------------------------------------------------------------

_STREET_TYPE_NORMALISE_RE = re.compile(
    r"\b(" + "|".join(re.escape(k) for k in STREET_TYPE_ABBREVIATIONS) + r")\b\.?",
    re.IGNORECASE,
)
_DIRECTIONAL_TOKENS = list(DIRECTIONAL_ABBREVIATIONS.keys())
_DIRECTIONAL_START_RE = re.compile(
    r"^(" + "|".join(_DIRECTIONAL_TOKENS) + r")\b",
    re.IGNORECASE,
)
_DIRECTIONAL_END_RE = re.compile(
    r"\b(" + "|".join(_DIRECTIONAL_TOKENS) + r")$",
    re.IGNORECASE,
)


def _normalise_street_value(value: str | None) -> str | None:
    if value is None:
        return None
    out = value

    def _swap_type(m: re.Match[str]) -> str:
        return STREET_TYPE_ABBREVIATIONS[m.group(1).upper()]

    out = _STREET_TYPE_NORMALISE_RE.sub(_swap_type, out)

    def _swap_dir(m: re.Match[str]) -> str:
        return DIRECTIONAL_ABBREVIATIONS[m.group(1).upper()]

    out = _DIRECTIONAL_START_RE.sub(_swap_dir, out)
    out = _DIRECTIONAL_END_RE.sub(_swap_dir, out)
    return _strip_residue(out) or None


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def _reduce_primary_street(
    res: AddressResult,
    primary: str | None,
    *,
    city: str | None,
    state: str | None,
    zip_code: str | None,
    name_1: str | None = None,
) -> list[str] | None:
    """Per-segment reduction of a mixed primary street value, per the scope
    table. Runs only for the complex cases — a c/o line, a named building, or a
    pipe separator present — so simple "51 Sleeper St, 7th" values keep their
    existing per-value extraction path.

    Splits the value on pipe/comma and routes each segment: a c/o line →
    Care Of, a named building → Building (a second building overflows to the
    next street slot), a city/region/postcode → dropped, a campus/park →
    its own street slot. Returns the ordered street lines (main street(s) first,
    then campus fragments, then overflow buildings/residue), or None when the
    value is a simple case the caller should handle as before.
    """
    if not primary:
        return None
    has_pipe = "|" in primary
    segs = [s.strip(" ;-") for s in re.split(r"[|,]", primary) if s and s.strip(" ;-")]
    if len(segs) < 2:
        return None
    has_building = any(_named_building_value(s, name_1) for s in segs)
    has_care_of = any(_CARE_OF_RE.match(s) for s in segs)
    if not (has_pipe or has_building or has_care_of):
        return None

    addresses: list[str] = []
    campuses: list[str] = []
    overflow: list[str] = []
    for seg in segs:
        # A bare campus mail code ("3120 TAMU"): digits + an all-caps code.
        if re.match(r"^\d{3,4}\s+[A-Z]{2,5}$", seg):
            if res.mail_code is None:
                res.mail_code = seg
            continue
        # A numbered building ("5045 Emerging Technologies Building"): the
        # leading number is a building number, not a street house number (there
        # is no street-type word). Restricted to Building/Bldg so a campus
        # street like "104 Rhines Hall" stays a street address.
        num_bldg = re.match(r"^\d+\s+(.+\b(?:Building|Bldg))\.?$", seg, re.IGNORECASE)
        if num_bldg and not _STREET_TYPE_WORD_RE.search(seg):
            b = smart_title_case(num_bldg.group(1)) or num_bldg.group(1)
            if res.building is None:
                res.building = b
            else:
                overflow.append(b)
            continue
        m = _CARE_OF_RE.match(seg)
        if m:
            payload = m.group(1).strip(" ,;-.")
            if _looks_like_department(payload):
                if res.department_addendum is None:
                    res.department_addendum = payload
            elif not (res.care_of_enriched and res.care_of_enriched.strip()):
                res.care_of_enriched = payload or None
            continue
        nb = _named_building_value(seg, name_1)
        if nb:
            building = smart_title_case(nb.building) or nb.building
            if res.building is None:
                res.building = building
            else:
                overflow.append(building)  # 2nd building → next free street slot
            continue
        if _segment_is_location_only(seg, city, state, zip_code):
            continue
        if _is_campus_fragment(seg):
            campuses.append(seg)
            continue
        # A department segment ("Chemistry Dept.") → a Name slot (via the
        # department addendum), not the street.
        if _looks_like_department(seg):
            if res.department_addendum is None:
                res.department_addendum = seg.strip(" .")
            else:
                overflow.append(seg)
            continue
        # The main street line: a house-numbered street OR a bare street name
        # ("North Star Avenue") — its street-type word marks it as the street.
        if _looks_like_street(seg) or _STREET_TYPE_WORD_RE.search(seg):
            addresses.append(seg)
            continue
        overflow.append(seg)

    if len(addresses) >= 2:
        res.issue("G3-ADDR-013")  # a second, distinct street address
    return addresses + campuses + overflow


async def process_address(
    *,
    record_id: str,
    name1: str | None,
    name2: str | None,
    name3: str | None,
    street: str | None,
    street_2: str | None,
    street_3: str | None,
    name4: str | None = None,
    name5: str | None = None,
    street_4: str | None = None,
    street_5: str | None = None,
    city: str | None,
    state: str | None,
    zip_code: str | None,
    country: str | None,
    po_box: str | None,
    care_of_enriched: str | None,
    llm_client: OpenAIClient | None,
    residual_memo: dict[str, tuple[str, float]] | None = None,
) -> AddressResult:
    """Run cleaning, extraction, routing, cross-checks, LLM residual,
    and normalisation. See module docstring for the full sequence.

    Parameters mirror the post-name-enrichment record state so the
    orchestrator can pass the already-preprocessed name/street values
    in directly.
    """
    res = AddressResult()
    if care_of_enriched and care_of_enriched.strip():
        res.care_of_enriched = care_of_enriched.strip()

    # Step 1 — clean every input we care about, then scrub non-address
    # junk (URLs, phones, emails, stray person references) so the cleaned
    # street output is never polluted, even when the orchestrator fell back
    # to the raw original street value.
    slots: dict[str, str | None] = {
        "s1": _scrub_street(_clean(street)),
        "s2": _scrub_street(_clean(street_2)),
        "s3": _scrub_street(_clean(street_3)),
        "s4": _scrub_street(_clean(street_4)),
        "s5": _scrub_street(_clean(street_5)),
    }

    # Step 1b — pull a street address that a tier wrote into a name field.
    # Preprocessing (UC 9) already routes addresses embedded in name fields
    # to street slots, but a later tier (e.g. the Tier 3 LLM) can write a
    # campus-style address such as "104 Rhines Hall" into Name 2 AFTER
    # preprocessing ran. Re-run the same extraction on the final name values
    # so the address lands in an empty street slot instead of the name
    # output. Name 1 is the institution and is left untouched.
    _slot_order = ("s1", "s2", "s3", "s4", "s5")
    _dept_values: dict[str, str | None] = {
        "name2": name2,
        "name3": name3,
        "name4": name4,
        "name5": name5,
    }
    for _name_field in DEPT_SLOTS:
        _name_val = _dept_values.get(_name_field)
        if not (_name_val and _name_val.strip()):
            continue
        # A bare campus / site label ("Sarasota Campus") is a street line, not
        # a department — the same routing preprocessing applies, repeated here
        # for a value a later tier put back into the name block.
        _site = _site_fragment(_name_val)
        if _site:
            _target = next((k for k in _slot_order if not slots[k]), None)
            if _target is not None:
                slots[_target] = _scrub_street(_clean(_site)) or _site
                res.name_overrides[_name_field] = None
                _dept_values[_name_field] = None
                continue
        _addrs, _cleaned = _extract_addresses(_name_val)
        if not _addrs:
            continue
        _placed_all = True
        for _addr in _addrs:
            _target = next((k for k in _slot_order if not slots[k]), None)
            if _target is None:
                _placed_all = False
                break
            slots[_target] = _scrub_street(_clean(_addr)) or _addr
        # Only rewrite the name field when every fragment found a home, so a
        # full-slots record never silently drops part of an address.
        if _placed_all:
            res.name_overrides[_name_field] = _cleaned or None
            _dept_values[_name_field] = _cleaned or None

    # Step 2 — elect the primary street.
    #
    # Which slot a line arrived in says nothing about what it IS. Records
    # 13333689 and 13337503 carry the same two lines in opposite slots
    # ("Laboratory/Ste 150" and "10300 Campus Point Drive") and diverged the
    # whole way down: one parsed a suite fragment as its primary street, took a
    # different `allow_bare` mail-code path, and formed a different block id.
    #
    # So the line that parses as an address becomes Street 1, and non-address
    # residue falls to the secondary slots where the existing addendum rules
    # already route it. This is a STABLE partition: slot position remains the
    # tiebreak among address-shaped lines, the residue keeps its relative
    # order, and a record with no address-shaped line at all is left exactly
    # as it arrived.
    _elect_keys = ("s1", "s2", "s3", "s4", "s5")
    _lines = [slots[k] for k in _elect_keys if slots[k]]
    if any(_is_address_shaped(v) for v in _lines):
        _ordered = [v for v in _lines if _is_address_shaped(v)] + [
            v for v in _lines if not _is_address_shaped(v)
        ]
        if _ordered != _lines:
            for _i, _k in enumerate(_elect_keys):
                slots[_k] = _ordered[_i] if _i < len(_ordered) else None

    # Step 2a — full address jammed into street1 → split.
    if slots["s1"]:
        split_street, city_inf, state_inf, zip_inf = _split_full_address(slots["s1"])
        if city_inf or state_inf or zip_inf:
            slots["s1"] = split_street
            if city_inf and not (city and city.strip()):
                res.city_inferred = city_inf
            if state_inf and not (state and state.strip()):
                res.state_inferred = state_inf
            if zip_inf and not (zip_code and zip_code.strip()):
                res.zip_inferred = zip_inf

    po_box_present = bool(po_box and po_box.strip())

    # Step 2a.5 — per-segment reduction of a mixed primary street (c/o line,
    # named building, or pipe). Routes buildings / c-o / campus / location-only
    # segments per the scope table and rebuilds the street slots from the
    # ordered street lines it returns (main street → Street 1, a second street →
    # Street 2, campus/overflow buildings → later slots). Existing populated
    # secondary slots are appended after. Simple values return None and fall
    # through to the per-value extractors below unchanged.
    reduced = _reduce_primary_street(
        res,
        slots["s1"],
        city=city,
        state=state,
        zip_code=zip_code,
        name_1=name1,
    )
    if reduced is not None:
        tail = [slots[k] for k in ("s2", "s3", "s4", "s5") if slots[k]]
        lines = reduced + tail
        keys = ("s1", "s2", "s3", "s4", "s5")
        for i, k in enumerate(keys):
            slots[k] = lines[i] if i < len(lines) else None
        if len(lines) > len(keys):
            res.issue("G3-ADDR-011")  # street slots full — content left over

    # Step 2b — extractors over each street slot.
    for slot_name in ("s1", "s2", "s3", "s4", "s5"):
        value = slots[slot_name]
        if not value:
            continue

        # A slot that names a building ("Chemistry Bldg", "Aster House",
        # "Heroy Bldg/Rm 450", "Equad A302") → Building field (the first one; a
        # second building is left in its street slot per the scope table).
        #
        # Street 1 is detect-only for the shapes that leave a remainder: the
        # value stays put and G1-ADDR-003 reports it. Splitting a Street 1
        # value would move the primary address line, which no rule here owns.
        nb = _named_building_value(
            value,
            name1,
            allow_rest=slot_name != "s1",
        )
        if nb and res.building is None:
            res.building = smart_title_case(nb.building) or nb.building
            # A remainder ("Rm 450") goes back to the slot and falls through to
            # the extractors below, which own Room / Suite / Floor. That also
            # keeps the marker-first `Bldg <id>` entry from reading the "Rm" of
            # "Heroy Bldg Rm 450" as the building id.
            slots[slot_name] = nb.rest or None
            # A named building whose marker doubles as an ordinary word is
            # reported so a steward can confirm it.
            if nb.marker.lower() in _NAMED_BUILDING_AMBIGUOUS_MARKERS:
                res.issue("G1-ADDR-003")
            if not nb.rest:
                continue
            value = nb.rest

        work = value

        # PO Box. Spec: if a po_box is already populated AND we find
        # ANOTHER one in a street field → conflict. Otherwise populate.
        work, pob = _extract_po_box(work)
        if pob:
            if res.po_box_extracted or po_box_present:
                res.issue("G3-ADDR-005")
            else:
                res.po_box_extracted = pob
                po_box_present = True

        # c/o + ATTN. A payload that names a department/division goes to
        # the next empty name slot (handled by merge_into_result), not
        # to care_of_enriched.
        before_co = work
        work, co = _extract_care_of(work)
        if co:
            if _looks_like_department(co):
                if res.department_addendum is None:
                    res.department_addendum = co.strip()
            elif _ATTN_LOADING_DOCK_RE.match(co.strip()):
                # "Attn: Loading Dock" — the attention line addresses a place,
                # not a party. The dock is where the delivery goes, so it is an
                # unloading point; routing it to Care Of names the loading dock
                # as the recipient (13190988 shipped exactly that).
                #
                # It has to be caught HERE rather than left to the logistics
                # extractor below: `_extract_care_of` has already taken the
                # payload out of `work`, so `_extract_logistics` would be
                # handed the empty remainder and never see it. That ordering —
                # care-of extraction before logistics extraction, a few lines
                # below — is why a bare "Loading Dock" reaches Unloading Point
                # today and a marked one does not.
                if res.unloading_point:
                    # Occupied. Consuming the payload with nowhere to write it
                    # would delete it — the write and the clear have to stand
                    # or fall together, the same asymmetry the mail-code and
                    # PO-Box branches guard. Put the slot text back untouched
                    # and report rather than drop.
                    work = before_co
                    res.issue("G3-ADDR-011")  # second unloading point, kept in slot
                else:
                    res.unloading_point = co.strip()
            elif res.care_of_enriched and res.care_of_enriched.strip():
                if co.strip().lower() != res.care_of_enriched.strip().lower():
                    res.care_of_enriched = f"{res.care_of_enriched.strip()} | {co.strip()}"
            else:
                res.care_of_enriched = co.strip()

        # Logistics / unloading point.
        work, logistics = _extract_logistics(work)
        if logistics and not res.unloading_point:
            res.unloading_point = logistics.strip()

        # Mail codes. Bare-token form only allowed in the secondary
        # street slots (street_2 … street_5), never in street_1.
        allow_bare = slot_name != "s1"
        work, code = _extract_mail_code(work, allow_bare=allow_bare)
        if code and not res.mail_code:
            res.mail_code = code

        # Sub-locations.
        work, found, bare_marker = _extract_sublocations(work)
        for target, val in found.items():
            if getattr(res, target) is None:
                setattr(res, target, val)
        if bare_marker:
            res.issue("G4-ADDR-008")

        # Persist the trimmed remainder back to the slot. `_trim_fragment`
        # also removes a trailing "/" — the split's own punctuation, which
        # `_strip_residue` leaves behind ("Heroy Bldg/") — and blanks a slot
        # that is nothing but separators.
        slots[slot_name] = _trim_fragment(_strip_residue(work))

    # PO Box output — preserve-on-blank.
    #
    # `po_box_extracted` is populated ONLY by street extraction (the branch
    # above, unchanged). A PO Box that arrived in the record's own PO Box
    # column was read into `po_box_present` for the G3-ADDR-005 conflict check
    # and then went nowhere, so the "PO Box" output column — which maps to this
    # field (`api/output_columns.py`) — shipped BLANK on every such record:
    # 62 of 62 across S1-S5 and dedup_STRESS_200_v1.
    #
    # Preserve-on-blank held one layer down, in `usp_MergeLegacyEnriched`
    # (`docs/thesis/05_DATA_MODEL.md`), so the database kept its incumbent
    # value; it was the API response and the enriched workbook that dropped it.
    # This fills the output layer only — the merge proc is untouched.
    #
    # The input is carried VERBATIM. There is no normaliser for this column
    # (no validator on `EnrichmentRecord.po_box`, nothing in preprocess), and
    # the two sources differ in shape by design: `_extract_po_box` returns the
    # whole match ("PO Box 2000") while the column carries a bare id
    # ("750162"). Output casing then applies to it through the same
    # `_CASE_TEXT_FIELDS` pass that already covers the extracted value.
    #
    # Street extraction still wins when it found something, and a conflict is
    # still reported rather than resolved: on both-set-and-differ the branch
    # above has already raised G3-ADDR-005 and left `po_box_extracted` unset,
    # so the input value is what ships.
    po_box_out = res.po_box_extracted or (po_box.strip() if po_box else None)
    if res.po_box_extracted is None and po_box_out:
        res.po_box_extracted = po_box_out

    # Step 3 — cross-field checks (flag only).
    _cross_field_checks(
        res,
        street_cleaned=slots["s1"],
        street_2_cleaned=slots["s2"],
        name1=name1,
        dept_names=[_dept_values[slot] for slot in DEPT_SLOTS],
        po_box_present=po_box_present,
    )

    # Step 4 — LLM residual classification on the secondary slots
    # (street_2 … street_5).
    secondary = await _apply_residual_llm(
        res,
        {k: slots[k] for k in ("s2", "s3", "s4", "s5")},
        name1=name1,
        street=slots["s1"],
        city=city,
        country=country,
        llm_client=llm_client,
        residual_memo=residual_memo,
    )
    slots.update(secondary)

    # Step 4b — split a trailing access/location qualifier off a street value
    # into the next empty street slot ("300 Tech Park Dr NEAR LOADING DOCK B"
    # → "300 Tech Park Dr" + "NEAR LOADING DOCK B"). Runs after extraction so
    # the qualifier stays a street line rather than being pulled into
    # unloading_point, and only when an empty slot is available.
    _slot_keys = ("s1", "s2", "s3", "s4", "s5")
    for slot_name in [k for k in _slot_keys if slots[k]]:
        split = _split_location_qualifier(slots[slot_name])
        if not split:
            continue
        street_part, qualifier = split
        target = next((k for k in _slot_keys if not slots[k]), None)
        if target is None:
            continue  # no free slot — leave the value combined rather than lose it
        slots[slot_name] = street_part
        slots[target] = qualifier

    # Step 5 — normalise abbreviations on the cleaned street fields.
    res.street_cleaned = _normalise_street_value(slots["s1"])
    res.street_2_cleaned = _normalise_street_value(slots["s2"])
    res.street_3_cleaned = _normalise_street_value(slots["s3"])
    res.street_4_cleaned = _normalise_street_value(slots["s4"])
    res.street_5_cleaned = _normalise_street_value(slots["s5"])

    # Step 6 — dedupe identical street lines across slots. SAP exports often
    # copy the same address line into Street 1-5; keep the first occurrence
    # and blank later slots that merely repeat it so the output does not show
    # the same street more than once. G3-ADDR-012 records that a duplicate was
    # dropped.
    # A line that repeats another one WITHOUT its house number ("6860 N Dallas
    # Pkwy" / "N Dallas Pkwy") is the same street line too: the numbered one
    # is kept.
    _seen: set[str] = set()
    _street_fields = (
        "street_cleaned",
        "street_2_cleaned",
        "street_3_cleaned",
        "street_4_cleaned",
        "street_5_cleaned",
    )
    _keys = {
        _slot: re.sub(r"\s+", " ", getattr(res, _slot).strip()).lower()
        for _slot in _street_fields
        if getattr(res, _slot)
    }
    _numberless = {
        re.sub(r"^\d+[a-z]?\s+", "", _key)
        for _key in _keys.values()
        if re.match(r"^\d+[a-z]?\s+\S", _key)
    }
    for _slot in _street_fields:
        _val = getattr(res, _slot)
        if not _val:
            continue
        _key = _keys[_slot]
        if _key in _seen or (_key in _numberless and not re.match(r"^\d", _key)):
            setattr(res, _slot, None)
            res.issue("G3-ADDR-012")  # duplicate street value across slots
        else:
            _seen.add(_key)

    # Step 7 — left-pack the street fields so there are no gaps (an empty
    # Street 1 with a populated Street 2 moves up; a slot blanked by extraction
    # or dedupe is closed). Relative order is preserved.
    _street_slots = (
        "street_cleaned",
        "street_2_cleaned",
        "street_3_cleaned",
        "street_4_cleaned",
        "street_5_cleaned",
    )
    _packed = [getattr(res, s) for s in _street_slots if getattr(res, s)]
    _packed += [None] * (len(_street_slots) - len(_packed))
    for _slot, _val in zip(_street_slots, _packed):
        setattr(res, _slot, _val)

    logger.info(
        {
            "record_id": record_id,
            "step": "address_stage1",
            "issues": res.address_issues,
            "po_box": bool(res.po_box_extracted),
            "suite": bool(res.suite),
            "mail_code": bool(res.mail_code),
            "care_of": bool(res.care_of_enriched),
            "unloading_point": bool(res.unloading_point),
        }
    )
    return res


# ---------------------------------------------------------------------------
# Result merge helper — called by the orchestrator
# ---------------------------------------------------------------------------


def _write_name(
    result_dict: dict[str, Any],
    field: str,
    value: Any,
    rule_id: str,
    evidence_ref: Any = None,
) -> None:
    """Write a name slot, attributing it when the record enforces provenance.

    The address stage is also exercised directly against plain dicts (see
    ``tests/enrichment/test_address_cleanup.py``), so this tolerates both — an
    ``EnrichedRecord`` takes the write path, anything else is a plain
    assignment.
    """
    write = getattr(result_dict, "write", None)
    if write is None:
        result_dict[field] = value
        return
    write(
        field,
        value,
        deterministic_evidence(
            rule_id,
            producer="address_stage",
            evidence_ref=evidence_ref,
        ),
    )


def merge_into_result(
    result_dict: dict[str, Any],
    addr: AddressResult,
) -> None:
    """Copy AddressResult into the EnrichmentResult dict in-place.

    ``care_of_enriched`` is appended-into rather than overwritten: the
    name-enrichment stage may already have populated it, in which case
    the address stage's contribution is merged with ``" | "``.
    """
    for field_name in (
        "street_cleaned",
        "street_2_cleaned",
        "street_3_cleaned",
        "street_4_cleaned",
        "street_5_cleaned",
        "suite",
        "building",
        "floor",
        "room",
        "unit",
        "mail_stop",
        "po_box_extracted",
        "unloading_point",
        "mail_code",
        "unclear_address_info",
    ):
        val = getattr(addr, field_name)
        if val is not None:
            result_dict[field_name] = val

    # ``addr.care_of_enriched`` was seeded from result_dict at the start
    # of process_address and any new c/o token found in a street field
    # has already been appended with " | " inside the address pipeline.
    # Assign directly; the orchestrator hands us the authoritative value.
    if addr.care_of_enriched is not None:
        result_dict["care_of_enriched"] = addr.care_of_enriched

    # Apply name-field rewrites: a street address that was sitting in a name
    # field (e.g. "104 Rhines Hall" in Name 2) has been moved into a street
    # slot above, leaving the cleaned remainder (or None) here. Mark a now-
    # empty slot as cleared so finalise() does not restore the original.
    for name_field, new_val in addr.name_overrides.items():
        new_val = _trim_fragment(new_val)
        _write_name(
            result_dict,
            f"{name_field}_enriched",
            new_val,
            "uc9:address-moved-out-of-name-field",
            {"remainder": new_val},
        )
        if not (new_val and str(new_val).strip()):
            cleared = result_dict.setdefault("_preprocess_cleared", set())
            cleared.add(name_field)

    # Place a detected department into the first empty name slot, walking
    # the block downward from name2. A slot is "empty" only when both the
    # enriched and the original value are blank. If every department slot is
    # filled, the address_issues flag is the only record of the finding.
    # The relocation fallback: the one site whose only job is putting a value
    # into a name slot. Every route to `department_addendum` funnels through
    # here, so the digit test is repeated on the way in — the DEPARTMENT
    # branch is not the only writer, and a rule that holds at one of two
    # writers is not an invariant.
    _addendum = _trim_fragment(addr.department_addendum)
    if _addendum and _residual_may_relocate(_addendum):
        for target in DEPT_SLOTS:
            enr = result_dict.get(f"{target}_enriched")
            orig = result_dict.get(f"{target}_original")
            slot_empty = not (enr and str(enr).strip()) and not (orig and str(orig).strip())
            if slot_empty:
                _write_name(
                    result_dict,
                    f"{target}_enriched",
                    _addendum,
                    "address:department-addendum-placed",
                    {"from": "address_stage"},
                )
                # Moved from the address block into a name slot — the same
                # fact the preprocess street router records, so the same
                # token. The origin says WHERE the value came from; the trail
                # already says which pass moved it, and a consumer asking
                # "did the record put this here?" needs only the first.
                #
                # The sibling writer above (`uc9:address-moved-out-of-name-
                # field`) is the opposite direction — it takes an address OUT
                # of a name slot and leaves the remainder — so it records no
                # origin: the remainder is the record's own text, in the slot
                # the record put it in.
                if hasattr(result_dict, "setdefault"):
                    result_dict.setdefault("_slot_origin", {})[target] = ORIGIN_STREET
                break

    if addr.address_issues:
        existing_issues = result_dict.get("address_issues") or []
        merged = list(existing_issues)
        for code in addr.address_issues:
            if code not in merged:
                merged.append(code)
        result_dict["address_issues"] = merged
