"""Corroborating a candidate domain against its pages, and withdrawing one that fails."""

from __future__ import annotations

import json
import logging
from typing import Any

from api.models.enrichment import EnrichmentRecord
from enrichment.output.provenance import FUZZY_RATIO, GUARD_PAGE_IDENTITY, Evidence
from enrichment.pipeline.domain_writes import (
    _DOMAIN_MAX_ATTEMPTS,
    _apply_domain,
    _domain_evidence_name1,
    _name_disagreement_stands,
    _revoke_domain_witness,
)
from enrichment.pipeline.record import _write
from enrichment.web.page_corroborator import (
    CONTRADICTED,
    NAME_MISMATCH,
    Corroboration,
    corroborate,
    location_decides,
    operating_name_provenance,
    page_identifies_record,
)

logger = logging.getLogger(__name__)
page_trace_logger = logging.getLogger("enrichment.trace.page")


class DomainStageMixin:
    """Orchestrator methods for domain corroboration."""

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
