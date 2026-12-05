"""The Issue Catalogue: one entry per declared code, in catalogue order, with its group, origin and remedy."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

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
