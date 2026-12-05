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

import difflib
import logging
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from functools import lru_cache
from typing import Literal

from pydantic import AliasChoices

from api.models.enrichment import EnrichmentRecord

logger = logging.getLogger(__name__)

# Reused deterministic detectors from the enrichment pipeline.
from enrichment.names.rules.common import _CO_ATTN_MARKER, _STATE_ZIP_RE, _extract_addresses
from enrichment.names.rules.emails import _EMAIL_RE
from enrichment.names.rules.address_in_name import _norm_street_key
from enrichment.names.rules.opaque_codes import (
    _PHONE_RE,
    _URL_RE,
    _is_opaque_code,
    _strip_leading_opaque_code,
    _street_person_name,
)
from enrichment.names.rules.care_of import _has_legal_suffix
from enrichment.names.rules.dba import _normalise_dba
from enrichment.names.rules.contacts import has_multiple_contacts
from enrichment.address.extractors import (
    _PO_BOX_RE,
    _SUITE_PATTERNS,
    _extract_mail_code,
    _is_identifier_like,
    _looks_like_department,
)
from enrichment.address.street_patterns import _STREET_TYPE_WORD_RE, _has_street_type
from enrichment.address.cross_field import (
    _UNIVERSITY_CENTRE_RE,
    _looks_like_street,
    _named_building_value,
)
from enrichment.output.confidence import (
    LOW as _CONFIDENCE_LOW,
    ProvenanceGrammarError,
    parse as _parse_provenance,
)

# Pure string classifier — no I/O, no LLM — so the module's determinism
# constraint holds. dept_block does not import this module, so the edge is
# one-way and adds no cycle.
from enrichment.names.dept_block import classify

# The site-qualifier splitter preprocessing uses to take "- La Jolla, CA" off a
# name field (preprocess.py:2405), and the region vocabulary it validates
# against. Both pure; locality imports nothing from here.
from enrichment.address.locality import _REGION_SPELLINGS, split_site_suffix
from enrichment.names.name_slots import ADJACENT_RECORD_NAME_PAIRS, RECORD_NAME_FIELDS
from enrichment.names.text_utils import country_to_iso_code, is_blank
from enrichment.names.title_case import smart_title_case
from enrichment.names.units import (
    is_granular_unit,
    is_specific_unit_construction,
    is_unit_construction,
    looks_like_university_or_research_institute,
)


# ---------------------------------------------------------------------------
# Catalogue — one explicit entry per declared code, in catalogue order.
#
# Every attribute Catalogue v2 carries is modelled here rather than inferred:
#
# ``group``      G1..G7. **Independent of the code prefix.** v2's G6 ("Not
#                Resolvable by Enrichment") is a regrouping of four codes that
#                keep their original ``G2-`` identifiers, so parsing the prefix
#                to get the group is a bug — read ``.group``.
# ``mandatory``  True  = blocks the SAP load (DATAshaper severity *Error*)
#                False = warning. Mirrors README's integration table.
# ``origin``     "DS"   native DATAshaper rule
#                "API"  raised by this Enrichment API
#                "BOTH" either path can raise it
#                A DS-origin rule raised here produces a *duplicate* issue in
#                DATAshaper, which sees it from both paths — see ``detect_issues``
#                and its ``origins`` filter.
# ``raised``     "raw"       can fire on a raw input file
#                "enriched"  only after the pipeline has run — absent before
#                            and present after is normal, not a regression
#                "both"      either file can raise it
# ``remedy``     "rule"        a deterministic rule can fix it
#                "enrichment"  the enrichment pipeline can fix it
#                "steward"     no automated path; a human decides
#                ``raised`` and ``remedy`` together replace the group-membership
#                rules the comparison report used to key off: the reduction
#                metric is "rule" + "enrichment", "expected to persist" is
#                "steward". A code's group says what KIND of defect it is; these
#                two say what the before/after comparison should do with it, and
#                those were never the same question.
# ``status``     "live"       emitted by this detector
#                "withdrawn"  struck through in Catalogue v2; declaration kept
#                             for the audit trail, never emitted
#                "ndd"        live in the catalogue but *not deterministically
#                             detectable*; see ``reason``
#                "unlisted"   emitted here but absent from Catalogue v2, pending
#                             a human decision; see ``reason``
# ``reason``     Why a non-"live" code is in that state. Required for every
#                status except "live" (asserted by the test suite).
# ---------------------------------------------------------------------------

Origin = Literal["DS", "API", "BOTH"]
Status = Literal["live", "withdrawn", "ndd", "unlisted"]
Raised = Literal["raw", "enriched", "both"]
Remedy = Literal["rule", "enrichment", "steward"]


@dataclass(frozen=True)
class IssueDefinition:
    """One declared Issue-Catalogue entry."""

    code: str
    group: str
    name: str
    field: str
    mandatory: bool
    origin: Origin
    # Both are ``None`` only on a withdrawn entry: a code that never fires has
    # no file it can be raised on and nobody to fix it, and giving it a value
    # would enrol it in a metric set it can never contribute to. Every code
    # with an emission site carries both — asserted by the test suite.
    raised: Raised | None = None
    remedy: Remedy | None = None
    status: Status = "live"
    reason: str = ""

    @property
    def severity(self) -> str:
        """DATAshaper issue severity, derived from ``mandatory``."""
        return "Error" if self.mandatory else "Warning"


def _d(
    code,
    group,
    name,
    field,
    mandatory,
    origin,
    raised=None,
    remedy=None,
    status="live",
    reason="",
) -> tuple[str, IssueDefinition]:
    return code, IssueDefinition(
        code,
        group,
        name,
        field,
        mandatory,
        origin,
        raised,
        remedy,
        status,
        reason,
    )


# Renumbered 2026-09-06: old G6 withdrawn, old G7->G6, old G8->G7.
ISSUE_CATALOGUE: dict[str, IssueDefinition] = dict(
    [
        # -- G1 — Data in Wrong Field ------------------------------------------
        _d(
            "G1-CROSS-001",
            "G1",
            "Address Content in Name Field",
            "Name 1",
            False,
            "API",
            "raw",
            "rule",
        ),
        _d(
            "G1-CROSS-002",
            "G1",
            "Org Name in Address Field",
            "Street",
            False,
            "API",
            "raw",
            "enrichment",
        ),
        _d(
            "G1-CROSS-003",
            "G1",
            "Contact Information in Wrong Field",
            "varies",
            False,
            "API",
            "raw",
            "rule",
        ),
        _d(
            "G1-ADDR-001",
            "G1",
            "House Number Embedded in Street",
            "Street",
            False,
            "DS",
            "raw",
            "rule",
        ),
        _d(
            "G1-ADDR-003",
            "G1",
            "Sub-location Embedded in Street",
            "Street 2",
            False,
            "API",
            "raw",
            "rule",
        ),
        _d("G1-ADDR-004", "G1", "PO Box Embedded in Street", "Street", False, "API", "raw", "rule"),
        _d(
            "G1-ADDR-006",
            "G1",
            "Mail Code in Street Field",
            "Street 2",
            False,
            "API",
            "raw",
            "rule",
        ),
        _d(
            "G1-ADDR-011",
            "G1",
            "Department Label in Street Field",
            "Street 2",
            False,
            "API",
            "raw",
            "rule",
        ),
        _d(
            "G1-NAME-001",
            "G1",
            "Name Overflow Across Fields",
            "Name 1",
            False,
            "API",
            status="withdrawn",
            reason="withdrawn 2026-09-07; the deterministic heuristic was a proxy for a rule that is LLM-only",
        ),
        # v2 renamed this from "Name 2 Empty With Name 3 Populated"; the rename is
        # a scope change — any blank slot *between* two populated ones fires it,
        # not just the Name 2 / Name 3 pair.
        _d(
            "G1-NAME-004",
            "G1",
            "Empty field in between populated name fields",
            "Name 2",
            False,
            "API",
            "raw",
            "rule",
        ),
        _d(
            "G1-NAME-013",
            "G1",
            "SAP Internal Code in Name Field",
            "Name 2",
            False,
            "BOTH",
            "both",
            "steward",
        ),
        _d(
            "G1-ADDR-009",
            "G1",
            "Unclassified Residual in Address",
            "Street 2",
            False,
            "API",
            status="withdrawn",
            reason="ndd, never emitted; residual classifier not called by /issues",
        ),
        # -- G2 — Missing Required Data ----------------------------------------
        # G2-VAL-001 and G2-NAME-012 came back here on 2026-09-06 when old G6
        # ("Not Resolvable by Enrichment") was dissolved. They are still expected
        # to persist from raw to enriched; what carries that now is `remedy`, not
        # the group.
        _d("G2-VAL-001", "G2", "Name 1 Missing", "Name 1", True, "DS", "raw", "steward"),
        _d("G2-VAL-002", "G2", "Postal Code Missing", "Postal Code", True, "DS", "raw", "steward"),
        _d("G2-VAL-004", "G2", "Region Missing", "Region", True, "DS", "raw", "steward"),
        _d("G2-VAL-007", "G2", "Search Term 1 Missing", "Search Term 1", True, "DS", "raw", "rule"),
        _d("G2-VAL-008", "G2", "Country Missing", "Country", True, "DS", "raw", "rule"),
        _d(
            "G2-NAME-009",
            "G2",
            "Lab Without Department (university / research institute)",
            "Name 2",
            False,
            "API",
            "raw",
            "enrichment",
        ),
        _d(
            "G2-NAME-012",
            "G2",
            "Research Institution Missing Department "
            "(Name 2 blank or holds only an administrative desk)",
            "Name 2",
            False,
            "BOTH",
            "raw",
            "steward",
        ),
        _d(
            "G2-CONTACT-008",
            "G2",
            "No Contact and No Department",
            "Name 2",
            False,
            "API",
            status="withdrawn",
            reason=(
                "Struck through in Catalogue v2. Its gate was identical to G2-NAME-012's, "
                "so it could never carry information the latter had not already reported."
            ),
        ),
        _d(
            "G2-CONTACT-009",
            "G2",
            "Department Missing And Enrichable from Contact",
            "Name 2",
            False,
            "API",
            status="withdrawn",
            reason=(
                "Struck through in Catalogue v2. Withdrawing it removed the contact-based "
                "(Tier 2A) department recovery path, which is why G2-NAME-012 now sits in "
                "G6 — no automated route to a department remains."
            ),
        ),
        # -- G3 — Duplicate or Conflicting Data --------------------------------
        _d(
            "G3-NAME-003", "G3", "DBA Pattern in Name Field", "Name 1", False, "BOTH", "raw", "rule"
        ),
        _d(
            "G3-NAME-005",
            "G3",
            "Duplicate Name Across Fields",
            "Name 2",
            False,
            "API",
            "raw",
            "rule",
        ),
        # No detector in this module: the conflict is between the name and an
        # address the pipeline resolved, which is not visible in the raw record.
        # It arrives through `FLAG_CODE_ISSUES` from `name-states-another-site`.
        _d(
            "G3-NAME-006",
            "G3",
            "Site Qualifier in Name Conflicts With Address",
            "Name 1",
            False,
            "API",
            "enriched",
            "steward",
        ),
        _d(
            "G3-ADDR-005",
            "G3",
            "Multiple PO Boxes on Record",
            "PO Box",
            False,
            "API",
            "raw",
            "steward",
        ),
        _d(
            "G3-ADDR-012",
            "G3",
            "Duplicate Street Across Fields",
            "Street",
            False,
            "API",
            "raw",
            "rule",
        ),
        _d(
            "G3-ADDR-013",
            "G3",
            "Two Distinct Street Addresses on Record",
            "Street",
            False,
            "API",
            "raw",
            "steward",
        ),
        _d(
            "G3-ADDR-014",
            "G3",
            "PO Box and Street Both Present",
            "PO Box",
            False,
            "BOTH",
            "raw",
            "steward",
        ),
        _d(
            "G3-CONTACT-007",
            "G3",
            "Multiple Contacts on Record",
            "Name 2",
            False,
            "BOTH",
            "both",
            "steward",
        ),
        _d(
            "G3-CONTACT-010",
            "G3",
            "Multiple Email Addresses on Record",
            "Email",
            False,
            "BOTH",
            "both",
            "steward",
        ),
        # -- G4 — Invalid Format or Length -------------------------------------
        # v2 names this "Name Overflow Beyond Name 4". The name block is five slots
        # wide as of the five-name-slot change, so the slot-agnostic wording is kept
        # here and the divergence is reported for a Notion correction.
        _d(
            "G4-NAME-015",
            "G4",
            "Name Overflow Beyond the Name Block",
            "Name 4",
            True,
            "BOTH",
            "both",
            "steward",
        ),
        _d(
            "G4-ADDR-008",
            "G4",
            "Bare Sub-location Marker Without Value",
            "Street 2",
            False,
            "API",
            status="withdrawn",
            reason=(
                "a bare marker cannot be separated from a named building "
                "('810 R L Smith Bldg') without a building-name source; false "
                "positives on campus addresses outweigh the true hits"
            ),
        ),
        _d(
            "G4-ADDR-025",
            "G4",
            "Sub-location Overflow Beyond Street 5",
            "Street 5",
            False,
            "API",
            status="withdrawn",
            reason=">4 sub-locations, 0/500 observed; `overflow` covers spill",
        ),
        _d(
            "G4-ADDR-026",
            "G4",
            "Postal Code Format Invalid",
            "Postal Code",
            False,
            "DS",
            "raw",
            "steward",
        ),
        _d(
            "G4-ADDR-027",
            "G4",
            "Country Code Not ISO 2-letter",
            "Country",
            True,
            "DS",
            "raw",
            "rule",
        ),
        # -- G5 — Non-Standard Naming ------------------------------------------
        _d(
            "G5-NAME-001",
            "G5",
            "Organisation Name Not in Official Form",
            "Name 1",
            False,
            "API",
            "raw",
            "enrichment",
        ),
        _d(
            "G5-NAME-002",
            "G5",
            "Unit Name Not in Official Form",
            "Name 2-4",
            False,
            "API",
            "raw",
            "enrichment",
        ),
        # -- Dissolved: the old G6, "Not Resolvable by Enrichment" -------------
        # Its two live members are back in G2 above and G6-RESOLVE-001 is
        # withdrawn. The three below are all withdrawn and keep the `group="G6"`
        # they were declared with, which now names a different group; nothing
        # reads a withdrawn entry's group.
        _d(
            "G2-VAL-003",
            "G6",
            "Tax Jurisdiction Missing",
            "Tax Jurisdiction",
            True,
            "DS",
            status="withdrawn",
            reason="SAP-derived field, 65% blank, not master-data scope",
        ),
        _d(
            "G2-VAL-006",
            "G6",
            "Language Missing",
            "Language",
            True,
            "DS",
            status="withdrawn",
            reason="99% populated, no defect class",
        ),
        _d(
            "G6-RESOLVE-001",
            "G6",
            "Enrichment Could Not Resolve the Record",
            "Flag Codes",
            False,
            "API",
            status="withdrawn",
            reason="group G6 (not resolvable) dissolved; members re-homed in Step D",
        ),
        # -- G6 — Enriched Value Requires Confirmation -------------------------
        # The value the pipeline WROTE, and what backs it. These flags all mark a
        # value that is present and plausible and that no independent source
        # confirmed — a website nothing tied to the organisation, a name resting
        # on model training data, a department read off a lab's page or a
        # contact's affiliation. The reviewer's job is to confirm what is there.
        _d(
            "G6-CONFIRM-001",
            "G6",
            "Enriched Value Requires Confirmation",
            "Flag Codes",
            False,
            "API",
            "enriched",
            "steward",
        ),
        # -- G7 — Enrichment Left the Value Unestablished ----------------------
        # Not a quality issue: raised *by* enrichment so DATAshaper can route the
        # record to a steward through the Category dropdown. Reported separately
        # and never counted in the before/after reduction metric.
        _d(
            "G7-VERIFY-001",
            "G7",
            "Enriched Record Requires Verification",
            "Flag for Review",
            False,
            "API",
            status="withdrawn",
            reason="routing now carried by group membership (already decided 2026-09-02)",
        ),
        # The mirror of G6-CONFIRM-001: not "confirm what we wrote" but "we could
        # not establish it". The record ships its own value (or none at all) and a
        # human has to supply the answer the pipeline could not find.
        _d(
            "G7-UNCHANGED-001",
            "G7",
            "Enrichment Left the Value Unestablished",
            "Flag Codes",
            False,
            "API",
            "enriched",
            "steward",
        ),
    ]
)

# Codes this detector can actually raise.
EMITTED_CODES: tuple[str, ...] = tuple(
    code for code, d in ISSUE_CATALOGUE.items() if d.status in ("live", "unlisted")
)

# Quality-issue groups. G6 and G7 are deliberately absent: neither is a quality
# issue — both are raised BY enrichment to route a record to a steward.
QUALITY_GROUPS: tuple[str, ...] = ("G1", "G2", "G3", "G4", "G5")

# `REDUCIBLE_GROUPS` and `PERSISTENT_GROUP` were deleted on 2026-09-06. Both
# tried to answer "what should the before/after comparison do with this code?"
# by reading its group, and the two questions had come apart: G2 holds codes a
# rule fixes (G2-VAL-007) beside codes only a steward can (G2-VAL-001), and a
# single group could no longer name the persistent set. `remedy` and `raised`
# answer it per code — see `IssueDefinition` and `services.issues_service`.

# The groups reported separately and never counted in any reduction figure.
# G6 asks a steward to CONFIRM a value enrichment wrote; G7 says enrichment
# could not establish one. Both are raised by the pipeline's own output and
# neither can fire on a raw input file, so counting them would make the
# post-pipeline total grow with how much the pipeline attempted.
VERIFICATION_GROUPS: tuple[str, ...] = ("G6", "G7")


def issue_name(code: str) -> str:
    """Human name for *code* (empty string for an unknown code)."""
    entry = ISSUE_CATALOGUE.get(code)
    return entry.name if entry else ""


def issue_group(code: str) -> str:
    """Catalogue v2 group for *code*.

    Read this rather than slicing the prefix: G6 holds four ``G2-`` codes.
    """
    entry = ISSUE_CATALOGUE.get(code)
    return entry.group if entry else code.split("-", 1)[0]


# SAP name-field length limit (the whole name block combined).
_SAP_NAME_LIMIT = 140

# Required-field rules (G2-VAL family): EnrichmentRecord field -> issue code.
# These are gated on column presence (see ``detect_issues``): a "missing"
# rule fires only when the column exists in the file but is blank. When the
# column is absent from the file entirely, the rule is skipped — otherwise an
# enriched export that simply doesn't carry a column (e.g. Postal Code) would
# be reported as "missing" it.
#
# The third element is an optional *predicate* on the record: the rule fires
# only when it returns True. **No entry currently carries one**, and the
# mechanism is kept only as the place to put a genuine per-code condition if
# the catalogue ever states one.
#
# G2-VAL-004 used to carry ``lambda r: _is_us(r)``, on the stated grounds that
# "Catalogue v2 gates Region Missing on US records only". That sentence appears
# nowhere except the comment that asserted it and the measurement script that
# copied it — no catalogue extract, no Notion row, no README table states it.
# What the traceability record does state is the opposite: 03_ALGORITHMS.md
# §"G2-VAL-004 | G2 | ``region`` blank (column-gated)" documents this table as
# plain ``(field, code)`` pairs and the loop as unconditional. The predicate and
# the three tests pinning it landed in a single commit (8d5f5f9), so the tests
# were a restatement of the change rather than independent evidence for it.
#
# Its effect was total: every record with a blank Region in the demo corpus is
# German, so the code could not fire on any file anybody actually ran, and a
# mandatory DS-origin rule sat permanently dark while reading as clean. That is
# the defect — a rule silently conditioned out of existence is indistinguishable
# from a rule with nothing to report. If Region really is optional outside the
# US, that belongs in the catalogue first and comes back here as a documented
# condition with a source.
_REQUIRED_FIELD_CODES: list[tuple[str, str, Callable[[EnrichmentRecord], bool] | None]] = [
    ("name_1", "G2-VAL-001", None),
    ("postal_code", "G2-VAL-002", None),
    ("region", "G2-VAL-004", None),
    ("search_term_1", "G2-VAL-007", None),
    ("country_region_key", "G2-VAL-008", None),
]


def _input_aliases(field_name: str) -> list[str]:
    """Every header spelling that routes onto *field_name* on EnrichmentRecord.

    Mirrors ``services.enrichment_service.input_alias_to_field`` without importing it — that
    module imports this one, so the dependency only runs one way.
    """
    field = EnrichmentRecord.model_fields.get(field_name)
    if field is None:
        return []
    alias = field.validation_alias
    if isinstance(alias, AliasChoices):
        names = [str(c) for c in alias.choices]
    elif isinstance(alias, str):
        names = [alias]
    else:
        names = []
    names.append(field_name)  # populate_by_name is enabled on the model
    return names


def _validate_required_field_mapping() -> list[str]:
    """Warn about any required-field rule whose column can never be seen.

    ``detect_issues`` gates the G2-VAL-* rules on ``present_fields``, which is
    built by matching the file's headers against EnrichmentRecord's input
    aliases. That gate is silent by construction: a rule keyed on a field the
    model does not declare — or declares with no header alias — is skipped on
    every record and every file, and looks exactly like a clean run. A rule
    that never fires because its column was never mapped is worse than one that
    errors, so the mismatch is reported at import rather than discovered by
    diffing a detector run against a hand-built key.

    Returns the problem descriptions (also emitted through ``logger.warning``)
    so a test can assert the table is intact.
    """
    problems: list[str] = []
    for field_name, code, _condition in _REQUIRED_FIELD_CODES:
        if field_name not in EnrichmentRecord.model_fields:
            problems.append(
                f"{code}: '{field_name}' is not a field on EnrichmentRecord — "
                f"the rule can never fire",
            )
        elif not _input_aliases(field_name):
            problems.append(
                f"{code}: field '{field_name}' carries no input alias — no "
                f"column header can map onto it, so the rule can never fire",
            )
    for problem in problems:
        logger.warning("Required-field rule has no column mapping — %s", problem)
    return problems


_REQUIRED_FIELD_MAPPING_PROBLEMS = _validate_required_field_mapping()

# Continuation connectors that suggest one name has been split across two
# adjacent slots. One list, read by both arms of
# ``_overflow_slots`` — a connector that opens a tail is the same connector
# that dangles off a head, and two lists would drift.
#
# Word connectors keep their ``\b`` so "Andover" is not read as "and". The
# symbols must NOT have one: ``&\b`` requires a word character immediately
# after the ampersand, so "& Materials Science" — the normal spacing — never
# matched and the branch was dead for every real value.
_NAME_CONNECTOR_WORDS: tuple[str, ...] = (
    "and",
    "of",
    "for",
    "the",
    "de",
    "der",
    "und",
    "et",
)
_NAME_CONNECTOR_SYMBOLS: tuple[str, ...] = ("&", "-")

_CONNECTOR_WORD_ALT = "|".join(_NAME_CONNECTOR_WORDS)
_CONNECTOR_SYMBOL_ALT = "|".join(re.escape(c) for c in _NAME_CONNECTOR_SYMBOLS)

# The TAIL arm: the lower slot opens on a connector, or on a lowercase word.
# Deliberately case-SENSITIVE — the ``[a-z]`` branch is a case test and
# ``re.IGNORECASE`` would make it match every value.
_NAME_CONTINUATION_RE = re.compile(
    rf"^\s*(?:{_CONNECTOR_WORD_ALT})\b"
    rf"|^\s*(?:{_CONNECTOR_SYMBOL_ALT})"
    rf"|^\s*[a-z]",
)

# The HEAD arm: the upper slot ends on a dangling connector. Case-insensitive,
# because SAP name blocks are routinely upper-cased ("… EMERGENCY ROOM AND").
_NAME_HEAD_CONNECTOR_RE = re.compile(
    rf"(?:\b(?:{_CONNECTOR_WORD_ALT})\b|(?:{_CONNECTOR_SYMBOL_ALT}))\s*$",
    re.IGNORECASE,
)


def _ends_on_connector(value: str) -> bool:
    """True when *value* trails off on a connector and is therefore unfinished.

    Trailing whitespace and one trailing period are dropped first: "College of."
    is the same dangling head as "College of".
    """
    text = value.rstrip()
    if text.endswith("."):
        text = text[:-1].rstrip()
    return bool(_NAME_HEAD_CONNECTOR_RE.search(text))


# The COMMA form of the site qualifier: "Bruker BioSpin, Billerica, MA".
# ``locality._SITE_SUFFIX_RE`` covers the spaced-dash form only, and widening it
# would change what preprocessing STRIPS off a name — a pipeline change. This is
# detection-only, so the shape lives here; the region vocabulary does not, and
# is locality's own ``_REGION_SPELLINGS``.
#
# TWO commas are required, which is what makes the extra evidence
# ``split_site_suffix`` demands unnecessary here. Its one-separator form has to
# rule out "Jones, PA" — a professional association, not Pennsylvania — by
# checking the place against the record's own city/region. Both "Jones, PA" and
# "University of California, San Diego" carry a single comma and never reach the
# region test at all.
_SITE_SUFFIX_COMMA_RE = re.compile(
    r"^.+?,\s*"
    r"(?P<city>[A-Za-z][A-Za-z.'’-]*(?:\s+[A-Za-z][A-Za-z.'’-]*)*)"
    r"\s*,\s*(?P<region>[A-Za-z][A-Za-z ]*?)\s*\.?$",
)


def _has_site_qualifier(value: str | None) -> bool:
    """True when *value* ends in a place the address block should be carrying.

    Three shapes, none of which ``_extract_addresses`` recognises because none
    is a street: the dash form the pipeline already strips ("- La Jolla, CA"),
    its comma form ("Bruker BioSpin, Billerica, MA"), and a bare state+zip tail
    ("San Jose CA 95134").

    A place with no state code is not one of them: "University of California,
    San Diego" is the university's name.
    """
    if not value:
        return False
    text = value.strip()
    if split_site_suffix(text):
        return True
    m = _SITE_SUFFIX_COMMA_RE.match(text)
    if m and m.group("region").strip(" .").lower() in _REGION_SPELLINGS:
        return True
    return bool(_STATE_ZIP_RE.search(text))


# The c/o | ATTN marker ANYWHERE in the field, not only at its start.
#
# ``_CO_ATTN_PREFIX_RE`` is the same marker anchored with ``^\s*``, and the
# anchor is why "Accounts Payable - ATTN: Christina Boske" reported nothing —
# UC 7 Pattern A finds that clause mid-field (preprocess.py:2159-2168) and
# routes the contact out of it, so the detector was silent about a value the
# pipeline acts on.
#
# The marker STRING is ``preprocess._CO_ATTN_MARKER`` — one definition, shared,
# no second vocabulary. Its ``\b`` on both sides is load-bearing and is why
# this can be unanchored at all: unbounded, ``att?n+`` matches the "ATN" inside
# "BOATNER RD" and the "ATTN" inside "CATTNER Blvd".
_CO_ATTN_ANYWHERE_RE = re.compile(_CO_ATTN_MARKER, re.IGNORECASE)


def _is_contact_content(value: str | None) -> bool:
    """True when *value* is contact information rather than name content.

    Exactly the predicate G1-CROSS-003 reports on, factored out so the two
    rules cannot answer the question differently: the four patterns are
    ``enrichment.names.preprocess``'s, already imported here for that rule, and this
    is the only place they are combined.
    """
    if not value:
        return False
    return bool(
        _EMAIL_RE.search(value)
        or _PHONE_RE.search(value)
        or _URL_RE.search(value)
        or _CO_ATTN_ANYWHERE_RE.search(value)
    )


def _continuation_slots(slots: Iterable[str] | None) -> frozenset[str]:
    """Record-field names of the slots *slots* names, in either spelling.

    The pipeline talks about name slots as ``name2`` (that is what a flag
    scope and ``_slot_origin`` are keyed on); an ``EnrichmentRecord`` field is
    ``name_2``. A caller holding one and calling a detector that reads the
    other should not have to know which side of that line it is on, so both
    are accepted and normalised here rather than at each of the four call
    sites below.
    """
    out = set()
    for slot in slots or ():
        text = str(slot).strip()
        if text in RECORD_NAME_FIELDS:
            out.add(text)
        elif text.replace("name", "name_", 1) in RECORD_NAME_FIELDS:
            out.add(text.replace("name", "name_", 1))
    return frozenset(out)


def _overflow_slots(record: EnrichmentRecord) -> set[str]:
    """Record-field names of every name slot that is one half of a split value.

    Both slots must be populated, and then EITHER end of the seam can betray
    the split:

    *tail arm* — the lower slot opens on a connector or a lowercase word, and
    the upper carries no legal suffix that would have closed the entity.

    *head arm* — the upper slot trails off on a connector ("Dept of Chemical
    Engineering &"). This one needs no legal-suffix guard: a value ending on a
    dangling connector is unfinished by construction, and a suffix earlier in
    the string does not close it ("Acme Corp &" / "Sons" is still one name).

    The head arm exists because it is the shape the data actually has. The tail
    arm alone reads only the lower slot, so a head that ends mid-phrase went
    unreported whenever its continuation happened to start with a capital —
    "Dept of Chemical Engineering &" / "Materials Science" scored nothing.

    BOTH members of a qualifying pair are returned, because neither half is a
    whole name: the head is a value with its tail cut off and the tail is a
    fragment. Callers that judge the *form* of a slot's contents (G5) have
    nothing meaningful to say about either one, and skip both.

    Pure: reads the record and returns a set.
    """
    slots: set[str] = set()
    for upper, lower in ADJACENT_RECORD_NAME_PAIRS:
        upper_val = getattr(record, upper, None)
        lower_val = getattr(record, lower, None)
        if is_blank(upper_val) or is_blank(lower_val):
            continue
        # A tail that is contact information is not a continuation of the name
        # above it. "accountspayable@calstatela.edu" opens lowercase and so
        # satisfied the ``[a-z]`` branch, but an email is not the second half
        # of an organisation name — it is contact content in a name field,
        # which is G1-CROSS-003 and is already reported there. The head arm is
        # unaffected: if the upper slot trails off on a connector, the pair is
        # a split value regardless of what landed in the slot below.
        tail_arm = (
            not _has_legal_suffix(upper_val or "")
            and not _is_contact_content(lower_val)
            and _NAME_CONTINUATION_RE.search(lower_val or "")
        )
        head_arm = _ends_on_connector(upper_val or "")
        if tail_arm or head_arm:
            slots.add(upper)
            slots.add(lower)
    return slots


# Common abbreviation tokens marking a non-canonical org / unit name
# (heuristic for G5). Anchored on word boundaries to avoid matching inside
# longer words ("Univ" not inside "University", "Hosp" not inside "Hospital",
# "Inc" not inside "Incorporated" — in every case the expanded spelling is the
# official form the rule is asking for, so it must not match).
#
# Abbreviated legal suffixes (Corp, Inc, Ltd) are in the set and STAY in it,
# but they no longer report on their own. They were absent once, while "Co"
# was present, so "Smith Co." fired the rule and "Smith Corp." did not — an
# inconsistency rather than a decision. Adding them ended that inconsistency
# in the wrong direction: it made the rule fire on the legal form itself,
# which is not what G5 asks. "Pfizer Inc." is Pfizer's registered name; there
# is no expanded spelling for the detector to prefer.
#
# The consequence was worst exactly where the pipeline works. Across the six
# stratum workbooks the code raised on 107 enriched rows, and 75 of those — 70%
# — were legal-suffix form: GLEIF having written the registered name, scored by
# the detector as LESS canonical than the abbreviated input it replaced. All
# thirteen S2 rows that raised on the enriched side but not on the input side
# were of that shape, and all thirteen clear.
#
# The split named here as pending is therefore taken, and taken as a guard on
# the MATCH rather than a removal from the set: see ``_LEGAL_SUFFIX_TOKENS``
# and the trailing-run walk in ``_is_non_canonical_name``. A trailing suffix
# is exempt; the same letters mid-name are not, because there the word is not
# the entity's legal form. Nothing else in the lexicon changed, and no new
# code was introduced — a row whose only defect was the suffix simply stops
# raising.
#
# The clipped organisational words (Hosp, Grp, Fla, Uni) each have a witness in
# the demo corpus: "BRIGHAM & WOMENS HOSP" (40000014), "Cardinal Research GRP"
# (41000008), "MAYO CLINIC FLA" (40000008), "UNI STUTTGART" (42000001).
#
# The lexicon is a set, not a hand-written alternation, because no two slots
# read quite the same one: ``Dept``, ``Div`` and ``Inst`` are accepted SAP forms
# for a *unit* name, so "Dept of Chemistry" in Name 2 is already official and
# must not raise G5-NAME-002, while Name 1 accepts only ``Inst``. The set below
# is the union neither slot uses directly — see ``_NONCANON_TOKENS_ORG`` and
# ``_NONCANON_TOKENS_UNIT``. One tokeniser serves both: the regex is derived
# from whichever set is passed, so case-insensitivity and the optional trailing
# period ("Dept", "dept", "Dept.") are defined in exactly one place.
_NONCANON_TOKENS = frozenset(
    {
        "univ",
        "uni",
        "dept",
        "dep",
        "div",
        "inst",
        "natl",
        "nat'l",
        "intl",
        # "labs" removed 2026-12-03: the enrichment never expands it, and a
        # stand-alone "Labs" is usually part of the organisation's own name.
        # "lab" removed the same day: an accepted form, in every slot.
        "int'l",
        "assoc",
        "assn",
        "ctr",
        "tech",
        "sch",
        "mgmt",
        "engrg",
        "eng",
        "sci",
        "med",
        "svcs",
        "svc",
        "co",
        "corp",
        "inc",
        "ltd",
        "mfg",
        "hosp",
        "grp",
        "fla",
        # Forms the enrichment's own table (``text_utils._ABBREV_MAP``) expands and
        # this lexicon did not list: a name the pipeline rewrites is by definition
        # not in its standard form.
        "chem",
        "biol",
        "phys",
        "org",
    }
)

# Accepted forms, per slot. Each set is removed from the lexicon its slot is
# matched against and from nothing else — "Dep" stays in both, because it is a
# clipping of "Dept" and not a form SAP writes, and the word-boundary anchor
# keeps it from matching inside "Dept" anyway.
#
# The two sets differ because the slots mean different things. A unit name is
# officially written "Dept of Chemistry", "Div of Cardiology" or "Inst for
# Advanced Study", so all three are exempt below Name 1. An organisation name
# takes only "Inst" — "Inst" heads an organisation in its own right ("Inst of
# Technology"), while "Dept" and "Div" name a part of one and remain
# abbreviations of "Department" / "Division" when they sit in Name 1.
_UNIT_EXEMPT_TOKENS = frozenset({"dept", "div", "inst"})
_ORG_EXEMPT_TOKENS = frozenset({"inst"})
_NONCANON_TOKENS_UNIT = _NONCANON_TOKENS - _UNIT_EXEMPT_TOKENS
_NONCANON_TOKENS_ORG = _NONCANON_TOKENS - _ORG_EXEMPT_TOKENS

# The legal-entity suffixes among the tokens above. Exempt when they TRAIL the
# name and only then — "Pfizer Inc." is a legal form, while the "Inc" in
# "Value Plastics Inc dba Nordson Medical" is a word in the middle of a name
# and reports as before. Position is the entire distinction, which is why this
# is a guard on the match and not a removal from the set: the letters are
# identical in both cases, so a set cannot tell them apart.
_LEGAL_SUFFIX_TOKENS = frozenset({"co", "corp", "inc", "ltd"})

# The punctuated legal forms. None of these ever reached the token arm — they
# are single letters, so only ``_DOTTED_ACRONYM_RE`` sees them, and that arm
# does not read a token set at all. That was the sharpest edge of the old
# behaviour: "Acme LLC" never raised and "Acme L.L.C." always did, for the
# same company, decided by punctuation. Bare "LLC", "GmbH", "AG" and "PLC" are
# absent from the lexicon entirely and need no entry here; only the dotted
# spellings do.
_LEGAL_DOTTED_FORMS = frozenset(
    {
        "SA",
        "SAS",
        "SPA",
        "LLC",
        "LLP",
        "LP",
        "BV",
        "NV",
        "AG",
        "CA",
        "PC",
        "PLC",
    }
)


@lru_cache(maxsize=None)
def _abbrev_token_re(tokens: frozenset[str]) -> re.Pattern[str]:
    """The abbreviation-token regex over *tokens*, built once per set."""
    alternation = "|".join(re.escape(t) for t in sorted(tokens))
    return re.compile(rf"\b(?:{alternation})\b\.?", re.IGNORECASE)


# The full-set regex. No slot is matched against it any more — Name 1 reads
# ``_NONCANON_TOKENS_ORG`` and Name 2-5 ``_NONCANON_TOKENS_UNIT`` — but it is
# kept named because the rule bodies in ``docs/15_ISSUES_DOSSIER.md`` refer to
# it and it is the union the two slot sets are derived from. Callers go through
# ``_is_non_canonical_name``, which picks the set for the slot.
_ABBREV_TOKEN_RE = _abbrev_token_re(_NONCANON_TOKENS)

# A dotted acronym — two or more single letters separated by periods, with or
# without a trailing one ("U.C.L.A", "U.S.A."). The token regex above cannot
# express this: every letter is its own token, so there is no multi-character
# word for ``\b...\b`` to anchor on. Single letters are required throughout,
# which is what keeps "St. Louis" and "Ave. B" out of it.
_DOTTED_ACRONYM_RE = re.compile(r"\b[A-Za-z](?:\.[A-Za-z]){1,}\.?(?![A-Za-z])")

# What may sit between two suffixes in the trailing run, and after the last of
# them: whitespace and the punctuation a name block ends on. "Merck & Co.,
# Inc." is TWO trailing suffixes separated by a comma, not one suffix behind
# one word — and it is GLEIF's registered form for that customer, so a walk
# that absorbed only the last match would leave "Co." reporting on the very
# row this exemption exists for.
_TRAILING_FILLER = re.compile(r"[\s.,;:)\]]*")


def _is_legal_suffix_match(text: str) -> bool:
    """True when a matched span is a legal-entity suffix in either spelling —
    the token form ("Inc", "Corp.") or the dotted form ("L.L.C.", "C.A.")."""
    bare = text.rstrip(".").strip()
    return (
        bare.lower() in _LEGAL_SUFFIX_TOKENS or bare.replace(".", "").upper() in _LEGAL_DOTTED_FORMS
    )


def _abbrev_spans(
    value: str,
    tokens: frozenset[str],
) -> list[tuple[int, int, str]]:
    """Every mark of a non-official form in *value*, both arms, in position
    order. The two arms are collected together because the trailing-suffix
    walk has to see them interleaved: "Infineum USA L.P." ends on a dotted
    form and "Merck & Co., Inc." on a token one, and a name can end on a run
    that mixes the two.
    """
    spans = [(m.start(), m.end(), m.group(0)) for m in _abbrev_token_re(tokens).finditer(value)]
    spans += [(m.start(), m.end(), m.group(0)) for m in _DOTTED_ACRONYM_RE.finditer(value)]
    return sorted(spans)


def _is_non_canonical_name(
    value: str | None,
    tokens: frozenset[str] = _NONCANON_TOKENS,
) -> bool:
    """True when *value* carries a mark of a non-official name form: an
    abbreviation token from *tokens* or a dotted acronym.

    The dotted-acronym check does not vary with *tokens*: "U.C.L.A" is no more
    an official unit name than it is an official organisation name.

    A legal-entity suffix in the name's trailing run is not such a mark and is
    discarded — see ``_LEGAL_SUFFIX_TOKENS``. Both arms carry the exemption,
    which is the point: the old behaviour let punctuation decide, raising on
    "Acme L.L.C." and not on "Acme LLC".
    """
    if not value:
        return False
    spans = _abbrev_spans(value, tokens)
    if not spans:
        return False
    # Walk in from the end, absorbing legal-suffix matches separated only by
    # filler, and stop at the first span that is not one. Everything from
    # ``cut`` onwards is the trailing legal-form run; a match that starts
    # before it is a mark of a non-official name and still reports. On
    # "E.R. Squibb & Sons, L.L.C." the walk absorbs L.L.C., meets " Squibb &
    # Sons, " and stops, so E.R. — a dotted acronym in the trade name —
    # reports exactly as it did before.
    cut = len(value)
    for start, end, text in reversed(spans):
        if end > cut or not _TRAILING_FILLER.fullmatch(value, end, cut):
            break
        if not _is_legal_suffix_match(text):
            break
        cut = start
    return any(start < cut for start, _, _ in spans)


# Company/organisation words that, when sitting in a Street field with no
# street-type word, signal an org name in the address (heuristic for
# G1-CROSS-002, broader than the pipeline's narrow _ORG_KEYWORD_RE).
_ORG_IN_STREET_RE = re.compile(
    r"\b(?:University|Universit[äa]t|Institute|Institut|College|Faculty|"
    r"School|Hospital|Clinic|Corp(?:oration)?|Inc|Incorporated|LLC|Ltd|"
    r"Limited|Company|GmbH|Technolog(?:y|ies)|Systems|Solutions|"
    r"Laborator(?:y|ies)|Labs|Industries|Sciences|Instruments|"
    r"Pharmaceuticals?|Pharma)\b",
    re.IGNORECASE,
)

# Site-access sub-locations that ``_SUITE_PATTERNS`` does not carry, because the
# pipeline routes them by a different mechanism: a trailing "GATE C" is moved to
# the next street slot by ``_split_location_qualifier`` and a leading "Gate C" is
# pulled into ``unloading_point`` by ``_extract_logistics``, so neither needs an
# entry in the suite/building/floor/room/unit extraction table. For G1-ADDR-003
# ("Sub-location Embedded in Street") the routing is beside the point — the
# marker is sitting in a Street field either way, which is exactly what the code
# reports. Detection-only, therefore: extending ``_SUITE_PATTERNS`` itself would
# change what the enrichment pipeline extracts and into which SAP column.
#
# The vocabulary is the set with a witness in the corpus, not a generic list:
#
#   Gate  — 40000008 "4500 SAN PABLO RD S GATE C"
#   Wing  — 41000007 "2200 LAKE BLVD STE 300 BLDG 4 WING C RM 412A MS K-12"
#
# Dock / Bay / Annex / Block / Entrance were considered and left out: no record
# in the corpus carries one, so adding them would be speculation with a false
# positive cost and no demonstrated recall gain. Mail Stop / MS needs nothing —
# ``_MAIL_STOP_RE`` already matches all three of its occurrences (40000007,
# 40000015, 41000007).
#
# The value must be identifier-like (``_is_identifier_like``: a digit, or one
# to two characters) for the same reason the extractor demands it — it is what
# keeps a street *name* containing the word ("Golden Gate Ave") from reading as
# a sub-location.
_DETECTION_ONLY_SUBLOCATION_RE = re.compile(
    r"\b(?:Gate|Wing)\s+(\w[\w\-]*)\b",
    re.IGNORECASE,
)


def _has_detection_only_sublocation(value: str) -> bool:
    """True when *value* carries a site-access sub-location marker with an
    identifier-like value attached."""
    return any(
        _is_identifier_like(m.group(1).strip())
        for m in _DETECTION_ONLY_SUBLOCATION_RE.finditer(value)
    )


# Mail-stop / mail-code markers, for G1-ADDR-006.
#
# The pipeline's ``_extract_mail_code`` recognises only three shapes, and none
# of them is the form the corpus actually carries:
#
#   ``_MAIL_CODE_EXPLICIT_RE``  the literal words "Mail Code" — but the records
#                               say "MS" or "Mail Stop", never "Mail Code".
#   ``_MAIL_CODE_COMPLEX_RE``   ``[A-Z]\d-\d{4}`` ("K2-1234") — "MS-4" is two
#                               letters and one digit, "K-12" is two digits.
#   ``_MAIL_CODE_BARE_RE``      ``[A-Z]{2,4}\d{1,4}`` with the digits welded to
#                               the letters ("RD45") — every corpus value has a
#                               hyphen or a space in between.
#
# So "500 TECH DR STE 210 **MS-4**", "2301 Erwin Rd **Mail Stop 100**" and
# "… RM 412A **MS K-12**" all read as carrying no mail code at all.
#
# Detection-only, and deliberately not folded into ``_extract_mail_code``: that
# function decides which SAP *column* a value lands in, and these values are
# already routed — ``_MAIL_STOP_RE`` sends them to Mail Stop. Teaching the mail
# *code* extractor to swallow them would move them into the Mail Code column
# and empty Mail Stop. Which column they belong in is settled and correct; the
# only thing missing was the report that the value is sitting in a Street field,
# which is all G1-ADDR-006 says.
#
# A bare "MS" with no value never fires — the marker alone is the postal
# abbreviation for Mississippi. Two further guards apply to that spelling only,
# since it is the one that collides with ordinary text:
#
#   * a five-digit value is a ZIP, so "Jackson MS 39201" is a state and a
#     postal code, not a mail stop;
#   * the value must be identifier-like (``_is_identifier_like`` — a digit, or
#     one to two characters), which is what separates the mail stop in
#     "MS K-12" from the honorific in "Ms Johnson Way".
#
# The spelled-out markers carry neither ambiguity and are not restricted: if a
# line says "Mail Stop", the value after it is a mail stop.
_MAIL_CODE_MARKER_RE = re.compile(
    r"\b(?P<marker>Mail\s*Stop|Mailstop|Mail\s*Code|M\s*[./]\s*S|MS)\b\.?"
    r"\s*[:#\-]?\s*(?P<value>[A-Za-z0-9][\w\-]*)\b",
    re.IGNORECASE,
)


def _sublocation_values(value: str) -> set[str]:
    """Upper-cased values that a sub-location marker in *value* claims.

    "Rm. EC2614" -> ``{"EC2614"}``. Reuses ``_SUITE_PATTERNS`` — the pipeline's
    own marker table, already imported here for G1-ADDR-003 — so a marker
    recognised there is recognised here, with no second vocabulary to drift.
    """
    claimed: set[str] = set()
    for pattern, _target in _SUITE_PATTERNS:
        for m in pattern.finditer(value):
            if m.lastindex:
                claimed.add(m.group(1).strip().upper())
    return claimed


def _has_mail_code(value: str) -> bool:
    """True when *value* carries a mail-stop / mail-code marker **with a value
    attached**."""
    for m in _MAIL_CODE_MARKER_RE.finditer(value):
        marker = re.sub(r"[^a-z]", "", m.group("marker").lower())
        value = m.group("value")
        if marker == "ms" and (re.fullmatch(r"\d{5}", value) or not _is_identifier_like(value)):
            continue
        return True
    return False


# Postal-code format checks keyed by ISO country.
#
# **Coverage is US, CA and DE — and nothing else.** G4-ADDR-026 fires only for a
# country in this table, so a postal code on a record from any other country is
# not "valid", it is *unchecked*: a French, British or Japanese record can carry
# any string at all in Postal Code and this rule will stay silent. Read a clean
# G4-ADDR-026 count as "no defect found in three countries", never as "the
# postal codes are good". Adding a country here is what converts its rows from
# unchecked to checked.
_POSTAL_FORMATS: dict[str, re.Pattern[str]] = {
    "US": re.compile(r"^\d{5}(?:-\d{4})?$"),
    "CA": re.compile(r"^[A-Za-z]\d[A-Za-z] ?\d[A-Za-z]\d$"),
    # Exactly five digits — no separator, no country prefix. The "D-70174"
    # form still in circulation is pre-1993 and not the SAP-canonical value,
    # so it is reported rather than accepted.
    "DE": re.compile(r"^\d{5}$"),
}


def _names(record: EnrichmentRecord) -> list[str | None]:
    return [getattr(record, f, None) for f in RECORD_NAME_FIELDS]


def _streets(record: EnrichmentRecord) -> list[str | None]:
    return [
        record.street_1,
        record.street_2,
        record.street_3,
        record.street_4,
        record.street_5,
    ]


def _norm(value: str | None) -> str:
    """Case/whitespace-folded value for equality comparison."""
    return re.sub(r"\s+", " ", value.strip().lower()) if value else ""


def _fold_house_number(street: str | None, house_number: str | None) -> str | None:
    """Street 1 with its House Number put back in front of it.

    SAP splits "140 Commonwealth Ave" into House Number "140" and Street 1
    "COMMONWEALTH AVE". Any rule that asks "is this a street?" has to see the
    number, because ``_looks_like_street`` requires one — so read from this,
    not from the raw slot.

    The condition is ``_street_signature``'s: fold only when the line carries
    no digit of its own. A line that already has a number is complete, and
    prepending to it would invent an address neither field states. Streets 2-5
    are never folded — SAP has no house-number field for them.
    """
    if not street or not street.strip():
        return street
    if re.search(r"\d", street):
        return street
    hn = (house_number or "").strip()
    return f"{hn} {street.strip()}" if hn else street


def _street_signature(
    value: str | None,
    house_number: str | None = None,
) -> tuple[frozenset[str], tuple[str, ...]] | None:
    """An order- and case-independent (numbers, words) signature for a street
    line, used to spot the same address repeated across slots.

    The dedicated House Number is folded in when the line carries no inline
    number, so "Innovation Blvd" + House Number "500" produces the same
    signature as a sibling slot "500 Innovation Blvd". Returns None for a
    blank line.
    """
    if not value or not value.strip():
        return None
    # ``_norm_street_key`` is the pipeline's own comparison key (UC 9's dedupe
    # reads the same one): lowercased, punctuation dropped, street-type and
    # directional words canonicalised. Reusing it is what makes "S Main St" and
    # "South Main St" one address here as well.
    #
    # It also keeps a mixed letter-digit token whole. The tokeniser this
    # replaced shredded "72B20" into "72", "b" and "20" and put two invented
    # numbers into the digit set; a unit code is one token and is now compared
    # as one.
    tokens = _norm_street_key(value).split()
    if not tokens:
        return None
    nums = {t for t in tokens if t.isdigit()}
    words = tuple(sorted(t for t in tokens if not t.isdigit()))
    if not nums and house_number and house_number.strip():
        hn_nums = re.findall(r"\d+", house_number)
        if hn_nums:
            nums = set(hn_nums)
    return (frozenset(nums), words)


# Street-type spellings ``_norm_street_key`` leaves apart. Detection-only: the
# key is the pipeline's own and is not changed here. Without this, House Number
# "301" + "S MAIN STR" beside "301 SOUTH MAIN STREET" read as two addresses.
_STREET_TYPE_ALIASES = {"str": "st", "av": "ave", "blv": "blvd", "pky": "pkwy"}


def _has_inner_street_type(value: str) -> bool:
    """A street-type word that is not the line's first word. "Dr. Rosenstein
    lab #5532" and "St. Joseph Hospital" open on a title / a saint, not on a
    street type."""
    return any(m.start() > 0 for m in _STREET_TYPE_WORD_RE.finditer(value)) or (
        _has_street_type(value) and not _STREET_TYPE_WORD_RE.search(value)
    )


def _is_street_line(st: str | None, house_number: str | None, idx: int) -> bool:
    """True when street slot *idx* holds a real street line.

    Street 1 is read the way SAP stores it: the number is usually in the House
    Number field, so "S BAYSHORE BLVD" (a type word, no number) and "LETELLIER
    SW" beside House Number "601" (a number, no type word) are both streets.
    ``_looks_like_street`` alone needs number AND type inside the one cell,
    which is why a PO Box beside such a line reported nothing. Streets 2-5
    have no house-number field and keep the stricter test.
    """
    if not st or not st.strip() or _PO_BOX_RE.search(st):
        return False
    if _is_contact_content(st):
        return False
    if idx == 0:
        if _looks_like_street(_fold_house_number(st, house_number)) and (
            _has_inner_street_type(st)
        ):
            return True
        if _has_inner_street_type(st):
            return True
        return bool((house_number or "").strip() and re.search(r"[A-Za-z]", st))
    return bool((_looks_like_street(st) and _has_inner_street_type(st)) or _is_bare_street_name(st))


# A street written without its number in Street 2-5 ("Crystalline Dr",
# "Industrial Dr", "Kodak Boulevard"): one to four words ending on a street
# type, optionally with a direction. Held back (2026-12-03, measured on the
# exports): a plaza ("Life Science Plaza" names a building complex), a
# delivery direction ("Enter On Portland St", "Truck entrance on Coastwise
# St"), and any line with a building, unit or delivery word.
_BARE_DIRS = r"(?:N|S|E|W|NE|NW|SE|SW|North|South|East|West)"
_BARE_TYPES = (
    r"(?:St|Street|Str|Ave|Av|Avenue|Rd|Road|Dr|Drive|Blvd|Boulevard|Ln|Lane|Way|"
    r"Pkwy|Parkway|Hwy|Highway|Ct|Court|Pl|Place|Cir|Circle|Ter|Terrace|Trl|Trail|"
    r"Pike|Sq|Square|Expy|Fwy|Tpke|Loop|Row)"
)
_BARE_STREET_RE = re.compile(
    rf"^\s*(?:{_BARE_DIRS}\.?\s+)?[A-Za-z][A-Za-z'\-]*(?:\s+[A-Za-z][A-Za-z'\-]*){{0,3}}"
    rf"\s+{_BARE_TYPES}\.?(?:\s+{_BARE_DIRS}\.?)?\s*$",
    re.IGNORECASE,
)
_NOT_A_BARE_STREET_RE = re.compile(
    r"\b(?:Lab|Labs|Laboratory|Bldg|Building|Hall|Center|Centre|Tower|House|Dept|"
    r"Department|Room|Rm|Suite|Ste|Floor|Fl|Receiving|Dock|Plaza|Plz|Enter|Entrance|"
    r"Via|On|Truck|Use|Deliver|Delivery|Gate)\b",
    re.IGNORECASE,
)


def _is_bare_street_name(st: str | None) -> bool:
    """True when a Street 2-5 line is a street name with no number."""
    return bool(st and _BARE_STREET_RE.match(st) and not _NOT_A_BARE_STREET_RE.search(st))


def _near_same_street(a: str | None, b: str | None) -> bool:
    """Two street lines that differ only by a typo ("VIA DEL CAMP COURT" /
    "VIA DEL CAMPO COURT"): one address written twice, not two addresses."""
    norm = lambda s: " ".join(re.sub(r"[^a-z0-9 ]", " ", (s or "").lower()).split())  # noqa: E731
    x, y = norm(a), norm(b)
    return bool(x and y and difflib.SequenceMatcher(None, x, y).ratio() >= 0.9)


def _address_key(
    value: str | None,
    house_number: str | None = None,
) -> tuple[frozenset[str], tuple[str, ...]] | None:
    """``_street_signature`` with the street-type spellings folded."""
    sig = _street_signature(value, house_number)
    if sig is None:
        return None
    nums, words = sig
    return nums, tuple(sorted(_STREET_TYPE_ALIASES.get(w, w) for w in words))


def _same_address(a, b, *, either_is_street: bool) -> bool:
    """Two street slots state one address: the same words and the same
    numbers, or — when one of them is a real street line — the same words with
    the number stated on one side only ("6860 N Dallas Pkwy" / "N DALLAS
    PKWY", the pair the address stage now drops as a duplicate)."""
    if a[1] != b[1]:
        return False
    if a[0] == b[0]:
        return True
    return either_is_street and (not a[0] or not b[0])


def _box_id(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", value.lower()).lstrip("0") or "0"


def _po_box_ids(record: EnrichmentRecord, streets: list[str | None]) -> set[str]:
    """The distinct PO Box identifiers the record states, across the street
    slots and the PO Box field. "PO BOX 4500" in Street 1 beside PO Box "4500"
    is one box written twice, not two boxes."""
    ids: set[str] = set()
    for st in streets:
        for m in _PO_BOX_RE.finditer(st or ""):
            ids.add(_box_id(m.group(1)))
    if not is_blank(record.po_box):
        raw = (record.po_box or "").strip()
        m = _PO_BOX_RE.search(raw)
        ids.add(_box_id(m.group(1) if m else raw))
    return ids


# "Division St" is a street, not a division.
_DIVISION_STREET_RE = re.compile(
    r"\bDivision\s+(?:St|Str|Street|Ave|Av|Avenue|Rd|Road|Blvd|Boulevard|Dr|"
    r"Drive|Hwy|Highway|Ln|Lane|Way|Pkwy|Parkway|Ct|Court|Pl|Place)\b\.?",
    re.IGNORECASE,
)

# G1-CROSS-002 guards. A street type ``_STREET_TYPE_WORD_RE`` does not carry
# ("Technology Sq"), and a building / sub-location word: "College Hall" and
# "Biomedical Sciences Building, Room BMSB" are places on a campus, not
# organisations.
_STREET_TYPE_EXTRA_RE = re.compile(
    r"\b(?:Av|Str|Sq|Square|Plaza|Plz|Pike|Tpk|Tpke|Turnpike|Cir|Circle|Trl|Trail|"
    r"Row|Loop|Expy|Expwy|Fwy)\b\.?",
    re.IGNORECASE,
)
_BUILDING_WORD_RE = re.compile(
    r"\b(?:Building|Bldg|Hall|Tower|Pavilion|Room|Rm|Floor|Flr|Wing|Annex|"
    r"Suite|Ste)\b\.?",
    re.IGNORECASE,
)
# The org words that also name a campus building or a lab ("Hoffman
# Laboratory", "Chemical Sciences Lab"). On their own they report only for a
# non-academic Name 1 and a line with no number.
_ORG_IN_STREET_WEAK_RE = re.compile(
    r"\b(?:Laborator(?:y|ies)|Labs|Sciences)\b",
    re.IGNORECASE,
)

_LAB_OR_GROUP_RE = re.compile(
    r"\b(?:Lab|Labs|Laboratory|Laboratories|Group|Grp)\b",
    re.IGNORECASE,
)

_CENTRE_RE = re.compile(r"\b(?:Center|Centre|Ctr)\b", re.IGNORECASE)

# G2-NAME-009: an institution-level name is not a research group.
_INSTITUTION_LEVEL_RE = re.compile(
    r"\b(?:Hospital|Clinic|College|School|Institute|University|"
    r"(?:Medical|Cancer|Health\s+Science)\s+(?:Center|Centre|Ctr))\b",
    re.IGNORECASE,
)

# G1-CROSS-003: a titled person filling a whole line ("Dr. Emily Carter").
# "MS"/"MR" in capitals without a period are a mail stop / an instrument far
# more often than a title, so only "Ms"/"Mr" or the dotted forms count.
_TITLED_PERSON_RE = re.compile(
    r"^\s*(?:(?i:Dr|Prof|Professor|Mrs)\.?|(?:Mr|Ms)\.?|(?:MR|MS)\.)[,]?\s+"
    r"[A-Za-z][A-Za-z\-']+(?:\s+[A-Za-z]\.?)?(?:\s+[A-Za-z][A-Za-z\-']+){0,2}\s*$"
)
_NOT_A_PERSON_RE = re.compile(
    r"\b(?:lab|labs|laboratory|group|core|facility|dept|department|division|"
    r"center|centre|ctr|office|unit|receiving|services?|pepper|institute)\b",
    re.IGNORECASE,
)


def _is_titled_person(value: str | None) -> bool:
    return bool(
        value
        and not re.search(r"\d", value)
        and _TITLED_PERSON_RE.match(value)
        and not _NOT_A_PERSON_RE.search(value)
    )


# G1-CROSS-001: "Building" as a word in a company name ("Foundation Building
# Materials"), which the address extractor reads as a building.
_BUILDING_TRADE_RE = re.compile(
    r"^(?:Building|Bldg)\.?\s+[A-Za-z]{3,}(?:\s+[A-Za-z]+)*$",
    re.IGNORECASE,
)


def _after_marker(building: str, marker: str) -> str:
    """The part of *building* after its last building word ("WATER TOWER DR"
    with marker "TOWER" -> "DR"); empty when the building word ends it."""
    idx = building.lower().rfind(marker.lower())
    return building[idx + len(marker) :].strip() if idx >= 0 else ""


def _building_word_names_a_street(rest: str | None) -> bool:
    """True when the text after a building word starts with a street type, so
    the building word is part of a street name ("Tower Dr", "House Drive")."""
    first = re.split(r"[\s,;/]+", (rest or "").strip(), maxsplit=1)[0]
    if not first:
        return False
    first = first.rstrip(".")
    first = _STREET_TYPE_ALIASES.get(first.lower(), first)
    return bool(_has_street_type(first) or _STREET_TYPE_EXTRA_RE.fullmatch(first))


def _name_holds_address(value: str, slot_index: int) -> bool:
    parts = _extract_addresses(value)[0]
    if slot_index == 0:
        parts = [p for p in parts if not _BUILDING_TRADE_RE.match(p.strip())]
    return bool(parts)


# ---------------------------------------------------------------------------
# G1 — Data in Wrong Field
# ---------------------------------------------------------------------------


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

    # G1-ADDR-009 — unclassified residual in address. Declared with
    # ``status="ndd"`` (not deterministically detectable) and never emitted;
    # the reason is on the catalogue entry.


# ---------------------------------------------------------------------------
# G2 — Missing Required Data
# ---------------------------------------------------------------------------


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

    # G2-CONTACT-008 / G2-CONTACT-009 are **withdrawn** in Catalogue v2 and are
    # deliberately not emitted here. Both are still declared in
    # ``ISSUE_CATALOGUE`` with ``status="withdrawn"`` so the audit trail records
    # that they existed and why they went — see their ``reason`` text. The
    # consequence is recorded in the catalogue: withdrawing them removed the
    # contact-based (Tier 2A) department recovery path, which is why
    # G2-NAME-012 now sits in G6 rather than G2.


# ---------------------------------------------------------------------------
# G3 — Duplicate or Conflicting Data
# ---------------------------------------------------------------------------


def _detect_duplicate(
    record: EnrichmentRecord,
    found: set[str],
    continuations: frozenset[str] = frozenset(),
) -> None:
    names = _names(record)
    judged = [
        None if field in continuations else value for field, value in zip(RECORD_NAME_FIELDS, names)
    ]
    streets = _streets(record)

    # G3-NAME-003 — DBA pattern present in a Name field.
    for nm in judged:
        if nm and _normalise_dba(nm)[1]:
            found.add("G3-NAME-003")
            break

    # G3-NAME-005 — same value in two adjacent name fields, at any slot
    # boundary in the block.
    for upper, lower in ADJACENT_RECORD_NAME_PAIRS:
        upper_norm = _norm(getattr(record, upper, None))
        if upper_norm and upper_norm == _norm(getattr(record, lower, None)):
            found.add("G3-NAME-005")
            break

    # PO boxes across street slots + the dedicated PO Box field.
    po_box_count = sum(1 for st in streets if st and _PO_BOX_RE.search(st))
    if not is_blank(record.po_box):
        po_box_count += 1

    # G3-ADDR-005 — more than one DISTINCT PO Box on the record. The same box
    # written in a street line and in the PO Box field is one box.
    if len(_po_box_ids(record, streets)) >= 2:
        found.add("G3-ADDR-005")

    # G3-ADDR-012 — the same street address appears in more than one slot.
    # Catches SAP's house-number split: Street 1 holds the street name with the
    # number in the dedicated House Number field, while another Street slot
    # repeats the combined "<number> <name>" — e.g. Street 1 "Innovation Blvd"
    # + House Number "500" duplicates Street 2 "500 Innovation Blvd". Plain
    # exact duplicates across slots are caught too.
    keyed = [
        (key, _is_street_line(st, record.house_number, idx))
        for idx, st in enumerate(streets)
        # House Number conventionally pairs with Street 1 only.
        if (key := _address_key(st, record.house_number if idx == 0 else None)) is not None
    ]
    if any(
        _same_address(a, b, either_is_street=a_street or b_street)
        for i, (a, a_street) in enumerate(keyed)
        for b, b_street in keyed[i + 1 :]
    ):
        found.add("G3-ADDR-012")

    # G3-ADDR-013 — two distinct real street addresses across street slots.
    #
    # Street 1 is tested folded, for the same reason -012 folds: with the number
    # in the House Number field, "COMMONWEALTH AVE" alone does not read as a
    # street at all, so a record holding two genuinely different addresses
    # reported neither.
    #
    # Distinctness is ``_street_signature`` — -012's own helper, called on the
    # RAW slot plus the house number exactly as -012 calls it. Two slots the
    # signature cannot tell apart are the same address (-012's business); only
    # slots it CAN tell apart are two addresses (this code's). Sharing the one
    # comparison is what keeps the pair mutually exclusive; comparing folded
    # text here instead would drift the moment a house number carried a letter
    # ("809-C" tokenises to an extra word the -012 signature does not have).
    street_lines = [
        (key, st)
        for idx, st in enumerate(streets)
        if _is_street_line(st, record.house_number, idx)
        and (key := _address_key(st, record.house_number if idx == 0 else None)) is not None
    ]
    if any(
        not _same_address(a, b, either_is_street=True) and not _near_same_street(sa, sb)
        for i, (a, sa) in enumerate(street_lines)
        for b, sb in street_lines[i + 1 :]
    ):
        found.add("G3-ADDR-013")

    # G3-ADDR-014 — a PO Box and a real street both present on the record.
    # ``_is_street_line`` reads Street 1 with its House Number field: SAP
    # stores "1400" / "BRUSH ROW RD", and tested without the number that line
    # was not a street, so 9 in 10 of these records reported nothing.
    if po_box_count >= 1 and any(
        _is_street_line(st, record.house_number, idx) for idx, st in enumerate(streets)
    ):
        found.add("G3-ADDR-014")

    # G3-CONTACT-007 — more than one contact in the Contact field.
    if has_multiple_contacts(record.contact):
        found.add("G3-CONTACT-007")

    # G3-CONTACT-010 — two or more distinct email addresses on the record,
    # wherever they sit. Email lands in the name and street slots as often as
    # in its own column (that misplacement is G1-CROSS-003's business, not
    # this rule's), so all three are read and the addresses pooled.
    #
    # Deliberately independent of G3-CONTACT-007: two people in one Contact
    # field and two addresses with nothing to choose between them are
    # different defects with different remedies, and a record can carry
    # either without the other. Distinctness is case-folded — SAP round-trips
    # upper-case one row and not the next, and one address in two spellings
    # is one address.
    emails = {
        match.lower()
        for value in [record.email, *_names(record), *_streets(record)]
        if value
        for match in _EMAIL_RE.findall(value)
    }
    if len(emails) >= 2:
        found.add("G3-CONTACT-010")


# ---------------------------------------------------------------------------
# G4 — Invalid Format or Length
# ---------------------------------------------------------------------------


def _detect_format(record: EnrichmentRecord, found: set[str]) -> None:
    # G4-NAME-015 — the combined name block exceeds the SAP 140-char limit.
    combined = sum(len(nm) for nm in _names(record) if nm)
    if combined > _SAP_NAME_LIMIT:
        found.add("G4-NAME-015")

    # G4-ADDR-026 — postal code present but does not match its country format.
    if not is_blank(record.postal_code):
        iso = country_to_iso_code(record.country_region_key)
        fmt = _POSTAL_FORMATS.get(iso) if iso else None
        if fmt and not fmt.match((record.postal_code or "").strip()):
            found.add("G4-ADDR-026")

    # G4-ADDR-027 — country present but not in canonical ISO 2-letter form.
    if not is_blank(record.country_region_key):
        raw = (record.country_region_key or "").strip()
        iso = country_to_iso_code(raw)
        if iso is None or raw.upper() != iso:
            found.add("G4-ADDR-027")


# ---------------------------------------------------------------------------
# G5 — Non-Standard Naming
# ---------------------------------------------------------------------------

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


# ---------------------------------------------------------------------------
# `Flag for Review` — read by the API, no longer read by any detector
# ---------------------------------------------------------------------------

# Spreadsheet spellings of a true "Flag for Review" cell. Everything else —
# including a blank, "FALSE", "N", "0" — is false.
_TRUTHY = frozenset({"true", "yes", "y", "x", "1"})


def flag_for_review_is_set(value: object) -> bool:
    """Interpret a ``Flag for Review`` cell as a boolean.

    Accepts the real spellings an XLSX round-trip produces: a Python ``bool``
    from a checkbox cell, ``1``/``0`` from a numeric one, and the string forms
    openpyxl hands back for text cells.
    """
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return str(value).strip().lower() in _TRUTHY


#: Enrichment flag code -> Issue-Catalogue code.
#:
#: The pipeline's ``flag_codes`` vocabulary (``enrichment.output.flags.ALL_CODES``)
#: says what is in doubt and which column it concerns. The catalogue says what
#: a DATAshaper reviewer is being asked to DO. This is the join between them,
#: and it is many-to-one on purpose: three flags that all mean "no automated
#: path exists, a human must supply the value" are one queue, not three.
#:
#: Every code here is derived from enrichment OUTPUT — it is read off the
#: enriched file's ``Flag Codes`` column, never computed from record content —
#: so none of the three can fire on a raw input audit.
#:
#: Both entries this table once carried for flags the pipeline did not emit
#: as tokens — ``dept-via-contact`` and ``low-confidence-unchanged`` — are now
#: emitted, and the mapping did not have to change to accommodate either. The
#: first was reported under ``dept-via-lab`` with "the contact's own
#: affiliation" in the reason and has its own code; the second is derived from
#: the record's provenance by ``enrichment.output.flags.render`` rather than raised
#: by a tier. An audit of an enriched file still supplies
#: ``low-confidence-unchanged`` from the ``Name 1 / Name 2 Provenance``
#: columns when ``Flag Codes`` does not carry it (see
#: :func:`provenance_is_low`), because a file exported before that change has
#: the state in the provenance column and nowhere else.
#:
#: Four flag codes map to NOTHING, and each is a decision:
#:
#: * ``name3-not-demoted`` is already reported as ``G4-NAME-015`` from the
#:   record's own content, so raising it again from the flag would count one
#:   defect twice;
#: * ``registry-location-mismatch`` is advisory in the pipeline
#:   (``enrichment.output.flags.ADVISORY_CODES``) — a registered address differing
#:   from an operating site is ordinary and asks nobody for anything — and a
#:   code that put it in a reviewer's queue would contradict that;
#: * ``entity-superseded`` and ``source-conflict`` ask a business question,
#:   not a data-quality one. Which legal entity a customer record should point
#:   at after a merger, and which of two disagreeing registries is the
#:   identity of record, are decisions about contracts and open orders that no
#:   catalogue code carries the meaning for. They ship in ``Flag Codes`` with
#:   the successor named in the reason, and are deliberately not laundered
#:   into "confirm this value".
FLAG_CODE_ISSUES: dict[str, str] = {
    # Nothing the pipeline can do resolves these — a name column holding an
    # internal code, two email addresses both of which are the record's own,
    # two people in one Contact field, a record that states two places and
    # cannot say which one it is for. Each now names the code for the defect
    # itself rather than a shared "could not resolve" bucket: the group that
    # held that bucket was dissolved, and "which defect" is what a reviewer
    # needed from the code anyway.
    #
    # Three of the four have a content detector as well, so the same defect
    # can arrive by two routes on one record. `detect_issues` accumulates
    # into a set, so it is reported once.
    "opaque-code": "G1-NAME-013",
    "multiple-contacts": "G3-CONTACT-007",
    "email-conflict": "G3-CONTACT-010",
    "name-states-another-site": "G3-NAME-006",
    # A value was written; nothing independent backs it. `relocated-unverified`
    # belongs here for the same reason as the rest: preprocessing MOVED the
    # value into the slot it ships in, which is a write, and no registry, page
    # or model vouched for the placement.
    "domain-unverified": "G6-CONFIRM-001",
    "unverified-inference": "G6-CONFIRM-001",
    "dept-via-lab": "G6-CONFIRM-001",
    "dept-via-contact": "G6-CONFIRM-001",
    "relocated-unverified": "G6-CONFIRM-001",
    # A name that does not fit the block it has to ship in. Both routes to
    # G4-NAME-015 are real and they test different things:
    #
    #   content — the combined name block is longer than the SAP 140-char
    #             limit, measured on the record as it stands;
    #   flag    — UC 0 repacked the name block and had to DROP what would not
    #             fit, or preprocessing found every slot already full. That is
    #             the post-repack block, which no raw-side rule can see.
    #
    # Two paths to one defect, and `detect_issues` accumulates into a set, so
    # a record that trips both reports the code once. (`overflow` has a second
    # raise site — a value split across adjacent slots, scoped to that pair.
    # One token maps to one code, and the code it maps to is the one the
    # token is named for.)
    "overflow": "G4-NAME-015",
    # The pipeline could not establish the value at all.
    "low-confidence-unchanged": "G7-UNCHANGED-001",
    "no-match": "G7-UNCHANGED-001",
    "person-unresolved": "G7-UNCHANGED-001",
}

#: The flag codes that deliberately map to no catalogue code. Declared rather
#: than left implicit so the pairing is a decision a test can hold the
#: vocabulary to: a code added to ``enrichment.output.flags.ALL_CODES`` is either
#: mapped above or named here, and never silently neither. The reasons are in
#: the comment on :data:`FLAG_CODE_ISSUES`.
UNMAPPED_FLAG_CODES: frozenset[str] = frozenset(
    {
        "name3-not-demoted",
        "registry-location-mismatch",
        "entity-superseded",
        "source-conflict",
    }
)

# `Flag Codes` ships as a semicolon-joined string in XLSX and as a list in
# JSON; a comma-joined cell is what a hand-edited sheet produces. All three
# split the same way.
_FLAG_CODE_SPLIT_RE = re.compile(r"[;,]")


def split_flag_codes(value: object) -> list[str]:
    """The enrichment flag codes in a ``Flag Codes`` cell, in order.

    The counterpart of :func:`flag_for_review_is_set` for the other column the
    enriched file carries: accepts the joined string an XLSX round-trip
    produces and the list a JSON payload does, and drops blanks. Unknown
    tokens come back unchanged — :data:`FLAG_CODE_ISSUES` decides what maps,
    and a vocabulary this module has not been taught about must not be
    silently reshaped here.
    """
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        parts: Iterable[str] = [str(v) for v in value]
    else:
        parts = _FLAG_CODE_SPLIT_RE.split(str(value))
    return [part.strip() for part in parts if part and part.strip()]


def provenance_is_low(value: object) -> bool:
    """Whether a provenance scalar reads ``low`` confidence.

    ``low-confidence-unchanged`` says "left exactly as supplied — the
    canonical form could not be established", which is what ``input:low`` on
    the field says, and the pipeline derives the one from the other. The token
    is in ``Flag Codes`` again, so an audit of a current export finds it
    there; this reads the state where it lives instead, which is what an
    export taken while the token was withdrawn carries and the only thing a
    file without a ``Flag Codes`` column at all can offer.

    Parsed through the provenance grammar rather than by string prefix:
    ``web:acme.com:low`` contains two colons and a naive split puts the domain
    in the confidence slot. A cell that is not provenance at all is not low —
    an audit reports what it can read and never guesses.
    """
    text = str(value or "").strip()
    if not text:
        return False
    try:
        return _parse_provenance(text)[1] == _CONFIDENCE_LOW
    except ProvenanceGrammarError:
        return False


def _detect_enrichment_flags(
    found: set[str],
    flag_codes: Iterable[str] | None,
) -> None:
    """The catalogue codes reachable from the pipeline's own review flags.

    Six of them, through :data:`FLAG_CODE_ISSUES`. Three — ``G3-NAME-006``,
    ``G6-CONFIRM-001``, ``G7-UNCHANGED-001`` — cannot be computed from record
    content at all and arrive only here; the other three (``G1-NAME-013``,
    ``G3-CONTACT-007``, ``G3-CONTACT-010``) have a content detector as well
    and this is a second route to the same defect. ``found`` is a set, so a
    record reached both ways carries the code once.

    ``flag_codes`` is ``None`` for a raw audit (the file has no such column)
    and nothing can be raised from here on one.

    A flag this table does not map raises nothing. The pipeline's vocabulary
    is larger than the reviewer-facing catalogue — ``overflow`` and
    ``name3-not-demoted`` are already reported as ``G4-NAME-015`` from the
    record's own content, and reporting them twice from two directions would
    double-count the same defect.
    """
    for code in flag_codes or ():
        issue = FLAG_CODE_ISSUES.get(code.strip().lower())
        if issue:
            found.add(issue)


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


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
