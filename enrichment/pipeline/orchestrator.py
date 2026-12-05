"""Orchestrator: tier escalation, record_type derivation, and result assembly.

This is the main entry point for enrichment logic.  It instantiates all
clients (or mock clients when MOCK_EXTERNAL_CALLS=true), manages the
per-batch cache, and coordinates asyncio concurrency.

ROR lookup uses a hybrid strategy: ``?affiliation=`` first (handles
abbreviations like "Univ of Florida"), then ``?query=`` with a country
filter as fallback.  Child matching is done locally against the parent's
relationships list using rapidfuzz, saving a second API call.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import re
import time
from typing import Any
from urllib.parse import urlparse

from api.models.enrichment import (
    EnrichmentOptions,
    EnrichmentRecord,
    EnrichmentResponse,
    EnrichmentResult,
    EnrichmentSummary,
    echo_result,
)
from cache.evidence import (
    BatchCache,
    SerpCache,
    build_evidence_cache,
    cached_serp,
    current_record_id,
)
from clients.llm.openai_client import (
    LLM_SEED,
    LLM_TEMPERATURE,
    OpenAIClient,
    install_httpx_aclose_noise_filter,
    seed_supported,
)
from clients.search.base import SearchClient
from clients.search.duckduckgo_client import DuckDuckGoClient
from clients.search.page_fetcher import PageFetcher
from clients.search.serpapi_client import SerpAPIClient
from config import Settings
from dedup.clustering.candidates import strip_legal_suffix
from dedup.clustering.signatures import normalize_key
from enrichment.address.address_processing import process_address
from enrichment.address.extractors import trim_fragment
from enrichment.address.merge import merge_into_result as merge_address_into_result
from enrichment.address.residual_llm import residual_may_relocate, residual_memo_key
from enrichment.names import dept_block, name_gate
from enrichment.names.canonical_checks import canonical_is_spelling_variant
from enrichment.names.cleanup import strip_address_fragments
from enrichment.names.company_canonical import CompanyCanonicalResult, run_company_canonical
from enrichment.names.lab_resolver import run_lab_resolver
from enrichment.names.name_identity import DIFFERENT as VERDICT_DIFFERENT
from enrichment.names.name_identity import UNDECIDABLE as VERDICT_UNDECIDABLE
from enrichment.names.name_identity import classify_name_change
from enrichment.names.name_repack import merge_split_runs
from enrichment.names.name_slots import DEPT_SLOTS, NAME_SLOTS, RECORD_NAME_FIELDS
from enrichment.names.preprocess import preprocess_record
from enrichment.names.rules.care_of import location_fragment
from enrichment.names.rules.common import extract_addresses, is_ap_reference
from enrichment.names.rules.contacts import has_multiple_contacts
from enrichment.names.rules.person_screen import (
    find_suspicious_plain_names,
    llm_classify_plain_names_async,
)
from enrichment.names.text_utils import (
    country_to_iso_code,
    expand_abbreviations,
    extract_domain,
    is_blank,
)
from enrichment.names.tier2_canonical import run_tier2_canonical, subject_preserved
from enrichment.names.tier3_llm import Tier3Result, run_tier3
from enrichment.names.title_case import smart_title_case
from enrichment.names.units import (
    is_admin_unit,
    is_granular_unit,
    is_lab_unit,
    looks_like_research_institution,
    looks_like_university_or_research_institute,
)
from enrichment.output.confidence import SOURCE_INPUT, ProvenanceGrammarError
from enrichment.output.confidence import parse as parse_provenance
from enrichment.output.consistency import (
    record_registry_identity,
    registry_agreement_count,
    registry_location_unconfirmed_count,
    reset_consistency_counters,
)
from enrichment.output.overflow_check import (
    RULE_SPLIT,
    RULE_UNDECIDED,
    block_from_decisions,
    rule_gate,
    run_overflow_check_block,
)
from enrichment.output.provenance import (
    FUZZY_RATIO,
    GUARD_PAGE_IDENTITY,
    ROR_LOCAL,
    Evidence,
    deterministic_evidence,
    llm_evidence,
    registry_evidence,
)
from enrichment.output.unchanged_state import (
    UNCHANGED_CONFIRMED,
    UNCHANGED_UNRESOLVED,
    UNCHANGED_VERIFIED,
)
from enrichment.pipeline import locks as name_locks
from enrichment.pipeline import sol_resolver as sol
from enrichment.pipeline.batch_consensus import apply_batch_consensus
from enrichment.pipeline.dept_url import (
    _dept_needles,
    _host_names_the_unit,
    _host_prefix_is_generic,
    _is_third_party_host,
    _path_canonicality_penalty,
    _path_is_generic,
    _score_dept_candidate,
    _seg_matches_needle,
    _significant_dept_tokens,
)
from enrichment.pipeline.domain_writes import (
    _DOMAIN_MAX_ATTEMPTS,
    _apply_domain,
    _domain_evidence_name1,
    _name_disagreement_stands,
    _revoke_domain_witness,
)
from enrichment.pipeline.finalise import (
    _dropped_unit_word,
    _echoes_name1,
    _is_ap_canonical,
    _is_droppable_tier3_guess,
    _same_name_text,
    finalise,
    normalise_output_fields,
)
from enrichment.pipeline.record import (
    _comparison_incumbent,
    _init_result,
    _same_value_folded,
    _slot_input_value,
    _write,
)
from enrichment.pipeline.registry_writes import (
    _canonical_short_circuit_enriched,
    _dept_domain_from_registry,
    _match_was_exact,
    _record_domain_hint,
    _write_registry_name,
)
from enrichment.pipeline.retry_trace import (
    RETRY_SKIP_ALREADY_ATTEMPTED,
    RETRY_SKIP_ALREADY_HAS_ID,
    RETRY_SKIP_NO_CANONICAL,
    RETRY_SKIP_NO_TIER1_QUERY,
    RETRY_SKIP_NORMALIZE_KEY_EQUAL,
    RETRY_SKIP_NOT_CALLED,
    _retry_trace,
    _retry_trace_guards,
    _retry_trace_new,
)
from enrichment.pipeline.sol_support import (
    _SOL_MAX_VERIFY_FETCHES,
    _SOL_VERIFY_PAGE_CHARS,
    _sol_fold,
    _sol_name_window,
    _sol_page_text,
    _SolContext,
    _SolRestart,
)
from enrichment.pipeline.suggestions import (
    _names_a_legal_entity,
    _note_suggestion,
    _site_qualifier_head,
)
from enrichment.pipeline.tier_results import (
    _apply_tier2a,
    _apply_tier3,
    _dept_registry_match_anchored,
    _keep_unit_construction,
    _log_registry_rejections,
    _match_child_locally,
    _record_gleif_evidence,
    _refuse_dept_registry_match,
)
from enrichment.prompts import (
    COMPANY_CANONICAL_PROMPT_VERSION,
    GROUNDED_RESOLVER_PROMPT_VERSION,
    LAB_PARENT_PROMPT_VERSION,
    PERSON_AFFILIATION_PROMPT_VERSION,
    TIER2_CANONICAL_PROMPT_VERSION,
    TIER2A_PROMPT_VERSION,
)
from enrichment.registries.tier1_lei import LEIClient, clear_lei_cache, lei_normalised_hits
from enrichment.registries.tier1_ror import RORClient, clear_ror_cache, ror_normalised_hits
from enrichment.registries.wikidata import AMBIGUOUS as WIKIDATA_AMBIGUOUS
from enrichment.registries.wikidata import COUNTRY_REJECTED as WIKIDATA_COUNTRY_REJECTED
from enrichment.registries.wikidata import TYPE_REJECTED as WIKIDATA_TYPE_REJECTED
from enrichment.registries.wikidata import UNAVAILABLE as WIKIDATA_UNAVAILABLE
from enrichment.registries.wikidata import WITNESS_PROVENANCE as WIKIDATA_WITNESS_PROVENANCE
from enrichment.registries.wikidata import WikidataClient, WikidataOutcome
from enrichment.registries.wikidata import resolve as resolve_wikidata
from enrichment.registries.wikidata import website_agrees as wikidata_website_agrees
from enrichment.web.domain_resolver import canonicalise_domain
from enrichment.web.grounded_resolver import (
    ORIGIN_LEI,
    ORIGIN_LLM,
    ORIGIN_ROR,
    ORIGIN_SERP,
    EvidenceItem,
    GroundedProposal,
    GroundedResult,
    run_grounded_resolver,
)
from enrichment.web.grounded_resolver import appears_in as _grounded_appears_in
from enrichment.web.grounded_resolver import flatten_for_containment as _grounded_flatten
from enrichment.web.liveness import gleif_verdict as liveness_gleif_verdict
from enrichment.web.liveness import probe_ror_status as liveness_probe_ror_status
from enrichment.web.liveness import redirect_verdict as liveness_redirect_verdict
from enrichment.web.liveness import render_detail as liveness_render_detail
from enrichment.web.page_corroborator import (
    CONTRADICTED,
    CORROBORATED,
    FETCH_UNAVAILABLE,
    NAME_MISMATCH,
    NO_IDENTITY,
    PARKED,
    Corroboration,
    corroborate,
    location_decides,
    operating_name_provenance,
    page_identifies_record,
)
from enrichment.web.person_affiliation import PersonAffiliation, run_person_affiliation
from enrichment.web.search_terms import (
    clean_name2_phrase,
    derive_acronym,
    extract_dept_core,
    has_no_canonical_form,
    identifies_nothing,
)
from enrichment.web.tier2a_contact import run_tier2a
from enrichment.web.website_resolver import infer_website_via_llm, resolve_website_via_serp

logger = logging.getLogger(__name__)

# Diagnostic-only per-record trace of Stage 5, the Tier 1 re-lookup after
# canonicalisation (see config.RETRY_TRACE). One JSON line per finalised
# record, emitted ONLY when the setting is on; with tracing off this logger
# never fires and nothing about the retry changes. Mirrors the
# `enrichment.trace.website` pattern.
retry_trace_logger = logging.getLogger("enrichment.trace.retry")


#: The page lane's trace, shared with `enrichment.web.page_corroborator` so a
#: reader sees one stream per lane rather than one per module.
page_trace_logger = logging.getLogger("enrichment.trace.page")


website_trace_logger = logging.getLogger("enrichment.trace.website")


class Orchestrator:
    """Coordinates the multi-tier enrichment pipeline for a batch of records."""

    def __init__(self, settings: Settings, mock_clients: dict[str, Any] | None = None) -> None:
        self._settings = settings
        self._mock_clients = mock_clients

        # Fix B — ONE evidence cache for this process: SERP, page reads,
        # Wikidata, ROR and GLEIF, all under `EVIDENCE_CACHE_DIR` and all
        # governed by one `CACHE_FROZEN` switch. Registered process-wide so the
        # module-level registry clients (`tier1_ror`, `tier1_lei`) reach the
        # disk layer without eight new parameters. Built first because the
        # Wikidata client takes its namespace.
        self._evidence_cache = build_evidence_cache(settings)

        # Wikidata crosswalk lane. Its own namespace, under its own filename
        # prefix, so a search/entity recording sits beside the page reads
        # rather than inside them.
        self._wikidata_cache = self._evidence_cache.namespace(
            "wikidata",
            directory=settings.wikidata_fixture_dir,
            replay_only=settings.wikidata_fixture_replay_only,
        )

        if mock_clients:
            self._ror_client: RORClient = mock_clients.get("ror", RORClient(settings))
            self._lei_client: LEIClient = mock_clients.get("lei", LEIClient(settings))
            self._wikidata_client: WikidataClient = mock_clients.get(
                "wikidata",
                WikidataClient(settings, cache=self._wikidata_cache),
            )
            self._search_client: SearchClient = mock_clients.get(
                "search", self._build_search_client(settings)
            )
            self._page_fetcher: PageFetcher = mock_clients.get(
                "page_fetcher",
                PageFetcher(
                    timeout=settings.page_fetch_timeout_seconds,
                    max_chars=settings.max_page_content_chars,
                    store=self._evidence_cache.namespace("fetch"),
                ),
            )
            self._llm_client: OpenAIClient = mock_clients.get("llm", OpenAIClient(settings))
        else:
            self._ror_client = RORClient(settings)
            self._lei_client = LEIClient(settings)
            self._wikidata_client = WikidataClient(
                settings,
                cache=self._wikidata_cache,
            )
            self._search_client = self._build_search_client(settings)
            self._page_fetcher = PageFetcher(
                timeout=settings.page_fetch_timeout_seconds,
                max_chars=settings.max_page_content_chars,
                store=self._evidence_cache.namespace("fetch"),
            )
            self._llm_client = OpenAIClient(settings)

        # The Sol resolver (ENRICHMENT_RESOLVER=sol): rules, registries, then
        # one record call. `None` is the previous design, unchanged. With
        # injected clients (tests, MOCK_EXTERNAL_CALLS) it is on only when a
        # resolver is injected too, so no test reaches the model by accident.
        self._sol: sol.SolResolver | None = None
        if (settings.enrichment_resolver or "").lower() == "sol":
            if mock_clients:
                self._sol = mock_clients.get("sol")
            else:
                try:
                    self._sol = sol.SolResolver.from_settings(
                        settings,
                        self._evidence_cache,
                    )
                except Exception:  # noqa: BLE001 - never fail to start
                    logger.exception(
                        "Sol resolver could not be built; using the legacy lanes",
                    )
        #: ``async (url) -> PageContent | None`` for the pages an answer cites.
        #: Injected clients read through the injected page fetcher.
        self._sol_fetch_override = (mock_clients or {}).get("sol_fetch")
        #: One lock per organisation key, for the batch in hand: concurrent
        #: records of one organisation share one search (see `_sol_stage_inner`).
        self._sol_org_locks: dict[str, asyncio.Lock] = {}
        self._sol_verify_fetcher: PageFetcher | None = None
        self._sol_counts: dict[str, int] = self._new_sol_counts()
        logger.info(
            "Enrichment resolver: %s",
            "sol (rules, registries, one record call)" if self._sol else "legacy",
        )

        # Per-batch GLEIF/LEI telemetry counters (reset in enrich_batch).
        self._lei_counts: dict[str, int] = self._new_lei_counts()
        self._name_counts: dict[str, int] = self._new_name_counts()
        # Per-batch Tier 1 re-lookup telemetry (reset in enrich_batch).
        self._tier1_retry_counts: dict[str, int] = self._new_tier1_retry_counts()
        # Per-batch page-read telemetry (reset in enrich_batch).
        self._page_counts: dict[str, int] = self._new_page_counts()
        # Per-batch Wikidata crosswalk telemetry (reset in enrich_batch).
        self._wikidata_counts: dict[str, int] = self._new_wikidata_counts()
        self._liveness_counts: dict[str, int] = self._new_liveness_counts()

        # Page reads, keyed on domain and recorded to disk. Process-level like
        # the SERP cache — two records naming the same organisation cost one
        # fetch — and additionally fixture-backed, because a page read is a
        # claim about what a site said on a day and a thesis re-run has to
        # reproduce it rather than re-ask the live web.
        self._page_cache = self._evidence_cache.namespace(
            "page",
            directory=settings.page_fixture_dir,
            replay_only=settings.page_fixture_replay_only,
        )

        # SERP cache shared by every batch this orchestrator processes — and,
        # since Fix B, by every RUN, because it now has a disk layer behind the
        # in-memory one. Without that, a second run of a batch re-issued every
        # search it had already paid for and could be handed a different
        # result set for the identical query.
        self._serp_cache = SerpCache(
            disk=self._evidence_cache.namespace("serp"),
        )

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
    def _build_search_client(settings: Settings) -> SearchClient:
        """Select SERP provider based on configuration."""
        key = (settings.serpapi_key or "").strip()
        if key:
            logger.info("Using SerpAPI search provider")
            return SerpAPIClient(key)
        logger.warning(
            "SERPAPI_KEY not set — using DuckDuckGo (lower quality results). "
            "Set SERPAPI_KEY in .env for reliable department search."
        )
        return DuckDuckGoClient()

    async def enrich_batch(
        self,
        records: list[EnrichmentRecord],
        options: EnrichmentOptions,
    ) -> EnrichmentResponse:
        """Process a batch of records with concurrency control."""
        batch_start = time.perf_counter()
        # Filter the openai+httpx+py3.13 aclose() AttributeError noise
        # for the duration of this batch. Idempotent.
        install_httpx_aclose_noise_filter()
        clear_ror_cache()  # fresh cache per batch to avoid stale failures
        clear_lei_cache()  # likewise for the GLEIF/LEI cache
        reset_consistency_counters()  # and the Fix D(2) batch counter
        self._lei_counts = self._new_lei_counts()  # reset per-batch telemetry
        self._name_counts = self._new_name_counts()
        self._tier1_retry_counts = self._new_tier1_retry_counts()
        self._page_counts = self._new_page_counts()
        self._wikidata_counts = self._new_wikidata_counts()
        self._liveness_counts = self._new_liveness_counts()
        self._sol_counts = self._new_sol_counts()
        self._sol_org_locks = {}
        if self._sol is not None:
            self._sol.reset_counts()
        self._evidence_cache.network_calls = 0
        self._evidence_cache.network_calls_by_namespace.clear()
        cache = BatchCache(shared_serp=self._serp_cache)
        semaphore = asyncio.Semaphore(options.max_concurrency)

        async def _process_with_semaphore(record: EnrichmentRecord) -> EnrichmentResult:
            async with semaphore:
                return await self._enrich_single(record, options, cache)

        # A record that arrives already enriched skips the whole pipeline — no
        # lookups, no rewrites, no batch consensus — and is echoed back as it
        # came. Only the rest are enriched.
        to_enrich = [i for i, r in enumerate(records) if not r.enriched]

        try:
            results = await asyncio.gather(
                *[_process_with_semaphore(records[i]) for i in to_enrich],
                return_exceptions=True,
            )

            enriched_results: list[EnrichmentResult] = []
            for i, res in zip(to_enrich, results):
                if isinstance(res, Exception):
                    logger.error(
                        "Unhandled exception for record %s: %s",
                        records[i].record_id,
                        str(res),
                    )
                    # Carry every original column through even on failure so
                    # the result workbook still round-trips the input row.
                    failed = _init_result(records[i])
                    failed["enrichment_status"] = "failed"
                    failed["error"] = str(res)
                    # This path never reaches finalise() — the record died
                    # before its return. Normalise it here so a fail-safe row
                    # is cased like every other row in the workbook.
                    normalise_output_fields(failed)
                    enriched_results.append(EnrichmentResult(**failed))
                else:
                    enriched_results.append(res)
            # A record whose enrichment raised is not marked enriched, so the
            # next run picks it up again instead of keeping what it returned.
            # The same holds for a record whose record call could not be made
            # (the model failed, the spend limit was reached): it ships what
            # the rules and the registries gave it, and is asked again on the
            # next run instead of being echoed back as finished.
            for res in enriched_results:
                res.enriched = res.error is None and res.resolver_call not in (
                    sol.FAILED,
                    sol.BUDGET,
                    sol.FROZEN_MISS,
                )

            # Fix 6 — batch consensus. Runs AFTER every record has been
            # finalised and BEFORE serialisation (and before the summary, so
            # the counts describe what actually ships). Field propagation
            # only: no record is merged, dropped or deduplicated here, and
            # `tier_used` is untouched. It raises no flag; it withdraws only
            # the codes its own write to `name1_enriched` falsified. See
            # enrichment/pipeline/batch_consensus.py. Only records enriched in this run
            # take part: an echoed record is never rewritten.
            consensus = apply_batch_consensus(enriched_results)

            by_index = dict(zip(to_enrich, enriched_results))
            final_results = [
                by_index[i] if i in by_index else echo_result(record)
                for i, record in enumerate(records)
            ]

            batch_ms = int((time.perf_counter() - batch_start) * 1000)
            # The status counts describe the records enrichment ran on;
            # echoed records are counted once, in `skipped`.
            summary = self._build_summary(enriched_results, batch_ms)
            summary.total = len(final_results)
            summary.skipped = len(final_results) - len(enriched_results)
            summary.consensus_groups = consensus.groups
            summary.consensus_records_updated = consensus.records_updated
            summary.consensus_conflicts = consensus.conflicts
            summary.consensus_fields_propagated = dict(consensus.fields_propagated)
            summary.consensus_flags_retracted = consensus.flags_retracted
            # Fold in the GLEIF/LEI per-batch telemetry. tier1_lei_count is
            # the number of records resolved by the LEI step (exact + fuzzy).
            summary.lei_attempts = self._lei_counts["attempts"]
            summary.lei_hits_exact = self._lei_counts["hits_exact"]
            summary.lei_hits_fuzzy = self._lei_counts["hits_fuzzy"]
            summary.lei_misses = self._lei_counts["misses"]
            summary.lei_errors = self._lei_counts["errors"]
            summary.tier1_lei_count = (
                self._lei_counts["hits_exact"] + self._lei_counts["hits_fuzzy"]
            )
            # Tier 1 re-lookup after canonicalisation.
            summary.tier1_retry_attempts = self._tier1_retry_counts["attempts"]
            summary.tier1_retry_hits_ror = self._tier1_retry_counts["hits_ror"]
            summary.tier1_retry_hits_lei = self._tier1_retry_counts["hits_lei"]
            # Fix 3 — page-read corroborator.
            summary.page_reads_attempted = self._page_counts["attempted"]
            summary.page_corroborated = self._page_counts[CORROBORATED]
            summary.page_contradicted = self._page_counts[CONTRADICTED]
            summary.page_name_mismatch = self._page_counts[NAME_MISMATCH]
            summary.page_fetch_unavailable = self._page_counts[FETCH_UNAVAILABLE]
            summary.page_no_identity = self._page_counts[NO_IDENTITY]
            summary.page_parked = self._page_counts[PARKED]
            summary.page_domains_withdrawn = self._page_counts["withdrawn"]
            summary.page_flags_cleared = self._page_counts["flag_cleared"]
            summary.page_mismatch_not_withdrawn = self._page_counts["mismatch_not_withdrawn"]
            summary.page_domains_accepted = self._page_counts["domain_accepted"]
            # Wikidata crosswalk lane. Maintained unconditionally, like the
            # page-read counters: WIKIDATA_TRACE gates the per-record JSON
            # line, not the aggregates, so a measurement run cannot end up
            # with silently-zero numbers because a flag was forgotten.
            for _key, _value in self._wikidata_counts.items():
                setattr(summary, f"wikidata_{_key}", _value)
            # Liveness lane, on the same unconditional footing.
            for _key, _value in self._liveness_counts.items():
                setattr(summary, f"liveness_{_key}", _value)
            # The Sol resolver: which design ran, what the record call cost,
            # and what was done with its answers.
            summary.resolver = "sol" if self._sol is not None else "legacy"
            if self._sol is not None:
                _calls = self._sol.counts
                summary.sol_calls = int(_calls.get("calls", 0))
                summary.sol_search_calls = int(_calls.get("search_calls", 0))
                summary.sol_plain_calls = int(_calls.get("plain_calls", 0))
                summary.sol_live_calls = int(_calls.get("live_calls", 0))
                summary.sol_cache_replays = int(_calls.get("cache_replays", 0))
                summary.sol_calls_failed = int(_calls.get("failed", 0))
                summary.sol_budget_refused = int(_calls.get("budget_refused", 0))
                summary.sol_cost_usd = round(float(_calls.get("cost_usd", 0.0)), 4)
                summary.sol_outcomes = dict(self._sol_counts)
            # Lookups the normalised cache key served that the old lowercased
            # key would have missed — i.e. API calls Step 1 saved outright.
            summary.routing_type_mismatch_count = sum(
                1 for r in final_results if r.routing_type_mismatch
            )
            summary.cache_hits_after_normalisation = (
                ror_normalised_hits() + lei_normalised_hits() + cache.normalised_hits
            )
            # Fix B — what this run had to go and get, and what a frozen run
            # went without. `evidence_network_calls == 0` on a warm second run
            # is the reproducibility gate's precondition: a run that called out
            # is not comparing the same evidence the first run saw.
            summary.evidence_cache_frozen = self._evidence_cache.frozen
            summary.evidence_network_calls = self._evidence_cache.network_calls
            summary.evidence_frozen_misses = self._evidence_cache.frozen_misses
            summary.evidence_cache_hits = self._evidence_cache.hits
            summary.registry_location_unconfirmed = registry_location_unconfirmed_count()
            summary.registry_agreement = registry_agreement_count()
            summary.evidence_network_calls_by_namespace = dict(
                sorted(self._evidence_cache.network_calls_by_namespace.items())
            )

            logger.info(
                "Batch complete: %d records, %d enriched, %d failed, "
                "%d skipped (already enriched) in %dms",
                summary.total,
                summary.enriched,
                summary.failed,
                summary.skipped,
                batch_ms,
            )

            return EnrichmentResponse(results=final_results, summary=summary)
        finally:
            # Release the cached AsyncOpenAI HTTP client cleanly so we
            # don't leave Python's GC to call aclose() at an arbitrary
            # later time — that's where the
            # `AsyncHttpxClientWrapper has no attribute '_transport'`
            # noise comes from on Python 3.13. Mocks expose aclose
            # only when present.
            aclose = getattr(self._llm_client, "aclose", None)
            if callable(aclose):
                try:
                    await aclose()
                except Exception as exc:  # noqa: BLE001
                    logger.info("LLM client aclose failed (non-fatal): %s", exc)
            # The record call's client, likewise. It is rebuilt on next use.
            sol_aclose = getattr(self._sol, "aclose", None)
            if callable(sol_aclose):
                try:
                    await sol_aclose()
                except Exception as exc:  # noqa: BLE001
                    logger.info("Sol client aclose failed (non-fatal): %s", exc)

    async def _maybe_resolve_website_bc(
        self,
        record: EnrichmentRecord,
        result: dict[str, Any],
        cache: BatchCache,
    ) -> None:
        """Run Path B (SERP) for any record type, then Path C (LLM)
        as a fallback. Idempotent — safe to call from any return path.

        Path A (ROR's links[].website) is written inline in the Tier 1
        block as soon as ROR matches; this helper handles the
        post-ROR fallback for both research institutions and
        companies. Confidence semantics:

        * Path B high   → ``website_url``, no website-specific flag.
        * Path B low    → ``website_url`` + flag for review.
        * Path C        → ``website_url`` + flag for review.

        Both paths hand their candidate to ``_apply_domain`` rather than
        writing the field: a SERP or LLM URL is a guess about which
        organisation owns a site, and the ownership guard is what decides
        whether it may be attributed. When the guard rejects it nothing is
        written, so the "verify this website" flag — which is about a website
        we wrote — does not fire either; the record carries
        ``domain-unverified`` instead.
        """
        # Idempotence: a candidate already resolved — or already rejected by
        # the guard — must not trigger a second round of lookups.
        if result.get("website_url") or result.get("domain_rejected"):
            return
        pp_name1 = result.get("_pp_name1")
        if not pp_name1 or not pp_name1.strip():
            return

        rec_type = result.get("routing_type")
        # Path B runs for any record type; the resolver builds the
        # appropriate query shape and applies TLD-based confidence.
        serp_res = await resolve_website_via_serp(
            record_id=record.record_id,
            name1=pp_name1,
            city=record.city,
            state=record.state,
            country=record.country,
            record_type=rec_type,
            search_client=self._search_client,
            cache=cache,
            trace=self._settings.website_trace,
            country_gate=self._settings.domain_country_gate_enabled,
        )
        if serp_res.url:
            # §3 — the lane no longer stops at the first refusal.
            #
            # Selection ranks candidates; it does not verify them, and the two
            # can disagree. On 13333947 the ranker preferred `labcorp.com`
            # over `orchard-labs.com` because `_significant_tokens` drops the
            # generic "lab", leaving the correct site's own `labs` label
            # looking like a foreign brand — so the guard was handed the wrong
            # candidate, declined it (correctly), and the lane gave up with a
            # right answer sitting at position 1 of the same SERP.
            #
            # Retrying costs nothing that was not already paid: every
            # candidate here comes from the SAME ranked order, and each one
            # goes through the SAME guard chain. Blacklisted hosts and rank-0
            # results were never in `alternates` to begin with. This adds
            # ATTEMPTS, never an acceptance route — a candidate the guard
            # refuses is still refused, and a record whose every candidate
            # fails ends exactly where it ended before.
            attempts: list[dict[str, Any]] = []
            for candidate_url in (serp_res.url, *serp_res.alternates)[:_DOMAIN_MAX_ATTEMPTS]:
                decision = _apply_domain(
                    result,
                    candidate_url,
                    serp_title=(serp_res.title if candidate_url == serp_res.url else None),
                    serp_url=candidate_url,
                    settings=self._settings,
                )
                attempts.append(
                    {
                        "host": extract_domain(candidate_url) or candidate_url,
                        "verdict": "accepted" if decision.accepted else "refused",
                        "reason": decision.verified_by or decision.rejected_by,
                        "candidate": decision.candidate,
                    }
                )
                # No provenance flag. "Resolved by SERP with low confidence"
                # described where the URL came from, not whether it belongs to
                # this organisation — which is the question `_apply_domain`'s
                # ownership guard already answers, and answers with evidence.
                # A candidate it cannot tie to the record is not written at
                # all and raises `domain-unverified` instead.
                if decision.accepted:
                    break
            else:
                # Every candidate refused. `_apply_domain` records each
                # refusal as `_domain_unverified`, so the marker now names the
                # LAST — the worst-ranked — candidate tried, and that is what
                # ships and what the page read examines. Measured: the first
                # cut of this retry moved 23 rows onto a worse domain
                # (`merck.com` -> `merckhelps.com`, `rowan.edu` ->
                # `medschoolinsiders.com`), because walking the list quietly
                # rewrote which candidate the record was about.
                #
                # So the marker goes back to the ranker's own first choice,
                # which is exactly what shipped before the retry existed, and
                # the ordered list is carried forward for the page read — the
                # one stage that can tell these candidates apart with evidence
                # rather than with a host-token heuristic.
                refused = [a["candidate"] for a in attempts if a.get("candidate")]
                if refused:
                    result["_domain_unverified"] = refused[0]
                    result["_domain_candidates"] = refused
            if len(attempts) > 1:
                # Only a multi-candidate decision needs explaining; a single
                # attempt is already fully described by the Path B trace.
                website_trace_logger.info(
                    json.dumps(
                        {
                            "record_id": record.record_id,
                            "step": "domain_candidate_retry",
                            "name1": pp_name1,
                            "attempts": attempts,
                        },
                        default=str,
                    )
                )
            return

        # Path C: LLM fallback when SERP returned nothing usable.
        llm_res = await infer_website_via_llm(
            record_id=record.record_id,
            name1=pp_name1,
            city=record.city,
            state=record.state,
            country=record.country,
            llm_client=self._llm_client,
            trace=self._settings.website_trace,
            country_gate=self._settings.domain_country_gate_enabled,
        )
        if llm_res.url:
            # Path C has no search evidence to offer — an LLM-inferred URL
            # stands or falls on name similarity / the record's own email.
            # Same rule as Path B: an accepted candidate cleared the
            # ownership guard, so its provenance is not itself a doubt.
            _apply_domain(result, llm_res.url, settings=self._settings)

    async def _resolve_final_url_cached(
        self,
        website: str,
        cache: BatchCache,
    ) -> str | None:
        """Follow *website*'s redirect chain once, memoised for the batch.

        Two callers want this and want different things from it: the
        department probe needs the landing HOST (§5e/§5f), the liveness lane
        needs its registrable DOMAIN. Resolving once and letting each derive
        its own answer is why this returns the raw final URL rather than
        either of those — a second caller reading the first's computed base
        would be consuming a decision instead of the evidence behind it.

        A failed resolution is cached as ``None`` and not retried: a host that
        did not answer for the probe will not answer for the liveness check
        either, and re-asking would cost one dead connection per stage.
        """
        if cache.has_resolved_final(website):
            return cache.get_resolved_final(website)
        try:
            final = await self._page_fetcher.resolve_final_url(website)
        except Exception:  # noqa: BLE001 — a redirect failure is never fatal
            logger.debug("Orchestrator._resolve_final_url_cached: exception ignored", exc_info=True)
            final = None
        cache.set_resolved_final(website, final)
        return final

    async def _resolve_probe_base(
        self,
        result: dict[str, Any],
        registrable: str,
        cache: BatchCache,
    ) -> str:
        """§5e/§5f: the base host the department probe keys off.

        Follows the institution website's redirect chain once (ROR's stale
        ``dur.ac.uk`` → live ``durham.ac.uk``) and, when the institution host is
        itself a subdomain (``gc.cuny.edu``), uses the FULL host so
        ``site:gc.cuny.edu`` does not leak other CUNY campuses. Cached per batch
        (one resolution per institution). Falls back to the registrable domain.
        """
        # The RAW candidate URL, not the canonical https://<domain>: §5e needs
        # the real host (asrc.gc.cuny.edu) so site: restriction doesn't leak
        # other campuses, and §5f needs the original link to follow its
        # redirect chain.
        website = (
            result.get("_website_raw") or result.get("website_url") or ""
        ).strip() or f"https://{registrable}/"
        cached = cache.get_resolved_host(website)
        if cached is not None:
            return cached

        base = registrable
        final = await self._resolve_final_url_cached(website, cache)
        if final:
            host = (urlparse(final).hostname or "").lower()
            for pref in ("www.", "web."):
                if host.startswith(pref):
                    host = host[len(pref) :]
            if host:
                final_registrable = extract_domain(final) or host
                if final_registrable and final_registrable != registrable:
                    base = final_registrable  # §5f: redirect landed on a new domain
                else:
                    base = host  # §5e: subdomain (or == registrable)
        cache.set_resolved_host(website, base)
        if base != registrable:
            logger.info(
                "[%s] dept probe base resolved: %s → %s",
                result.get("record_id"),
                registrable,
                base,
            )
        return base

    async def _probe_department_url(
        self,
        record_id: str,
        result: dict[str, Any],
        cache: BatchCache,
    ) -> None:
        """Find the unit's web host and write it to
        ``result["department_domain"]``.

        Scores every candidate host against significant tokens drawn
        from the cleaned name2 phrase, so the probe doesn't blindly
        accept the first non-base host (which produced wrong answers
        like ``professorships.jhu.edu`` for Radiology or
        ``inside.fpm.wisc.edu`` for the Candelario Lab).

        Strategy:

        1. **Homepage scrape** — fetch ``https://<domain>/`` /
           ``website_url``; score each outgoing link.
        2. **SERP fallback** — ``<cleaned_name2> site:<domain>``; score
           each result.

        Scoring per candidate (host_prefix = host with the institution
        base stripped):

        * +3 if any significant token appears in *host_prefix*
        * +1 if any significant token appears in the URL path
        * +1 if any significant token appears in the link text / title
        * Generic admin hosts (``professorships``, ``inside``, ``news``,
          …) are forcibly scored 0 so they can never win.

        The highest-scoring candidate (>0) wins. Ties go to the first
        encountered. No usable candidate → ``department_domain``
        stays null.

        Gates: name2 present + institution domain known + name2 names a
        unit — not a desk, a facility word, an address, a granular unit
        or a legal entity. Granular units (labs, groups, centres) are
        skipped — they're too fine-grained for a domain probe; a lab's
        web home requires lab_resolver, not a SERP guess.

        Any organisation type. The probe does not infer a department; it
        looks up the web home of the unit Name 2 already names, and every
        candidate must verify against that unit's own words. A division of
        a national lab, a county department or a company's technology
        centre has one as surely as a university department does. What
        separates them is what Name 2 holds, which the gates below test —
        not what kind of organisation Name 1 is.
        """
        if result.get("department_domain"):
            return
        base = (result.get("domain") or "").strip().lower()
        if not base:
            return
        name2 = (
            (result.get("name2_enriched") or "").strip()
            # Not the supplied value when the Sol stage moved the line out of
            # the name block: there is no department left to find a site for.
            or (
                ""
                if "name2" in (result.get("_sol_cleared") or ())
                else (result.get("name2_original") or "").strip()
            )
        )
        if not name2:
            return
        # A unit Tier 3 invented for a blank input slot, which finalise will
        # drop (item 6c): there is no unit to find a web home for. Company
        # and unresolved records fall to Tier 3 far more often than
        # universities do, so this matters more since the probe stopped being
        # research-only.
        if _is_droppable_tier3_guess(result, "name2"):
            logger.info(
                "[%s] dept domain probe: skipped (Tier 3 guess finalise drops, name2=%r)",
                record_id,
                name2,
            )
            return
        # §5a: an administrative desk (accounts payable, finance, …) has no
        # department web home and its search_term_2 is "ADMIN" regardless — skip
        # BEFORE any page fetch or SERP call.
        if is_admin_unit(name2):
            logger.info(
                "[%s] dept domain probe: skipped (admin unit name2=%r)",
                record_id,
                name2,
            )
            return
        # A phrase whose every token is a facility function or a scope
        # qualifier ("Central Warehouse", "Main Plant", "Corporate
        # Headquarters") is not a department either — there is no
        # warehouse.university.edu to find, and the SERP query would match
        # every large employer in the country. Same test that empties
        # search_term_2 for these rows; skipped BEFORE any fetch, as above.
        if identifies_nothing(name2, result):
            logger.info(
                "[%s] dept domain probe: skipped (name2 identifies nothing %r)",
                record_id,
                name2,
            )
            return
        # An address or pure location fragment that a tier dropped into name2
        # ("104 Rhines Hall", "Annex D Pod 2") is NOT a department. The
        # name→street cleanup (address stage / finalise) moves it out, but
        # that runs after this probe — so guard here too. Skipping spends no
        # SERP call and avoids resolving a wrong "department" for a building.
        _name2_addrs, _name2_rem = extract_addresses(name2)
        if (_name2_addrs and not _name2_rem.strip()) or location_fragment(name2):
            logger.info(
                "[%s] dept domain probe: skipped (name2 is an address/location fragment %r)",
                record_id,
                name2,
            )
            return
        if is_granular_unit(name2):
            logger.info(
                "[%s] dept domain probe: skipped (granular unit name2=%r)",
                record_id,
                name2,
            )
            return
        # A legal entity or a trading name ("Billerud Quinnesec LLC",
        # "DBA Microsemi Lowell", "Solutions of Sandia LLC" — the rest of a
        # Name 1 cut at the column) is a company, not a unit of this one.
        # Probed, its own site on a subdomain would verify and ship as the
        # organisation's department.
        if _names_a_legal_entity(name2):
            logger.info(
                "[%s] dept domain probe: skipped (legal entity name2=%r)",
                record_id,
                name2,
            )
            return

        # Strip donor-name prefix ("Russell H. Morgan Department of
        # Radiology and Radiological Science" → "Radiology and
        # Radiological Science"). Without this, donor names contribute
        # noise tokens that match unrelated faculty pages.
        core = extract_dept_core(name2) or name2
        cleaned = clean_name2_phrase(core) or core
        tokens = _significant_dept_tokens(cleaned)
        acronym = derive_acronym(cleaned)
        # §5i: what a host has to name to earn the column. Same tokens plus
        # the acronym in both spellings — the stages that score a candidate
        # test the host against `tokens`/`acronym` themselves; this is the
        # set the unscored stages (2b, 3) and the emit point test against.
        needles = _dept_needles(name2)
        if not tokens and not acronym:
            logger.info(
                "[%s] dept domain probe: no significant tokens/acronym in %r (core=%r)",
                record_id,
                cleaned,
                core,
            )
            return

        # §5e/§5f: resolve the base the probe keys off — follow the institution
        # website's redirect once (dur.ac.uk → durham.ac.uk) and use the FULL
        # host when the institution is itself a subdomain (gc.cuny.edu). `base`
        # was the registrable domain up to here; every stage below now keys off
        # the resolved value.
        base = await self._resolve_probe_base(result, base, cache)

        def _host_of(url: str) -> str | None:
            try:
                host = (urlparse(url).hostname or "").lower()
            except Exception:
                logger.debug(
                    "Orchestrator._probe_department_url._host_of: exception ignored", exc_info=True
                )
                return None
            if not host:
                return None
            if host.startswith("www."):
                host = host[4:]
            if host == base:
                return None
            return host

        # ── 0) GET-probe + verify candidate subdomains ────────────────
        # Construct candidate subdomains from the acronym and the
        # longest tokens, fetch each, and verify the page actually
        # describes this department (title/h1 must mention the dept
        # phrase or two of its significant tokens). This is what
        # rejects ``science.mit.edu`` for "Computer Science" — that
        # host resolves fine, but its title is "MIT School of Science"
        # and doesn't reference "Computer Science" specifically.
        candidates: list[str] = []
        if acronym and 2 <= len(acronym) <= 6:
            candidates.append(acronym.lower())
        sorted_tokens = sorted(
            (t for t in tokens if len(t) >= 4),
            key=len,
            reverse=True,
        )
        for tok in sorted_tokens[:2]:
            tok_l = tok.lower()
            if tok_l not in candidates:
                candidates.append(tok_l)
            # Departments often use an abbreviated subdomain
            # ("chem" ← "chemistry", "phys" ← "physics", "math" ←
            # "mathematics"). Probe short prefixes of the token too.
            for plen in (4, 3):
                if len(tok_l) > plen:
                    pref = tok_l[:plen]
                    if pref not in candidates:
                        candidates.append(pref)

        hosts_to_probe = [
            f"{c}.{base}" for c in candidates if not _host_prefix_is_generic(f"{c}.{base}", base)
        ]
        if hosts_to_probe:
            verified = await asyncio.gather(
                *(self._verify_candidate_host(h, cleaned, tokens, acronym) for h in hosts_to_probe),
                return_exceptions=True,
            )
            for host, ok in zip(hosts_to_probe, verified):
                if ok is True:
                    result["department_domain"] = host
                    logger.info(
                        "[%s] dept domain via verified probe: %s",
                        record_id,
                        host,
                    )
                    return

        # ── 1) Homepage scrape ────────────────────────────────────────
        # Raw candidate first — the real institution host links to its
        # departments; the canonical https://<domain> may not.
        homepage = result.get("_website_raw") or result.get("website_url") or f"https://{base}/"
        try:
            links = await self._page_fetcher.fetch_outgoing_links(
                homepage,
                base,
            )
        except Exception as exc:
            logger.info(
                "[%s] dept domain probe: homepage fetch failed (%s): %s",
                record_id,
                homepage[:80],
                exc,
            )
            links = []

        # Rank homepage links by score (high to low) and verify in
        # order — top scorer wins only if its page is actually about
        # this department. Without this, false positives like
        # ``aas.princeton.edu`` for "Astrophysical Sciences" (host
        # ``aas`` substring-contains acronym ``AS``) sneak through
        # even when the page is African American Studies.
        scored: list[tuple[int, str]] = []
        seen_hosts: set[str] = set()
        for text, link_url in links:
            host = _host_of(link_url)
            if not host or host in seen_hosts:
                continue
            try:
                path = urlparse(link_url).path or ""
            except Exception:
                logger.debug("Orchestrator._probe_department_url: exception ignored", exc_info=True)
                path = ""
            score = _score_dept_candidate(
                host,
                base,
                path,
                text,
                tokens,
                acronym,
            )
            if score > 0:
                scored.append((score, host))
                seen_hosts.add(host)
        # Fix C(1) — (score DESC, canonical id ASC). `sort(reverse=True)` on
        # the raw tuple ordered hosts DESCENDING within a score tier, which is
        # deterministic but arbitrary; the rule is ascending canonical id.
        scored.sort(key=lambda t: (-t[0], t[1]))
        for score, host in scored[:5]:
            if await self._verify_candidate_host(
                host,
                cleaned,
                tokens,
                acronym,
            ):
                result["department_domain"] = host
                logger.info(
                    "[%s] dept domain via homepage: %s (score=%d, verified)",
                    record_id,
                    host,
                    score,
                )
                return

        # ── 2) SERP fallback (site-restricted) ────────────────────────
        # Strict scoring picks dept subdomains of the institution
        # (e.g. ``eecs.mit.edu`` for CS via the ``cs`` acronym
        # substring in ``eecs``). Top scorer must verify before win.
        query = f"{cleaned} site:{base}"
        probe_country = result.get("country_region_key") or result.get("country")
        try:
            serp_results = await cached_serp(
                cache,
                self._search_client,
                query,
                num_results=5,
                country=probe_country,
            )
        except Exception as exc:
            logger.info(
                "[%s] dept domain probe: SERP failed: %s",
                record_id,
                exc,
            )
            serp_results = []

        scored = []
        seen_hosts = set()
        for sr in serp_results:
            host = _host_of(sr.url)
            if not host or host in seen_hosts:
                continue
            try:
                path = urlparse(sr.url).path or ""
            except Exception:
                logger.debug("Orchestrator._probe_department_url: exception ignored", exc_info=True)
                path = ""
            score = _score_dept_candidate(
                host,
                base,
                path,
                sr.title or "",
                tokens,
                acronym,
            )
            if score > 0:
                scored.append((score, host))
                seen_hosts.add(host)
        # Fix C(1) — same total order as the homepage scan above.
        scored.sort(key=lambda t: (-t[0], t[1]))
        for score, host in scored[:5]:
            if await self._verify_candidate_host(
                host,
                cleaned,
                tokens,
                acronym,
            ):
                result["department_domain"] = host
                logger.info(
                    "[%s] dept domain via SERP: %s (score=%d, verified) for name2=%r",
                    record_id,
                    host,
                    score,
                    name2,
                )
                return

        # ── 2b) Path-based official page (no new SERP call) ───────────
        # Some institutions host the department at a PATH on the main or a
        # faculty domain ("clas.ufl.edu/chemistry") rather than a dedicated
        # subdomain. The subdomain scan above skips those (host == base).
        # Reuse the site:-restricted results already fetched: accept the
        # FULL URL — including path — of the first on-domain result whose
        # path/title carries the dept tokens AND whose page verifies.
        needles: set[str] = set(tokens)
        if acronym and len(acronym) >= 2:
            needles.add(acronym.lower())
        # §5b/§5c: collect the on-domain path candidates, DROP any whose path is
        # non-department content (news/events/archive), and rank by canonicality
        # (a shallow department landing page beats a deep dated sub-page) before
        # verifying — so an archived event URL no longer ties a landing page.
        path_candidates: list[tuple[int, str, int]] = []
        org_domain = (result.get("domain") or "").strip().lower()
        for idx, sr in enumerate(serp_results):
            try:
                parsed = urlparse(sr.url)
            except Exception:
                logger.debug("Orchestrator._probe_department_url: exception ignored", exc_info=True)
                continue
            host = (parsed.hostname or "").lower()
            if host.startswith("www."):
                host = host[4:]
            if not (host == base or host.endswith("." + base)):
                continue
            if host == org_domain:
                # The path is the only thing distinguishing this candidate
                # from the institution itself, and `finalise` strips it — so
                # the winner would ship as the Domain column verbatim. Skip
                # rather than short-circuit the probe on a value that cannot
                # survive canonicalisation. Compared against the record's
                # `domain`, not `base`: when §5e resolved the base to a
                # subdomain (gc.cuny.edu) a page at that host DOES stay
                # distinct from the registrable domain and is kept.
                continue
            if _host_prefix_is_generic(host, base):
                continue  # newsroom/admin host — the path can't redeem it
            # §5i: the path is dropped at the emit point, so a host that does
            # not name the unit ships as the service that hosts the page — a
            # repository, a course catalogue, a library guide. The path can no
            # more redeem those than it can redeem a newsroom host. Checked
            # while collecting, so no verification fetch is spent on a
            # candidate that cannot survive canonicalisation.
            if not _host_names_the_unit(host, org_domain, needles):
                continue
            path = (parsed.path or "").strip("/")
            if not path:
                continue  # bare domain handled by the host scan above
            if _path_is_generic(path):
                continue  # §5b: news/events/archive path — not a dept home
            hay = re.sub(r"[/\-_]+", " ", path).lower() + " " + (sr.title or "").lower()
            if not any(n in hay for n in needles):
                continue
            # Fix C(1) — lowest canonicality penalty first, then the URL as
            # the canonical id. The SERP index used to be the tiebreak, which
            # made the winner depend on the order the search API returned
            # equally-canonical paths in.
            path_candidates.append((_path_canonicality_penalty(path), sr.url, idx))
        path_candidates.sort(key=lambda t: (t[0], t[1]))
        for _penalty, cand_url, _idx in path_candidates:
            if await self._verify_candidate_url(cand_url, cleaned, tokens, acronym):
                result["department_domain"] = cand_url
                logger.info(
                    "[%s] dept domain via on-domain path page: %s for name2=%r",
                    record_id,
                    cand_url,
                    name2,
                )
                return

        # ── 3) SERP fallback (no site:) — cross-domain departments ────
        # Some institutions host their dept on a brand domain
        # (hopkinsmedicine.org for JHU medical departments). The
        # site:-filtered query above can't see those. Run an unrestricted
        # SERP and verify each candidate by fetching the page.
        # This is a SECOND SERP call per record, so it is opt-in: when
        # DEPT_PROBE_CROSS_DOMAIN is off (default) the probe stops here at
        # one SERP call and leaves department_domain null for the
        # cross-domain case rather than spending another query.
        if not self._settings.dept_probe_cross_domain:
            logger.info(
                "[%s] dept domain probe: cross-domain fallback disabled — "
                "stopping at one SERP call",
                record_id,
            )
            return
        name1 = (result.get("name1_enriched") or result.get("name1_original") or "").strip()
        if name1:
            query2 = f"{cleaned} {name1}"
        else:
            query2 = cleaned
        try:
            serp_results2 = await cached_serp(
                cache,
                self._search_client,
                query2,
                num_results=5,
            )
        except Exception as exc:
            logger.info(
                "[%s] dept domain probe: no-site SERP failed: %s",
                record_id,
                exc,
            )
            serp_results2 = []

        for sr in serp_results2:
            host = _host_of(sr.url)
            if not host:
                continue
            if _is_third_party_host(host):
                continue
            if _host_prefix_is_generic(host):
                continue
            # §5i: a cross-domain host earns the column the same way an
            # on-domain one does — by naming the unit. Without this the
            # highest-ranking result for "<department> <institution>" is the
            # parent brand's own homepage (`massgeneralbrigham.org` for a
            # Brigham and Women's department), which verifies on the page body
            # and names the unit nowhere.
            if not _host_names_the_unit(
                host,
                result.get("domain"),
                needles,
            ):
                continue
            # Verify the page actually describes this dept before
            # accepting a cross-domain host.
            if await self._verify_candidate_host(
                host,
                cleaned,
                tokens,
                acronym,
            ):
                result["department_domain"] = host
                logger.info(
                    "[%s] dept domain via cross-domain SERP: %s for name2=%r",
                    record_id,
                    host,
                    name2,
                )
                return

        logger.info(
            "[%s] dept domain probe: no host matched for name2=%r core=%r tokens=%s acronym=%r",
            record_id,
            name2,
            core,
            sorted(tokens),
            acronym,
        )

    async def _verify_candidate_host(
        self,
        host: str,
        cleaned_phrase: str,
        tokens: set[str],
        acronym: str | None,
    ) -> bool:
        """Verify ``https://<host>/`` describes the department."""
        return await self._verify_candidate_url(
            f"https://{host}/",
            cleaned_phrase,
            tokens,
            acronym,
        )

    async def _verify_candidate_url(
        self,
        url: str,
        cleaned_phrase: str,
        tokens: set[str],
        acronym: str | None,
    ) -> bool:
        """Fetch *url* and verify the page actually describes the department.

        A page passes verification when EITHER:
        * the full *cleaned_phrase* appears in title/h1/breadcrumb, OR
        * at least 2 significant needles (tokens + acronym) appear there
          (or 1 needle, when only one is available).

        This rejects pages that resolve but don't describe the dept
        (e.g. ``science.mit.edu`` is the School of Science, not the
        Computer Science department).
        """
        try:
            page = await self._page_fetcher.fetch_page_content(url)
        except Exception:
            logger.debug("Orchestrator._verify_candidate_url: exception ignored", exc_info=True)
            return False
        if page is None or page.is_empty():
            return False

        text = " ".join(
            [
                (page.page_title or ""),
                (page.h1 or ""),
                (page.breadcrumb or ""),
            ]
        ).lower()
        if not text.strip():
            return False

        if cleaned_phrase and cleaned_phrase.strip():
            phrase = cleaned_phrase.strip().lower()
            if len(phrase) >= 4 and phrase in text:
                return True

        needles: set[str] = set(tokens)
        if acronym and len(acronym) >= 2:
            needles.add(acronym.lower())
        if not needles:
            return False
        # §5d: accept morphological variants, not just the literal token, so
        # physics.nist.gov ("Physical Measurement Laboratory") verifies for a
        # "Physics" needle. A text word matches a needle when _seg_matches_needle
        # holds (substring / one a full prefix of the other — "chem" ← "chemistry")
        # OR they share a ≥5-char leading prefix ("physic"al ← "physic"s). The
        # needle-count thresholds are unchanged (≥2, or ≥1 for a single needle),
        # so science.mit.edu still fails a Computer Science query.
        text_words = re.findall(r"[a-z]+", text)

        def _needle_hit(n: str) -> bool:
            for w in text_words:
                if _seg_matches_needle(w, n):
                    return True
                i = 0
                while i < len(w) and i < len(n) and w[i] == n[i]:
                    i += 1
                if i >= 5:
                    return True
            return False

        matches = sum(1 for n in needles if _needle_hit(n))
        if len(needles) == 1:
            return matches >= 1
        return matches >= 2

    async def _resolve_person_affiliation(
        self,
        result: dict[str, Any],
        record: EnrichmentRecord,
        contact: str,
        pp_name2: str | None,
        start: float,
        cache: BatchCache,
    ) -> EnrichmentResult:
        """Stage 2b: find a person-only contact's institution + department.

        Runs a grounded web lookup, CONFIRMS the proposed institution against
        ROR in the record's country, and — only on confirmation — writes
        Name 1 (ROR's official name), the registry id/domain/website, and the
        department (via Tier 2A on the confirmed domain, falling back to the
        web-proposed department). Everything is flagged for review. On any
        failure the contact is kept, Name 1 is left empty, and the record is
        flagged for a manual lookup. ALWAYS short-circuits — Tier 3 never runs
        for these records, so it can neither fabricate nor overwrite.
        """
        if result.get("_sol_ctx") is not None:
            # The Sol resolver: the record call finds the person's employer
            # (web search on). Everything below is unchanged — ROR must
            # confirm the institution in the record's country, and only ROR's
            # name, identifier and website are written.
            affil = await self._sol_person_affiliation(record, result, contact)
        else:
            affil = await run_person_affiliation(
                contact=contact,
                city=record.city,
                region=record.state,
                country=record.country,
                email=result.get("email_enriched") or record.email,
                search_client=self._search_client,
                llm_client=self._llm_client,
                settings=self._settings,
                cache=cache,
            )

        confirmed = None
        if affil.institution and affil.confidence in ("high", "medium"):
            country_code = country_to_iso_code(record.country)
            try:
                confirmed = await self._ror_client.call(
                    affil.institution,
                    country_code=country_code,
                    country=record.country,
                    city=record.city,
                    state=record.state,
                )
            except Exception:
                logger.exception(
                    "[%s] person_affiliation: ROR confirm failed",
                    record.record_id,
                )
                confirmed = None
        _log_registry_rejections(result, "ror", confirmed)

        if confirmed and confirmed.get("matched"):
            official = (confirmed.get("official_name") or affil.institution).strip()
            # The chain is what makes this defensible: a search on the person,
            # a page fetch, a model that named their institution, and ROR
            # confirming that institution in the record's country. Four tools,
            # one value — not four competing sources.
            _affil_chain = ("serp", "fetch", "llm_person_affiliation", "ror")
            _write(
                result,
                "name1_enriched",
                official,
                Evidence(
                    producer_chain=_affil_chain,
                    tier=1,
                    confidence_scale=ROR_LOCAL,
                    confidence_value=confirmed.get("score"),
                    evidence_ref={
                        "ror_id": confirmed.get("ror_id"),
                        "proposed_by_llm": affil.institution,
                        "llm_confidence": affil.confidence,
                        "prompt_version": (
                            sol.PROMPT_VERSION
                            if result.get("_sol_ctx") is not None
                            else PERSON_AFFILIATION_PROMPT_VERSION
                        ),
                        "deployment": (
                            self._sol.deployment
                            if result.get("_sol_ctx") is not None and self._sol
                            else self._settings.openai_model
                        ),
                        # The constant, not a literal — a provenance record
                        # that can disagree with the request it describes is
                        # worse than no record.
                        "temperature": LLM_TEMPERATURE,
                        "seed": LLM_SEED if seed_supported() else None,
                    },
                    rule_id="person-affiliation:ror-confirmed",
                ),
            )
            _write(
                result,
                "ror_id",
                confirmed.get("ror_id"),
                registry_evidence(
                    "ror",
                    confirmed.get("ror_id"),
                    rule_id="person-affiliation:ror-confirmed",
                ),
            )
            result["tier_used"] = 1
            # Name/id/domain are ROR's; the affiliation origin (web lookup on the
            # contact) is recorded in flag_reason. Confidence is capped at medium
            # because the person→org link came from the web, not the registry.
            result["source"] = "ROR"
            result["confidence"] = "medium"
            result["_ror_is_research"] = bool(confirmed.get("is_research_institution"))
            result["routing_type"] = (
                "research_institution" if confirmed.get("is_research_institution") else "company"
            )
            # ROR-confirmed in the record's country — registry provenance, so
            # the ownership guard passes on condition 1.
            domain = _apply_domain(
                result,
                confirmed.get("website"),
                registry="ROR",
                settings=self._settings,
            ).domain
            if confirmed.get("acronym") and confirmed["acronym"].strip():
                result["_ror_acronym"] = confirmed["acronym"].strip()

            # Department: prefer a Tier 2A lookup on the CONFIRMED domain (the
            # contact searched on the institution's own site), fall back to the
            # web-proposed department.
            #
            # Academic institutions only — the same Name 1 check as the main
            # Tier 2A gate and the UC 13 lab lookup. The institution, id and
            # domain above are written for any org type; a department is not
            # looked for, and the one the affiliation lookup proposed is not
            # written, when the confirmed org is an agency, hospital or company.
            academic = looks_like_university_or_research_institute(official)
            department = affil.department if academic else None
            if academic and is_blank(pp_name2) and domain:
                try:
                    t2a = await run_tier2a(
                        record.record_id,
                        contact=contact,
                        institution=official,
                        domain=domain,
                        name2=None,
                        name3=None,
                        search_client=self._search_client,
                        page_fetcher=self._page_fetcher,
                        llm_client=self._llm_client,
                        cache=cache,
                        settings=self._settings,
                    )
                    if t2a.name2_enriched:
                        department = t2a.name2_enriched
                except Exception:
                    logger.exception(
                        "[%s] person_affiliation: Tier 2A dept lookup failed",
                        record.record_id,
                    )
            if department and is_blank(pp_name2):
                _write(
                    result,
                    "name2_enriched",
                    department,
                    llm_evidence(
                        ("serp", "fetch", "llm_tier2a"),
                        tier=2,
                        prompt_version=TIER2A_PROMPT_VERSION,
                        deployment=self._settings.openai_model,
                        self_reported=affil.confidence,
                        rule_id="person-affiliation:department",
                    ),
                )

            # No flag. The affiliation was confirmed against ROR through the
            # same country and distinctive-token guards as any other Tier 1
            # match, and the record leaves with the registry's official name,
            # its id and its domain — evidence a reviewer can audit.
            result["_pp_name1"] = official
            logger.info(
                {
                    "record_id": record.record_id,
                    "step": "person_affiliation_confirmed",
                    "contact": contact,
                    "institution": official,
                    "department": result.get("name2_enriched"),
                }
            )
        else:
            result["_ev_person_unresolved"] = True
            result["_pp_name1"] = None
            logger.info(
                {
                    "record_id": record.record_id,
                    "step": "person_affiliation_unresolved",
                    "contact": contact,
                    "proposed": affil.institution,
                    "confidence": affil.confidence,
                }
            )

        # The Sol resolver states the outcome. This lane never set a status,
        # so a record whose employer ROR had just confirmed shipped the
        # `failed` default — a pipeline error, "investigate" downstream — and
        # so did one that simply could not be resolved. (The previous design
        # is left exactly as it was.)
        if (
            result.get("_sol_ctx") is not None
            and result.get("enrichment_status") == "failed"
            and not result.get("error")
        ):
            result["enrichment_status"] = (
                "enriched" if confirmed and confirmed.get("matched") else "unresolved"
            )

        return await self._finalise_and_return(result, start, record, cache)

    def _apply_grounded(
        self,
        result: dict[str, Any],
        grounded: GroundedResult,
        *,
        prompt_version: str | None = None,
        deployment: str | None = None,
    ) -> None:
        """Transfer the grounded lane's outcome into the result dict.

        The lane's counterpart to :func:`_apply_tier3`, and it sits at the
        same point in the pipeline — so ``tier_used`` stays 3 even when a
        registry answered. That is deliberate: the record reached the
        last-resort position, and reporting it as a Tier 1 hit would inflate
        the tier distribution the evaluation reads. What separates the three
        outcomes is ``source``, which is where it belongs.

        The lane's own ``origin`` vocabulary maps onto the result's closed
        ``source`` vocabulary here, and nowhere else::

            ror  → "ROR"        lei → "gleif"
            serp → "SERP+LLM"   llm → "LLM"

        A registry hit is written TWICE, in that order: the model's canonical
        name first, then the registry's official name over it. The final value
        and its provenance scalar come from the last write, so the column
        reads ``ror:verified``; the earlier event is what shows a reviewer
        that a model proposed the query — the same two-event shape Fix 2's
        Tier 1 retry already uses, and the only one the confidence grammar
        permits (a ``+llm`` witness can never carry a value to ``verified``,
        by hard rule 1).
        """
        result["tier_used"] = 3
        # The Sol resolver hands in its own prompt version and deployment: the
        # answer came from the record call, not from this lane's reader.
        deployment = deployment or self._settings.openai_model
        prompt_version = prompt_version or GROUNDED_RESOLVER_PROMPT_VERSION
        wrote: list[GroundedProposal] = []

        for proposal in (grounded.name1, grounded.name2):
            if proposal is None:
                continue
            field = proposal.field
            # The value the lane was actually ASKED about. For a record whose
            # name overflowed its column, UC 0 rejoins the halves before any
            # tier runs, and the merged string is what the model answered on
            # — so the merged string is what its answer must be judged
            # against. Reading the raw slot here compares the reply to a
            # fragment: "Novartis Inst for BioMedical" against "Novartis
            # Institute for Biomedical Research Inc." makes "Research" look
            # invented, and the gate refuses the very name it asked for.
            incumbent = (
                (
                    (result.get("_lane_inputs") or {}).get("name1")
                    or result.get("_pp_name1")
                    or result.get("name1_original")
                )
                if field == "name1"
                else _comparison_incumbent(result, field)
            )

            # §2 — one gate, recomputed here, for a registry name and a model
            # name alike. The lane already asked the identity question; asking
            # it again at the write point is what makes "nothing is written
            # unchecked" a property of the write rather than a promise each
            # lane keeps separately.
            decision = name_gate.evaluate(
                result,
                field,
                proposal.value,
                incumbent=incumbent,
                street=result.get("street1_original"),
                country=result.get("country_region_key") or result.get("country"),
                registry=proposal.registry,
                from_registry=proposal.from_registry,
                exact_name_match=_same_name_text(incumbent, proposal.value),
                settings=self._settings,
            )
            if not decision.allow:
                self._name_counts[
                    "gate_rejected_registry" if proposal.from_registry else "suggestion_only"
                ] += 1
                result.setdefault("_ev_name_suggestion", {})[field] = (
                    decision.suggestion or proposal.value
                )
                _note_suggestion(
                    result,
                    field=field,
                    value=decision.suggestion or proposal.value,
                    lane="ror" if proposal.from_registry else "grounded",
                    reason=str(decision.reason or "refused"),
                )
                logger.info(
                    {
                        "record_id": result.get("record_id"),
                        "step": "name_gate_refused_grounded",
                        "field": field,
                        "reason": decision.reason,
                        "candidate": proposal.value,
                    }
                )
                continue
            result.setdefault("_ev_name_verdict", {})[field] = decision.verdict
            if decision.verdict == VERDICT_UNDECIDABLE:
                self._name_counts["flagged_undecidable"] += 1
            if proposal.self_reported == "low":
                self._name_counts["flagged_low"] += 1
            self._name_counts["llm_name_written"] += 1

            # The model's claim, recorded whether or not a registry then
            # confirmed it. On the non-registry paths this IS the write; on
            # the registry path it is the audit trail behind the query.
            _write(
                result,
                f"{field}_enriched",
                proposal.proposed
                if field == "name1"
                else _keep_unit_construction(result, field, proposal.proposed),
                llm_evidence(
                    ("serp", "fetch", "llm_grounded")
                    if proposal.evidence_index is not None
                    else ("llm_grounded",),
                    tier=3,
                    prompt_version=prompt_version,
                    deployment=deployment,
                    self_reported=proposal.self_reported,
                    source_url=proposal.source_url,
                    rule_id=f"grounded:{field}-canonical",
                    extra={
                        "input_value": incumbent,
                        "evidence_index": proposal.evidence_index,
                        "query": grounded.query,
                    },
                ),
            )

            if proposal.from_registry and proposal.registry_response and field != "name1":
                # Same anchor test as the dept fall-through: a unit matched by
                # its bare name is not this record's unit until something says
                # so. Name 1 is untouched — it is identified by the record's
                # own name and has its own rules.
                _ok, _why = _dept_registry_match_anchored(result, field, proposal)
                if not _ok:
                    _refuse_dept_registry_match(result, field, proposal, _why)
                    # The slot still holds the value written just above — the
                    # MODEL's proposal, which is the record's own words
                    # canonicalised. It counts as written, by the lane that
                    # actually wrote it: carrying the registry origin here
                    # would describe the record as `ROR` / `high` / `enriched`
                    # on the strength of a match that was refused.
                    wrote.append(
                        dataclasses.replace(
                            proposal,
                            value=proposal.proposed,
                            origin=(
                                ORIGIN_SERP if proposal.evidence_index is not None else ORIGIN_LLM
                            ),
                            registry=None,
                            registry_id=None,
                            registry_response=None,
                        ),
                    )
                    continue

            if proposal.from_registry and proposal.registry_response:
                res = proposal.registry_response
                _write_registry_name(
                    result,
                    field,
                    proposal.value,
                    registry=proposal.registry or "ROR",
                    identifier=proposal.registry_id,
                    rule_id="grounded:registry-reverified-canonical",
                    incumbent=incumbent,
                    variants=proposal.variants,
                )
                record_registry_identity(
                    result,
                    proposal.registry or "ROR",
                    res,
                    name=proposal.value,
                )
                if field == "name1":
                    id_field = "ror_id" if proposal.origin == ORIGIN_ROR else "lei_id"
                    _write(
                        result,
                        id_field,
                        proposal.registry_id,
                        registry_evidence(
                            (proposal.registry or "ROR").lower(),
                            proposal.registry_id,
                            tier=3,
                            rule_id="grounded:registry-reverified-canonical",
                        ),
                    )
                    if proposal.website:
                        _apply_domain(
                            result,
                            proposal.website,
                            registry=proposal.registry,
                            settings=self._settings,
                        )
                    result["_ror_is_research"] = bool(
                        res.get("is_research_institution"),
                    )
                else:
                    # A department / sub-entity that is its own registered
                    # body. The identifier is kept because the dedup phase
                    # converges records on identifiers, and this one is a
                    # genuine second entity — but it is NOT `ror_id`, which
                    # names the ORGANISATION the record is about, and it is
                    # not exported.
                    result["name2_registry_id"] = proposal.registry_id
                    _dept_domain_from_registry(result, field, proposal)
            elif proposal.source_url:
                result["source_url"] = proposal.source_url

            wrote.append(proposal)

        if grounded.clear_name2:
            # `alias_of_name1` or `noise`. The slot named nothing the record
            # did not already say, or nothing at all.
            _write(
                result,
                "name2_enriched",
                None,
                deterministic_evidence(
                    f"grounded:name2-{grounded.name2_kind}-cleared",
                    producer="pipeline",
                    tier=3,
                    evidence_ref={"dropped": result.get("name2_enriched")},
                ),
            )

        # A proposal that reproduced the record's own value is handed to Fix
        # 2's `_canonical_proposal` instead of being written. That field is
        # read in finalise to decide `unchanged-confirmed`, and the write this
        # replaces would have destroyed the very state it feeds: the page
        # corroboration behind `input:verified+web` is keyed on Name 1 having
        # been KEPT, and an identical write still makes the model the author.
        #
        # Not overwritten if the company-canonical lane already recorded one —
        # that proposal was produced without the model being shown the SERP
        # evidence, which is the stronger form of the same statement.
        if grounded.confirmed.get("name1") and not result.get(
            "_canonical_proposal",
        ):
            result["_canonical_proposal"] = grounded.confirmed["name1"]

        # A grounded confirmation is a PAGE READ agreeing with the record, and
        # is recorded as one. `_canonical_proposal` alone reaches
        # `unchanged-confirmed` — a second opinion — which is the right rung
        # for the company-canonical lane, whose proposal is recall. This lane
        # searched, fetched and read before it agreed, so it belongs on the
        # evidence rung with the page corroborator: the record shipped
        # `input:low` under "the canonical form could not be established" on a
        # name the lane had just established, twice over.
        if grounded.confirmed.get("name1"):
            _url = grounded.confirmed_source.get("name1")
            result["_ev_grounded_confirmed_name1"] = {
                "value": grounded.confirmed["name1"],
                "source_url": _url,
                "domain": canonicalise_domain(_url) if _url else None,
            }

        # The same statement about a DEPARTMENT slot. Name 1 has had a
        # vocabulary for this since Fix 2 — `unchanged-confirmed` — and Name 2
        # had none, so a model that was shown the evidence and returned the
        # record's own unit name back was recorded nowhere, and the slot
        # shipped `input:low` under "the canonical form could not be
        # established". It had been established, by the lane, twice over:
        # NASA's "Ames Research Center" is confirmed by the grounded lane AND
        # resolved by Tier 2, and was flagged regardless.
        for slot, value in grounded.confirmed.items():
            if slot == "name1" or not value:
                continue
            result.setdefault("_ev_input_confirmed", set()).add(slot)
            logger.info(
                {
                    "record_id": result.get("record_id"),
                    "step": "dept_input_confirmed",
                    "field": slot,
                    "value": value,
                }
            )

        if not wrote:
            if grounded.confirmed:
                # Nothing was rewritten because nothing needed rewriting. The
                # record keeps every value and every attribution it arrived
                # here with, and finalise settles the Name 1 state from the
                # evidence — which is what `_canonical_proposal` just fed.
                # Deliberately no `source` / `confidence` / status write: this
                # lane established that the record was already right, and
                # relabelling it would be the same loss as the write was.
                return
            if grounded.suggestions:
                # The lane HELD a proposal and the gate refused it. Stamping
                # `passthrough / low / unresolved` here is what produced the
                # outcome §1 was written against: a record that had been
                # searched, read and answered shipped its raw input under
                # "the canonical form could not be established", which was
                # not what happened — a form was established and declined.
                # The refusal is a fact about the candidate and is reported as
                # one, in the flag detail, with the candidate named.
                for field, text in grounded.suggestions.items():
                    result.setdefault("_ev_name_suggestion", {})[field] = text
                    _note_suggestion(
                        result,
                        field=field,
                        value=text,
                        lane="grounded",
                        reason=str(
                            (grounded.dropped or {}).get(field) or "refused",
                        ),
                    )
                logger.info(
                    {
                        "record_id": result.get("record_id"),
                        "step": "grounded_proposal_refused",
                        "fields": sorted(grounded.suggestions),
                    }
                )
                return
            # The lane ran and established nothing — every field null. The
            # record ends exactly where the passthrough it came from would
            # have left it.
            result["source"] = "passthrough"
            result["confidence"] = "low"
            result["enrichment_status"] = "unresolved"
            result.setdefault("_ev_low_conf_unchanged", set()).update(
                DEPT_SLOTS,
            )
            return

        # The strongest thing that backed any written field decides how the
        # record as a whole is described.
        rank = {ORIGIN_ROR: 3, ORIGIN_LEI: 3, ORIGIN_SERP: 2, ORIGIN_LLM: 1}
        best = max(wrote, key=lambda p: rank.get(p.origin, 0))
        result["source"] = {
            ORIGIN_ROR: "ROR",
            ORIGIN_LEI: "gleif",
            ORIGIN_SERP: "SERP+LLM",
            ORIGIN_LLM: "LLM",
        }[best.origin]
        if best.from_registry:
            result["confidence"] = "high"
            result["enrichment_status"] = "enriched"
        else:
            result["confidence"] = best.self_reported
            # A value a page supports is an enrichment a reviewer can check;
            # a value only the model supports is still an open question, and
            # `unresolved` is what says so.
            result["enrichment_status"] = "enriched" if best.origin == ORIGIN_SERP else "unresolved"

    async def _return_canonical_short_circuit(
        self,
        result: dict[str, Any],
        start: float,
        record: EnrichmentRecord,
        cache: BatchCache,
    ) -> EnrichmentResult:
        """Close out a record at the Tier 2 canonical stage.

        Reached when LLM canonicalisation ran on a record whose Name 2 was
        already populated. Stopping here is what keeps Tier 3 from
        overwriting a canonical unit name with a fabricated one. Called
        from two places: directly, when Tier 2A contact verification is
        not available for the record, and again after Tier 2A has run
        without producing a usable result.
        """
        result["tier_used"] = 2
        has_enriched = _canonical_short_circuit_enriched(result, record)
        if has_enriched:
            result["source"] = "llm_canonical"
            result["confidence"] = "high"
            result["enrichment_status"] = "enriched"
            # No flag — "Tier 2 Canonical high confidence → No flag" is the
            # documented rule, and canonicalisation is a normalisation of a
            # value the record already carried, not a new claim about it.
        else:
            result["source"] = "passthrough"
            result["confidence"] = "low"
            result["enrichment_status"] = "unresolved"
            # Attempted, below threshold, input left in place — per field, so
            # finalisation can scope the flag to whichever slot is populated.
            result.setdefault("_ev_low_conf_unchanged", set()).update(
                DEPT_SLOTS,
            )
        return await self._finalise_and_return(result, start, record, cache)

    async def _site_qualifier_retry(
        self,
        record: EnrichmentRecord,
        result: dict[str, Any],
    ) -> None:
        """Re-run the Tier 1 ladder on a site-qualified name's head. Once.

        "UCSF Health at Mission Bay" is one organisation and one of its
        buildings. ROR indexes the organisation; nothing indexes the building,
        so the full string misses every registry and the record ships
        unresolved beside a sibling row that resolved cleanly. A qualifier
        defeats the LOOKUP, not the identity.

        The retry adds a QUERY, never an acceptance route. Everything the
        stripped head finds goes through the same ladder at the same rules —
        ROR's country and distinctive-token guards, the separator-folded exact
        requirement on a no-chosen candidate, GLEIF's name verification, the
        Wikidata gauntlet. A head that only matches loosely is refused exactly
        as the full name would have been.

        The supplied form is not thrown away: it becomes `operating_name`,
        which is the field for "what else this organisation is called". The
        qualifier is never re-appended to Name 1 — the registry authored that
        value and the site is not part of it.
        """
        if result.get("_site_retry_attempted"):
            return
        if result.get("ror_id") or result.get("lei_id"):
            # The full name already produced a registry identity. "University
            # of Texas at Austin" is a whole organisation whose name merely
            # looks qualified, and stripping it would replace a correct match
            # with its parent.
            return
        supplied = (
            (result.get("_lane_inputs") or {}).get("name1") or result.get("name1_original") or ""
        )
        head = _site_qualifier_head(supplied)
        if not head:
            return
        result["_site_retry_attempted"] = True
        country_code = result.get("_tier1_country_code") or country_to_iso_code(record.country)
        logger.info(
            {
                "record_id": record.record_id,
                "step": "site_qualifier_retry",
                "supplied": supplied,
                "stripped_query": head,
            }
        )

        hit: str | None = None
        try:
            ror_res = await self._ror_client.call(
                head,
                country_code=country_code,
                country=record.country,
                city=record.city,
                state=record.state,
                record_domain=_record_domain_hint(result, record),
            )
        except Exception:  # noqa: BLE001 — a retry must never fail a record
            logger.exception(
                "[%s] site-qualifier retry: ROR call failed",
                record.record_id,
            )
            ror_res = {"matched": False}
        _log_registry_rejections(result, "ror", ror_res)

        if ror_res.get("matched") and _write_registry_name(
            result,
            "name1",
            ror_res.get("official_name"),
            registry="ROR",
            identifier=ror_res["ror_id"],
            rule_id="tier1:site-qualifier-retry",
            incumbent=head,
            variants=ror_res.get("name_variants"),
        ):
            record_registry_identity(
                result,
                "ROR",
                ror_res,
                name=ror_res.get("official_name"),
            )
            _write(
                result,
                "ror_id",
                ror_res["ror_id"],
                registry_evidence(
                    "ror",
                    ror_res["ror_id"],
                    rule_id="tier1:site-qualifier-retry",
                ),
            )
            result["_ror_is_research"] = bool(ror_res.get("is_research_institution"))
            _apply_domain(
                result,
                ror_res.get("website"),
                registry="ROR",
                settings=self._settings,
            )
            hit = "ROR"
        elif await self._run_lei_lookup(record, result, head, country_code):
            hit = "GLEIF"
        elif await self._wikidata_crosswalk(
            record,
            result,
            head,
            country_code,
        ):
            hit = "wikidata"

        if not hit:
            logger.info(
                {
                    "record_id": record.record_id,
                    "step": "site_qualifier_retry_miss",
                    "stripped_query": head,
                }
            )
            return

        result["tier_used"] = 1
        result["confidence"] = "high"
        result["enrichment_status"] = "enriched"
        if hit == "ROR":
            # Only the ROR leg is hand-written here. `_run_lei_lookup` and
            # `_wikidata_crosswalk` set `source` themselves — and the
            # crosswalk's is the REGISTRY that authored the identity, never
            # "wikidata", which is not a source a record can carry.
            result["source"] = "ROR"
        # The supplied form, kept where a name that is not the legal name
        # belongs. `input:provisional`, not `+web` or `+dba`: the record
        # supplied it, nothing corroborated it, and there is no marker on it.
        if not (result.get("operating_name") or "").strip():
            result["operating_name"] = supplied.strip()
            result["operating_name_provenance"] = "input:provisional"
        logger.info(
            {
                "record_id": record.record_id,
                "step": "site_qualifier_retry_hit",
                "registry": hit,
                "stripped_query": head,
                "official_name": result.get("name1_enriched"),
                "ror_id": result.get("ror_id"),
                "lei_id": result.get("lei_id"),
                "operating_name": result.get("operating_name"),
            }
        )

    async def _retry_tier1_after_canonicalisation(
        self,
        record: EnrichmentRecord,
        result: dict[str, Any],
        candidate: str | None = None,
    ) -> None:
        """Re-run Tier 1 once, with the canonical name a later tier produced.

        The pipeline could already work out the right name and then throw the
        chance away: ROR misses on "MASSACHUSETTS INSITUTE OF TECHNOLOGY",
        company_canonical / Tier 3 / 2A / 2B produce "Massachusetts Institute
        of Technology", and nothing ever looks *that* string up — so the record
        ends with the correct official name and no registry ID, even though the
        corrected string resolves in ROR on the first try.
        (``person_affiliation`` already re-enters Tier 1 this way; the company
        canonicalisation and Tier 3 paths were terminal.)

        Runs at most once per record (``tier1_retry_attempted``), through the
        full normal path — the ROR country guard, the distinctive-token guard
        and the GLEIF name-verification guard all apply unchanged, and a retry
        that fails one of them is simply a miss. On a miss nothing is written:
        the record keeps whatever the earlier tier produced.

        ``record_type`` is deliberately NOT reassigned. Where the registry's
        view contradicts the value already on the record the contradiction is
        left standing and logged (``tier1_retry_type_conflict``) — reconciling
        it belongs to the record_type fix, not here.

        *candidate* (Fix 3, ``PAGE_EXTRACT_FEEDS_RETRY``, off by default) is a
        name from somewhere other than ``name1_enriched`` — the legal name a
        page read extracted. It is queried in place of the canonical name and
        spends its own once-per-record budget, so the two entry points cannot
        starve each other. Everything else is identical: same guards, same
        branch rules, same writes.
        """
        trace = _retry_trace(result, record.record_id)
        trace["called"] = True
        # The page-fed entry point has its own budget. Both are once per
        # record, and neither can consume the other's.
        attempt_key = "tier1_page_retry_attempted" if candidate else "tier1_retry_attempted"

        if result.get(attempt_key):
            trace["skipped_reason"] = RETRY_SKIP_ALREADY_ATTEMPTED
            return
        # Already carries a registry identity — nothing to recover.
        if result.get("ror_id") or result.get("lei_id"):
            trace["skipped_reason"] = RETRY_SKIP_ALREADY_HAS_ID
            return
        original = (result.get("_tier1_query_name") or "").strip()
        trace["query_original"] = original or None
        if not original:
            # Tier 1 never ran for this record (skipped tier / person path);
            # there is no "originally queried with" to compare against.
            trace["skipped_reason"] = RETRY_SKIP_NO_TIER1_QUERY
            return
        canonical = (candidate or result.get("name1_enriched") or "").strip()
        trace["query_canonical"] = canonical or None
        if not canonical:
            trace["skipped_reason"] = RETRY_SKIP_NO_CANONICAL
            return
        # Same normalisation the cache uses: a pure punctuation/case/accent
        # difference is not a corrected name and must not buy an API call.
        if normalize_key(canonical) == normalize_key(original):
            trace["skipped_reason"] = RETRY_SKIP_NORMALIZE_KEY_EQUAL
            return

        trace["fired"] = True
        trace["candidate_source"] = "page_read" if candidate else "canonical"
        result[attempt_key] = True
        self._tier1_retry_counts["attempts"] += 1
        country_code = result.get("_tier1_country_code")

        logger.info(
            {
                "record_id": record.record_id,
                "step": "tier1_retry",
                "original_query": original,
                "canonical_query": canonical,
                "country_filter": country_code,
            }
        )

        def _note_type_conflict(registry: str, registry_type: str) -> None:
            """Log where the registry disagrees with the branch the record was
            actually routed down. Since Fix 3 the disagreement is no longer
            left standing in the output — ``enrichment.names.classifier`` ranks this
            registry evidence above everything else in ``finalise`` — but the
            record still *ran* down the wrong branch, so the mismatch is worth
            surfacing. The batch summary counts it as
            ``routing_type_mismatch``."""
            current = result.get("routing_type")
            if current and current != registry_type:
                result["_tier1_retry_type_conflict"] = {
                    "registry": registry,
                    "registry_type": registry_type,
                    "routing_type": current,
                }
                logger.info(
                    {
                        "record_id": record.record_id,
                        "step": "tier1_retry_type_conflict",
                        "registry": registry,
                        "registry_says": registry_type,
                        "routed_as": current,
                    }
                )

        # ── ROR first, exactly as the first pass does ────────────────────
        trace["registries_queried"].append("ror")
        try:
            ror_res = await self._ror_client.call(
                canonical,
                country_code=country_code,
                country=record.country,
                city=record.city,
                state=record.state,
                record_domain=_record_domain_hint(result, record),
            )
        except Exception as exc:  # noqa: BLE001 — a retry must never fail a record
            logger.warning(
                "[%s] Tier 1 retry ROR raised (non-fatal): %s",
                record.record_id,
                exc,
            )
            ror_res = {"matched": False}
        _log_registry_rejections(result, "ror", ror_res)
        _retry_trace_guards(trace, "ror", ror_res)

        if ror_res.get("matched"):
            trace["hit"] = "ROR"
            self._tier1_retry_counts["hits_ror"] += 1
            # The retry attaches the identifier, so it must attach the name
            # too. Before Fix 4 this path wrote ror_id and the domain but left
            # name1_enriched as whatever the earlier tier produced, which is
            # the same defect as the suppressed first-pass write: a record
            # holding a ror_id while displaying a name that is not that ROR
            # record's official name. The retry runs through the identical
            # guards as the first pass, so a hit here is equally verified.
            _write_registry_name(
                result,
                "name1",
                ror_res.get("official_name"),
                registry="ROR",
                model_proposed=True,
                identifier=ror_res["ror_id"],
                rule_id="fix2:tier1-retry-after-canonicalisation",
                # The corrected name the retry queried with — if ROR publishes
                # it as one of this organisation's names, it stands.
                incumbent=canonical,
                variants=ror_res.get("name_variants"),
            )
            record_registry_identity(
                result,
                "ROR",
                ror_res,
                name=ror_res.get("official_name"),
            )
            # The SECOND event on name1 for a record the retry rescues. The
            # first came from whichever tier produced the corrected name, and
            # the final value alone would not show that an LLM wrote first.
            _write(
                result,
                "ror_id",
                ror_res["ror_id"],
                registry_evidence(
                    "ror",
                    ror_res["ror_id"],
                    rule_id="fix2:tier1-retry-after-canonicalisation",
                ),
            )
            result["tier_used"] = 1
            result["source"] = "ROR"
            result["confidence"] = "high"
            result["enrichment_status"] = "enriched"
            result["tier1_retry_hit"] = "ROR"
            result["_ror_is_research"] = bool(ror_res.get("is_research_institution"))
            _note_type_conflict(
                "ROR",
                "research_institution" if ror_res.get("is_research_institution") else "company",
            )
            # Registry provenance: the match passed ROR's country guard, so
            # the domain guard accepts on condition 1. This is what lets a
            # record that lost its domain to the ownership guard regain a
            # verified one — it runs before finalise raises the flag.
            _apply_domain(
                result,
                ror_res.get("website"),
                registry="ROR",
                settings=self._settings,
            )
            for uc in (2, 3):
                if uc not in result["use_cases_triggered"]:
                    result["use_cases_triggered"].append(uc)
            logger.info(
                {
                    "record_id": record.record_id,
                    "step": "tier1_retry_hit",
                    "registry": "ROR",
                    "ror_id": result["ror_id"],
                    "query": canonical,
                }
            )
            return

        # ── LEI on the company branch, same rule as the first pass ───────
        # A name that looks like a research institution never reaches GLEIF.
        if looks_like_research_institution(canonical):
            trace["gleif_skipped"] = "looks_like_research_institution"
            return

        if not self._settings.lei_lookup_enabled:
            trace["gleif_skipped"] = "lei_lookup_disabled"
            return
        trace["registries_queried"].append("gleif")
        self._lei_counts["attempts"] += 1
        try:
            lei_res = await self._lei_client.call(
                canonical,
                country_code=country_code,
                city=record.city,
                state=record.state,
                record_domain=_record_domain_hint(result, record),
            )
        except Exception as exc:  # noqa: BLE001 — GLEIF must never fail a record
            self._lei_counts["errors"] += 1
            trace["gleif_outcome"] = f"exception:{type(exc).__name__}"
            logger.warning(
                "[%s] Tier 1 retry LEI raised (non-fatal): %s",
                record.record_id,
                exc,
            )
            return
        _log_registry_rejections(result, "gleif", lei_res)
        _retry_trace_guards(trace, "gleif", lei_res)

        if lei_res.get("error"):
            self._lei_counts["errors"] += 1
            trace["gleif_outcome"] = "error"
            return
        if not lei_res.get("matched"):
            self._lei_counts["misses"] += 1
            trace["gleif_outcome"] = "miss"
            return

        if lei_res.get("strategy") == "exact":
            self._lei_counts["hits_exact"] += 1
        else:
            self._lei_counts["hits_fuzzy"] += 1

        trace["hit"] = "gleif"
        self._tier1_retry_counts["hits_lei"] += 1
        _write_registry_name(
            result,
            "name1",
            lei_res.get("legal_name"),
            registry="GLEIF",
            identifier=lei_res.get("lei_id"),
            rule_id="fix2:tier1-retry-after-canonicalisation",
        )
        record_registry_identity(
            result,
            "GLEIF",
            lei_res,
            name=lei_res.get("legal_name"),
        )
        _write(
            result,
            "lei_id",
            lei_res.get("lei_id"),
            registry_evidence(
                "gleif",
                lei_res.get("lei_id"),
                rule_id="fix2:tier1-retry-after-canonicalisation",
            ),
        )
        _record_gleif_evidence(result, lei_res)
        result["tier_used"] = 1
        result["source"] = "gleif"
        result["confidence"] = lei_res.get("confidence", "high")
        result["enrichment_status"] = "enriched"
        result["tier1_retry_hit"] = "gleif"
        _note_type_conflict("GLEIF", "company")
        for uc in (2, 3):
            if uc not in result["use_cases_triggered"]:
                result["use_cases_triggered"].append(uc)
        logger.info(
            {
                "record_id": record.record_id,
                "step": "tier1_retry_hit",
                "registry": "GLEIF",
                "lei_id": result["lei_id"],
                "query": canonical,
            }
        )

    # ── Wikidata crosswalk lane ──────────────────────────────────────────

    async def _wikidata_crosswalk(
        self,
        record: EnrichmentRecord,
        result: dict[str, Any],
        name: str,
        country_code: str | None,
    ) -> bool:
        """Ask Wikidata for a pointer, and follow it if there is one.

        Runs on a record ROR missed, GLEIF missed (or never reached, on the
        research branch) and that therefore holds no registry identifier —
        between the registry miss and the web-evidence step. See
        :mod:`enrichment.registries.wikidata` for the gauntlet and for why Wikidata is
        never the authority for a written value.

        Returns ``True`` **only** when a registry pointer resolved and the
        registry wrote the identity, so the caller can skip the LLM
        canonicalisation exactly as it does after a direct GLEIF hit. Every
        other outcome — witness, no match, ambiguity, unavailable — returns
        ``False`` and leaves the record to continue down the waterfall
        unchanged.

        Nothing on any path raises: a lane failure must never fail a record.
        """
        if not self._settings.wikidata_enabled:
            return False
        # The lane's precondition, re-checked here rather than trusted from the
        # call site: a registry identity is stronger than anything a wiki can
        # offer, and a record that has one has nothing to gain.
        if result.get("ror_id") or result.get("lei_id"):
            return False
        if not (name and name.strip()):
            return False

        counts = self._wikidata_counts
        counts["queried"] += 1
        try:
            outcome = await resolve_wikidata(
                record_id=record.record_id,
                name=name,
                city=record.city,
                region=record.state,
                client=self._wikidata_client,
                # No new threshold. This is the same supplied-name-vs-official-
                # name comparison GLEIF's verification guard makes, so it is
                # that guard's scorer at that guard's threshold.
                threshold=self._settings.lei_name_match_threshold,
                trace=self._settings.wikidata_trace,
            )
        except Exception as exc:  # noqa: BLE001 — the lane must never fail a record
            counts["unavailable"] += 1
            logger.warning(
                "[%s] Wikidata lane raised (non-fatal): %s",
                record.record_id,
                exc,
            )
            return False

        # Diagnostics first, so a rejected candidate is counted whatever the
        # record's final outcome turns out to be.
        if WIKIDATA_TYPE_REJECTED in outcome.reasons:
            counts["type_rejected"] += 1
        if WIKIDATA_COUNTRY_REJECTED in outcome.reasons:
            counts["country_rejected"] += 1

        if outcome.outcome == WIKIDATA_UNAVAILABLE:
            counts["unavailable"] += 1
            return False
        if outcome.outcome == WIKIDATA_AMBIGUOUS:
            counts["ambiguous"] += 1
            return False
        if not outcome.matched or outcome.item is None:
            counts["no_match"] += 1
            return False

        counts["matched"] += 1
        item = outcome.item
        result["_wikidata_qid"] = item.qid

        # ── Supersession, before anything else and independent of it ──────
        # A dissolved entity's registry record is still informative, so the
        # crosswalk below still runs; the flag stands whatever it finds.
        detail = outcome.supersession_detail()
        if detail:
            result["_ev_entity_superseded"] = detail
            counts["superseded_flagged"] += 1
            logger.info(
                {
                    "record_id": record.record_id,
                    "step": "wikidata_entity_superseded",
                    "qid": item.qid,
                    "detail": detail,
                    "name1": result.get("name1_enriched") or name,
                }
            )

        # P856, stashed for the deferred domain check: at this point in the
        # waterfall the website paths have not run, so there is no candidate
        # domain to compare against yet. See
        # `_corroborate_domain_from_wikidata`.
        if item.website:
            result["_wikidata_website"] = item.website

        # ── Follow the pointer ────────────────────────────────────────────
        if item.ror_id:
            counts["crosswalk_ror"] += 1
            if await self._crosswalk_to_ror(record, result, item, country_code):
                counts["crosswalk_registry_hit"] += 1
                return True
        if item.lei_id:
            counts["crosswalk_lei"] += 1
            if await self._crosswalk_to_gleif(
                record,
                result,
                item,
                name,
                country_code,
            ):
                counts["crosswalk_registry_hit"] += 1
                return True

        # ── No pointer: a single witness, and treated as one ──────────────
        # An item that DID carry a pointer the registry then refused is not
        # promoted to a witness. The refusal is the registry's verdict on this
        # identity, and taking the wiki's word after the authority declined it
        # would invert the whole ordering this lane is built on.
        if item.ror_id or item.lei_id:
            return False

        counts["witness_only"] += 1
        self._write_wikidata_witness(result, outcome)
        return False

    async def _crosswalk_to_ror(
        self,
        record: EnrichmentRecord,
        result: dict[str, Any],
        item: Any,
        country_code: str | None,
    ) -> bool:
        """Re-query ROR by the item's ``P6782`` and let ROR write the identity.

        Every write below is the first-pass Tier 1 ROR block's, verbatim: the
        official name, the ``ror_id``, the tier/source/confidence triple, the
        research flag, and the registry-provenance domain. The provenance is
        ``ror``, not ``wikidata`` — because ROR is what produced these values.
        The crosswalk is recorded in the trace and the counters and nowhere in
        the record, which is the point.
        """
        try:
            ror_res = await self._ror_client.call_by_id(
                item.ror_id,
                country_code=country_code,
                # Fix D(2) — the crosswalk lane compares its registered
                # locality like every other lane. It is the one route that
                # picks an organisation without reading its name, so it is
                # the last route that should skip the address check.
                country=record.country,
                city=record.city,
                state=record.state,
            )
        except Exception as exc:  # noqa: BLE001 — never fail a record
            logger.warning(
                "[%s] Wikidata→ROR crosswalk raised (non-fatal): %s",
                record.record_id,
                exc,
            )
            return False
        _log_registry_rejections(result, "ror", ror_res)
        if not ror_res.get("matched"):
            logger.info(
                {
                    "record_id": record.record_id,
                    "step": "wikidata_crosswalk_ror_miss",
                    "qid": item.qid,
                    "ror_id": item.ror_id,
                }
            )
            return False

        _write_registry_name(
            result,
            "name1",
            ror_res.get("official_name"),
            registry="ROR",
            identifier=ror_res["ror_id"],
            rule_id="wikidata:crosswalk-ror",
        )
        # Fix D — what ROR says this organisation is called, where it is
        # registered, and which website it states. The crosswalk lane was the
        # one registry route that never recorded any of it, so the ONE route
        # that picks an organisation without reading its name was also the one
        # whose address was never checked against the record's. The client had
        # already done the comparison; nothing was listening.
        record_registry_identity(
            result,
            "ROR",
            ror_res,
            name=ror_res.get("official_name"),
        )
        _write(
            result,
            "ror_id",
            ror_res["ror_id"],
            registry_evidence(
                "ror",
                ror_res["ror_id"],
                score=ror_res.get("score"),
                rule_id="wikidata:crosswalk-ror",
            ),
        )
        acronym = (ror_res.get("acronym") or "").strip()
        if acronym:
            result["_ror_acronym"] = acronym
        result["tier_used"] = 1
        result["source"] = "ROR"
        result["confidence"] = "high"
        result["enrichment_status"] = "enriched"
        result["_ror_is_research"] = bool(ror_res.get("is_research_institution"))
        result["routing_type"] = (
            "research_institution" if ror_res.get("is_research_institution") else "company"
        )
        _apply_domain(
            result,
            ror_res.get("website"),
            registry="ROR",
            settings=self._settings,
        )
        for uc in (2, 3):
            if uc not in result["use_cases_triggered"]:
                result["use_cases_triggered"].append(uc)
        logger.info(
            {
                "record_id": record.record_id,
                "step": "wikidata_crosswalk_hit",
                "registry": "ROR",
                "qid": item.qid,
                "ror_id": result["ror_id"],
                "official_name": result.get("name1_enriched"),
            }
        )
        return True

    async def _crosswalk_to_gleif(
        self,
        record: EnrichmentRecord,
        result: dict[str, Any],
        item: Any,
        name: str,
        country_code: str | None,
    ) -> bool:
        """Re-query GLEIF by the item's ``P1278`` and let GLEIF write the identity.

        The record's own Name 1 is what GLEIF's name-verification guard scores
        the returned ``legalName`` against — unchanged, at
        ``LEI_NAME_MATCH_THRESHOLD``. A pointer to a record whose legal name
        does not verify is refused exactly as a searched-for candidate would
        be, which is what keeps a stale or vandalised wiki link from writing
        another company's name into the customer master.

        The GLEIF *name-lookup* counters (`lei_attempts` and friends) are
        deliberately not touched: they measure the Tier 1 search step, and
        folding a by-identifier fetch into `lei_hits_fuzzy` would misreport it.
        This lane's own counters carry it.
        """
        try:
            lei_res = await self._lei_client.call_by_id(
                item.lei_id,
                name,
                country_code=country_code,
                city=record.city,
                state=record.state,
            )
        except Exception as exc:  # noqa: BLE001 — never fail a record
            logger.warning(
                "[%s] Wikidata→GLEIF crosswalk raised (non-fatal): %s",
                record.record_id,
                exc,
            )
            return False
        _log_registry_rejections(result, "gleif", lei_res)
        if lei_res.get("error") or not lei_res.get("matched"):
            logger.info(
                {
                    "record_id": record.record_id,
                    "step": "wikidata_crosswalk_lei_miss",
                    "qid": item.qid,
                    "lei_id": item.lei_id,
                    "score": lei_res.get("score"),
                    "error": bool(lei_res.get("error")),
                }
            )
            return False

        _write_registry_name(
            result,
            "name1",
            lei_res.get("legal_name"),
            registry="GLEIF",
            identifier=lei_res.get("lei_id"),
            rule_id="wikidata:crosswalk-lei",
        )
        # Fix D — as on the ROR crosswalk above, and for the same reason.
        record_registry_identity(
            result,
            "GLEIF",
            lei_res,
            name=lei_res.get("legal_name"),
        )
        _write(
            result,
            "lei_id",
            lei_res.get("lei_id"),
            registry_evidence(
                "gleif",
                lei_res.get("lei_id"),
                rule_id="wikidata:crosswalk-lei",
            ),
        )
        _record_gleif_evidence(result, lei_res)
        result["tier_used"] = 1
        result["source"] = "gleif"
        result["confidence"] = lei_res.get("confidence", "high")
        result["enrichment_status"] = "enriched"
        for uc in (2, 3):
            if uc not in result["use_cases_triggered"]:
                result["use_cases_triggered"].append(uc)
        logger.info(
            {
                "record_id": record.record_id,
                "step": "wikidata_crosswalk_hit",
                "registry": "GLEIF",
                "qid": item.qid,
                "lei_id": result["lei_id"],
                "legal_name": result.get("name1_enriched"),
            }
        )
        return True

    @staticmethod
    def _write_wikidata_witness(
        result: dict[str, Any],
        outcome: WikidataOutcome,
    ) -> None:
        """The most a registry-pointerless match is allowed to do.

        ``operating_name`` — the field :mod:`enrichment.web.page_corroborator`
        already uses for "what another source calls this organisation" — and a
        marker that lets :mod:`enrichment.output.unchanged_state` count this as the
        one independent source ``unchanged-verified`` requires.

        ``name1_enriched`` is not written, and cannot be: a crowd-edited label
        is not a customer master's source of truth for a legal name. An
        ``operating_name`` a page read already established is not overwritten
        either — the site itself is the better witness of the two, and the
        field holds one value.
        """
        item = outcome.item
        if item is None:
            return
        if item.label and not (result.get("operating_name") or "").strip():
            result["operating_name"] = item.label
            result["operating_name_provenance"] = WIKIDATA_WITNESS_PROVENANCE
        result["_wikidata_corroboration"] = {
            "qid": item.qid,
            "label": item.label,
            "name_score": outcome.name_score,
            "website": item.website,
            "corroborated": True,
            "domain_corroborated": False,
        }

    async def _retain_wikidata_website(
        self,
        record: EnrichmentRecord,
        result: dict[str, Any],
    ) -> None:
        """The lane's corroboration-only pass, for a record that ALREADY holds
        a registry identity.

        The crosswalk lane returns early on such a record and is right to: a
        register outranks a wiki and a resolved record has no pointer to
        gain. What it does have to gain is the item's ``P856`` — an
        independent statement of the organisation's official website, and the
        only evidence that can verify a candidate domain the name comparator
        structurally cannot reach. An acronym host, a contraction of the name,
        a brand domain: the ownership guard documents all three as unreachable
        by name similarity, and every one of them is settled by a second
        source naming the same website.

        What this method may do is exactly one thing: stash the claim. It
        follows no pointer, writes no name, proposes no ``operating_name``,
        and touches no field. The gauntlet is the lane's own, unchanged, so a
        film, a foreign namesake or a low-scoring label is refused here for
        the same reasons it is refused there — and a refused item leaves
        nothing behind, so the guard is exactly as strict as it was.

        Runs before the website paths propose a candidate, because that is
        when the claim has to be on the record; the comparison itself is
        :meth:`_corroborate_domain_from_wikidata`, deferred to after them.

        Skipped when the domain the record carries already came FROM a
        registry: a website the register itself supplied has nothing to gain
        from a second statement of the same fact, and the call would buy
        nothing.
        """
        settings = self._settings
        if not (settings.wikidata_enabled and settings.wikidata_domain_corroboration):
            return
        if not (result.get("ror_id") or result.get("lei_id")):
            return  # the crosswalk lane's own population
        if result.get("_wikidata_qid") or result.get("_wikidata_website"):
            return  # the lane already ran on this record
        if (result.get("domain_verified_by") or "") == "registry":
            return
        name = (result.get("name1_enriched") or record.name1 or "").strip()
        if not name:
            return

        counts = self._wikidata_counts
        counts["corroboration_queried"] += 1
        try:
            outcome = await resolve_wikidata(
                record_id=record.record_id,
                name=name,
                city=record.city,
                region=record.state,
                client=self._wikidata_client,
                threshold=settings.lei_name_match_threshold,
                trace=settings.wikidata_trace,
            )
        except Exception as exc:  # noqa: BLE001 — never fail a record
            counts["unavailable"] += 1
            logger.warning(
                "[%s] Wikidata corroboration raised (non-fatal): %s",
                record.record_id,
                exc,
            )
            return

        item = outcome.item
        if not outcome.matched or item is None or not item.website:
            return
        counts["corroboration_matched"] += 1
        result["_wikidata_website"] = item.website
        logger.info(
            {
                "record_id": record.record_id,
                "step": "wikidata_website_retained",
                "qid": item.qid,
                "website": item.website,
                "resolved_by": "ROR" if result.get("ror_id") else "GLEIF",
            }
        )

    def _corroborate_domain_from_wikidata(self, result: dict[str, Any]) -> None:
        """Compare the item's ``P856`` with the record's candidate domain.

        Deferred to :meth:`_finalise_and_return` rather than run inside the
        lane, because when the lane runs the website paths have not proposed a
        candidate yet — there is nothing to compare against. The item's
        official website is stashed on the record at match time and settled
        here, after ``_maybe_resolve_website_bc`` and before the page read.

        Agreement counts as one corroborating source for the domain and feeds
        the same ``unchanged-verified`` marker the name match feeds.
        Disagreement is counted and **nothing else**: ``P856`` can be years
        stale, and a wiki field is not grounds to withdraw a domain the
        ownership guard accepted.
        """
        # Read, not popped: the same claim is the witness evidence the domain
        # ownership guard reads (`_domain_witnesses`), and this method runs
        # after the guard has already judged the candidate. `finalise` drops
        # the key.
        stated = result.get("_wikidata_website")
        if not stated:
            return
        accepted = (result.get("domain") or "").strip()
        rejected = result.get("_domain_unverified")
        candidate = accepted or (rejected if isinstance(rejected, str) else "")
        if not candidate:
            return
        agrees = wikidata_website_agrees(stated, candidate)
        if agrees is None:
            return
        corroboration = result.get("_wikidata_corroboration")
        if agrees:
            self._wikidata_counts["domain_corroborated"] += 1
            if isinstance(corroboration, dict):
                corroboration["domain_corroborated"] = True
        else:
            self._wikidata_counts["domain_disagree"] += 1
        logger.info(
            {
                "record_id": result.get("record_id"),
                "step": "wikidata_domain_check",
                "stated": stated,
                "candidate": candidate,
                "agrees": agrees,
            }
        )

    async def _check_liveness(
        self,
        record: EnrichmentRecord,
        result: dict[str, Any],
        cache: BatchCache,
    ) -> None:
        """Ask whether the organisation this record names still exists.

        Runs from :meth:`_finalise_and_return`, which is the one place every
        path through the waterfall converges — and that placement is the point
        of the lane, not an implementation convenience. The pipeline's only
        previous supersession check lives inside the Wikidata crosswalk, whose
        precondition is that ROR *and* GLEIF both missed; so it asked "is this
        entity gone?" exclusively of records it had failed to identify, while
        acquisition is a property of entities that identify *easily*. Celgene
        Corporation resolves through GLEIF at 100.0 and was never asked.

        Adds at most an ``entity-superseded`` flag. It writes no name, no
        identifier and no domain, never withdraws a value another stage wrote,
        and cannot change ``enrichment_status`` — so a lane failure, a disabled
        flag or a frozen cache can only cost a flag, and the record is
        otherwise byte-identical to a build without the lane.

        See :mod:`enrichment.web.liveness` for the three sources, and for the
        measured flag rates behind which registry states count as death.
        """
        if not self._settings.liveness_enabled:
            return
        try:
            await self._check_liveness_inner(record, result, cache)
        except Exception as exc:  # noqa: BLE001 — a lane must never fail a record
            # Closed at the lane's own boundary, not only inside the probe.
            # `_enrich_single` catches everything and turns it into an error
            # record, so an exception escaping here would cost the record its
            # entire enrichment to save a flag — the exact inversion the lane
            # is documented not to make. Every source guards itself as well;
            # this catches the paths between them.
            logger.warning(
                "[%s] liveness lane raised (non-fatal): %s",
                record.record_id,
                exc,
            )

    async def _check_liveness_inner(
        self,
        record: EnrichmentRecord,
        result: dict[str, Any],
        cache: BatchCache,
    ) -> None:
        """The lane proper. See :meth:`_check_liveness` for the contract."""
        settings = self._settings

        counts = self._liveness_counts
        name = str(
            result.get("name1_enriched") or getattr(record, "name1", "") or "",
        ).strip()
        if not name:
            return
        counts["checked"] += 1
        findings = []

        # ── GLEIF: no call; the fields came back with the match ───────────
        gleif = liveness_gleif_verdict(
            result.get("_gleif_entity_status"),
            result.get("_gleif_registration_status"),
        )
        if gleif is not None:
            counts["gleif_flagged"] += 1
            findings.append(gleif)

        # ── ROR: one query per distinct (name, country) in the batch ──────
        if settings.liveness_ror_probe_enabled:
            country_code = result.get("_tier1_country_code") or country_to_iso_code(
                getattr(record, "country", None),
            )
            key = (name.strip().lower(), country_code)
            if cache.has_liveness_ror(key):
                ror = cache.get_liveness_ror(key)
            else:
                counts["ror_queried"] += 1
                ror, _org, _score = await liveness_probe_ror_status(
                    name,
                    country_code=country_code,
                    threshold=settings.ror_confidence_threshold,
                )
                cache.set_liveness_ror(key, ror)
            if ror is not None:
                counts["ror_flagged"] += 1
                findings.append(ror)

        # ── Redirect: free, on the resolution the probe already made ──────
        if settings.liveness_redirect_check_enabled:
            website = str(
                result.get("_website_raw") or result.get("website_url") or "",
            ).strip()
            domain = result.get("domain")
            if website and domain:
                final = await self._resolve_final_url_cached(website, cache)
                redirect = liveness_redirect_verdict(
                    name,
                    domain,
                    final,
                    threshold=settings.liveness_redirect_name_threshold,
                )
                if redirect is not None:
                    counts["redirect_flagged"] += 1
                    findings.append(redirect)

        detail = liveness_render_detail(findings)
        if not detail:
            return

        # Never an overwrite. The Wikidata crosswalk raises the same evidence
        # key on the records it reaches, and a `P576` dissolution date and a
        # ROR `inactive` are two independent statements — the reviewer should
        # see both, and which lane happened to run first must not decide which
        # one survives.
        existing = str(result.get("_ev_entity_superseded") or "").strip()
        parts = [p for p in (existing, detail) if p]
        result["_ev_entity_superseded"] = "; ".join(dict.fromkeys(parts))
        counts["flagged"] += 1
        logger.info(
            {
                "record_id": record.record_id,
                "step": "liveness_entity_superseded",
                "name1": name,
                "sources": sorted({f.source for f in findings}),
                "detail": detail,
            }
        )

    def _name1_unresolved(self, result: dict[str, Any]) -> bool:
        """True when nothing has established what Name 1 should say.

        Not "the field is empty" — a passthrough writes the record's own value
        into it. The question is whether any AUTHORITY spoke: a registry
        identifier, an enriched status, or a model proposal already recorded.
        """
        if result.get("ror_id") or result.get("lei_id"):
            return False
        if result.get("_registry_name_fields"):
            return False
        if result.get("enrichment_status") == "failed":
            # `failed` is an outcome, not an open question: a tier raised and
            # the record records that. Re-resolving it would relabel a failure
            # as an ordinary unresolved record and lose the only trace of it.
            return False
        # `enriched` is deliberately NOT a stop. It is a statement about the
        # RECORD, and a record is marked enriched when any slot resolves — so
        # a Tier 2 canonicalisation of Name 3 was enough to declare Name 1
        # settled and skip this lane entirely. "Wayne State University School
        # of Medicin" shipped with its truncation intact for exactly that
        # reason: ROR missed at 0.70 because of the missing letter, Name 3
        # resolved, and no model was ever asked about Name 1. Whether NAME 1
        # is resolved is asked below, of Name 1.
        if result.get("_ev_name_verdict") or result.get("_ev_name_suggestion"):
            # A candidate has already been through the gate for this record.
            return False
        # `_canonical_proposal` is deliberately NOT a resolution. It records
        # that the company-canonical model was ASKED and answered; whether the
        # answer reached the field is a separate fact, and conflating the two
        # is what left "VA MC West LA Visn 22" unresolved after a proposal had
        # been made and dropped.
        name1 = (result.get("_lane_inputs") or {}).get("name1")
        if not name1:
            return False
        enriched = result.get("name1_enriched")
        # Still holding what it arrived with — nothing rewrote it.
        return not enriched or _same_name_text(enriched, name1)

    @staticmethod
    def _name_post_checks(result: dict[str, Any]) -> None:
        """The two rules a settled name block must satisfy, on every path.

        §3 — "post-checks on every return path". Both of these existed, and
        one of them ran only on the main exit: eleven branches return straight
        to finalisation, so a record that left early was never asked either
        question. Placed here, in the choke point every return passes through,
        the answer no longer depends on which branch produced the record.
        """
        # The dept-echoes-Name-1 rule is NOT here. It needs to see the slot a
        # record KEPT, and a retained slot is only populated by the
        # passthrough inside `finalise` — later than this. It runs there,
        # beside the noise rule, for the same reason.

        # 2. A Name 2 repair may not drop the UNIT word. "Baytown Refinery
        #    Lab" and "Baytown Refinery" are different things — one is a
        #    laboratory inside the other — and a canonicalisation that quietly
        #    deletes the unit changes what the record points at while looking
        #    like a tidy-up. The subject comparator cannot see this: it drops
        #    unit words from both sides by design, which is right for "is this
        #    the same unit" and wrong for "is this still a unit".
        for slot in DEPT_SLOTS:
            enriched = result.get(f"{slot}_enriched")
            supplied = _slot_input_value(result, slot)
            if not (enriched and supplied):
                continue
            # Only a REPAIR of the same unit is policed. When the slot was
            # reassigned — the lab resolver moving a lab down and putting its
            # parent department in Name 2 — the value is deliberately about
            # something else, and "the unit word was dropped" is not a fault
            # but the point. `subject_preserved` is what tells the two apart.
            if not subject_preserved(supplied, enriched):
                continue
            # UC 6 is the one repair whose WHOLE JOB is to drop the unit word.
            # "Accounts Payable Dept" and "Accounts Payable" are not a lab and
            # its parent — they are one back-office desk written two ways, and
            # the desk's name is "Accounts Payable". Restoring the supplied
            # form here undoes UC 6 on exactly the AP values that needed it
            # (record 13084068 shipped "Accounts Payable Department", the
            # restored "Dept" expanded downstream), while the ten AP rows whose
            # input carried no unit word never reached this branch at all.
            if is_ap_reference(supplied) and _is_ap_canonical(enriched):
                continue
            lost = _dropped_unit_word(supplied, enriched)
            if not lost:
                continue
            logger.info(
                {
                    "record_id": result.get("record_id"),
                    "step": f"{slot}_unit_word_dropped_restored",
                    "supplied": supplied,
                    "proposed": enriched,
                    "unit_word": lost,
                }
            )
            result.setdefault("_ev_name_suggestion", {})[slot] = enriched
            _write(
                result,
                f"{slot}_enriched",
                supplied.strip(),
                deterministic_evidence(
                    "name-post-check:unit-word-dropped",
                    producer="input",
                    tier=3,
                    evidence_ref={"refused": enriched, "unit_word": lost},
                ),
            )

    def _dept_slots_needing_search(
        self,
        result: dict[str, Any],
    ) -> list[str]:
        """Department slots that hold a value nothing has resolved.

        The Name 1 counterpart of this question is `_name1_unresolved`. A
        department slot gets exactly one chance today — a local fuzzy match
        against the children ROR publishes for the parent — and when that
        misses, nothing else is offered the slot. That is correct for a unit
        that really is a child ("Department of Chemistry" under MIT) and wrong
        for one that is a separate organisation at the same address: Baylor
        publishes two children, the Texas Heart Institute is not among them,
        and the slot ended the record as "Texas Heart Inst" with an expanded
        abbreviation and no search ever issued.

        Excluded, deliberately, because a search would buy nothing:

        * a slot a REGISTRY wrote — the child match already succeeded;
        * a slot a lane has already dispositioned (`_ev_name_verdict`);
        * an administrative desk. "Accounts Payable" has no page, no registry
          entry and no institutional spelling, and spending a SERP call on one
          is the cost this filter exists to avoid.
        """
        from enrichment.names.units import is_admin_unit

        registry_named = result.get("_registry_name_fields") or set()
        dispositioned = result.get("_ev_name_verdict") or {}
        out: list[str] = []
        for slot in DEPT_SLOTS:
            value = result.get(f"{slot}_enriched")
            if not (value and str(value).strip()):
                continue
            if slot in registry_named or slot in dispositioned:
                continue
            if is_admin_unit(str(value)):
                continue
            # The Sol resolver: a line the rules locked (an admin desk, a
            # phrase that names no unit, a DBA line) is settled. Nothing
            # searches for it and nothing may rewrite it.
            if result.get("_sol_ctx") is not None and name_locks.is_locked(
                slot,
                str(value),
                result,
            ):
                continue
            out.append(slot)
        return out

    async def _dept_fallthrough(
        self,
        result: dict[str, Any],
        record: EnrichmentRecord,
        cache: BatchCache,
    ) -> None:
        """Search the open web for each unresolved department slot, then read it.

        One SERP + fetch + LLM per slot, through the same grounded lane Name 1
        uses and the same write gate, so a department resolved here is checked
        exactly as a Name 1 is. Runs once per record.
        """
        if not self._settings.llm_fallback_authoritative:
            return
        if result.get("_dept_lane_ran"):
            return
        slots = self._dept_slots_needing_search(result)
        if not slots:
            return
        result["_dept_lane_ran"] = True

        name1 = result.get("name1_enriched") or ""
        for slot in slots:
            value = str(result.get(f"{slot}_enriched") or "").strip()
            logger.info(
                {
                    "record_id": record.record_id,
                    "step": "dept_fallthrough",
                    "field": slot,
                    "value": value,
                }
            )
            try:
                grounded = await run_grounded_resolver(
                    record.record_id,
                    name1=name1,
                    name2=value,
                    street=result.get("street1_original") or record.street,
                    city=record.city,
                    state=record.state,
                    country=record.country,
                    country_code=(
                        result.get("_tier1_country_code") or country_to_iso_code(record.country)
                    ),
                    routing_type=result.get("routing_type") or "unknown",
                    domain=result.get("domain"),
                    name1_registry_ids=[
                        i for i in (result.get("ror_id"), result.get("lei_id")) if i
                    ],
                    search_client=self._search_client,
                    page_fetcher=self._page_fetcher,
                    llm_client=self._llm_client,
                    ror_client=self._ror_client,
                    lei_client=self._lei_client,
                    cache=cache,
                    settings=self._settings,
                    # The Sol resolver runs this lane after the website step,
                    # so the organisation's own site can be asked first. Only
                    # a domain the ownership guard accepted is in `domain`; an
                    # unverified one would send the search to the wrong site.
                    prefer_domain=(
                        (result.get("domain") or None)
                        if (
                            result.get("_sol_ctx") is not None
                            and self._settings.dept_search_on_domain_first
                        )
                        else None
                    ),
                )
            except Exception:
                logger.exception(
                    "[%s] dept fall-through failed for %s",
                    record.record_id,
                    slot,
                )
                continue

            # The lane answers in two ways, and this path only ever read one
            # of them. A CONFIRMATION — the model was shown the evidence, was
            # never told what the record said, and produced the record's own
            # value back — establishes the canonical form; it arrives in
            # `confirmed` with no proposal attached. `_apply_grounded` records
            # it (`_ev_input_confirmed`, which is what stops the derived
            # "left exactly as supplied" flag); this path fell straight
            # through the `proposal is None` check below and recorded
            # nothing, so a department the lane HAD established shipped
            # `input:low` under "the canonical form could not be
            # established" — Boston Children's "Harvard Medical School",
            # confirmed against the web and flagged anyway.
            #
            # The lane reports every department under `name2`, whichever slot
            # it was asked about; `slot` is the one this record's value lives
            # in.
            if grounded.confirmed.get("name2"):
                result.setdefault("_ev_input_confirmed", set()).add(slot)
                logger.info(
                    {
                        "record_id": record.record_id,
                        "step": "dept_input_confirmed",
                        "field": slot,
                        "value": grounded.confirmed["name2"],
                    }
                )

            proposal = grounded.name2
            if proposal is None or not proposal.value:
                continue

            decision = name_gate.evaluate(
                result,
                slot,
                proposal.value,
                incumbent=value,
                street=result.get("street1_original"),
                country=result.get("country_region_key") or result.get("country"),
                registry=proposal.registry,
                from_registry=proposal.from_registry,
                settings=self._settings,
            )
            if not decision.allow:
                result.setdefault("_ev_name_suggestion", {})[slot] = (
                    decision.suggestion or proposal.value
                )
                _note_suggestion(
                    result,
                    field=slot,
                    value=decision.suggestion or proposal.value,
                    lane="ror" if proposal.from_registry else "grounded",
                    reason=str(decision.reason or "refused"),
                )
                continue

            if proposal.from_registry:
                _ok, _why = _dept_registry_match_anchored(result, slot, proposal)
                if not _ok:
                    # The slot keeps what it holds — Tier 2's expansion of the
                    # record's own words — and the match travels as a
                    # suggestion. Department Domain is NOT taken: it names the
                    # unit that was just refused.
                    _refuse_dept_registry_match(result, slot, proposal, _why)
                    continue
                _write_registry_name(
                    result,
                    slot,
                    proposal.value,
                    registry=proposal.registry or "ROR",
                    identifier=proposal.registry_id,
                    rule_id="dept-fallthrough:registry-reverified",
                    incumbent=value,
                    variants=proposal.variants,
                )
                _dept_domain_from_registry(result, slot, proposal)
            else:
                _write(
                    result,
                    f"{slot}_enriched",
                    _keep_unit_construction(result, slot, proposal.value),
                    llm_evidence(
                        ("serp", "fetch", "llm_grounded")
                        if proposal.evidence_index is not None
                        else ("llm_grounded",),
                        tier=3,
                        prompt_version=GROUNDED_RESOLVER_PROMPT_VERSION,
                        deployment=self._settings.openai_model,
                        self_reported=proposal.self_reported,
                        source_url=proposal.source_url,
                        rule_id=f"dept-fallthrough:{slot}",
                        extra={
                            "input_value": value,
                            "evidence_index": proposal.evidence_index,
                        },
                    ),
                )
            result.setdefault("_ev_name_verdict", {})[slot] = decision.verdict
            counts = result.get("_name_counts")
            if counts is not None:
                counts["llm_name_written"] += 1

    async def _grounded_fallthrough(
        self,
        result: dict[str, Any],
        record: EnrichmentRecord,
        cache: BatchCache,
    ) -> None:
        """Offer an unresolved record to the grounded lane before finalising.

        The early returns this backstops are all of the form "this branch has
        nothing more to contribute" — which was read as "the record is
        finished". For a record whose Name 1 no registry matched, those are
        different statements, and treating them as one is what put 37 records
        into "left exactly as supplied" without a model ever being asked.

        Runs at most once per record (`_lane_ran`), and only under
        LLM_FALLBACK_AUTHORITATIVE, so the legacy A/B arm keeps the old
        control flow exactly.
        """
        if not self._settings.llm_fallback_authoritative:
            return
        if result.get("_lane_ran") or not self._name1_unresolved(result):
            return
        result["_lane_ran"] = True

        inputs = result.get("_lane_inputs") or {}
        logger.info(
            {
                "record_id": record.record_id,
                "step": "grounded_fallthrough",
                "name1": inputs.get("name1"),
                "reason": "early_return_left_name1_unresolved",
            }
        )
        try:
            grounded = await run_grounded_resolver(
                record.record_id,
                name1=inputs.get("name1"),
                name2=inputs.get("name2"),
                street=inputs.get("street1") or record.street,
                city=record.city,
                state=record.state,
                country=record.country,
                country_code=(
                    result.get("_tier1_country_code") or country_to_iso_code(record.country)
                ),
                routing_type=result.get("routing_type") or "unknown",
                domain=result.get("domain"),
                name1_registry_ids=[i for i in (result.get("ror_id"), result.get("lei_id")) if i],
                search_client=self._search_client,
                page_fetcher=self._page_fetcher,
                llm_client=self._llm_client,
                ror_client=self._ror_client,
                lei_client=self._lei_client,
                cache=cache,
                settings=self._settings,
            )
        except Exception:
            logger.exception(
                "[%s] grounded fall-through failed",
                record.record_id,
            )
            return

        if grounded.degraded:
            tier3_result: Tier3Result = await run_tier3(
                record_id=record.record_id,
                name1=inputs.get("name1"),
                name2=inputs.get("name2"),
                name3=inputs.get("name3"),
                name4=inputs.get("name4"),
                name5=inputs.get("name5"),
                contact=inputs.get("contact"),
                street=inputs.get("street1") or record.street,
                city=record.city,
                state=record.state,
                zip_code=record.zip,
                country=record.country,
                llm_client=self._llm_client,
            )
            _apply_tier3(result, tier3_result, self._settings.openai_model)
        else:
            self._apply_grounded(result, grounded)

    async def _finalise_and_return(
        self,
        result: dict[str, Any],
        start: float,
        record: EnrichmentRecord,
        cache: BatchCache,
    ) -> EnrichmentResult:
        """Resolve website (B/C if needed), probe for unit URL, run
        address Stage 1, finalise, and return.

        Also the §1d fall-through: a record arriving here with Name 1 still
        unresolved has not yet been offered to the grounded lane, and is,
        before it is finalised.
        """
        if result.get("_sol_ctx") is not None:
            return await self._finalise_and_return_sol(
                result,
                start,
                record,
                cache,
            )
        await self._grounded_fallthrough(result, record, cache)
        await self._dept_fallthrough(result, record, cache)
        self._name_post_checks(result)
        # Tier 1 retry FIRST: a registry hit here supplies both the id and a
        # domain with registry provenance, which must be in place before the
        # website paths propose a candidate and before finalise decides whether
        # to raise `domain-unverified`.
        await self._retry_tier1_after_canonicalisation(record, result)
        # After the canonicalisation retry, so a corrected FULL name is tried
        # before the stripped head — a match on the whole name is always the
        # better one.
        await self._site_qualifier_retry(record, result)
        # The Wikidata website claim for a record the registries resolved —
        # retained here, BEFORE a candidate domain exists, because that is
        # when the lane can still be asked. See `_retain_wikidata_website`.
        await self._retain_wikidata_website(record, result)
        await self._maybe_resolve_website_bc(record, result, cache)
        # Defensive: every path that writes a website now writes the matching
        # domain through _apply_domain, so the two can no longer diverge. Kept
        # so a website arriving by some other route still reaches the guard
        # rather than leaving the department probe without a base domain.
        if not result.get("domain") and result.get("website_url"):
            _apply_domain(
                result,
                result["website_url"],
                settings=self._settings,
            )
        # Wikidata's P856, settled now that there IS a candidate domain to
        # compare it against. Counts only, plus the corroboration marker —
        # never a withdrawal. No-ops on every record the lane did not match.
        self._corroborate_domain_from_wikidata(result)
        # Fix 3 — read the candidate site. After the website paths have
        # proposed (and the ownership guard has judged) a candidate, so there
        # IS one to read; before the department probe, so a domain the page
        # read withdraws is not then mined for department URLs.
        await self._corroborate_domain(record, result)
        await self._probe_department_url(record.record_id, result, cache)
        # After the probe, so the redirect resolution it may already have made
        # is warm and this costs nothing extra; before `finalise`, because
        # `compute_flags` runs in there and is what turns the evidence key into
        # the `entity-superseded` flag.
        await self._check_liveness(record, result, cache)
        await self._run_address_stage(result, record)
        result = finalise(result, start)
        self._emit_retry_trace(record, result)
        return EnrichmentResult(**result)

    async def _finalise_and_return_sol(
        self,
        result: dict[str, Any],
        start: float,
        record: EnrichmentRecord,
        cache: BatchCache,
    ) -> EnrichmentResult:
        """The funnel under the Sol resolver. The same steps as
        :meth:`_finalise_and_return`, with two differences:

        * the record call (:meth:`_sol_stage`) takes the place of the
          open-web search for an unresolved Name 1 and of Tier 3. It has
          usually run already, before the department lanes; a record that
          returned early reaches it here;
        * the department search runs AFTER the website has been resolved and
          read, so it can be asked on the organisation's own site first
          (``DEPT_SEARCH_ON_DOMAIN_FIRST``). The department rules that judge
          a settled name block run after it, where they can see what it wrote.
        """
        await self._sol_stage(record, result, cache)
        await self._retry_tier1_after_canonicalisation(record, result)
        await self._site_qualifier_retry(record, result)
        await self._retain_wikidata_website(record, result)
        await self._maybe_resolve_website_bc(record, result, cache)
        if not result.get("domain") and result.get("website_url"):
            _apply_domain(
                result,
                result["website_url"],
                settings=self._settings,
            )
        self._corroborate_domain_from_wikidata(result)
        await self._corroborate_domain(record, result)
        self._sol_retain_open_dept_lines(result)
        await self._dept_fallthrough(result, record, cache)
        self._name_post_checks(result)
        await self._probe_department_url(record.record_id, result, cache)
        await self._check_liveness(record, result, cache)
        await self._run_address_stage(result, record)
        # The Sol resolver's transients. `resolver_call` is the one thing the
        # record keeps: whether its call was answered, and if not, why.
        ctx = result.pop("_sol_ctx", None)
        result.pop("_street_dept_early", None)
        result.pop("_sol_pre", None)
        result.pop("_sol_stage_ran", None)
        result.pop("_sol_line_kinds", None)
        result.pop("_sol_cleared", None)
        if ctx is not None and ctx.answer is not None:
            result["resolver_call"] = ctx.answer.status
        result["_promote_completed_name"] = self._settings.sol_promote_completed_name
        result = finalise(result, start)
        self._emit_retry_trace(record, result)
        return EnrichmentResult(**result)

    @staticmethod
    def _sol_retain_open_dept_lines(result: dict[str, Any]) -> None:
        """Give the department search every line that is still open.

        The department search reads ``{slot}_enriched``. A line no lane has
        touched has no enriched value until `finalise` retains the supplied
        one — which, in the previous design, did not matter for Name 2: the
        open-web search for Name 1 carried Name 2 along with it. That search
        is gone here (the record call identifies the organisation), so the
        retention is made now, with the same write `finalise` would make
        later and from the same source, and the department search then sees
        the line like any other. A line preprocessing or the Sol stage
        emptied stays empty.
        """
        cleared = result.get("_preprocess_cleared") or set()
        merged_names = (result.get("_uc0_merged") or {}).get("names") or {}
        for slot in DEPT_SLOTS:
            if result.get(f"{slot}_enriched") is not None or slot in cleared:
                continue
            orig = merged_names.get(slot) if merged_names else result.get(f"{slot}_original")
            if not (orig and str(orig).strip()):
                continue
            _write(
                result,
                f"{slot}_enriched",
                str(orig).strip(),
                deterministic_evidence(
                    "passthrough:input-retained",
                    producer="input",
                    evidence_ref={
                        "input_field": (f"{slot}:merged" if merged_names else f"{slot}_original"),
                    },
                ),
            )

    async def _street_department_early(
        self,
        record: EnrichmentRecord,
        result: dict[str, Any],
        pre: Any,
        ctx: _SolContext,
    ) -> None:
        """Move a department the address stage finds in a street line into
        the name block now, instead of at the end of the record.

        The address stage is the only thing that recognises some departments
        in the street block: the leftover of a Street 2-5 line its street-line
        question classes as a department, and a c/o or Attn payload that names
        a unit. It runs last, so until now such a line reached the name block
        after every lookup had finished and shipped exactly as it was typed.

        Here the stage is run once, early, on the block as preprocessing left
        it, and ONLY its department finding is used: same rules, same question,
        same placement (the first empty name line; never a value carrying a
        digit). Everything else it computes is discarded; the run at the end
        of the record still owns the address fields. The two runs share one
        memo, so each street line is asked about once.

        The line is recorded as moved out of a street field, like a department
        the preprocessing router moved, so the same normalisation and the same
        "moved, not yet confirmed" flag apply when no lane confirms it.
        """
        if not self._settings.street_department_early:
            return
        if not any((getattr(pre, f"street{n}", None) or "").strip() for n in range(1, 6)):
            return
        target = next(
            (s for s in DEPT_SLOTS if not (getattr(pre, s, None) or "").strip()),
            None,
        )
        if target is None:
            return
        try:
            addr = await process_address(
                record_id=record.record_id,
                name1=pre.name1,
                name2=pre.name2,
                name3=pre.name3,
                name4=pre.name4,
                name5=pre.name5,
                street=pre.street1,
                street_2=pre.street2,
                street_3=pre.street3,
                street_4=pre.street4,
                street_5=pre.street5,
                city=record.city,
                state=record.state,
                zip_code=record.zip,
                country=record.country,
                po_box=record.po_box,
                care_of_enriched=pre.care_of,
                llm_client=self._llm_client,
                residual_memo=ctx.address_memo,
            )
        except Exception as exc:  # noqa: BLE001 — the late run still happens
            logger.warning(
                "[%s] early street-department pass failed (non-fatal): %s",
                record.record_id,
                exc,
            )
            return
        department = trim_fragment(addr.department_addendum)
        if not department or not residual_may_relocate(department):
            return
        # Already stated in the name block: nothing to add.
        folded = residual_memo_key(department)
        if any(residual_memo_key(getattr(pre, s, None)) == folded for s in NAME_SLOTS):
            return
        department = smart_title_case(department) or department
        setattr(pre, target, department)
        pre.names_from_street.add(target)
        pre.slot_origins[target] = dept_block.ORIGIN_STREET
        result["_street_dept_early"] = {target: department}
        logger.info(
            {
                "record_id": record.record_id,
                "step": "street_department_early",
                "field": target,
                "value": department,
            }
        )

    # ── The Sol stage ────────────────────────────────────────────────────

    def _sol_overflow(
        self,
        record: EnrichmentRecord,
        block_names: dict[str, str | None],
        ctx: _SolContext,
    ) -> Any:
        """UC 0 under the Sol resolver: the rule gate, plus what the record
        call said about the pairs the gate left open.

        The gate decides every pair it can (``enrichment.output.overflow_check``).
        A pair it cannot decide is not merged on the first pass; it is
        recorded here and put to the record call, and the answer is applied
        on the second pass. Rules first: the call's opinion on a pair the
        gate decided is never read.
        """
        decisions: dict[tuple[str, str], bool] = {}
        undecided: list[tuple[str, str]] = []
        by_rule = by_call = 0
        for pair, verdict in rule_gate(block_names).items():
            if verdict == RULE_SPLIT:
                decisions[pair] = True
                by_rule += 1
            elif verdict == RULE_UNDECIDED:
                if pair in ctx.overflow:
                    decisions[pair] = ctx.overflow[pair]
                    by_call += int(ctx.overflow[pair])
                else:
                    undecided.append(pair)
        ctx.undecided_pairs = undecided
        if not ctx.restarted:
            self._sol_counts["overflow_by_rule"] += by_rule
        self._sol_counts["overflow_by_call"] += by_call
        if decisions or undecided:
            logger.info(
                {
                    "record_id": record.record_id,
                    "step": "sol_overflow_gate",
                    "joined": [f"{a}/{b}" for (a, b), v in decisions.items() if v],
                    "undecided": [f"{a}/{b}" for a, b in undecided],
                }
            )
        return block_from_decisions(
            block_names,
            decisions,
            reasoning="rule gate / record call (Sol resolver)",
        )

    def _sol_org_open(self, result: dict[str, Any]) -> str | None:
        """Name 1 as the rules left it, when no registry has identified the
        organisation; None when there is nothing to identify or it is done."""
        name1 = (result.get("_lane_inputs") or {}).get("name1")
        if not name1 or not str(name1).strip():
            return None
        if result.get("ror_id") or result.get("lei_id"):
            return None
        if "name1" in (result.get("_registry_name_fields") or ()):
            return None
        if result.get("error"):
            return None
        return str(name1).strip()

    def _sol_view(
        self,
        record: EnrichmentRecord,
        result: dict[str, Any],
        *,
        identify: bool,
        affiliation: bool = False,
    ) -> sol.RecordView:
        """The record as the call is shown it: the name block and address as
        the rules left them, which lines are open, and which are locked."""
        pre = result.get("_sol_pre")
        ctx: _SolContext = result["_sol_ctx"]
        names = {
            slot: (getattr(pre, slot, None) if pre is not None else getattr(record, slot, None))
            for slot in NAME_SLOTS
        }
        # The street lines as the rules left them: a line preprocessing
        # emptied (its content routed to a name line) must not reappear.
        streets = [
            s
            for s in (
                getattr(pre, f"street{n}", None)
                if pre is not None
                else (record.street if n == 1 else getattr(record, f"street{n}", None))
                for n in range(1, 6)
            )
            if s
        ]
        locked = name_locks.locked_lines(names, result)
        judge = name_locks.open_lines(names, result)
        self._sol_counts["locked_lines"] += len(locked)
        name1 = (names.get("name1") or "").strip()
        suspicious = {s.lower() for s in ctx.suspicious}
        known = None
        website = None
        if not identify and not affiliation and name1:
            known = (result.get("name1_enriched") or name1).strip() or None
            website = result.get("website_url") or (
                f"https://{result['domain']}" if result.get("domain") else None
            )
        return sol.RecordView(
            names=names,
            streets=streets,
            postal_code=record.zip,
            city=record.city,
            state=record.state,
            country=record.country,
            email=(getattr(pre, "email", None) if pre is not None else None) or record.email,
            contact=(getattr(pre, "contact", None) if pre is not None else None) or record.contact,
            identify_organisation=identify,
            find_affiliation=affiliation,
            known_organisation=known,
            known_website=website,
            judge=judge,
            locked=locked,
            name1_may_be_person=bool(identify and name1.lower() in suspicious),
        )

    async def _sol_ask(
        self,
        record: EnrichmentRecord,
        result: dict[str, Any],
        view: sol.RecordView,
    ) -> sol.SolAnswer:
        """Make the record call and keep its answer on the record's context."""
        ctx: _SolContext = result["_sol_ctx"]
        answer = await self._sol.ask(view)  # type: ignore[union-attr]
        ctx.answer = answer
        ctx.search_asked = ctx.search_asked or view.search
        self._sol_counts["records_asked"] += 1
        self._sol_counts["lines_judged"] += len(answer.lines)
        if not answer.ok:
            self._sol_counts["call_failed"] += 1
        logger.info(
            {
                "record_id": record.record_id,
                "step": "sol_record_call",
                "status": answer.status,
                "error": answer.error,
                "search": view.search,
                "from_cache": answer.from_cache,
                "usd": answer.usd,
                "name1_kind": answer.name1_kind,
                "organisation": answer.org.official_name if answer.org else None,
                "website": answer.org.website if answer.org else None,
                "relation": answer.org.relation if answer.org else None,
                "lines": {s: f"{l.kind}/{l.confidence}" for s, l in answer.lines.items()},
                "locked": sorted(view.locked),
                "reasoning": answer.reasoning,
            }
        )
        return answer

    async def _sol_person_affiliation(
        self,
        record: EnrichmentRecord,
        result: dict[str, Any],
        contact: str,
    ) -> PersonAffiliation:
        """Where the person in Name 1 works, from the record call.

        Returned in the shape the affiliation lane already speaks, so the ROR
        confirmation and everything after it run unchanged. A call that
        failed, or found no employer, is an empty proposal — the record is
        then `person-unresolved`, exactly as before.
        """
        ctx: _SolContext = result["_sol_ctx"]
        result["_sol_stage_ran"] = True
        answer = ctx.answer
        if answer is None:
            view = self._sol_view(record, result, identify=False, affiliation=True)
            # The person is in Contact now; the call is told who it is.
            view.contact = contact
            answer = await self._sol_ask(record, result, view)
        if not answer.ok:
            return PersonAffiliation()
        aff = answer.affiliation
        return PersonAffiliation(
            institution=aff.institution,
            department=aff.department,
            confidence=aff.confidence if aff.institution else "low",
        )

    async def _sol_fetch_page(self, url: str) -> Any:
        """Fetch one page an answer cites, whole, so the name can be looked
        for on it. ``PageContent`` or None. Never raises."""
        try:
            if self._sol_fetch_override is not None:
                return await self._sol_fetch_override(url)
            if self._mock_clients:
                return await self._page_fetcher.fetch_page_content(url)
            if self._sol_verify_fetcher is None:
                self._sol_verify_fetcher = PageFetcher(
                    timeout=self._settings.page_fetch_timeout_seconds,
                    max_chars=_SOL_VERIFY_PAGE_CHARS,
                    store=self._evidence_cache.namespace("sol_fetch"),
                )
            fetcher = self._sol_verify_fetcher
            res = await fetcher.fetch_page_result(url)
            if res.content is not None and not res.content.is_empty():
                return res.content
            if self._evidence_cache.frozen:
                return None
            # One retry as a browser: many sites refuse a plain client and
            # serve the same page to a browser's User-Agent.
            from vat.lookup_grounded import fetch_as_browser

            loop = asyncio.get_running_loop()
            res = await loop.run_in_executor(None, fetch_as_browser, url, fetcher)
            if res.content is not None and not res.content.is_empty():
                return res.content
        except Exception as exc:  # noqa: BLE001 - a fetch must not fail a record
            logger.info("Sol stage: fetch failed for %s: %s", str(url)[:80], exc)
        return None

    async def _sol_stage(
        self,
        record: EnrichmentRecord,
        result: dict[str, Any],
        cache: BatchCache,
    ) -> None:
        """The one record call, and what is done with its answer.

        Runs once per pass. In order:

        1. Work out what is still open: the organisation (no registry match),
           the pairs the overflow gate left undecided, the plain names
           preprocessing could not classify, the name lines no rule can read.
        2. Nothing open: return, no call.
        3. An organisation answered before (the organisation store) needs no
           search. Otherwise ask, once: with web search when the organisation
           is unknown, without when only lines are open.
        4. If the answer joins a split name or finds a person, restart the
           record with that decision (:class:`_SolRestart`).
        5. Otherwise apply it: the organisation through the grounded lane's
           guards and the registries, then the name lines (never a locked
           one).

        A call that fails changes nothing: the record keeps what the rules
        and the registries gave it, is flagged by the ordinary flag rules,
        and is not marked enriched, so the next run asks again.
        """
        ctx: _SolContext | None = result.get("_sol_ctx")
        if ctx is None or self._sol is None or result.get("_sol_stage_ran"):
            return
        result["_sol_stage_ran"] = True
        try:
            await self._sol_stage_inner(record, result, cache, ctx)
        except _SolRestart:
            raise
        except Exception:  # noqa: BLE001 - the stage must never fail a record
            logger.exception("[%s] Sol stage failed", record.record_id)

    async def _sol_stage_inner(
        self,
        record: EnrichmentRecord,
        result: dict[str, Any],
        cache: BatchCache,
        ctx: _SolContext,
    ) -> None:
        pre = result.get("_sol_pre")
        if pre is None:
            return
        org_name = self._sol_org_open(result)
        key = sol.org_key(org_name, record.city, record.state, record.country)
        if not org_name:
            await self._sol_stage_locked(record, result, cache, ctx, pre, None, key)
            return
        # One organisation, one search — also when several of its records are
        # being enriched at the same moment (records are processed
        # concurrently, and ADF sends them ordered by customer code, so an
        # organisation's records arrive together). The first record to get
        # here asks; the others wait and then find its answer in the store.
        lock = self._sol_org_locks.setdefault(key, asyncio.Lock())
        async with lock:
            await self._sol_stage_locked(record, result, cache, ctx, pre, org_name, key)

    async def _sol_stage_locked(
        self,
        record: EnrichmentRecord,
        result: dict[str, Any],
        cache: BatchCache,
        ctx: _SolContext,
        pre: Any,
        org_name: str | None,
        key: str,
    ) -> None:
        # `stored` may be an EMPTY entry: the organisation was searched for
        # before and nobody could identify it. It is then not searched again.
        stored = self._sol.store.get(key) if org_name else None  # type: ignore[union-attr]
        names = {slot: getattr(pre, slot, None) for slot in NAME_SLOTS}
        open_lines = name_locks.open_lines(names, result)
        first_pass = not ctx.restarted

        # ── 1-3. Ask, when something is open and nothing was asked yet ───
        answer = ctx.answer
        if answer is None:
            identify = bool(org_name) and stored is None
            if identify or open_lines:
                view = self._sol_view(record, result, identify=identify)
                if stored is not None and not stored.empty:
                    # Answered before: the call is told who the organisation
                    # is and spends nothing on finding it again.
                    view.known_organisation = stored.official_name or org_name
                    view.known_website = stored.website
                answer = await self._sol_ask(record, result, view)
        elif (
            org_name
            and stored is None
            and answer.ok
            and answer.org is None
            and not ctx.search_asked
        ):
            # Second pass, and the name the registries were now asked about
            # (a split name joined) is one nobody has looked up: the first
            # call ran with search off because a registry had matched the
            # fragment. The one case a record is asked twice.
            view = self._sol_view(record, result, identify=True)
            answer = await self._sol_ask(record, result, view)

        if answer is not None and not answer.ok:
            result["resolver_call"] = answer.status
            answer = None

        # ── 4. Decisions that change what the registries are asked ───────
        if answer is not None and first_pass:
            restart = self._sol_decisions(record, result, ctx, answer, names)
            if restart:
                raise _SolRestart()

        # ── 5. Apply ────────────────────────────────────────────────────
        org = stored if stored is not None and not stored.empty else None
        if stored is not None:
            self._sol_counts["org_from_store"] += 1
        elif org_name and answer is not None and answer.asked_identify:
            # Stored under the name as it now stands (a split name joined),
            # which is why this happens after the restart decision. An answer
            # that identified nobody is stored too, as an empty entry.
            org = answer.org
            self._sol.store.put(  # type: ignore[union-attr]
                key,
                org if org is not None else sol.SolOrg(),
            )
        if org_name and org is not None:
            await self._sol_apply_org(record, result, cache, org, org_name)
        if answer is not None:
            self._sol_apply_lines(record, result, pre, answer)

    def _sol_decisions(
        self,
        record: EnrichmentRecord,
        result: dict[str, Any],
        ctx: _SolContext,
        answer: sol.SolAnswer,
        names: dict[str, str | None],
    ) -> bool:
        """Read the two decisions the rules left to the record call, and say
        whether the record has to start again.

        * A pair the overflow gate could not decide is one name when the
          call says the lower line is a ``continuation``, with medium or high
          confidence (the rule the separate overflow call applied).
        * A plain name preprocessing could not classify is a person when the
          call says so with high confidence (Name 1: when it says Name 1 is a
          person and names no organisation).

        Every undecided pair and name is recorded either way, so the second
        pass has nothing left open.
        """
        supplied = {slot: getattr(record, slot, None) for slot in NAME_SLOTS}
        any_yes = False

        for upper, lower in ctx.undecided_pairs:
            line = answer.line_for_value(supplied.get(lower)) or answer.lines.get(lower)
            joined = bool(
                line is not None
                and line.kind == sol.KIND_CONTINUATION
                and line.confidence in ("high", "medium")
                and not name_locks.is_locked(lower, supplied.get(lower), result)
            )
            ctx.overflow[(upper, lower)] = joined
            any_yes = any_yes or joined

        name1 = _sol_fold(names.get("name1"))
        for candidate in ctx.suspicious:
            folded = _sol_fold(candidate)
            if not folded:
                continue
            is_person = False
            if name1 and folded == name1:
                is_person = answer.name1_kind == "person" and answer.org is None
            else:
                for slot in DEPT_SLOTS:
                    value = names.get(slot)
                    if not value or folded not in _sol_fold(value):
                        continue
                    line = answer.line_for_value(value)
                    if (
                        line is not None
                        and line.confidence == "high"
                        and line.kind in (sol.KIND_PERSON, sol.KIND_CARE_OF)
                        and not name_locks.is_locked(slot, value, result)
                    ):
                        is_person = True
            ctx.persons[candidate.lower()] = is_person
            if is_person:
                self._sol_counts["persons_by_call"] += 1
            any_yes = any_yes or is_person
        return any_yes

    async def _sol_apply_org(
        self,
        record: EnrichmentRecord,
        result: dict[str, Any],
        cache: BatchCache,
        org: sol.SolOrg,
        name1: str,
    ) -> None:
        """Check the organisation the record call named, then write it.

        The model's answer is a proposal. What authorises it is the pipeline's
        own code, in this order:

        1. the pages it cites are fetched HERE, and the official name must be
           written on one of them;
        2. the grounded lane's guards: not address-like, written in the
           evidence, the same organisation as the record's name;
        3. ROR / GLEIF are asked about the name, with every registry guard. A
           match writes the registry's name and identifier;
        4. the name gate at the write.

        The website goes through the one domain write path and its ownership
        guard. "Renamed / taken over" raises the existing `entity-superseded`
        flag and never rewrites the name.
        """
        # "Christ Hospital, The" is how a directory sorts a name, not how it
        # is written; a page states it in reading order.
        official = sol.article_first(org.official_name)
        urls = list(
            dict.fromkeys(u for u in (org.source_url, org.website) if u and str(u).strip())
        )[:_SOL_MAX_VERIFY_FETCHES]
        evidence: list[EvidenceItem] = []
        texts: dict[str, str] = {}
        for url in urls:
            page = await self._sol_fetch_page(url)
            text = _sol_page_text(page)
            texts[url] = text
            evidence.append(
                EvidenceItem(
                    index=len(evidence),
                    url=url,
                    serp_snippet=_sol_name_window(text, official) if official else "",
                    page=page,
                )
            )
        fetched = any(item.fetched for item in evidence)

        # The record states the organisation's legal form and the answer does
        # not ("Viagen Inc" / "Viagen", "Renovo Solutions, LLC" / "Renovo
        # Solutions"): a website shows the trading name. Such an answer says
        # nothing the record did not, and adopting it would delete the legal
        # form the record supplied. It is the record's own name, confirmed
        # when the name is written on a page we fetched; it is never written
        # and never offered to the reviewer as a suggestion.
        supplied_key = normalize_key(name1)
        official_key = normalize_key(official)
        legal_form_only = bool(
            official_key
            and official_key != supplied_key
            and official_key == normalize_key(strip_legal_suffix(official))
            and official_key == normalize_key(strip_legal_suffix(name1))
        )

        grounded: GroundedResult | None = None
        #: Why no page of ours states the proposed name, when none does.
        unverified_reason: str | None = None
        if legal_form_only:
            hit = next(
                (
                    item
                    for item in evidence
                    if item.fetched
                    and _grounded_appears_in(official, _grounded_flatten(item.render()))
                ),
                None,
            )
            if hit is None and official and not fetched:
                self._sol_counts["org_pages_did_not_load"] += 1
            if hit is not None:
                grounded = GroundedResult(
                    ran=True,
                    query="sol:record-call",
                    evidence=evidence,
                    confirmed={"name1": name1},
                    confirmed_source={"name1": hit.url},
                )
            logger.info(
                {
                    "record_id": record.record_id,
                    "step": "sol_legal_form_kept",
                    "supplied": name1,
                    "proposed": official,
                    "confirmed_on": hit.url if hit is not None else None,
                }
            )
        elif official and not fetched:
            self._sol_counts["org_pages_did_not_load"] += 1
            visited = {str(u).rstrip("/") for u in (org.visited or [])}
            cited = str(org.source_url or "").rstrip("/")
            if self._settings.sol_trust_model_opened_page and cited and cited in visited:
                # ENRICHMENT_SOL_TRUST_MODEL_OPENED_PAGE: our fetch was
                # refused, but the API reports the model opened this page.
                # Its statement of what the page says stands in for our read.
                evidence = [
                    EvidenceItem(
                        index=0,
                        url=org.source_url or "",
                        serp_title=official,
                        serp_snippet="stated on the page the model opened "
                        "(our own fetch was refused)",
                    )
                ]
                fetched = True
            else:
                logger.info(
                    {
                        "record_id": record.record_id,
                        "step": "sol_cited_pages_did_not_load",
                        "proposed": official,
                        "urls": urls,
                    }
                )
                # No page of ours states the name. It goes to the fallback
                # below, as a name only the model supports.
                unverified_reason = "sol_cited_page_did_not_load"

        if official and fetched and not legal_form_only:
            haystacks = [_grounded_flatten(item.render()) for item in evidence]
            index = next(
                (i for i, hay in enumerate(haystacks) if _grounded_appears_in(official, hay)),
                None,
            )
            try:
                grounded = await run_grounded_resolver(
                    record.record_id,
                    name1=name1,
                    name2=None,
                    street=(result.get("_lane_inputs") or {}).get("street1") or record.street,
                    city=record.city,
                    state=record.state,
                    country=record.country,
                    country_code=(
                        result.get("_tier1_country_code") or country_to_iso_code(record.country)
                    ),
                    routing_type=result.get("routing_type") or "unknown",
                    domain=result.get("domain"),
                    name1_registry_ids=[],
                    search_client=self._search_client,
                    page_fetcher=self._page_fetcher,
                    llm_client=self._llm_client,
                    ror_client=self._ror_client,
                    lei_client=self._lei_client,
                    cache=cache,
                    settings=self._settings,
                    supplied_evidence=evidence,
                    supplied_extraction={
                        "name1_canonical": official,
                        "name2_canonical": None,
                        # Name 2 is not this call's business here.
                        "name2_kind": "person",
                        "per_field_confidence": {"name1": org.confidence},
                        "evidence_index": {"name1": index},
                        "reasoning": "",
                    },
                )
            except Exception:  # noqa: BLE001
                logger.exception(
                    "[%s] Sol stage: grounded check failed",
                    record.record_id,
                )
                grounded = None
            if grounded is not None and grounded.dropped.get("name1") == "not_in_evidence":
                unverified_reason = "sol_name_not_on_cited_page"
            elif grounded is not None and grounded.dropped.get("name1") == "address_like":
                # Refused, and it stays refused. The reviewer still sees it.
                _note_suggestion(
                    result,
                    field="name1",
                    value=official,
                    lane="grounded",
                    reason="sol_refused_address_like",
                )

        # ── A name no page of ours states ───────────────────────────────
        # The cited page refused our fetch, or does not carry the name. The
        # previous design wrote its own model's names with no page at all,
        # under one gate: the name must be the SAME organisation as the
        # record's (a respelling, an expanded abbreviation, a repaired cut).
        # The record call's name gets exactly that standing and no more: it
        # is written as a model-only name, through the same gate at the
        # write; the registries are asked about it afterwards (Tier 1 retry);
        # and a name the gate refuses is shown to the reviewer, never lost.
        unverified = False
        if unverified_reason and official and official_key != supplied_key:
            verdict = classify_name_change(name1, official)
            if grounded is None:
                grounded = GroundedResult(
                    ran=True,
                    query="sol:record-call",
                    evidence=evidence,
                )
            if self._settings.sol_accept_unverified_name and verdict != VERDICT_DIFFERENT:
                grounded.dropped.pop("name1", None)
                grounded.suggestions.pop("name1", None)
                grounded.name1 = GroundedProposal(
                    field="name1",
                    value=official,
                    proposed=official,
                    origin=ORIGIN_LLM,
                    self_reported=org.confidence,
                    verdict=verdict,
                )
                unverified = True
            else:
                grounded.dropped["name1"] = (
                    "identity_not_preserved" if verdict == VERDICT_DIFFERENT else unverified_reason
                )
                grounded.suggestions["name1"] = official
            logger.info(
                {
                    "record_id": record.record_id,
                    "step": "sol_unverified_name",
                    "reason": unverified_reason,
                    "proposed": official,
                    "verdict": verdict,
                    "to_gate": unverified,
                }
            )

        if grounded is not None and (grounded.settled_anything or grounded.suggestions):
            self._apply_grounded(
                result,
                grounded,
                prompt_version=sol.PROMPT_VERSION,
                deployment=self._sol.deployment if self._sol else None,
            )
            proposal = grounded.name1
            outcome = (
                "org_registry"
                if proposal and proposal.from_registry
                else "org_adopted_unverified"
                if proposal and unverified
                else "org_adopted"
                if proposal
                else "org_confirmed"
                if grounded.confirmed.get("name1")
                else "org_refused"
            )
            self._sol_counts[outcome] += 1
            # Routing only, as the company-canonical lane it replaces did: a
            # name the record call established on the company branch routes
            # the record's department lines the way a canonicalised company
            # name always has (Tier 2 canonical, GLEIF for a unit that is a
            # registered body). The output type is still decided once, in
            # finalise, from registry evidence.
            if (
                outcome != "org_refused"
                and result.get("routing_type") in (None, "unknown")
                and not looks_like_research_institution(name1)
            ):
                result["routing_type"] = "company"
            logger.info(
                {
                    "record_id": record.record_id,
                    "step": "sol_org_outcome",
                    "outcome": outcome,
                    "proposed": official,
                    "written": proposal.value if proposal else None,
                    "dropped": grounded.dropped,
                    "from_store": org.from_store,
                }
            )

        # The call's answer was about another organisation (or an address):
        # then its website and its "renamed" verdict are about that one too.
        refused = bool(
            grounded is not None
            and grounded.dropped.get("name1")
            in (
                "identity_not_preserved",
                "address_like",
            )
        )
        if refused:
            return

        # ── Website ─────────────────────────────────────────────────────
        if (
            org.website
            and not result.get("domain")
            and not result.get("website_url")
            and not result.get("domain_rejected")
        ):
            site = canonicalise_domain(org.website)
            # The organisation's own site states the name this record now
            # ships: our fetch of a page on this very domain found it written.
            # That is the "page identity" ownership condition, established by
            # code. Judged on the SHIPPED Name 1 — the value the guards let
            # through — never on a name they refused.
            shipped = str(result.get("name1_enriched") or "").strip()
            own_page = bool(
                grounded is not None
                and "name1" not in grounded.dropped
                and shipped
                and site
                and any(
                    item.fetched
                    and canonicalise_domain(item.url) == site
                    and _sol_name_window(texts.get(item.url, ""), shipped)
                    for item in evidence
                )
            )
            _apply_domain(
                result,
                org.website,
                settings=self._settings,
                producer_chain=("page_read",) if own_page else ("website_resolver",),
                page_identity=bool(own_page),
            )

        # ── Renamed / acquired ──────────────────────────────────────────
        words = sol.SUPERSEDING.get(org.relation)
        current = (org.current_name or "").strip()
        if (
            words
            and current
            and org.confidence in ("high", "medium")
            and normalize_key(current) != normalize_key(name1)
            and normalize_key(current) != normalize_key(result.get("name1_enriched") or "")
        ):
            # Checked like the name: the new name must be written on a page we
            # fetched ourselves (the page the call cites for it, or one of the
            # pages already read).
            stated = any(_sol_name_window(text, current) for text in texts.values())
            where = org.current_name_url
            if not stated and where:
                stated = bool(
                    _sol_name_window(
                        _sol_page_text(await self._sol_fetch_page(where)),
                        current,
                    )
                )
            if stated:
                detail = f'web: {words}, now "{current}"' + (f" ({where})" if where else "")
                existing = str(result.get("_ev_entity_superseded") or "").strip()
                result["_ev_entity_superseded"] = "; ".join(
                    dict.fromkeys(p for p in (existing, detail) if p),
                )
                self._sol_counts["superseded_flagged"] += 1

    def _sol_apply_lines(
        self,
        record: EnrichmentRecord,
        result: dict[str, Any],
        pre: Any,
        answer: sol.SolAnswer,
    ) -> None:
        """Act on what the record call said a name line is.

        Only three judgements move anything, only at high confidence, only
        while the line still holds the value that was judged, and NEVER on a
        locked line (the lock is checked again here, at the write):

        * ``alias_of_name1`` / ``noise`` — the line says nothing the record
          does not already say; it is cleared;
        * ``care_of`` — the line goes to Care Of, when Care Of is empty;
        * ``address`` — the line goes to the first free street line, where
          the address stage treats it like any other street line. A line that
          only repeats the record's city / region is dropped.

        ``department`` and ``sub_entity`` lines are left for the department
        lanes; ``other_organisation`` and ``unknown`` are left as found.
        ``continuation`` and ``person`` were handled before this point.
        """
        kinds: dict[str, str] = {}
        for slot in DEPT_SLOTS:
            value = (getattr(pre, slot, None) or "").strip()
            if not value:
                continue
            line = answer.line_for_value(value)
            if line is None:
                continue
            kinds[slot] = f"{line.kind}/{line.confidence}"
            # Rules first: a locked line is never moved, whatever was said.
            if name_locks.is_locked(slot, value, result):
                continue
            if not self._settings.sol_line_actions or line.confidence != "high":
                continue
            # A lane has already written this line (a ROR child match).
            written = result.get(f"{slot}_enriched")
            if written and _sol_fold(written) != _sol_fold(value):
                continue

            action: str | None = None
            if line.kind in (sol.KIND_ALIAS, sol.KIND_NOISE):
                if result.get("name1_enriched") or getattr(pre, "name1", None):
                    action = "cleared"
            elif line.kind == sol.KIND_CARE_OF:
                if not (
                    result.get("care_of_enriched")
                    or result.get("care_of_original")
                    or getattr(pre, "care_of", None)
                ):
                    result["care_of_enriched"] = value
                    action = "moved_to_care_of"
            elif line.kind == sol.KIND_ADDRESS:
                place = set(
                    _sol_fold(
                        " ".join(
                            str(p)
                            for p in (record.city, record.state, record.country, record.zip)
                            if p
                        )
                    ).split()
                )
                if place and set(_sol_fold(value).split()) <= place:
                    action = "dropped_repeats_place"
                else:
                    streets = result.setdefault(
                        "_pp_streets",
                        {f"street{n}": result.get(f"street{n}_original") for n in range(1, 6)},
                    )
                    free = next(
                        (
                            f"street{n}"
                            for n in range(1, 6)
                            if not (streets.get(f"street{n}") or "").strip()
                        ),
                        None,
                    )
                    if free is not None:
                        streets[free] = value
                        result[f"{free}_enriched"] = value
                        action = f"moved_to_{free}"
            if action is None:
                continue

            self._sol_clear_line(result, pre, slot, value, line.kind, action)
            self._sol_counts["lines_acted"] += 1
            logger.info(
                {
                    "record_id": record.record_id,
                    "step": "sol_line_action",
                    "field": slot,
                    "value": value,
                    "kind": line.kind,
                    "action": action,
                }
            )
        if kinds:
            result["_sol_line_kinds"] = kinds

    @staticmethod
    def _sol_clear_line(
        result: dict[str, Any],
        pre: Any,
        slot: str,
        value: str,
        kind: str,
        action: str,
    ) -> None:
        """Empty one department line the record call's judgement moved out of
        the name block, and keep every reader of the block in step: the
        preprocessed block the lanes below read, the lane inputs, and the set
        of slots finalise must not restore from the supplied value."""
        setattr(pre, slot, None)
        result.setdefault("_preprocess_cleared", set()).add(slot)
        result.setdefault("_sol_cleared", set()).add(slot)
        inputs = result.get("_lane_inputs")
        if isinstance(inputs, dict):
            inputs[slot] = None
        if result.get(f"{slot}_enriched") is not None:
            _write(
                result,
                f"{slot}_enriched",
                None,
                deterministic_evidence(
                    f"sol:line-{kind}",
                    producer="pipeline",
                    tier=2,
                    evidence_ref={"dropped": value, "action": action},
                ),
            )
        result["_has_dept_signal"] = bool(
            any((getattr(pre, s, None) or "").strip() for s in DEPT_SLOTS)
            or (getattr(pre, "contact", None) or "").strip()
        )

    async def _corroborate_domain(
        self,
        record: EnrichmentRecord,
        result: dict[str, Any],
    ) -> None:
        """Fix 3 — open the candidate website and see whether it names this
        organisation.

        Runs for a record that HAS a candidate — accepted, or discarded by the
        ownership guard and remembered in ``_domain_unverified`` — and is not
        already registry-resolved: a ROR/GLEIF identity is stronger evidence
        than a page, and re-reading the site could only weaken it.

        What the verdict is allowed to do, and what it is not:

        * ``corroborated`` — the ``domain-unverified`` flag is withdrawn (the
          reviewer's question has been answered) and the extracted identity is
          written to ``operating_name``. The ``domain`` FIELD is deliberately
          not written for a candidate the ownership guard refused: accepting on
          a page read would be a fifth ownership condition, and the guard is
          out of this fix's scope. See corroborator_report.md — it is the one
          change this fix recommends and does not make.
        * ``name_mismatch`` — the page names someone else. An accepted domain
          is **withdrawn** (this is johnsoncontrols.com for "AB Controls,
          Inc."); an already-unverified one keeps its flag. Either way the
          reason gains a clause naming what the page said.
        * ``contradicted`` — the page names this organisation but places it
          elsewhere. Noted, never acted on: the name matched, so the site is
          probably right and it is the record's address that is in doubt, which
          is not what ``domain-unverified`` asks a reviewer to check.
        * ``fetch_unavailable`` / ``parked`` / ``no_identity`` — nothing
          changes. We could not look, so we learned nothing, and "learned
          nothing" must never read as either verdict.

        Never writes ``name1_enriched``.
        """
        if not self._settings.page_corroboration_enabled:
            return
        if result.get("ror_id") or result.get("lei_id"):
            return

        accepted = (result.get("domain") or "").strip()
        rejected = result.get("_domain_unverified")
        candidate = accepted or (rejected if isinstance(rejected, str) else "")
        if not candidate:
            return
        name1 = _domain_evidence_name1(result)
        if not name1:
            return

        # §3 — when the ownership guard refused EVERY candidate, the page read
        # is what chooses between them. The guard asks "did anything tie this
        # site to this record"; for these candidates the answer was no for all
        # of them, and the ranker's preference among them is a host-token
        # heuristic that is demonstrably wrong on exactly the records this
        # retry exists for (`labcorp.com` outranking `orchard-labs.com`
        # because "lab" is dropped as generic).
        #
        # The page is better evidence than the ranking, so it decides: the
        # first candidate whose own page identifies the record wins, and if
        # none does the ranker's first choice stands, unchanged from before
        # the retry existed. This can only ever pick among candidates the
        # guard ALREADY saw and refused — it adds no acceptance route.
        if not accepted:
            candidate = await self._page_chooses_candidate(
                record,
                name1,
                result,
                candidate,
            )

        self._page_counts["attempted"] += 1
        corroboration = await corroborate(
            record_id=record.record_id,
            domain=candidate,
            name1=name1,
            city=record.city,
            region=record.state,
            country=record.country,
            postal_code=record.postal_code,
            fetcher=self._page_fetcher,
            cache=self._page_cache,
            llm_client=self._llm_client,
            threshold=self._settings.page_name_match_threshold,
            timeout=self._settings.page_read_timeout_seconds,
        )
        self._page_counts[corroboration.outcome] = (
            self._page_counts.get(corroboration.outcome, 0) + 1
        )
        result["_page_corroboration"] = corroboration.as_dict()
        statement = corroboration.statement
        stated = statement.stated_org_name if statement else None

        if page_identifies_record(corroboration):
            # The reviewer's question — "does this site belong to this
            # organisation?" — has been answered by the site itself, so the
            # answer is written to the field rather than only to the flag.
            #
            # This is the fifth ownership condition, and closing the open item
            # `corroborator_report.md` recorded. The three earlier conditions
            # ask whether some OTHER evidence ties the candidate to the record;
            # this one asks the site. Refusing to consult it while flagging the
            # row "verify this domain" asked a reviewer to do by hand the one
            # check the pipeline had already run and then discarded. It accepts
            # at `provisional` and never at `verified` — a page fetched from
            # the domain it vouches for is one source, not two.
            #
            # A candidate the guard ALREADY accepted is untouched:
            # `_apply_domain` returns the standing decision while `domain` is
            # set, so this can only ever fill an empty field.
            if not (result.get("domain") or "").strip():
                decision = _apply_domain(
                    result,
                    corroboration.source_url or f"https://{candidate}",
                    settings=self._settings,
                    producer_chain=("page_read",),
                    page_identity=True,
                )
                if decision.domain:
                    self._page_counts["domain_accepted"] += 1
            if result.pop("_domain_unverified", None) is not None:
                result["domain_rejected"] = False
                self._page_counts["flag_cleared"] += 1
            # Fix D — the web's claim about this organisation's identity,
            # for the cross-source gate. `operating_name` itself is the
            # witness field; this is the same value under the name the gate
            # looks for.
            result["_src_name_web"] = stated
            result["operating_name"] = stated
            result["operating_name_provenance"] = operating_name_provenance(
                candidate,
            )
            # The extraction date is no longer in the provenance column (it
            # was a decaying token in a field read as a claim). It is not
            # lost: it is on the cache entry the string was always taken
            # from, and on this trace line.
            #
            # Emitted on `enrichment.trace.page` and NOT on this module's
            # logger, which is the difference between a trace and a hope: a
            # batch run attaches its capture handler to the `enrichment.trace.*`
            # loggers by name (`scripts/run_batch.py`), so a line on the module
            # logger reaches no trace file and the date would have been
            # deleted from the export path into nothing. Measured — the first
            # version of this line was on `logger` and produced zero rows in
            # the batch trace.
            page_trace_logger.info(
                json.dumps(
                    {
                        "record_id": result.get("record_id"),
                        "step": "operating_name_extracted",
                        "domain": candidate,
                        "fetched_at": corroboration.fetched_at,
                        "stated_org_name": stated,
                        "provenance": result["operating_name_provenance"],
                    },
                    default=str,
                )
            )
            await self._maybe_feed_retry_from_page(record, result, corroboration)
            return

        if corroboration.outcome == NAME_MISMATCH:
            # not name-consistent — the accept above did not fire.
            note = f"its page states {stated!r}"
            if statement and statement.stated_city:
                note += f" in {statement.stated_city}"
            # Withdrawal needs TWO independent disagreements, and the
            # geographic one at region or country granularity.
            #
            # Measured, not assumed. On the chemspeed batch a name score below
            # the threshold on its own withdrew four correct domains: the page
            # simply carried the fuller legal name ("AquaPhoenix" for
            # "AquaPhoenix Scientific, Inc.", "Analytical Sales and Services,
            # Inc." for "Analytical Sales"). `token_sort_ratio` is
            # length-sensitive by design — that is what makes it safe as
            # GLEIF's guard — and a brand-vs-legal-name variant is exactly the
            # shape it scores low. Requiring the page to ALSO place the
            # organisation in a different state or country leaves the one true
            # positive in that batch standing (Apollo Organic Synthesis in NY
            # against a page for Apollo Olive Oil in Northern California) and
            # drops all four false ones. City alone is not enough: a plant and
            # a head office in one state (Houston / Baytown, TX) are one
            # company.
            elsewhere = location_decides(corroboration)
            # A CITY contradiction completes the pair when the name
            # disagreement is real.
            #
            # The region/country floor exists because a name score under the
            # threshold is a weak signal on its own — a page carrying the
            # fuller legal name scores low and is the right site — so a city
            # difference could not be allowed to withdraw on top of it. That
            # reasoning holds only while "under the threshold" is all the name
            # test says. It now says more: `_name_disagreement_stands` clears
            # the contraction, the acronym and the parent/owner cases first,
            # so what is left is a page that names a DIFFERENT organisation,
            # and a different organisation in a different town is two
            # independent disagreements, not one and a half.
            #
            # 13333920: `heartoftexasdpc.com` states "Heart of Texas Direct
            # Primary Care" (score 57.1) in Waco for a record in McGregor.
            # Both are in TX, so the region floor kept it — and the domain
            # then became the WITNESS that upgraded Name 1 to
            # `input:verified+web`. The floor stays for every withdrawal not
            # paired with a name mismatch.
            different_org = _name_disagreement_stands(
                name1,
                stated or "",
                accepted or "",
            )
            city_contradicted = corroboration.location == "contradicted" and not elsewhere
            city_pair = (
                different_org
                and city_contradicted
                and self._settings.accepted_domain_city_withdrawal_enabled
            )
            if accepted and (elsewhere or city_pair):
                self._withdraw_domain(result, accepted, corroboration, name1)
                self._page_counts["withdrawn"] += 1
                note += (
                    "; the page places it in a different state or country"
                    if elsewhere
                    else f"; {corroboration.location_detail}"
                )
                _revoke_domain_witness(result, accepted, stated, corroboration)
            elif accepted:
                # Reported, not acted on. The reviewer gets the page's own
                # words and decides; the pipeline does not destroy a domain on
                # a name difference alone.
                self._page_counts["mismatch_not_withdrawn"] += 1
            result["_domain_page_note"] = note
            return

        if corroboration.outcome == CONTRADICTED and rejected:
            detail = corroboration.location_detail or "the page places it elsewhere"
            result["_domain_page_note"] = f"its page names this organisation but {detail}"

    async def _maybe_feed_retry_from_page(
        self,
        record: EnrichmentRecord,
        result: dict[str, Any],
        corroboration: Corroboration,
    ) -> None:
        """Offer a page-extracted legal name to Stage 5 as a lookup candidate.

        Config-gated on ``PAGE_EXTRACT_FEEDS_RETRY`` and **off by default**.
        Fix 1's trace showed Stage 5's yield on this population is bounded by
        GLEIF's coverage of private US SMBs rather than by the supply of
        candidate names, so this buys API calls before it buys identifiers —
        it is built, measured and left off rather than assumed useful.

        Two conditions beyond the flag, both from the page statement itself:
        the name must carry an explicit legal form (a brand without one is not
        a registry key), and it must differ materially from Name 1 under
        ``normalize_key`` — the same equality Stage 5 applies to its own
        candidate, since a punctuation variant cannot resolve where the
        original did not.

        Every retry guard applies unchanged: ROR's country and
        distinctive-token guards, GLEIF's name verification, the
        research-institution branch rule. A candidate a guard refuses is a
        clean miss.
        """
        if not self._settings.page_extract_feeds_retry:
            return
        statement = corroboration.statement
        if statement is None or not statement.legal_form_present:
            return
        extracted = (statement.stated_org_name or "").strip()
        current = (result.get("name1_enriched") or "").strip()
        if not extracted or normalize_key(extracted) == normalize_key(current):
            return
        if result.get("ror_id") or result.get("lei_id"):
            return

        logger.info(
            {
                "record_id": record.record_id,
                "step": "page_extract_feeds_retry",
                "candidate": extracted,
                "name1": current,
                "source_url": corroboration.source_url,
            }
        )
        await self._retry_tier1_after_canonicalisation(
            record,
            result,
            candidate=extracted,
        )

    async def _page_chooses_candidate(
        self,
        record: EnrichmentRecord,
        name1: str,
        result: dict[str, Any],
        default: str,
    ) -> str:
        """The refused candidate whose own page identifies the record.

        Falls back to the FIRST — the ranker's own choice, and what shipped
        before the retry existed — when no page identifies it, so a record
        this cannot help is left exactly where it was.
        """
        candidates = [
            c for c in (result.get("_domain_candidates") or ()) if isinstance(c, str) and c.strip()
        ]
        if len(candidates) < 2:
            return default
        for cand in candidates[:_DOMAIN_MAX_ATTEMPTS]:
            corroboration = await corroborate(
                record_id=record.record_id,
                domain=cand,
                name1=name1,
                city=record.city,
                region=record.state,
                country=record.country,
                postal_code=record.postal_code,
                fetcher=self._page_fetcher,
                cache=self._page_cache,
                llm_client=self._llm_client,
                threshold=self._settings.page_name_match_threshold,
                timeout=self._settings.page_read_timeout_seconds,
            )
            if page_identifies_record(corroboration):
                result["_domain_unverified"] = cand
                page_trace_logger.info(
                    json.dumps(
                        {
                            "record_id": result.get("record_id"),
                            "step": "page_chose_candidate",
                            "chosen": cand,
                            "over": [c for c in candidates if c != cand],
                        },
                        default=str,
                    )
                )
                return cand
        result["_domain_unverified"] = candidates[0]
        return candidates[0]

    @staticmethod
    def _withdraw_domain(
        result: dict[str, Any],
        domain: str,
        corroboration: Corroboration,
        name1: str,
    ) -> None:
        """Take back a domain the ownership guard accepted and the page read
        then refuted.

        The only place in the pipeline that removes an accepted ``domain``.
        Recorded as a guard rejection rather than as a silent blank: the
        pipeline had an answer, published it, and then found evidence against
        it, which is the case most worth being able to defend afterwards.
        """
        _write(
            result,
            "domain",
            None,
            Evidence(
                producer_chain=("page_read",),
                confidence_scale=FUZZY_RATIO,
                confidence_value=corroboration.name_score,
                evidence_ref={
                    "withdrawn": domain,
                    "source_url": corroboration.source_url,
                    "stated_org_name": (
                        corroboration.statement.stated_org_name if corroboration.statement else None
                    ),
                },
                rule_id="fix3:page-read-withdraws-domain",
            ),
        )
        result["website_url"] = None
        result["_website_raw"] = None
        result["domain_verified_by"] = None
        result["domain_rejected"] = True
        # The withdrawn domain, so `domain-unverified`'s reason still names the
        # site a reviewer has to look at.
        result["_domain_unverified"] = domain
        # REFUTED, not merely uncorroborated — the site's own page states
        # another organisation's identity. `_ship_unverified_domain` reads
        # this and declines to put the domain back: the two cases arrive at
        # the same flag by opposite routes, and only one of them is a
        # candidate worth shipping.
        result["_domain_refuted"] = True
        result.reject(
            "domain",
            domain,
            GUARD_PAGE_IDENTITY,
            reason=("the site's own page states a different organisation's identity"),
            evidence=Evidence(
                producer_chain=("page_read",),
                confidence_scale=FUZZY_RATIO,
                confidence_value=corroboration.name_score,
                evidence_ref={
                    "claimed_for": name1,
                    "source_url": corroboration.source_url,
                    "stated_org_name": (
                        corroboration.statement.stated_org_name if corroboration.statement else None
                    ),
                },
                rule_id="page-identity-guard",
            ),
        )
        logger.info(
            {
                "record_id": result.get("record_id"),
                "step": "domain_withdrawn_by_page_read",
                "domain": domain,
                "claimed_for": name1,
                "stated_org_name": (
                    corroboration.statement.stated_org_name if corroboration.statement else None
                ),
            }
        )

    def _emit_retry_trace(
        self,
        record: EnrichmentRecord,
        result: dict[str, Any],
    ) -> None:
        """Emit one Stage 5 trace line, then drop the transient slot.

        Runs after ``finalise`` so eligibility is judged from the state the
        record actually ships in — the name slots have settled, the registry
        identifiers are final, and the derived provenance scalar names whoever
        authored ``name1_enriched`` last. The slot is popped unconditionally,
        tracing on or off, so it never reaches pydantic validation.
        """
        trace = result.pop("_retry_trace", None)
        if not self._settings.retry_trace:
            return
        if trace is None:
            trace = _retry_trace_new(record.record_id)
        # A tier — not the input passthrough — authored the final Name 1, and
        # the record still has no registry identity. That is exactly the
        # population Stage 5 exists for, judged from the shipped record rather
        # than from anything the retry itself recorded, so a record the retry
        # never reached is still counted as eligible.
        # Through the grammar's own parser, never `split(":")`: a
        # `web:{domain}:provisional` scalar carries two colons and the naive
        # split puts the domain in the confidence slot. Here it happens to
        # give the same answer, which is exactly why the naive form is worth
        # removing while it is still harmless.
        try:
            source, _, _ = parse_provenance(result.get("name1_provenance") or "")
        except ProvenanceGrammarError:
            source = ""
        has_id = bool(result.get("ror_id") or result.get("lei_id"))
        trace["eligible"] = bool(source) and source != SOURCE_INPUT and not has_id
        if not trace["called"]:
            trace["skipped_reason"] = RETRY_SKIP_NOT_CALLED
        trace.update(
            {
                "name1_original": record.name1,
                "name1_final": result.get("name1_enriched"),
                "name1_provenance": result.get("name1_provenance"),
                "ror_id": result.get("ror_id"),
                "lei_id": result.get("lei_id"),
                "flag_codes": list(result.get("flag_codes") or ()),
                "country": record.country,
            }
        )
        retry_trace_logger.info(json.dumps(trace, default=str))

    async def _run_address_stage(
        self,
        result: dict[str, Any],
        record: EnrichmentRecord,
    ) -> None:
        """Clean, extract, route, and normalise address fields. Runs on
        every return path so unresolved/failed records also get the
        deterministic address cleanup. Address-stage exceptions are
        swallowed — the name enrichment result must still surface."""
        # A name line the Sol stage moved out of the block (to a street line,
        # to Care Of, or dropped) is gone. Falling back to the supplied value
        # here would hand the address stage the very line that was just
        # moved, and it would route part of it back into the name block.
        sol_cleared = result.get("_sol_cleared") or ()
        sol_ctx = result.get("_sol_ctx")

        # The same holds for a name line PREPROCESSING emptied: "6860 N Dallas
        # Pkwy, Suite 200" in Name 2 was recognised as a repeat of the street
        # block and discarded, and falling back to the supplied value here put
        # it back as a second street line (13011036).
        pre_cleared = result.get("_preprocess_cleared") or ()

        def _pick(base: str) -> str | None:
            if (base in sol_cleared or base in pre_cleared) and not result.get(f"{base}_enriched"):
                return None
            return result.get(f"{base}_enriched") or result.get(f"{base}_original")

        # Streets: preprocessing owns them (it may have emptied a slot). Use the
        # recorded post-preprocess values when present, so a cleared slot stays
        # cleared instead of falling back to the raw original.
        pp_streets = result.get("_pp_streets")

        def _street(base: str) -> str | None:
            if pp_streets is not None and base in pp_streets:
                return pp_streets[base]
            return _pick(base)

        try:
            addr = await process_address(
                record_id=record.record_id,
                name1=_pick("name1"),
                name2=_pick("name2"),
                name3=_pick("name3"),
                name4=_pick("name4"),
                name5=_pick("name5"),
                street=_street("street1"),
                street_2=_street("street2"),
                street_3=_street("street3"),
                street_4=_street("street4"),
                street_5=_street("street5"),
                city=record.city,
                state=record.state,
                zip_code=record.zip,
                country=record.country,
                po_box=record.po_box,
                care_of_enriched=_pick("care_of"),
                llm_client=self._llm_client,
                # The Sol resolver ran this stage once already, early, to find
                # a department in a street line. What it was told then is
                # reused, so no street line is asked about twice.
                residual_memo=sol_ctx.address_memo if sol_ctx is not None else None,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Address Stage 1 failed for %s: %s",
                record.record_id,
                exc,
            )
            return
        early = result.get("_street_dept_early") or {}
        if early:
            # The department this run found in the street block is already in
            # the name block (placed early, and since looked up). It is not
            # placed a second time, and it does not stay behind as a street
            # line either.
            addr.department_addendum = None
            placed = {residual_memo_key(v) for v in early.values()}
            fields = (
                "street_cleaned",
                "street_2_cleaned",
                "street_3_cleaned",
                "street_4_cleaned",
                "street_5_cleaned",
            )
            lines = [getattr(addr, f) for f in fields]
            kept = [v for v in lines if v and residual_memo_key(v) not in placed]
            if len(kept) != sum(1 for v in lines if v):
                for f, v in zip(fields, kept + [None] * len(fields)):
                    setattr(addr, f, v)
        merge_address_into_result(result, addr)

    async def _run_lei_lookup(
        self,
        record: EnrichmentRecord,
        result: dict[str, Any],
        name: str,
        country_code: str | None,
    ) -> bool:
        """Tier 1 LEI: resolve official legal name + LEI from GLEIF for a
        company record (the company counterpart to ROR).

        On a verified match, writes ``name1_enriched`` / ``lei_id`` /
        classification / provenance and returns True. On miss /
        below-threshold / API error, leaves the result untouched and
        returns False so the caller falls through to the existing LLM
        company-canonical path. A GLEIF failure NEVER fails the record.

        ``domain`` is intentionally left as-is: GLEIF has no website field,
        and on a ROR company match ROR's domain must be preserved.
        """
        if not self._settings.lei_lookup_enabled:
            return False
        if not name or not name.strip():
            return False

        self._lei_counts["attempts"] += 1
        try:
            lei_res = await self._lei_client.call(
                name,
                country_code=country_code,
                city=record.city,
                state=record.state,
                record_domain=_record_domain_hint(result, record),
            )
        except Exception as exc:  # noqa: BLE001 — GLEIF must never fail a record
            self._lei_counts["errors"] += 1
            logger.warning(
                "[%s] Tier 1 LEI lookup raised (non-fatal): %s",
                record.record_id,
                exc,
            )
            return False

        logger.info(
            {
                "record_id": record.record_id,
                "step": "tier1_lei",
                "query": name,
                "country_filter": country_code,
                "matched": lei_res.get("matched"),
                "strategy": lei_res.get("strategy"),
                "lei_id": lei_res.get("lei_id"),
                "legal_name": lei_res.get("legal_name"),
                "score": lei_res.get("score"),
            }
        )

        _log_registry_rejections(result, "gleif", lei_res)

        if lei_res.get("error"):
            self._lei_counts["errors"] += 1
            return False
        if not lei_res.get("matched"):
            self._lei_counts["misses"] += 1
            return False

        if lei_res.get("strategy") == "exact":
            self._lei_counts["hits_exact"] += 1
        else:
            self._lei_counts["hits_fuzzy"] += 1

        # The GLEIF token_sort_ratio guard has already verified this match,
        # so the legal name is written unconditionally — same rule as ROR.
        _write_registry_name(
            result,
            "name1",
            lei_res.get("legal_name"),
            registry="GLEIF",
            identifier=lei_res.get("lei_id"),
            rule_id="tier1-lei:name-verified",
        )
        # Fix D — GLEIF's claim about this organisation's identity and
        # registered address, for the cross-source gate in finalise.
        record_registry_identity(
            result,
            "GLEIF",
            lei_res,
            name=lei_res.get("legal_name"),
        )
        _write(
            result,
            "lei_id",
            lei_res.get("lei_id"),
            registry_evidence(
                "gleif",
                lei_res.get("lei_id"),
                rule_id=f"tier1-lei:{lei_res.get('strategy')}",
            ),
        )
        # An LEI proves legal registration, not commercial status — universities,
        # hospitals and foundations hold LEIs too. The classification evidence is
        # recorded; enrichment.names.classifier decides, in finalise().
        _record_gleif_evidence(result, lei_res)
        result["tier_used"] = 1
        result["source"] = "gleif"
        result["confidence"] = lei_res.get("confidence", "high")
        result["enrichment_status"] = "enriched"
        if 2 not in result["use_cases_triggered"]:
            result["use_cases_triggered"].append(2)
        if 3 not in result["use_cases_triggered"]:
            result["use_cases_triggered"].append(3)
        return True

    async def _enrich_single(
        self,
        record: EnrichmentRecord,
        options: EnrichmentOptions,
        cache: BatchCache,
    ) -> EnrichmentResult:
        """Run the pipeline for one record.

        With the Sol resolver the record may be run twice. Whether a name was
        split across two lines, and whether a line is a person, decide what
        preprocessing does and what the registries are asked — so when the
        record call settles one of those (the rules could not), the record
        starts again from the top with the decision in hand. Once: the second
        pass has nothing left to ask.
        """
        if self._sol is None:
            return await self._enrich_single_pass(record, options, cache, None)
        ctx = _SolContext()
        try:
            return await self._enrich_single_pass(record, options, cache, ctx)
        except _SolRestart:
            ctx.restarted = True
            self._sol_counts["records_restarted"] += 1
            logger.info(
                {
                    "record_id": record.record_id,
                    "step": "sol_restart",
                    "overflow": {f"{a}/{b}": v for (a, b), v in ctx.overflow.items()},
                    "persons": sorted(k for k, v in ctx.persons.items() if v),
                }
            )
            return await self._enrich_single_pass(record, options, cache, ctx)

    async def _enrich_single_pass(
        self,
        record: EnrichmentRecord,
        options: EnrichmentOptions,
        cache: BatchCache,
        sol_ctx: _SolContext | None,
    ) -> EnrichmentResult:
        """One pass of the tier-escalation pipeline for one record."""
        result = _init_result(record)
        # The Sol resolver's state for this record (None: the legacy lanes).
        if sol_ctx is not None:
            result["_sol_ctx"] = sol_ctx
        # The batch Settings, reachable by the module-level write helpers.
        # `_write_registry_name` runs the §2 gate and has to know which
        # acceptance policy is in force; it has no orchestrator in hand.
        # Transient, popped with the other markers before the record ships.
        result["_settings"] = self._settings
        result["_name_counts"] = self._name_counts
        # The supplied Name 1, carried to the batch pass. Taken here, at the
        # top, because this is the last point at which no lane has written the
        # column — after this it is a question of which lane happened to write
        # first, and on a record whose Name 1 arrives in an empty slot the
        # answer is "a tier, with no input event behind it".
        result["name1_supplied"] = record.name1
        start = time.monotonic()
        # Fix B — so a frozen-cache miss five frames down can name the record
        # it left short of evidence. asyncio gives each concurrently-enriched
        # record its own value; the token is not reset because the task ends
        # with this call.
        current_record_id.set(record.record_id)

        try:
            # ── UC 0: name overflow check ────────────────────────────
            # One LLM call per adjacent name pair. If any upper Name +
            # the Name below it read as ONE continuous organisation
            # name, the split is REPAIRED: the run is joined back into
            # the one value the SAP columns cut it out of, the block is
            # packed leftward, and enrichment proceeds on that value
            # like any other record's. `finalise` writes the settled
            # names back across the block in column-width pieces (see
            # `_repack_merged_name_block`).
            #
            # This used to pass the fragments through untouched and flag
            # the row. It resolved nothing: "US Army" / "Corps of
            # Engineers" is two strings no registry can match, and the
            # reviewer was handed back exactly what they supplied. The
            # merged name is one a registry CAN match, so the record now
            # earns its flags from its enrichment like every other row
            # and carries no code for having been split.
            #
            # Pairs whose two values are identical (case/whitespace-
            # normalised) are skipped inside the check: two equal
            # strings are duplicates, not an overflow split, and UC 12
            # dedup in preprocess handles them.
            block_names = {slot: getattr(record, slot, None) for slot in NAME_SLOTS}
            if sol_ctx is not None:
                # The Sol resolver: the rules decide every pair they can, with
                # no model call. A pair they cannot decide stays apart on the
                # first pass and is put to the record call; its answer comes
                # back here on the second pass.
                overflow = self._sol_overflow(record, block_names, sol_ctx)
            else:
                overflow = await run_overflow_check_block(
                    record_id=record.record_id,
                    names=block_names,
                    llm_client=self._llm_client,
                )
            if overflow.is_overflow:
                merged, merged_runs = merge_split_runs(
                    block_names,
                    overflow.pairs,
                )
                logger.info(
                    {
                        "record_id": record.record_id,
                        "step": "uc0_overflow_merged",
                        "fields": overflow.fields,
                        "confidence": overflow.confidence,
                        "reasoning": overflow.reasoning,
                        "merged_runs": merged_runs,
                        "merged_names": {slot: value for slot, value in merged.items() if value},
                    }
                )
                # The rest of the pipeline reads the record, not the
                # original block, so the merge is made once, here. The
                # `*_original` values in `result` were captured by
                # `_init_result` BEFORE this and still hold what SAP
                # supplied — which is what the `*_changed` flags and the
                # response's original columns must keep reporting.
                record = record.model_copy(
                    update={
                        field: merged[slot] for slot, field in zip(NAME_SLOTS, RECORD_NAME_FIELDS)
                    }
                )
                # Read twice in finalise: by the department passthrough,
                # which must restore the MERGED block rather than the raw
                # `*_original` fragments a merge consumed, and by
                # `_repack_merged_name_block`. Only a merged record is
                # repacked; a record that arrived whole keeps the slot
                # layout the pipeline gave it.
                result["_uc0_merged"] = {
                    "runs": [list(run) for run in merged_runs],
                    "names": dict(merged),
                }
                # Re-taken over the merge. `name1_supplied` answers "what did
                # the record state", and after a merge the answer is the
                # joined value, not the fragment the SAP column happened to
                # hold — the region-refusal gate reads this to decide whether
                # a registry match is the name the record states, and half a
                # name is never that. Still before any lane has written the
                # column, which is the property the assignment above needs.
                result["name1_supplied"] = record.name1
                if 0 not in result["use_cases_triggered"]:
                    result["use_cases_triggered"].append(0)

            # ── PREPROCESS (UC 6, 7, 8, 9): deterministic cleanup ─────
            # Pulls emails, addresses, contact-person names, and AP
            # references out of name fields and moves them to the
            # correct slots. LLM is only called for plain-name
            # candidates (UC 7 Pattern B2) when the pattern is
            # suspicious — no title, no org signals, 2-3 capitalised
            # words.
            suspicious = find_suspicious_plain_names(
                *(getattr(record, slot, None) for slot in NAME_SLOTS),
            )
            if sol_ctx is not None:
                # The Sol resolver: a plain name the rules cannot classify is
                # left as it is on the first pass and put to the record call.
                # Only a name the call said is a person is moved, on the
                # second pass — the same "person, with high confidence" rule
                # the separate classifier call applied.
                sol_ctx.suspicious = list(suspicious)
                person_verdicts = {
                    name.lower(): "person"
                    for name in suspicious
                    if sol_ctx.persons.get(name.lower())
                }
            else:
                person_verdicts = (
                    await llm_classify_plain_names_async(
                        self._llm_client,
                        suspicious,
                    )
                    if suspicious
                    else {}
                )

            pre = preprocess_record(
                name1=record.name1,
                name2=record.name2,
                name3=record.name3,
                name4=record.name4,
                name5=record.name5,
                contact=record.contact,
                email=record.email,
                street1=result["street1_original"],
                street2=record.street2,
                street3=record.street3,
                street4=record.street4,
                street5=record.street5,
                house_number=record.house_number,
                city=record.city,
                region=record.state,
                llm_person_verdicts=person_verdicts,
            )
            if sol_ctx is not None:
                # A department sitting in a street line that only the address
                # stage can recognise: found now, so the registries and the
                # department lanes below see it like any other name line.
                await self._street_department_early(record, result, pre, sol_ctx)

            if pre.use_cases:
                logger.info(
                    {
                        "record_id": record.record_id,
                        "step": "preprocess",
                        "use_cases": pre.use_cases,
                        "flags": pre.flags,
                    }
                )
            for uc in pre.use_cases:
                if uc not in result["use_cases_triggered"]:
                    result["use_cases_triggered"].append(uc)

            # Track which name fields were touched by preprocessing.
            # "cleared" = field was non-empty and is now None/empty.
            # "changed" = field value is different (includes cleared).
            # Both types prevent finalise() from restoring the original.
            preprocess_cleared: set[str] = set()
            # Slots preprocessing filled that the input left blank, mapped to
            # the value it put there. The content came out of another INPUT
            # field (the unit split off a parent-org Name 1, a name lifted out
            # of a street line, the UC 14 leftward pack), so `_slot_input_value`
            # reads this alongside `{slot}_original` — see its docstring for
            # the two rules that would otherwise treat the slot as blank.
            preprocess_populated: dict[str, str] = {}
            for base in NAME_SLOTS:
                pre_val = getattr(pre, base, None)
                orig = getattr(record, base, None)
                orig_stripped = (orig or "").strip()
                pre_stripped = (pre_val or "").strip()
                if orig_stripped and not pre_stripped:
                    preprocess_cleared.add(base)
                elif orig_stripped and pre_stripped and orig_stripped != pre_stripped:
                    # Preprocessing changed (but didn't clear) the value
                    # — write it as the enriched value now so finalise()
                    # doesn't overwrite it with the original. Example:
                    # "Accounts Payable Dept" → "Accounts Payable".
                    _write(
                        result,
                        f"{base}_enriched",
                        pre_stripped,
                        deterministic_evidence(
                            "preprocess:value-rewritten",
                            producer="preprocess",
                            evidence_ref={"input": orig_stripped},
                        ),
                    )
                elif not orig_stripped and pre_stripped:
                    # Preprocessing populated a previously empty slot
                    # (UC 14 name3 → name2 shift). Record the new value
                    # so downstream tiers and finalise() see it.
                    preprocess_populated[base] = pre_stripped
                    _write(
                        result,
                        f"{base}_enriched",
                        pre_stripped,
                        deterministic_evidence(
                            "preprocess:slot-populated",
                            producer="preprocess",
                            evidence_ref={"input": orig_stripped or None},
                        ),
                    )
            result["_preprocess_cleared"] = preprocess_cleared
            result["_preprocess_populated"] = preprocess_populated
            # Phase 2 — the origin dict, seeded from what preprocessing says it
            # did. Seeded rather than final: the writes above went through the
            # funnel and recorded `input`, which is right for a value the
            # record stated in this slot and wrong for one a router put here.
            # Preprocessing is the only thing that knows which, so it is asked,
            # and any later authority overrides through the funnel as usual.
            for _slot, _origin in (pre.slot_origins or {}).items():
                if _slot in DEPT_SLOTS:
                    result.setdefault("_slot_origin", {})[_slot] = _origin
            # Name slots preprocessing filled from a STREET field, mapped to
            # the value it put there. Not name data anyone supplied — the
            # routers lifted it out of an address line — so finalise() holds
            # it to the same normalisation as any other name it wrote, rather
            # than to the "leave what was supplied alone" rule. The value
            # travels with the slot so finalise() can tell a street-sourced
            # value still standing from one a tier has since replaced.
            result["_names_from_street"] = {
                slot: getattr(pre, slot)
                for slot in pre.names_from_street
                if getattr(pre, slot, None)
            }
            # Names where UC 11 rewrote a DBA variant. The preprocessed
            # value IS the canonical form — record it so finalise() can
            # restore it if any downstream tier (company_canonical,
            # tier2_canonical, tier3) overwrites with an LLM "cleanup"
            # that strips the DBA marker.
            result["_dba_values"] = {f: getattr(pre, f) for f in pre.dba_fields if getattr(pre, f)}
            # If preprocessing populated any care_of/contact/email/
            # street/name field, record the enriched value now. (Final
            # passthrough in finalise() will retain originals for
            # untouched fields.)
            if pre.care_of is not None and pre.care_of != result["care_of_original"]:
                result["care_of_enriched"] = pre.care_of
            if pre.contact is not None and pre.contact != result["contact_original"]:
                result["contact_enriched"] = pre.contact
            if pre.email is not None and pre.email != result["email_original"]:
                result["email_enriched"] = pre.email
            for slot in ("street1", "street2", "street3", "street4", "street5"):
                v = getattr(pre, slot)
                if v is not None and v != result[f"{slot}_original"]:
                    result[f"{slot}_enriched"] = v
            # Preprocessing is the source of truth for the street slots (it may
            # have EMPTIED a slot by routing its content to a Name/Building
            # field). Record the post-preprocess street values — including the
            # cleared Nones — so the address stage uses them instead of falling
            # back to the raw original street ("Finance/Procurement" routed to a
            # Name must not reappear in Street 1).
            result["_pp_streets"] = {
                slot: getattr(pre, slot)
                for slot in ("street1", "street2", "street3", "street4", "street5")
            }
            # A named building pulled out of a name field. Stashed as a
            # transient and applied in finalise() AFTER the address stage, so
            # a building extracted from the street fields takes precedence and
            # this only fills the Building slot when it is otherwise empty.
            if pre.building:
                result["_pp_building"] = pre.building

            # From here on, the tiers work with the PREPROCESSED names.
            pp_name1 = pre.name1
            pp_name2 = pre.name2
            pp_name3 = pre.name3
            pp_name4 = pre.name4
            pp_name5 = pre.name5
            pp_contact = pre.contact
            pp_street1 = pre.street1

            # §1d. The preprocessed block, kept where `_finalise_and_return`
            # can reach it. Eleven branches return straight to finalisation,
            # and the ones that do so with Name 1 still unresolved used to end
            # the record before any LLM had seen it — a UTSW-class record (no
            # Name 2, no contact, ROR missed) exited at the research
            # passthrough and no acceptance fix downstream could ever reach it.
            # Rather than restructure eleven returns inside a deeply nested
            # branch, the fall-through is applied once, at the choke point they
            # all pass through.
            result["_lane_inputs"] = {
                "name1": pp_name1,
                "name2": pp_name2,
                "name3": pp_name3,
                "name4": pp_name4,
                "name5": pp_name5,
                "contact": pp_contact,
                "street1": pp_street1,
            }
            # The preprocessed block itself, for the Sol stage: it reads the
            # lines as the rules left them and, when it moves one, keeps this
            # in step so the department lanes below see the same block.
            if sol_ctx is not None:
                result["_sol_pre"] = pre

            # Stash the dept-lookup precondition signals and the
            # preprocessing findings BEFORE anything can return, so that
            # finalise() — invoked by every return path including Tier
            # 1's short-circuit — can flag a research institution with no
            # actionable signal (no dept + no contact, or multiple
            # contacts).
            #
            # ABOVE the person-affiliation short-circuit below, which is
            # the one return between preprocessing and here. It used to
            # sit under it, so a record whose Name 1 held only a person
            # left with `person-unresolved` and NONE of the findings
            # preprocessing had already made about it — a second email
            # address, a name block the SAP split overflowed, a site the
            # address block contradicts, two people in Contact. Those are
            # facts about the record, not about which lane resolved it.
            # Any populated department slot counts, not only Name 2.
            # Preprocessing packs the block leftward so a department normally
            # lands in Name 2, but a slot the packing could not reach (or a
            # value a tier writes later) is just as much a signal.
            result["_has_dept_signal"] = bool(
                any((getattr(pre, slot, None) or "").strip() for slot in DEPT_SLOTS)
                or (pp_contact and pp_contact.strip())
            )
            result["_multi_contact"] = has_multiple_contacts(pp_contact)

            # Preprocessing signals that survive into the review model.
            # `slots-full` is UC 0's defect seen from the other end — content
            # the SAP field split could not place — so it reads as overflow.
            if any("slots-full" in f for f in pre.flags):
                result["_ev_overflow"] = True
            if any("email-conflict" == f for f in pre.flags):
                result["_ev_email_conflict"] = True
            # A site qualifier preprocessing took off a name field whose place
            # the record's own address contradicts. The name is already
            # settled; this is the question the pipeline cannot answer and a
            # steward can — see `flags.NAME_STATES_ANOTHER_SITE`.
            if pre.site_conflict:
                result["_ev_name_site_conflict"] = pre.site_conflict

            # ── Person-only Name 1: discover the contact's affiliation ───
            # Name 1 held only a person's name (now moved to Contact), leaving
            # no organisation for the tiers to enrich. Fetching the contact's
            # institution + department is a core deliverable, so we run a
            # grounded web lookup (Stage 2b) — but guard it hard against the
            # ways it went wrong before:
            #   * confirm the web-proposed institution against ROR IN THE
            #     RECORD'S COUNTRY (rejects wrong-country matches), and
            #   * take the official name / id / domain from ROR — never a
            #     website-resolver guess, and
            #   * ALWAYS short-circuit here (whether or not we found an org) so
            #     Tier 3 can never fabricate an institution or overwrite the
            #     confirmed one.
            if (
                is_blank(pp_name1)
                and pp_contact
                and pp_contact.strip()
                and getattr(pre, "name1_was_person", False)
            ):
                return await self._resolve_person_affiliation(
                    result,
                    record,
                    pp_contact,
                    pp_name2,
                    start,
                    cache,
                )

            # Stash for the post-Tier-1 website resolver. Read by
            # _maybe_resolve_website_bc at every return path.
            result["_pp_name1"] = pp_name1

            institution_domain: str | None = None

            # ── TIER 1: ROR ──────────────────────────────────────────────

            if not is_blank(pp_name1):
                # Resolve country to ISO alpha-2 for the ROR query filter
                country_code = country_to_iso_code(record.country)

                # Clean any residual address fragments that leaked into
                # name1 using the record's own structured address fields
                # (preprocessing may have already pulled some out; this
                # is a second defensive pass that uses pp_street1 in
                # case preprocessing moved content there).
                name1_cleaned = (
                    strip_address_fragments(
                        pp_name1,
                        street=pp_street1 or record.street,
                        city=record.city,
                        state=record.state,
                        zip_code=record.zip,
                    )
                    or (pp_name1 or "").strip()
                )

                if name1_cleaned != (pp_name1 or "").strip():
                    logger.info(
                        {
                            "record_id": record.record_id,
                            "step": "tier1_name1_cleaned",
                            "original": pp_name1,
                            "cleaned": name1_cleaned,
                        }
                    )

                # The name Tier 1 was actually queried with. A later tier may
                # replace name1_enriched with the organisation's real name
                # (company_canonical, Tier 3, 2A, 2B); the retry in
                # _finalise_and_return compares against this to decide whether
                # Tier 1 has ever seen the corrected name.
                result["_tier1_query_name"] = name1_cleaned
                result["_tier1_country_code"] = country_code

                ror_parent = await self._ror_client.call(
                    name1_cleaned,
                    country_code=country_code,
                    country=record.country,
                    city=record.city,
                    state=record.state,
                    record_domain=_record_domain_hint(result, record),
                )

                _log_registry_rejections(result, "ror", ror_parent)

                logger.info(
                    {
                        "record_id": record.record_id,
                        "step": "tier1_ror_parent",
                        "query": name1_cleaned,
                        "country": record.country,
                        "country_filter": country_code,
                        "matched": ror_parent["matched"],
                        "score": ror_parent.get("score"),
                        "official_name": ror_parent.get("official_name"),
                        "is_research": ror_parent.get("is_research_institution"),
                        "domain": ror_parent.get("domain"),
                    }
                )

                # A FUZZY match whose name the gate reads as a different
                # organisation is demoted to a miss, here, before the branch
                # is taken. ROR's query fallback returned "Economic Policy
                # Institute" at score 1.00 for "Infineon Technologies EPI
                # Svcs" — it had matched on the token "EPI" — and refusing
                # only the NAME later would leave the record carrying that
                # organisation's identifier, website and type verdict while
                # displaying Infineon's name. The identifier is the half a
                # downstream consumer follows, so the whole match goes or
                # none of it does. Demoting rather than special-casing means
                # the existing ROR-miss path handles the record exactly as it
                # handles any other unmatched one.
                if (
                    ror_parent["matched"]
                    and not _match_was_exact(
                        result,
                        "ROR",
                        ror_parent.get("name_match_tier"),
                    )
                    and name_gate.evaluate(
                        result,
                        "name1",
                        ror_parent.get("official_name"),
                        incumbent=name1_cleaned,
                        street=pp_street1 or record.street,
                        country=record.country,
                        registry="ROR",
                        from_registry=True,
                        settings=self._settings,
                    ).reason
                    == name_gate.REASON_DIFFERENT_ENTITY
                ):
                    logger.info(
                        {
                            "record_id": record.record_id,
                            "step": "tier1_ror_match_demoted_different_entity",
                            "queried": name1_cleaned,
                            "official_name": ror_parent.get("official_name"),
                            "ror_id": ror_parent.get("ror_id"),
                            "name_match_tier": ror_parent.get("name_match_tier"),
                        }
                    )
                    result.setdefault("_ev_name_suggestion", {})["name1"] = (
                        ror_parent.get("official_name") or ""
                    )
                    ror_parent = dict(ror_parent, matched=False)

                if ror_parent["matched"]:
                    # Write name1 enrichment IMMEDIATELY so later tier
                    # failures don't lose it.
                    #
                    # Unconditional on a verified match. The match already
                    # passed ROR's country guard and the distinctive-token /
                    # identifier-token guards in tier1_ror, and README's
                    # pipeline walkthrough says plainly: "Write official ROR
                    # name to name1_enriched". There is deliberately no second
                    # threshold here.
                    #
                    # This replaces a `canonical_preserves_identity` gate that
                    # compared the SAP input against ROR's official name and
                    # kept the input whenever a distinctive token appeared to
                    # be dropped. It suppressed exactly the writes that matter:
                    # "Mayo Clinic FLA" vs "Mayo Clinic in Florida" reads as a
                    # dropped "fla" token, so the record shipped a verified
                    # ror.org/03zzw1w08 next to the abbreviated input form.
                    # The guard is still the right tool for the LLM
                    # canonicalisation paths (company_canonical, the Tier 3
                    # suggestion path) — an LLM can substitute a different
                    # company outright — but a registry match is verified, not
                    # suggested.
                    #
                    # Parent substitution is not a risk on this path: the match
                    # is scored directly against Name 1, and the local rescore
                    # requires every distinctive/identifier token of Name 1 to
                    # be covered before a candidate can reach the threshold, so
                    # a parent that drops the child's distinguishing tokens
                    # cannot match. Local child matching writes name2/3/4 only,
                    # never name1.
                    _write_registry_name(
                        result,
                        "name1",
                        ror_parent.get("official_name"),
                        registry="ROR",
                        identifier=ror_parent["ror_id"],
                        rule_id="tier1-ror:parent-match",
                        # ROR's own verdict on how it found this entity. A
                        # `fuzzy` tier means the match IS a name guess, and
                        # the gate checks it rather than deferring to it.
                        match_tier=ror_parent.get("name_match_tier"),
                        # …with one exception, and it is not a second
                        # threshold: if the name the record already states is
                        # itself one of ROR's published names for this
                        # organisation, that variant is written rather than
                        # the display name. See `_preferred_registry_variant`.
                        incumbent=name1_cleaned,
                        variants=ror_parent.get("name_variants"),
                    )
                    # Fix D — what ROR says this organisation is called, and
                    # where it is registered. Recorded, not acted on; the gate
                    # at the end of finalise compares it with GLEIF's answer.
                    record_registry_identity(
                        result,
                        "ROR",
                        ror_parent,
                        name=ror_parent.get("official_name"),
                    )

                    # Carry the ROR acronym (when present) for the
                    # search_term_1 derivation in finalise().
                    ror_acronym = ror_parent.get("acronym")
                    if ror_acronym and ror_acronym.strip():
                        result["_ror_acronym"] = ror_acronym.strip()

                    _write(
                        result,
                        "ror_id",
                        ror_parent["ror_id"],
                        registry_evidence(
                            "ror",
                            ror_parent["ror_id"],
                            score=ror_parent.get("score"),
                            rule_id="tier1-ror:parent-match",
                        ),
                    )
                    result["tier_used"] = 1
                    result["source"] = "ROR"
                    result["confidence"] = "high"

                    result["_ror_is_research"] = bool(ror_parent.get("is_research_institution"))
                    result["routing_type"] = (
                        "research_institution"
                        if ror_parent.get("is_research_institution")
                        else "company"
                    )
                    # Path A: ROR's links[] website is authoritative — the
                    # match already passed ROR's country guard, so the
                    # ownership guard passes on registry provenance. It is
                    # still canonicalised: ROR often stores a deep link
                    # (http://www.uni-stuttgart.de/home/index.en.html).
                    institution_domain = _apply_domain(
                        result,
                        ror_parent.get("website"),
                        registry="ROR",
                        settings=self._settings,
                    ).domain

                    # ── Tier 1 LEI: company counterpart to ROR ───────
                    # ROR classified this record as a company. Resolve
                    # the official legal name + LEI from GLEIF and let it
                    # win for name1 (LEI overwrites name1 on a company
                    # match). ROR's domain/website are preserved. A
                    # research institution never reaches this branch, so
                    # ROR's institution result is never touched.
                    if result["routing_type"] == "company":
                        await self._run_lei_lookup(
                            record,
                            result,
                            name1_cleaned,
                            country_code,
                        )

                    # Mark Tier 1 success and UC 2/3 triggered.
                    result["enrichment_status"] = "enriched"
                    if 2 not in result["use_cases_triggered"]:
                        result["use_cases_triggered"].append(2)
                    if 3 not in result["use_cases_triggered"]:
                        result["use_cases_triggered"].append(3)

                    # If there's no name2 and no contact, Tier 1 is
                    # the final answer — return immediately rather
                    # than letting Tier 3 LLM overwrite the canonical
                    # ROR name with a fabricated variant.
                    if not (pp_name2 and pp_name2.strip()) and not (
                        pp_contact and pp_contact.strip()
                    ):
                        return await self._finalise_and_return(
                            result,
                            start,
                            record,
                            cache,
                        )

                    # ── Child match across every department slot ─────
                    children = ror_parent.get("children", [])
                    for field_key, field_val in zip(
                        DEPT_SLOTS,
                        (pp_name2, pp_name3, pp_name4, pp_name5),
                    ):
                        if not (field_val and field_val.strip()):
                            continue
                        val_for_match = expand_abbreviations(field_val.strip()) or field_val.strip()
                        child_match = _match_child_locally(
                            val_for_match,
                            children,
                        )
                        logger.info(
                            {
                                "record_id": record.record_id,
                                "step": f"tier1_child_local_match_{field_key}",
                                field_key: field_val,
                                "num_children": len(children),
                                "best_child": child_match.get("name") if child_match else None,
                                "best_score": child_match.get("score") if child_match else 0,
                            }
                        )
                        if child_match:
                            # A matched child name comes straight from the ROR
                            # record, so it is registry-owned like name1.
                            _write_registry_name(
                                result,
                                field_key,
                                child_match.get("name"),
                                registry="ROR",
                            )

                else:
                    # ── ROR miss ─────────────────────────────────────
                    # If the name LOOKS like a research institution
                    # (University / College / Hospital / Medical School
                    # / School of X, etc.) we do NOT call the company
                    # canonical LLM, which would return a legal entity
                    # name like 'President and Fellows of Harvard
                    # College' for 'Harvard Medical School'. Pass
                    # through the original and flag for review instead.
                    looks_research = looks_like_research_institution(name1_cleaned)

                    logger.info(
                        {
                            "record_id": record.record_id,
                            "step": "tier1_ror_miss",
                            "name1_cleaned": name1_cleaned,
                            "looks_research": looks_research,
                        }
                    )

                    if looks_research:
                        # ── Wikidata crosswalk lane ──────────────────
                        # ROR missed and GLEIF never runs on the research
                        # branch, so this record carries no registry
                        # identifier: the lane's precondition holds. It
                        # returns True only when a registry pointer
                        # resolved and ROR/GLEIF wrote the identity, in
                        # which case the passthrough below must not
                        # overwrite it. Config-gated — with
                        # WIKIDATA_ENABLED off this is a no-op and the
                        # branch behaves exactly as it did before.
                        wd_registry_hit = await self._wikidata_crosswalk(
                            record,
                            result,
                            name1_cleaned,
                            country_code,
                        )
                        if wd_registry_hit:
                            # The registry authored the name and the id, and
                            # `_apply_domain` attached its website. Keep the
                            # branch's own type verdict where the registry did
                            # not supply one (the GLEIF path, mirroring
                            # `_run_lei_lookup`, deliberately does not).
                            if result.get("routing_type") in (None, "unknown"):
                                result["routing_type"] = "research_institution"
                        else:
                            # Nothing identified this organisation, so the SAP
                            # input stands. The input IS the producer —
                            # recording that is what separates a retained value
                            # from a confirmed one.
                            _write(
                                result,
                                "name1_enriched",
                                name1_cleaned,
                                deterministic_evidence(
                                    "tier1-ror-miss:research-passthrough",
                                    producer="input",
                                    tier=1,
                                    evidence_ref={
                                        "queried": name1_cleaned,
                                        "registry": "ROR",
                                        "matched": False,
                                    },
                                ),
                            )
                            result["source"] = "passthrough"
                            result["confidence"] = "low"
                            result["tier_used"] = 1
                            result["routing_type"] = "research_institution"
                            result["enrichment_status"] = "unresolved"
                            # No `_ev_low_conf_unchanged` marker here since
                            # Fix 2. Whether a retained Name 1 is flagged is
                            # decided once, in finalise, from the evidence the
                            # finished record holds — see
                            # enrichment/output/unchanged_state.py. Marking it at the
                            # branch is what made the outcome depend on which
                            # branch reached the passthrough.
                        # Short-circuit if no name2/contact to process.
                        if not (pp_name2 and pp_name2.strip()) and not (
                            pp_contact and pp_contact.strip()
                        ):
                            return await self._finalise_and_return(
                                result,
                                start,
                                record,
                                cache,
                            )
                        # Otherwise fall through to Tier 2/3 for name2.
                        company_res = None
                    else:
                        # ── Tier 1 LEI (deterministic) BEFORE the LLM ──
                        # The company branch's deterministic step: resolve
                        # the official legal name + LEI from GLEIF. On a
                        # verified match this becomes the canonical name1;
                        # only on a miss/error do we fall back to the LLM
                        # company-canonical path (unchanged).
                        lei_matched = await self._run_lei_lookup(
                            record,
                            result,
                            name1_cleaned,
                            country_code,
                        )
                        # ── Wikidata crosswalk lane ──────────────────
                        # ROR missed AND GLEIF missed, so the record holds
                        # no registry identifier. This is the position the
                        # lane occupies: after the registry miss, before
                        # the web-evidence step and before the LLM. A
                        # registry pointer that resolves here is handled
                        # exactly as `lei_matched` is — the LLM
                        # canonicalisation is skipped, because a verified
                        # registry name must not be re-litigated by a
                        # model. Config-gated; a no-op when off.
                        wd_registry_hit = (
                            False
                            if lei_matched
                            else await self._wikidata_crosswalk(
                                record,
                                result,
                                name1_cleaned,
                                country_code,
                            )
                        )
                        if lei_matched or wd_registry_hit:
                            company_res = None
                            # If no name2, Tier 1 LEI is the final answer —
                            # return now so Tier 3 can't overwrite it.
                            if not (pp_name2 and pp_name2.strip()):
                                return await self._finalise_and_return(
                                    result,
                                    start,
                                    record,
                                    cache,
                                )
                        elif sol_ctx is not None:
                            # The Sol resolver: no recall-only model call. The
                            # record keeps its own name for now (the passthrough
                            # below) and the record call, a few lines down,
                            # identifies the organisation on the web — its
                            # answer checked against a page and the registries.
                            company_res = CompanyCanonicalResult()
                        else:
                            company_res = await run_company_canonical(
                                record_id=record.record_id,
                                name1=name1_cleaned,
                                city=record.city,
                                state=record.state,
                                country=record.country,
                                llm_client=self._llm_client,
                                # Full street address: lets the LLM recognise a
                                # well-known HQ and correct a garbled name the
                                # name alone can't resolve. The spelling-variant
                                # gate below still blocks an address-driven swap
                                # to a different co-tenant company.
                                street=pp_street1,
                                postal_code=record.postal_code,
                            )
                            # Fix 2: the model's independent answer, whatever
                            # the gates below then do with it. Read in finalise
                            # to decide `unchanged-confirmed` — the model was
                            # asked what the organisation is called and was
                            # never shown the record's answer as a candidate,
                            # so a proposal that reproduces it is evidence
                            # rather than assent. Transient; popped in finalise.
                            result["_canonical_proposal"] = company_res.returned_name
                            # ── Registry re-verify of a typo'd company name ──
                            # GLEIF's name search is not typo-tolerant, so a
                            # misspelling ("Bayr AG") misses on the raw name
                            # above. The company-canonical LLM proposes the
                            # correction ("Bayer AG") but the identity guard
                            # blocks it (a typo is not a prefix/acronym of the
                            # original). When that proposal is a genuine
                            # spelling VARIANT (not an entity swap), re-query
                            # GLEIF on it: a confirmed ACTIVE entity in the
                            # right country proves the correction real and
                            # attaches the LEI. The spelling-variant gate is
                            # what keeps this from laundering a hallucination.
                            if (
                                not company_res.success
                                and company_res.proposed_name
                                and canonical_is_spelling_variant(
                                    name1_cleaned,
                                    company_res.proposed_name,
                                )
                            ):
                                confirmed = await self._run_lei_lookup(
                                    record,
                                    result,
                                    company_res.proposed_name,
                                    country_code,
                                )
                                if confirmed:
                                    logger.info(
                                        {
                                            "record_id": record.record_id,
                                            "step": "tier1_lei_typo_recovered",
                                            "input_name": name1_cleaned,
                                            "llm_proposed": company_res.proposed_name,
                                            "legal_name": result.get("name1_enriched"),
                                            "lei_id": result.get("lei_id"),
                                        }
                                    )
                                    company_res = None
                                    if not (pp_name2 and pp_name2.strip()):
                                        return await self._finalise_and_return(
                                            result,
                                            start,
                                            record,
                                            cache,
                                        )

                    # Fix 2 — the model agreed with the record. Its answer and
                    # the record's differ only by punctuation or case under
                    # `normalize_key`, so there is no corrected name to write:
                    # rewriting would ship the model's comma instead of the
                    # record's, which is a change to the value with no claim
                    # behind it. The record's own string stands and finalise
                    # labels it `input:provisional+llm`. The same equality Stage 5
                    # uses to decide a "correction" is not one.
                    canonical_confirms_input = bool(
                        company_res
                        and company_res.success
                        and company_res.name1_enriched
                        and normalize_key(company_res.name1_enriched)
                        == normalize_key(name1_cleaned)
                    )
                    if canonical_confirms_input:
                        _write(
                            result,
                            "name1_enriched",
                            name1_cleaned,
                            deterministic_evidence(
                                "tier2:company-canonical-confirms-input",
                                producer="input",
                                tier=1,
                                evidence_ref={
                                    "queried": name1_cleaned,
                                    "proposal": company_res.name1_enriched,
                                },
                            ),
                        )
                        result["source"] = "passthrough"
                        result["confidence"] = "low"
                        result["tier_used"] = 1
                        result["routing_type"] = "company"
                        # Provisional: finalise settles it once the unchanged
                        # state is known (`unchanged_state.enrichment_status_for`),
                        # and Tier 3 overrides it if this record falls through.
                        # Set here so no path can return with the "failed"
                        # default standing, which would ship a DATAshaper
                        # "Error — investigate" severity on a confirmed record.
                        result["enrichment_status"] = "unresolved"
                        logger.info(
                            {
                                "record_id": record.record_id,
                                "step": "company_canonical_confirms_input",
                                "input": name1_cleaned,
                                "proposal": company_res.name1_enriched,
                            }
                        )
                        if not (pp_name2 and pp_name2.strip()):
                            return await self._finalise_and_return(
                                result,
                                start,
                                record,
                                cache,
                            )
                    elif company_res and company_res.success and company_res.name1_enriched:
                        _write(
                            result,
                            "name1_enriched",
                            company_res.name1_enriched,
                            llm_evidence(
                                ("llm_company_canonical",),
                                tier=2,
                                prompt_version=COMPANY_CANONICAL_PROMPT_VERSION,
                                deployment=self._settings.openai_model,
                                self_reported=company_res.confidence,
                                rule_id="tier2:company-canonical",
                                extra={"input_name": name1_cleaned},
                            ),
                        )
                        result["source"] = "llm_canonical"
                        result["confidence"] = "high"
                        # Routing only — company canonicalisation no longer
                        # decides the output type.
                        result["routing_type"] = "company"
                        result["tier_used"] = 2
                        if 2 not in result["use_cases_triggered"]:
                            result["use_cases_triggered"].append(2)
                        if 3 not in result["use_cases_triggered"]:
                            result["use_cases_triggered"].append(3)
                        result["enrichment_status"] = "enriched"
                        # No flag — see the note in
                        # _return_canonical_short_circuit.

                        # If no name2, we're done — return immediately
                        # so Tier 3 doesn't overwrite the canonical name.
                        if not (pp_name2 and pp_name2.strip()):
                            return await self._finalise_and_return(
                                result,
                                start,
                                record,
                                cache,
                            )
                    elif company_res is not None:
                        # Company canonical was attempted but failed.
                        _write(
                            result,
                            "name1_enriched",
                            name1_cleaned,
                            deterministic_evidence(
                                "tier2:company-canonical-failed-passthrough",
                                producer="input",
                                tier=1,
                                evidence_ref={"queried": name1_cleaned},
                            ),
                        )
                        result["source"] = "passthrough"
                        result["confidence"] = "low"
                        result["tier_used"] = 1
                        result["routing_type"] = "unknown"
                    # else: research-institution passthrough already set above

                    # The ROR-miss default. A registry step INSIDE this block
                    # may nonetheless have attached a domain — the Wikidata
                    # crosswalk following a `P6782` pointer writes ROR's
                    # website through `_apply_domain` — and discarding it here
                    # would leave the department paths without the base they
                    # need on exactly the records the crosswalk just resolved.
                    # `None` when nothing wrote one, which is every path that
                    # existed before the crosswalk: the LEI step never writes a
                    # domain (GLEIF has no website field) and the website
                    # resolver has not run yet.
                    institution_domain = result.get("domain") or None

            # ── The Sol stage: the one record call ───────────────────────
            # The rules and the registries have said what they can. Whatever
            # is still open — who the organisation is, what a name line is,
            # whether a line continues the one above — is put to the record
            # call here, once, BEFORE the department lanes: they then work on
            # the organisation and the website it established, and on a name
            # block whose misplaced lines have been moved out. Raises
            # `_SolRestart` when the answer changes what the registries must
            # be asked. A no-op when nothing is open.
            if sol_ctx is not None:
                await self._sol_stage(record, result, cache)
                pp_name2, pp_name3, pp_name4, pp_name5 = (
                    pre.name2,
                    pre.name3,
                    pre.name4,
                    pre.name5,
                )
                # Only a domain the ownership guard accepted is in `domain`.
                institution_domain = institution_domain or (result.get("domain") or None)

            name2_already_filled = any(
                (getattr(pre, slot, None) or "").strip() for slot in DEPT_SLOTS
            )
            has_dept_signal = result["_has_dept_signal"]
            multi_contact = result["_multi_contact"]

            # ── AP short-circuit: handled entirely by preprocessing ──
            # Check every name slot for AP normalisation. If any AP field
            # is present, return immediately.
            any_ap = any(
                (getattr(pre, f) or "").strip().lower() == "accounts payable" for f in NAME_SLOTS
            )
            if any_ap:
                for f, pp_val in zip(
                    DEPT_SLOTS,
                    (pp_name2, pp_name3, pp_name4, pp_name5),
                ):
                    if pp_val and pp_val.strip():
                        _write(
                            result,
                            f"{f}_enriched",
                            pp_val.strip(),
                            deterministic_evidence(
                                "uc6:accounts-payable-normalised",
                                producer="preprocess",
                                tier=2,
                            ),
                        )
                result["tier_used"] = 2
                result["source"] = "pattern_match"
                result["confidence"] = "high"
                result["enrichment_status"] = "enriched"
                if 6 not in result["use_cases_triggered"]:
                    result["use_cases_triggered"].append(6)
                return await self._finalise_and_return(result, start, record, cache)

            # ── UC 13 / Rule A-15: Lab → parent dept ──────────────────
            # When the input Name2 names a laboratory (lab, labs,
            # laboratory, laboratories — `is_lab_unit`), look up the
            # parent academic department on the institution's site. If
            # found: the parent department becomes Name2 and the original
            # lab name shifts to Name3 (when Name3 is empty).
            #
            # Labs only. Groups, centres, cores, facilities, units and
            # programmes are still granular — the UC 4 / UC 5 scope filters
            # below still refuse them as a department — but they are not
            # looked up here; they pass through to the later tiers as-is.
            #
            # Academic institutions only, decided by the same Name 1 check
            # G2-NAME-009 uses (`looks_like_university_or_research_institute`),
            # on the Name 1 the record will ship with — the value the
            # post-enrichment audit reads. The lookup is that code's remedy,
            # so it runs on exactly the records the code can report. It is
            # not `routing_type`: that is `research_institution` for anything
            # ROR types healthcare, government, facility or nonprofit, and a
            # lab at Merck, a NASA centre or a hospital's clinical laboratory
            # has no academic department above it to find — only a web
            # search that can land on an unrelated university's.
            #
            # Skip when ROR child match already resolved Name2 to a
            # non-granular (department-level) name — Tier 1's answer
            # is authoritative and we must not overwrite it.
            ror_child_enriched_name2 = result.get("name2_enriched")
            ror_child_resolved = bool(
                ror_child_enriched_name2
                and ror_child_enriched_name2.strip().lower() != (pp_name2 or "").strip().lower()
                and not is_granular_unit(ror_child_enriched_name2)
            )
            can_lab_resolve = (
                looks_like_university_or_research_institute(
                    result["name1_enriched"] or pp_name1,
                )
                and bool(pp_name2 and pp_name2.strip())
                and is_lab_unit(pp_name2)
                and not ror_child_resolved
            )
            if can_lab_resolve:
                lab_res = await run_lab_resolver(
                    record_id=record.record_id,
                    institution=result["name1_enriched"] or pp_name1 or "",
                    lab_name=pp_name2,  # type: ignore[arg-type]
                    domain=institution_domain,
                    search_client=self._search_client,
                    page_fetcher=self._page_fetcher,
                    llm_client=self._llm_client,
                    cache=cache,
                    settings=self._settings,
                )
                # A "parent department" that is just the institution again
                # is not a department. Finalise already catches it at the far
                # end — `dept-slot-echoes-name1:dropped` clears the slot and
                # `dept-block:normalise` pulls the lab name back up into
                # Name 2 — so the record ships exactly as it arrived. But by
                # then `_ev_dept_via_lab` is set, and `dept-via-lab` ships
                # with it, pointing a reviewer at a lab name and an empty
                # Name 3 (record 13348245, whose "Gene Expression Laboratory"
                # resolved to "Salk Institute for Biological Studies").
                # Rejected here instead, where "no parent was found" is still
                # a state the record can be in.
                lab_parent_echoes_name1 = _echoes_name1(
                    lab_res.parent_department,
                    result["name1_enriched"] or pp_name1,
                )
                logger.info(
                    {
                        "record_id": record.record_id,
                        "step": "uc13_lab_resolver_result",
                        "lab": pp_name2,
                        "parent": lab_res.parent_department,
                        "confidence": lab_res.confidence,
                        "url": lab_res.source_url,
                        "rejected_echoes_name1": lab_parent_echoes_name1,
                    }
                )
                if lab_res.success and lab_res.parent_department and not lab_parent_echoes_name1:
                    # Demote the original lab name into the first free slot
                    # below Name 2. Name 3 is the natural landing spot, but
                    # when it is occupied the slots below it will do just as
                    # well — the parent/child order is preserved either way.
                    # Only a name block with no free slot at all loses the
                    # lab name, and that is what the flag reports.
                    pp_dept_values = {slot: getattr(pre, slot, None) for slot in DEPT_SLOTS}
                    demote_target = next(
                        (
                            slot
                            for slot in DEPT_SLOTS[1:]
                            if not (pp_dept_values.get(slot) or "").strip()
                        ),
                        None,
                    )
                    name3_already_set = demote_target is None
                    _write(
                        result,
                        "name2_enriched",
                        lab_res.parent_department,
                        llm_evidence(
                            ("serp", "fetch", "llm_lab_parent"),
                            tier=2,
                            prompt_version=LAB_PARENT_PROMPT_VERSION,
                            deployment=self._settings.openai_model,
                            self_reported=lab_res.confidence,
                            source_url=lab_res.source_url,
                            rule_id="uc13:parent-department-from-lab-page",
                            extra={"lab": pp_name2},
                        ),
                    )
                    if demote_target is not None:
                        result[f"{demote_target}_enriched"] = pp_name2.strip()
                    result["tier_used"] = 2
                    result["source"] = "dept_search"
                    result["source_url"] = lab_res.source_url
                    result["confidence"] = lab_res.confidence
                    result["enrichment_status"] = "enriched"
                    # The parent department was INFERRED from the lab's own
                    # page rather than read from a stated department, so it
                    # is a claim a reviewer has to check — unlike a stated
                    # department read off an on-domain page, which carries a
                    # source_url and is not flagged.
                    result["_ev_dept_via_lab"] = True
                    if name3_already_set:
                        # Every slot below Name 2 is occupied, so the lab name
                        # could not be demoted anywhere and the name block no
                        # longer describes a clean parent/child split.
                        result["_ev_name3_not_demoted"] = True
                    elif demote_target != "name3":
                        # Demoted, but past Name 3 — record where it landed so
                        # the flag scope points a reviewer at the right column.
                        result["_ev_demoted_to"] = demote_target
                    if 13 not in result["use_cases_triggered"]:
                        result["use_cases_triggered"].append(13)
                    return await self._finalise_and_return(result, start, record, cache)
                # Granular Name2 detected but no parent could be resolved
                # (no candidates, LLM said null, or the parent it named was
                # Name 1 again). No flag is raised here:
                # the record falls through to tier 2 canonical / 2A / 2B / 3,
                # any of which may settle Name 2, and finalisation flags
                # whatever state it actually ends in.
                if 13 not in result["use_cases_triggered"]:
                    result["use_cases_triggered"].append(13)

            # ── Contact-lookup eligibility (computed early) ───────────
            # This must be known BEFORE the canonical short-circuit
            # below, because that short-circuit returns for every record
            # with a populated Name 2 — which is exactly the population
            # Tier 2A verification mode needs to see. Computed once here
            # and consumed both by the short-circuit and by the Tier 2A
            # gate further down.
            #
            # Academic institutions only, by the same Name 1 check as the
            # UC 13 lab lookup above and G2-NAME-009/-012 — not `routing_type`,
            # which is `research_institution` for anything ROR types
            # healthcare, government, facility or nonprofit. A contact at NASA
            # or a hospital has no academic department to find on the site.
            can_do_contact_lookup = (
                looks_like_university_or_research_institute(
                    result["name1_enriched"] or pp_name1,
                )
                and bool(pp_contact and pp_contact.strip())
                and not multi_contact
                and bool(institution_domain)
            )

            # ── TIER 2 (canonical — UC 5): LLM canonicalization ──────
            # Runs the same logic for EVERY department slot: child match
            # first (already done above), then Tier 2 canonical LLM,
            # then UC 5 scope filter. Zero SerpAPI calls.
            # Uses a shared helper to avoid duplication.
            can_canonical = result["routing_type"] in (
                "research_institution",
                "company",
            ) and result.get("name1_enriched")
            any_canonical_ran = False
            for field_key, pp_val in zip(
                DEPT_SLOTS,
                (pp_name2, pp_name3, pp_name4, pp_name5),
            ):
                if not (pp_val and pp_val.strip()):
                    continue
                # Already resolved by child match above?
                #
                # Phase 5: with `DEPT_SPLIT_CANONICALISES` on, a non-empty slot
                # is not by itself an answer. Only a value an AUTHORITY
                # produced settles it — `_slot_origin` is what tells the two
                # apart — so a department preprocessing split off Name 1,
                # lifted out of a street or moved between slots is still
                # eligible. `has_no_canonical_form` below still guards the
                # admin desks either way.
                if result.get(f"{field_key}_enriched"):
                    if not self._settings.dept_split_canonicalises:
                        continue
                    _origin = (result.get("_slot_origin") or {}).get(field_key)
                    if _origin in dept_block.RESOLVED_ORIGINS:
                        continue
                if not can_canonical:
                    continue

                # UC 11: a name containing a DBA marker is the user's
                # declared canonical form — skip LLM canonicalisation,
                # which would strip the marker. finalise() also restores
                # the preprocessed value as a safety net.
                if field_key in (result.get("_dba_values") or {}):
                    _write(
                        result,
                        f"{field_key}_enriched",
                        pp_val,
                        deterministic_evidence(
                            "uc11:dba-marker-skips-canonicalisation",
                            producer="preprocess",
                            tier=2,
                        ),
                    )
                    continue

                # An administrative desk, or a phrase built entirely of
                # facility functions and scope qualifiers, has no canonical
                # form to establish. "Accounts Payable" IS the canonical
                # spelling of the accounts-payable desk; "Office of
                # Purchasing" is not a draft of "Procurement Services". Asking
                # the model produced answers the identity guard then had to
                # refuse — that refusal is a worked example in
                # `tier2_canonical._subject_survived` — and the record fell
                # through to passthrough having spent an LLM call to arrive
                # where it started. Normalise it and let it be: preprocessing
                # has already fixed the casing and expanded the
                # abbreviations, which is all these values ever needed.
                #
                # The same test that empties `search_term_2` to "ADMIN"
                # (`search_terms` §0) and that the department probe and the
                # flag decision both read, so the four agree by construction.
                if has_no_canonical_form(pp_val, result):
                    _write(
                        result,
                        f"{field_key}_enriched",
                        pp_val,
                        deterministic_evidence(
                            "uc6:admin-desk-skips-canonicalisation",
                            producer="preprocess",
                            tier=2,
                        ),
                    )
                    logger.info(
                        {
                            "record_id": record.record_id,
                            "step": f"tier2_canonical_skipped_{field_key}",
                            "reason": "admin_desk",
                            "value": pp_val,
                        }
                    )
                    continue

                canonical = await run_tier2_canonical(
                    record_id=record.record_id,
                    institution=result["name1_enriched"],
                    name2=pp_val,  # type: ignore[arg-type]
                    llm_client=self._llm_client,
                )
                logger.info(
                    {
                        "record_id": record.record_id,
                        "step": f"tier2_canonical_result_{field_key}",
                        "found": canonical.success,
                        "confidence": canonical.confidence,
                        "enriched": canonical.name2_enriched,
                    }
                )
                any_canonical_ran = True

                if canonical.success and canonical.name2_enriched:
                    # The proposal names the INSTITUTION, not this unit.
                    #
                    # Asked to canonicalise "Davie Medical Ctr" under "HCA
                    # Florida University Hospital", Tier 2 returned the
                    # hospital — the parent, a different unit from the site the
                    # slot was about. `dept-slot-echoes-name1:dropped`
                    # afterwards caught the echo and dropped it, which is
                    # correct for a slot that ARRIVED echoing Name 1 and
                    # destructive here: the record's own "Davie Medical Ctr"
                    # was gone by then, so 13335676 shipped an empty Name 2 and
                    # no Search Term 2 in exchange for an answer nobody kept.
                    #
                    # Refusing it HERE keeps the fallback where the other
                    # refusal already puts it — the slot retains exactly what
                    # it held — and hands the proposal to the suggestion
                    # machinery as the identity refusal it is.
                    if _echoes_name1(
                        canonical.name2_enriched,
                        result["name1_enriched"],
                    ):
                        logger.info(
                            {
                                "record_id": record.record_id,
                                "step": f"tier2_canonical_rejected_echo_{field_key}",
                                "rejected": canonical.name2_enriched,
                            }
                        )
                        result.reject(
                            field_key,
                            canonical.name2_enriched,
                            "uc5:tier2-canonical",
                            reason=name_gate.REASON_DIFFERENT_ENTITY,
                        )
                        _note_suggestion(
                            result,
                            field=field_key,
                            value=canonical.name2_enriched,
                            lane="llm",
                            reason=name_gate.REASON_DIFFERENT_ENTITY,
                        )
                        _write(
                            result,
                            f"{field_key}_enriched",
                            pp_val,
                            deterministic_evidence(
                                "uc5:echoes-name1-rejected-passthrough",
                                producer="input",
                                tier=2,
                                evidence_ref={
                                    "rejected": canonical.name2_enriched,
                                },
                            ),
                        )
                    # UC 5 scope filter: reject granular units.
                    elif is_granular_unit(canonical.name2_enriched):
                        logger.info(
                            {
                                "record_id": record.record_id,
                                "step": f"tier2_canonical_rejected_scope_{field_key}",
                                "rejected": canonical.name2_enriched,
                            }
                        )
                        _write(
                            result,
                            f"{field_key}_enriched",
                            pp_val,
                            deterministic_evidence(
                                "uc5:granular-unit-rejected-passthrough",
                                producer="input",
                                tier=2,
                                evidence_ref={
                                    "rejected": canonical.name2_enriched,
                                },
                            ),
                        )
                    elif _same_value_folded(
                        canonical.name2_enriched,
                        result.get(f"{field_key}_enriched"),
                    ):
                        # The model returned the value the slot already held.
                        # Nothing was established, so nothing is re-attributed
                        # — 13335245 keeps `preprocess:street` and its
                        # relocated doubt while shipping the same
                        # "Citrus Memorial Health System" it always did.
                        result.transform(
                            f"{field_key}_enriched",
                            canonical.name2_enriched,
                            rule_id="uc5:tier2-canonical-agreed",
                        )
                    else:
                        _write(
                            result,
                            f"{field_key}_enriched",
                            canonical.name2_enriched,
                            llm_evidence(
                                ("llm_canonical",),
                                tier=2,
                                prompt_version=TIER2_CANONICAL_PROMPT_VERSION,
                                deployment=self._settings.openai_model,
                                self_reported=canonical.confidence,
                                rule_id="uc5:tier2-canonical",
                                extra={"input_value": pp_val},
                            ),
                        )
                        if 5 not in result["use_cases_triggered"]:
                            result["use_cases_triggered"].append(5)
                else:
                    # LLM not confident — passthrough original.
                    #
                    # A TRANSFORM, not an input write. The value does not
                    # change here, so the origin must follow it: declaring
                    # `producer="input"` told `_origin_for` that a value the
                    # routers had lifted out of a street had come from the
                    # name block, and the `relocated-unverified` doubt
                    # disappeared with the fact it rested on. The funnel now
                    # enforces this for any writer; saying it correctly at
                    # the call site is the other half.
                    result.transform(
                        f"{field_key}_enriched",
                        pp_val,
                        rule_id="tier2-canonical:below-threshold-passthrough",
                    )

            # If canonical ran on any field, the record is finished HERE
            # unless Tier 2A can still verify Name 2 against the contact's
            # own page. Deferring is safe: every path out of the Tier 2A
            # block below either returns with a 2A result or falls back to
            # this same short-circuit, so a record that would have stopped
            # here never reaches Tier 3.
            canonical_short_circuit = any_canonical_ran and name2_already_filled
            if canonical_short_circuit and not can_do_contact_lookup:
                # GATE CHANGE 1 (grounded resolver). The short-circuit has two
                # outcomes and they are not equally worth stopping on.
                #
                # `llm_canonical` means canonicalisation ESTABLISHED something:
                # a unit name the record already carried, now in the
                # institution's own wording. Stopping is what keeps a later
                # tier from overwriting it, and that reason is unchanged.
                #
                # `passthrough` means the opposite — the LLM was asked and
                # declined, and the record leaves holding exactly what it
                # arrived with, `low`, unresolved. There is nothing here to
                # protect from Tier 3, and returning only preserved the
                # failure. So that outcome falls through to the grounded lane
                # instead, which is the one thing that had never been tried on
                # this population: an actual search, an actual page, and the
                # registries asked a second time with what those said.
                #
                # Clearing the flag rather than returning is what routes it
                # there: Tier 2A is already excluded (`can_do_contact_lookup`
                # is false in this branch), and the post-2A short-circuit
                # below reads this same flag, so the record continues to the
                # Tier 3 position — where GATE CHANGE 2 receives it.
                if _canonical_short_circuit_enriched(result, record):
                    return await self._return_canonical_short_circuit(
                        result,
                        start,
                        record,
                        cache,
                    )
                canonical_short_circuit = False

            # ── TIER 2A (contact lookup): 1 SerpAPI call, gated ────────
            # Runs for an academic institution with a single contact and an
            # official domain, in either mode: population when Name 2 is
            # blank, verification when it is populated (the contact's page
            # is the authority on which unit they actually sit in).
            # A single quoted-name on-domain query. SERP candidates are
            # deterministically filtered so only results whose
            # URL/title/snippet contain BOTH the first name and the
            # surname of the contact reach the page fetch / LLM step.
            # That blocks near-miss matches like 'Sarah Knox' for a
            # 'Sarah Chen' query.
            logger.info(
                {
                    "record_id": record.record_id,
                    "step": "tier_contact_decision",
                    "attempting": can_do_contact_lookup,
                    "name2_already_filled": name2_already_filled,
                }
            )

            if can_do_contact_lookup:
                tier2a_result = await run_tier2a(
                    record_id=record.record_id,
                    contact=pp_contact,  # type: ignore[arg-type]
                    institution=result["name1_enriched"] or pp_name1 or "",
                    domain=institution_domain,
                    name2=pp_name2,
                    name3=pp_name3,
                    search_client=self._search_client,
                    page_fetcher=self._page_fetcher,
                    llm_client=self._llm_client,
                    cache=cache,
                    settings=self._settings,
                    extra_departments=(pp_name4, pp_name5),
                )

                logger.info(
                    {
                        "record_id": record.record_id,
                        "step": "tier_contact_result",
                        "found": tier2a_result.success,
                        "mode": tier2a_result.mode,
                        "confidence": tier2a_result.confidence,
                        "name2_enriched": tier2a_result.name2_enriched,
                    }
                )

                if tier2a_result.success:
                    # UC 4 scope: reject lab/group/centre/facility
                    # canonicalisations. If the raw Tier 2A answer is
                    # itself granular, skip the upgrade and the result.
                    if tier2a_result.name2_enriched and is_granular_unit(
                        tier2a_result.name2_enriched
                    ):
                        logger.info(
                            {
                                "record_id": record.record_id,
                                "step": "tier_contact_rejected_scope",
                                "reason": "lab/group/centre/facility out of scope",
                                "rejected": tier2a_result.name2_enriched,
                            }
                        )
                    else:
                        # Canonicalise bare-subject answers like
                        # "Anesthesia" → full institutional name.
                        if tier2a_result.name2_enriched:
                            canon = await run_tier2_canonical(
                                record_id=record.record_id,
                                institution=result["name1_enriched"] or pp_name1 or "",
                                name2=tier2a_result.name2_enriched,
                                llm_client=self._llm_client,
                            )
                            if canon.success and canon.name2_enriched:
                                if is_granular_unit(canon.name2_enriched):
                                    logger.info(
                                        {
                                            "record_id": record.record_id,
                                            "step": "tier_contact_canonical_rejected_scope",
                                            "rejected": canon.name2_enriched,
                                        }
                                    )
                                else:
                                    logger.info(
                                        {
                                            "record_id": record.record_id,
                                            "step": "tier_contact_canonicalised",
                                            "before": tier2a_result.name2_enriched,
                                            "after": canon.name2_enriched,
                                        }
                                    )
                                    tier2a_result.name2_enriched = canon.name2_enriched
                        _apply_tier2a(
                            result,
                            tier2a_result,
                            tier2a_result.mode,
                            self._settings.openai_model,
                        )
                        if 4 not in result["use_cases_triggered"]:
                            result["use_cases_triggered"].append(4)
                        return await self._finalise_and_return(
                            result,
                            start,
                            record,
                            cache,
                        )

            # Tier 2A was eligible but produced nothing usable (no
            # candidate page, person not found, or a granular answer
            # rejected by the UC 4 scope filter). A record that would
            # have stopped at the canonical short-circuit stops here
            # instead — it must not fall through to Tier 3, which would
            # overwrite the canonical Name 2 with a fabricated one.
            if canonical_short_circuit:
                return await self._return_canonical_short_circuit(
                    result,
                    start,
                    record,
                    cache,
                )

            # ── GROUNDED RESOLVER (was: TIER 3) ──────────────────────────
            # GATE CHANGE 2. Everything the registries and the short-circuit
            # lanes could not settle arrives here. It used to go straight to
            # Tier 3 — a model asked what it remembers, with no page to open
            # and no identifier to check. The grounded lane asks the web
            # first, makes the model READ rather than recall, and then takes
            # what it read back to ROR / GLEIF. Tier 3 is still exactly here,
            # unmodified, as the lane's degraded mode: when the search returns
            # nothing, when every fetch fails, or when the LLM call itself
            # fails, the record gets precisely the treatment it got before.

            # The Sol resolver skips this block: Name 1 was put to the record
            # call above, and every department line still open is searched for
            # in the funnel (`_dept_fallthrough`), after the website is known,
            # on the organisation's own site first. Neither the open-web
            # search for Name 1 nor Tier 3's recall runs.
            if sol_ctx is None:
                logger.info(
                    {
                        "record_id": record.record_id,
                        "step": "grounded_start",
                    }
                )

            grounded = (
                None
                if sol_ctx is not None
                else await run_grounded_resolver(
                    record.record_id,
                    name1=pp_name1,
                    name2=pp_name2,
                    street=pp_street1 or record.street,
                    city=record.city,
                    state=record.state,
                    country=record.country,
                    country_code=(
                        result.get("_tier1_country_code") or country_to_iso_code(record.country)
                    ),
                    routing_type=result["routing_type"],
                    domain=institution_domain or result.get("domain"),
                    name1_registry_ids=[
                        i for i in (result.get("ror_id"), result.get("lei_id")) if i
                    ],
                    search_client=self._search_client,
                    page_fetcher=self._page_fetcher,
                    llm_client=self._llm_client,
                    ror_client=self._ror_client,
                    lei_client=self._lei_client,
                    cache=cache,
                    settings=self._settings,
                )
            )

            if grounded is None:
                # Nothing set a status: the registries missed and the record
                # call established nothing (or could not be made). That is an
                # unresolved record, not a failed one — `failed` is a pipeline
                # error and reads as "investigate" downstream. Finalise then
                # settles it from the evidence, as for every kept name.
                if result.get("enrichment_status") == "failed" and not result.get("error"):
                    result["enrichment_status"] = "unresolved"
                    if not result.get("source"):
                        result["source"] = "passthrough"
                    if not result.get("confidence"):
                        result["confidence"] = "low"
            elif grounded.degraded:
                logger.info(
                    {
                        "record_id": record.record_id,
                        "step": "tier3_start",
                        "degraded_from": "grounded",
                        "reason": grounded.degraded_reason,
                    }
                )
                tier3_result: Tier3Result = await run_tier3(
                    record_id=record.record_id,
                    name1=pp_name1,
                    name2=pp_name2,
                    name3=pp_name3,
                    name4=pp_name4,
                    name5=pp_name5,
                    contact=pp_contact,
                    street=pp_street1 or record.street,
                    city=record.city,
                    state=record.state,
                    zip_code=record.zip,
                    country=record.country,
                    llm_client=self._llm_client,
                )
                _apply_tier3(result, tier3_result, self._settings.openai_model)
            else:
                self._apply_grounded(result, grounded)

            # Last resort: if nothing enriched name1, pass through the preprocessed original
            if not result.get("name1_enriched") and not is_blank(pp_name1):
                _write(
                    result,
                    "name1_enriched",
                    (pp_name1 or "").strip(),
                    deterministic_evidence(
                        "last-resort:preprocessed-input-retained",
                        producer="preprocess",
                        tier=3,
                    ),
                )

            # Rule: if the input had no department and no contact, there is
            # no signal from which to infer one — EVERY department slot must
            # remain empty regardless of what any tier produced. The rule is
            # about the record carrying no department signal at all, so it
            # cannot stop at Name 2.
            if not has_dept_signal:
                for _slot in DEPT_SLOTS:
                    if result.get(f"{_slot}_enriched") is None:
                        continue
                    _write(
                        result,
                        f"{_slot}_enriched",
                        None,
                        deterministic_evidence(
                            "no-dept-signal:slot-cleared",
                            producer="pipeline",
                            tier=3,
                            evidence_ref={
                                "dropped": result.get(f"{_slot}_enriched"),
                            },
                        ),
                    )

            # Rule: if preprocessing stripped a department slot down to empty
            # (because it was actually a contact / email / address /
            # AP reference), do not let Tier 3 fabricate a replacement.
            pp_dept_values = {
                "name2": pp_name2,
                "name3": pp_name3,
                "name4": pp_name4,
                "name5": pp_name5,
            }
            for _slot in DEPT_SLOTS:
                _original = getattr(record, _slot, None)
                _preprocessed = pp_dept_values.get(_slot)
                if (
                    _original
                    and _original.strip()
                    and not (_preprocessed and _preprocessed.strip())
                ):
                    logger.info(
                        {
                            "record_id": record.record_id,
                            "step": f"{_slot}_cleared_by_preprocess",
                            "original": _original,
                        }
                    )
                    if result.get(f"{_slot}_enriched") is not None:
                        _write(
                            result,
                            f"{_slot}_enriched",
                            None,
                            deterministic_evidence(
                                "preprocess-cleared:no-tier3-replacement",
                                producer="preprocess",
                                tier=3,
                                evidence_ref={
                                    "input": _original,
                                    "dropped": result.get(
                                        f"{_slot}_enriched",
                                    ),
                                },
                            ),
                        )

            # The dept-echoes-Name-1 rule used to live here, on the main exit
            # only. It is now one of `_name_post_checks`, run from
            # `_finalise_and_return` — which every return path passes through,
            # including the ten that leave before this line (§3).
            return await self._finalise_and_return(result, start, record, cache)

        except _SolRestart:
            # Not a failure: the record starts again with a decision in hand.
            raise
        except Exception as exc:
            logger.error(
                {
                    "record_id": record.record_id,
                    "step": "orchestrator_error",
                    "error": str(exc),
                }
            )
            result["enrichment_status"] = "failed"
            result["error"] = str(exc)
            return await self._finalise_and_return(
                result,
                start,
                record,
                cache,
            )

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
