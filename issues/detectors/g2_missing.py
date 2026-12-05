"""G2: missing required data."""

from __future__ import annotations

import logging

from api.models.enrichment import EnrichmentRecord
from enrichment.names.dept_block import classify
from enrichment.names.name_slots import RECORD_NAME_FIELDS
from enrichment.names.text_utils import is_blank
from enrichment.names.units import (
    is_granular_unit,
    is_specific_unit_construction,
    is_unit_construction,
    looks_like_university_or_research_institute,
)
from issues.checks import (
    _CENTRE_RE,
    _INSTITUTION_LEVEL_RE,
    _LAB_OR_GROUP_RE,
    _REQUIRED_FIELD_CODES,
    _names,
)

logger = logging.getLogger(__name__)


def _detect_missing(
    record: EnrichmentRecord,
    found: set[str],
    present_fields: set[str] | None,
    continuations: frozenset[str] = frozenset(),
) -> None:
    # Required-field checks — gated on the column being present in the file.
    #
    # Every outcome is traced at DEBUG, because a required-field rule has three
    # separate ways to stay silent and they are indistinguishable in the result:
    # the column is absent from the file, the code's condition said the field is
    # not required for this record, or the field is populated and there is
    # simply no defect. A rule that never fires is only a defect in the first
    # case; the log is what tells the three apart without a bisect. Enable with
    # ``logging.getLogger("issues.issue_detection").setLevel(logging.DEBUG)``.
    for field_name, code, condition in _REQUIRED_FIELD_CODES:
        column_present = present_fields is None or field_name in present_fields
        # A rule keyed on a field that is in neither the file nor the model can
        # never fire on any record, and a silent skip makes that look identical
        # to a clean result. Warn, naming both the code and the field: this is
        # the failure mode that let G2-VAL-004 sit dark, and it may hide others.
        if not column_present and field_name not in EnrichmentRecord.model_fields:
            logger.warning(
                "Required-field rule %s can never fire: field %r is absent from "
                "present_fields AND is not a field on EnrichmentRecord",
                code,
                field_name,
            )
        if not column_present:
            verdict = "skipped — column absent from file"
        elif condition is not None and not condition(record):
            verdict = "skipped — code condition not met for this record"
        elif is_blank(getattr(record, field_name)):
            found.add(code)
            verdict = "FIRED — column present and blank"
        else:
            verdict = "no issue — column populated"
        logger.debug(
            "[%s] %s (%s): in_present_fields=%s value=%r -> %s",
            getattr(record, "record_id", "?"),
            code,
            field_name,
            "assumed" if present_fields is None else column_present,
            getattr(record, field_name, None),
            verdict,
        )

    dept_values = _names(record)[1:]

    # G2-NAME-012 — university / research institute (Name 1) with **Name 2**
    # carrying no department: blank, or holding only an administrative desk.
    # Gated on the narrower university-or-research signal so clinical orgs
    # (hospitals, clinics, medical centres) — which routinely have no
    # department — are not flagged.
    #
    # Name 2 alone, per the catalogue definition, and not "no department
    # anywhere in the block": scanning the whole block suppressed the code
    # whenever a department sat in the wrong slot (Yale University with Name 2
    # blank and Name 3 "Department of Chemistry"), which is precisely the
    # record a steward most needs to see. The misplacement is a separate fact
    # reported by its own code (G1-NAME-004, "Empty field in between populated
    # name fields"); letting it mask this one loses the report that Name 2 —
    # the slot SAP and every downstream consumer reads a department from — has
    # no department in it. The two codes fire together on such a record, which
    # is correct: they state two different things about it.
    #
    # Blank is not the only way to have no department. "Central Receiving" in
    # Name 2 of "University of Texas Medical Branch" is a loading dock, not a
    # unit: the slot is occupied, so a blank test reports nothing, while the
    # record is exactly as short of a department as one with Name 2 empty.
    # ``classify`` is the pipeline's own answer to what a department-block
    # value names, so the rule asks it rather than restating an admin lexicon
    # that would drift from ``dept_block``'s.
    #
    # Only ``empty`` and ``admin`` fire. ``granular`` ("Smith Lab") is a real
    # named unit sitting below department level and is G2-NAME-009's business,
    # not this code's; ``identifies_nothing`` ("Central Warehouse") names no
    # unit but is not a desk either, and is left out deliberately rather than
    # by oversight — widening to it is a separate decision with its own
    # false-positive profile.
    academic = looks_like_university_or_research_institute(record.name_1)
    if academic and classify(record.name_2 or "") in ("empty", "admin"):
        found.add("G2-NAME-012")

    # G2-NAME-009 — a granular research group in any department slot with no
    # parent department anywhere else in the name block.
    #
    # Same Name 1 gate as G2-NAME-012. The rule encodes an academic hierarchy
    # (lab ⊂ department ⊂ institution); in a company a laboratory reporting to
    # a site or a division IS the structure. "Merck Research Laboratories"
    # under Merck & Co. and "Baytown Refinery Laboratory" under ExxonMobil are
    # complete names with nothing missing above them, and ungated the rule
    # reported both. An agency's field centre ("Ames Research Center" under
    # NASA) is out for the same reason: it is a unit in its own right.
    #
    # A continuation slot cannot be the granular unit. "The University of
    # Texas at San Antonio Health Science Center" is 58 characters and the
    # column holds 40, so "Health Science Center" ships in Name 2 — where
    # `is_granular_unit` reads it as a named research unit and the rule
    # reports a lab with no department over the tail of the organisation's
    # own name. There is no lab and no missing department; there is a column
    # that ran out. It stays in `others`, because the question asked of the
    # OTHER slots is whether a parent is stated anywhere, and the piece is
    # still text in the block.
    for i, value in enumerate(dept_values if academic else ()):
        if RECORD_NAME_FIELDS[i + 1] in continuations:
            continue
        if not is_granular_unit(value):
            continue
        # "MD Anderson Cancer Center" under "University of Texas" is an
        # institution, not a research group short of a department.
        if _INSTITUTION_LEVEL_RE.search(value or ""):
            continue
        # A centre ("Engineering Center", "Albert Sherman Center") is as often
        # a building as a research unit, and is not reported as a lab short
        # of a department unless the line also names a lab or group.
        if _CENTRE_RE.search(value or "") and not _LAB_OR_GROUP_RE.search(value or ""):
            continue
        others = [v for j, v in enumerate(dept_values) if j != i]
        if not any(is_specific_unit_construction(x) or is_unit_construction(x) for x in others):
            found.add("G2-NAME-009")
            break
