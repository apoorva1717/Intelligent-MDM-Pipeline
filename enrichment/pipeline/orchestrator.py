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
import logging
import time
from typing import Any

from api.models.enrichment import (
    EnrichmentOptions,
    EnrichmentRecord,
    EnrichmentResponse,
    EnrichmentResult,
    echo_result,
)
from cache.evidence import (
    BatchCache,
    SerpCache,
    build_evidence_cache,
    current_record_id,
)
from clients.llm.openai_client import (
    OpenAIClient,
    install_httpx_aclose_noise_filter,
)
from clients.search.base import SearchClient
from clients.search.duckduckgo_client import DuckDuckGoClient
from clients.search.page_fetcher import PageFetcher
from clients.search.serpapi_client import SerpAPIClient
from config import Settings
from dedup.clustering.signatures import normalize_key
from enrichment.address.address_processing import process_address
from enrichment.address.merge import merge_into_result as merge_address_into_result
from enrichment.address.residual_llm import residual_memo_key
from enrichment.names import dept_block, name_gate
from enrichment.names.canonical_checks import canonical_is_spelling_variant
from enrichment.names.cleanup import strip_address_fragments
from enrichment.names.company_canonical import CompanyCanonicalResult, run_company_canonical
from enrichment.names.lab_resolver import run_lab_resolver
from enrichment.names.name_repack import merge_split_runs
from enrichment.names.name_slots import DEPT_SLOTS, NAME_SLOTS, RECORD_NAME_FIELDS
from enrichment.names.preprocess import preprocess_record
from enrichment.names.rules.common import is_ap_reference
from enrichment.names.rules.contacts import has_multiple_contacts
from enrichment.names.rules.person_screen import (
    find_suspicious_plain_names,
    llm_classify_plain_names_async,
)
from enrichment.names.text_utils import (
    country_to_iso_code,
    expand_abbreviations,
    is_blank,
)
from enrichment.names.tier2_canonical import run_tier2_canonical, subject_preserved
from enrichment.names.tier3_llm import Tier3Result, run_tier3
from enrichment.names.units import (
    is_granular_unit,
    is_lab_unit,
    looks_like_research_institution,
    looks_like_university_or_research_institute,
)
from enrichment.output.consistency import (
    record_registry_identity,
    registry_agreement_count,
    registry_location_unconfirmed_count,
    reset_consistency_counters,
)
from enrichment.output.overflow_check import (
    run_overflow_check_block,
)
from enrichment.output.provenance import (
    deterministic_evidence,
    llm_evidence,
    registry_evidence,
)
from enrichment.pipeline import sol_resolver as sol
from enrichment.pipeline.batch_consensus import apply_batch_consensus
from enrichment.pipeline.batch_counters import BatchCountersMixin
from enrichment.pipeline.domain_stage import DomainStageMixin
from enrichment.pipeline.domain_writes import (
    _apply_domain,
)
from enrichment.pipeline.finalise import (
    _dropped_unit_word,
    _echoes_name1,
    _is_ap_canonical,
    _same_name_text,
    finalise,
    normalise_output_fields,
)
from enrichment.pipeline.grounded_stage import GroundedStageMixin
from enrichment.pipeline.liveness_stage import LivenessStageMixin
from enrichment.pipeline.record import (
    _init_result,
    _same_value_folded,
    _slot_input_value,
    _write,
)
from enrichment.pipeline.registry_writes import (
    _canonical_short_circuit_enriched,
    _match_was_exact,
    _record_domain_hint,
    _write_registry_name,
)
from enrichment.pipeline.retry_stage import RetryStageMixin
from enrichment.pipeline.sol_stage import SolStageMixin
from enrichment.pipeline.sol_support import (
    _SolContext,
    _SolRestart,
)
from enrichment.pipeline.suggestions import (
    _note_suggestion,
)
from enrichment.pipeline.tier_results import (
    _apply_tier2a,
    _apply_tier3,
    _log_registry_rejections,
    _match_child_locally,
    _record_gleif_evidence,
)
from enrichment.pipeline.website_stage import WebsiteStageMixin
from enrichment.pipeline.wikidata_stage import WikidataStageMixin
from enrichment.prompts import (
    COMPANY_CANONICAL_PROMPT_VERSION,
    LAB_PARENT_PROMPT_VERSION,
    TIER2_CANONICAL_PROMPT_VERSION,
)
from enrichment.registries.tier1_lei import LEIClient, clear_lei_cache, lei_normalised_hits
from enrichment.registries.tier1_ror import RORClient, clear_ror_cache, ror_normalised_hits
from enrichment.registries.wikidata import WikidataClient
from enrichment.web.grounded_resolver import (
    run_grounded_resolver,
)
from enrichment.web.page_corroborator import (
    CONTRADICTED,
    CORROBORATED,
    FETCH_UNAVAILABLE,
    NAME_MISMATCH,
    NO_IDENTITY,
    PARKED,
)
from enrichment.web.search_terms import (
    has_no_canonical_form,
)
from enrichment.web.tier2a_contact import run_tier2a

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


class Orchestrator(
    WebsiteStageMixin,
    GroundedStageMixin,
    RetryStageMixin,
    WikidataStageMixin,
    DomainStageMixin,
    LivenessStageMixin,
    SolStageMixin,
    BatchCountersMixin,
):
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

    # ── Wikidata crosswalk lane ──────────────────────────────────────────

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

    # ── The Sol stage ────────────────────────────────────────────────────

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
