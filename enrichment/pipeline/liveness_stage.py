"""The liveness lane: does the organisation this record names still exist."""

from __future__ import annotations

import logging
from typing import Any

from api.models.enrichment import EnrichmentRecord
from cache.evidence import BatchCache
from enrichment.names.text_utils import country_to_iso_code
from enrichment.web.liveness import gleif_verdict as liveness_gleif_verdict
from enrichment.web.liveness import probe_ror_status as liveness_probe_ror_status
from enrichment.web.liveness import redirect_verdict as liveness_redirect_verdict
from enrichment.web.liveness import render_detail as liveness_render_detail

logger = logging.getLogger(__name__)


class LivenessStageMixin:
    """Orchestrator methods for the liveness check."""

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
