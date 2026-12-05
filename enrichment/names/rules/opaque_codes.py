"""UC 10: opaque codes, redundant acronyms, URLs, phone numbers and other junk in name and street lines."""

from __future__ import annotations

import re

from enrichment.names.name_slots import DEPT_SLOTS
from enrichment.names.preprocess_result import PreprocessResult
from enrichment.names.rules.common import _STREET_SUFFIXES
from enrichment.names.title_case import PARENT_ORG_ACRONYMS

# Matches values that are clearly internal codes, not names:
# - Pure digits (5+): "800000070"
# - Letter prefix + digits (5+): "B800000070", "X12345"
# - Letter(s) + digits with optional dashes: "SAP-123456", "BP-00042"
_OPAQUE_CODE_RE = re.compile(
    r"^\s*[A-Za-z]{0,4}[-]?\d{5,}\s*$",
)


#: A label a source system writes in front of a reference number — "Ref#
#: E004120188", "No. 4471120". The label is not part of a name and does not
#: turn the code into one, so it is removed before the code test.
_CODE_LABEL_RE = re.compile(
    r"^\s*(?:ref(?:erence)?|no|nbr|num(?:ber)?|acct|account|id|code|po)\s*"
    r"[#:.\-]*\s*",
    re.IGNORECASE,
)


def _is_opaque_code(text: str) -> bool:
    if not text:
        return False
    stripped = text.strip()
    if _OPAQUE_CODE_RE.match(stripped):
        return True
    # "Ref# E004120188" is the same value as "E004120188" with a label on the
    # front. Without this the label alone was enough to make the code read as
    # a name, and the record shipped asking a steward to establish the
    # canonical form of a reference number.
    labelled = _CODE_LABEL_RE.sub("", stripped)
    return bool(labelled != stripped and _OPAQUE_CODE_RE.match(labelled))


# A leading account/customer code: 1-4 letters then ≥2 digits ("B800000123",
# "NT30", "SAP-42"). A LETTER PREFIX is required so a leading HOUSE NUMBER
# (pure digits, e.g. "10901 Roosevelt Blvd N") is never mistaken for a code.
_LEADING_ACCOUNT_CODE_RE = re.compile(r"^[A-Za-z]{1,4}-?\d{2,}$")


def _collapse_repeated_phrase(value: str | None) -> str | None:
    """Collapse a value that is the same phrase repeated back-to-back.

    "Department of Central Receiving Department of Central Receiving"
        → "Department of Central Receiving"
    "Receiving Receiving" → "Receiving"

    Returns the value unchanged when it is not a whole-number repetition of a
    shorter token sequence (case-insensitive comparison, original casing of
    the first occurrence is kept).
    """
    if not value or not value.strip():
        return value
    tokens = value.split()
    n = len(tokens)
    if n < 2:
        return value
    low = [t.lower() for t in tokens]
    for p in range(1, n // 2 + 1):
        if n % p != 0:
            continue
        unit = low[:p]
        if all(low[i * p : (i + 1) * p] == unit for i in range(n // p)):
            return " ".join(tokens[:p])
    return value


# Words skipped when computing an initialism, so "University of California, Los
# Angeles" → UCLA (not UOCLA).
_ACRONYM_STOPWORDS = {
    "of",
    "and",
    "the",
    "for",
    "at",
    "in",
    "on",
    "de",
    "la",
    "le",
    "du",
    "des",
    "von",
    "van",
    "der",
    "el",
    "&",
    "a",
}


def _is_acronym_token(token: str) -> bool:
    """True when *token* looks like an all-caps acronym (2-8 letters, allowing
    interior dots / ampersands): "MIT", "U.C.L.A.", "AT&T"."""
    letters = re.sub(r"[^A-Za-z]", "", token)
    if not (2 <= len(letters) <= 8):
        return False
    # Every letter present must be upper-case (so "MIT" qualifies, "Mit" does not).
    return letters.isupper()


def _acronym_matches_phrase(acronym: str, phrase: str) -> bool:
    """True when *acronym* is the initialism of *phrase* (a multi-word full
    form). Tries initials of the significant words (skipping stopwords) and of
    all words, so both "UCLA" (University California Los Angeles) and "IBM"
    (International Business Machines) match.
    """
    acro = re.sub(r"[^A-Za-z]", "", acronym).upper()
    if len(acro) < 2:
        return False
    words = re.findall(r"[A-Za-z]+", phrase)
    if len(words) < 2:
        return False
    initials_all = "".join(w[0] for w in words).upper()
    sig = [w for w in words if w.lower() not in _ACRONYM_STOPWORDS]
    initials_sig = "".join(w[0] for w in sig).upper()
    return acro in (initials_all, initials_sig)


# Dash-delimited acronym+full form: "ACRO - Full" or "Full - ACRO". The full
# side must have >=3 words so proper-noun hyphenations ("Heriot-Watt University",
# "Bio-Rad", "Dana-Farber", "Hahn-Schickard-Gesellschaft") are never split.
_DASH_ACRONYM_RE = re.compile(r"^\s*(.+?)\s*[-‐-―]\s*(.+?)\s*$")


# A dash with whitespace on at least one side (" - ", "- ", " -"). This marks an
# abbreviation-expansion pair ("Tuhh - Hamburg University of Technology"); an
# UNSPACED hyphen ("Dana-Farber") is a compound proper noun and never split
# unless the acronym is a verified initialism ("…TECHNOLOGY-NIST").
_SPACED_DASH_RE = re.compile(r"\s[-‐-―]|[-‐-―]\s")


def _dash_acronym_full(value: str) -> tuple[str, str, bool] | None:
    """For a dash-delimited value where one side is a single short token and the
    other is a >=3-word phrase, return (acronym, full, is_verified_initialism)
    or None."""
    m = _DASH_ACRONYM_RE.match(value)
    if not m:
        return None
    a, b = m.group(1).strip(), m.group(2).strip()

    def _short_tok(t: str) -> bool:
        letters = re.sub(r"[^A-Za-z]", "", t)
        return " " not in t and 2 <= len(letters) <= 8

    def _nwords(t: str) -> int:
        return len(re.findall(r"[A-Za-z]+", t))

    if _short_tok(a) and _nwords(b) >= 3:
        acro, full = a, b
    elif _short_tok(b) and _nwords(a) >= 3:
        acro, full = b, a
    else:
        return None
    return acro, full, _acronym_matches_phrase(acro, full)


def _syllabic_dash_abbrev(value: str | None) -> str | None:
    """Flag reason when a dash-delimited value pairs a full org name with a
    SYLLABIC abbreviation that is not a verified initialism ("CALIBR -
    California Institute for Biomedical Research", "Tuhh - Hamburg University of
    Technology") — so it is not silently kept as-is. Else None."""
    if not value or not value.strip():
        return None
    if _parent_org_split(value):
        return None  # a parent + unit, not an abbreviation of anything
    dash = _dash_acronym_full(re.sub(r"\s+", " ", value.strip()))
    if dash and not dash[2]:
        return f"dash abbreviation {dash[0]!r} is not a verified initialism of {dash[1]!r} — review"
    return None


# A leading single token followed by a dash: "USDA - Kerrville MLRA Office".
# Deliberately narrower than `_DASH_ACRONYM_RE` — the parent must be the FIRST
# side. "Kerrville MLRA Office - USDA" is not how master data writes ownership,
# and accepting it would let a trailing acronym pull an unrelated unit into the
# organisation slot.
_PARENT_DASH_RE = re.compile(r"^\s*([A-Za-z][A-Za-z.&]*)\s*[-‐-―]\s*(.+?)\s*$")


def _parent_org_acronym(token: str) -> str | None:
    """The official full name for *token* when it is a known parent-org
    acronym, else None. Case- and punctuation-insensitive ("U.S.D.A.")."""
    letters = re.sub(r"[^A-Za-z]", "", token).upper()
    return PARENT_ORG_ACRONYMS.get(letters) if letters else None


def _parent_org_split(value: str | None) -> tuple[str, str] | None:
    """Split "<parent acronym> <unit>" into (expanded parent, unit), else None.

    "USDA - Kerrville MLRA Office"   → ("United States Department of Agriculture",
                                        "Kerrville MLRA Office")
    "NASA Ames Research Center"      → ("National Aeronautics and Space
                                        Administration", "Ames Research Center")

    Name 1 in these values holds two different things: the organisation that
    owns the record and the unit inside it. `enrichment.names.name_slots` gives each its
    own slot — Name 1 the organisation, Names 2..N the units — so the split is
    what the block was already shaped for.

    Returns None when the two sides are the SAME entity written twice ("FDA -
    Food and Drug Administration"). That is a redundant restatement, not
    ownership, and :func:`_strip_redundant_acronym` resolves it to the full
    form. The check is deliberately both ways round — against the acronym's
    own expansion and against the initials of the tail — so neither "USDA -
    United States Department of Agriculture" nor "FDA - Food & Drug
    Administration" is mistaken for a parent and its child.
    """
    if not value or not value.strip():
        return None
    v = re.sub(r"\s+", " ", value.strip())

    m = _PARENT_DASH_RE.match(v)
    if m:
        head, tail = m.group(1), m.group(2)
    else:
        parts = v.split()
        if len(parts) < 2:
            return None  # a bare acronym is the organisation, with no unit
        head, tail = parts[0], " ".join(parts[1:])

    full = _parent_org_acronym(head)
    if not full:
        return None
    tail = tail.strip(" ,;-")
    if not tail:
        return None
    if tail.lower() == full.lower() or _acronym_matches_phrase(head, tail):
        return None
    return full, tail


def _insert_dept_value(res: PreprocessResult, value: str) -> list[str]:
    """Insert *value* at the head of the department block, shifting the values
    already there down one slot. Returns whatever was pushed off the end.

    Existing values are re-laid-out packed, so a block with a gap in it closes
    the gap on the way through rather than spending a slot on it. UC 14 packs
    the block again later; doing it here too is what keeps a gap from being
    the reason a real value overflows.
    """
    current = [v.strip() for slot in DEPT_SLOTS if (v := getattr(res, slot)) and v.strip()]
    packed = [value, *current]
    for slot, val in zip(DEPT_SLOTS, [*packed, *([None] * len(DEPT_SLOTS))]):
        setattr(res, slot, val)
    return packed[len(DEPT_SLOTS) :]


def _strip_redundant_acronym(value: str | None) -> str | None:
    """When a name carries BOTH an acronym and its full form for the same
    entity, keep only the full form.

    "MIT Massachusetts Institute of Technology" → "Massachusetts Institute of Technology"
    "Massachusetts Institute of Technology (MIT)" → "Massachusetts Institute of Technology"
    "MIT (Massachusetts Institute of Technology)" → "Massachusetts Institute of Technology"
    "FDA - Food & Drug Administration" → "Food and Drug Administration"

    Only fires when the acronym is the verified initialism of the full form, so
    unrelated leading/trailing tokens ("UC Berkeley", "3M Company") and
    hyphenated proper nouns ("Heriot-Watt University", "Bio-Rad") are untouched.
    """
    if not value or not value.strip():
        return value
    v = re.sub(r"\s+", " ", value.strip())

    # A known parent organisation and one of its units is not a name written
    # twice — nothing here is redundant, and the acronym must survive. Handled
    # by the parent split in `preprocess_record`; this guard also covers the
    # second caller (the pipe splitter), which has no such step.
    if _parent_org_split(v):
        return value

    # Dash form: "ACRO - Full" / "Full - ACRO". Always resolve to the full form
    # (an abbreviation and its full form must never coexist in Name 1). The
    # caller flags the value when the abbreviation was syllabic, not a verified
    # initialism. "&" → "and", case-matched so an ALL-CAPS full form is still
    # title-cased downstream.
    dash = _dash_acronym_full(v)
    if dash and (dash[2] or _SPACED_DASH_RE.search(v)):
        # Strip when the acronym is a verified initialism (spaced or not), OR
        # when it is a spaced abbreviation-expansion pair ("Tuhh - Hamburg …").
        # An unspaced, unverified hyphen ("Dana-Farber Cancer Institute") is a
        # proper noun and left intact.
        full = dash[1]
        repl = " AND " if full.isupper() else " and "
        full = re.sub(r"\s*&\s*", repl, full).strip(" ,;-")
        return full or value

    # Parenthetical form: "Full (ACRO)" or "ACRO (Full)".
    m = re.search(r"^(.*?)\s*\(([^)]+)\)\s*(.*)$", v)
    if m:
        outer = (m.group(1) + " " + m.group(3)).strip(" ,;-")
        inner = m.group(2).strip(" ,;-")
        if _is_acronym_token(inner) and _acronym_matches_phrase(inner, outer):
            return outer or v
        if outer and _is_acronym_token(outer) and _acronym_matches_phrase(outer, inner):
            return inner or v

    # Adjacent form: leading or trailing acronym next to the full phrase.
    tokens = v.split()
    if len(tokens) >= 3:
        if _is_acronym_token(tokens[0]) and _acronym_matches_phrase(
            tokens[0], " ".join(tokens[1:])
        ):
            return " ".join(tokens[1:]).strip(" ,;-")
        if _is_acronym_token(tokens[-1]) and _acronym_matches_phrase(
            tokens[-1], " ".join(tokens[:-1])
        ):
            return " ".join(tokens[:-1]).strip(" ,;-")

    return value


def _strip_leading_opaque_code(value: str | None) -> str | None:
    """Strip a leading account/opaque-code token from a name value when
    real content follows it.

    "B800000123 c/o Dr. Mark Adams" → "c/o Dr. Mark Adams"
    "NT30 Division of Cardiology"   → "Division of Cardiology"

    Leaves a value that is ONLY a code untouched (handled by UC 10), never
    strips a leading house number ("10901 Roosevelt Blvd N"), and never
    touches a leading number that is part of a name ("3M", "21st Century
    Fox", "100 Black Men of America") — only a letter-prefixed code matches.
    """
    if not value or not value.strip():
        return value
    out = value.strip()
    while True:
        parts = out.split(None, 1)
        if len(parts) == 2 and _LEADING_ACCOUNT_CODE_RE.match(parts[0].strip(",;:|/")):
            out = parts[1].strip()
        else:
            break
    return out


# Residual junk that lingers in the Name 3 overflow slot after the
# structured extractors (email / address / contact) have run: web URLs,
# phone / fax numbers, and standalone opaque codes. Stripped so the
# tertiary name value is not polluted.
_URL_RE = re.compile(
    r"\b(?:https?://|www\.)\S+"
    # Bare domain ("acme.com"); the (?<!@) guard avoids matching the
    # domain part of an email address (e.g. the "x.com" in "foo@x.com").
    r"|(?<!@)\b[A-Za-z0-9][A-Za-z0-9\-]*\."
    r"(?:com|org|net|edu|gov|io|co|us|biz|info|gmbh|de|uk|ca)\b(?:/\S*)?",
    re.IGNORECASE,
)


# Phone / fax: optional label, then 3+ digit groups separated by space,
# dot or dash (so a lone number or short code is not mistaken for one).
_PHONE_RE = re.compile(
    r"(?:\b(?:tel|telephone|phone|fax|ph|cell|mobile|mob)\b\.?[:\s#]*)?"
    r"\+?\(?\d{2,4}\)?(?:[\s.\-]\d{2,4}){2,4}"
    r"(?:\s*(?:ext|x|extension)\.?\s*\d+)?",
    re.IGNORECASE,
)


# A standalone token that is purely a code: 4+ bare digits, or a short
# letter prefix followed by 2+ digits ("NT30", "X12345", "SAP-42").
_OPAQUE_CODE_TOKEN_RE = re.compile(r"^(?:\d{4,}|[A-Za-z]{1,4}-?\d{2,})$")


def _strip_dept_slot_junk(value: str) -> str | None:
    """Strip URLs, phone/fax numbers and standalone opaque codes from a
    department-slot value, returning the tidied remainder (or None).

    Applies to every slot below Name 1. Name 3 was the original overflow
    slot this cleaned, but the same stray URL / phone / code residue lands
    in Name 2 and the slots below Name 3 just as readily. Name 1 is
    excluded: an opaque code there is the organisation name the record
    supplied, and UC 10 flags it for a reviewer rather than deleting it.
    """
    out = _URL_RE.sub(" ", value)
    out = _PHONE_RE.sub(" ", out)
    kept = [tok for tok in out.split() if not _OPAQUE_CODE_TOKEN_RE.match(tok.strip(",;:|/"))]
    out = re.sub(r"\s+", " ", " ".join(kept)).strip(" ,;/|-")
    return out or None


def _strip_street_junk(value: str) -> str | None:
    """Strip URLs and phone/fax numbers from a street value.

    Unlike the name slots, opaque numeric codes are NOT stripped — a street number
    is itself numeric, so removing bare-digit tokens would destroy the
    address.
    """
    out = _URL_RE.sub(" ", value)
    out = _PHONE_RE.sub(" ", out)
    out = re.sub(r"\s+", " ", out).strip(" ,;/|-")
    return out or None


# A person sitting in a street slot: a title prefix, 1-4 capitalised name
# words, optionally followed by a "- role" / ", role" suffix. Group 1 is
# the clean person name. The pattern's tight name shape plus the street-
# suffix guard below avoid matching person-named streets ("Dr Martin
# Luther King Jr Blvd", "Dr Sarah Johnson Ave").
_STREET_PERSON_RE = re.compile(
    r"^\s*("
    r"(?:Dr|Prof|Professor|Mr|Mrs|Ms|Mx|Sir|Rev|Hon)\.?\s+"
    r"[A-Z][A-Za-z\-']+(?:\s+[A-Z][A-Za-z\-']+){0,3}"
    r")(?:\s*[-,]\s*.+)?$",
    re.IGNORECASE,
)


# A street suffix that marks the value as an actual road appears at the
# END of the line (optionally with a trailing direction), e.g.
# "...King Jr Blvd", "...Johnson Ave". Anchoring to the end avoids
# matching the leading title "Dr" (which doubles as the "Drive" suffix).
_STREET_SUFFIX_GUARD_RE = re.compile(
    rf"\b(?:{_STREET_SUFFIXES})\b\.?"
    r"(?:\s+(?:N|S|E|W|NE|NW|SE|SW|North|South|East|West))?\s*$",
    re.IGNORECASE,
)


def _street_person_name(value: str) -> str | None:
    """Return the person name if *value* is entirely a title-prefixed
    person reference and is NOT street-like, else None."""
    if _STREET_SUFFIX_GUARD_RE.search(value):
        return None
    m = _STREET_PERSON_RE.match(value.strip())
    return m.group(1).strip() if m else None


# UC 16 — institution + embedded department split.
# A trailing "Department of X" / "Division of X" phrase in Name 1.
_DEPT_PHRASE_RE = re.compile(
    r"\s+((?:Department|Dept\.?|Division|Div\.?)\s+(?:of|for)\s+.+)$",
    re.IGNORECASE,
)


# The Name 1 prefix qualifies as an institution (so the trailing department
# is a sub-unit to move out) only if it carries an institution keyword.
# Jurisdictions like "United States" / "Florida" / "Wisconsin" do NOT, so
# government agencies such as "United States Department of Agriculture" or
# "Florida Department of Health" are left intact in Name 1.
_INSTITUTION_PREFIX_RE = re.compile(
    r"\b(?:University|College|Institute|Polytechnic|Hospital|Clinic|"
    r"School|Center|Centre|Foundation|"
    r"Laborator(?:y|ies)|Labs?|"
    r"Inc|Incorporated|Corp|Corporation|Company|LLC|Ltd)\b",
    re.IGNORECASE,
)
