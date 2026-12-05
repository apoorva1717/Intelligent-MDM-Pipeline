"""G5: non-standard naming."""

from __future__ import annotations

import re

from api.models.enrichment import EnrichmentRecord
from enrichment.names.name_slots import RECORD_NAME_FIELDS
from enrichment.names.rules.opaque_codes import _is_opaque_code, _strip_leading_opaque_code
from enrichment.names.text_utils import country_to_iso_code
from enrichment.names.title_case import smart_title_case
from enrichment.names.units import is_granular_unit
from issues.checks import (
    _LAB_OR_GROUP_RE,
    _NONCANON_TOKENS_ORG,
    _NONCANON_TOKENS_UNIT,
    _is_contact_content,
    _is_non_canonical_name,
    _is_titled_person,
    _name_holds_address,
    _names,
    _overflow_slots,
)

# "W A FOOTE MEM HOSPITAL": the enrichment expands "Mem" only between two other
# words, where "Memorial" is the only reading; the detector reads it the same.
_MID_MEM_RE = re.compile(r"(?<=\s)Mem\.?(?=\s)", re.IGNORECASE)


# Any punctuation or symbol except the ampersand and the apostrophe ("Aura's
# Company", "Turtle & Hughes") \u2014 the two marks the standardisation keeps. A
# mangled apostrophe (U+FFFD) is not an apostrophe and reports.
_NAME_PUNCTUATION_RE = re.compile(r"[^\w\s&'\u2019]|_")


def _is_all_caps_name(value: str) -> bool:
    """True when *value* is written entirely in capitals AND the pipeline's
    own casing rule would rewrite it — "LARGO MEDICAL CENTER" reports, while
    "IBM", "3M" and "NASA" are already in the form the pipeline writes."""
    letters = [c for c in value if c.isalpha()]
    if not letters or not all(c.isupper() for c in letters):
        return False
    return smart_title_case(value) != value


def _is_unstandardised_form(value: str | None) -> bool:
    """The marks of a non-standard name that are not abbreviation tokens:
    ALL-CAPS casing, punctuation other than an apostrophe, mid-name "Mem"."""
    if not value or not value.strip():
        return False
    return bool(
        _is_all_caps_name(value) or _NAME_PUNCTUATION_RE.search(value) or _MID_MEM_RE.search(value)
    )


def _is_misplaced_line(value: str | None, slot_index: int) -> bool:
    """True when a name line is not a name at all but address or contact
    content ("PO BOX 4755", "Dr. Emily Carter", "United States"). G1-CROSS-001
    / -003 report it; G5 asks whether a NAME is in official form, a question
    that has no answer for an address, so G5 does not judge the line."""
    if not value or not value.strip():
        return False
    if _name_holds_address(value, slot_index) or _is_contact_content(value):
        return True
    # A line that is only an internal code ("Ref# E004120188") is G1-NAME-013.
    if _is_opaque_code(value):
        return True
    if slot_index > 0 and _is_titled_person(value):
        return True
    return bool(slot_index > 0 and len(value.strip()) >= 4 and country_to_iso_code(value.strip()))


def _without_leading_code(value: str | None, name_1: str | None) -> str | None:
    """*value* without a leading internal code, under the same condition the
    G1-NAME-013 leading-code arm uses: the lead token is not a word of Name 1
    ("A123 Us Operations" under "A123 Systems Inc" keeps its first word)."""
    if not value:
        return value
    stripped = (_strip_leading_opaque_code(value) or "").lstrip(" -–—:,;").strip()
    if not stripped or stripped == value.strip():
        return value
    lead = value.split()[0].lower()
    if lead in (name_1 or "").lower().split():
        return value
    return stripped


def _detect_naming(
    record: EnrichmentRecord,
    found: set[str],
    continuations: frozenset[str] = frozenset(),
) -> None:
    # G5-NAME-001 — organisation name (Name 1) abbreviated / non-canonical.
    # Field attribution is by slot and nothing else: an abbreviation in Name 1
    # is -001, one in Name 2..N is -002, and a record carrying one only below
    # Name 1 ("ADAMS AIR" / "HYDRAULICS INC") raises -002 alone.
    # "Inst" is exempt here too — it heads an organisation in its own right
    # ("Inst of Technology") — but "Dept" and "Div" are not: in Name 1 they are
    # still abbreviations of a word the official form spells out.
    #
    # A slot that ``_overflow_slots`` has identified as one half of a split
    # value is not judged at all. "Sch of Chemical Engineering &" is not a
    # name in a non-official form; it is half of a name, and the question
    # G5 asks — is this the official spelling of the thing? — has no answer
    # for a fragment.
    #
    # The detector does NOT join the halves and judge the result: reassembly is
    # the pipeline's job (UC 0), and a raw-side detector that simulated the fix
    # would stop measuring the raw file. Once the pipeline has rejoined them,
    # the enriched-side run sees one populated slot with no overflow pair and
    # judges its form normally — which is where an abbreviation in the joined
    # text is meant to surface.
    # A continuation slot joins the set for exactly the reason the docstring
    # above gives for a split half: "Sch of Chemical Engineering &" is not a
    # name in a non-official form, it is half of a name, and G5's question —
    # is this the official spelling of the thing? — has no answer for a
    # fragment. `_overflow_slots` finds the fragments a RAW file arrived with;
    # `continuations` names the ones this pipeline's own field-width rewrite
    # produced. Same shape, same silence.
    overflow = _overflow_slots(record) | continuations

    if (
        "name_1" not in overflow
        and not _is_misplaced_line(record.name_1, 0)
        and (
            _is_non_canonical_name(record.name_1, _NONCANON_TOKENS_ORG)
            or _is_unstandardised_form(record.name_1)
        )
    ):
        found.add("G5-NAME-001")

    # G5-NAME-002 — a unit-level name (Name 2..N) abbreviated / non-canonical.
    # Dept / Div / Inst are accepted unit forms and are exempt here — see
    # ``_UNIT_EXEMPT_TOKENS``. Dept and Div still raise -001 in Name 1.
    for index, (field, nm) in enumerate(
        zip(RECORD_NAME_FIELDS[1:], _names(record)[1:]),
        start=1,
    ):
        if field in overflow or _is_misplaced_line(nm, index):
            continue
        # A code in front of the line ("P0557 EMPSC TECH BAYTOWN") is
        # G1-NAME-013's; G5 judges only the name behind it.
        nm = _without_leading_code(nm, record.name_1)
        if not nm or _is_misplaced_line(nm, index):
            continue
        # A lab or group line is excluded from G5 by the catalogue, under a
        # university and under a company alike ("Park St. Lab" under
        # ExxonMobil): "Lab" in a lab's own name is not a naming defect.
        if is_granular_unit(nm) and _LAB_OR_GROUP_RE.search(nm or ""):
            continue
        if _is_non_canonical_name(nm, _NONCANON_TOKENS_UNIT) or (_is_unstandardised_form(nm)):
            found.add("G5-NAME-002")
            break
