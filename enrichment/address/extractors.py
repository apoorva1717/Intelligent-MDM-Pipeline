"""Address steps 1 and 2: cleaning, and the extractors (PO box, sub-locations, care-of, logistics, mail code, full address)."""

from __future__ import annotations

import re
from typing import Any

from enrichment.address.street_patterns import _STREET_START_RE, _has_street_type
from enrichment.names.canonical_checks import is_logistics_location
from enrichment.names.rules.common import _CO_ATTN_MARKER
from enrichment.names.rules.emails import _EMAIL_RE
from enrichment.names.rules.opaque_codes import _PHONE_RE, _URL_RE, _street_person_name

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
