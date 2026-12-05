"""The batch's per-lane counters and the summary built from them."""

from __future__ import annotations

from api.models.enrichment import EnrichmentResult, EnrichmentSummary
from enrichment.output.unchanged_state import (
    UNCHANGED_CONFIRMED,
    UNCHANGED_UNRESOLVED,
    UNCHANGED_VERIFIED,
)
from enrichment.web.page_corroborator import (
    CONTRADICTED,
    CORROBORATED,
    FETCH_UNAVAILABLE,
    NAME_MISMATCH,
    NO_IDENTITY,
    PARKED,
)


class BatchCountersMixin:
    """Orchestrator methods that create the batch counters and build the summary."""

    @staticmethod
    def _new_name_counts() -> dict[str, int]:
        """Fresh per-batch name-acceptance counters (§4).

        The acceptance policy's own ledger: what was written, what a registry
        then improved, what was flagged and why, and what the gate refused.
        `llm_returned_null` is the denominator that makes "left exactly as
        supplied" auditable — after §1f that phrase renders only for a field
        the model actually declined, so the two numbers must agree.
        """
        return {
            "llm_name_written": 0,
            "registry_upgraded": 0,
            "flagged_low": 0,
            "flagged_undecidable": 0,
            "suggestion_only": 0,
            "llm_returned_null": 0,
            "gate_rejected_registry": 0,
        }

    @staticmethod
    def _new_sol_counts() -> dict[str, int]:
        """Fresh per-batch Sol resolver counters: what the record call was
        asked for, and what was done with its answers."""
        return {
            "records_asked": 0,
            "records_restarted": 0,
            "org_from_store": 0,
            "org_registry": 0,
            "org_adopted": 0,
            "org_confirmed": 0,
            "org_refused": 0,
            "org_pages_did_not_load": 0,
            "org_adopted_unverified": 0,
            "overflow_by_rule": 0,
            "overflow_by_call": 0,
            "persons_by_call": 0,
            "lines_judged": 0,
            "lines_acted": 0,
            "locked_lines": 0,
            "superseded_flagged": 0,
            "call_failed": 0,
        }

    @staticmethod
    def _new_lei_counts() -> dict[str, int]:
        """Fresh per-batch GLEIF/LEI telemetry counters."""
        return {
            "attempts": 0,
            "hits_exact": 0,
            "hits_fuzzy": 0,
            "misses": 0,
            "errors": 0,
        }

    @staticmethod
    def _new_tier1_retry_counts() -> dict[str, int]:
        """Fresh per-batch Tier 1 re-lookup counters."""
        return {"attempts": 0, "hits_ror": 0, "hits_lei": 0}

    @staticmethod
    def _new_page_counts() -> dict[str, int]:
        """Fresh per-batch page-read counters. The outcome keys partition the
        attempts; `flag_cleared` and `withdrawn` count the two consequences."""
        return {
            "attempted": 0,
            "flag_cleared": 0,
            "withdrawn": 0,
            "mismatch_not_withdrawn": 0,
            "domain_accepted": 0,
            CORROBORATED: 0,
            CONTRADICTED: 0,
            NAME_MISMATCH: 0,
            FETCH_UNAVAILABLE: 0,
            NO_IDENTITY: 0,
            PARKED: 0,
        }

    @staticmethod
    def _new_liveness_counts() -> dict[str, int]:
        """Fresh per-batch liveness counters.

        ``checked`` is the denominator: records that reached the lane with a
        name to ask about. The three ``*_flagged`` counters deliberately do NOT
        partition ``flagged`` — a record can be caught by more than one source
        at once, and each of those statements is separately true and separately
        worth measuring. ``flagged`` counts RECORDS; the other three count
        FINDINGS, so their sum is ``>= flagged`` by design.

        ``ror_queried`` is the lane's whole network cost, and sits below
        ``checked`` by however much the per-batch memo saved.
        """
        return {
            "checked": 0,
            "flagged": 0,
            "ror_queried": 0,
            "ror_flagged": 0,
            "gleif_flagged": 0,
            "redirect_flagged": 0,
        }

    @staticmethod
    def _new_wikidata_counts() -> dict[str, int]:
        """Fresh per-batch Wikidata crosswalk counters.

        Four of them — ``matched``, ``no_match``, ``ambiguous``,
        ``unavailable`` — **partition** ``queried``: every lane invocation ends
        in exactly one. ``type_rejected`` and ``country_rejected`` are
        deliberately NOT part of that partition: they count records where at
        least one *candidate* was refused by that gauntlet step, so a record
        whose only candidate was a film increments both ``type_rejected`` and
        ``no_match``. Both statements are true, and the second is the one that
        describes what the pipeline did with the record.

        The rest count consequences: what the crosswalk followed, what it
        recovered, and what the witness path did.
        """
        return {
            "queried": 0,
            "matched": 0,
            "no_match": 0,
            "ambiguous": 0,
            "unavailable": 0,
            "type_rejected": 0,
            "country_rejected": 0,
            "crosswalk_ror": 0,
            "crosswalk_lei": 0,
            "crosswalk_registry_hit": 0,
            "superseded_flagged": 0,
            "witness_only": 0,
            "domain_corroborated": 0,
            "domain_disagree": 0,
            # The corroboration-only pass on registry-resolved records:
            # how often it ran, and how often it came back with a website
            # claim to compare. Kept apart from `queried`/`matched`, which
            # measure the crosswalk lane, so neither number is diluted by
            # the other's population.
            "corroboration_queried": 0,
            "corroboration_matched": 0,
        }

    @staticmethod
    def _build_summary(results: list[EnrichmentResult], batch_ms: int) -> EnrichmentSummary:
        """Aggregate individual results into batch-level summary statistics."""
        summary = EnrichmentSummary(
            total=len(results),
            processing_time_ms=batch_ms,
        )
        for r in results:
            if r.enrichment_status == "enriched":
                summary.enriched += 1
            elif r.enrichment_status == "verified":
                summary.verified += 1
            elif r.enrichment_status == "unresolved":
                summary.unresolved += 1
            else:
                summary.failed += 1

            if r.record_type == "research_institution":
                summary.research_institution_count += 1
            elif r.record_type == "company":
                summary.company_count += 1

            if r.tier_used == 1:
                summary.tier1_resolved += 1
            elif r.tier_used == 2:
                if r.tier2_mode == "2A_population":
                    summary.tier2a_population_count += 1
                elif r.tier2_mode == "2A_verification":
                    summary.tier2a_verification_count += 1
                elif r.tier2_mode == "2B":
                    summary.tier2b_count += 1
            elif r.tier_used == 3:
                summary.tier3_count += 1

            if r.contact_used:
                summary.contact_lookup_attempted += 1
                if r.enrichment_status in ("enriched", "verified"):
                    summary.contact_lookup_success += 1

            # Domain ownership guard telemetry. "serp" covers every
            # web-derived domain — name similarity and on-domain evidence
            # alike — so the three counters partition the kept domains.
            if r.domain_verified_by == "registry":
                summary.domain_from_registry += 1
            elif (r.domain_verified_by or "").startswith("witness_"):
                summary.domain_from_witness += 1
            elif r.domain_verified_by == "email":
                summary.domain_from_email += 1
            elif r.domain_verified_by == "page":
                summary.domain_from_page += 1
            elif r.domain_verified_by is not None:
                summary.domain_from_serp += 1
            if r.domain_rejected:
                summary.domain_rejected_unverified += 1

            # Fix 2 — the three unchanged-Name-1 states.
            if r.unchanged_name1_state == UNCHANGED_VERIFIED:
                summary.unchanged_verified += 1
            elif r.unchanged_name1_state == UNCHANGED_CONFIRMED:
                summary.unchanged_confirmed += 1
            elif r.unchanged_name1_state == UNCHANGED_UNRESOLVED:
                summary.unchanged_unresolved += 1

        return summary
