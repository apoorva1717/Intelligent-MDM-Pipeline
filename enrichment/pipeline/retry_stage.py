"""Stage 5: the Tier 1 re-lookup after canonicalisation, and its trace."""

from __future__ import annotations

import json
import logging
from typing import Any

from api.models.enrichment import EnrichmentRecord, EnrichmentResult
from cache.evidence import BatchCache
from dedup.clustering.signatures import normalize_key
from enrichment.names.name_slots import DEPT_SLOTS
from enrichment.names.text_utils import country_to_iso_code
from enrichment.names.units import looks_like_research_institution
from enrichment.output.confidence import SOURCE_INPUT, ProvenanceGrammarError
from enrichment.output.confidence import parse as parse_provenance
from enrichment.output.consistency import record_registry_identity
from enrichment.output.provenance import registry_evidence
from enrichment.pipeline.domain_writes import _apply_domain
from enrichment.pipeline.record import _write
from enrichment.pipeline.registry_writes import (
    _canonical_short_circuit_enriched,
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
from enrichment.pipeline.suggestions import _site_qualifier_head
from enrichment.pipeline.tier_results import _log_registry_rejections, _record_gleif_evidence
from enrichment.web.page_corroborator import Corroboration

logger = logging.getLogger(__name__)
retry_trace_logger = logging.getLogger("enrichment.trace.retry")


class RetryStageMixin:
    """Orchestrator methods for the Tier 1 retry."""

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
