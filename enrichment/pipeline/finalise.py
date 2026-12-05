"""Finalising a record: output casing, slot noise, the merged name block, guards and changed flags."""

from __future__ import annotations

import logging
import os
import re
import time
from typing import Any

from enrichment.address.normalise import normalise_street_value
from enrichment.names import dept_block
from enrichment.names.canonical_checks import collapse_legal_suffix
from enrichment.names.casing import normalise_case
from enrichment.names.cleanup import (
    clean_passthrough_org_name,
    strip_name_punctuation,
    strip_parentheticals,
)
from enrichment.names.name_identity import SAME as VERDICT_SAME
from enrichment.names.name_identity import (
    classify_name_change,
    introduces_nothing_new,
    is_pure_repair,
)
from enrichment.names.name_repack import NAME_FIELD_WIDTH, classify_slots, repack_name_block
from enrichment.names.name_slots import (
    DEPT_ENRICHED_FIELDS,
    DEPT_SLOTS,
    ENRICHED_NAME_FIELDS,
    NAME_SLOTS,
)
from enrichment.names.rules.care_of import location_fragment
from enrichment.names.rules.common import extract_addresses, is_ap_reference
from enrichment.names.rules.dba import dba_payload
from enrichment.names.rules.desk_lines import split_ap_suffix, trailing_ap_phrase
from enrichment.names.text_utils import expand_abbreviations
from enrichment.names.title_case import PARENT_ORG_ACRONYMS, smart_title_case
from enrichment.names.units import canonicalise_unit_name, is_granular_unit
from enrichment.output.confidence import validate_all as validate_provenance_strings
from enrichment.output.consistency import (
    SOURCE_KEYS,
    apply_cross_source_gate,
    apply_registry_location_check,
)
from enrichment.output.flags import OVERFLOW, compute_flags, raise_after, resettle_slots
from enrichment.output.provenance import (
    DERIVED_SCALAR_FIELDS,
    UNATTRIBUTED_CODE,
    UNATTRIBUTED_REASON,
    EnrichedRecord,
    derived_scalar,
    deterministic_evidence,
    enforce_admissibility,
)
from enrichment.pipeline.dept_url import _dept_host_is_admissible, _dept_needles
from enrichment.pipeline.domain_writes import _apply_domain, _ship_unverified_domain
from enrichment.pipeline.record import _slot_input_value, _write
from enrichment.pipeline.registry_writes import (
    _acronym_token,
    _refuse_region_contradicted_registry_match,
)
from enrichment.pipeline.suggestions import _promote_completed_name
from enrichment.pipeline.tier_results import _classify_record, _resolve_unchanged_name1
from enrichment.web.domain_resolver import canonicalise_host
from enrichment.web.search_terms import derive_search_terms, has_no_canonical_form

logger = logging.getLogger(__name__)

# Name fields. A short upper-case token defaults to an acronym here ("HCA",
# "UCI"), which is the long-standing behaviour of `smart_title_case`.
_CASE_NAME_FIELDS = ENRICHED_NAME_FIELDS


# Address / person fields. A short upper-case token defaults to a WORD here
# ("WAY", "OAK", "DR"), because that is what it almost always is in a street,
# a city or a person's name.
_CASE_TEXT_FIELDS = (
    "care_of_enriched",
    "contact_enriched",
    "street_cleaned",
    "street_2_cleaned",
    "street_3_cleaned",
    "street_4_cleaned",
    "street_5_cleaned",
    "city",
    "po_box_extracted",
    # The delivery point is a line of an address like any street line
    # ("UBOAT LAB MAIN DOCK" -> "Uboat Lab Main Dock").
    "unloading_point",
)


def normalise_output_fields(result: dict[str, Any]) -> dict[str, Any]:
    """Apply output casing to every field that carries free text.

    THE single normalisation entry point. Called at the end of :func:`finalise`
    — which every orchestrator return path funnels through, the UC 0 overflow
    early return included — and directly on the batch-level fail-safe path in
    :meth:`Orchestrator.enrich_batch`, which builds a result without running
    the pipeline and so never reaches ``finalise``.

    Casing only. No flag, reason, tier decision or field routing is touched,
    and no character is added or removed — see
    :func:`enrichment.names.casing.normalise_case`.

    A registry-owned name is skipped, exactly as the abbreviation-expansion
    pass above skips it: ROR and GLEIF are the authority on their own spelling,
    and title-casing "Massachusetts Institute of Technology" would yield
    "Massachusetts Institute Of Technology". Code fields (Country/Region Key,
    Region, Language Key, Postal Code, Account group, Customer) are never
    touched — they are codes, and their case is meaningful.
    """
    registry_named = result.get("_registry_name_fields") or set()
    for field in _CASE_NAME_FIELDS:
        if field[: -len("_enriched")] in registry_named:
            continue
        val = result.get(field)
        if val:
            _cased = normalise_case(str(val), mode="name")
            if isinstance(result, EnrichedRecord):
                result.transform(field, _cased, rule_id="rule7:output-casing")
            else:
                result[field] = _cased
    for field in _CASE_TEXT_FIELDS:
        val = result.get(field)
        if val:
            result[field] = normalise_case(str(val), mode="text")
    # An email address is case-insensitive by RFC and lower case by convention;
    # "ORDERS@MERIDIANLABS.COM" is never the right output form.
    email = result.get("email_enriched")
    if email:
        result["email_enriched"] = str(email).lower()
    return result


#: Every column that carries a Provenance Scheme B string. The six derived
#: scalars plus `operating_name_provenance`, which is written directly by the
#: page corroborator and the Wikidata witness path rather than derived from a
#: provenance event — and which is in the grammar's scope exactly like the
#: rest of them.
PROVENANCE_COLUMNS: tuple[str, ...] = (
    *DERIVED_SCALAR_FIELDS.values(),
    "operating_name_provenance",
)


def _scoped_scalars(result: Any) -> dict[str, str | None]:
    """The six derived scalar columns for *result*, regenerated from its log.

    Provenance Scheme B — ``source:confidence[+witness]``: ``ror:verified``,
    ``input:verified+web``, ``llm:provisional``, ``web:acme.com:provisional``.
    A null field carries a null scalar: there is no value to attribute. The
    grammar and the one confidence decision are in
    :mod:`enrichment.output.confidence`; the adapter that maps a recorded event onto
    it is :func:`enrichment.output.provenance.situation_for`.
    """
    log = result.provenance
    scalars: dict[str, str | None] = {}
    for field, column in DERIVED_SCALAR_FIELDS.items():
        value = result.get(field)
        scalars[column] = derived_scalar(log, field, result) if value not in (None, "") else None
    return scalars


def _raise_unattributed_flag(result: Any, fields: list[str]) -> None:
    """Add the gate's flag to a record whose flags were already computed.

    ``compute_flags`` is the single flag authority and runs earlier in
    ``finalise`` — before the classifier and the output casing, both of which
    write scoped fields. The gate can only run after those, so rather than move
    the flag decision it appends this one code, which is the only code that can
    be raised after ``compute_flags`` has run.
    """
    codes = list(result.get("flag_codes") or [])
    if UNATTRIBUTED_CODE not in codes:
        codes.append(UNATTRIBUTED_CODE)
    flagged = sorted(set(result.get("flagged_fields") or []) | set(fields))
    result["flag_codes"] = codes
    result["flagged_fields"] = flagged
    result["flag_for_review"] = True
    prose = f"{', '.join(fields)}: {UNATTRIBUTED_REASON}"
    existing = result.get("flag_reason")
    result["flag_reason"] = f"{existing}; {prose}" if existing else prose


#: Words that say WHAT KIND of unit a department slot names. Dropping one
#: changes the thing the slot points at, however tidy the result reads.
_UNIT_WORDS_KEPT = {
    "lab",
    "labs",
    "laboratory",
    "laboratories",
    "center",
    "centre",
    "institute",
    "group",
    "division",
    "department",
    "dept",
    "office",
    "facility",
    "plant",
    "works",
    "school",
    "faculty",
    "college",
    "clinic",
    "programme",
    "program",
    "unit",
    "branch",
    "section",
    "bureau",
}


def _identity_tokens_present(value: str | None) -> bool:
    """True when *value* carries at least one distinctive word.

    "Company" and "Inc" do not: they are the generic tail a repack leaves in
    the next slot, and they must never be mistaken for an alias of Name 1.
    """
    from enrichment.names.name_identity import _tokens as _identity_tokens

    return bool(_identity_tokens(value))


def _echoes_name1(value: str | None, name1: str | None) -> bool:
    """True when a department slot says nothing Name 1 does not already say.

    Exact equality is the obvious case and was the only one checked. The one
    the corpus actually contains is an ACRONYM: record 13345790 holds
    "Palo Alto Veterans Institute for Research" in Name 1 and "PAVIR" in
    Name 2, which is the same organisation written twice. Textually they
    share nothing, so a string comparison sees two different values and the
    slot ships — carrying a review flag asking a steward to confirm the
    canonical form of an abbreviation of the name directly above it.

    `classify_name_change` already answers this: it resolves an acronym
    against the tokens that spell it out, so "PAVIR" reads as SAME while
    "Ames Research Center" against NASA, or "Clinton Twp Facility" against
    ExxonMobil, read as DIFFERENT and are left alone. The comparison is run
    in the direction slot->Name 1, because the question is whether the SLOT
    adds anything, not whether Name 1 does.
    """
    if not (value and value.strip() and name1 and name1.strip()):
        return False
    if value.strip().lower() == name1.strip().lower():
        return True
    # An alias never carries MORE than the organisation name it abbreviates.
    if len(value.strip()) > len(name1.strip()):
        return False

    # A single-token fragment, compared RAW. The verdict below normalises
    # both sides first, and normalisation is what hides this case: LabCorp's
    # Name 2 arrives as "LAB", `expand_abbreviations` reads that as the word
    # "Laboratory", and "laboratory" no longer looks like the first syllable
    # of "labcorp". Restricted to a one-word value so a real unit — which
    # always says more than a fragment does — is never swallowed.
    raw = re.sub(r"[^A-Za-z0-9]", "", value).lower()
    if raw and " " not in value.strip():
        for token in re.findall(r"[A-Za-z0-9]+", name1.lower()):
            if len(raw) >= 3 and token.startswith(raw):
                return True

    # The SAME verdict only means "an alias" when the slot HAS identity to
    # compare. A value made entirely of generic words ("Company") reduces to
    # no distinctive tokens at all, and `classify_name_change` is permissive
    # by design on an empty side — it returns SAME, which here would read as
    # "this repeats Name 1" and clear the tail of a repacked name.
    if _identity_tokens_present(value) and (classify_name_change(value, name1) == VERDICT_SAME):
        return True
    # Every word of the slot already present in Name 1. The verdict above is
    # a two-way identity question and answers "no" here, correctly: Name 1
    # says more than the slot does ("Wayne State University" is not in
    # "School of Medicine"). But the question this rule asks is one-way — does
    # the SLOT add anything Name 1 has not already said — and for a slot that
    # merely repeats Name 1's own tail the answer is no.
    #
    # Safe against a repack continuation, which is the case that must NOT be
    # cleared: there Name 1 holds the head and the slot holds the TAIL, so the
    # tail's words are absent from Name 1 ("Company" is not in "ExxonMobil
    # Research and Engineering") and this returns False.
    return introduces_nothing_new(name1, value)


#: The one spelling of the accounts-payable desk. Every reference to it — with
#: a suffix ("Accounts Payable Dept"), abbreviated ("A/P", "Accts Payable"), or
#: bare — ships as this, because the desk has no other name to reach for.
AP_CANONICAL = "Accounts Payable"


def _is_ap_canonical(value: str | None) -> bool:
    """True when *value* is already the settled accounts-payable desk name."""
    return bool(value) and str(value).strip().lower() == AP_CANONICAL.lower()


def _dropped_unit_word(supplied: str | None, proposed: str | None) -> str | None:
    """The unit word *proposed* lost, or None.

    Only fires when the supplied value ENDS on a unit word — that is the
    position where the word states what the slot names ("Baytown Refinery
    Lab") rather than merely appearing in it ("Lab Services Group").
    """
    if not (supplied and proposed):
        return None
    tail = re.findall(r"[A-Za-z]+", supplied)
    if not tail:
        return None
    unit = tail[-1].lower().rstrip(".")
    if unit not in _UNIT_WORDS_KEPT:
        return None
    kept = {w.lower().rstrip(".") for w in re.findall(r"[A-Za-z]+", proposed)}
    if unit in kept:
        return None
    # An expansion of the same word is not a loss ("Lab" -> "Laboratory").
    for word in kept:
        if word.startswith(unit) or unit.startswith(word):
            if word in _UNIT_WORDS_KEPT:
                return None
    return tail[-1]


#: Label words a source system writes in FRONT of a value it is routing
#: somewhere ("email to: …", "REF# …", "Attn: …"). Once the value itself has
#: been extracted into its own column the label is all that remains, and a
#: label alone names no organisation.
_ROUTING_LABEL_WORDS = {
    "email",
    "e",
    "mail",
    "to",
    "ref",
    "reference",
    "attn",
    "attention",
    "no",
    "number",
    "num",
    "nbr",
    "id",
    "code",
    "c",
    "o",
    "care",
    "of",
    "cc",
    "fao",
    "re",
    "acct",
    "account",
}


def _slot_is_noise(
    value: str | None,
    city: str | None,
    region: str | None,
    captured_email: bool = False,
) -> str | None:
    """Why *value* names nothing, or None when it names something.

    Two shapes, both of which the corpus leaves behind after the deterministic
    passes have taken what they wanted:

    * a routing LABEL whose value has already been moved to its own column —
      "email to:" once UC 8 has the address, "REF#" once the reference is
      gone. What is left is punctuation and a preposition.
    * the record's own PLACE, restated. "Ashtabula, OH" in Name 2 of a record
      whose City is ASHTABULA and Region OH is the address written twice; it
      names no unit, and a reviewer asked to confirm it has nothing to check.
    """
    if not value or not value.strip():
        return None
    # An e-mail address the record routed mail to. UC 8 lifts the address
    # into the `email` column; what is left behind is the label that
    # introduced it ("email to:"), which names no unit. The address is
    # removed before the label test so the two are judged as what they are —
    # and only when the address was actually captured, so a slot is never
    # emptied of the only copy of something.
    text = value
    if captured_email:
        text = re.sub(r"[\w.+-]+@[\w-]+\.[\w.-]+", " ", text)

    words = [w.lower() for w in re.findall(r"[A-Za-z0-9]+", text)]
    if not words:
        return "punctuation only"
    if all(w in _ROUTING_LABEL_WORDS for w in words):
        return "routing label with no value"

    place = {
        w.lower() for source in (city, region) for w in re.findall(r"[A-Za-z0-9]+", source or "")
    }
    if place and all(w in place for w in words):
        return "restates the record's own city/region"
    return None


def _protected_name_fields(result: dict[str, Any]) -> set[str]:
    """Name fields whose spelling has already been settled by an authority.

    §3 — "a name that passed the gate is final". Three ways a field earns it:

    * a **registry** wrote it (``_registry_name_fields``) — ROR and GLEIF are
      the authority on their own entity's spelling;
    * the **gate** passed a candidate for it (``_ev_name_verdict``) — the
      value was compared against the record and accepted, and a cosmetic pass
      re-cutting it afterwards undoes the decision that was just taken;
    * Name 1 is ``input:verified+web`` — a page independently corroborated the
      record's own spelling, which is a stronger statement about the wording
      than any house style.

    Returned as OUTPUT field names (``name1_enriched``) because that is what
    the transform loops iterate.
    """
    protected: set[str] = set()
    for slot in result.get("_registry_name_fields") or ():
        protected.add(f"{slot}_enriched")
    for slot in result.get("_ev_name_verdict") or ():
        protected.add(f"{slot}_enriched")
    if result.get("unchanged_name1_state") == "unchanged-verified":
        protected.add("name1_enriched")
    return protected


def _repack_merged_name_block(result: dict[str, Any]) -> None:
    """UC 0, second half — write a merged name block back across the slots.

    Runs only for a record whose block was merged before enrichment (see the
    UC 0 branch in ``_enrich_single``). Every settled name value is cut into
    pieces of at most ``NAME_FIELD_WIDTH`` characters at a word boundary, and
    the pieces fill the block from Name 1 down in order — so the organisation
    name takes the slots it needs and the department slots take what is left.

    Placement in ``finalise`` is the whole of the correctness here. It runs:

    * AFTER every rule that reads a name as a name — canonicalisation,
      abbreviation expansion, the cross-source gate, the search-term
      derivation, the classifier. All of those match against a whole name, and
      a 32-character piece of one is not one.
    * BEFORE the output casing, which is per-field and character-preserving,
      so a piece cases exactly as the whole did.

    A piece with no slot left to go to is dropped and the record is flagged.
    That is the same defect ``overflow`` already names from the other end —
    content the SAP field split cannot place — so it raises the same code
    rather than a new one, late, through :func:`enrichment.output.flags.raise_after`.
    """
    merged_runs = (result.get("_uc0_merged") or {}).get("runs")
    if not merged_runs:
        return

    values = [result.get(f"{slot}_enriched") for slot in NAME_SLOTS]
    packed, dropped, origin = repack_name_block(values)
    if packed == values and not dropped:
        return

    for index, slot in enumerate(NAME_SLOTS):
        field = f"{slot}_enriched"
        if packed[index] == result.get(field):
            continue
        # A transform: the rewrite decides which slot each piece of the name
        # sits in, never what the name is. Attribution stays with whatever
        # produced the value — a ROR-verified name stays ROR-verified after
        # being cut across two columns.
        _write(
            result,
            field,
            packed[index],
            deterministic_evidence(
                "uc0:name-block-repacked",
                producer="finalise",
                evidence_ref={
                    "merged_runs": merged_runs,
                    "width": NAME_FIELD_WIDTH,
                    "replaced": result.get(field),
                },
                kind="transform",
            ),
        )

    # Registry ownership follows the value. Both halves of a name ROR spelled
    # are still ROR's spelling, and the casing pass below must skip them for
    # the same reason it skipped the whole.
    registry_named = result.get("_registry_name_fields") or set()
    if registry_named:
        result["_registry_name_fields"] = {
            NAME_SLOTS[dest]
            for dest, source in origin.items()
            if NAME_SLOTS[source] in registry_named
        }

    # Re-derived, not left standing: the flags computed earlier describe the
    # pre-rewrite slots, and after the rewrite a slot holds a different value
    # from the one that was compared against its original.
    for index, slot in enumerate(NAME_SLOTS):
        enriched = packed[index]
        original = result.get(f"{slot}_original")
        result[f"{slot}_changed"] = bool(
            enriched
            and enriched != original
            and str(enriched).casefold() != str(original or "").casefold()
        )

    # The flags this rewrite falsified, corrected the same way the registry
    # ownership above is: from the origin map, following the values.
    #
    # `compute_flags` runs EARLIER in `finalise` than this rewrite does, and
    # has to: every name rule it reads judges a whole name, and the pieces
    # laid out here are not names. So each flag names the slot its value sat
    # in when it was judged, and this rewrite has since moved some of those
    # values and cut others at the column edge. `resettle_slots` carries a
    # moved value's flags to where the value went, silences the continuation
    # slots (a field-width artefact is not a defect and has no doubt of its
    # own) and adds one clause to a flag whose slot now runs on below it. It
    # re-renders what already stands and never re-judges, so nothing can be
    # raised here and no name value is touched.
    _moved, _continuations, _truncated = classify_slots(origin)
    if _moved or _continuations:
        resettle_slots(result, _moved, _continuations, _truncated)
    # Read by the audit path, which sees the finished record and not this
    # function. `exclude=True` on the model, so no shipped column moves.
    if _continuations:
        result["uc0_continuation_slots"] = list(_continuations)

    if dropped:
        logger.info(
            {
                "record_id": result.get("record_id"),
                "step": "uc0_repack_dropped",
                "dropped": dropped,
            }
        )
        raise_after(result, OVERFLOW, NAME_SLOTS)


def _same_name_text(a: Any, b: Any) -> bool:
    """True when two name values are the same text.

    Whitespace and case only — this asks "is this still the value that was put
    here", not "do these name the same thing", so it must not accept a
    rewording. `None` on either side is never a match.
    """
    if not (a and str(a).strip()) or not (b and str(b).strip()):
        return False
    return (
        re.sub(r"\s+", " ", str(a).strip()).casefold()
        == re.sub(r"\s+", " ", str(b).strip()).casefold()
    )


def _is_droppable_tier3_guess(result: dict[str, Any], slot: str) -> bool:
    """True when *slot* holds a unit Tier 3 invented and `finalise` will drop.

    The input slot was blank, only Tier 3 filled it, and not with high
    confidence (item 6c). Shared so the department probe does not spend a
    page fetch and a SERP call looking up the web home of a unit the record
    is not going to ship.
    """
    return bool(
        result.get("tier_used") == 3
        and str(result.get("confidence") or "").lower() != "high"
        and result.get(f"_{slot}_from_tier3")
        and result.get(f"{slot}_enriched")
        and not _slot_input_value(result, slot)
    )


def _field_changed(result: dict[str, Any], field: str) -> bool:
    """Whether enrichment changed *field*'s content.

    Rule 5 + Fix 5 option (b): a difference that is ONLY letter case is not a
    modification. The flag answers "did enrichment change this field's
    content", and output casing (Rule 7) is applied to every free-text field
    on every record — counting it here would set the flag on nearly every row
    and destroy the flag's meaning. `Mayo Clinic FLA` -> `Mayo Clinic in
    Florida` is still True; `GAINESVILLE MEDICAL` -> `Gainesville Medical`
    is not. Nothing else about the rule changes: the value must still be
    non-None and still differ from the original.
    """
    enr = result.get(f"{field}_enriched")
    orig = result.get(f"{field}_original")
    if not enr or enr == orig:
        return False
    return str(enr).casefold() != str(orig or "").casefold()


def finalise(result: dict[str, Any], start: float) -> dict[str, Any]:
    """Apply empty-string guards and compute changed flags.

    FIX(Bug 5): enriched name fields must NEVER be empty string "".
    They must be a non-empty string or None.

    FIX(Bug 8): changed flags are True only when enriched is not None
    AND enriched differs from original.
    """
    _names_from_street = _normalise_output_names(result)

    _canonicalise_dept_units(_names_from_street, result)

    _pass_through_inputs(result)

    _clear_addresses_from_names(result)

    _restore_dba_names(result)

    _drop_brackets_and_absorbed_slots(result)

    _clear_noise_dept_slots(result)

    _settle_dept_block(result)

    _standardise_names(result)

    _apply_identity_gates(result)

    # THE flag decision, taken once, here. Every name, contact and domain
    # field above has settled and the `*_changed` flags are computed, so the
    # codes describe the state the record ended in rather than the tiers that
    # ran to get there. Ordering against the rest of finalise: after the
    # domain fallback (which is the last thing that can raise
    # `_domain_unverified`) and before `_registry_name_fields` is stripped
    # below, which is what tells compute_flags that a name is registry-owned
    # and so not an unverified inference.
    compute_flags(result)

    _shape_output(result, start)
    _drop_transient_keys(result)
    return result


def _normalise_output_names(result: dict[str, Any]):
    """Name normalisation on the way out: street-sourced names, Name 1, UC 6, abbreviations, acronyms and the short legal form."""
    for field in ENRICHED_NAME_FIELDS:
        val = result.get(field)
        if val is not None and not str(val).strip():
            result.transform(field, None, rule_id="bug5:empty-string-guard")

    # Name slots that still hold the value preprocessing fetched out of a
    # street field. Read HERE, at the top, because the passes below rewrite
    # these fields in place — by the time the unit canonicaliser runs, the
    # value can no longer be compared against what the router placed. A slot a
    # tier has since answered for is not in this set: the tier's value is the
    # authority on its own wording, whatever it was before.
    _names_from_street = {
        slot
        for slot, placed in (result.get("_names_from_street") or {}).items()
        if _same_name_text(result.get(f"{slot}_enriched"), placed)
    }

    # Item 6c: a department slot that was blank in the input and was
    # populated ONLY by Tier 3 (LLM inference) is a guess. Require high
    # confidence, otherwise return null rather than emit a fabricated unit
    # (e.g. "St. Louis Site" invented from nothing). Applies to every slot
    # below Name 1 — a fabricated Name 4 is no more defensible than a
    # fabricated Name 2.
    for _slot in DEPT_SLOTS:
        if _is_droppable_tier3_guess(result, _slot):
            logger.info(
                "[%s] Tier 3 %s guess dropped (input blank, confidence=%s): %r",
                result.get("record_id"),
                _slot,
                result.get("confidence"),
                result.get(f"{_slot}_enriched"),
            )
            # No flag: the input slot was blank and the output slot is
            # blank. Nothing was dropped and nothing is uncertain — the
            # record simply has no unit there, which is not a defect.
            # Recorded as a write, not a transform: dropping the value is
            # a decision about the field, and the log is what shows a
            # reviewer that Tier 3 offered one and the rule refused it.
            _write(
                result,
                f"{_slot}_enriched",
                None,
                deterministic_evidence(
                    "item6c:tier3-guess-dropped",
                    producer="finalise",
                    tier=3,
                    evidence_ref={
                        "dropped": result.get(f"{_slot}_enriched"),
                        "confidence": result.get("confidence"),
                    },
                ),
            )

    # Normalise Name 1 when it was passed through uncanonicalised (a ROR miss
    # left the raw source value — often ALL-CAPS and abbreviated, e.g. "LARGO
    # MEDICAL CTR", "UNIVERSTIY OF FLORIDA"). Title-case + expand abbreviations
    # so passthrough rows are consistent with ROR-matched ones. ROR / LLM
    # canonical names are never ALL-CAPS, so for those we only run the (no-op
    # on mixed-case) title-case as a safety net and never touch their wording.
    name1_val = result.get("name1_enriched")
    # NOT skipped for a settled name, unlike the suffix rule above. §3 groups
    # casing with the transforms that overrule an authority, but the two are
    # not the same operation: `smart_title_case` fires only on an ALL-CAPS
    # value, and an ALL-CAPS value is precisely what GLEIF publishes as a
    # legal name ("BAYER AG"). Skipping it there would ship the registry's
    # shouting rather than protect its spelling. What §3 is really about —
    # not GUESSING a shape for a token — is fixed inside `_case_segment`,
    # where an unknown short token now keeps the case it arrived with.
    if name1_val:
        if result.get("source") == "passthrough":
            result.transform(
                "name1_enriched",
                clean_passthrough_org_name(name1_val),
                rule_id="rule7:passthrough-org-name-cleanup",
            )
        else:
            result.transform(
                "name1_enriched",
                smart_title_case(name1_val) or name1_val,
                rule_id="rule7:smart-title-case",
            )

    # UC 6, restated on the way out. Preprocessing normalises every
    # accounts-payable reference to `AP_CANONICAL`, and the two passes below
    # are the ones that would put a suffix back if any lane between here and
    # there had reintroduced one: `expand_abbreviations` turns a restored
    # "Dept" into "Department", and UC 5 turns "Accounts Payable Department"
    # into "Department of Accounts Payable". Neither is a spelling of the desk
    # — the desk is called "Accounts Payable" — so the invariant is asserted
    # here, ahead of both, rather than left to hold by luck along the path.
    # The one shape held back is UC 6's own exception: a field that is an
    # organisation AND a desk ("McLaren HealthCare Corp/Acct Pay"). UC 6 gives
    # the desk its own slot when one is free and otherwise leaves the field
    # alone deliberately — replacing it here would throw the customer away and
    # leave the record with no name to enrich.
    for field in DEPT_ENRICHED_FIELDS:
        val = result.get(field)
        if not val or _is_ap_canonical(val) or not is_ap_reference(val):
            continue
        if split_ap_suffix(val) or trailing_ap_phrase(val):
            continue
        result.transform(
            field,
            AP_CANONICAL,
            rule_id="uc6:accounts-payable-normalised",
        )

    # Expand organisational abbreviations in the OUTPUT name fields. Before
    # Fix 4 `expand_abbreviations` only ever reached an output name via
    # `clean_passthrough_org_name` (name1, and only when source ==
    # "passthrough") and via `canonicalise_unit_name` (name2..N, and only when
    # the value is a "<Unit> of X" construction), so "FL State Univ" and
    # "Cardinal Research GRP" shipped verbatim from every other path.
    #
    # This is the GLOBAL map only. The ROR-local `_INSTITUTION_ACRONYMS` /
    # `_US_STATE_ABBREVS` maps stay where they are — they exist to improve ROR
    # resolution and must never touch an output name or a search term.
    #
    # A name written from a registry is skipped: ROR and GLEIF are the
    # authority on their own spelling, and re-processing a verified official
    # name could only corrupt it.
    registry_named = result.get("_registry_name_fields") or set()
    for field in NAME_SLOTS:
        if field in registry_named:
            continue
        val = result.get(f"{field}_enriched")
        if val:
            result.transform(
                f"{field}_enriched",
                expand_abbreviations(val) or val,
                rule_id="fix4:expand-abbreviations",
            )

    # A name that is STILL only an acronym once every lane has run. A registry
    # hit spells it out on the way in (`_preferred_registry_variant` no longer
    # keeps ROR's "MIT"); this is the backstop for a record no registry
    # matched, and it expands only from `PARENT_ORG_ACRONYMS`, the one list
    # that asserts an official full name. An acronym with no known expansion
    # is left as written — guessing one is how a record gets renamed to a
    # different organisation. Registry-owned fields are skipped for the same
    # reason as above: there the registry itself displays the acronym.
    for field in NAME_SLOTS:
        if field in registry_named:
            continue
        val = result.get(f"{field}_enriched")
        letters = _acronym_token(val.strip()) if val and len(val.split()) == 1 else None
        full = PARENT_ORG_ACRONYMS.get(letters) if letters else None
        if full:
            result.transform(
                f"{field}_enriched",
                full,
                rule_id="acronym:expand-bare-acronym",
            )

    # Guarantee the short legal form on the final output regardless of source
    # (input passthrough, ROR, GLEIF, or LLM): "… Aktiengesellschaft" → "… AG",
    # "… Incorporated" → "… Inc". Preprocess (UC 17) already does this on the
    # input; this backstops any long form a downstream tier introduces.
    protected = _protected_name_fields(result)
    for field in ENRICHED_NAME_FIELDS:
        if field in protected:
            # §3. "Genzyme Corporation" is how the company writes its name and
            # how the registry records it; rewriting it to "Genzyme Corp"
            # afterwards is a house style overruling the source that was just
            # accepted as the authority. The backstop below still applies to
            # every field no authority settled.
            continue
        val = result.get(field)
        if val:
            result.transform(
                field,
                collapse_legal_suffix(val),
                rule_id="uc17:collapse-legal-suffix",
            )
    return _names_from_street


def _canonicalise_dept_units(_names_from_street, result: dict[str, Any]):
    """Canonicalise academic unit names on the department slots."""
    # Canonicalise academic unit names on the department slots only. name1
    # (the institution) is never a "Department of X", so we leave
    # it alone. This collapses "Chemistry Department",
    # "Dept of Chemistry", "Department of Chemistry" all to
    # "Department of Chemistry".
    # UC 5 scope: never canonicalise granular units (lab/group/
    # centre/facility) — leave them verbatim.
    # A street-sourced slot is canonicalised even when the value is granular.
    # UC 5 leaves a granular unit verbatim so the pipeline never rewords a
    # department someone typed into the name block — but nobody typed this one
    # there. It carries the address line's wording and casing ("Center For Def
    # Scnce Studies"), and shipping that verbatim is not respecting an input,
    # it is exporting an address line as a name.
    # An admin desk has no canonical form to reach for. "Accounts Payable Dept"
    # IS the name of that desk, so "Department of Accounts Payable" is not the
    # official spelling of anything — it is one the pipeline invented. The
    # granularity guard does not catch it (a desk is not a lab), so ask the
    # predicate the other three callers ask: §0 of search_terms, Tier 2 and
    # flags all decline to look for a canonical form here, and this, the fourth
    # caller, is the one that WRITES.
    # A value an AUTHORITY wrote is not a draft to be reworded. UC 5's
    # reorder exists to canonicalise the RECORD's own text — that is the rule
    # `test_name_from_street_canonical` states: a value the routers lifted out
    # of a street is the pipeline's own and is canonicalised, "and a value
    # that was supplied in the name block, or that a tier has since answered
    # for, is left alone". The street half was implemented; this half was not,
    # because before Phase 5 a tier rarely answered for a dept slot.
    #
    # 13034224: Tier 2 answered "GD" with "Geologic Division" — the correct
    # USGS unit — and the reorder turned it into "Division of Geologic",
    # which is not a name anyone writes. The reorder cannot tell a subject
    # noun ("Chemistry Department") from an adjective ("Geologic Division"),
    # and it does not have to: it should not be reading a tier's answer at
    # all.
    #
    # `RESOLVED_ORIGINS` is the same set Phase 5's eligibility test uses to
    # tell an answered slot from a moved one — one definition, both directions.
    _origins = result.get("_slot_origin") or {}
    for field in DEPT_ENRICHED_FIELDS:
        val = result.get(field)
        slot = field[: -len("_enriched")]
        if _origins.get(slot) in dept_block.RESOLVED_ORIGINS:
            continue
        if (
            val
            and not has_no_canonical_form(val, result)
            and (slot in _names_from_street or not is_granular_unit(val))
        ):
            canonical = canonicalise_unit_name(val)
            if canonical and canonical != val:
                result.transform(
                    field,
                    canonical,
                    rule_id="uc5:canonicalise-unit-name",
                )


def _pass_through_inputs(result: dict[str, Any]):
    """Pass through what no tier wrote: the building, department slots and the care-of, contact, email and street fields."""
    # A named building lifted out of a name field (see preprocess) fills the
    # Building output only when the address stage did not already extract one
    # from the street fields.
    pp_building = result.pop("_pp_building", None)
    if pp_building and not result.get("building"):
        result["building"] = pp_building

    preprocess_cleared = result.get("_preprocess_cleared") or set()

    # UC 0 — the block the pipeline actually ran on. On a merged record the
    # input block no longer maps slot-for-slot onto the output: Name 2's
    # fragment is part of Name 1's value now, and the slots below it moved up
    # when the block was packed. Restoring `name2_original` here would put the
    # fragment back and ship it twice, so the merged block is what a merged
    # record passes through. Empty for every record that arrived intact.
    merged_names = (result.get("_uc0_merged") or {}).get("names") or {}

    # Passthrough: if no tier enriched a department slot but the record had
    # one, retain the original value — UNLESS preprocessing deliberately
    # cleared the field (e.g. extracted an email, address, contact
    # name). Enrichment must never silently drop user-supplied fields
    # but must also respect preprocessing's decision to empty a field.
    for field in DEPT_SLOTS:
        if result.get(f"{field}_enriched") is None and field not in preprocess_cleared:
            orig = merged_names.get(field) if merged_names else result.get(f"{field}_original")
            if orig and str(orig).strip():
                # The input value IS the producer here. Attributing it to the
                # record itself is what separates "nothing found it, so the
                # supplied value stands" from "a tier confirmed it".
                _write(
                    result,
                    f"{field}_enriched",
                    str(orig).strip(),
                    deterministic_evidence(
                        "passthrough:input-retained",
                        producer="input",
                        evidence_ref={
                            "input_field": (
                                f"{field}:merged" if merged_names else f"{field}_original"
                            ),
                        },
                    ),
                )

    # Passthrough for care_of / contact / email / street fields: any
    # field that preprocessing / tiers did not touch retains its
    # original value in the enriched slot. This means "enriched"
    # always reflects the final state after the pipeline runs, not
    # only what changed.
    for base in (
        "care_of",
        "contact",
        "email",
        "street1",
        "street2",
        "street3",
        "street4",
        "street5",
    ):
        if result.get(f"{base}_enriched") is None:
            orig = result.get(f"{base}_original")
            if orig and str(orig).strip():
                result[f"{base}_enriched"] = str(orig).strip()


def _clear_addresses_from_names(result: dict[str, Any]):
    """Address-in-name safety net: a street address still sitting in a name slot."""
    # Address-in-name safety net. By this point a street address can still
    # be sitting in a name field: a tier wrote one into a department slot AFTER
    # preprocessing's UC 9 ran, or the passthrough above restored an
    # address-bearing original. The address stage handles the common case,
    # but it runs before this passthrough — so re-check the FINAL name
    # values here and pull any embedded street address into the first empty
    # street output slot. name1 (the institution) is never touched. Only
    # rewrite a name field when every fragment finds a slot, so a record
    # with all street slots full never silently drops part of an address.
    _street_out = (
        "street_cleaned",
        "street_2_cleaned",
        "street_3_cleaned",
        "street_4_cleaned",
        "street_5_cleaned",
    )
    for _nf in DEPT_ENRICHED_FIELDS:
        _nval = result.get(_nf)
        if not (_nval and str(_nval).strip()):
            continue
        # A value that is purely address sub-locations ("Wing C", "Annex D
        # Pod 2", "Floor 3 Room 12") is moved verbatim as one unit — these
        # are not street addresses, so extract_addresses misses them. Mirror
        # preprocessing: location fragment first, then embedded addresses.
        _frag = location_fragment(str(_nval))
        if _frag:
            _slot = next((s for s in _street_out if not result.get(s)), None)
            if _slot is not None:
                result[_slot] = normalise_street_value(_frag) or _frag
                _write(
                    result,
                    _nf,
                    None,
                    deterministic_evidence(
                        "uc9:location-fragment-moved-to-street",
                        producer="finalise",
                        evidence_ref={"moved": _frag, "into": _slot},
                    ),
                )
            continue
        _addrs, _cleaned = extract_addresses(str(_nval))
        if not _addrs:
            continue
        _placed_all = True
        for _addr in _addrs:
            _slot = next((s for s in _street_out if not result.get(s)), None)
            if _slot is None:
                _placed_all = False
                break
            result[_slot] = normalise_street_value(_addr) or _addr
        if _placed_all:
            _write(
                result,
                _nf,
                _cleaned or None,
                deterministic_evidence(
                    "uc9:address-in-name-extracted",
                    producer="finalise",
                    evidence_ref={"addresses": list(_addrs)},
                ),
            )


def _restore_dba_names(result: dict[str, Any]):
    """UC 11 safety net: the DBA payload and the rewritten DBA variants."""
    # UC 11 safety net: if preprocessing rewrote a DBA variant in a name
    # field, the preprocessed value IS the canonical form. Restore it
    # over anything a downstream tier (company_canonical, tier2_canonical,
    # tier3) wrote — those LLMs treat DBA as noise and strip it, but the
    # marker is user intent (legal name vs. trading name).
    dba_values = result.get("_dba_values") or {}
    # The payload is the record's own statement of its trading name, so it is
    # an operating name — the field that exists to hold exactly that. It fills
    # only the empty case: the Wikidata label and the page corroborator's
    # `stated` name are WITNESSES, and a witness outranks a self-declaration.
    #
    # `input:verified+dba` rather than `input:low`: a DBA line is not an
    # unresolved guess the pipeline left alone, it is a first-party assertion
    # the record makes on purpose, and the marker is the warrant. Scheme B has
    # no witness-less `verified` outside the registries (hard rule 2), which is
    # correct — so the marker is named as the witness it is.
    if not (result.get("operating_name") or "").strip():
        for _slot, _marked in dba_values.items():
            _payload = dba_payload(_marked)
            if not _payload:
                continue
            result["operating_name"] = smart_title_case(_payload) or _payload
            result["operating_name_provenance"] = "input:verified+dba"
            result["_src_name_input_dba"] = result["operating_name"]
            logger.info(
                {
                    "record_id": result.get("record_id"),
                    "step": "operating_name_from_dba",
                    "slot": _slot,
                    "marked_value": _marked,
                    "operating_name": result["operating_name"],
                }
            )
            break

    for base, preprocessed in dba_values.items():
        if preprocessed and result.get(f"{base}_enriched") != preprocessed:
            _write(
                result,
                f"{base}_enriched",
                preprocessed,
                deterministic_evidence(
                    "uc11:dba-marker-is-user-intent",
                    producer="preprocess",
                    evidence_ref={"overrode": result.get(f"{base}_enriched")},
                ),
            )


def _drop_brackets_and_absorbed_slots(result: dict[str, Any]):
    """Bracketed spans out of every output name, and slots whose text the slot above absorbed."""
    # Bracketed spans dropped from every OUTPUT name field — the same rule
    # preprocessing (UC 12) applies to the input, backstopping every value a
    # tier introduced after that ran. This is where "3M (Detroit)" and
    # "3M Corporate (Saint Paul)" are caught: ROR and GLEIF append a
    # disambiguating city or country to distinguish same-named records, and
    # that suffix is an artefact of THEIR keyspace, not part of the
    # organisation's name.
    #
    # A registry-owned name is NOT skipped here, unlike the abbreviation and
    # casing passes. Those defer to ROR/GLEIF on spelling; this rule removes a
    # span that is not spelling at all, and the registries are exactly the
    # source that adds it.
    for field in ENRICHED_NAME_FIELDS:
        val = result.get(field)
        if not val:
            continue
        stripped = strip_parentheticals(str(val))
        if stripped != val:
            result.transform(
                field,
                stripped,
                rule_id="uc12:strip-parentheticals",
            )

    # Post-tier dedup of the department slots. Preprocess already deduped, but
    # the tiers (especially the Tier 3 LLM) can set two department slots to the
    # same unit — or a near-duplicate/typo — AFTER that ran. Collapse
    # equivalent enriched name slots here (canonical + fuzzy match) and pack
    # the survivors leftward so a duplicate never reaches the output.

    # A slot whose SUPPLIED text has been absorbed by the slot above it was a
    # continuation of that value, not a unit of its own — whatever it was then
    # resolved to rests on a fragment. Texas A&M records state "ENGINEERING
    # Dept of Biomedical" in Name 2 and "Engineering" in Name 3: one unit
    # split across two columns. UC 0 asks the model whether that is an
    # overflow and it answered no, so the halves stayed apart, Name 2
    # canonicalised to "Department of Biomedical Engineering" — absorbing the
    # tail — and Name 3's leftover "Engineering" was independently resolved to
    # "College of Engineering", a real unit the record never named.
    #
    # Checked against the SUPPLIED value, and only once the slot above has
    # absorbed it: while Name 2 still reads "Department of Materials Science
    # and", its Name 3 "Engineering" is a genuine continuation and is kept.
    #
    # …and only while the slot still HOLDS what the record supplied. This is
    # the stale-incumbent family — the same defect the Foote package fixed by
    # making comparisons run against what the slot holds rather than what it
    # once held, and the same guard the Name 1 echo pass below already
    # carries. The test absorbs `_supplied`; the drop deletes `_val`; where
    # those are different values the rule has cleared something it never
    # compared. 13364434 is the worked example: UC 0 merged Name 1 and Name 2
    # and preprocessing moved the department into Name 3, so the slot's
    # supplied text is "Greenberg Lab" — absorbed by Name 2's "Greenberg
    # Laboratory" — while the slot itself holds "Department of Biological
    # Sciences", a real department that the absorb then deleted.
    #
    # So the drop needs one of two things to be true: what the slot HOLDS is
    # itself accounted for by the slot above (the duplicate case, and the
    # honest reading of "this slot adds nothing"), or the slot still holds the
    # supplied value and THAT was absorbed (the continuation case the rule was
    # written for).
    for _i, _f in enumerate(DEPT_ENRICHED_FIELDS):
        if _i == 0:
            continue
        _above = result.get(DEPT_ENRICHED_FIELDS[_i - 1])
        _val = result.get(_f)
        _supplied = _slot_input_value(result, _f.replace("_enriched", ""))
        if not (_above and _val and _supplied):
            continue
        _still_supplied = is_pure_repair(str(_supplied), str(_val))
        if introduces_nothing_new(str(_above), str(_val)) or (
            _still_supplied and introduces_nothing_new(str(_above), str(_supplied))
        ):
            logger.info(
                {
                    "record_id": result.get("record_id"),
                    "step": f"{_f}_continuation_absorbed",
                    "supplied": _supplied,
                    "absorbed_by": _above,
                    "dropped": _val,
                    "still_holds_supplied": _still_supplied,
                }
            )
            result.transform(
                _f,
                None,
                rule_id="dept-slot-continuation:absorbed",
            )


def _clear_noise_dept_slots(result: dict[str, Any]):
    """Clear department slots that name no organisational thing (section 3)."""
    # A department slot that names no organisational thing is cleared (§3).
    # Placed here rather than in `_name_post_checks`: a slot the record KEPT
    # is populated by the passthrough above, so at the earlier point the
    # residue this catches is not yet in the field to be caught.
    # A department slot that only repeats Name 1 names nothing new — the same
    # organisation written twice, most often as its acronym ("Palo Alto
    # Veterans Institute for Research" / "PAVIR").
    _n1 = result.get("name1_enriched")
    if _n1:
        for _slot in DEPT_SLOTS:
            _val = result.get(f"{_slot}_enriched")
            # Tested against the value the record SUPPLIED as well as the one
            # the slot now holds. `expand_abbreviations` runs before this and
            # rewrites the abbreviation that made the echo visible: LabCorp's
            # Name 2 arrives as "LAB" — plainly a fragment of Name 1 — and by
            # the time this rule sees it, it reads "Laboratory", which is not
            # a fragment of anything and ships as though it were a department.
            # …but only while the slot still HOLDS what the record supplied.
            # On a merged record the original Name 2 was absorbed into Name 1
            # and the slot was refilled with something else entirely — the
            # supplied "National Security, LLC" echoes Name 1, the slot now
            # holds "Department of Chemistry", and testing one to drop the
            # other deletes a real department.
            _supplied = _slot_input_value(result, _slot)
            _same_value = bool(_supplied) and is_pure_repair(_supplied, _val)
            if _val and (
                _echoes_name1(_val, _n1) or (_same_value and _echoes_name1(_supplied, _n1))
            ):
                logger.info(
                    {
                        "record_id": result.get("record_id"),
                        "step": f"{_slot}_equals_name1_dropped",
                        "value": _val,
                    }
                )
                result.transform(
                    f"{_slot}_enriched",
                    None,
                    rule_id="dept-slot-echoes-name1:dropped",
                )

    _city, _region = result.get("city"), result.get("region")
    for _slot in DEPT_SLOTS:
        _value = result.get(f"{_slot}_enriched")
        _why = _slot_is_noise(
            _value,
            _city,
            _region,
            captured_email=bool(result.get("email_enriched") or result.get("email")),
        )
        if not _why:
            continue
        logger.info(
            {
                "record_id": result.get("record_id"),
                "step": f"{_slot}_noise_cleared",
                "value": _value,
                "reason": _why,
            }
        )
        result.transform(
            f"{_slot}_enriched",
            None,
            rule_id="name-post-check:slot-names-nothing",
        )


def _settle_dept_block(result: dict[str, Any]):
    """Phase 3: the department block's single authority."""
    # ── Phase 3 — the department block's single authority ────────────────
    #
    # `dept_block.normalise` runs after the LAST pass that moves name content
    # — which is the pass directly above, not the unit ordering further up.
    # Placed after the ordering it was inert: `dept-slot-echoes-name1:dropped`
    # and `name-post-check:slot-names-nothing` clear a slot BELOW that point,
    # so the authority saw a well-formed block, returned it unchanged, and the
    # hole was punched afterwards. It never logged once on 299 records.
    #
    # Here it sees what the record will actually ship. On a block the earlier
    # passes already settled it still finds nothing to do — that is what the
    # parity harness asserts — and where one of the two clearing passes has
    # opened a hole, it closes it. A hole is not "this record has no primary
    # unit": Name 2 empty above a populated Name 3 is a dropped slot nothing
    # re-packed, and a consumer cannot tell those apart.
    #
    # A transform, not a write: the authority decides which slot a value sits
    # in and whether the block still holds two copies of one unit. It never
    # decides what a value SAYS, so attribution stays with whatever produced
    # it, and the origin travels with the value.
    _origins_by_slot = result.get("_slot_origin") or {}
    _block = [result.get(f) for f in DEPT_ENRICHED_FIELDS]
    _block_origins = [
        _origins_by_slot.get(f[: -len("_enriched")], dept_block.ORIGIN_INPUT)
        for f in DEPT_ENRICHED_FIELDS
    ]
    _settled, _settled_origins, _block_log = dept_block.normalise(
        _block,
        _block_origins,
        result,
    )
    if _block_log:
        logger.info(
            {
                "record_id": result.get("record_id"),
                "step": "dept_block_normalised",
                "before": _block,
                "after": _settled,
                "log": _block_log,
            }
        )
    for _i, _field in enumerate(DEPT_ENRICHED_FIELDS):
        if _settled[_i] == _block[_i]:
            continue
        _write(
            result,
            _field,
            _settled[_i],
            deterministic_evidence(
                "dept-block:normalise",
                producer="finalise",
                evidence_ref={"replaced": _block[_i]},
                kind="transform",
            ),
        )
    if _slot_origin_map := result.get("_slot_origin"):
        # The origins the authority moved with the values it moved.
        for _i, _field in enumerate(DEPT_ENRICHED_FIELDS):
            _slot = _field[: -len("_enriched")]
            if _settled[_i] is not None:
                _slot_origin_map[_slot] = _settled_origins[_i]
            else:
                _slot_origin_map.pop(_slot, None)


def _standardise_names(result: dict[str, Any]):
    """Standardise shipped name punctuation and record the facts the flag layer needs about a changed name."""
    # Standardisation: a shipped name carries no punctuation except "&" and
    # the apostrophe. Every name slot, whoever wrote it — a registry, the
    # model, or the record itself on a row left as it arrived. Placed after
    # the last pass that moves or rewrites name content and before the changed
    # flags, so those flags, the review flags and the search terms all read
    # the value that ships.
    for _slot in NAME_SLOTS:
        _val = result.get(f"{_slot}_enriched")
        if not _val:
            continue
        _plain = strip_name_punctuation(_val)
        if _plain != _val:
            result.transform(
                f"{_slot}_enriched",
                _plain,
                rule_id="std:name-punctuation-removed",
            )

    # Compute all changed flags (see `_field_changed`).
    for f in (
        *NAME_SLOTS,
        "care_of",
        "contact",
        "email",
        "street1",
        "street2",
        "street3",
        "street4",
        "street5",
    ):
        result[f"{f}_changed"] = _field_changed(result, f)

    # §1f — the two facts the flag layer needs about a CHANGED name, recorded
    # where the change is settled rather than re-derived inside the flag rules.
    #
    # `_ev_pure_repair`: the rewrite only expanded, completed or corrected the
    # record's own text. `_ev_name_was`: what the record arrived with, so a
    # flag can name it. Both are transient and never ship as columns.
    # Compared BLOCK against BLOCK, not slot against slot. Where a name
    # overflowed its column, UC 0 merges the halves and the repack lays the
    # result out again, so a slot's "original" and its "enriched" value are
    # not two versions of one string — they are two different cuts of the
    # block. Judged per slot, "Exxonmobil Research & Engineering" + "Co"
    # against "ExxonMobil Research and Engineering Company" makes "Company"
    # look invented, and a record whose only change was `&`->`and` and an
    # expanded `Co` shipped flagged as an unverified inference. Joined, the
    # question is the one that was actually asked: does the block say
    # anything the record did not?
    def _block(kind: str) -> str:
        return " ".join(
            str(result.get(f"{slot}_{kind}") or "").strip()
            for slot in NAME_SLOTS
            if str(result.get(f"{slot}_{kind}") or "").strip()
        )

    block_is_repair = introduces_nothing_new(
        _block("original"),
        _block("enriched"),
    )

    pure_repair: set[str] = set()
    name_was: dict[str, str] = {}
    for slot in NAME_SLOTS:
        if not result.get(f"{slot}_changed"):
            continue
        orig = result.get(f"{slot}_original")
        enr = result.get(f"{slot}_enriched")
        if orig:
            name_was[slot] = str(orig)
        if block_is_repair or is_pure_repair(orig, enr):
            pure_repair.add(slot)
    result["_ev_pure_repair"] = pure_repair
    result["_ev_name_was"] = name_was


def _apply_identity_gates(result: dict[str, Any]):
    """Domain fallback, Name 1's unchanged state, the cross-source and region gates, the department domain and the unverified domain."""
    # Domain fallback: if ROR didn't supply a domain but a successful
    # tier produced a source_url, offer its host as a candidate. Tier 2A's
    # URLs are on-domain by construction (the contact's faculty page);
    # Tier 2B's may not be — an investor-relations or admissions sub-site is
    # not the organisation's domain — so the candidate goes through the same
    # ownership guard as every other write path.
    if not result.get("domain") and result.get("source_url"):
        _apply_domain(
            result,
            result["source_url"],
            serp_title=result.get("_source_title"),
            serp_h1=result.get("_source_h1"),
            serp_url=result.get("source_url"),
        )

    # Fix 2 — which of the three unchanged states Name 1 is in, decided once,
    # from the settled record. Must run AFTER the domain fallback above (the
    # accepted domain is one of the two corroborating evidence classes) and
    # BEFORE compute_flags, which is the thing it feeds.
    _resolve_unchanged_name1(result)

    # ── Fix D — the cross-source consistency gate ─────────────────────────
    # Before the flag decision, because the flag has to describe what this
    # did; before the search-term derivation, because Fix D(3) requires the
    # terms to come from the identity that SURVIVED rather than from a
    # registry entity that lost. After everything that can write an identity,
    # including the Stage 5 retry and the page read.
    #
    # No record ships two contradictory identities. See
    # enrichment/output/consistency.py.
    # The same threshold GLEIF's own name-verification guard uses, read the
    # way `tier1_ror` reads ROR_CONFIDENCE_THRESHOLD — `finalise` is a module
    # function with no Settings in hand, and a NEW threshold for this
    # comparison is exactly what the fix forbids.
    apply_cross_source_gate(
        result,
        float(os.getenv("LEI_NAME_MATCH_THRESHOLD", "88")),
    )
    _refuse_region_contradicted_registry_match(
        result,
        apply_registry_location_check(result),
    )

    # A "department domain" that reduces to the organisation's own domain is
    # not a department domain. `canonicalise_host` below strips the path, so a
    # stage-2b winner hosted on the base itself
    # ("boston.gov/departments/city-clerk") would ship as "https://boston.gov"
    # — a verbatim copy of the Domain column, naming the institution a second
    # time and the unit not at all. Every other probe stage already refuses a
    # base host (`_host_of` returns None for it); this makes stage 2b agree at
    # the emit point, and also catches the §5e case where the resolved probe
    # base is a subdomain and so never equalled `domain` inside the probe.
    #
    # Placed BEFORE compute_flags and derive_search_terms, the two readers that
    # would otherwise act on the duplicate: the value corroborates name2 out of
    # `unverified-inference` (flags §corroborated) purely by being non-null,
    # and `_dept_domain_to_search_term` would derive search_term_2 from the
    # institution host ("nasa" for Space Biosciences Research).
    #
    # §5i generalises that: the organisation's own domain is only the most
    # visible way for the surviving host to name the unit not at all. A
    # repository (`digitalcommons.usf.edu`), a course catalogue
    # (`catalog.smu.edu`), a library guide (`libguides.csun.edu`), an awards
    # page (`facultyhonors.umich.edu`), a parent brand's homepage
    # (`massgeneralbrigham.org`) and a third-party directory
    # (`bigfuture.collegeboard.org`) all host a page that genuinely describes
    # the unit — which is what verified them — and all of them ship a host
    # that names a service, a parent or a publisher instead. The test is the
    # one the scored stages already apply to a host, applied once more where
    # every route has to pass: what ships must name the unit.
    _dept_raw = (result.get("department_domain") or "").strip()
    if _dept_raw:
        _dept_host = canonicalise_host(_dept_raw)
        _org_domain = (result.get("domain") or "").strip().lower()
        _needles = _dept_needles(
            (result.get("name2_enriched") or "").strip()
            or (result.get("name2_original") or "").strip()
        )
        if not _dept_host or _dept_host == _org_domain:
            logger.info(
                "[%s] department_domain dropped: %r reduces to the organisation domain %r",
                result.get("record_id"),
                _dept_raw,
                result.get("domain"),
            )
            result["department_domain"] = None
        elif not _dept_host_is_admissible(
            _dept_host,
            _org_domain,
            _org_domain,
            _needles,
        ):
            logger.info(
                "[%s] department_domain dropped (§5i): %r names no unit — name2=%r needles=%s",
                result.get("record_id"),
                _dept_host,
                result.get("name2_enriched"),
                sorted(_needles),
            )
            result["department_domain"] = None

    # The candidate the ownership guard declined goes in the column. Runs
    # immediately before the flag decision and after everything that can
    # change a domain, so it sees the record's final answer and cannot
    # pre-empt a better one.
    _ship_unverified_domain(result)

    # A refused Name 1 that only completes the supplied one is written after
    # all (Sol resolver). After the region refusal above, which is the last
    # thing that can add a suggestion, and before the flag decision, which
    # has to describe the name the record ships.
    _promote_completed_name(result)


def _shape_output(result: dict[str, Any], start: float):
    """The suggested name, search terms, department URL, classification, repacking, casing, admissibility and the provenance projections."""
    # ── Suggested Name — steward-facing, never a written value ────────────
    #
    # One suggestion per record, elected from the proposals the pipeline
    # REFUSED. Populated only where the record is flagged, because that is the
    # row a steward opens; an unflagged row has nothing to confirm.
    #
    # Precedence is evidence weight: a registry refused a name it had matched,
    # the web lanes refused one they had read, a model refused one it recalled.
    # Ties break on collection order, so the election is deterministic.
    #
    # These two columns are NOT values. They carry no provenance, are never
    # read by dedup, batch consensus, the search terms or any downstream rule,
    # and nothing in the pipeline consumes them — they exist so that a steward
    # confirming a flagged row is handed what was refused instead of
    # researching it again.
    if result.get("flag_for_review"):
        _shipped = " ".join(str(result.get("name1_enriched") or "").split()).casefold()
        _elected = next(
            (
                s
                for s in sorted(
                    (result.get("_ev_suggestions") or ()),
                    key=lambda s: (s["rank"], s["seq"]),
                )
                if " ".join(str(s["value"]).split()).casefold() != _shipped
            ),
            None,
        )
        if _elected:
            result["suggested_name"] = _elected["value"]
            # Which name line the suggestion is for comes first: a refused
            # proposal can be about Name 1 or about a department line, and a
            # steward has to know which one to apply it to.
            _slot = re.fullmatch(r"name([1-5])", str(_elected.get("field") or ""))
            _line = f"Name {_slot.group(1)}" if _slot else str(_elected.get("field") or "Name 1")
            result["suggestion_source"] = (
                f"{_line}: {_elected['lane']}, refused: {_elected['reason']}"
            )
    result.pop("_ev_suggestions", None)

    # Compact search handles for downstream consumers. Runs here, near the end
    # of finalise, so the derivation sees ONLY settled post-enrichment values:
    # every name slot has been canonicalised, deduped and passed through, the
    # domain fallback above has run, and the department probe has written
    # department_domain (see _probe_department_url — it doesn't share
    # source_url with the tiers). Nothing pre-enrichment feeds either term.
    result["search_term_1"], result["search_term_2"] = derive_search_terms(result)

    # Emit department_domain as a full URL rather than a bare host. Done AFTER
    # derive_search_terms, which needs the host form.
    #
    # The host is canonicalised first (path, query, fragment and trailing slash
    # dropped): a stage-2b path winner would otherwise ship a deep link such as
    # medschool.umich.edu/departments/radiation-oncology. Subdomains are NOT
    # collapsed — a department domain legitimately IS a subdomain
    # (chemistry.stanford.edu, be.mit.edu), and collapsing would destroy the
    # Tier 2B output.
    dept_dom = (result.get("department_domain") or "").strip()
    if dept_dom:
        dept_host = canonicalise_host(dept_dom)
        result["department_domain"] = f"https://{dept_host}" if dept_host else None

    # Single classification authority — every tier before this point wrote
    # `routing_type`, never `record_type`.
    _classify_record(result)

    # UC 0, second half. Last of the rules that move name content, and after
    # every rule that reads a name as a whole. No-ops on a record whose block
    # was not merged, which is every record that arrived intact.
    _repack_merged_name_block(result)

    # Output casing, last. It runs AFTER the changed flags, the classifier and
    # the search-term derivation, so those three see exactly the values they
    # saw before this rule existed: casing decides nothing and flags nothing.
    # It runs BEFORE `_registry_name_fields` is stripped below, because that is
    # what tells it which names came from a registry and must not be re-cased.
    normalise_output_fields(result)

    # ── The admissibility gate (Fix 10, Step 5) ──────────────────────────
    # Last, because it has to see every write. Every non-null scoped field
    # must carry at least one provenance event; one that does not is
    # inadmissible and its value is reverted to the input value and flagged.
    # The record is NOT failed — shipping the original input is strictly
    # better than failing the batch, and strictly better than shipping a value
    # nothing is on record as having produced.
    reverted = enforce_admissibility(result)
    if reverted:
        _raise_unattributed_flag(result, reverted)

    # Two projections of one log. The events array is the record; the six
    # derived scalars are regenerated from it here and never maintained
    # separately, so they cannot drift from what the events say.
    result["provenance"] = result.provenance.as_dicts()
    result["provenance_rejected"] = result.provenance.rejections_as_dicts()
    result["provenance_rejected_omitted"] = dict(
        result.provenance.rejections_omitted,
    )
    result.update(_scoped_scalars(result))

    # ── The grammar assertion (Provenance Scheme B) ──────────────────────
    # Every provenance string this record ships must parse, and must satisfy
    # hard rules 1-2 (`llm` never reaches `verified`; a witness-less
    # `verified` is a registry's alone). An invalid string is raised, not
    # logged: a provenance column that does not parse is worse than an empty
    # one, because a consumer reads it as an attribution. `operating_name`
    # is in scope even though it is not one of the six write-locked fields —
    # the grammar is a property of the COLUMN, not of the write path.
    validate_provenance_strings(result.get(column) for column in PROVENANCE_COLUMNS)

    result["duration_ms"] = int((time.monotonic() - start) * 1000)


def _drop_transient_keys(result: dict[str, Any]):
    """Strip transient non-schema keys before pydantic validation."""
    # Strip transient non-schema keys before pydantic validation.
    result.pop("_preprocess_cleared", None)
    result.pop("_preprocess_populated", None)
    result.pop("_names_from_street", None)
    result.pop("_slot_origin", None)
    result.pop("_dba_values", None)
    result.pop("_pp_name1", None)
    result.pop("_uc0_merged", None)
    # One per department slot — set by _apply_tier3, read by finalise().
    for _slot in DEPT_SLOTS:
        result.pop(f"_{_slot}_from_tier3", None)
    result.pop("_ror_acronym", None)
    result.pop("_dept_acronym", None)
    result.pop("_website_raw", None)
    result.pop("_source_title", None)
    result.pop("_source_h1", None)
    result.pop("_tier1_query_name", None)
    result.pop("_tier1_country_code", None)
    # Fix 2 / Fix 3 evidence, consumed by `_resolve_unchanged_name1` above.
    result.pop("_canonical_proposal", None)
    result.pop("_page_corroboration", None)
    # Wikidata lane evidence: the corroboration marker `_resolve_unchanged_name1`
    # read above, the matched QID, and the P856 the deferred domain check
    # already consumed (popped here too, for the paths that never reached it).
    result.pop("_wikidata_corroboration", None)
    result.pop("_wikidata_qid", None)
    result.pop("_wikidata_website", None)
    result.pop("_registry_name_fields", None)
    # Fix D — the per-source identity claims the gate above consumed.
    for _src_key in SOURCE_KEYS:
        result.pop(_src_key, None)
    # Registry-vs-record_type disagreement surfaced by a retry hit. Logged at
    # the point of conflict and deliberately left unreconciled — record_type
    # assignment is out of scope here.
    result.pop("_tier1_retry_type_conflict", None)
    result.pop("_ror_is_research", None)
    result.pop("_gleif_category", None)
    result.pop("_gleif_sub_category", None)
    result.pop("_gleif_legal_form_id", None)
    result.pop("_gleif_legal_form_other", None)
    # The liveness pair. Dropped here like the classification evidence above,
    # and for the same reason: `_check_liveness` has already read them by the
    # time `finalise` runs, and neither is part of the response.
    result.pop("_gleif_entity_status", None)
    result.pop("_gleif_registration_status", None)
