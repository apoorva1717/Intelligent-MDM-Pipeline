"""UC 9: street addresses and delivery instructions written into name fields."""

from __future__ import annotations

import re

from enrichment.address.locality import CONTRADICTED, compare_locality
from enrichment.names.name_slots import NAME_SLOT_LABELS
from enrichment.names.preprocess_result import STREET_SLOTS, PreprocessResult
from enrichment.names.rules.common import _street_is_org_name

#: Long form -> the abbreviation, for comparing two spellings of one address.
#:
#: Directionals are here for the same reason the street types are: "S Main St"
#: and "301 South Main St" are one address, and comparing raw tokens reported
#: them as two ("s" != "south"). The map is long -> short throughout, so the
#: abbreviated spellings pass through untouched.
#:
#: A directional is also a word that starts a real name ("North Star Blvd" ->
#: "n star blvd"). That is harmless for a comparison, where both sides are
#: normalised the same way, and this map is only ever used for comparison —
#: never to rewrite a value the pipeline ships.
_STREET_TYPE_NORM = {
    "boulevard": "blvd",
    "avenue": "ave",
    "street": "st",
    "road": "rd",
    "drive": "dr",
    "lane": "ln",
    "parkway": "pkwy",
    "highway": "hwy",
    "court": "ct",
    "place": "pl",
    "terrace": "ter",
    "circle": "cir",
    "square": "sq",
    "suite": "ste",
    "north": "n",
    "south": "s",
    "east": "e",
    "west": "w",
    "northeast": "ne",
    "northwest": "nw",
    "southeast": "se",
    "southwest": "sw",
}


def _norm_street_key(value: str | None) -> str:
    """Normalise a street value for duplicate comparison: lowercase, drop
    punctuation, canonicalise street-type words, collapse whitespace."""
    if not value:
        return ""
    s = re.sub(r"[.,]", " ", value.lower())
    toks = [_STREET_TYPE_NORM.get(t, t) for t in s.split()]
    return " ".join(toks).strip()


def _duplicates_existing_street(
    fragment: str,
    res: "PreprocessResult",
    house_number: str | None,
) -> bool:
    """True when *fragment* duplicates a populated street field — either the
    field verbatim, or the field prefixed with the record's House Number
    ("4200 Research Blvd" duplicates Street 1 "RESEARCH BLVD" + House Number
    "4200"). Normalised and case-insensitive."""
    nf = _norm_street_key(fragment)
    if not nf:
        return False
    hn = (house_number or "").strip()
    for slot in STREET_SLOTS:
        v = getattr(res, slot)
        if not (v and v.strip()):
            continue
        nv = _norm_street_key(v)
        if not nv:
            continue
        if nf == nv:
            return True
        if hn and nf == _norm_street_key(f"{hn} {v}"):
            return True
    return False


# ---------------------------------------------------------------------------
# A street line carrying a delivery instruction, written into a name slot
# ---------------------------------------------------------------------------
#
# "Crystalline Dr. Loading Dock" — a street line and the instruction telling
# the carrier where to unload, in one field, in the NAME block.
# `_ADDRESS_PATTERNS` cannot see it: the unnumbered-street pattern is anchored
# to the whole value and the qualifier trails it, and every other pattern wants
# a house number this record keeps in its own column. With nothing to route it,
# the slot reached the grounded lane, which classified it `noise` — the
# classification is right, and clearing the field on it threw the address away.
#
# `enrichment.address.address_processing._split_location_qualifier` splits the same
# shape off a STREET slot. It is not reused here because it requires a house
# number in the street part, which is exactly what a value sitting in the name
# block does not have; the vocabulary below is that function's, and the two are
# meant to stay in step.
_NAME_STREET_TYPES = (
    r"St|Street|Ave|Avenue|Blvd|Boulevard|Rd|Road|Dr|Drive|Ln|Lane|"
    r"Hwy|Highway|Pkwy|Parkway|Ct|Court|Way|Pl|Place|Ter|Terrace|Cir|Circle"
)


_NAME_ACCESS_PREPOSITIONS = r"Near|Behind|Beside|Adjacent|Across|Opposite|Next\s+To|In\s+Front\s+Of"


_NAME_ACCESS_LEAD = (
    rf"{_NAME_ACCESS_PREPOSITIONS}|"
    r"Gate|Dock|Loading|Unloading|Warehouse|Entrance|Entry|Bay|Ramp|Elevator|"
    r"Receiving|Shipping"
)


_NAME_ACCESS_PREPOSITION_RE = re.compile(
    rf"^(?:{_NAME_ACCESS_PREPOSITIONS})\b",
    re.IGNORECASE,
)


_NAME_STREET_ACCESS_RE = re.compile(
    rf"^(?P<street>\S+(?:\s+\S+)*?\s+(?:{_NAME_STREET_TYPES})\b\.?)\s+"
    rf"(?P<qual>(?:{_NAME_ACCESS_LEAD})\b.*)$",
    re.IGNORECASE,
)


def _split_street_access_qualifier(value: str | None) -> tuple[str, str] | None:
    """Split "<street line> <delivery instruction>" into its two halves.

    ``"Crystalline Dr. Loading Dock"`` → ``("Crystalline Dr", "Loading
    Dock")``. Returns None when *value* is not that shape.

    The street part needs at least one word in front of the street-type word,
    so a value that IS the instruction ("Dock Loading Bay") has no street to
    split off and is left for the address stage's logistics extractor. A part
    that reads as an organisation is refused outright — "Park Lane Shipping"
    is a company, not a street with an instruction after it.
    """
    if not value or not value.strip():
        return None
    match = _NAME_STREET_ACCESS_RE.match(value.strip())
    if not match:
        return None
    street = match.group("street").strip(" ,;-.")
    qualifier = match.group("qual").strip(" ,;-")
    if not street or not qualifier:
        return None
    if _street_is_org_name(street) or _street_is_org_name(value.strip()):
        return None
    # A one-word instruction is not enough to cut a name in two: "Park Lane
    # Shipping" is a company whose last word happens to be a logistics one,
    # and splitting it would file the company as a street. Either the
    # instruction names a place ("Loading Dock", "Receiving Bay") or it leads
    # with a positional preposition, which nothing else in a name does.
    if len(qualifier.split()) < 2 and not _NAME_ACCESS_PREPOSITION_RE.match(qualifier):
        return None
    return street, qualifier


def _record_site_conflict(
    res: PreprocessResult,
    field_name: str,
    place: str,
    city: str | None,
    region: str | None,
) -> None:
    """Note a site qualifier whose place the record's address contradicts.

    Silent when the two agree ("Merck Research Laboratories - Rahway, NJ" on a
    Rahway record says nothing new) and when the record states no place of its
    own to compare against — a contradiction needs two claims, and one is not
    manufactured out of a blank column.

    Only the first conflict is kept. A second one is the same finding about
    the same record, and a reason listing both asks a reviewer to settle two
    questions where there is one: which place this record is for.
    """
    if res.site_conflict is not None:
        return
    site_city, _, site_region = place.partition(",")
    verdict, _detail, _scope = compare_locality(
        stated_city=site_city.strip(),
        stated_region=site_region.strip(),
        city=city,
        region=region,
    )
    if verdict != CONTRADICTED:
        return
    label = NAME_SLOT_LABELS.get(field_name, field_name)
    stated = ", ".join(p for p in ((city or "").strip(), (region or "").strip()) if p)
    res.site_conflict = f"{label} states {place}; record says {stated}"
