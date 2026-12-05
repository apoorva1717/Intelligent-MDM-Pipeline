"""The Wikidata crosswalk to ROR and GLEIF, and the website Wikidata states."""

from __future__ import annotations

import logging
from typing import Any

from api.models.enrichment import EnrichmentRecord
from enrichment.output.consistency import record_registry_identity
from enrichment.output.provenance import registry_evidence
from enrichment.pipeline.domain_writes import _apply_domain
from enrichment.pipeline.record import _write
from enrichment.pipeline.registry_writes import _write_registry_name
from enrichment.pipeline.tier_results import _log_registry_rejections, _record_gleif_evidence
from enrichment.registries.wikidata import AMBIGUOUS as WIKIDATA_AMBIGUOUS
from enrichment.registries.wikidata import COUNTRY_REJECTED as WIKIDATA_COUNTRY_REJECTED
from enrichment.registries.wikidata import TYPE_REJECTED as WIKIDATA_TYPE_REJECTED
from enrichment.registries.wikidata import UNAVAILABLE as WIKIDATA_UNAVAILABLE
from enrichment.registries.wikidata import WITNESS_PROVENANCE as WIKIDATA_WITNESS_PROVENANCE
from enrichment.registries.wikidata import WikidataOutcome
from enrichment.registries.wikidata import resolve as resolve_wikidata
from enrichment.registries.wikidata import website_agrees as wikidata_website_agrees

logger = logging.getLogger(__name__)


class WikidataStageMixin:
    """Orchestrator methods for the Wikidata crosswalk."""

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
