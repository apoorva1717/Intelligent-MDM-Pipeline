"""The grounded stage: a contact's affiliation, grounded web answers, and the department fall-throughs."""

from __future__ import annotations

import dataclasses
import logging
from typing import Any

from api.models.enrichment import EnrichmentRecord, EnrichmentResult
from cache.evidence import BatchCache
from clients.llm.openai_client import LLM_SEED, LLM_TEMPERATURE, seed_supported
from enrichment.names import name_gate
from enrichment.names.name_identity import UNDECIDABLE as VERDICT_UNDECIDABLE
from enrichment.names.name_slots import DEPT_SLOTS
from enrichment.names.text_utils import country_to_iso_code, is_blank
from enrichment.names.tier3_llm import Tier3Result, run_tier3
from enrichment.names.units import looks_like_university_or_research_institute
from enrichment.output.consistency import record_registry_identity
from enrichment.output.provenance import (
    ROR_LOCAL,
    Evidence,
    deterministic_evidence,
    llm_evidence,
    registry_evidence,
)
from enrichment.pipeline import locks as name_locks
from enrichment.pipeline import sol_resolver as sol
from enrichment.pipeline.domain_writes import _apply_domain
from enrichment.pipeline.finalise import _same_name_text
from enrichment.pipeline.record import _comparison_incumbent, _write
from enrichment.pipeline.registry_writes import _dept_domain_from_registry, _write_registry_name
from enrichment.pipeline.suggestions import _note_suggestion
from enrichment.pipeline.tier_results import (
    _apply_tier3,
    _dept_registry_match_anchored,
    _keep_unit_construction,
    _log_registry_rejections,
    _refuse_dept_registry_match,
)
from enrichment.prompts import (
    GROUNDED_RESOLVER_PROMPT_VERSION,
    PERSON_AFFILIATION_PROMPT_VERSION,
    TIER2A_PROMPT_VERSION,
)
from enrichment.web.domain_resolver import canonicalise_domain
from enrichment.web.grounded_resolver import (
    ORIGIN_LEI,
    ORIGIN_LLM,
    ORIGIN_ROR,
    ORIGIN_SERP,
    GroundedProposal,
    GroundedResult,
    run_grounded_resolver,
)
from enrichment.web.person_affiliation import run_person_affiliation
from enrichment.web.tier2a_contact import run_tier2a

logger = logging.getLogger(__name__)


class GroundedStageMixin:
    """Orchestrator methods for person affiliation and grounded web resolution."""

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

        self._write_grounded_proposals(deployment, grounded, prompt_version, result, wrote)

        self._apply_grounded_confirmations(grounded, result)

        if self._grounded_wrote_nothing(grounded, result, wrote):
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

    def _write_grounded_proposals(
        self,
        deployment: str | None,
        grounded: GroundedResult,
        prompt_version: str | None,
        result: dict[str, Any],
        wrote,
    ):
        """Write the grounded lane's Name 1 and department proposals, each through its gates."""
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

    def _apply_grounded_confirmations(self, grounded: GroundedResult, result: dict[str, Any]):
        """A cleared Name 2, and the page reads that confirmed the record's own values."""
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

    def _grounded_wrote_nothing(self, grounded: GroundedResult, result: dict[str, Any], wrote):
        """What to record when the grounded lane wrote nothing."""
        if not wrote:
            if grounded.confirmed:
                # Nothing was rewritten because nothing needed rewriting. The
                # record keeps every value and every attribution it arrived
                # here with, and finalise settles the Name 1 state from the
                # evidence — which is what `_canonical_proposal` just fed.
                # Deliberately no `source` / `confidence` / status write: this
                # lane established that the record was already right, and
                # relabelling it would be the same loss as the write was.
                return True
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
                return True
            # The lane ran and established nothing — every field null. The
            # record ends exactly where the passthrough it came from would
            # have left it.
            result["source"] = "passthrough"
            result["confidence"] = "low"
            result["enrichment_status"] = "unresolved"
            result.setdefault("_ev_low_conf_unchanged", set()).update(
                DEPT_SLOTS,
            )
            return True
        return False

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
