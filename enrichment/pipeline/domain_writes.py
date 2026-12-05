"""The single write path for the ``domain`` column, its witnesses, and withdrawing or shipping an unverified domain."""

from __future__ import annotations

import logging
import os
import re
from typing import Any

from config import Settings
from enrichment.names.title_case import acronym_matches_name
from enrichment.output.provenance import (
    DOMAIN_WITNESS_REVOKED_RULE,
    GUARD_DOMAIN_OWNERSHIP,
    NO_SCALE,
    UNVERIFIED_DOMAIN_RULE,
    Evidence,
)
from enrichment.pipeline.record import _write
from enrichment.registries.registry_match import distinctive_tokens
from enrichment.registries.tier1_lei import name_match_score
from enrichment.web.domain_resolver import DomainDecision, DomainEvidence, write_domain

logger = logging.getLogger(__name__)

#: How many SERP candidates the domain lane may try for one record. Three: the
#: ranker's pick plus two runners-up. A bound rather than "keep going" because
#: each attempt is a guard evaluation over a candidate the ranker liked LESS
#: than the last, and the tail of a SERP is where the coincidental name
#: matches live.
_DOMAIN_MAX_ATTEMPTS = 3


#: The LEI lane's name-match threshold, reused. `finalise` is a module-level
#: function with no `Settings` in hand, so the value is read the way `config`
#: reads it — same variable, same default — rather than a second number being
#: invented for the same question. If the LEI threshold moves, this moves with
#: it, which is the point of reusing it.
_LEI_NAME_THRESHOLD = float(os.getenv("LEI_NAME_MATCH_THRESHOLD", "88"))


def _name_disagreement_stands(
    name1: str,
    stated: str,
    domain: str,
) -> bool:
    """True when a page's stated identity really does name a DIFFERENT
    organisation from *name1* — the one predicate, used by both rules that
    act on a page disagreeing about identity.

    Below the LEI threshold AND none of the three escapes applies:

    * the stated name COVERS a distinctive token of the record's. A page
      carrying a contraction scores low and is still the right site —
      "Thermo Fisher Scientific" against a page stating "Fisher Scientific"
      scores 82.9, under the threshold, with `fisher` and `scientific` both
      covered;
    * the page states the record's ACRONYM — `thinksrs.com` states "SRS" for
      "Stanford Research Systems Inc". Tested on the distinctive tokens so the
      legal suffix does not break the initials, through the same
      `acronym_matches_name` the ROR lane uses;
    * the HOST carries the record's name even though the page's stated owner
      does not — `darylflood.com` states "The Suddath Companies" (the
      acquirer), `ucsd.edu` states "Regents of the University of California"
      (the legal owner). A parent's or owner's name on the page is not
      evidence the SITE is someone else's; the host is evidence it is the
      record's.

    `labcorp.com` for "Orchard Laboratory Corp." passes none of the three —
    its initials are `ol` and its host carries neither `orchard` nor
    `laboratory` — and neither does `heartoftexasdpc.com`, which states "Heart
    of Texas Direct Primary Care" for "Heart of TX CHC".
    """
    name1, stated = (name1 or "").strip(), (stated or "").strip()
    if not name1 or not stated:
        return False
    if name_match_score(name1, stated) >= _LEI_NAME_THRESHOLD:
        return False
    record_tokens = distinctive_tokens(name1)
    stated_tokens = distinctive_tokens(stated)
    if any(
        any(token in other or other in token for other in stated_tokens) for token in record_tokens
    ):
        return False
    if acronym_matches_name(stated, " ".join(record_tokens)):
        return False
    host_label = re.split(r"[./]", str(domain or "").lower())[0].replace("-", "")
    if any(len(t) >= 4 and t in host_label for t in record_tokens):
        return False
    return True


def _page_refutes_candidate(result: Any) -> bool:
    """True when the REFUSED candidate's own page states a different identity.

    `_domain_refuted` covers only the candidate the ownership guard ACCEPTED
    and the page then took back (`_withdraw_domain`). A candidate the guard
    DECLINED never reaches that path, so its page read — which ran, and whose
    verdict is on `_page_corroboration` either way — was never consulted
    before shipping. Record 13333947 shipped `labcorp.com` for "Orchard
    Laboratory Corp." with the flag prose already quoting the refutation it
    had in hand: "its page states 'Labcorp'".

    The guard's failure is usually an absence of corroboration rather than
    evidence of a wrong answer. This is the case that removes from that set:
    here there IS evidence against.
    """
    candidate_domain = str(result.get("_domain_unverified") or "").strip().lower()
    page = result.get("_page_corroboration") or {}
    if not isinstance(page, dict):
        return False
    stated = str(page.get("stated_org_name") or "").strip()
    name1 = str(result.get("name1_enriched") or "").strip()
    if not _name_disagreement_stands(name1, stated, candidate_domain):
        return False
    logger.info(
        {
            "record_id": result.get("record_id"),
            "step": "unverified_domain_refused_by_page",
            "domain": candidate_domain or None,
            "stated_org_name": stated,
        }
    )
    return True


def _revoke_domain_witness(
    result: Any,
    domain: str,
    stated: str | None,
    corroboration: Any,
) -> None:
    """Take back a Name 1 upgrade whose witness was the domain just withdrawn.

    The withdrawal cascade. `unchanged_state`'s domain rung upgrades a
    RETAINED Name 1 from input-class to `input:verified+web` on the strength
    of an accepted domain — on 13333920 the whole of "verified" was
    `corroborated_by: domain:serp`, `heartoftexasdpc.com`. Withdrawing that
    domain without touching Name 1 leaves the column asserting a verification
    whose only evidence the pipeline has just rejected, which is worse than
    either state on its own: the doubt is recorded in one field and denied in
    the other.

    Not a class decrease under the monotone rule, and this is the distinction
    that matters: the rule forbids LOSING evidence, and nothing here is lost —
    the witness was found to be false. The `fix2:unchanged-verified` event
    stays in the log, with this one after it, so the trail says the upgrade
    happened and was revoked rather than pretending it never did.

    Scoped hard: only a `fix2:unchanged-verified` event, only when the
    evidence it names IS this domain. A Name 1 a registry or a tier wrote is
    untouched — its evidence was never this domain.
    """
    log = getattr(result, "provenance", None)
    if log is None:
        return
    if isinstance(log, list):
        log = log_from_dicts(log)
    event = log.attributing_event("name1_enriched")
    if event is None or event.rule_id != "fix2:unchanged-verified":
        return
    ref = event.evidence_ref or {}
    witness = str(ref.get("evidence_ref") or "").strip().lower()
    if witness != (domain or "").strip().lower():
        return
    value = result.get("name1_enriched")
    _write(
        result,
        "name1_enriched",
        value,
        Evidence(
            producer_chain=("page_read",),
            tier=None,
            confidence_scale=NO_SCALE,
            evidence_ref={
                "revoked_witness": domain,
                "stated_org_name": stated,
                "source_url": getattr(corroboration, "source_url", None),
                "value": value,
            },
            rule_id=DOMAIN_WITNESS_REVOKED_RULE,
        ),
    )
    logger.info(
        {
            "record_id": result.get("record_id"),
            "step": "domain_witness_revoked",
            "domain": domain,
            "stated_org_name": stated,
            "name1": value,
        }
    )


def _ship_unverified_domain(result: Any) -> None:
    """Put the ownership guard's declined candidate in the ``domain`` column.

    The guard answers "did anything independently tie this site to this
    organisation" — a registry stating it, a matching email domain, a name
    similar enough, on-domain search evidence. A candidate that satisfies none
    of those used to be dropped, and the row shipped with an empty Domain and
    a flag naming the site in prose. Checked against the batch, most of those
    candidates are the right site; the guard's failure is usually an absence
    of corroboration rather than evidence of a wrong answer, and blanking the
    column made a reviewer retype a value the pipeline had already found.

    So the value ships and the column says what it is worth: the provenance
    reads ``web:{domain}:low`` (:data:`~enrichment.output.provenance.UNVERIFIED_DOMAIN_RULE`),
    never ``provisional``, and `domain-unverified` still fires. Nothing is
    claimed that was not claimed before — the same doubt is recorded in the
    same two places. What changed is that the reviewer confirms a value
    instead of going and finding one.

    THREE conditions, all of them narrowing:

    * the guard left a candidate STRING. An older bare-``True`` marker names
      no site and there is nothing to write;
    * ``domain`` is still empty. A domain that any later stage settled — the
      page read promoting this same candidate to ``provisional`` is the
      common one — is a better answer and is left exactly as it is;
    * the page read did not REFUTE it. A candidate withdrawn because the
      site's own page states another organisation's identity is the one class
      where the pipeline has evidence against the domain rather than merely no
      evidence for it, and that evidence is not overridden here.

    A country-rejected candidate never reaches this function: the resolver
    declines to record one, precisely so that it can never be presented as an
    answer.
    """
    candidate = result.get("_domain_unverified")
    if not isinstance(candidate, str) or not candidate.strip():
        return
    if (result.get("domain") or "").strip():
        return
    if result.get("_domain_refuted"):
        return
    if _page_refutes_candidate(result):
        return
    domain = candidate.strip().lower()
    _write(
        result,
        "domain",
        domain,
        Evidence(
            producer_chain=("domain_resolver",),
            tier="finalise",
            confidence_scale=NO_SCALE,
            evidence_ref={
                "source_url": result.get("_website_raw"),
                "guard": GUARD_DOMAIN_OWNERSHIP,
            },
            rule_id=UNVERIFIED_DOMAIN_RULE,
        ),
    )
    logger.info(
        {
            "record_id": result.get("record_id"),
            "step": "unverified_domain_shipped",
            "domain": domain,
        }
    )


def _domain_evidence_name1(result: dict[str, Any]) -> str | None:
    """The organisation name a candidate domain is claimed to belong to."""
    for key in ("name1_enriched", "_pp_name1", "name1_original"):
        val = (result.get(key) or "").strip()
        if val:
            return val
    return None


def _domain_witnesses(result: dict[str, Any]) -> tuple[tuple[str, str], ...]:
    """Every official website an INDEPENDENT system states for this record's
    organisation, as ``(witness, url)`` pairs.

    Two sources, both of them evidence the pipeline has already fetched while
    resolving the identity — no call is made here and none is added anywhere:

    * ``registry`` — the ``links[]`` website of the ROR record the match
      landed on, retained by
      :func:`enrichment.output.consistency.record_registry_identity` at every point a
      registry match is accepted;
    * ``wikidata`` — the ``P856`` official-website claim of the item the
      crosswalk lane matched, stashed by the lane.

    The claims are ordered registry-first so that when both agree the stronger
    witness is the one provenance names.
    """
    witnesses: list[tuple[str, str]] = []
    for witness, url in result.get("_src_stated_websites") or ():
        entry = (str(witness), str(url))
        if entry not in witnesses:
            witnesses.append(entry)
    stated = str(result.get("_wikidata_website") or "").strip()
    if stated and ("wikidata", stated) not in witnesses:
        witnesses.append(("wikidata", stated))
    return tuple(witnesses)


def _apply_domain(
    result: dict[str, Any],
    candidate_url: str | None,
    *,
    registry: str | None = None,
    serp_title: str | None = None,
    serp_h1: str | None = None,
    serp_url: str | None = None,
    settings: Settings | None = None,
    producer_chain: tuple[str, ...] = ("website_resolver",),
    tier: int | None = None,
    page_identity: bool = False,
) -> DomainDecision:
    """Route one candidate URL through the single ``domain`` write path.

    The ONLY place ``result["domain"]`` / ``result["website_url"]`` are set.
    ``registry`` is ``"ROR"``/``"GLEIF"`` when the candidate came out of a
    registry record that already passed that registry's own guard.

    First non-empty wins, as documented: once a domain is accepted a later
    (lower-precedence) candidate never overwrites it. The raw candidate URL is
    kept in the transient ``_website_raw`` key because the department probe
    needs the real host — ``asrc.gc.cuny.edu`` must not become ``cuny.edu``
    before ``site:`` restriction (§5e) — while the emitted ``website_url`` is
    always the canonical ``https://<domain>``.
    """
    if result.get("domain"):
        return DomainDecision(
            domain=result["domain"],
            website_url=result.get("website_url"),
            verified_by=result.get("domain_verified_by"),
        )

    evidence = DomainEvidence(
        name1=_domain_evidence_name1(result),
        email=result.get("email_enriched") or result.get("email_original"),
        registry=registry,
        serp_title=serp_title,
        serp_h1=serp_h1,
        serp_url=serp_url or candidate_url,
        stated_websites=_domain_witnesses(result),
        page_identity=page_identity,
        # The record's own country, for the guard's country disqualifier. Read
        # from the result rather than taken as a parameter: every caller of
        # this function already has the result and none of them had a reason
        # to know the gate exists.
        country=result.get("country_region_key"),
    )
    decision = write_domain(
        result,
        candidate_url,
        evidence,
        producer_chain=((registry.lower(),) if registry else producer_chain),
        registry_identifier=result.get("ror_id") or result.get("lei_id"),
        threshold=settings.domain_name_match_threshold if settings else None,
        guard_enabled=(settings.domain_ownership_guard_enabled if settings else None),
        country_gate_enabled=(settings.domain_country_gate_enabled if settings else None),
        # The tier that was running when the candidate was decided. Falls back
        # to the record's current tier rather than being left unstated: a
        # domain accepted during Tier 1 and one accepted during the Tier 2B
        # fallback rest on different amounts of work.
        tier=tier if tier is not None else result.get("tier_used"),
    )
    if decision.rejected and not decision.domain:
        logger.info(
            "[%s] domain rejected as unverified: candidate=%s name1=%r "
            "rejected_by=%s record_country=%s",
            result.get("record_id"),
            decision.candidate,
            (evidence.name1 or "")[:60],
            decision.rejected_by,
            evidence.country,
        )
    return decision
