"""Address step 3: cross-field checks, street shapes and named buildings."""

from __future__ import annotations

import re
from typing import NamedTuple

from enrichment.address.address_result import AddressResult
from enrichment.address.extractors import (
    _BARE_MARKER_RE,
    _MAIL_CODE_COMPLEX_RE,
    _MAIL_CODE_EXPLICIT_RE,
    _PO_BOX_RE,
    _looks_like_department,
)
from enrichment.address.street_patterns import (
    _STREET_TYPE_WORD_RE,
    _STREET_TYPES_ALT,
    _has_street_type,
)
from enrichment.names.canonical_checks import is_logistics_location
from enrichment.names.rules.opaque_codes import _street_person_name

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
