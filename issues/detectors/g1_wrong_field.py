"""G1: data in the wrong field."""

from __future__ import annotations

import re

from api.models.enrichment import EnrichmentRecord
from enrichment.address.cross_field import (
    _UNIVERSITY_CENTRE_RE,
    _looks_like_street,
    _named_building_value,
)
from enrichment.address.extractors import (
    _PO_BOX_RE,
    _SUITE_PATTERNS,
    _extract_mail_code,
    _looks_like_department,
)
from enrichment.address.street_patterns import _STREET_TYPE_WORD_RE
from enrichment.names.name_slots import RECORD_NAME_FIELDS
from enrichment.names.rules.opaque_codes import (
    _is_opaque_code,
    _street_person_name,
    _strip_leading_opaque_code,
)
from enrichment.names.text_utils import country_to_iso_code, is_blank
from enrichment.names.units import looks_like_university_or_research_institute
from issues.checks import (
    _BUILDING_WORD_RE,
    _DIVISION_STREET_RE,
    _ORG_IN_STREET_RE,
    _ORG_IN_STREET_WEAK_RE,
    _STREET_TYPE_EXTRA_RE,
    _after_marker,
    _building_word_names_a_street,
    _has_detection_only_sublocation,
    _has_mail_code,
    _has_site_qualifier,
    _is_contact_content,
    _is_titled_person,
    _name_holds_address,
    _names,
    _streets,
    _sublocation_values,
)


def _detect_wrong_field(
    record: EnrichmentRecord,
    found: set[str],
    continuations: frozenset[str] = frozenset(),
) -> None:
    names = _names(record)
    # A slot holding a later piece of a value the SAP column cut is not a
    # value this record states, so no rule below that judges what a slot
    # CONTAINS may read it. Rules that read the block's SHAPE still count it
    # as populated — the slot is occupied, whatever put the text there — so
    # `populated` below is built from `names` and not from this.
    judged = [
        None if field in continuations else value for field, value in zip(RECORD_NAME_FIELDS, names)
    ]
    streets = _streets(record)

    # G1-CROSS-001 — address content in a Name: a street / sub-location / PO
    # box, or a trailing site qualifier.
    #
    # ``_extract_addresses`` has no pattern for a site qualifier, because it
    # looks for a street and "- La Jolla, CA" is not one. The pipeline removes
    # that shape by a different route — ``split_site_suffix`` at
    # preprocess.py:2405, which also raises ``_ev_name_site_conflict`` — so the
    # detector was silent on a class of misplaced content the pipeline both
    # recognises and acts on.
    for slot_index, nm in enumerate(judged):
        if not nm:
            continue
        if _name_holds_address(nm, slot_index) or _has_site_qualifier(nm):
            found.add("G1-CROSS-001")
            break
        # A whole line below Name 1 that is a country ("United States").
        if slot_index > 0 and len(nm.strip()) >= 4 and country_to_iso_code(nm.strip()) is not None:
            found.add("G1-CROSS-001")
            break

    # G1-CROSS-002 — org / company name sitting in a Street field with no
    # street-type word to anchor it as a real address. "University Centre" (and
    # acronyms of centre) is a building name, not an org — strip it first.
    for st in streets:
        if not st:
            continue
        without_centre = _UNIVERSITY_CENTRE_RE.sub(" ", st)
        if (
            not _ORG_IN_STREET_RE.search(without_centre)
            or _STREET_TYPE_WORD_RE.search(st)
            or _STREET_TYPE_EXTRA_RE.search(st)
            or _BUILDING_WORD_RE.search(st)
        ):
            continue
        strong = _ORG_IN_STREET_RE.search(_ORG_IN_STREET_WEAK_RE.sub(" ", without_centre))
        if not strong and (
            re.search(r"\d", st) or looks_like_university_or_research_institute(record.name_1)
        ):
            continue
        found.add("G1-CROSS-002")
        break

    # G1-CROSS-003 — contact info (email / phone / URL / c-o-ATTN / person) in a
    # Name or Street field.
    for field in judged + streets:
        if _is_contact_content(field):
            found.add("G1-CROSS-003")
            break
    else:
        # A titled person filling a line below Name 1, or a street line.
        if any(_is_titled_person(v) for v in judged[1:] + streets):
            found.add("G1-CROSS-003")
        for st in streets:
            if st and _street_person_name(st):
                found.add("G1-CROSS-003")
                break

    # G1-ADDR-001 — house number embedded in Street while the dedicated House
    # Number field is empty.
    if is_blank(record.house_number):
        for st in streets:
            if _looks_like_street(st):
                found.add("G1-ADDR-001")
                break

    # G1-ADDR-003 — sub-location (Suite / Floor / Bldg / Room …) inside Street.
    for st in streets:
        if st and (
            any(pat.search(st) for pat, _ in _SUITE_PATTERNS) or _has_detection_only_sublocation(st)
        ):
            found.add("G1-ADDR-003")
            break

    # G1-ADDR-003 — a named building whose marker doubles as an ordinary word
    # ("Moore Hall"). Detected through the SAME matcher the address stage
    # extracts with, so a value the guard refuses ("Hall St", "Main Hall",
    # "Dept of Chemistry Building") never reports a sub-location that nothing
    # will ever extract. Street 1 is included: the extractor leaves it in place
    # there, but the steward should still see it.
    #
    # Every building word counts, not only the ambiguous ones (2026-12-02):
    # "FONDREN SCIENCE BUILDING" and "Heroy Bldg" are as much a building in a
    # street line as "Moore Hall" is. Two shapes are held back because they are
    # streets, not buildings: a building word followed by a street type
    # ("WATER TOWER DR", "TWO TOWER PLACE", "VALLEY HOUSE DRIVE"), and a match
    # with no building word at all ("N I35E").
    if "G1-ADDR-003" not in found:
        name_1 = names[0] if names else None
        for st in streets:
            if not st:
                continue
            nb = _named_building_value(st, name_1, allow_rest=True)
            if (
                nb
                and nb.marker
                and not _building_word_names_a_street(
                    _after_marker(nb.building, nb.marker) or nb.rest
                )
            ):
                found.add("G1-ADDR-003")
                break

    # G1-ADDR-004 — PO Box pattern inside a Street field.
    for st in streets:
        if st and _PO_BOX_RE.search(st):
            found.add("G1-ADDR-004")
            break

    # G1-ADDR-006 — mail/drop code inside a Street field.
    #
    # Two conditions on the BARE form ([A-Z]{2,4}\d{1,4}), neither of which
    # applies to a value carrying its own marker:
    #
    #   * ``allow_bare`` follows the pipeline. ``address_processing`` permits
    #     the bare form only in street_2..5 (:1183), because in Street 1 an
    #     all-caps letters-then-digits token is far more likely to be part of
    #     the street line than a mail code. A raw-side count that fired on
    #     Street 1 was reporting a value the pipeline would never extract.
    #   * A token already claimed by a sub-location marker is that marker's
    #     value, not a mail code. "Rm. EC2614" is a room; the bare pattern sees
    #     "EC2614" and never looks left at the "Rm." that names it.
    #
    # Explicit forms ("MAIL CODE: X", the [A-Z]\d-\d{4} complex form) and any
    # value behind a mail-stop marker are unaffected — they say what they are.
    for idx, st in enumerate(streets):
        if not st:
            continue
        if _extract_mail_code(st, allow_bare=False)[1] or _has_mail_code(st):
            found.add("G1-ADDR-006")
            break
        if idx == 0:  # Street 1: bare form not extracted
            continue
        bare = _extract_mail_code(st, allow_bare=True)[1]
        if bare and bare.strip().upper() not in _sublocation_values(st):
            found.add("G1-ADDR-006")
            break

    # G1-ADDR-011 — department label inside a Street field.
    for st in streets:
        if st and _looks_like_department(_DIVISION_STREET_RE.sub(" ", st)):
            found.add("G1-ADDR-011")
            break

    # G1-NAME-004 — "Empty field in between populated name fields". A blank
    # slot is only a *gap* when something populated sits both above and below
    # it: Name 1 blank with Name 2 populated is a missing organisation name
    # (G2-VAL-001), not a gap in the block, and reporting it here double-counts
    # it. Scanned across the whole block, so Name 3 blank under a populated
    # Name 2 with Name 4 populated fires exactly as the Name 2 / Name 3 pair
    # does — the v2 rename widened the scope from one specific pair to any gap.
    populated = [not is_blank(nm) for nm in names]
    for idx in range(1, len(names) - 1):
        if not populated[idx] and any(populated[:idx]) and any(populated[idx + 1 :]):
            found.add("G1-NAME-004")
            break

    # G1-NAME-013 — a Name field whose entire value is an internal/opaque code.
    for slot_index, nm in enumerate(judged):
        if not nm:
            continue
        if _is_opaque_code(nm):
            found.add("G1-NAME-013")
            break
        # A code in front of other content below Name 1 ("Lb169 - Manesh
        # Gopinadhan", "B800000123 c/o Dr. Mark Adams"): the same token
        # preprocessing strips.
        # Not when the token is the organisation's own name ("A123 Us
        # Operations" under "A123 Systems Inc").
        lead = nm.split(None, 1)[0].strip(",;:|/-").lower()
        if (
            slot_index > 0
            and (_strip_leading_opaque_code(nm) or "") != nm.strip()
            and lead not in (judged[0] or "").lower().split()
        ):
            found.add("G1-NAME-013")
            break
