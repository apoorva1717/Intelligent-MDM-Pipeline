"""The Sol resolver stage: one record call after the rules and registries, and applying its decisions."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from api.models.enrichment import EnrichmentRecord, EnrichmentResult
from cache.evidence import BatchCache
from clients.search.page_fetcher import PageFetcher
from dedup.clustering.candidates import strip_legal_suffix
from dedup.clustering.signatures import normalize_key
from enrichment.address.address_processing import process_address
from enrichment.address.extractors import trim_fragment
from enrichment.address.residual_llm import residual_may_relocate, residual_memo_key
from enrichment.names import dept_block
from enrichment.names.name_identity import DIFFERENT as VERDICT_DIFFERENT
from enrichment.names.name_identity import classify_name_change
from enrichment.names.name_slots import DEPT_SLOTS, NAME_SLOTS
from enrichment.names.text_utils import country_to_iso_code
from enrichment.names.title_case import smart_title_case
from enrichment.names.units import looks_like_research_institution
from enrichment.output.overflow_check import (
    RULE_SPLIT,
    RULE_UNDECIDED,
    block_from_decisions,
    rule_gate,
)
from enrichment.output.provenance import deterministic_evidence
from enrichment.pipeline import locks as name_locks
from enrichment.pipeline import sol_resolver as sol
from enrichment.pipeline.domain_writes import _apply_domain
from enrichment.pipeline.finalise import finalise
from enrichment.pipeline.record import _write
from enrichment.pipeline.sol_support import (
    _SOL_MAX_VERIFY_FETCHES,
    _SOL_VERIFY_PAGE_CHARS,
    _sol_fold,
    _sol_name_window,
    _sol_page_text,
    _SolContext,
    _SolRestart,
)
from enrichment.pipeline.suggestions import _note_suggestion
from enrichment.web.domain_resolver import canonicalise_domain
from enrichment.web.grounded_resolver import (
    ORIGIN_LLM,
    EvidenceItem,
    GroundedProposal,
    GroundedResult,
    run_grounded_resolver,
)
from enrichment.web.grounded_resolver import appears_in as _grounded_appears_in
from enrichment.web.grounded_resolver import flatten_for_containment as _grounded_flatten
from enrichment.web.person_affiliation import PersonAffiliation

logger = logging.getLogger(__name__)


class SolStageMixin:
    """Orchestrator methods for the Sol resolver."""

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
        evidence, grounded, unverified_reason = await self._sol_ground_org_name(
            cache,
            evidence,
            fetched,
            grounded,
            legal_form_only,
            name1,
            official,
            org,
            record,
            result,
            unverified_reason,
            urls,
        )

        grounded, unverified = self._sol_unverified_name(
            evidence,
            grounded,
            name1,
            official,
            official_key,
            org,
            record,
            supplied_key,
            unverified_reason,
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

        self._sol_org_website(evidence, grounded, org, result, texts)

        await self._sol_renamed_or_acquired(name1, org, result, texts)

    async def _sol_ground_org_name(
        self,
        cache: BatchCache,
        evidence,
        fetched,
        grounded,
        legal_form_only,
        name1: str,
        official,
        org: sol.SolOrg,
        record: EnrichmentRecord,
        result: dict[str, Any],
        unverified_reason,
        urls,
    ):
        """Look for the proposed name on the pages fetched: a legal-form-only answer, or the official name."""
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
        return evidence, grounded, unverified_reason

    def _sol_unverified_name(
        self,
        evidence,
        grounded,
        name1: str,
        official,
        official_key,
        org: sol.SolOrg,
        record: EnrichmentRecord,
        supplied_key,
        unverified_reason,
    ):
        """A name no fetched page states: written as a model-only name through the gate, or shown to the reviewer."""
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
        return grounded, unverified

    def _sol_org_website(self, evidence, grounded, org: sol.SolOrg, result: dict[str, Any], texts):
        """The website the record call named."""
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

    async def _sol_renamed_or_acquired(
        self, name1: str, org: sol.SolOrg, result: dict[str, Any], texts
    ):
        """An organisation the record call says was renamed or acquired."""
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
