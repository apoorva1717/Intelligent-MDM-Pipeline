"""The website stage: resolving a record's website and probing for its department's own URL."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any
from urllib.parse import urlparse

from api.models.enrichment import EnrichmentRecord
from cache.evidence import BatchCache, cached_serp
from enrichment.names.rules.care_of import location_fragment
from enrichment.names.rules.common import extract_addresses
from enrichment.names.text_utils import extract_domain
from enrichment.names.units import is_admin_unit, is_granular_unit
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
from enrichment.pipeline.domain_writes import _DOMAIN_MAX_ATTEMPTS, _apply_domain
from enrichment.pipeline.finalise import _is_droppable_tier3_guess
from enrichment.pipeline.suggestions import _names_a_legal_entity
from enrichment.web.search_terms import (
    clean_name2_phrase,
    derive_acronym,
    extract_dept_core,
    identifies_nothing,
)
from enrichment.web.website_resolver import infer_website_via_llm, resolve_website_via_serp

logger = logging.getLogger(__name__)
website_trace_logger = logging.getLogger("enrichment.trace.website")


class WebsiteStageMixin:
    """Orchestrator methods that resolve the website and the department URL."""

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
        stop, acronym, base, cleaned, core, name2, tokens = self._dept_probe_subject(
            record_id, result
        )
        if stop:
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

        if await self._probe_dept_subdomains(acronym, base, cleaned, record_id, result, tokens):
            return

        if await self._scan_homepage_for_dept(
            _host_of, acronym, base, cleaned, record_id, result, tokens
        ):
            return

        stop, serp_results = await self._serp_dept_on_domain(
            _host_of, acronym, base, cache, cleaned, name2, record_id, result, tokens
        )
        if stop:
            return

        stop, needles = await self._serp_dept_path_page(
            acronym, base, cleaned, name2, record_id, result, serp_results, tokens
        )
        if stop:
            return

        if await self._serp_dept_cross_domain(
            _host_of, acronym, cache, cleaned, core, name2, needles, record_id, result, tokens
        ):
            return

    def _dept_probe_subject(self, record_id: str, result: dict[str, Any]):
        """Decide whether the department slot names a unit worth probing for, and derive its tokens, acronym and needles."""
        if result.get("department_domain"):
            return True, None, None, None, None, None, None
        base = (result.get("domain") or "").strip().lower()
        if not base:
            return True, None, None, None, None, None, None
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
            return True, None, None, None, None, None, None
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
            return True, None, None, None, None, None, None
        # §5a: an administrative desk (accounts payable, finance, …) has no
        # department web home and its search_term_2 is "ADMIN" regardless — skip
        # BEFORE any page fetch or SERP call.
        if is_admin_unit(name2):
            logger.info(
                "[%s] dept domain probe: skipped (admin unit name2=%r)",
                record_id,
                name2,
            )
            return True, None, None, None, None, None, None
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
            return True, None, None, None, None, None, None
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
            return True, None, None, None, None, None, None
        if is_granular_unit(name2):
            logger.info(
                "[%s] dept domain probe: skipped (granular unit name2=%r)",
                record_id,
                name2,
            )
            return True, None, None, None, None, None, None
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
            return True, None, None, None, None, None, None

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
        # Not read: step 2b rebinds `needles` before anything reads it. Kept
        # as it was; whether 2b and 3 should use this set is an open question.
        needles = _dept_needles(name2)  # noqa: F841
        if not tokens and not acronym:
            logger.info(
                "[%s] dept domain probe: no significant tokens/acronym in %r (core=%r)",
                record_id,
                cleaned,
                core,
            )
            return True, None, None, None, None, None, None
        return False, acronym, base, cleaned, core, name2, tokens

    async def _probe_dept_subdomains(
        self, acronym, base, cleaned, record_id: str, result: dict[str, Any], tokens
    ):
        """Step 0: GET-probe and verify candidate subdomains built from the acronym and tokens."""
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
                    return True
        return False

    async def _scan_homepage_for_dept(
        self, _host_of, acronym, base, cleaned, record_id: str, result: dict[str, Any], tokens
    ):
        """Step 1: rank the institution homepage's links and verify the best hosts."""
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
                return True
        return False

    async def _serp_dept_on_domain(
        self,
        _host_of,
        acronym,
        base,
        cache: BatchCache,
        cleaned,
        name2,
        record_id: str,
        result: dict[str, Any],
        tokens,
    ):
        """Step 2: a site-restricted search for the unit on the institution's domain."""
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
                return True, None
        return False, serp_results

    async def _serp_dept_path_page(
        self,
        acronym,
        base,
        cleaned,
        name2,
        record_id: str,
        result: dict[str, Any],
        serp_results,
        tokens,
    ):
        """Step 2b: an on-domain path page from the same search results (no new call)."""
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
                return True, None
        return False, needles

    async def _serp_dept_cross_domain(
        self,
        _host_of,
        acronym,
        cache: BatchCache,
        cleaned,
        core,
        name2,
        needles,
        record_id: str,
        result: dict[str, Any],
        tokens,
    ):
        """Step 3: a search without site:, for departments on their own domain."""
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
            return True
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
                return True

        logger.info(
            "[%s] dept domain probe: no host matched for name2=%r core=%r tokens=%s acronym=%r",
            record_id,
            name2,
            core,
            sorted(tokens),
            acronym,
        )
        return False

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
