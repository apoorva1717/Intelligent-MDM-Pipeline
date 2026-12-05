"""Patterns and checks shared by several preprocessing rules."""

from __future__ import annotations

import re

from enrichment.names.units import (
    is_granular_unit,
    is_unit_construction,
    looks_like_research_institution,
)
from enrichment.names.canonical_checks import is_logistics_location

_AP_PATTERNS = [
    re.compile(r"\baccounts?\s+payable\b", re.IGNORECASE),
    re.compile(r"\baccts?\.?\s+payable\b", re.IGNORECASE),
    re.compile(r"\bacct\.?\s+payable\b", re.IGNORECASE),
    re.compile(r"\ba\s*/\s*p\b", re.IGNORECASE),
    # "AP Invoice", "AP Dept", "A/P Dept", "AP Department", "AP Div", "AP Division"
    re.compile(r"\bap\b(?:\s+invoice|\s+dept|\s+department|\s+div|\s+division)", re.IGNORECASE),
    re.compile(r"\baccounts?\s+pay\b", re.IGNORECASE),
    # "Acct Pay", "Accts Pay", "Acct. Pay" — the clipped SAP spelling.
    re.compile(r"\baccts?\.?\s+pay\b", re.IGNORECASE),
]


def _is_ap_reference(text: str) -> bool:
    if not text:
        return False
    return any(p.search(text) for p in _AP_PATTERNS)


#: The one spelling of the receiving desk. Deliberately carries no designator
#: word: `expand_abbreviations` turns "Dept" into "Department" and
#: `canonicalise_unit_name` inverts an "X Department" suffix, so a canonical
#: "Receiving Dept" would ship as "Department of Receiving". "Receiving" is a
#: fixed point of both passes — the same property that lets `AP_CANONICAL`
#: hold — so nothing downstream has to restate an invariant to protect it.
RECG_CANONICAL = "Receiving"


#: The code as it arrives. A whole word in any case — "RECGA" and "PRECG" are
#: other tokens and are left as written.
RECG_CODE = "recg"


def _is_recg_reference(value: str) -> bool:
    """True when *value* is the receiving desk and nothing else — the SAP code
    "RECG" or the word "Receiving", whole field, any case."""
    return bool(value) and value.strip().lower() in (RECG_CODE, RECG_CANONICAL.lower())


# Street-type suffixes as whole words.
_STREET_SUFFIXES = (
    r"St|Street|Ave|Avenue|Blvd|Boulevard|Rd|Road|Dr|Drive|Ln|Lane|"
    r"Way|Hwy|Highway|Pl|Place|Pkwy|Parkway|Ct|Court|Ter|Terrace|"
    r"Cir|Circle|Sq|Square"
)


# Building / hall words that, when preceded by a HOUSE NUMBER, mark a
# campus-style street address (e.g. "100 Rhines Hall", "104 Weil Hall",
# "20 Smith Building"). Without a leading number a value like "Rhines Hall"
# is just a named building (routed to the Building field, not the street).
_BUILDING_PLACE_WORDS = r"Hall|Building|Bldg|Pavilion|Tower|Annex|Wing|Complex"


# Patterns that indicate address content inside a name field.
# Street-name tokens allow both capitalised words ("Main", "Wolfe",
# "Torrey Pines") and numeric ordinals ("42nd", "5th", "1st") because
# real US addresses frequently use numeric street names.
_STREET_TOKEN = r"(?:[A-Z][\w\-]*|\d+(?:st|nd|rd|th))"


# Optional cardinal direction prefix / suffix — N, S, E, W,
# NW, NE, SW, SE, with optional dots (N.W., S.E.) or slashes.
_DIRECTION = r"(?:N\.?W\.?|N\.?E\.?|S\.?W\.?|S\.?E\.?|N\.?|S\.?|E\.?|W\.?)"


_ADDRESS_PATTERNS = [
    # "123 Main St", "600 N Wolfe St", "77 Massachusetts Ave",
    # "235 E 42nd St", "10 5th Ave", "1500 NW 12th Blvd",
    # "129000 N.W. 38th Avenue"
    re.compile(
        rf"\b\d+\s+(?:{_DIRECTION}\s+)?{_STREET_TOKEN}(?:\s+{_STREET_TOKEN})*\s+(?:{_STREET_SUFFIXES})(?:\s+{_DIRECTION})?\b\.?",
        re.IGNORECASE,
    ),
    # House number + named building/hall: "100 Rhines Hall", "20 Smith
    # Building". Requires the leading number so an unnumbered named building
    # ("Rhines Hall") is left for the Building-field router instead.
    re.compile(
        rf"\b\d+\s+(?:{_DIRECTION}\s+)?{_STREET_TOKEN}(?:\s+{_STREET_TOKEN})*\s+(?:{_BUILDING_PLACE_WORDS})\b\.?",
        re.IGNORECASE,
    ),
    # Named building/hall + room number: "Rhines Hall 104", "Smith Building
    # 200" (the number trails the building name). The trailing number keeps
    # an unnumbered building name out of this pattern.
    re.compile(
        rf"\b{_STREET_TOKEN}(?:\s+{_STREET_TOKEN})*\s+(?:{_BUILDING_PLACE_WORDS})\s+\d+[A-Za-z]?\b\.?",
        re.IGNORECASE,
    ),
    # Bare street names without house number:
    # "NW 2nd Ave", "S Main St", "E 42nd Street", "North Wolfe Road"
    re.compile(
        rf"^\s*(?:{_DIRECTION}\s+)?{_STREET_TOKEN}(?:\s+{_STREET_TOKEN})*\s+(?:{_STREET_SUFFIXES})(?:\s+{_DIRECTION})?\s*$",
        re.IGNORECASE,
    ),
    # "Suite 400", "Ste 400", "Unit 12", "Floor 3", "Bldg 4", "Room 12".
    # The marker needs a trailing word boundary and a space before its
    # value, otherwise "Unit" matches inside "United" and "Ste" inside
    # "Stevens", corrupting ordinary names.
    re.compile(r"\b(?:Suite|Ste|Unit|Floor|Bldg|Building|Room|Rm)\b\.?\s+[\w\-]+\b", re.IGNORECASE),
    # Floor written number-first ("5th Fl", "22nd Floor", "3 Fl") and the
    # abbreviated marker-first form ("Fl 5", "Fl. 3rd"). Both forms were
    # stranded in Name 2 once the street line beside them was extracted:
    # "10920 Wilshire Blvd, 5th Fl" shipped Name 2 = "5th Fl". "Fl" is also
    # Florida, so it only counts next to a 1-3 digit floor number — never
    # "FL Dept" or the state+ZIP "FL 33601".
    re.compile(r"\b\d{1,3}(?:st|nd|rd|th)?\s+(?:Floor|Fl)\b\.?", re.IGNORECASE),
    re.compile(r"\bFl\.?\s+\d{1,3}(?:st|nd|rd|th)?\b", re.IGNORECASE),
    # "PO Box 12345", "P.O. Box 12345", "Post Office Box 12345",
    # bare "Box 100", "Mail Box 5", "Mailbox 42"
    re.compile(
        r"\b(?:P\.?\s*O\.?\s*Box|Post\s+Office\s+Box|Mail\s*Box|Mailbox|Box)\s+\w+\b",
        re.IGNORECASE,
    ),
]


def _extract_addresses(text: str) -> tuple[list[str], str]:
    """Return (list of address fragments found, text with them removed)."""
    if not text:
        return [], text
    found: list[str] = []
    result = text
    for pat in _ADDRESS_PATTERNS:
        while True:
            m = pat.search(result)
            if not m:
                break
            found.append(m.group(0).strip(" ,;.:"))
            result = result[: m.start()] + result[m.end() :]
    result = re.sub(r"\s+", " ", result).strip(" ,;/|-")
    return found, result


#: The c/o | Attn marker itself, bounded on BOTH sides. One definition, used
#: by every matcher that looks for it — the address stage imports it.
#:
#: The boundaries are the whole point. `att?n+` is a substring of ordinary
#: words, and applied unbounded it matched the "ATN" inside "BOATNER": record
#: 13337073's "307 BOATNER RD, STE 1" was cut at the sixth character and
#: shipped `Street 1 = "307 Bo"` with `Care Of = "Er Rd, Ste 1"`, the suite
#: swallowed into a c/o payload that no marker ever introduced. "9 PATTON DR"
#: and "40 CATTNER Blvd" fail the same way.
#:
#: `_ATTN_RE` (UC 7, below) already carried `\b` on both sides and is the model
#: this follows. Both boundaries are needed: a leading one alone still admits
#: "ATTNER Blvd", where the marker opens the word but does not end it.
#:
#: ``att?n+`` also catches the common misspelling "Atnn:" (and "attnn").
_CO_ATTN_MARKER = r"\b(?:c\s*/\s*o|att?n+(?:ention|tion)?|att)\b"


# Anchored to the start so "c/o" inside a phrase doesn't accidentally match.
_CO_ATTN_PREFIX_RE = re.compile(
    r"^\s*" + _CO_ATTN_MARKER + r"\s*[:\-]?\s*",
    re.IGNORECASE,
)


# Department / functional-unit signals. Match anywhere in the payload.
_DEPT_KEYWORDS_RE = re.compile(
    r"\b("
    r"Department\s+of|Dept\.?\s+of|Division\s+of|"
    r"School\s+of|College\s+of|Faculty\s+of|"
    r"Accounts?\s+Payable|Acct?s?\.?\s+Payable|"
    r"Purchasing|Procurement|"
    r"Receiving|Shipping|Billing"
    r")\b",
    re.IGNORECASE,
)


# A named building sitting in a name field — a value that ENDS in
# "Building"/"Bldg" with at least one descriptive word before it
# (e.g. "Neil Armstrong Operations and Checkout Building"). This is a
# physical location, not a department, so it is routed to the Building
# address output. A bare "Building" / "Bldg" (no descriptor) is ignored,
# as is the "Building <id>" identifier form which the address extractor
# already handles on street fields.
_NAMED_BUILDING_RE = re.compile(r"\S.*\s(?:Building|Bldg)\.?\s*$", re.IGNORECASE)


_BUILDING_IDENTIFIER_RE = re.compile(r"^(?:Building|Bldg)\.?\s+\w[\w\-]*\s*$", re.IGNORECASE)


def _named_building(text: str | None) -> str | None:
    """Return the trimmed value when *text* is a named building, else None."""
    if not text or not text.strip():
        return None
    stripped = text.strip()
    # A multi-segment value ("… Laboratory, Lab 576, Chemistry Bldg") is not a
    # single named building — let the comma/pipe splitters route each segment.
    if "," in stripped or "|" in stripped:
        return None
    # A leading house number makes this a street address ("100 Rhines Hall",
    # "20 Smith Building"), not a bare named building — leave it for the
    # address extractor to route into a street slot.
    if re.match(r"^\d+\s", stripped):
        return None
    if _BUILDING_IDENTIFIER_RE.match(stripped):
        return None
    if _DEPT_KEYWORDS_RE.search(stripped):
        return None
    if _NAMED_BUILDING_RE.match(stripped):
        return stripped
    return None


# Legal-entity suffixes that mark a payload as a company.
_LEGAL_SUFFIX_RE = re.compile(
    r"\b("
    r"L\.?L\.?C\.?|"
    r"Inc\.?|Incorporated|"
    r"Corp\.?|Corporation|"
    r"Ltd\.?|Limited|"
    r"Co\.?|Company|"
    r"L\.?L\.?P\.?|L\.?P\.?|"
    r"GmbH|S\.?A\.?(?:S\.?)?|"
    r"AG|N\.?V\.?|B\.?V\.?|"
    r"PLC|Pty|"
    r"P\.?C\.?"
    r")\.?\b",
    re.IGNORECASE,
)


def _street_is_org_name(value: str | None) -> bool:
    """True when a STREET value is actually an organisation/institution name
    ("University of Miami Hospital"), not an address.

    Requires an organisation signal (research-institution wording or a legal
    company suffix) AND that the value is not address-like (no house-number +
    street-type pattern, no leading street number).
    """
    if not value or not value.strip():
        return False
    v = value.strip()
    if re.match(r"^\s*\d", v):  # leading house number → address
        return False
    if _CO_ATTN_PREFIX_RE.match(v):  # c/o line → care-of content, not an org
        return False
    if is_logistics_location(v):  # distribution centre etc. → not an org
        return False
    addrs, _ = _extract_addresses(v)  # matches a street pattern → address
    if addrs:
        return False
    if _UK_POSTCODE_RE.search(v):  # a UK postcode → address, not an org
        return False
    # "University Road" / "College Street" is a street name, not an institution —
    # mask those before testing for research-institution wording.
    masked = _mask_street_institution_words(v)
    return looks_like_research_institution(masked) or bool(_LEGAL_SUFFIX_RE.search(v))


# A German-style street ("Scharnhorststraße 1", "Hauptstr. 5", "Lindenallee 12").
_GERMAN_STREET_RE = re.compile(
    r"\b[\wäöüÄÖÜß\-]+(?:stra(?:ße|sse)|str\.?|weg|platz|allee|gasse|ring|damm)\b\s+\d+",
    re.IGNORECASE,
)


# A US "ST 12345" state+zip tail.
_STATE_ZIP_RE = re.compile(r"\b[A-Z]{2}\s+\d{5}(?:-\d{4})?\b")


# A sub-location segment ("7th Floor", "Room F107", "Suite 400", "Unit 3").
_SUBLOC_SEG_RE = re.compile(
    r"\b(?:Floor|Fl|Room|Rm|Suite|Ste|Unit|Bldg|Building|Mail\s*Stop|MS|"
    r"P\.?\s*O\.?\s*Box|Box)\b",
    re.IGNORECASE,
)


# A UK postcode ("BT7 1NH", "SW1A 1AA", "M1 1AE", "EC1A 1BB") — an address tail.
_UK_POSTCODE_RE = re.compile(r"\b[A-Z]{1,2}\d[A-Z\d]?\s+\d[A-Z]{2}\b", re.IGNORECASE)


# An institution keyword used as a STREET-NAME modifier ("University Road",
# "College Street", "Church Ave") is a STREET, not an institution — so the org
# detectors must not read it as one.
_INSTITUTION_STREET_RE = re.compile(
    r"\b(?:University|College|Institute|Hospital|Church|Academy|School)\s+"
    r"(?:St|Street|Ave|Avenue|Blvd|Boulevard|Rd|Road|Dr|Drive|Ln|Lane|"
    r"Way|Hwy|Highway|Pl|Place|Pkwy|Parkway|Ct|Court|Ter|Terrace|"
    r"Cir|Circle|Sq|Square)\b",
    re.IGNORECASE,
)


def _mask_street_institution_words(value: str) -> str:
    """Blank out institution keywords that are really street-name modifiers
    ("University Road") so the org detectors don't read a street as an org."""
    return _INSTITUTION_STREET_RE.sub(" ", value)


def _segment_is_address(seg: str) -> bool:
    """True when a comma-segment looks like address content (US or German
    street, US state+zip or UK postcode tail, or a numbered sub-location)."""
    if not seg or not seg.strip():
        return False
    addrs, _ = _extract_addresses(seg)
    if addrs:
        return True
    if _GERMAN_STREET_RE.search(seg):
        return True
    if _STATE_ZIP_RE.search(seg):
        return True
    if _UK_POSTCODE_RE.search(seg):
        return True
    if _SUBLOC_SEG_RE.search(seg) and any(c.isdigit() for c in seg):
        return True
    return False


# A sub-unit / department (either led by a unit word + of/for, or trailing one).
_DEPT_LEAD_RE = re.compile(
    r"^(?:the\s+)?(?:Division|Office|Department|Dept|Center|Centre|Faculty|Branch|"
    r"School|Section|Unit|Group|Laborator(?:y|ies)|Lab|Program|Programme|Bureau|"
    r"Directorate)\b",
    re.IGNORECASE,
)


_DEPT_TRAILING_RE = re.compile(
    r"\b(?:Branch|Division|Office|Section|Unit|Group|Laborator(?:y|ies)|Lab)\s*$",
    re.IGNORECASE,
)


# "Lab 576" / "Lab A12" — a room identifier (Lab + a numeric id), NOT a
# department. Distinguished from "Smith Lab" (a named lab) by the trailing id.
_LAB_ROOM_RE = re.compile(r"^Lab\.?\s+\w*\d[\w\-]*$", re.IGNORECASE)


# Top-level institution keywords (an institution, not a sub-unit of one).
_INSTITUTION_RE = re.compile(
    r"\b(?:University|Universit[äa]t|College|Administration|Agency|Ministry|"
    r"Corporation|Company|Hospital|Clinic|Institute|Institut|Foundation|Society)\b",
    re.IGNORECASE,
)


def _looks_like_institution(seg: str) -> bool:
    """True when a segment names a top-level institution (→ Name 1), not a
    department/sub-unit. "U.S. Food and Drug Administration" and "Institute of
    X" are institutions; "Division of X", "Center for Y", "... Branch" are not.
    """
    if not seg or not seg.strip():
        return False
    if _DEPT_LEAD_RE.match(seg) or _DEPT_TRAILING_RE.search(seg):
        return False
    masked = _mask_street_institution_words(seg)
    return bool(_INSTITUTION_RE.search(masked) or looks_like_research_institution(masked))


def _looks_like_name_content(seg: str) -> bool:
    """True when a segment is org/department/institution content that belongs in
    a Name slot (as opposed to an address or a bare location fragment)."""
    if not seg or not seg.strip():
        return False
    # A c/o line, a named building, or a "Lab 576" room code is address-stage
    # content, never a Name.
    if _CO_ATTN_PREFIX_RE.match(seg) or _named_building(seg) or _LAB_ROOM_RE.match(seg.strip()):
        return False
    return (
        _segment_is_org(seg)
        or _looks_like_institution(seg)
        or bool(_DEPT_LEAD_RE.match(seg))
        or bool(_DEPT_TRAILING_RE.search(seg))
    )


def _segment_is_org(seg: str) -> bool:
    """True when a comma-segment is a recognised organisation / department /
    accounting desk — the trigger signal for splitting a mixed street value."""
    if not seg or not seg.strip():
        return False
    # A c/o line ("C/O RCUK SSC Ltd") carries a legal suffix but is a care-of
    # address, not an organisation — leave it for the address stage.
    if _CO_ATTN_PREFIX_RE.match(seg):
        return False
    masked = _mask_street_institution_words(seg)
    return (
        looks_like_research_institution(masked)
        or is_unit_construction(seg)
        or is_granular_unit(seg)
        or bool(_LEGAL_SUFFIX_RE.search(seg))
        or _is_ap_reference(seg)
        or _is_recg_reference(seg)
    )
