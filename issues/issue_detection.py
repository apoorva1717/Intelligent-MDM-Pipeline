"""Deterministic data-quality issue detection (Issue Catalogue v2).

This module audits a single :class:`~api.models.enrichment.EnrichmentRecord` against the
Issue Catalogue and returns the codes that fire. It is the engine behind the
``POST /issues`` and ``POST /issues/compare`` endpoints.

Design constraints (per product owner):

* **Pure and deterministic** — regex / string checks only. No enrichment, no LLM
  call, no network/external I/O. The same rule set can therefore be run on a raw
  input file *and* on a post-pipeline output file, and the count delta is the
  story the catalogue is built around.
* **Reuse, don't reinvent** — wherever the enrichment pipeline already ships a
  deterministic detector (PO-box / sub-location / opaque-code / DBA / ISO-country
  …) we import and reuse its compiled patterns so detection stays consistent with
  what the pipeline actually does.

Catalogue shape
---------------
``ISSUE_CATALOGUE`` maps each declared code to an :class:`IssueDefinition`
carrying ``group``, ``name``, ``field``, ``mandatory``, ``origin``, ``status``
and ``reason``. Two consequences worth stating outright:

* **The group is an attribute, not a prefix.** Catalogue v2's G6 ("Not
  Resolvable by Enrichment") was a *regrouping* of codes that kept their
  original ``G2-`` identifiers, so ``code.split("-")[0]`` is not a group. That
  group was dissolved by the 2026-09-06 renumber and only its withdrawn
  members still carry the mismatch, but the attribute stays the thing to read:
  ``ISSUE_CATALOGUE[code].group`` (or ``issue_group(code)``).

Groups
------
G1 Data in Wrong Field · G2 Missing Required Data · G3 Duplicate or
Conflicting Data · G4 Invalid Format or Length · G5 Non-Standard Naming ·
G6 Enriched — Confirm · G7 Left Unchanged — Verify.

G1-G5 are the quality groups. G6 and G7 are raised BY enrichment and are
reported separately (see ``VERIFICATION_GROUPS``). They were G7 and G8 before
2026-09-06, when the old G6 was dissolved and the two shifted down; the
withdrawn ``G7-VERIFY-001`` keeps its old identifier and is not the same code
as today's G7.
* **``mandatory`` is the DATAshaper severity.** ``True`` blocks the SAP load
  (*Error*); ``False`` is a *Warning*. See ``IssueDefinition.severity`` and
  README's integration table.

Counts — all derived from the source below, never asserted
----------------------------------------------------------
* **43 declared** catalogue entries.
* **33 live** — 31 of them are quality issues (G1-G5) and two are verification
  codes (G6, G7).
* **0 unlisted** — ``G3-ADDR-012`` held this status while its absence from the
  Catalogue v2 G3 table was open; it was resolved live on 2026-09-06.
* **33 deterministically emitted** — every code with a real emission site.
  Identical to ``EMITTED_CODES`` (live + unlisted): nothing withdrawn is
  reachable and nothing live is unreachable.
* **10 withdrawn** — ``G2-CONTACT-008`` and ``G2-CONTACT-009``, struck through
  in Catalogue v2, the seven withdrawn on 2026-09-06: ``G1-ADDR-009``,
  ``G4-ADDR-008``, ``G4-ADDR-025``, ``G2-VAL-003``, ``G2-VAL-006``,
  ``G7-VERIFY-001`` and ``G6-RESOLVE-001``, and ``G1-NAME-001`` withdrawn on
  2026-09-07. All are declared here for the audit trail; each carries its
  ``reason``.
* **0 not deterministically detectable** — ``G1-ADDR-009`` held this status
  until it was withdrawn, and no entry carries it now.

Origin breakdown of the 30 live quality codes derived from record CONTENT:
8 DS-only, 15 API-only, 7 BOTH. The BOTH count grew across the 2026-09-06/07
rework: four codes that had only a content detector gained a ``Flag Codes``
path as well.

Three live codes are derived from enrichment OUTPUT and can never fire on a raw
input file (``raised="enriched"``) — ``G3-NAME-006``, ``G6-CONFIRM-001`` and
``G7-UNCHANGED-001``, all through ``Flag Codes`` and ``FLAG_CODE_ISSUES``.
Everything else is computed from the
record, which is what lets the same rule set run over a raw file and an
enriched one and makes the count delta meaningful.

Four codes are ``raised="both"``: ``G1-NAME-013``, ``G3-CONTACT-007``,
``G3-CONTACT-010`` and ``G4-NAME-015``. Each has a content detector *and* a
flag in ``FLAG_CODE_ISSUES`` that maps onto it. ``detect_issues`` accumulates
into a set, so a record that trips both paths reports the code once.
``detect_issues`` emits every origin by default — including DS-only codes — for
the reason documented on that function; pass ``origins=("API", "BOTH")`` for a
DATAshaper-facing feed that must not duplicate a native DS rule.

These figures are asserted against the source by
``tests/issues/test_issue_detection.py::test_docstring_counts_match_the_catalogue``, so
adding or retiring a code fails the suite until this docstring is updated. How
many of the 33 actually fire on any given batch is a property of that data, not
of the rule set.

Several G1-NAME / G2-NAME / G5 rules are inherently semantic; here they are
detected with conservative deterministic heuristics (documented inline). They err
toward precision (few false positives) over recall.

Declared limits — G5 misspellings
---------------------------------
**A misspelled name is out of scope for this module and always will be.**
"Universiteat Stuttgart" (a transliterated "Universität") is not in official
form, so G5-NAME-001 is the right code for it, and no regex here will raise it.
Detecting it means knowing that the string is a corruption of a real name, which
is recognition against a body of world knowledge, not pattern matching — the
same reason ``G1-ADDR-009`` was marked ``ndd`` before it was withdrawn. Any
deterministic proxy
(edit-distance to a dictionary, vowel-cluster heuristics, "looks foreign") fires
on correctly-spelled names and is a false-positive generator. The LLM layer owns
this class: the enrichment pipeline resolves such a name through ROR/GLEIF and
rewrites it, and the before/after comparison is where the correction shows up.
The same applies to a name that is *complete and correctly spelled but not the
legal one* ("Lockheed Martin" for "Lockheed Martin Corporation") — no mark in
the string distinguishes it from a name that is already official.
"""

from __future__ import annotations

from collections.abc import Iterable

from api.models.enrichment import EnrichmentRecord
from issues.catalogue import ISSUE_CATALOGUE
from issues.checks import _continuation_slots
from issues.detectors.g1_wrong_field import _detect_wrong_field
from issues.detectors.g2_missing import _detect_missing
from issues.detectors.g3_duplicate import _detect_duplicate
from issues.detectors.g4_format import _detect_format
from issues.detectors.g5_naming import _detect_naming
from issues.flag_codes import _detect_enrichment_flags


def detect_issues(
    record: EnrichmentRecord,
    present_fields: set[str] | None = None,
    *,
    flag_for_review: bool | None = None,
    flag_codes: Iterable[str] | None = None,
    origins: Iterable[str] | None = None,
    continuation_slots: Iterable[str] | None = None,
) -> list[str]:
    """Return every Issue-Catalogue code that fires for *record*.

    Pure and deterministic — no enrichment, LLM, or network access. Codes are
    returned in catalogue order (``ISSUE_CATALOGUE`` key order).

    *present_fields* is the set of ``EnrichmentRecord`` field names whose
    columns actually exist in the source file. When given, the required-field
    rules (``G2-VAL-*``) only fire for columns that are present-but-blank;
    columns absent from the file are skipped rather than reported as missing.
    When ``None`` (the default) every field is assumed present — i.e. the
    record is audited in isolation.

    *flag_for_review* carries the enriched record's ``Flag for Review`` value.
    No detector reads it: ``G7-VERIFY-001``, the one code it drove, is
    withdrawn — routing a record to a steward is carried by group membership
    now. The parameter stays because the API still passes it and because the
    column remains the natural place for a future rule to read that state.

    *flag_codes* carries the enriched record's ``Flag Codes`` and drives six
    codes through :data:`FLAG_CODE_ISSUES` (see
    :func:`_detect_enrichment_flags`). Leave it ``None`` (the default) when
    auditing raw input: a raw file carries no such column, and the three that
    have no content detector cannot be raised any other way. The caller supplies
    ``low-confidence-unchanged`` itself, from the provenance columns — the
    token was retired and the state it named now lives there (see
    :func:`provenance_is_low`).

    *continuation_slots* names the Name slots holding a later piece of a value
    UC 0's rewrite cut at the column edge — ``EnrichmentResult``'s
    ``uc0_continuation_slots``, in either the ``name2`` or the ``name_2``
    spelling. Those slots are skipped by every rule that judges what a slot
    CONTAINS, and by none that reads the block's SHAPE: the slot is occupied,
    so it is not a gap (``G1-NAME-004``), its characters are in the block, so
    they count towards the length limit (``G4-NAME-015``), and Name 2 holding
    a continuation is still Name 2 not stating a department (``G2-NAME-012``).
    What goes is only the judgement of the piece as if it were a value.

    Leave it ``None`` (the default) for a raw workbook and for an enriched one
    read back from disk. This is deliberately a parameter and not something
    the detector works out for itself: from the record alone a continuation is
    an ordinary populated Name column, and the only thing that could tell it
    apart is a field-width heuristic — which is what ``G1-NAME-001`` was
    withdrawn for being. The caller either knows because it ran the pipeline,
    or it does not know and must not guess.

    *origins* optionally restricts the result to codes with those Catalogue v2
    origins (``"DS"``, ``"API"``, ``"BOTH"``). The default emits every origin,
    including the 11 DS-only codes. That is deliberate and is the documented
    reason required by the catalogue's origin rule: ``/issues`` is also run
    standalone over a raw workbook with DATAshaper nowhere in the loop, and the
    before/after reduction narrative is defined over the whole G1-G6 set — of
    which G6 is entirely DS-origin. Passing ``origins=("API", "BOTH")`` yields
    exactly the set a DATAshaper-facing feed should carry, so a DS-origin rule
    is not reported twice once that decision is taken.
    """
    found: set[str] = set()
    continuations = _continuation_slots(continuation_slots)
    _detect_wrong_field(record, found, continuations)
    _detect_missing(record, found, present_fields, continuations)
    _detect_duplicate(record, found, continuations)
    _detect_format(record, found)
    _detect_naming(record, found, continuations)
    _detect_enrichment_flags(found, flag_codes)

    if origins is not None:
        allowed = set(origins)
        found = {c for c in found if ISSUE_CATALOGUE[c].origin in allowed}
    return [code for code in ISSUE_CATALOGUE if code in found]
