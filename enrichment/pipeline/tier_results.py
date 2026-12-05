"""Carrying registry and tier outcomes onto a record: rejections, GLEIF evidence, record type, child matches, Tier 2A and Tier 3."""

from __future__ import annotations

import logging
from typing import Any

from rapidfuzz import fuzz

from enrichment.names import dept_block, name_gate
from enrichment.names.classifier import TypeEvidence, classify
from enrichment.names.name_identity import UNDECIDABLE as VERDICT_UNDECIDABLE
from enrichment.names.name_identity import introduces_nothing_new
from enrichment.names.name_slots import DEPT_SLOTS, NAME_SLOTS
from enrichment.names.rules.dba import dba_payload
from enrichment.names.tier2_canonical import subject_preserved
from enrichment.names.tier3_llm import Tier3Result
from enrichment.names.units import complete_unit_construction
from enrichment.output.provenance import (
    FUZZY_RATIO,
    ROR_LOCAL,
    Evidence,
    deterministic_evidence,
    llm_evidence,
)
from enrichment.output.unchanged_state import enrichment_status_for as unchanged_status
from enrichment.output.unchanged_state import evidence_for as unchanged_evidence
from enrichment.output.unchanged_state import resolve as resolve_unchanged_name1
from enrichment.pipeline.domain_writes import _domain_evidence_name1
from enrichment.pipeline.record import (
    _comparison_incumbent,
    _same_value_folded,
    _settings_for,
    _slot_input_value,
    _write,
)
from enrichment.pipeline.registry_writes import REASON_REGISTRY_REGION_MISMATCH
from enrichment.pipeline.suggestions import _note_suggestion
from enrichment.prompts import TIER2A_PROMPT_VERSION, TIER3_PROMPT_VERSION
from enrichment.registries.registry_match import separator_fold_exact
from enrichment.web.search_terms import has_no_canonical_form
from enrichment.web.tier2a_contact import Tier2AResult

logger = logging.getLogger(__name__)

#: Registry guard name → the field the refused candidate would have written.
#: A refused ROR/GLEIF candidate would have supplied the identifier, the name
#: and the domain together, so the rejection is filed against the identity that
#: was declined rather than duplicated across all three.
_GUARD_FIELDS: dict[str, str] = {
    "ror_country": "ror_id",
    "distinctive_token": "ror_id",
    "identifier_token": "ror_id",
    "local_rescore": "ror_id",
    "gleif_country": "lei_id",
    "gleif_name_verification": "lei_id",
    "not_exact": "ror_id",
}


def _resolve_unchanged_name1(result: Any) -> None:
    """Decide Fix 2's unchanged-Name-1 state and make it visible.

    Two effects, both of them derived from one decision taken in
    :mod:`enrichment.output.unchanged_state`:

    * **Provenance.** A verified or confirmed record gets one further event on
      ``name1_enriched``, recording the value it already holds together with
      what allowed it to stand — so the derived scalar reads
      ``input:verified+web`` / ``input:provisional+llm`` instead of
      ``input:low``.
    * **Flagging.** ``_ev_low_conf_unchanged`` is set for ``name1`` iff the
      state is *unresolved*. This is the consistency fix: before it, whether an
      unchanged Name 1 was flagged depended on whether Tier 3 happened to run,
      which is why the chemspeed batch had five records with the same evidence
      class as flagged rows passing silently.

    Records whose Name 1 a tier rewrote are untouched — the three states do not
    describe them, and the per-slot marker Tier 3 leaves on Name 2..5 is not
    read here.
    """
    outcome = resolve_unchanged_name1(result)
    if outcome is None:
        return

    unchanged: set[str] = result.setdefault("_ev_low_conf_unchanged", set())
    if outcome.flagged:
        unchanged.add("name1")
    else:
        unchanged.discard("name1")
        evidence = unchanged_evidence(outcome, result["name1_enriched"])
        if evidence is not None:
            _write(result, "name1_enriched", result["name1_enriched"], evidence)

    # The status column is DATAshaper's severity input. A record Fix 2 declines
    # to flag must not still be asking for a manual review — or, as the first
    # run of this fix showed, reporting a process error because a new
    # short-circuit returned before any tier set the field.
    result["enrichment_status"] = unchanged_status(
        outcome,
        result.get("enrichment_status"),
    )
    result["unchanged_name1_state"] = outcome.state
    logger.info(
        {
            "record_id": result.get("record_id"),
            "step": "unchanged_name1_state",
            "state": outcome.state,
            "evidence": outcome.evidence,
            "evidence_ref": outcome.evidence_ref,
            "name1": result.get("name1_enriched"),
        }
    )


def _log_registry_rejections(
    result: Any,
    registry: str,
    res: dict[str, Any] | None,
) -> None:
    """Copy a registry client's guard rejections onto the record's log.

    Only guards — the ROR country guard, the distinctive- and identifier-token
    guards and GLEIF's name verification. Not the full candidate list from
    every lookup: that multiplies volume for little value, whereas a guard
    rejection is the pipeline refusing an answer it was confident about.
    Capped per field per record inside :meth:`ProvenanceLog.reject`, which
    keeps the count of anything beyond the cap.
    """
    if not res or not isinstance(res, dict):
        return
    for raw in res.get("guard_rejections") or ():
        guard = str(raw.get("guard"))
        field = _GUARD_FIELDS.get(guard, "ror_id")
        score = raw.get("score")
        result.reject(
            field,
            raw.get("candidate_name"),
            guard,
            reason=raw.get("detail"),
            evidence=Evidence(
                producer_chain=(registry,),
                tier=1,
                confidence_scale=(ROR_LOCAL if registry == "ror" else FUZZY_RATIO),
                confidence_value=score,
                evidence_ref={
                    "candidate_id": raw.get("candidate_id"),
                    "query": raw.get("query"),
                    "threshold": raw.get("threshold"),
                },
                rule_id=f"{registry}-guard:{guard}",
            ),
        )


def _record_gleif_evidence(result: dict[str, Any], lei_res: dict[str, Any]) -> None:
    """Carry GLEIF's entity metadata onto the record for classification.

    Transient (`_`-prefixed, dropped in finalise): the fields exist to let
    :func:`enrichment.names.classifier.classify` judge commercial status, and are not
    part of the response.
    """
    result["_gleif_category"] = lei_res.get("category")
    result["_gleif_sub_category"] = lei_res.get("sub_category")
    result["_gleif_legal_form_id"] = lei_res.get("legal_form_id")
    result["_gleif_legal_form_other"] = lei_res.get("legal_form_other")
    # The liveness pair, for `enrichment.web.liveness.gleif_verdict`. Carried on
    # the same transient convention and for the same reason as the fields
    # above: the values are already in the response the match was verified
    # against, so reading them costs nothing, and judging them here would put
    # a registry-semantics decision in a carrier function.
    result["_gleif_entity_status"] = lei_res.get("status")
    result["_gleif_registration_status"] = lei_res.get("registration_status")


def _classify_record(result: dict[str, Any]) -> None:
    """Decide ``record_type`` once, from ranked evidence. The ONLY place the
    field is written.

    Runs at the end of ``finalise`` so it sees every tier's evidence, including
    a name a later tier corrected and a registry id the Tier 1 re-lookup
    recovered. Everything before this point steers on ``routing_type``.
    """
    evidence = TypeEvidence(
        name1=_domain_evidence_name1(result),
        ror_is_research=result.get("_ror_is_research"),
        lei_id=result.get("lei_id"),
        gleif_category=result.get("_gleif_category"),
        gleif_legal_form_id=result.get("_gleif_legal_form_id"),
        gleif_legal_form_other=result.get("_gleif_legal_form_other"),
    )
    record_type, source = classify(evidence)
    # `record_type` is decided from RANKED evidence, not from a score: a ROR
    # research flag outranks a GLEIF category, which outranks a keyword. The
    # rule that fired is the attribution, and `record_type_source` names it.
    _write(
        result,
        "record_type",
        record_type,
        deterministic_evidence(
            f"classifier:{source}",
            producer="classifier",
            evidence_ref={
                "decided_by": source,
                "ror_is_research": result.get("_ror_is_research"),
                "lei_id": result.get("lei_id"),
                "gleif_category": result.get("_gleif_category"),
                "name1": evidence.name1,
            },
        ),
    )
    result["record_type_source"] = source
    routing = result.get("routing_type")
    # The record ran down a branch chosen from `routing`; where that disagrees
    # with the answer, tiers were gated on the wrong type (routed as a company,
    # so Tier 2B never ran, then finally classified research_institution). The
    # record is NOT re-run — the count just makes the size of it visible.
    result["routing_type_mismatch"] = bool(
        routing and routing != "unknown" and record_type != "unknown" and routing != record_type
    )
    if result["routing_type_mismatch"]:
        logger.info(
            {
                "record_id": result.get("record_id"),
                "step": "routing_type_mismatch",
                "routed_as": routing,
                "classified_as": record_type,
                "source": source,
            }
        )


_CHILD_MATCH_THRESHOLD = 70  # rapidfuzz token_sort_ratio minimum


def _match_child_locally(
    name2: str,
    children: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Match *name2* against the parent org's children list using rapidfuzz.

    Returns the best-matching child dict (with added ``score`` key) if the
    score meets the threshold, otherwise None.  This avoids a second ROR API
    call for child matching.
    """
    if not children or not name2.strip():
        return None

    name2_lower = name2.strip().lower()
    best: dict[str, Any] | None = None
    best_score = 0.0

    for child in children:
        child_name = child.get("name", "")
        ratio = fuzz.token_sort_ratio(name2_lower, child_name.lower())
        if ratio > best_score:
            best_score = ratio
            best = child

    if best and best_score >= _CHILD_MATCH_THRESHOLD:
        return {**best, "score": best_score}
    return None


#: A registry match into a DEPT slot that nothing tied to this record.
REASON_REGISTRY_UNANCHORED = "registry_unanchored"


#: Verdicts from the registry clients' own locality comparator that count as
#: the registry contradicting the record about where the unit is.
_CONTRADICTED_LOCATION: frozenset[str] = frozenset({"contradicted"})


def _dept_registry_match_anchored(
    result: Any,
    slot: str,
    proposal: Any,
) -> tuple[bool, str | None]:
    """May this registry match be written into department slot *slot*?

    Name 1 is identified by the record's own name. A department is not: the
    lane hands the registry a bare unit string ("Department of Biomedical
    Engineering"), and both ROR endpoints answer it with whichever unit of
    that name scores highest ANYWHERE — so the answer says what the unit is
    called and nothing about whose it is. `_re_verify` asks only that the
    country agrees and that the identifier differs from Name 1's, and both are
    true of every department in the country. 13342181 supplied "Dept of
    Biomedical Engineering" in Miami and shipped UNC/NCSU's Raleigh department
    at `ror:verified`, with `bme.unc.edu` in Department Domain, onto a Florida
    International University record.

    So the match needs an anchor, and there are exactly two:

    (a) The record HAS a resolved `ror_id` and the matched unit publishes it
        as a parent. This is the same relationship block `_match_child_locally`
        reads from the parent's side, asked from the child's — it is ROR
        stating the containment, not the pipeline inferring it.

    (b) The record has NO registry identifier to hang the unit on (or the
        match came from a registry with no parent graph). Then the only thing
        that can identify the unit is the record's own words, so the
        `e396722` two-disagreement rule applies here as it does to Name 1: a
        match that is neither separator-fold exact against what the record
        states NOR registered where the record is has disagreed twice and does
        not write. The location half is the registry client's own
        `location_verdict`, computed on every match today and consulted by
        nothing.

    Returns ``(True, None)`` to allow, or ``(False, reason)``. The reason is
    an `_IDENTITY_REFUSALS` member so the refused match reaches the steward
    through `Suggested Name` rather than being discarded.
    """
    res = getattr(proposal, "registry_response", None) or {}
    registry = str(getattr(proposal, "registry", "") or "").upper()
    record_ror = str(result.get("ror_id") or "").strip()
    matched = str(getattr(proposal, "value", "") or "").strip()

    # ── (a) the registry states the containment ──────────────────────────
    if record_ror and registry == "ROR":
        parent_ids = {str(p.get("id") or "").strip() for p in (res.get("parents") or [])}
        if record_ror in parent_ids:
            return True, None
        logger.info(
            {
                "record_id": result.get("record_id"),
                "step": "dept_registry_match_unanchored",
                "field": slot,
                "registry": registry,
                "matched": matched,
                "matched_id": getattr(proposal, "registry_id", None),
                "matched_parents": sorted(parent_ids) or None,
                "record_ror_id": record_ror,
            }
        )
        return False, REASON_REGISTRY_UNANCHORED

    # ── (b) no identifier to anchor to: the two-disagreement rule ────────
    #
    # Compared against BOTH what the record supplied for the slot and what the
    # slot holds going in: either being the registry's own name is the record
    # stating it, which is the exactness arm the rule allows.
    supplied = _slot_input_value(result, slot)
    incumbent = _comparison_incumbent(result, slot)
    fold_exact = any(
        separator_fold_exact(candidate, matched)
        for candidate in (supplied, incumbent)
        if candidate and str(candidate).strip()
    )
    contradicted = str(res.get("location_verdict") or "") in _CONTRADICTED_LOCATION
    if fold_exact or not contradicted:
        return True, None
    logger.info(
        {
            "record_id": result.get("record_id"),
            "step": "dept_registry_match_region_contradicted",
            "field": slot,
            "registry": registry,
            "matched": matched,
            "matched_id": getattr(proposal, "registry_id", None),
            "supplied": supplied,
            "location_detail": res.get("location_detail"),
            "location_scope": res.get("location_scope"),
        }
    )
    return False, REASON_REGISTRY_REGION_MISMATCH


def _refuse_dept_registry_match(
    result: Any,
    slot: str,
    proposal: Any,
    reason: str,
) -> None:
    """Record a refused department match without emptying the slot.

    The refusal is about the CANDIDATE, not the column: the value the slot
    already holds — Tier 2's expansion of what the record supplied — is the
    record's own answer and stands untouched. The registry's name goes to
    `Suggested Name` so the steward is handed what was refused, and the
    identifier and its Department Domain go with it, because they name the
    same wrong unit.
    """
    _note_suggestion(
        result,
        field=slot,
        value=getattr(proposal, "value", None),
        lane=str(getattr(proposal, "registry", "") or "ror").lower(),
        reason=reason,
    )
    result.setdefault("_ev_name_suggestion", {})[slot] = getattr(
        proposal,
        "value",
        None,
    )


def _keep_unit_construction(result: Any, slot: str, proposal: str | None) -> Any:
    """A dept proposal may not drop the unit word the record itself stated.

    The lanes reassemble a department that overflowed two SAP columns —
    "ENGINEERING Dept of Mechanical" / "Engineering" — and answer with the
    subject alone, "Mechanical Engineering". Tier 2 gets this right and says
    "Department of Mechanical Engineering"; the dept fall-through then adopts
    a bare name read off the faculty page and overwrites it. The record's own
    "Dept of" is discarded by a lane that was never asked to rule on it.

    Completion is closed and deterministic — `complete_unit_construction`
    takes the unit word and its preposition from the SUPPLIED value and can
    restore only what the record already said. It cannot invent one where the
    input had none.

    Admin desks are the stated exception, on the predicate the rest of the
    pipeline already uses: "Office of Purchasing" is not a draft of anything,
    and `has_no_canonical_form` is what §0, Tier 2 and the flag layer all read
    to leave those alone.
    """
    text = str(proposal or "").strip()
    if not text:
        return proposal
    supplied = _slot_input_value(result, slot)
    if not supplied:
        return proposal
    if has_no_canonical_form(supplied, result) or has_no_canonical_form(text, result):
        return proposal
    # The proposal must be the SUBJECT of the record's own construction and
    # nothing more. A lane that rewrote the unit rather than reassembling it
    # has produced a name of its own, and prefixing the record's unit word to
    # that composes a third thing neither of them said: 13356689 supplied
    # "College of Engr at Sugar land", the lane answered "UH Engineering at
    # Sugar Land" — already a complete name, qualified by the institution's
    # acronym instead of by "College of" — and completion made "College of UH
    # Engineering at Sugar Land". `introduces_nothing_new` against the
    # record's whole name block is the existing test for exactly this, and it
    # already understands acronym expansion, so "Engr" -> "Engineering"
    # passes and an introduced "UH" does not.
    block = " ".join(
        str(_slot_input_value(result, _s) or "").strip()
        for _s in NAME_SLOTS
        if str(_slot_input_value(result, _s) or "").strip()
    )
    if not introduces_nothing_new(block, text):
        return proposal
    completed = complete_unit_construction(supplied, text)
    if completed == text:
        return proposal
    logger.info(
        {
            "record_id": result.get("record_id"),
            "step": "dept_unit_construction_restored",
            "field": slot,
            "supplied": supplied,
            "proposal": text,
            "completed": completed,
        }
    )
    return completed


def _apply_tier2a(
    result: dict,
    tier2a: Tier2AResult,
    mode: str,
    deployment: str = "unknown",
) -> None:
    """Transfer Tier 2A outcome into the result dict."""
    result["tier_used"] = 2
    result["tier2_mode"] = tier2a.mode
    result["contact_used"] = True
    result["source"] = tier2a.source
    result["source_url"] = tier2a.source_url
    # Transient evidence for the domain ownership guard, should the domain end
    # up being derived from this page in finalise().
    result["_source_title"] = tier2a.source_title
    result["confidence"] = tier2a.confidence
    result["enrichment_status"] = tier2a.enrichment_status
    result["name2_match_result"] = tier2a.name2_match
    if tier2a.low_conf_unchanged:
        result.setdefault("_ev_low_conf_unchanged", set()).update(
            tier2a.low_conf_unchanged,
        )

    if tier2a.name2_enriched and tier2a.name2_enriched.strip():
        # `2A_population` means the slot was EMPTY and this value came from
        # the contact's own affiliation — the record never stated a
        # department, and what ships is an inference about the individual in
        # the Contact column. That is the same kind of claim `dept-via-lab`
        # exists to caveat (a parent inferred from a lab's page rather than
        # read from a stated department), so it is reported the same way.
        #
        # `2A_verification` is deliberately NOT marked: there the record
        # stated a department and this lane confirmed it, which is the
        # opposite situation — evidence for a value the record already had.
        if tier2a.mode == "2A_population":
            result["_ev_dept_via_person"] = True

        # One value, produced by three tools in sequence: the search that found
        # the contact's page, the fetch that retrieved it, and the model that
        # read the department off its structured elements.
        _write(
            result,
            "name2_enriched",
            tier2a.name2_enriched.strip(),
            llm_evidence(
                ("serp", "fetch", "llm_tier2a"),
                tier=2,
                prompt_version=TIER2A_PROMPT_VERSION,
                deployment=deployment,
                self_reported=tier2a.confidence,
                source_url=tier2a.source_url,
                rule_id=f"tier2a:{tier2a.mode}",
                extra={"name2_match": tier2a.name2_match},
            ),
        )
    # Only populate name3 if the input record originally had one.
    # Tier 2A opportunistically extracts groups/programs from the
    # contact's page — but we should not introduce a name3 the user
    # didn't ask for.
    if (
        tier2a.name3_enriched
        and tier2a.name3_enriched.strip()
        and result.get("name3_original")
        and str(result["name3_original"]).strip()
    ):
        result["name3_enriched"] = tier2a.name3_enriched.strip()
        # The one dept-slot write that does not go through `_write`, so the
        # one origin the funnel cannot record for itself.
        result.setdefault("_slot_origin", {})["name3"] = dept_block.ORIGIN_LLM


def _apply_tier3(
    result: dict,
    tier3: Tier3Result,
    deployment: str = "unknown",
) -> None:
    """Transfer Tier 3 outcome into the result dict."""
    result["tier_used"] = 3
    result["source"] = "LLM"
    result["confidence"] = tier3.confidence
    result["enrichment_status"] = tier3.enrichment_status

    # Which fields Tier 3 actually wrote. Tier 3 has no external evidence —
    # it relies entirely on the LLM's training data — so anything it writes
    # is an unverified inference regardless of the model's stated confidence.
    # Finalisation decides that; recording the fields is all that happens here.
    # A low-confidence run writes nothing, so this stays empty and the record
    # is described as unchanged instead.
    written: set[str] = result.setdefault("_ev_tier3_wrote", set())

    if tier3.success:
        if not (tier3.name1_suggestion and tier3.name1_suggestion.strip()):
            # The model was asked and returned nothing for this field. §1f
            # makes this the ONLY state in which "left exactly as supplied"
            # is a true sentence, so it is recorded rather than inferred.
            result.setdefault("_ev_llm_returned_null", set()).add("name1")
            counts = result.get("_name_counts")
            if counts is not None:
                counts["llm_returned_null"] += 1
        # THE ORIGIN INVARIANT, in the one slot `_write` does not cover.
        #
        # `_write` already refuses to re-attribute a DEPARTMENT slot whose
        # value did not change ("an origin may change only when the VALUE
        # changes"). Name 1 has no `_slot_origin` entry, so that guard never
        # reaches it, and a suggestion identical to the value already in the
        # slot still writes — replacing a registry producer with `llm_tier3`
        # at confidence 0.7 for the same string.
        #
        # Measured on 13342217: GLEIF wrote "Merck Sharp & Dohme Corp." under
        # `tier1-lei:name-verified` at confidence 1.0, Tier 3 proposed the
        # identical string with verdict "same", and the record shipped
        # `name1_provenance` = 'llm:provisional'. Nothing about the name was
        # less certain than before — provenance simply reported the weaker of
        # two sources, and a reviewer reading it would re-verify a name GLEIF
        # had already verified.
        #
        # Compared against the value in the SLOT, not `name1_original`: the
        # incumbent is whatever would be overwritten, which after a registry
        # lane is the registry's spelling rather than the record's. Folded on
        # whitespace and case only — `_same_value_folded`, the same predicate
        # `_write` asks — so a real edit ("... Inc" -> "... Inc.") still
        # writes and still re-attributes.
        #
        # Only the name1 write is declined. The department slots below are a
        # separate question and are applied exactly as before.
        name1_is_incumbent = bool(
            tier3.name1_suggestion and tier3.name1_suggestion.strip()
        ) and _same_value_folded(
            tier3.name1_suggestion.strip(),
            result.get("name1_enriched") or result.get("name1_original"),
        )
        if name1_is_incumbent:
            logger.info(
                "[%s] Tier 3: name1 suggestion matches the incumbent (%r) — "
                "keeping it and its provenance",
                result.get("record_id"),
                result.get("name1_enriched") or result.get("name1_original"),
            )
        if tier3.name1_suggestion and tier3.name1_suggestion.strip() and not name1_is_incumbent:
            suggestion = tier3.name1_suggestion.strip()
            # §2 — the one gate. It used to be `canonical_preserves_identity`,
            # a boolean that collapsed "this is another entity" and "the
            # record states codes this name does not repeat" into a single
            # rejection. "VA MC West LA Visn 22" → "VA Greater Los Angeles
            # Healthcare System" is the second of those, and it was discarded
            # as though it were the first — the record then shipped its raw
            # input saying the canonical form could not be established, about
            # a form Tier 3 had just established.
            original_name1 = result.get("name1_original")
            decision = name_gate.evaluate(
                result,
                "name1",
                suggestion,
                incumbent=original_name1,
                street=result.get("street1_original"),
                country=result.get("country_region_key") or result.get("country"),
                settings=_settings_for(result),
            )
            if decision.allow:
                _write(
                    result,
                    "name1_enriched",
                    suggestion,
                    llm_evidence(
                        ("llm_tier3",),
                        tier=3,
                        prompt_version=TIER3_PROMPT_VERSION,
                        deployment=deployment,
                        self_reported=tier3.confidence,
                        rule_id="tier3:name1_suggestion",
                        extra={
                            "input_value": original_name1,
                            "verdict": decision.verdict,
                        },
                    ),
                )
                written.add("name1")
                result.setdefault("_ev_name_verdict", {})["name1"] = decision.verdict
                counts = result.get("_name_counts")
                if counts is not None:
                    counts["llm_name_written"] += 1
                    if decision.verdict == VERDICT_UNDECIDABLE:
                        counts["flagged_undecidable"] += 1
                    if tier3.confidence == "low":
                        counts["flagged_low"] += 1
            else:
                # Refused, and SAID so. The candidate goes to the flag detail
                # rather than into a log line no reviewer reads.
                result.setdefault("_ev_name_suggestion", {})["name1"] = (
                    decision.suggestion or suggestion
                )
                _note_suggestion(
                    result,
                    field="name1",
                    value=decision.suggestion or suggestion,
                    lane="llm",
                    reason=str(decision.reason or "refused"),
                )
                counts = result.get("_name_counts")
                if counts is not None:
                    counts["suggestion_only"] += 1
                logger.warning(
                    "[%s] Tier 3: REJECTED name1 '%s' → '%s' (%s)",
                    result.get("record_id"),
                    original_name1,
                    suggestion,
                    decision.reason,
                )
        # Every department slot takes its suggestion the same way. Name 2
        # additionally records that Tier 3 authored it, because finalisation
        # drops a Tier-3-invented department when the input slot was blank
        # and the model was not certain — the same doubt applies to the
        # slots below it, so they are marked too.
        for slot in DEPT_SLOTS:
            suggestion = getattr(tier3, f"{slot}_suggestion", None)
            if suggestion and suggestion.strip():
                # Identity guard, the department-slot half of the one Name 1
                # has carried since Fix 2. A slot the record FILLED states a
                # unit; Tier 3 is asked to canonicalise its wording, not to
                # answer with a different unit. Without this, "Edwards Air
                # Force Base" shipped as "412th Test Wing" — a real unit at
                # that base, inferred from the model's training data, stated
                # nowhere in the record and contradicting what the source
                # system said. `unverified-inference` flagged it, but the
                # invented value was already in the output field.
                #
                # Only a POPULATED slot is guarded. A blank slot has no
                # identity to preserve and inventing into one is a feature
                # the prompt deliberately asks for; finalise §6c is what
                # governs that case, and it is untouched here.
                #
                # `canonical_preserves_identity` is NOT the test: it is tuned
                # for company names and rejects "Engineering" → "Department
                # of Engineering" along with everything else Tier 3 legitimately
                # does here. `subject_preserved` asks the narrower question
                # Tier 2 already asks of its own medium-confidence answers.
                original = _slot_input_value(result, slot)
                # A DBA-marked slot is compared on its payload, for the reason
                # `name_gate.evaluate` gives: the marker and the SAP
                # abbreviation are tokens no canonical name accounts for, and
                # neither says which unit the record names. The shipped value
                # is untouched — UC 11 restores the marker in finalise.
                _dba_here = (result.get("_dba_values") or {}).get(slot)
                _payload = dba_payload(_dba_here) if _dba_here else None
                _compare_against = _payload if _payload and _dba_here == original else original
                if original and not subject_preserved(_compare_against, suggestion):
                    # No write, so the slot stays None and finalise's
                    # department passthrough restores the input value with
                    # `input`, not `llm`, provenance — the same end state as
                    # Tier 3 having declined to answer, which is exactly what
                    # a rejected answer means.
                    logger.warning(
                        "[%s] Tier 3: REJECTED %s '%s' → '%s' "
                        "(different unit — subject not preserved)",
                        result.get("record_id"),
                        slot,
                        original,
                        suggestion.strip(),
                    )
                    continue
                _write(
                    result,
                    f"{slot}_enriched",
                    suggestion.strip(),
                    llm_evidence(
                        ("llm_tier3",),
                        tier=3,
                        prompt_version=TIER3_PROMPT_VERSION,
                        deployment=deployment,
                        self_reported=tier3.confidence,
                        rule_id=f"tier3:{slot}_suggestion",
                    ),
                )
                result[f"_{slot}_from_tier3"] = True
                written.add(slot)

    # Tier 3 is the last resort. A field it was asked about and declined to
    # write leaves the pipeline holding exactly what the record supplied, with
    # nothing having confirmed it — 8f's other half. A field an earlier tier
    # already rewrote is excluded: that value was settled before Tier 3 ran.
    #
    # Name 1 is NOT marked here since Fix 2. "Tier 3 declined to rewrite it" is
    # one of several ways to arrive at a retained Name 1, and marking only the
    # ones Tier 3 saw is exactly what made two records with the same evidence
    # get different treatment. The decision moved to finalise, where it is
    # taken once from the settled record — see enrichment/output/unchanged_state.py.
    # The department slots keep this marker: there is no corroborating evidence
    # class for a unit name, so there is nothing for a three-state split to
    # read.
    unchanged: set[str] = result.setdefault("_ev_low_conf_unchanged", set())
    for field in DEPT_SLOTS:
        if field in written:
            continue
        enriched = result.get(f"{field}_enriched")
        original = result.get(f"{field}_original")
        if enriched and (
            str(enriched).strip().casefold() != str(original or "").strip().casefold()
        ):
            continue
        unchanged.add(field)
