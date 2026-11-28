"""Review flags — computed once, from the record's final state (Fix 8).

The flag answers one question for a human reviewer: *is there something here
for me to do, and to which field?* Before Fix 8 it answered a different one —
*which tier ran?* — because each tier appended its own reason as it executed.
That produced a flag on 47 of 50 demo records and a reason text that named a
code path rather than a doubt, so the flag stopped working as a triage signal.

Three rules follow from that, and this module exists to enforce them:

1. **Rebuilt, never appended.** :func:`compute_flags` is called once, from
   ``finalise``, after every name, domain and contact field has settled. Tiers
   record *evidence* (the ``_ev_*`` keys below); they never write a flag. A
   record that reached Tier 3 and was then rescued by Fix 2's Tier 1 retry
   ends with a registry identifier and no Tier 3 reason, because the reason is
   derived from what the record *holds*, not from what ran.

   One pass runs later than "every field has settled" allows for: batch
   consensus converges a whole finalised batch and can replace
   ``name1_enriched``, leaving a flag that describes a value no longer on the
   record. :func:`retract` is its only recourse, and it can only ever
   withdraw — never raise, never re-judge.

2. **Field-scoped.** ``flagged_fields`` names the output fields the flag
   concerns. A Stanford record with a verified ROR ID and an uncertain
   department scopes to ``name2`` alone, so a reviewer can tell a one-field
   check from a full record review.

3. **Absence of data is not a defect.** A research institution with no
   department and no contact is not flagged: there is nothing for a reviewer
   to do. Neither is any deterministic normalisation, nor an evidence-backed
   result whose evidence is auditable (a Tier 2B stated department carries a
   ``source_url``; a verified Tier 1 match carries a registry identifier).

The three output fields are a contract with DATAshaper and are always
consistent: ``flag_reason`` is the prose rendering of ``flag_codes``, and
``flag_for_review`` says whether the record is being put in front of a
reviewer. That last one is DERIVED rather than "non-empty codes" — an
:data:`ADVISORY_CODES` code emits its prose without raising it. A row can
therefore ship with ``flag_for_review`` false and a populated
``flag_reason``: something is worth saying about the record, and nothing is
being asked of anyone.

The derived doubt has a code again. ``low-confidence-unchanged`` was retired
as a token by the provenance migration and is emitted once more, but it is
still not a code any tier can raise: :func:`render` DERIVES it from
``flag_low_confidence``, which is derived in turn from the record's own
provenance, and a caller that passes it in ``scopes`` still gets a
:class:`ValueError`. Nothing about the three shipped columns moves — the
clause was always rendered at this code's ``_CODE_ORDER`` position and the
flag was always raised by it — so only the machine-readable token came back,
for the consumers that read the vocabulary rather than the prose. The scope is
encoded in the reason text as well as in ``flagged_fields``, so a consumer
that reads only the two pre-Fix-8 columns still learns which field is in
doubt. :func:`render` builds all three, and is the only thing that does.

``flag_scopes`` and ``flag_details`` are two further fields and are internal
(``exclude=True``): the code -> fields map the other three are rendered from,
and the code -> named-value map that puts the rejected domain into the prose.
Both are kept so a later pass can withdraw one code from one field without
re-deriving the rest, or re-wording what it keeps. ``flagged_fields`` is the
union of the scopes and is what ships.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from typing import Any

from enrichment.confidence import LOW, parse as parse_provenance
from enrichment.preprocess import _is_opaque_code
from enrichment.provenance import (
    SCOPED_FIELDS,
    FIELD_LABELS as PROV_FIELD_LABELS,
    derived_scalar,
    log_from_dicts,
    weak_fields,
)
from enrichment.unchanged_state import UNCHANGED_CONFIRMED, UNCHANGED_VERIFIED
from utils.name_slots import DEPT_SLOTS, NAME_SLOT_LABELS, NAME_SLOTS
from enrichment.search_terms import has_no_canonical_form

logger = logging.getLogger(__name__)


# ── Flag codes ────────────────────────────────────────────────────────────────
#
# The machine-readable vocabulary. `flag_codes` holds a subset of these; a
# record can carry several. Each has exactly one detection rule below and one
# prose template in `_REASONS`.

NO_MATCH = "no-match"
#: DERIVED, never raised. It says "left exactly as supplied — the canonical
#: form could not be established with enough confidence to rewrite it", which
#: is the definition of `input:low` on the field, so the record's own
#: provenance decides it: `low_confidence_core_fields` reads the write
#: history, `compute_flags` passes the result to `render` as
#: `low_confidence=`, and `render` emits the code from that and from nothing
#: else.
#:
#: That derivation is the whole of the provenance migration and it stands. The
#: migration also withdrew the TOKEN, on the ground that the column already
#: stated the fact — but a consumer reading `flag_codes` cannot see a
#: confidence column it was not given, and the issue catalogue's
#: `G7-UNCHANGED-001` is defined over this vocabulary. So the token is emitted
#: again while the rule that produced the drift stays closed: a tier that
#: passes this code in `scopes` still gets a `ValueError`, because a marker a
#: tier remembers to leave and a fact derived from the write history are
#: exactly the two things that could once disagree.
LOW_CONFIDENCE_UNCHANGED = "low-confidence-unchanged"
DEPT_VIA_LAB = "dept-via-lab"
#: The department was read off the affiliation of the PERSON in the Contact
#: column, on a record that stated no department of its own (Tier 2A
#: `2A_population`). The same reviewer question as `dept-via-lab` — is this
#: the right unit for this record — reached from the other direction, and it
#: was reported under that code with the source in the reason text.
#:
#: Its own token now, because the two are not the same finding to anything
#: that reads codes rather than prose: one says a parent was inferred from a
#: child unit's page, the other that a unit was inferred from an individual
#: who happens to be named on the record. The prose is unchanged — this
#: code's `_REASONS` entry is character-for-character what the shared
#: template rendered — so `flag_reason` does not move.
DEPT_VIA_CONTACT = "dept-via-contact"
PERSON_UNRESOLVED = "person-unresolved"
#: A name slot holds a titled value ("Dr. Hollis") and nothing could say
#: whether it names a person or an organisation: no legal form or organisation
#: word in it, and the helper model was unsure or did not answer. The value is
#: left where the record put it — moving it to Contact on the title alone is
#: what emptied Name 1 for "Dr. Maisch GmbH". Not raised when a later tier
#: rewrote the slot: a registry that matched the name has answered the
#: question.
PERSON_UNCLASSIFIED = "person-unclassified"
OVERFLOW = "overflow"
OPAQUE_CODE = "opaque-code"
#: A domain the ownership guard could tie to nothing. The candidate SHIPS —
#: it is in the `domain` column, at `web:{domain}:low` — because checked
#: against the batch most of them are the right site, and blanking the column
#: made a reviewer go and find a value the pipeline already had. The code
#: says the column's value is uncorroborated, not that a value is missing.
#: See `enrichment.orchestrator._ship_unverified_domain` for the three cases
#: that do NOT ship, of which the substantive one is a page read refuting the
#: site outright.
DOMAIN_UNVERIFIED = "domain-unverified"
#: The record states more than one email address. BOTH ship, joined in the
#: `email` column — they are both the record's own, and the pipeline has no
#: basis for choosing between them. The flag asks a steward which one the mail
#: is for; it does not report a value that was discarded, because none was.
EMAIL_CONFLICT = "email-conflict"
NAME3_NOT_DEMOTED = "name3-not-demoted"
MULTIPLE_CONTACTS = "multiple-contacts"
#: A slot preprocessing MOVED content into, that nothing has vouched for.
#: Neither of the two doubts beside it fits: the derived low requires the slot
#: to be UNCHANGED, and these changed; `unverified-inference` requires a model
#: to have written, and the routers are deterministic.
RELOCATED_UNVERIFIED = "relocated-unverified"

UNVERIFIED_INFERENCE = "unverified-inference"
#: The organisation the record names has been dissolved (Wikidata ``P576``) or
#: replaced by another entity (``P1366``). The pipeline deliberately does NOT
#: rewrite the name to the successor: which legal entity a customer record
#: should point at after a merger is a business decision, not a data-quality
#: correction, and it depends on contracts and open orders this service cannot
#: see. The flag hands the reviewer the successor's name and QID and stops.
ENTITY_SUPERSEDED = "entity-superseded"
#: Fix D(1). Two sources named this organisation and they named different
#: organisations — a GLEIF legal name against a ROR official name, or a
#: registry against what the candidate website states. The lower-priority
#: source's fields have been removed; the reason names both entities so the
#: reviewer can see which identity was dropped and why, rather than finding a
#: silently blank column. Raised only when the pipeline ACTED, so it is never
#: a report of a disagreement that made no difference.
SOURCE_CONFLICT = "source-conflict"
#: Fix D(2). A ROR or GLEIF match whose registered locality contradicts the
#: record's city/state. The match is KEPT — a company relocating within one
#: country is ordinary, and a moved address is not evidence that the registry
#: identified the wrong entity — but the two places are named so a reviewer
#: checking the address knows the registry disagrees with it. (A locality
#: contradiction on a name too short to identify an entity on its own is a
#: different case entirely and never gets this far: Fix C(3) refuses that
#: match in the registry client.)
REGISTRY_LOCATION_MISMATCH = "registry-location-mismatch"
#: The record states two different places. A site qualifier written into a
#: name field — "Veracyte, Inc. - South San Francisco, CA" on a record
#: addressed in Pine Brook, NJ — named a city or a state the record's own
#: address block contradicts. Preprocessing takes the qualifier OFF the name
#: whatever the verdict: it is not part of the organisation's name, and
#: carrying it there is why no registry matches the field. Which of the two
#: places this record is FOR is a different question and not one the pipeline
#: can answer — one is a site someone typed into a name column, the other is
#: where the mail goes, and only a steward knows which is stale.
#:
#: NOT advisory, unlike `registry-location-mismatch`. That code compares the
#: record against an external register, where an incorporation address
#: differing from an operating site is ordinary and means nothing about the
#: record. This one compares the record against ITSELF, and a row stating two
#: places disagrees with nobody but itself.
NAME_STATES_ANOTHER_SITE = "name-states-another-site"

#: Every code that can appear in `flag_codes`. `LOW_CONFIDENCE_UNCHANGED` is
#: in the list and is the one code no caller may raise — `render` derives it
#: from `low_confidence=`; see its definition above.
ALL_CODES: tuple[str, ...] = (
    NO_MATCH,
    LOW_CONFIDENCE_UNCHANGED,
    DEPT_VIA_LAB,
    DEPT_VIA_CONTACT,
    PERSON_UNRESOLVED,
    PERSON_UNCLASSIFIED,
    OVERFLOW,
    OPAQUE_CODE,
    DOMAIN_UNVERIFIED,
    EMAIL_CONFLICT,
    NAME3_NOT_DEMOTED,
    MULTIPLE_CONTACTS,
    UNVERIFIED_INFERENCE,
    RELOCATED_UNVERIFIED,
    ENTITY_SUPERSEDED,
    SOURCE_CONFLICT,
    REGISTRY_LOCATION_MISMATCH,
    NAME_STATES_ANOTHER_SITE,
)

#: Codes that do NOT on their own put a record in the review queue.
#:
#: The code, its prose and its field scope are emitted exactly as any other —
#: what changes is only whether the code's presence is enough to make
#: ``flag_for_review`` true. A record whose ONLY code is advisory ships with
#: the flag false and the reason populated: the finding is on the record for
#: anyone who looks at it, and nobody is asked to look.
#:
#: `registry-location-mismatch` is here because of what a contradicted
#: registry address usually turns out to mean. A register holds the addresses
#: of a legal ENTITY — GLEIF publishes two, the incorporation address and the
#: head office — and a large organisation operates from far more sites than
#: that. Merck has plants in fifty places and a single Darmstadt LEI record;
#: Arkema Inc. is registered in King of Prussia PA while the record names its
#: North Carolina site. Neither is a doubt about which company the record
#: names, and a review queue that asks a human to confirm each one spends the
#: reviewer's attention on the ordinary case. The address disagreement is
#: still worth SAYING — it is the reason prose, and a reviewer already in the
#: record for another reason should see it — so the code stays and only the
#: queue membership goes.
#:
#: `domain-unverified` is here for the same reason, reached from the domain
#: side. The candidate now SHIPS in the column (see
#: `enrichment.orchestrator._ship_unverified_domain`) because checked against
#: the batch most of them are the right site — `fishersci.com` really is
#: Fisher Scientific's, and "fishersci" is simply a contraction the name
#: comparator cannot reach. A queue entry per row would ask a reviewer to
#: confirm the ordinary case, which is the failure this whole flag model
#: exists to have fixed. What the row must never do is CLAIM the value, and it
#: does not: the provenance reads `web:{domain}:low`, the code is in
#: `flag_codes`, and the reason names the domain. A consumer that wants these
#: rows can filter on either — what it cannot do is get them from
#: `flag_for_review`.
ADVISORY_CODES: frozenset[str] = frozenset({
    REGISTRY_LOCATION_MISMATCH,
    DOMAIN_UNVERIFIED,
})

# Emission order — most structural first, so the leading clause of a
# multi-code reason is the one that most changes what a reviewer does.
_CODE_ORDER: tuple[str, ...] = (
    OVERFLOW,
    OPAQUE_CODE,
    PERSON_UNRESOLVED,
    PERSON_UNCLASSIFIED,
    # Before `no-match`: "this organisation no longer exists" is a bigger
    # change to what a reviewer does than "we could not identify it".
    ENTITY_SUPERSEDED,
    # Before `no-match` and before the inference codes: "two sources named two
    # different organisations" changes what a reviewer does more than any
    # doubt about a single value does — it says the record's identity itself
    # is contested.
    SOURCE_CONFLICT,
    NO_MATCH,
    UNVERIFIED_INFERENCE,
    # Between the two doubts it sits between: after "we wrote something we
    # could not reconcile", before "we left it exactly as supplied".
    RELOCATED_UNVERIFIED,
    LOW_CONFIDENCE_UNCHANGED,
    NAME_STATES_ANOTHER_SITE,
    REGISTRY_LOCATION_MISMATCH,
    DEPT_VIA_LAB,
    DEPT_VIA_CONTACT,
    NAME3_NOT_DEMOTED,
    MULTIPLE_CONTACTS,
    EMAIL_CONFLICT,
    DOMAIN_UNVERIFIED,
)

# Reason prose. Each states what is uncertain and what the reviewer should do —
# never which tier ran. Field scope is prefixed at render time.
_REASONS: dict[str, str] = {
    NO_MATCH: (
        "no source could identify this organisation — resolve the name "
        "manually"
    ),
    LOW_CONFIDENCE_UNCHANGED: (
        "left exactly as supplied — the canonical form could not be "
        "established with enough confidence to rewrite it; confirm the value "
        "is correct"
    ),
    RELOCATED_UNVERIFIED: (
        "moved here from the address block — confirm it names this record's "
        "unit or site"
    ),
    DEPT_VIA_LAB: (
        "parent department was inferred from the lab's own page, not read "
        "from a stated department — confirm the department is the right "
        "parent for this lab"
    ),
    # Character-for-character what `_DETAILED_REASONS[DEPT_VIA_LAB]` rendered
    # for this path with `detail="the contact's own affiliation"`, which is
    # how it was reported before it had a code. The token changed; the
    # sentence a reviewer reads did not.
    DEPT_VIA_CONTACT: (
        "the department was inferred from the contact's own affiliation, not "
        "read from a stated department — confirm it is the right unit for "
        "this record"
    ),
    PERSON_UNRESOLVED: (
        "holds a person, and the organisation they belong to could not be "
        "resolved — identify the organisation manually"
    ),
    PERSON_UNCLASSIFIED: (
        "starts with a personal title and it could not be established "
        "whether it names a person or an organisation — move it to Contact "
        "if it is a person"
    ),
    OVERFLOW: (
        "one value appears to be split across several SAP fields — confirm "
        "the field split before the record is used"
    ),
    OPAQUE_CODE: (
        "holds an internal code rather than an organisation name — supply "
        "the organisation name"
    ),
    DOMAIN_UNVERIFIED: (
        "the domain shown was found on the web but nothing independently "
        "tied it to this organisation — confirm it"
    ),
    # No semicolon in the prose: `render` joins one code's clause to the next
    # with "; ", and a semicolon inside a clause reads as a second code.
    EMAIL_CONFLICT: (
        "states more than one email address, all of them kept in this "
        "column — confirm which one the mail should go to"
    ),
    NAME3_NOT_DEMOTED: (
        "the parent department was written to Name 2 but every slot below it "
        "was already populated, so the lab name could not be moved down — "
        "confirm the department split across these fields"
    ),
    MULTIPLE_CONTACTS: (
        "names more than one person, so the department could not be "
        "confirmed against a contact's page — split the contacts into one "
        "person per record"
    ),
    UNVERIFIED_INFERENCE: (
        "inferred without external evidence — confirm against an "
        "authoritative source"
    ),
    ENTITY_SUPERSEDED: (
        "names an organisation that no longer exists as a separate entity — "
        "decide which entity this record should point to"
    ),
    SOURCE_CONFLICT: (
        "two sources identified this as different organisations — the "
        "lower-priority source's fields were removed; confirm which identity "
        "is correct"
    ),
    REGISTRY_LOCATION_MISMATCH: (
        "the registry record matched to this organisation is registered at a "
        "different address — confirm the address, or that the organisation "
        "has moved"
    ),
    NAME_STATES_ANOTHER_SITE: (
        "a name field named a site the address block contradicts — confirm "
        "which location this record is for"
    ),
}

# Prose variants that name the specific value in doubt. A reviewer told to
# "confirm the website" has to go and find which website was rejected — the
# pipeline knew, discarded it (that is the point of the guard), and left the
# reviewer to rediscover it. Where the raising site can supply the value, this
# template is used instead of `_REASONS` and the value is rendered into
# `{detail}`. Codes without an entry here, or with no detail supplied, fall
# back to `_REASONS` unchanged.
_DETAILED_REASONS: dict[str, str] = {
    # Names the domain even though the column now carries it: a reviewer
    # reading `Flag Reason` on its own — a filtered export, a DATAshaper
    # queue view — should not have to go and find which value the sentence is
    # about. It reads as a statement about a value that is present, not as a
    # suggestion of one that is missing; the domain ships, and the sentence
    # says how far to trust it.
    DOMAIN_UNVERIFIED: (
        "the domain shown ({detail}) was found on the web but nothing "
        "independently tied it to this organisation — confirm it"
    ),
    # The successor's name and QID, or the dissolution date. Without it the
    # reviewer is told an entity is gone and left to find out what replaced it
    # — which the pipeline already knows and has deliberately declined to act
    # on. Naming it is the whole value of the flag.
    ENTITY_SUPERSEDED: (
        "names an organisation that no longer exists as a separate entity "
        "({detail}) — decide which entity this record should point to"
    ),
    # Both entities by name. A reviewer told only "two sources disagreed" has
    # to go and find out which two and about what — which the pipeline knew
    # and has already acted on.
    SOURCE_CONFLICT: (
        "two sources identified this as different organisations — {detail}; "
        "confirm which identity is correct"
    ),
    REGISTRY_LOCATION_MISMATCH: (
        "the registry record matched to this organisation is registered at a "
        "different address ({detail}) — confirm the address, or that the "
        "organisation has moved"
    ),
    # Both places, and which column each came from. A reviewer told only that
    # the record contradicts itself has to go and find the second place — and
    # it is no longer in the name field to find, because preprocessing took it
    # out. Naming it is the whole value of the flag.
    NAME_STATES_ANOTHER_SITE: (
        "a name field named a site the address block contradicts ({detail}) "
        "— confirm which location this record is for"
    ),
    # Preprocessing MOVED this content into the slot — out of a street
    # line, out of Name 1, or out of another name slot. The record wrote
    # the value somewhere, but not here, and nothing has since vouched
    # for the placement: no registry, no page, no model. The doubt is
    # about the SLOT, not the spelling.
    RELOCATED_UNVERIFIED: (
        "was moved here from {detail} — confirm it names this record's "
        "unit or site rather than a neighbouring one"
    ),
    # §1f. The pipeline WROTE a canonical form it could not fully reconcile
    # with the record's own text — an `undecidable` verdict: nothing
    # contradicted the answer, but the record stated codes the canonical name
    # does not repeat. Naming the previous value is what makes the flag
    # actionable: the reviewer either accepts the rewrite or restores the
    # named string, without leaving the queue to find out what it was.
    UNVERIFIED_INFERENCE: (
        "was rewritten from evidence that does not fully account for the "
        "value supplied ({detail}) — confirm the rewrite or restore it"
    ),
}

# The `flagged_fields` vocabulary, and how each renders in the reason prose.
FIELD_LABELS: dict[str, str] = {
    **NAME_SLOT_LABELS,
    "domain": "Domain",
    "contact": "Contact",
    "email": "Email",
    "address": "Address",
}

_FIELD_ORDER: tuple[str, ...] = (
    *NAME_SLOTS, "domain", "contact", "email", "address",
)

# Transient evidence keys written by the tiers and consumed here. Popped in
# `compute_flags` so they never reach pydantic validation.
_EVIDENCE_KEYS: tuple[str, ...] = (
    "_ev_overflow",
    "_ev_person_unresolved",
    "_ev_person_unclassified",
    "_ev_dept_via_lab",
    "_ev_dept_via_person",
    "_ev_name3_not_demoted",
    "_ev_demoted_to",
    "_ev_low_conf_unchanged",
    "_ev_tier3_wrote",
    # §1 — the name-acceptance markers. Transient like every key here: read
    # by the rules below and dropped before pydantic ever sees the record.
    "_ev_pure_repair",
    "_ev_name_was",
    "_ev_name_verdict",
    "_ev_name_suggestion",
    "_ev_llm_returned_null",
    "_ev_input_confirmed",
    "_ev_registry_name_refused",
    "_settings",
    "_name_counts",
    "_lane_inputs",
    "_lane_ran",
    "_dept_lane_ran",
    "_ev_email_conflict",
    "_has_dept_signal",
    "_multi_contact",
    "_domain_unverified",
    "_domain_page_note",
    "_domain_refuted",
    "_ev_entity_superseded",
    # Fix D — left by `enrichment.consistency`, which runs just before this.
    "_ev_source_conflict",
    "_ev_source_conflict_fields",
    "_ev_registry_location_mismatch",
    # Left by preprocessing: a site qualifier it took off a name field whose
    # place the record's own address contradicts.
    "_ev_name_site_conflict",
    # Fix 3 — the OPPOSITE finding: two registries named one organisation.
    # Popped here with the rest so it cannot reach the response model; it
    # raises no flag (an agreement is not a triage signal), and the finding
    # itself lives on the `source_agreement` trace line.
    "_ev_registry_agreement",
)


def _sorted_fields(fields: set[str]) -> list[str]:
    """Field bases in output-column order, unknown names dropped."""
    return [f for f in _FIELD_ORDER if f in fields]


def _label(fields: list[str]) -> str:
    """Render a field list as the reason's leading scope clause."""
    labels = [FIELD_LABELS[f] for f in fields]
    if len(labels) == 1:
        return labels[0]
    return f"{', '.join(labels[:-1])} and {labels[-1]}"


def _nothing_was_enriched(result: dict[str, Any]) -> bool:
    """True when the pipeline added nothing at all to this record.

    "Nothing" is judged from the record's final state: no registry identifier,
    no domain or evidence URL, and no output field whose content differs from
    the input. A field that was empty on input and stayed empty is not a
    change, and a difference that is only letter case is not one either — the
    ``*_changed`` flags already encode both rules (see ``finalise``).
    """
    if result.get("enrichment_status") in ("enriched", "verified"):
        return False
    if result.get("ror_id") or result.get("lei_id"):
        return False
    # Fix 2: a Name 1 the pipeline kept AND corroborated (or that an
    # independent canonicalisation reproduced) is not "no source could identify
    # this organisation". The pipeline established something about the record —
    # that its own value stands, with evidence a reviewer can open — and the
    # unchanged state records what. Without this, dropping the
    # `low-confidence-unchanged` code from a verified row would let `no-match`
    # take its place, which is a worse claim than the one just withdrawn.
    if result.get("unchanged_name1_state") in (
        UNCHANGED_CONFIRMED, UNCHANGED_VERIFIED,
    ):
        return False
    if (
        result.get("domain")
        or result.get("department_domain")
        or result.get("source_url")
        # Fix 3: a page read that returned this organisation's stated identity
        # is a source that identified it — which is the exact claim `no-match`
        # denies. Measured: `American Art Clay Company` had amaco.com read,
        # corroborated and written to `operating_name`, and still shipped "no
        # source could identify this organisation".
        or result.get("operating_name")
    ):
        return False
    return not any(
        result.get(f"{f}_changed")
        for f in (*NAME_SLOTS, "contact", "email")
    )


#: Name slots inside Fix 10's Phase 1 provenance scope. For these the
#: "did an evidence-free producer write this" question is answered by the
#: record's provenance log; for the slots below them there is no log yet, so
#: the tier's own `_ev_tier3_wrote` marker still answers it.
_PROVENANCE_SCOPED_SLOTS: frozenset[str] = frozenset(
    PROV_FIELD_LABELS[f] for f in SCOPED_FIELDS
    if PROV_FIELD_LABELS[f] in NAME_SLOTS
)


def _evidence_free_fields(
    result: dict[str, Any], evidence: dict[str, Any],
) -> set[str]:
    """Fields whose value rests on nothing but a model's training data.

    Fix 10 makes this DERIVED for the fields in Phase 1 provenance scope:
    "who wrote this last" is a question about the record's write history, and
    the provenance log is that history — so it answers rather than a flag that
    a tier remembered to set. It answers better, too: a field Tier 3 wrote and
    a registry then overwrote is no longer Tier 3's claim, and the log shows
    that directly instead of needing a second `_registry_name_fields` check.

    Name 3 and below are outside Phase 1 scope, so their marker still comes
    from the tier. Extending the scope removes the second branch.
    """
    log = getattr(result, "provenance", None)
    marked = set(evidence.get("_ev_tier3_wrote") or ())
    if log is None:
        return marked
    derived = weak_fields(log)
    out_of_scope = {f for f in marked if f not in _PROVENANCE_SCOPED_SLOTS}
    return derived | out_of_scope


#: The fields whose confidence derives the flag.
#:
#: Name 1 and Name 2 only. ``domain`` and ``record_type`` carry provenance
#: like every other scoped field, and their confidence is exported — but they
#: do not raise the review flag. The reason is what the flag is FOR: it asks a
#: human to check a name. A record whose type could not be settled, or which
#: has no website, is not a record with a wrong name in it, and routing those
#: into the review queue would have moved this batch from 55 flagged rows to
#: 96 — restoring exactly the "flag on 47 of 50 records" failure Fix 8 exists
#: to have fixed.
CORE_PROVENANCE_FIELDS: tuple[str, ...] = ("name1_enriched", "name2_enriched")


def name2_needs_no_verification(result: Any) -> bool:
    """True when Name 2 names something no source could confirm or deny.

    Two shapes, and the same conclusion for both:

    * an **administrative desk** — "Accounts Payable", "Central Receiving",
      "Procurement Services", "Office of Purchasing". The phrase names where
      in the customer an invoice goes, not a unit whose existence is in
      question. There is no registry entry, no web presence and no page for
      the accounts-payable desk of a chemicals company;
    * a phrase whose every token is a **facility function or scope
      qualifier** — "Central Warehouse", "Main Plant", "Corporate
      Headquarters". Not a back-office desk, so not in ``is_admin_unit``'s
      vocabulary, but it fails the same test for the same reason.

    The pipeline already acts on this in three other places: ``search_term_2``
    is ``"ADMIN"`` (or empty) for exactly these rows, the department-domain
    probe skips them before spending a fetch, and Tier 2 declines to send them
    to canonicalisation at all. This function is the fourth, and it is what
    keeps the flag decision agreeing with the other three.

    Consulted by BOTH name2 doubts, which is the whole point. A registry
    identity or a matching ``department_domain`` answers "does this unit
    exist" and leaves "is it spelled the way the institution spells it" open;
    an admin desk has no institutional spelling to be wrong about, so it
    clears the derived ``low`` as well as ``unverified-inference``. Anything
    less asks a reviewer to establish a canonical form for a phrase that has
    none.
    """
    mapping = result if hasattr(result, "get") else None

    def _read(field: str) -> Any:
        if mapping is not None:
            return mapping.get(field)
        return getattr(result, field, None)

    value = (
        str(_read("name2_enriched") or "").strip()
        or str(_read("name2_original") or "").strip()
    )
    if not value:
        return False
    # `has_no_canonical_form` is shared with the two stages that DECLINE to
    # look — the search-term derivation and the Tier 2 canonicalisation skip —
    # which is what keeps this flag decision from contradicting them.
    #
    # `mapping` is None when `retract` reaches here with an
    # `EnrichmentResult`, which has no `.get`. The predicate then answers
    # without the record's address tokens, which is the conservative
    # direction: no geo set means a phrase is MORE likely to look
    # identifying, so the exemption is withheld rather than granted on a
    # record this function cannot fully read. A desk is caught either way —
    # `is_admin_unit` needs no record at all.
    return has_no_canonical_form(value, mapping)


def low_confidence_core_fields(result: Any) -> list[str]:
    """Core field labels whose derived provenance confidence is ``low``.

    The retirement of ``low-confidence-unchanged`` in one function. That code
    was raised by a tier leaving an ``_ev_low_conf_unchanged`` marker behind;
    it is now READ OFF the provenance the record already carries, because
    "the canonical form could not be established" and ``input:low`` are the
    same statement and there is no longer any reason to record it twice.

    The three guards the old rule needed are subsumed rather than reimplemented
    — which is the evidence that the derivation is the same decision, not a
    lookalike. A field a registry wrote is ``ror:verified``, not ``input:low``;
    a field Tier 3 wrote is ``llm:provisional``; a field batch consensus
    replaced re-derives the moment it is written. None of them can be ``low``,
    so none of them needs excluding.

    Derived from the log rather than from the ``*_provenance`` columns because
    ``compute_flags`` runs before those columns are projected — and because a
    flag that read a column it also helps produce could drift from it.
    """
    log = getattr(result, "provenance", None)
    if log is None:
        return []
    if isinstance(log, list):
        log = log_from_dicts(log)

    def _value(field: str) -> Any:
        if hasattr(result, "get"):
            return result.get(field)
        return getattr(result, field, None)

    # §1f. The phrase this list renders — "left exactly as supplied … the
    # canonical form could not be established" — is a statement about what
    # HAPPENED, and it must never sit on a record whose value the pipeline
    # rewrote. It no longer needs a gate of its own to say so: after §1a/§1d a
    # name the model resolved carries `llm:provisional` (or a registry's
    # provenance) rather than `input:low`, so it cannot appear in this list,
    # and a record that reaches finalisation still on `input:low` is one no
    # source answered. The one case the derivation cannot see on its own —
    # the model answered and the GATE refused — is reported separately, by
    # `unverified-inference` with the candidate named in its detail.
    low: list[str] = []
    for field in CORE_PROVENANCE_FIELDS:
        if _value(f"{field}_changed"):
            # Defensive, and cheap: a changed value can never be "left exactly
            # as supplied", whatever the provenance says.
            continue
        # An empty field has no value to doubt. Rule 3 of this module:
        # absence of data is not a defect.
        if not _value(field):
            continue
        # Nor is a value nothing could have established. `input:low` is the
        # honest provenance for an admin desk left as supplied — nothing
        # corroborated it, and the column should say so — but the flag asks a
        # reviewer to CONFIRM a canonical form, and "Accounts Payable" has
        # none to confirm. The provenance stays; the review request goes.
        if field == "name2_enriched" and name2_needs_no_verification(result):
            continue
        scalar = derived_scalar(log, field, result)
        if not scalar:
            continue
        if parse_provenance(scalar)[1] == LOW:
            low.append(PROV_FIELD_LABELS[field])
    return low


def _name_block_only_repaired(result: Any) -> bool:
    """True when the name block, read as one text, is the supplied block with
    abbreviations expanded or spelling repaired and nothing added or dropped."""
    from utils.name_identity import is_pure_repair

    def block(kind: str) -> str:
        return " ".join(
            str(result.get(f"{slot}_{kind}") or "").strip()
            for slot in NAME_SLOTS
            if str(result.get(f"{slot}_{kind}") or "").strip()
        )

    return is_pure_repair(block("original"), block("enriched"))


#: The origins that mean preprocessing MOVED content into a slot.
_RELOCATED_SLOT_ORIGINS: frozenset[str] = frozenset({
    "preprocess:street", "preprocess:split", "preprocess:moved",
})


def relocated_unverified_fields(result: Any) -> list[str]:
    """Slot labels holding a value the pipeline MOVED in that nothing vouched for.

    The gap between the two doubts this module already reports. The derived
    low says "left exactly as supplied" and requires the slot to be UNCHANGED
    — these changed, because preprocessing put content in them.
    `unverified-inference` requires a model to have written, and none did: the
    routers are deterministic. So a value the record wrote in a street line,
    or in another name slot, arrives in Name 2 with nobody accountable for it
    and nobody vouching for it, and ships unflagged.

    The doubt is not "is this the canonical form" — it is "does this belong in
    this slot at all", which is why it renders under its own clause.

    Excluded, in order: a record a department domain corroborated (that is
    evidence about the block itself), then per slot — one an authority
    answered for (its provenance is no longer input-class, which covers a
    registry that answered for THIS slot), one carrying a witness on the
    input, one the grounded lane confirmed, and an admin desk — the same
    exclusion the derived low makes, for the same reason.
    """
    origins = (
        result.get("_slot_origin") if hasattr(result, "get")
        else getattr(result, "_slot_origin", None)
    ) or {}
    if not origins:
        return []
    log = getattr(result, "provenance", None)
    if log is None:
        return []
    if isinstance(log, list):
        log = log_from_dicts(log)

    def _value(field):
        if hasattr(result, "get"):
            return result.get(field)
        return getattr(result, field, None)

    # A department domain corroborates the department BLOCK, so it answers the
    # question this flag asks. A registry id does not: it vouches for the
    # entity in Name 1, which says nothing about whether a value the routers
    # moved belongs in a dept slot. Where a registry answered for the SLOT,
    # the provenance test below already excludes it — the slot is no longer
    # input-class. 13343608 (Harbor-UCLA, ROR-matched on Name 1, "Supply
    # Chain Oper. Warehouse" lifted out of Street 2) was excluded by the id.
    if _value("department_domain"):
        return []
    confirmed = _value("_ev_input_confirmed") or ()

    out = []
    for slot, origin in sorted(origins.items()):
        if origin not in _RELOCATED_SLOT_ORIGINS or slot == "name1":
            continue
        field = f"{slot}_enriched"
        value = _value(field)
        if not value or not str(value).strip():
            continue
        if slot in confirmed:
            continue
        if field == "name2_enriched" and name2_needs_no_verification(result):
            continue
        scalar = derived_scalar(log, field, result)
        if not scalar or not str(scalar).startswith("input:"):
            continue
        if "+" in str(scalar):
            continue
        out.append(PROV_FIELD_LABELS.get(field, slot))
    return out


def render(
    scopes: dict[str, Iterable[str]],
    details: dict[str, str] | None = None,
    notes: dict[str, str] | None = None,
    low_confidence: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Render a code -> field-scope map into the five output fields.

    The single place the flag columns are built, so a pass that withdraws a
    code later (:func:`retract`) cannot render them differently from the pass
    that raised it. A code mapped to an empty scope is record-level and its
    prose carries no leading scope clause.

    *details* names the specific value a code is about — the rejected domain
    for ``domain-unverified``. It is kept out of the scope map and returned as
    its own field because it is not scope: it survives so :func:`retract` can
    re-render the codes it keeps with the same prose they were raised with,
    rather than silently dropping back to the generic wording.

    *notes* is Fix 3's addition: one further clause **appended** to a code's
    prose, for a finding that sharpens an existing doubt without being a new
    one. A page read that says the candidate site belongs to a company in
    another city does not change what the reviewer is being asked — confirm
    this website — it tells them what to expect when they look. Appending
    keeps the code, the scope and the existing wording untouched, which is the
    point: the flag vocabulary does not grow every time the pipeline learns
    something. A code with no note renders byte-identically to before.

    *low_confidence* carries the fields whose provenance derives ``low``, and
    is the ONLY way ``low-confidence-unchanged`` is emitted: the code, its
    scope and its clause are all built from this list, and an entry for it in
    *scopes* is ignored. Passing it in *scopes* without passing this list at
    all is a caller raising a derived code, which is the drift the provenance
    migration closed, and raises :class:`ValueError`. ``None`` (the default)
    is what "did not pass the list" means; ``[]`` is a caller that derived it
    and found nothing, which is why :func:`retract` can withdraw the last
    field without tripping the guard.
    """
    if LOW_CONFIDENCE_UNCHANGED in scopes and low_confidence is None:
        # Raised rather than dropped. The code is derived, so a caller that
        # raises it is a caller that has not been migrated — and silently
        # discarding its scope would lose a real doubt about a real field,
        # which is the one outcome worse than failing here.
        raise ValueError(
            f"{LOW_CONFIDENCE_UNCHANGED!r} is derived and cannot be raised as "
            "a code; pass its fields as `low_confidence=` instead, or let "
            "`low_confidence_core_fields` derive them from the provenance",
        )
    # The derived code's own entry in a re-rendered scope map is dropped here
    # and rebuilt from `low` below. `retract` and `raise_after` hand back the
    # `flag_scopes` a previous render produced, which now carries it; taking
    # it from the map instead of from the list would let a withdrawal empty
    # `flag_low_confidence` and leave the clause standing.
    raised = {
        c: _sorted_fields(set(f or ()))
        for c, f in scopes.items() if c != LOW_CONFIDENCE_UNCHANGED
    }
    kept = {
        c: str(v) for c, v in (details or {}).items()
        if c in raised and c in _DETAILED_REASONS and v
    }
    kept_notes = {
        c: str(v) for c, v in (notes or {}).items() if c in raised and v
    }
    low = _sorted_fields(set(low_confidence or ()))

    ordered: list[str] = []
    scoped: dict[str, list[str]] = {}
    reasons: list[str] = []
    flagged: set[str] = set()
    # One pass over `_CODE_ORDER`, the derived code included: it occupies the
    # slot it always occupied, so a reviewer reading a multi-part reason sees
    # the same clause in the same place, and `flag_codes` now names it there
    # too. It takes no detail and no note — its prose states a fact about the
    # write history and has no value to name.
    for code in _CODE_ORDER:
        if code == LOW_CONFIDENCE_UNCHANGED:
            if not low:
                continue
            fields = low
        elif code in raised:
            fields = raised[code]
        else:
            continue
        ordered.append(code)
        scoped[code] = fields
        flagged.update(fields)
        prose = (
            _DETAILED_REASONS[code].format(detail=kept[code])
            if code in kept
            else _REASONS[code]
        )
        if code in kept_notes:
            prose = f"{prose} — {kept_notes[code]}"
        reasons.append(f"{_label(fields)}: {prose}" if fields else prose)

    return {
        "flag_codes": ordered,
        "flagged_fields": _sorted_fields(flagged),
        # DERIVED, not "true iff there is a code": an ADVISORY_CODES code
        # does not raise it at all — the code and its prose ship, the review
        # request does not. A record carrying an advisory code alongside a
        # substantive one is still queued, by the substantive one.
        #
        # `or bool(low)` is now redundant — the derived code is in `ordered`
        # whenever `low` is non-empty, and it is not advisory — and is kept
        # because it is the statement that has to stay true: a core field at
        # `low` queues the row. If the code's emission ever changes again,
        # this clause is what stops the queue changing with it.
        "flag_for_review": (
            bool(set(ordered) - ADVISORY_CODES) or bool(low)
        ),
        "flag_reason": "; ".join(reasons) if reasons else None,
        "flag_scopes": scoped,
        "flag_details": kept,
        "flag_notes": kept_notes,
        "flag_low_confidence": low,
    }


def raise_after(result: Any, code: str, fields: Iterable[str]) -> bool:
    """Add *code*, scoped to *fields*, to an already-flagged result.

    The mirror of :func:`retract`, for the other case rule 1 cannot cover: a
    decision that can only be taken after ``compute_flags`` has run, because
    it depends on something ``compute_flags`` itself feeds. UC 0's name-block
    rewrite is the one such decision — the pieces are laid back across the
    slots only after the classifier and the search-term derivation have read
    the whole names, and whether a piece was left without a slot is not known
    until then.

    Re-renders through :func:`render` rather than appending prose by hand, so
    the added code lands in ``_CODE_ORDER`` position and reads identically to
    the same code raised inside ``compute_flags``. Returns whether anything
    changed; a code already scoped to every one of *fields* is a no-op.
    """
    # Mapping access first: `compute_flags` publishes the flag columns with
    # `result.update(...)`, so on the dict-like record `finalise` works with
    # they are KEYS. `retract`'s caller (batch consensus) holds the pydantic
    # `EnrichmentResult`, where they are attributes. This is called from both
    # sides of that boundary, so it reads and writes through whichever the
    # object actually offers.
    read = (
        result.get if callable(getattr(result, "get", None))
        else (lambda key, default=None: getattr(result, key, default))
    )
    scopes: dict[str, Iterable[str]] = {
        existing: set(scoped or ())
        for existing, scoped in (read("flag_scopes", None) or {}).items()
    }
    wanted = set(fields or ())
    if wanted and wanted <= set(scopes.get(code) or ()):
        return False
    scopes.setdefault(code, set())
    scopes[code] = set(scopes[code]) | wanted

    rendered = render(
        scopes,
        dict(read("flag_details", None) or {}),
        dict(read("flag_notes", None) or {}),
        list(read("flag_low_confidence", None) or ()),
    )
    if callable(getattr(result, "update", None)):
        result.update(rendered)
    else:
        for key, value in rendered.items():
            setattr(result, key, value)
    logger.info({
        "record_id": read("record_id", None),
        "step": "flag_raised_late",
        "code": code,
        "fields": _sorted_fields(wanted),
        "flag_codes": rendered["flag_codes"],
    })
    return True


def resettle_slots(
    result: Any,
    moved: dict[str, str],
    continuations: Iterable[str],
    truncated: dict[str, list[str]],
) -> bool:
    """Follow UC 0's name-block rewrite with the flags it left behind.

    The third case rule 1 cannot cover, and it exists for a reason worth
    stating plainly: ``compute_flags`` runs at ``orchestrator.py:3173`` and
    ``_repack_merged_name_block`` at ``:3240``, so on a merged record every
    flag was computed against the block as it stood BEFORE the rewrite. The
    rewrite then moves values between slots and cuts them at the column edge,
    and each flag stays pointing at the slot number it was given. Nothing is
    wrong with the flag DECISIONS — they were taken against whole names,
    which is the only way they can be taken — so this is not a re-judgement
    and cannot raise anything. It moves, silences and annotates what already
    stands, in that order, and each of the three answers one way the rewrite
    made a true statement false:

    *moved* — a value the rewrite put in another slot takes its flags with
    it. The flag is about the value; the value is where it is. Without this a
    reviewer reads "moved here from the address block" over ``Inc.`` while the
    relocated value it was raised for sits one slot below, unflagged.

    *continuations* — a slot holding a later piece of a value carries no flag
    at all. Not because the doubt is resolved, but because the doubt was never
    about this slot: it is about the value, and the value's flag is on its
    head slot, where a reviewer reads it once instead of twice.

    *truncated* — a head slot keeps every flag it has and gains one clause
    saying the value runs on. This is the case that must NOT clear: the doubt
    is real and the reviewer still has to act on it. What had gone wrong is
    only that the prose named a value the slot no longer shows in full, and a
    reviewer comparing the reason against the cell saw two different strings.

    Returns whether anything changed.
    """
    read = (
        result.get if callable(getattr(result, "get", None))
        else (lambda key, default=None: getattr(result, key, default))
    )
    before_scopes = {
        code: sorted(fields or ())
        for code, fields in (read("flag_scopes", None) or {}).items()
    }
    before_low = sorted(read("flag_low_confidence", None) or ())
    notes = dict(read("flag_notes", None) or {})
    before_notes = dict(notes)

    silenced = set(continuations or ())

    def _resettle(fields: Iterable[str]) -> set[str]:
        # Move first, then silence. A value that moved OFF a slot the rewrite
        # then filled with a continuation piece is the ordinary case here
        # (13332323, 13210802, 13163302 across the six workbooks), and the two
        # steps in the other order would silence the flag before it had been
        # carried to the slot its value actually went to.
        carried = {moved.get(field, field) for field in fields or ()}
        return carried - silenced

    scopes: dict[str, Iterable[str]] = {}
    for code, fields in before_scopes.items():
        kept = _resettle(fields)
        # A code whose ENTIRE scope was continuation slots goes with them; one
        # that keeps a slot keeps the code. A record-level code (empty scope)
        # is untouched, because no slot is in its scope to move or silence.
        if kept or not fields:
            scopes[code] = kept
    low = sorted(_resettle(before_low))

    # One clause per cut slot, on ONE code — the first in `_CODE_ORDER` that
    # is scoped to it. The clause is a fact about the SLOT, not about any
    # code's doubt, so a record carrying two codes over one cut slot would
    # otherwise state it twice in one reason (13213617, `entity-superseded`
    # and `unverified-inference` both on Name 1). The note names its head slot
    # rather than relying on the code's leading scope clause, because a code
    # can be scoped to two slots with only one of them cut.
    for head, tail in (truncated or {}).items():
        carrier = next(
            (c for c in _CODE_ORDER if head in scopes.get(c, ())), None,
        )
        if carrier is None:
            continue
        clause = (
            f"{FIELD_LABELS.get(head, head)} holds the first part only; the "
            f"value continues in {_label(_sorted_fields(set(tail)))}"
        )
        existing = notes.get(carrier)
        notes[carrier] = f"{existing}; {clause}" if existing else clause

    if (
        {c: sorted(f) for c, f in scopes.items()} == before_scopes
        and low == before_low
        and notes == before_notes
    ):
        return False

    rendered = render(
        scopes, dict(read("flag_details", None) or {}), notes, low,
    )
    if callable(getattr(result, "update", None)):
        result.update(rendered)
    else:
        for key, value in rendered.items():
            setattr(result, key, value)
    logger.info({
        "record_id": read("record_id", None),
        "step": "flags_resettled_after_repack",
        "moved": moved,
        "silenced": _sorted_fields(silenced),
        "truncated": {
            head: _sorted_fields(set(tail))
            for head, tail in (truncated or {}).items()
        },
        "flag_codes": rendered["flag_codes"],
    })
    return True


def retract(result: Any, codes: Iterable[str], field: str) -> tuple[str, ...]:
    """Withdraw *codes* from *field*'s scope on an already-flagged result.

    Rule 1 of this module — rebuilt, never appended — assumes every input to
    the decision has settled by the time ``finalise`` runs. Batch consensus
    breaks that assumption for one field: it runs after the whole batch is
    finalised and replaces `name1_enriched` on a record whose flag already
    described the value it replaced. `low-confidence-unchanged` then reads
    "left exactly as supplied" on a record that was not left as supplied.

    So the batch pass withdraws exactly the codes its own write falsified, and
    nothing else. Withdrawal is per field: a code scoped to two fields keeps
    the other one and is dropped only when its scope empties. A record-level
    code (empty scope) is never reached, because no field is in its scope.

    Takes and returns *codes* rather than recomputing, because the evidence
    ``compute_flags`` consumed is gone by now — the caller states what its
    write invalidated and this renders the consequence. Returns the codes
    actually withdrawn, empty when nothing changed.
    """
    scopes: dict[str, Iterable[str]] = {
        code: set(fields or ())
        for code, fields in (getattr(result, "flag_scopes", None) or {}).items()
    }
    withdrawn: list[str] = []
    for code in codes:
        fields = scopes.get(code)
        if fields is None or field not in fields:
            continue
        withdrawn.append(code)
        fields.discard(field)
        if not fields:
            del scopes[code]

    # The derived half of the flag is RE-DERIVED rather than withdrawn. Batch
    # consensus reaches here having just written `name1_enriched` through
    # `EnrichmentResult.write`, which regenerated that field's provenance from
    # the new event — so a record that was `input:low` because its own value
    # stood is no longer `input:low` once a donor's value replaced it, and the
    # flag drops out on its own. That is why `low-confidence-unchanged` is no
    # longer in `_RETRACTED_BY_NAME1`: there is no code left to withdraw, and
    # the state it described withdraws itself.
    # Strictly a WITHDRAWAL, exactly like the codes above: if *field* was in
    # the derived low and its freshly re-derived provenance no longer says
    # `low`, it drops out. Nothing else in the set is re-judged — a Name 2
    # doubt raised from the department marker is not this pass's business,
    # and re-deriving the whole set here would silently discard it, because
    # the marker was consumed by `compute_flags` and is gone.
    low_before = list(getattr(result, "flag_low_confidence", None) or ())
    low_now = list(low_before)
    _low_fields = low_confidence_core_fields(result)
    if field in low_now and field not in _low_fields:
        low_now.remove(field)
        # Reported under the retired code's name. It is not being emitted —
        # `flag_codes` cannot contain it and `ALL_CODES` does not list it —
        # but the STATEMENT withdrawn is the one that code used to make, its
        # prose is what was rendered, and a telemetry line or a log entry
        # saying anything else would be describing a different withdrawal.
        withdrawn.append(LOW_CONFIDENCE_UNCHANGED)
    elif field not in low_now and field in _low_fields:
        # The same re-derivation, in the direction it was missing. An
        # inheritance now renders at the DONOR's effective scale, so a value
        # copied from a donor whose field derives `input:low` derives
        # `input:low` here too — and a re-derivation that could only ever
        # withdraw left that doubt unflagged on the copy while the original
        # carried it. Scoped to *field*, exactly like the withdrawal above:
        # the rest of the set is not this pass's business, and re-judging it
        # would discard the marker doubts `compute_flags` has consumed.
        low_now.append(field)
    if not withdrawn and low_now == low_before:
        return ()
    details = dict(getattr(result, "flag_details", None) or {})
    notes = dict(getattr(result, "flag_notes", None) or {})
    for key, value in render(scopes, details, notes, low_now).items():
        setattr(result, key, value)
    logger.info({
        "record_id": getattr(result, "record_id", None),
        "step": "flags_retracted",
        "field": field,
        "retracted": withdrawn,
        "flag_codes": getattr(result, "flag_codes", None),
    })
    return tuple(withdrawn)


def compute_flags(result: dict[str, Any]) -> None:
    """Rebuild ``flag_codes``, ``flagged_fields``, ``flag_for_review`` and
    ``flag_reason`` from *result*'s final state, and drop the evidence keys.

    THE single flag authority. Called once, from ``finalise``. Every tier's
    job is to leave evidence behind; the decision about what that evidence
    means is taken here and nowhere else.
    """
    evidence = {k: result.pop(k, None) for k in _EVIDENCE_KEYS}

    # field base -> set of codes concerning it. A code with no entry here is
    # record-level (it concerns the record as a whole, not one column).
    scopes: dict[str, set[str]] = {}
    codes: set[str] = set()
    # code -> the specific value the code is about, when the raising site knows
    # it (see `_DETAILED_REASONS`).
    details: dict[str, str] = {}
    # code -> one clause appended to that code's prose (Fix 3).
    notes: dict[str, str] = {}

    def raise_flag(code: str, *fields: str) -> None:
        codes.add(code)
        for field in fields:
            scopes.setdefault(code, set()).add(field)

    # ── Structural input problems ─────────────────────────────────────────
    # UC 0 (one Name overflowing into the Name below it, at any slot
    # boundary) and preprocessing's slots-full signals are the same defect
    # seen from two ends: content that the SAP field split placed wrongly,
    # or could not place at all.
    overflow_fields = evidence.get("_ev_overflow")
    if overflow_fields:
        # UC 0 reports the exact slots whose contents ran together; the
        # preprocess `slots-full` signal has no pair to name, so it scopes
        # to the whole name block. A bare True from either side falls back
        # to the block as well.
        if isinstance(overflow_fields, (list, tuple, set)):
            scoped = [f for f in NAME_SLOTS if f in set(overflow_fields)]
        else:
            scoped = []
        raise_flag(OVERFLOW, *(scoped or NAME_SLOTS))

    # UC 10. Preprocessing clears an opaque code out of Name 2..N, but never
    # out of Name 1 — a Name 1 that is only a code leaves the pipeline with
    # no name at all, and a reviewer has to supply one.
    # Every name slot, not only Name 1. A code in Name 2 is the same defect
    # seen one column over, and it had no code of its own: preprocessing is
    # supposed to clear it, and where it does not the field fell through to
    # the generic derived doubt — "the canonical form could not be
    # established with enough confidence to rewrite it", about a customer
    # reference number, which has no canonical form to establish. The value
    # is KEPT (a reference number may be something the business needs); what
    # changes is that the flag now names the actual problem and asks for the
    # one thing that would fix it.
    opaque_fields: set[str] = set()
    for slot in NAME_SLOTS:
        value = result.get(f"{slot}_enriched")
        if value and _is_opaque_code(str(value)):
            opaque_fields.add(slot)
            raise_flag(OPAQUE_CODE, slot)

    if evidence.get("_ev_person_unresolved"):
        raise_flag(PERSON_UNRESOLVED, "name1")

    # A titled value preprocessing left in place. Raised on the slot that
    # still holds it; a slot a later tier rewrote is no longer that value.
    unclassified = {
        " ".join(str(v).split()).casefold()
        for v in evidence.get("_ev_person_unclassified") or ()
    }
    for slot in NAME_SLOTS:
        value = result.get(f"{slot}_enriched")
        if value and " ".join(str(value).split()).casefold() in unclassified:
            raise_flag(PERSON_UNCLASSIFIED, slot)

    # The Wikidata crosswalk lane found the matched item dissolved (`P576`) or
    # replaced (`P1366`). Scoped to Name 1 because that is the field whose
    # value the finding is about: the string is not wrong, the entity behind it
    # is gone. Raised whatever else the lane did — a dissolved entity's LEI
    # record is still informative and is still followed, and the flag stands
    # regardless of whether that crosswalk resolved.
    superseded = evidence.get("_ev_entity_superseded")
    if superseded:
        raise_flag(ENTITY_SUPERSEDED, "name1")
        if isinstance(superseded, str):
            details[ENTITY_SUPERSEDED] = superseded

    # ── Fix D — cross-source consistency ──────────────────────────────────
    # The gate has already acted: the losing source's fields are gone. This
    # renders the consequence. Raised only when something WAS removed, so the
    # code always describes a change the reviewer can see in the record.
    conflict = evidence.get("_ev_source_conflict")
    if conflict:
        raise_flag(
            SOURCE_CONFLICT,
            *(evidence.get("_ev_source_conflict_fields") or ("name1",)),
        )
        details[SOURCE_CONFLICT] = str(conflict)

    # The registry match STANDS; only its address is in doubt, so the flag is
    # scoped to the address and not to the name or the identifier.
    location_mismatch = evidence.get("_ev_registry_location_mismatch")
    if location_mismatch:
        raise_flag(REGISTRY_LOCATION_MISMATCH, "address")
        details[REGISTRY_LOCATION_MISMATCH] = str(location_mismatch)

    # The record's own two statements about where it is. Scoped to the address
    # and not to the name slot the site came out of: the name is settled (the
    # qualifier was never part of it), and the address is the column a
    # reviewer has to decide about.
    site_conflict = evidence.get("_ev_name_site_conflict")
    if site_conflict:
        raise_flag(NAME_STATES_ANOTHER_SITE, "address")
        details[NAME_STATES_ANOTHER_SITE] = str(site_conflict)

    # ── Field-level uncertainty ───────────────────────────────────────────
    # A value Tier 3 wrote rests on the LLM's training data and nothing else.
    # Flagged regardless of the model's confidence: a confident unverifiable
    # claim is the more dangerous case, not the safer one. A field a later
    # authority overwrote — Fix 2's Tier 1 retry writing the registry's
    # official name — is no longer Tier 3's claim and is not flagged.
    registry_named = result.get("_registry_name_fields") or set()
    # A department the probe independently located on the organisation's own
    # web presence is no longer an evidence-free claim: `department_domain` is
    # a column a reviewer can open, exactly as `source_url` is for a stated
    # department. It answers *does this unit exist here* — which is precisely
    # the question `unverified-inference` asks — and so clears that code, and
    # only that code. It does NOT clear `low-confidence-unchanged`: a matching
    # host says the unit is real, not that the record spells it the way the
    # institution does, and those are different doubts.
    corroborated: set[str] = set()
    if result.get("department_domain"):
        corroborated.add("name2")

    # An administrative desk in Name 2 — "Accounts Payable", "Procurement
    # Services", "Central Purchasing", "Central Receiving", "Business Office"
    # — is not a claim about the organisation that anything could verify.
    # There is no registry entry, no web presence and no page for the
    # accounts-payable desk or the receiving bay of a chemicals company: the
    # phrase names WHERE IN the customer an invoice goes, not a unit whose
    # existence is in question. `search_term_2` is "ADMIN" or empty for
    # exactly these rows, and the department-domain probe already skips them
    # before it spends a fetch (`orchestrator` §5a); flagging afterwards asks
    # a reviewer to confirm what the pipeline itself declined to look for.
    #
    # Unlike `department_domain` above, this clears BOTH name2 doubts, not
    # only `unverified-inference`. `department_domain` answers "does this unit
    # exist here" and leaves "is it spelled the way the institution spells it"
    # open; an admin desk has no institutional spelling to be wrong about.
    #
    # The second half of the same idea, from the other side. A phrase whose
    # every token is a facility function or a scope qualifier — "Central
    # Warehouse", "Main Plant", "Corporate Headquarters", "Distribution
    # Center" — names no unit either. It is not a back-office DESK, so it is
    # not in `is_admin_unit`'s vocabulary and should not be; but it fails the
    # same test, because there is no page, no registry entry and no
    # institutional spelling for the loading bay of a chemicals company. This
    # is the rule that already empties `search_term_2` for these rows
    # (`search_terms` §0); applying it here is what stops the pipeline from
    # asking a reviewer to verify a phrase it just declined to search for.
    # ONE implementation, shared with `low_confidence_core_fields` — which is
    # what makes "clears BOTH name2 doubts" true rather than merely intended.
    # It was stated here and enforced only for `unverified-inference`: the
    # derived `low` read the provenance and knew nothing about admin desks, so
    # an "Accounts Payable" left exactly as supplied still shipped asking a
    # reviewer to establish a canonical form it does not have.
    if name2_needs_no_verification(result):
        corroborated.add("name2")

    # An `undecidable` write always raises, whatever else the record has.
    #
    # `undecidable` is the gate saying it could not reconcile the name it
    # allowed with the name the record supplied. That is a statement about the
    # IDENTITY COMPARISON, and neither a registry id nor a page witness
    # answers it — they say the entity exists and is spelled this way, not
    # that it is the entity this row named. Two S3 rows differing only in case
    # ("VAMC REDDING VISN 21" / "VAMC Redding Visn 21") shipped one correct
    # name and one the model composed, both `undecidable`, and neither was
    # flagged: the verdict was read only INSIDE the loop below, as a detail on
    # a flag raised for another reason, so a corroborated or registry-named
    # field skipped it entirely.
    #
    # Placed before that loop and deliberately not sharing its guards. The
    # loop's own `registry_named` / `corroborated` skips still stand for the
    # doubts they describe; this rule adds one they were never asked about.
    # A slot preprocessing moved content into that nothing vouched for. Its
    # own code and its own clause: the doubt is about the SLOT, not the
    # spelling, and neither of the two rules beside it can express that.
    for _label in relocated_unverified_fields(result):
        raise_flag(RELOCATED_UNVERIFIED, _label)

    verdicts = evidence.get("_ev_name_verdict") or {}
    name_was = evidence.get("_ev_name_was") or {}
    for field in sorted(verdicts):
        if verdicts.get(field) != "undecidable":
            continue
        # The same `*_changed` test the loop below applies: a rewrite that only
        # recased or expanded the record's own text makes no claim to doubt.
        if not result.get(f"{field}_changed"):
            continue
        # Nor does a re-wrap. A unit name that runs over two lines is laid out
        # again when an abbreviation in it is expanded, so a word moves from
        # the head of one line to the tail of the line before ("...Incubator"
        # / "And Collaboration Ctr" -> "...Incubator and" / "Collaboration
        # Center"). Slot against slot that reads as a rewrite. Judged over the
        # whole name block and in BOTH directions — nothing added and nothing
        # dropped — because `undecidable` is a doubt about identity, and a
        # name that lost the record's own words ("VAMC Redding Visn 21" ->
        # "Veterans Affairs Medical Center Redding") must still raise.
        if _name_block_only_repaired(result):
            continue
        was = name_was.get(field)
        if was and UNVERIFIED_INFERENCE not in details:
            details[UNVERIFIED_INFERENCE] = f"was '{was}'"
        raise_flag(UNVERIFIED_INFERENCE, field)

    inferred: set[str] = set()
    for field in sorted(_evidence_free_fields(result, evidence)):
        if field in registry_named or field in corroborated:
            continue
        # Tier 3's write only stands if it survived finalisation and actually
        # differs from the input. A difference that is only casing or an
        # expanded abbreviation is not a claim about the entity — the
        # `*_changed` rules encode exactly that — so the record reads as
        # unchanged instead.
        if not result.get(f"{field}_changed"):
            continue
        # §1f. Expanding the record's own abbreviations, completing a value the
        # SAP field cut off mid-word, or correcting a misspelling is a repair
        # of the text, not a claim about which entity this is — the model was
        # asked to do exactly that. Flagging it teaches reviewers to clear the
        # code unread, which is what costs the substantive ones their meaning.
        if field in (evidence.get("_ev_pure_repair") or ()):
            continue
        inferred.add(field)
        # The value the record arrived with, but only where the rewrite was
        # `undecidable` — the case §1f introduces, in which the pipeline wrote
        # a name it could not fully reconcile with the record's own text. An
        # ordinary evidence-free inference keeps the prose it already had.
        was = (evidence.get("_ev_name_was") or {}).get(field)
        verdicts = evidence.get("_ev_name_verdict") or {}
        if was and verdicts.get(field) == "undecidable" and (
            UNVERIFIED_INFERENCE not in details
        ):
            details[UNVERIFIED_INFERENCE] = f"was '{was}'"
        raise_flag(UNVERIFIED_INFERENCE, field)

    # `low-confidence-unchanged` was raised here as a CODE. Retired: the state
    # it named is `input:low` on the field, the provenance says so, and
    # `render` attaches this code's own prose to the derived flag — so the
    # reviewer's sentence is unchanged and only the machine-readable token is
    # gone.
    #
    # The marker is still READ, for one reason. `_ev_low_conf_unchanged` is
    # set for the DEPARTMENT slots as well as for Name 1 (see
    # `_mark_unchanged_departments` — "there is no corroborating evidence
    # class for a unit name, so there is nothing for a three-state split to
    # read"), and Name 3..5 are not in Fix 10's Phase 1 provenance scope at
    # all. They have no attributing event, so they can carry no confidence,
    # so a purely provenance-derived rule would drop their doubt silently.
    # The 100-row chemspeed batch would not have caught it: every one of its
    # twenty low-confidence rows is Name 1.
    #
    # So the derived low is the UNION of the two — what the provenance says
    # for the fields provenance covers, and what the marker says for the
    # fields it does not yet reach. When Name 3..5 enter provenance scope,
    # this half deletes itself and nothing else changes.
    marker_low: set[str] = set()
    for field in sorted(evidence.get("_ev_low_conf_unchanged") or ()):
        if field in registry_named or field in inferred:
            continue
        # The admin-desk / names-nothing rule above, applied to the other
        # half of the same doubt. See `name2_needs_no_verification`.
        if field == "name2" and name2_needs_no_verification(result):
            continue
        if not result.get(f"{field}_enriched"):
            # An empty input field that stayed empty. Nothing to review.
            continue
        marker_low.add(field)

    # ── UC 13 ─────────────────────────────────────────────────────────────
    # The lab name normally lands in Name 3, but a full Name 3 sends it
    # further down the block — scope the flag to wherever it actually went.
    demoted_to = evidence.get("_ev_demoted_to") or "name3"
    if evidence.get("_ev_dept_via_lab"):
        raise_flag(DEPT_VIA_LAB, "name2", demoted_to)
    if evidence.get("_ev_dept_via_person"):
        # Its own code, same reviewer question — "is this the right unit for
        # this record?" — reached from the other direction. It was raised as
        # `dept-via-lab` carrying "the contact's own affiliation" as the
        # detail, which said the right thing in prose and the wrong thing in
        # the vocabulary: a consumer counting codes could not tell a parent
        # inferred from a lab page from a unit inferred from a person. The
        # sentence is unchanged — `_REASONS[DEPT_VIA_CONTACT]` is exactly
        # what that template rendered — and no detail is needed to say it.
        raise_flag(DEPT_VIA_CONTACT, "name2")
    if evidence.get("_ev_name3_not_demoted"):
        raise_flag(NAME3_NOT_DEMOTED, *DEPT_SLOTS)

    # ── Contact / email / domain ──────────────────────────────────────────
    # Multiple people in one Contact field is only a problem because it stops
    # Tier 2A resolving the department against a named person's page. When
    # Tier 2A ran anyway (contact_used), the department is settled and there
    # is nothing outstanding.
    if evidence.get("_multi_contact") and not result.get("contact_used"):
        raise_flag(MULTIPLE_CONTACTS, "contact", "name2")

    if evidence.get("_ev_email_conflict"):
        raise_flag(EMAIL_CONFLICT, "email")

    # Fix 1's ownership guard rejected the candidate, so nothing was written.
    # The evidence carries the rejected domain itself when the guard knew it,
    # and the reason names it — the reviewer's job is to confirm *that* site,
    # and nothing else on the record records which one it was. An older
    # bare-True marker still raises the code, with the generic wording.
    rejected_domain = evidence.get("_domain_unverified")
    if rejected_domain:
        raise_flag(DOMAIN_UNVERIFIED, "domain")
        if isinstance(rejected_domain, str):
            details[DOMAIN_UNVERIFIED] = rejected_domain
        # Fix 3 — the page read went and looked. Appended to the existing
        # reason rather than replacing it or raising a code of its own: the
        # reviewer's task is the same ("confirm this website"), and this tells
        # them what the page actually said, which is the part they would
        # otherwise have to discover for themselves.
        page_note = evidence.get("_domain_page_note")
        if page_note:
            notes[DOMAIN_UNVERIFIED] = str(page_note)

    # ── Total miss ────────────────────────────────────────────────────────
    # Only when there is nothing more specific to say. `no-match` means "the
    # pipeline has nothing to offer"; if any other code fired, that code is
    # the actionable one and this would only add noise.
    #
    # The derived low counts as something more specific, and has to. Before
    # the provenance migration this was guarded by `low-confidence-unchanged`
    # being IN `codes`; retiring that code without moving the guard with it
    # silently promoted eleven rows of the chemspeed batch from "confirm this
    # value is correct" to "no source could identify this organisation" —
    # measured, not hypothesised. The two statements are not interchangeable:
    # the pipeline established that the record's own value stands, and
    # `no-match` denies that anything was established at all.
    # §1f — "left exactly as supplied" can never sit on a value the pipeline
    # rewrote. The derived half already refuses that (see
    # `low_confidence_core_fields`); `marker_low` is the OTHER half, raised by
    # a tier leaving `_ev_low_conf_unchanged` behind, and it never knew what
    # finalisation went on to do with the field. Measured on the reference
    # batch, 15 of 21 Name 2 flags sat on a value that had changed — one of
    # them on a slot that arrived EMPTY and shipped "Lot 20 Princeton
    # Neuroscience", reported as left exactly as supplied. The filter is
    # applied to the union so both halves answer to the same fact.
    pure_repair = evidence.get("_ev_pure_repair") or ()
    confirmed = evidence.get("_ev_input_confirmed") or ()

    def _still_as_supplied(field: str) -> bool:
        """True when the sentence is a true description of this field.

        Two ways it stops being true. The field was REWRITTEN — a lane put
        something else there, so the record does not ship what was supplied
        (one slot in the reference batch arrived empty and shipped "Lot 20
        Princeton Neuroscience" under this sentence). Or the value was
        CONFIRMED — a model, shown web evidence and never told what the record
        said, produced the record's own value back, which establishes the
        canonical form rather than failing to.

        An abbreviation the pipeline expanded is neither. "Oncology Lab" ->
        "Oncology Laboratory" is a deterministic spelling rule, not an
        institution's canonical wording, so the doubt it carries is unchanged
        and the flag stands.
        """
        if field in confirmed:
            return False
        changed = result.get(f"{field}_changed") if hasattr(result, "get") else None
        if not changed:
            return True
        return field in pure_repair

    low_confidence = _sorted_fields(
        {
            f for f in (set(low_confidence_core_fields(result)) | marker_low)
            if _still_as_supplied(f) and f not in opaque_fields
        },
    )
    if not codes and not low_confidence and _nothing_was_enriched(result):
        raise_flag(NO_MATCH, "name1")

    result.update(
        render(
            {c: scopes.get(c, set()) for c in codes},
            details, notes, low_confidence,
        ),
    )
    ordered = result["flag_codes"]

    if ordered or low_confidence:
        logger.info({
            "record_id": result.get("record_id"),
            "step": "flags_computed",
            "flag_codes": ordered,
            "flagged_fields": result["flagged_fields"],
            "low_confidence_fields": low_confidence,
        })
