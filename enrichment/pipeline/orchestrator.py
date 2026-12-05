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
import os
import re
import time
from collections.abc import Sequence
from typing import Any
from urllib.parse import urlparse

from rapidfuzz import fuzz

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
from dedup.clustering.candidates import LEGAL_SUFFIXES, strip_legal_suffix
from dedup.clustering.signatures import normalize_key
from enrichment.address.address_processing import process_address
from enrichment.address.extractors import trim_fragment
from enrichment.address.merge import merge_into_result as merge_address_into_result
from enrichment.address.normalise import normalise_street_value
from enrichment.address.residual_llm import residual_may_relocate, residual_memo_key
from enrichment.names import dept_block, name_gate
from enrichment.names.canonical_checks import canonical_is_spelling_variant, collapse_legal_suffix
from enrichment.names.casing import normalise_case
from enrichment.names.classifier import TypeEvidence, classify
from enrichment.names.cleanup import (
    clean_passthrough_org_name,
    strip_address_fragments,
    strip_name_punctuation,
    strip_parentheticals,
)
from enrichment.names.company_canonical import (
    CompanyCanonicalResult,
    run_company_canonical,
)
from enrichment.names.lab_resolver import run_lab_resolver
from enrichment.names.name_identity import (
    DIFFERENT as VERDICT_DIFFERENT,
)
from enrichment.names.name_identity import (
    SAME as VERDICT_SAME,
)
from enrichment.names.name_identity import (
    UNDECIDABLE as VERDICT_UNDECIDABLE,
)
from enrichment.names.name_identity import (
    classify_name_change,
    introduces_nothing_new,
    is_additive_completion,
    is_pure_repair,
)
from enrichment.names.name_repack import (
    NAME_FIELD_WIDTH,
    classify_slots,
    merge_split_runs,
    repack_name_block,
)
from enrichment.names.name_slots import (
    DEPT_ENRICHED_FIELDS,
    DEPT_SLOTS,
    ENRICHED_NAME_FIELDS,
    NAME_SLOTS,
    RECORD_NAME_FIELDS,
)
from enrichment.names.preprocess import preprocess_record
from enrichment.names.rules.care_of import location_fragment
from enrichment.names.rules.common import extract_addresses, is_ap_reference
from enrichment.names.rules.contacts import has_multiple_contacts
from enrichment.names.rules.dba import dba_payload
from enrichment.names.rules.desk_lines import split_ap_suffix, trailing_ap_phrase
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
from enrichment.names.title_case import PARENT_ORG_ACRONYMS, acronym_matches_name, smart_title_case
from enrichment.names.units import (
    canonicalise_unit_name,
    complete_unit_construction,  # noqa: E402
    is_admin_unit,
    is_granular_unit,
    is_lab_unit,
    looks_like_research_institution,
    looks_like_university_or_research_institute,
)
from enrichment.output.confidence import (
    SOURCE_INPUT,
    ProvenanceGrammarError,
)
from enrichment.output.confidence import (
    parse as parse_provenance,
)
from enrichment.output.confidence import (
    validate_all as validate_provenance_strings,
)
from enrichment.output.consistency import (
    SOURCE_KEYS,
    apply_cross_source_gate,
    apply_registry_location_check,
    record_registry_identity,
    registry_agreement_count,
    registry_location_unconfirmed_count,
    reset_consistency_counters,
)
from enrichment.output.flags import (
    OVERFLOW,
    compute_flags,
    raise_after,
    resettle_slots,
)
from enrichment.output.overflow_check import (
    RULE_SPLIT,
    RULE_UNDECIDED,
    block_from_decisions,
    rule_gate,
    run_overflow_check_block,
)
from enrichment.output.provenance import (
    DERIVED_SCALAR_FIELDS,
    DOMAIN_WITNESS_REVOKED_RULE,
    FIELD_LABELS,
    FUZZY_RATIO,
    GUARD_DOMAIN_OWNERSHIP,
    GUARD_PAGE_IDENTITY,
    NO_SCALE,
    ROR_LOCAL,
    SCOPED_FIELDS,
    UNATTRIBUTED_CODE,
    UNATTRIBUTED_REASON,
    UNVERIFIED_DOMAIN_RULE,
    EnrichedRecord,
    Evidence,
    derived_scalar,
    deterministic_evidence,
    enforce_admissibility,
    llm_evidence,
    registry_evidence,
)
from enrichment.output.unchanged_state import (
    UNCHANGED_CONFIRMED,
    UNCHANGED_UNRESOLVED,
    UNCHANGED_VERIFIED,
)
from enrichment.output.unchanged_state import (
    enrichment_status_for as unchanged_status,
)
from enrichment.output.unchanged_state import (
    evidence_for as unchanged_evidence,
)
from enrichment.output.unchanged_state import (
    resolve as resolve_unchanged_name1,
)
from enrichment.pipeline import locks as name_locks
from enrichment.pipeline import sol_resolver as sol
from enrichment.pipeline.batch_consensus import apply_batch_consensus
from enrichment.prompts import (
    COMPANY_CANONICAL_PROMPT_VERSION,
    GROUNDED_RESOLVER_PROMPT_VERSION,
    LAB_PARENT_PROMPT_VERSION,
    PERSON_AFFILIATION_PROMPT_VERSION,
    TIER2_CANONICAL_PROMPT_VERSION,
    TIER2A_PROMPT_VERSION,
    TIER3_PROMPT_VERSION,
)
from enrichment.registries.registry_match import (
    distinctive_tokens,
    names_match_verbatim,
    separator_fold_exact,
)
from enrichment.registries.tier1_lei import (
    LEIClient,
    clear_lei_cache,
    lei_normalised_hits,
    name_match_score,
)
from enrichment.registries.tier1_ror import RORClient, clear_ror_cache, ror_normalised_hits
from enrichment.registries.wikidata import (
    AMBIGUOUS as WIKIDATA_AMBIGUOUS,
)
from enrichment.registries.wikidata import (
    COUNTRY_REJECTED as WIKIDATA_COUNTRY_REJECTED,
)
from enrichment.registries.wikidata import (
    TYPE_REJECTED as WIKIDATA_TYPE_REJECTED,
)
from enrichment.registries.wikidata import (
    UNAVAILABLE as WIKIDATA_UNAVAILABLE,
)
from enrichment.registries.wikidata import (
    WITNESS_PROVENANCE as WIKIDATA_WITNESS_PROVENANCE,
)
from enrichment.registries.wikidata import (
    WikidataClient,
    WikidataOutcome,
)
from enrichment.registries.wikidata import (
    resolve as resolve_wikidata,
)
from enrichment.registries.wikidata import (
    website_agrees as wikidata_website_agrees,
)
from enrichment.web.domain_resolver import (
    DomainDecision,
    DomainEvidence,
    canonicalise_domain,
    canonicalise_host,
    first_email,
    write_domain,
)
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
from enrichment.web.grounded_resolver import (
    appears_in as _grounded_appears_in,
)
from enrichment.web.grounded_resolver import (
    flatten_for_containment as _grounded_flatten,
)
from enrichment.web.liveness import (
    gleif_verdict as liveness_gleif_verdict,
)
from enrichment.web.liveness import (
    probe_ror_status as liveness_probe_ror_status,
)
from enrichment.web.liveness import (
    redirect_verdict as liveness_redirect_verdict,
)
from enrichment.web.liveness import (
    render_detail as liveness_render_detail,
)
from enrichment.web.page_corroborator import (
    ACTIONABLE_LOCATION_SCOPES,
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
from enrichment.web.person_affiliation import (
    PersonAffiliation,
    run_person_affiliation,
)
from enrichment.web.search_terms import (
    clean_name2_phrase,
    derive_acronym,
    derive_search_terms,
    extract_dept_core,
    has_no_canonical_form,
    identifies_nothing,
)
from enrichment.web.tier2a_contact import Tier2AResult, run_tier2a
from enrichment.web.website_resolver import (
    infer_website_via_llm,
    resolve_website_via_serp,
)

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

#: How many SERP candidates the domain lane may try for one record. Three: the
#: ranker's pick plus two runners-up. A bound rather than "keep going" because
#: each attempt is a guard evaluation over a candidate the ranker liked LESS
#: than the last, and the tail of a SERP is where the coincidental name
#: matches live.
_DOMAIN_MAX_ATTEMPTS = 3

#: The mutually exclusive reasons Stage 5 did not query a registry for a
#: record. ``not_called_on_this_path`` is the one that can only mean a wiring
#: defect: the retry was never reached at all, so no decision was taken.
RETRY_SKIP_NOT_CALLED = "not_called_on_this_path"
RETRY_SKIP_ALREADY_ATTEMPTED = "already_attempted"
RETRY_SKIP_ALREADY_HAS_ID = "already_has_id"
RETRY_SKIP_NO_TIER1_QUERY = "other:tier1_never_ran"
RETRY_SKIP_NO_CANONICAL = "other:no_name1"
RETRY_SKIP_NORMALIZE_KEY_EQUAL = "normalize_key_equal"


def _retry_trace_new(record_id: str | None) -> dict[str, Any]:
    """A fresh Stage 5 trace slot for one record.

    Always allocated (it is a handful of keys on a dict that already exists)
    so the emission site can distinguish "the retry ran and decided to skip"
    from "the retry was never reached" — which is precisely the wiring defect
    the trace exists to detect, and which a flag-gated allocation could not
    tell apart from tracing being off.
    """
    return {
        "record_id": record_id,
        "called": False,
        "skipped_reason": None,
        "query_original": None,
        "query_canonical": None,
        "fired": False,
        "registries_queried": [],
        "guard_rejections": [],
        "hit": None,
    }


def _retry_trace(result: Any, record_id: str | None = None) -> dict[str, Any]:
    """The record's Stage 5 trace slot, created on first use."""
    slot = result.get("_retry_trace")
    if slot is None:
        slot = _retry_trace_new(record_id or result.get("record_id"))
        result["_retry_trace"] = slot
    return slot


def _retry_trace_guards(
    trace: dict[str, Any],
    registry: str,
    res: dict[str, Any] | None,
) -> None:
    """Copy a registry client's guard rejections into the trace.

    Reads the same ``guard_rejections`` payload ``_log_registry_rejections``
    writes to the provenance log — the trace is a second projection of it, not
    a second source, so a guard named here is the guard that actually ran.
    """
    if not res or not isinstance(res, dict):
        return
    for raw in res.get("guard_rejections") or ():
        trace["guard_rejections"].append(
            {
                "registry": registry,
                "guard": raw.get("guard"),
                "candidate": raw.get("candidate_name"),
                "score": raw.get("score"),
                "threshold": raw.get("threshold"),
                "detail": raw.get("detail"),
            }
        )


# ── Department-domain probe helpers ───────────────────────────────────────────

# Generic words that aren't unit-distinguishing (every department has
# them; matching on them produces false positives).
_DEPT_GENERIC_TOKENS = {
    "department",
    "dept",
    "school",
    "institute",
    "center",
    "centre",
    "division",
    "faculty",
    "office",
    "group",
    "lab",
    "laboratory",
    "of",
    "for",
    "the",
    "and",
    "in",
    "on",
    "at",
    "to",
    "a",
    "an",
    "&",
    "research",
    "studies",
    "programme",
    "program",
}

# Subdomains that are administrative/cross-cutting, never a department
# home — pre-empt the SERP probe from latching onto them.
_GENERIC_HOST_PREFIXES = {
    "professorships",
    "inside",
    "calendar",
    "news",
    "alumni",
    "admin",
    "hr",
    "store",
    "shop",
    "give",
    "donate",
    "support",
    "events",
    "directory",
    "library",
    "libraries",
    "career",
    "careers",
    "jobs",
    "search",
    "secure",
    "my",
    "mail",
    "email",
    "wiki",
    "intranet",
    "media",
    "press",
    # Newsroom / magazine / marketing hosts an institution publishes its
    # stories on. A story about a department is not that department's home.
    "newsroom",
    "blog",
    "blogs",
    "stories",
    "story",
    "magazine",
    "today",
    "video",
    "videos",
    "podcast",
    "photos",
    "gallery",
    "giving",
    "apply",
    "admissions",
    "visit",
    "map",
    "maps",
    "about",
    "portal",
    "login",
    "auth",
    "sso",
    "help",
    "status",
    "sitemap",
    "archive",
    "archives",
    # Cross-cutting *services* an institution runs for every one of its
    # units. Each publishes a page PER department — a repository collection,
    # a catalogue entry, a library subject guide, an award citation — so the
    # page verifies and the path carries the department name, while the host
    # names the service. §5i drops most of these on its own (the host labels
    # carry no unit needle); listing them stops the probe a stage earlier,
    # before a verification fetch is spent.
    "digitalcommons",
    "scholarworks",
    "scholarcommons",
    "scholarship",
    "repository",
    "repositories",
    "commons",
    "dspace",
    "eprints",
    "catalog",
    "catalogue",
    "bulletin",
    "courses",
    "coursecatalog",
    "libguides",
    "guides",
    "libanswers",
    "facultyhonors",
    "awards",
    "profiles",
    "experts",
    "research",
    "researchguides",
    "publications",
    "scholar",
    "canvas",
    "blackboard",
    "moodle",
    "elearning",
    "online",
    "registrar",
    "bursar",
    "procurement",
    "purchasing",
    "tickets",
    "bookstore",
    "dining",
    "webmail",
    "forms",
    "docs",
    "hub",
    "connect",
    # Deliberately NOT listed, though each is a service host at some
    # institutions: `finance`, `athletics`, `sports`, `housing`, `honors`,
    # `extension`, `foundation`. Every one of them also names a real unit
    # somewhere — a business school's Department of Finance, a city's
    # Department of Housing, an Honors College, a land-grant university's
    # Cooperative Extension — and this list is a hard veto, unlike §5i, which
    # asks whether the host matches THIS record's Name 2 and so refuses them
    # only for the records they do not name.
}

# Registrable domains that are third-party platforms — never represent
# a department's web home. Used to filter no-site SERP results.
_THIRD_PARTY_DOMAINS = {
    "wikipedia.org",
    "linkedin.com",
    "facebook.com",
    "twitter.com",
    "x.com",
    "youtube.com",
    "instagram.com",
    "reddit.com",
    "researchgate.net",
    "scholar.google.com",
    "google.com",
    "amazon.com",
    "indeed.com",
    "glassdoor.com",
    "pubmed.gov",
    "ncbi.nlm.nih.gov",
    "nih.gov",
    "doi.org",
    "academia.edu",
    "github.com",
    "github.io",
    "medium.com",
    "substack.com",
    # Blogging / site builders. A unit's account on one of these carries the
    # unit's name in the SUBDOMAIN, so §5i alone would accept
    # "nationwidechildrenshospital.tumblr.com" as a hospital department's web
    # home; the registrable domain is what disqualifies it.
    "tumblr.com",
    "wordpress.com",
    "blogspot.com",
    "weebly.com",
    "wixsite.com",
    "squarespace.com",
    "webflow.io",
    "notion.site",
    "pinterest.com",
    "flickr.com",
    "vimeo.com",
    "issuu.com",
    "eventbrite.com",
    "meetup.com",
    "tiktok.com",
    "threads.net",
    # Third-party directories that profile institutions. They rank well for
    # "<department> <institution>" and their pages genuinely describe the
    # unit — but the host belongs to the directory, not the institution.
    "collegeboard.org",
    "usnews.com",
    "niche.com",
    "petersons.com",
    "ratemyprofessors.com",
    "gradschools.com",
    "unigo.com",
    "crunchbase.com",
    "zoominfo.com",
    "dnb.com",
    "bloomberg.com",
    "yelp.com",
    "mapquest.com",
    "healthgrades.com",
    "vitals.com",
    "orcid.org",
    "semanticscholar.org",
    "jstor.org",
    "arxiv.org",
    "biorxiv.org",
    "sciencedirect.com",
    "springer.com",
    "wiley.com",
    "nature.com",
    "elsevier.com",
}


def _is_third_party_host(host: str) -> bool:
    """True if *host*'s registrable domain is a known third-party
    platform (Wikipedia, LinkedIn, etc.). Such hosts should never be
    accepted as a department_domain regardless of content match."""
    parts = host.split(".")
    if len(parts) >= 2:
        last_two = ".".join(parts[-2:])
        if last_two in _THIRD_PARTY_DOMAINS:
            return True
    return False


def _host_prefix_is_generic(host: str, base: str | None = None) -> bool:
    """True when *host* is an administrative / newsroom subdomain rather
    than a department home (``news.mit.edu``, ``events.stanford.edu``).

    :func:`_score_dept_candidate` already caps such hosts at 0, but the
    stage-0 GET probe, the stage-2b path-page scan and the cross-domain
    SERP fallback accept candidates without scoring them — a story URL
    like ``news.mit.edu/2026/chemistry-…`` would otherwise verify (the
    page does discuss the department) and, once the path is dropped by
    ``canonicalise_host``, ship as ``https://news.mit.edu``. This is the
    one guard all four acceptance paths share.

    Only a *subdomain* label is judged: with *base* known the base is
    stripped first, otherwise a host is treated as a subdomain only when
    it carries more than two labels, so a registrable domain that happens
    to be named ``press.org`` is left alone.
    """
    host = (host or "").strip().lower().rstrip(".")
    if host.startswith("www."):
        host = host[4:]
    base = (base or "").strip().lower().rstrip(".")
    if base and host.endswith("." + base):
        prefix = host[: -len("." + base)]
    elif host.count(".") >= 2:
        prefix = host.split(".", 1)[0]
    else:
        return False  # bare registrable domain — no prefix
    first_seg = prefix.split(".", 1)[0]
    return first_seg in _GENERIC_HOST_PREFIXES


# §5b: path segments that are non-department content (news, events, archived
# stories, calendars). A candidate whose path contains one of these is not a
# department landing page. Mirrors _GENERIC_HOST_PREFIXES but for the path.
_GENERIC_PATH_SEGMENTS = {
    "news",
    "news-events",
    "events",
    "event",
    "story",
    "stories",
    "article",
    "articles",
    "blog",
    "calendar",
    "archive",
    "colloquium",
    "seminar",
    "admin",
    "hr",
    "library",
    "libraries",
    "careers",
    "career",
    "directory",
    "media",
    "press",
}
# §5c: sub-pages of a department (penalised, not rejected — the landing page is
# preferred over "…/chemistry/undergrad/").
_SUBPAGE_PATH_SEGMENTS = {
    "undergrad",
    "undergraduate",
    "graduate",
    "grad",
    "people",
    "faculty",
    "staff",
    "contact",
    "admissions",
    "apply",
    "courses",
    "alumni",
    "giving",
}
_YEAR_SEG_RE = re.compile(r"^\d{4}$")


def _path_is_generic(path: str) -> bool:
    """True when any path segment is non-department content (§5b)."""
    return any(seg.lower() in _GENERIC_PATH_SEGMENTS for seg in (path or "").split("/") if seg)


def _path_canonicality_penalty(path: str) -> int:
    """§5c: a penalty (≥0) for deep / dated / sub-page paths, so a department
    landing page outranks an archived or sub-section page at the same host."""
    segs = [s for s in (path or "").split("/") if s]
    penalty = max(0, len(segs) - 1)  # prefer shallower
    if any(_YEAR_SEG_RE.match(s) for s in segs):  # dated / archive content
        penalty += 5
    if any(s.lower() in _SUBPAGE_PATH_SEGMENTS for s in segs):
        penalty += 3
    return penalty


_TOKEN_RE = re.compile(r"[A-Za-z]{3,}")


def _significant_dept_tokens(text: str) -> set[str]:
    """Pull unit-distinguishing tokens from *text* (cleaned name2).

    Lowercased alpha words ≥3 chars, minus generic descriptors. The
    result is what we expect to see in a real department URL.
    """
    return {
        t.lower() for t in _TOKEN_RE.findall(text or "") if t.lower() not in _DEPT_GENERIC_TOKENS
    }


def _seg_matches_needle(seg: str, needle: str) -> bool:
    """Match a host segment against a dept token/acronym, allowing the
    common abbreviation case where the subdomain is a prefix of the token
    ("chem" ← "chemistry", "phys" ← "physics") or vice versa.
    """
    seg = (seg or "").lower()
    needle = (needle or "").lower()
    if not seg or not needle:
        return False
    if needle in seg:  # substring (e.g. "cs" in "csail")
        return True
    # Shared leading prefix of ≥3 chars — abbreviation either direction.
    return min(len(seg), len(needle)) >= 3 and (needle.startswith(seg) or seg.startswith(needle))


def _score_dept_candidate(
    host: str,
    base: str,
    path: str,
    title: str,
    tokens: set[str],
    acronym: str | None,
) -> int:
    """Score a candidate URL host/path/title against the dept tokens
    and acronym.

    Strict rule: the host prefix MUST contain a significant token or
    the acronym (substring match) for any positive score. Path / title
    matches alone aren't enough — that's how parent hosts like
    ``fas.harvard.edu`` (FAS) or ``krieger.jhu.edu`` (umbrella school)
    were sneaking in.

    +3 host_prefix substring-contains a token/acronym
    +1 path substring-contains a token/acronym
    +1 title substring-contains a token/acronym
    0  generic admin host (blocklist) — capped regardless of signals
    0  host prefix doesn't contain anything → not a department host
    """
    needles: set[str] = set(tokens)
    if acronym and len(acronym) >= 2:
        needles.add(acronym.lower())
    if not needles:
        return 0

    host_prefix = host
    if host.endswith("." + base):
        host_prefix = host[: -len("." + base)]
    first_seg = host_prefix.split(".", 1)[0]
    if first_seg in _GENERIC_HOST_PREFIXES:
        return 0

    # The first host segment must match a token/acronym — allowing the
    # abbreviation case ("chem" ← "chemistry") so departments that use a
    # shortened subdomain are not rejected.
    if not any(_seg_matches_needle(first_seg, n) for n in needles):
        return 0

    score = 3
    path_lower = (path or "").lower()
    title_lower = (title or "").lower()
    # §5b/§5c: only reward a path match on a real department path — a generic
    # (news/events) path earns no bonus and a deep/dated path is penalised.
    if any(n in path_lower for n in needles) and not _path_is_generic(path):
        score += 1
        score -= min(2, _path_canonicality_penalty(path))
    if any(n in title_lower for n in needles):
        score += 1
    return score


def _label_matches_needle(label: str, needle: str) -> bool:
    """`_seg_matches_needle`, tightened for a *host label*.

    A 2–3 character needle is an acronym, and `_seg_matches_needle` accepts it
    anywhere inside the label — which is right for an acronym-shaped label
    (`cs` in `csail`, `sm` in `csm`) and wrong for a long one: "gh" (Global
    Health) is inside "brigham" and "ear" (Eye and Ear) is inside "research".
    Against a label longer than an acronym, a short needle has to lead it.
    """
    if len(needle) < 4 and len(label) > 6:
        return label.startswith(needle)
    return _seg_matches_needle(label, needle)


def _dept_needles(name2: str | None) -> set[str]:
    """The unit-naming needles for *name2* — significant tokens plus the
    acronym, the same derivation the probe stages run on their own input.

    Factored out so :func:`_host_names_the_unit` judges a host against exactly
    what the probe was looking for, from `finalise` as well as from inside the
    probe. The acronym is added in both its raw and its letters-only form:
    `derive_acronym` keeps an ampersand ("Science & Mathematics" → "S&M"), and
    a host spells the same acronym without it (`csm.rowan.edu`).
    """
    name2 = (name2 or "").strip()
    if not name2:
        return set()
    core = extract_dept_core(name2) or name2
    cleaned = clean_name2_phrase(core) or core
    needles = _significant_dept_tokens(cleaned)
    acronym = derive_acronym(cleaned)
    if acronym and len(acronym) >= 2:
        needles.add(acronym.lower())
        letters = re.sub(r"[^a-z]", "", acronym.lower())
        if len(letters) >= 2:
            needles.add(letters)
    return needles


def _host_names_the_unit(
    host: str,
    org_domain: str | None,
    needles: set[str],
) -> bool:
    """§5i — True when *host* itself names the unit.

    ``department_domain`` ships as a bare host: `canonicalise_host` drops the
    path, so the host is the whole of what the column says. A host earns the
    column only by carrying a unit needle in a label of its own —

    * a label below the registrable domain (`chem.ufl.edu`,
      `heb.fas.harvard.edu`, `chemistry.gc.cuny.edu`); or
    * the registrable label itself, but only when that registrable domain is
      NOT the organisation's — a unit with its own domain names itself there
      (`hbs.edu`), while a parent brand's homepage does not
      (`massgeneralbrigham.org` for a Brigham and Women's department).

    This is the host test `_score_dept_candidate` already applies for the
    scored stages (1 and 2), stated at the emit point so the stages that
    accept a candidate *without* scoring it (2b, 3) cannot ship a host the
    scored stages would have refused. Those stages accept on evidence that
    does not survive into the column — the department in a URL *path*, or on
    the page body — which is how a repository (`digitalcommons.usf.edu`), a
    course catalogue (`catalog.smu.edu`), a library guide
    (`libguides.csun.edu`), an awards page (`facultyhonors.umich.edu`) and a
    third-party directory (`bigfuture.collegeboard.org`) all came to be
    shipped as department domains: each hosts a real page about the unit,
    and none of them is the unit.
    """
    host = (host or "").strip().lower().rstrip(".")
    if host.startswith("www."):
        host = host[4:]
    if not host or not needles:
        return False
    registrable = (extract_domain(f"https://{host}") or "").strip().lower()
    if registrable and (host == registrable or host.endswith("." + registrable)):
        prefix = host[: -len(registrable)].rstrip(".")
    else:  # unparseable suffix — judge every label
        registrable, prefix = "", host
    labels = [seg for seg in prefix.split(".") if seg]
    if registrable and registrable != (org_domain or "").strip().lower():
        labels.append(registrable.split(".")[0])
    # A compound label is matched whole and by its parts: "rad-onc" names
    # Radiation Oncology through "rad", "science-math" names Science and
    # Mathematics through either half. `_seg_matches_needle` compares whole
    # strings, so the parts have to be offered to it separately.
    for label in list(labels):
        labels.extend(part for part in re.split(r"[-_]+", label) if part)
    return any(_label_matches_needle(label, n) for label in labels for n in needles)


def _dept_host_is_admissible(
    host: str,
    org_domain: str | None,
    base: str | None,
    needles: set[str],
) -> bool:
    """The one admissibility test every probe stage and the emit point share:
    not a third-party platform (§5g), not a cross-cutting service or newsroom
    host (§5g), and naming the unit itself (§5i)."""
    if not host:
        return False
    if _is_third_party_host(host):
        return False
    if _host_prefix_is_generic(host, base):
        return False
    return _host_names_the_unit(host, org_domain, needles)


# ── Result helpers ────────────────────────────────────────────────────────────


def _init_result(record: EnrichmentRecord) -> EnrichedRecord:
    """Create a blank result record with originals populated.

    The six Phase 1 scoped fields (``name1_enriched``, ``name2_enriched``,
    ``domain``, ``record_type``, ``ror_id``, ``lei_id``) are seeded empty and
    are write-locked from here on: the only way any of them takes a value is
    ``result.write(field, value, evidence)``. Seeding is not writing — an empty
    field asserts nothing and so has nothing to attribute.
    """
    # Map the legacy single 'street' input into street1 if street1 is blank.
    street1_original = record.street1 or record.street
    return EnrichedRecord.initialise(
        {
            "record_id": record.record_id,
            # SAP master-data columns carried through verbatim (not enriched).
            "ecc_customer_number": record.ecc_customer_number,
            "central_deletion_flag": record.central_deletion_flag,
            "comments": record.comments,
            "account_group": record.account_group,
            "company_code": record.company_code,
            "sales_organization": record.sales_organization,
            "distribution_channel": record.distribution_channel,
            "division": record.division,
            "country_region_key": record.country_region_key,
            "postal_code": record.postal_code,
            "city": record.city,
            "region": record.region,
            "language_key": record.language_key,
            "reconciliation_acct": record.reconciliation_acct,
            "tax_jurisdiction": record.tax_jurisdiction,
            "central_delivery_block": record.central_delivery_block,
            "delivery_priority": record.delivery_priority,
            "shipping_conditions": record.shipping_conditions,
            "delivering_plant": record.delivering_plant,
            "created_on": record.created_on,
            "created_by": record.created_by,
            "vat_registration_no": record.vat_registration_no,
            "terms_of_payment": record.terms_of_payment_contact,
            **{f"{slot}_original": getattr(record, slot, None) for slot in NAME_SLOTS},
            **{f"{slot}_enriched": None for slot in NAME_SLOTS},
            **{f"{slot}_changed": False for slot in NAME_SLOTS},
            # Both derived in finalise(), from enriched values only. The input's
            # own Search Term 1/2 are deliberately not carried here: they are
            # pre-enrichment customer text and must not survive into the output
            # of a record whose names we just corrected.
            "search_term_1": None,
            "search_term_2": None,
            "department_domain": None,
            # Internal carrier — populated when ROR returns an acronym variant.
            # Stripped out in finalise() so it doesn't leak into the response.
            "_ror_acronym": None,
            "care_of_original": record.care_of,
            "care_of_enriched": None,
            "care_of_changed": False,
            "contact_original": record.contact,
            "contact_enriched": None,
            "contact_changed": False,
            "email_original": record.email,
            "email_enriched": None,
            "email_changed": False,
            "street1_original": street1_original,
            "street1_changed": False,
            # Passed through verbatim — enrichment never alters the house number.
            "house_number": record.house_number,
            "street2_original": record.street2,
            "street2_changed": False,
            "street3_original": record.street3,
            "street3_changed": False,
            "street4_original": record.street4,
            "street4_changed": False,
            "street5_original": record.street5,
            "street5_changed": False,
            # Address Stage 1 outputs — populated by _run_address_stage.
            "street_cleaned": None,
            "street_2_cleaned": None,
            "street_3_cleaned": None,
            "street_4_cleaned": None,
            "street_5_cleaned": None,
            "suite": None,
            "building": None,
            "floor": None,
            "room": None,
            "unit": None,
            "mail_stop": None,
            "po_box_extracted": None,
            "unloading_point": None,
            "mail_code": None,
            "unclear_address_info": None,
            "address_issues": [],
            "record_type": "unknown",
            # Provisional type. Drives branch selection and tier gating during the
            # run; internal only, never serialised. The final `record_type` is
            # decided once in finalise() by enrichment.names.classifier — see the module
            # docstring there for why the two cannot be the same value.
            "routing_type": "unknown",
            "tier_used": 1,
            "tier2_mode": None,
            "confidence": "none",
            "source": "none",
            "ror_id": None,
            "lei_id": None,
            "source_url": None,
            "domain": None,
            "website_url": None,
            "contact_used": False,
            "name2_match_result": "not_applicable",
            "use_cases_triggered": [],
            # Written once, by enrichment.output.flags.compute_flags, at the end of
            # finalise. No tier touches them; tiers leave `_ev_*` evidence behind
            # and finalisation decides what it means.
            "flag_for_review": False,
            "flag_codes": [],
            "flagged_fields": [],
            "flag_reason": None,
            "enrichment_status": "failed",
            "duration_ms": 0,
            "error": None,
        }
    )


def _record_domain_hint(result: dict[str, Any], record: Any = None) -> str | None:
    """The domain the RECORD itself already carries, for Fix C(3).

    One of the two signals allowed to corroborate a collision-prone registry
    name match. Two places it can come from, in order of how much they claim:
    a domain the pipeline has already accepted through the ownership guard,
    and the host of an email address the record supplied. An email host is
    weak evidence of a website but strong evidence of *which organisation this
    record is about*, which is the only question being asked here.
    """
    accepted = (result.get("domain") or "").strip()
    if accepted:
        return accepted
    # The FIRST address: the column can hold more than one (a record stating
    # two invoice addresses keeps both — see `PreprocessResult.add_email`),
    # and `rsplit("@")` over the whole string answers with the last one.
    email = first_email(
        result.get("email_enriched")
        or result.get("email_original")
        or getattr(record, "email", None),
    )
    if not email:
        return None
    host = email.rsplit("@", 1)[-1].strip().lower().rstrip(".")
    return host or None


def _preferred_registry_variant(
    incumbent: str | None,
    display: str,
    variants: Sequence[str] | None,
) -> str:
    """Which of the registry's own names to write — display, or the one the
    record already states.

    A registry publishes several names for one organisation and nominates one
    of them for display. ROR's nomination is a *keyspace* decision, not a
    branding one — it is the string ROR disambiguates its own records by, and
    it is frequently the historical form: ror.org/054962n91 displays "Siemens
    Healthcare (United States)" and carries "Siemens Healthineers", the name
    the company has traded under since 2016, as an alias. A record that says
    "Siemens Healthineers" is not an abbreviation ROR is correcting; it is the
    same organisation named by a name ROR itself publishes, and rewriting it to
    the display form churns a correct value into a stale one.

    So: when *incumbent* matches one of *variants* verbatim (case, punctuation
    and legal form forgiven — :func:`names_match_verbatim`), that variant is
    written instead of *display*. The variant, not the incumbent: the string
    still comes from the registry, so it keeps the registry's spelling and
    casing rather than SAP's shouted input, and the field stays registry-owned
    exactly as before.

    Everything else is unchanged. A name the registry does NOT publish — "Mayo
    Clinic FLA" against ror.org/03zzw1w08 — matches no variant, and the display
    name wins, which is the whole point of the registry name write.

    An ACRONYM variant is never preferred (:func:`_variant_is_acronym`). ROR
    lists "MIT" among the names of ror.org/042nb2s44, so a record saying "MIT"
    matched it verbatim and shipped "MIT" — registry-owned, and so skipped by
    the expansion pass in :func:`finalise` too. An acronym is not a name the
    organisation trades under in the Siemens Healthineers sense; it is the
    abbreviation the registry write exists to spell out.
    """
    if not (incumbent and incumbent.strip()):
        return display
    for variant in variants or ():
        if not (variant and variant.strip()):
            continue
        if _variant_is_acronym(variant, display):
            continue
        if names_match_verbatim(incumbent, variant):
            return variant.strip()
    return display


def _acronym_token(token: str) -> str | None:
    """*token*'s letters when it is written as an acronym ("MIT", "U.C."),
    else None. Registry spelling only: a registry writes words in mixed case,
    so an all-caps token in one of its names is an acronym, not SAP shouting."""
    letters = token.strip(".,;:()").replace(".", "")
    if letters.isalpha() and letters.isupper() and 2 <= len(letters) <= 6:
        return letters
    return None


def _variant_is_acronym(variant: str, display: str) -> bool:
    """Whether registry *variant* abbreviates the organisation rather than
    naming it — an acronym the display name should be written out in place of.

    Two shapes:

    * the whole variant is one acronym ("MIT", "UCSF", "NBS"). Initials are not
      checked: a registry's historical acronym ("NBS" for NIST) spells nothing
      in the current display name and is still an abbreviation;
    * a variant that LEADS WITH or contains an acronym spelling the display
      name out ("UC San Diego", "NIWC Pacific") — the same resolver
      :func:`_registry_unit_acronym` uses. "Siemens Healthineers USA" is not
      one: "USA" spells nothing in "Siemens Healthcare", so that variant is
      still a name the record may keep.

    The display name itself is never an acronym variant — when the registry
    displays "IBM", "IBM" is the name. A false positive here costs little: the
    variant is merely not preferred, and the display name ships, which is the
    Fix 4 default.
    """
    from enrichment.names.name_identity import _tokens, acronym_expansion

    if variant.strip().lower() == display.strip().lower():
        return False
    parts = variant.split()
    # A registry that publishes in capitals ("BAYER AG") says nothing with its
    # case, so a lone capitalised token there needs the spelling check too.
    shouting = display.upper() == display
    if len(parts) == 1 and not shouting:
        return _acronym_token(parts[0]) is not None
    target = _tokens(display)
    for part in parts:
        letters = _acronym_token(part)
        if not letters:
            continue
        if acronym_matches_name(letters, display) or any(
            acronym_expansion(letters.lower(), target, i) >= 2 for i in range(len(target))
        ):
            return True
    return False


def _canonical_short_circuit_enriched(
    result: dict[str, Any],
    record: Any,
) -> bool:
    """Did Tier 2 canonicalisation actually establish a department name?

    The `llm_canonical` / `passthrough` fork of the canonical short-circuit,
    lifted out of :meth:`Orchestrator._return_canonical_short_circuit` so the
    step-16 gate can ask the question BEFORE deciding whether to stop. Two
    readers, one definition: a gate that decided "this would be a passthrough"
    by any other test could disagree with the branch that then labels it.
    """
    return any(
        result.get(f"{f}_enriched") and result.get(f"{f}_enriched") != getattr(record, f)
        for f in DEPT_SLOTS
    )


def _match_was_exact(
    result: dict[str, Any],
    registry: str | None,
    match_tier: str | None,
) -> bool:
    """Whether the registry match rested on the record's own wording.

    Prefers the tier the registry client computed for THIS match, passed in by
    the caller that has the response in hand. The locality-derived fallback
    below is only reachable when no tier was supplied — and it cannot be the
    primary source, because the locality verdict is recorded AFTER the name is
    written, so at write time it is not there yet. That ordering is what let a
    fuzzy ROR match write "Economic Policy Institute" unchecked.
    """
    from enrichment.registries.registry_match import is_exact_tier

    if match_tier:
        return bool(is_exact_tier(match_tier))
    return _registry_match_was_exact(result, registry)


def _registry_match_was_exact(
    result: dict[str, Any],
    registry: str | None,
) -> bool:
    """True when the record stated the registry's name verbatim.

    §2 withholds a FUZZY registry accept from a record with no usable country
    — without one there is nothing to check a same-named entity in another
    jurisdiction against. An exact name match needs no such check, and the
    tier that decides it is the registry client's own
    (:func:`enrichment.registries.registry_match.name_match_tier`), recorded on the
    result. Absent that record the match is treated as exact: this gate exists
    to stop an unverifiable FUZZY adoption, and refusing a match whose tier
    was never recorded would withhold names the pipeline has always written.
    """
    from enrichment.registries.registry_match import is_exact_tier

    for key, name in (
        ("_src_locality_gleif", "GLEIF"),
        ("_src_locality_ror", "ROR"),
    ):
        if registry and name.lower() != str(registry).lower():
            continue
        info = result.get(key)
        if isinstance(info, dict) and info.get("tier"):
            return bool(is_exact_tier(info.get("tier")))
    return True


def _settings_for(result: dict[str, Any]) -> Any:
    """The batch Settings, stashed on the result by the orchestrator.

    `_write_registry_name` is a module function with no orchestrator in hand,
    and the gate needs to know which acceptance policy is in force. Returns
    None when absent, which the gate reads as the default (authoritative).
    """
    return result.get("_settings")


def _dept_domain_from_registry(
    result: dict[str, Any],
    slot: str,
    proposal: Any,
) -> None:
    """Take the department's own domain from the registry that identified it.

    A unit re-verified as its own registered body comes with the website that
    body publishes, and that IS the department domain — the thing the
    site-restricted probe is trying to discover and frequently cannot reach.
    ROR states `niwcpacific.navy.mil` for the Naval Information Warfare Center
    Pacific; the probe issues one SERP call against `navy.mil`, finds nothing,
    and the column ships empty while the answer sits in the response the lane
    already fetched.

    It also settles `search_term_2` as a side effect, because that chain reads
    a subdomain acronym before it falls back to slicing the unit's name — which
    is what produced "NAVAL INFORMATION" instead of "NIWC".

    Name 2 only, and never over a host the probe already verified:
    `department_domain` is one column and names the unit the record is about.
    """
    if slot != "name2" or not getattr(proposal, "website", None):
        return
    if result.get("department_domain"):
        return
    host = canonicalise_host(proposal.website)
    if not host or host == result.get("domain"):
        return
    acronym = _registry_unit_acronym(
        getattr(proposal, "value", None),
        getattr(proposal, "variants", None),
    )
    if acronym and not result.get("_dept_acronym"):
        result["_dept_acronym"] = acronym

    result["department_domain"] = host
    logger.info(
        {
            "record_id": result.get("record_id"),
            "step": "dept_domain_from_registry",
            "field": slot,
            "registry": getattr(proposal, "registry", None),
            "host": host,
        }
    )


def _registry_unit_acronym(
    official_name: str | None,
    variants: Any,
) -> str | None:
    """The unit's acronym, taken from the names its registry publishes.

    ROR lists every name it holds for an entity. For the Naval Information
    Warfare Center Pacific that is "NIWC Pacific", "SPAWAR", "SSC Pacific" and
    the full form — and only the first is an acronym OF THE CURRENT NAME. The
    others are former identities, and shipping one as this record's handle
    would send a reviewer to the wrong organisation.

    So a variant qualifies only when its leading token spells the official
    name out: N-I-W-C over "Naval Information Warfare Center". That is the
    same acronym resolver the identity verdict uses, asked here for a
    different purpose.
    """
    from enrichment.names.name_identity import _tokens, acronym_expansion

    if not official_name or not variants:
        return None
    target = _tokens(official_name)
    if not target:
        return None
    best: str | None = None
    for variant in variants:
        head = str(variant or "").split()
        if not head:
            continue
        token = head[0].strip(".,")
        if not (token.isupper() and 2 <= len(token) <= 6 and token.isalpha()):
            continue
        if not any(acronym_expansion(token.lower(), target, i) >= 2 for i in range(len(target))):
            continue
        if best is None or len(token) < len(best):
            best = token
    return best


def _write_registry_name(
    result: dict[str, Any],
    field: str,
    value: str | None,
    registry: str,
    *,
    identifier: str | None = None,
    score: float | None = None,
    scale: str | None = None,
    rule_id: str | None = None,
    incumbent: str | None = None,
    variants: Sequence[str] | None = None,
    model_proposed: bool = False,
    match_tier: str | None = None,
) -> bool:
    """Write a registry's official name into an output name field and record
    that the field is registry-owned.

    ``incumbent`` is the name the record already states for this field and
    ``variants`` every name the registry publishes for the matched entity;
    when the two meet, :func:`_preferred_registry_variant` keeps the form the
    record stated. Callers that pass neither get the display name, unchanged.

    A verified match — one that has already passed ROR's country and
    distinctive-token guards, or GLEIF's ``token_sort_ratio`` guard — is
    authoritative for the name as well as for the identifier. There is no
    second threshold: if the match was good enough to attach ``ror_id`` /
    ``lei_id``, it is good enough to attach the name. Holding a verified
    registry identifier while displaying the abbreviated SAP input ("Mayo
    Clinic FLA" against ror.org/03zzw1w08) is never correct.

    ``_registry_name_fields`` is transient (dropped in :func:`finalise`) and
    tells the abbreviation-expansion pass there to leave this value alone —
    a registry name is the authority on its own spelling and must not be
    re-processed.
    """
    if not (value and value.strip()):
        return False
    value = _preferred_registry_variant(incumbent, value.strip(), variants)

    # §2 — the same gate an LLM candidate passes. A registry name used to
    # reach the column on the strength of the match alone: "if the match was
    # good enough to attach `ror_id`, it is good enough to attach the name".
    # That holds for the identity question and not for the country one, which
    # the match never asked in the record's terms — which is how a
    # UK-registered Dow entity (LEI 549300REWQ7P00QFXU51) came to ship
    # `gleif:verified` onto a Midland, Michigan record. The identifier is a
    # separate decision and is left alone; this refuses only the NAME, and
    # says so where a reviewer can see it.
    incumbent_value = (
        _stated_name(result, "name1") if field == "name1" else _comparison_incumbent(result, field)
    )
    decision = name_gate.evaluate(
        result,
        field,
        value,
        incumbent=incumbent_value,
        street=result.get("street1_original"),
        country=result.get("country_region_key") or result.get("country"),
        registry=registry,
        from_registry=True,
        exact_name_match=_registry_match_was_exact(result, registry),
        # Two routes need the identity question asked, and one does not.
        #
        # NOT asked: an EXACT registry match, or a pointer followed to an id.
        # There the entity was identified by something other than a name
        # similarity — the record stated the registry's own name, or a QID led
        # to it — and re-litigating that suppresses correct registry names
        # (ROR's "Mayo Clinic in Florida" against a record saying
        # "Jacksonville"), which is the defect Fix 4 removed.
        #
        # Asked: a query the MODEL worded, and — this is the case the gate was
        # missing — any FUZZY match. A fuzzy match IS a name-similarity guess,
        # so checking it with a name comparator re-does nothing; it does the
        # check for the first time. ROR's query fallback returned "Economic
        # Policy Institute" at score 1.00 for "Infineon Technologies EPI Svcs"
        # — it had latched onto "EPI" — and the record shipped a Washington
        # think tank as `ror:verified` for a Long Beach semiconductor site,
        # its own `infineon.com` e-mail sitting two columns away.
        check_identity=(model_proposed or not _match_was_exact(result, registry, match_tier)),
        settings=_settings_for(result),
    )
    if not decision.allow:
        result.setdefault("_ev_name_suggestion", {})[field] = decision.suggestion or value
        _note_suggestion(
            result,
            field=field,
            value=decision.suggestion or value,
            lane=registry.lower(),
            reason=str(decision.reason or "refused"),
        )
        # The refusal is about the CANDIDATE, not about the column. A field
        # left empty here would be a worse outcome than the one being
        # prevented — the record would ship with no name at all — so the
        # value the record supplied stands, attributed to the input that
        # produced it.
        if not result.get(f"{field}_enriched") and incumbent_value:
            _write(
                result,
                f"{field}_enriched",
                str(incumbent_value).strip(),
                deterministic_evidence(
                    "name-gate:registry-refused-input-kept",
                    producer="input",
                    tier=1,
                    evidence_ref={
                        "registry": registry,
                        "refused": value,
                        "reason": decision.reason,
                    },
                ),
            )
        if decision.reason in (
            name_gate.REASON_COUNTRY_CONFLICT,
            name_gate.REASON_DIFFERENT_ENTITY,
        ):
            # Scoped to the field whose value was refused, per §2 — a country
            # contradiction blocks the name write; city and state differences
            # stay advisory and are reported by `registry-location-mismatch`.
            # A `different` verdict is recorded here too, because the caller
            # has to know: the identifier it is about to attach names the
            # entity whose NAME was just refused, and shipping one without the
            # other leaves a record pointing at an organisation it is not.
            result.setdefault("_ev_registry_name_refused", set()).add(field)
        logger.info(
            {
                "record_id": result.get("record_id"),
                "step": "registry_name_write_refused",
                "field": field,
                "registry": registry,
                "reason": decision.reason,
                "value": value,
            }
        )
        return False
    # ``identifier`` is the evidence_ref — the registry id a reviewer opens to
    # check the name. A registry-supplied name is exact by definition: the
    # scored comparison happened upstream, at the match, and its score is
    # recorded on the identifier's own event rather than re-asserted here.
    _write(
        result,
        f"{field}_enriched",
        value.strip(),
        registry_evidence(
            registry.lower(),
            identifier,
            score=score,
            scale=scale,
            rule_id=rule_id or f"registry-name:{registry.lower()}",
        ),
    )
    result.setdefault("_registry_name_fields", set()).add(field)
    accepted = True
    counts = result.get("_name_counts")
    if counts is not None and result.get("_ev_name_verdict", {}).get(field):
        # A field a model had already written, now carrying a registry's name
        # and provenance: the re-verification ran as an UPGRADE, which is what
        # §1f requires of it — never as a veto.
        counts["registry_upgraded"] += 1
    # The gate's verdict on THIS write, recorded the way the LLM paths record
    # theirs. It was read here (two lines up) and never written, so a registry
    # name the gate could only call `undecidable` — "VAMC MIAMI VISN 8" ->
    # "Miami VA Healthcare System", where the record's own codes appear
    # nowhere in the registry's spelling — reached the column carrying no
    # verdict at all, and `compute_flags` had nothing to raise on. Set after
    # the counter above, which asks whether a verdict was ALREADY there: it
    # distinguishes a registry upgrade of a model's write from a first write,
    # and setting this first would make every registry write look like an
    # upgrade.
    result.setdefault("_ev_name_verdict", {})[field] = decision.verdict
    logger.info(
        {
            "record_id": result.get("record_id"),
            "step": "registry_name_write",
            "field": field,
            "registry": registry,
            "value": value.strip(),
            "verdict": decision.verdict,
        }
    )
    return accepted


#: Which producer means which origin, for `_slot_origin`. Read off the
#: evidence the write already carries, so the origin cannot disagree with the
#: provenance log — the two are derived from one fact.
_ORIGIN_BY_PRODUCER: dict[str, str] = {
    "ror": dept_block.ORIGIN_REGISTRY,
    "gleif": dept_block.ORIGIN_REGISTRY,
    "wikidata": dept_block.ORIGIN_REGISTRY,
    "grounded": dept_block.ORIGIN_GROUNDED,
    "input": dept_block.ORIGIN_INPUT,
    "batch_consensus": dept_block.ORIGIN_INPUT,
}


def _origin_for(evidence: Evidence) -> str | None:
    """The `dept_block` origin this write establishes, or None to leave it.

    None for a TRANSFORM: casing, abbreviation expansion and the packing rules
    reshape or relocate a value, they do not produce one, and the origin
    follows the VALUE. A transform that moves a value between slots moves its
    origin with it explicitly (see the dedup/pack and unit-ordering passes);
    one that restyles a value in place leaves the origin alone.
    """
    if evidence.kind == "transform":
        return None
    chain = tuple(evidence.producer_chain or ())
    for producer in reversed(chain):
        if producer in _ORIGIN_BY_PRODUCER:
            return _ORIGIN_BY_PRODUCER[producer]
        if producer.startswith("llm"):
            return dept_block.ORIGIN_LLM
    rule = str(evidence.rule_id or "")
    if rule.startswith("grounded:"):
        return dept_block.ORIGIN_GROUNDED
    if rule.startswith("preprocess:"):
        # The three preprocess origins are distinguished by the slot markers
        # preprocess itself records; `_slot_origin_from_preprocess` resolves
        # them. A bare `preprocess:` write that reaches here without one is a
        # value the record supplied and preprocessing rewrote in place.
        return dept_block.ORIGIN_INPUT
    return dept_block.ORIGIN_INPUT


#: A SUGGESTION is a name that survived an identity comparison and was refused
#: on authority — never a dissimilarity, shape, or evidence-absence refusal.
#:
#: That definition is the whole filter. `not_exact` is dissimilarity: the
#: registry itself could not match the name, so it is not a candidate anyone
#: compared. `address_like` is shape: the value is not a name at all.
#: `not_in_evidence` is evidence-absence: nothing read it anywhere. None of
#: the three tells a steward what this record should be called; only a
#: proposal that passed the comparison and lost to a policy does.
_IDENTITY_REFUSALS: frozenset[str] = frozenset(
    {
        # The gate's verdict on two names it compared, on any lane. Also the
        # `undecidable`-not-written case: that branch carries this same reason.
        name_gate.REASON_DIFFERENT_ENTITY,
        # The grounded lane's own comparison, before the gate sees it.
        "identity_not_preserved",
        # A registry match that disagreed with the record on BOTH its name and its
        # region — see `_refuse_region_contradicted_registry_match`.
        "registry_region_mismatch",
        # A registry match written into a DEPARTMENT slot that nothing tied to the
        # record — see `_dept_registry_match_anchored`.
        "registry_unanchored",
        # The Sol resolver: a name the record call found and the checks held back.
        # Whatever the reason, the reviewer is shown what was found.
        "sol_cited_page_did_not_load",
        "sol_name_not_on_cited_page",
        "sol_refused_address_like",
    }
)

#: Lane precedence. Refusal strength is COMPARISON strength, not source
#: prestige: the grounded lane refused a name it had read and compared against
#: evidence, a model refused one it had recalled and compared, and a registry
#: refusal is dominated by fuzzy near-misses its own scorer produced. The
#: strongest comparison goes first, which is the reverse of how authoritative
#: the three sources are for WRITING a value.
_SUGGESTION_RANK: dict[str, int] = {
    "grounded": 0,
    "page": 0,
    "llm": 1,
    "ror": 2,
    "gleif": 2,
    "wikidata": 2,
}


#: A registry match refused because it disagreed with the record TWICE.
REASON_REGISTRY_REGION_MISMATCH = "registry_region_mismatch"


#: Inputs the record carries BECAUSE a registry matched. Cleared when the
#: match is withdrawn so `_classify_record` — which runs later in `finalise`
#: and is the only writer of `record_type` — re-derives from what is left, as
#: if the match had never happened. Existing machinery, not a second opinion.
_REGISTRY_DERIVED_INPUTS: tuple[str, ...] = (
    "_ror_is_research",
    "_gleif_category",
    "_gleif_legal_form_id",
    "_gleif_legal_form_other",
)


def _event_cites_registry(event: Any, registry: str, identifier: Any) -> bool:
    """True when this write rests on the registry match being withdrawn.

    Read from the event, never from a hand-written list of fields: a list goes
    stale the first time a lane learns to write something new, and the whole
    point of the log is that it already knows. Three ways a write says it came
    from the match — the producer, the identifier quoted in the reference, and
    the ownership guard's own `verified_by: registry`.
    """
    if registry in tuple(event.producer_chain or ()):
        return True
    ref = event.evidence_ref if isinstance(event.evidence_ref, dict) else {}
    if identifier and ref.get("registry_id") == identifier:
        return True
    return ref.get("verified_by") == "registry"


def _withdraw_registry_dependents(
    result: Any,
    registry: str,
    identifiers: list[Any],
) -> list[dict[str, Any]]:
    """Take down every field whose provenance cites the withdrawn match.

    A withdrawal that stops at the identifier leaves the record asserting the
    match's consequences on the authority of a match it no longer has.
    13104777 shipped `domain = aws.org` at **`ror:verified`** after its ROR id
    was withdrawn — American Welding Society's site, on a Fullerton CA record,
    with provenance naming a registry match that had been deleted — and
    `record_type = research_institution` decided by `classifier:ror` from the
    same match's research flag.

    A field is only removed where the log holds NOTHING ELSE for it. Where an
    independent write survives — a domain the web lane found on its own — the
    field re-derives at that witness's confidence rather than being blanked,
    because that evidence was never the registry's to take away.
    """
    log = getattr(result, "provenance", None)
    if isinstance(log, list):
        log = log_from_dicts(log)
    if log is None:
        return []
    moved: list[dict[str, Any]] = []
    for field in SCOPED_FIELDS:
        if field in ("ror_id", "lei_id", "name1_enriched"):
            continue  # the identifier itself, and the name, are handled above
        event = log.attributing_event(field)
        if event is None or not any(_event_cites_registry(event, registry, i) for i in identifiers):
            continue
        _label = FIELD_LABELS.get(field, field)
        witness = next(
            (
                e
                for e in reversed(log.events)
                if e.field == _label
                and e.new_value
                and not any(_event_cites_registry(e, registry, i) for i in identifiers)
            ),
            None,
        )
        if witness is not None:
            _write(
                result,
                field,
                witness.new_value,
                Evidence(
                    producer_chain=tuple(witness.producer_chain or ()),
                    tier=witness.tier,
                    confidence_scale=witness.confidence_scale,
                    confidence_value=witness.confidence_value,
                    evidence_ref=witness.evidence_ref,
                    rule_id=witness.rule_id,
                ),
            )
        else:
            _write(
                result,
                field,
                None,
                Evidence(
                    producer_chain=("registry_guard",),
                    tier=None,
                    confidence_scale=NO_SCALE,
                    evidence_ref={
                        "withdrawn_with": identifiers,
                        "registry": registry,
                        "cited": event.rule_id,
                    },
                    rule_id=f"{registry}:region-contradicted-match-refused",
                ),
            )
        moved.append(
            {
                "field": field,
                "cited": event.rule_id,
                "was": event.new_value,
                "now": witness.new_value if witness is not None else None,
                "witness": witness.rule_id if witness is not None else None,
            }
        )
    # `record_type` is not withdrawn, it is RE-DERIVED: `_classify_record`
    # runs later in `finalise` and is its only writer, so removing the
    # registry's own inputs is all this has to do.
    for _key in _REGISTRY_DERIVED_INPUTS:
        result.pop(_key, None)
    return moved


def _refuse_region_contradicted_registry_match(
    result: Any,
    line: dict[str, Any] | None,
) -> None:
    """Withdraw a registry match that is neither the record's name nor in the
    record's region.

    ONE disagreement is not evidence. A registry holds the incorporation
    address and the record holds a plant, so a region difference on a match
    identified BY ITS NAME is a fact about geography — that is the advisory's
    legitimate case and it is untouched here. A near-miss name on a match
    whose region agrees is a spelling variant, also untouched.

    TWO disagreements are a different claim. 13338646 supplied "Adam
    Technologies" in Union NJ; GLEIF fuzzy-matched "Ada Technologies Inc."
    at 97.0 and the identity gate returned `same`, because `_covers` treats a
    prefix relation at ANY length as one word and `'adam'.startswith('ada')`
    is true. The record then shipped a different company's name AND its LEI at
    `gleif:verified`, with `name1` not even in `flagged_fields` — the wrong
    fact was silent while the correct domain (`adam-tech.com`) carried the
    only name-shaped doubt on the row.

    So a match that is neither the name the record states nor registered where
    the record is does not write. The input stands, the match becomes a
    steward-visible suggestion, and the derived low flags the name — the
    record is left exactly as unresolved as it truly is.

    Not a class decrease under the monotone rule: this is the
    witness-withdrawal exception. Nothing is lost that was ever evidence about
    THIS organisation — the identification itself was wrong, and both the
    match and its refusal stay in the log.
    """
    if not line or line.get("step") != "registry_location_mismatch":
        return
    # REGION, not city. A city difference inside an agreeing region is a plant
    # against a head office — the advisory's own worked example (Houston /
    # Baytown, TX) — and is not a second disagreement about which
    # organisation this is. The scope set is the registry comparator's own
    # (`ACTIONABLE_LOCATION_SCOPES`); a country contradiction is strictly
    # stronger than a region one and counts for the same reason.
    if line.get("scope") not in ACTIONABLE_LOCATION_SCOPES:
        return
    supplied = str(result.get("name1_supplied") or "").strip()
    matched = str(result.get("name1_enriched") or "").strip()
    if not supplied or not matched:
        return
    # The exactness arm. An exact-fold match keeps today's behaviour in full,
    # advisory included: a company that moved states and matched by name is
    # what that advisory is for.
    if separator_fold_exact(supplied, matched):
        return
    registry = str(line.get("registry") or "").strip().lower() or "registry"

    # Only a REGISTRY-written name is un-written.
    #
    # The rule refuses an ACCEPTANCE; where the registry's name was already
    # refused by another gate and only its identifier stuck, there is no name
    # to take back. Measured: three rows carried an LLM-written name over a
    # wrong registry id — "North Austin Medical Center" (ROR held North Canyon,
    # Idaho), "W.S. Tyler" (ROR held Tyler Junior College, Texas), "AWS" — and
    # reverting them threw away a good expansion to punish a bad identifier.
    # The identifier still goes: it is the same wrong match either way.
    _log = getattr(result, "provenance", None)
    if isinstance(_log, list):
        _log = log_from_dicts(_log)
    _scalar = derived_scalar(_log, "name1_enriched", result) if _log else None
    _registry_wrote_the_name = bool(_scalar and _scalar.split(":", 1)[0] in ("ror", "gleif"))
    # The name the REGISTRY proposed, which is not always the one in the
    # column: on 13104777 Tier 3 overwrote ROR's "American Welding Society"
    # with "AWS", and suggesting "AWS" would hand the steward the record's own
    # value back instead of the match that was refused.
    _registry_name = (
        next(
            (
                e.new_value
                for e in reversed(_log.events)
                # `log.events` records the LABEL ("name1"), not the field key.
                if _log is not None
                and e.field == FIELD_LABELS["name1_enriched"]
                and registry in tuple(e.producer_chain or ())
                and e.new_value
            ),
            None,
        )
        if _log is not None
        else None
    )

    if _registry_wrote_the_name:
        _write(
            result,
            "name1_enriched",
            supplied,
            Evidence(
                producer_chain=("registry_guard",),
                tier=None,
                confidence_scale=NO_SCALE,
                evidence_ref={
                    "refused": matched,
                    "registry": registry,
                    "detail": line.get("detail"),
                    "name_match_tier": line.get("name_match_tier"),
                    "fold_exact": False,
                },
                rule_id=f"{registry}:region-contradicted-match-refused",
            ),
        )
        # `*_changed` is computed EARLIER in `finalise` than this check runs,
        # so it still reports the registry's rewrite. The record now ships the
        # value it was supplied with, and `_still_as_supplied` — the filter
        # that decides whether the derived low may speak — reads exactly this
        # flag. Left stale, the name is restored and silently UNFLAGGED, which
        # is the half of the defect that made the wrong name invisible.
        result["name1_changed"] = bool(
            str(supplied).casefold() != str(result.get("name1_original") or "").casefold()
        )
    # The refusal is surfaced whoever wrote the name. The steward's question
    # is "what did the pipeline refuse", and the answer does not depend on
    # which lane happened to hold the name column at the time — 13104777 lost
    # its ROR id with no trace of `American Welding Society` anywhere.
    result.reject(
        "name1",
        matched,
        f"{registry}:region-contradicted-match",
        reason=REASON_REGISTRY_REGION_MISMATCH,
    )
    _note_suggestion(
        result,
        field="name1",
        value=_registry_name or matched,
        lane=registry,
        reason=REASON_REGISTRY_REGION_MISMATCH,
    )

    _withdrawn: list[Any] = [result.get(_i) for _i in ("lei_id", "ror_id") if result.get(_i)]
    for _id in ("lei_id", "ror_id"):
        if not result.get(_id):
            continue
        _write(
            result,
            _id,
            None,
            Evidence(
                producer_chain=("registry_guard",),
                tier=None,
                confidence_scale=NO_SCALE,
                evidence_ref={"withdrawn_with": matched, "registry": registry},
                rule_id=f"{registry}:region-contradicted-match-refused",
            ),
        )
    _dependents = _withdraw_registry_dependents(result, registry, _withdrawn)
    # The advisory described a match this record no longer carries. Leaving it
    # would ask a reviewer to confirm the address of an identification that
    # has been withdrawn.
    result.pop("_ev_registry_location_mismatch", None)
    logger.info(
        {
            "record_id": result.get("record_id"),
            "step": "registry_match_refused_region",
            "registry": registry,
            "supplied": supplied,
            "refused": _registry_name or matched,
            "name_in_column": matched,
            "detail": line.get("detail"),
            "name_match_tier": line.get("name_match_tier"),
            "dependents": _dependents,
        }
    )


#: Refusals that are never promoted: the candidate was judged not to be a
#: name at all, which no comparison of its words can answer.
_NEVER_PROMOTED: frozenset[str] = frozenset({"sol_refused_address_like"})


def _promote_completed_name(result: Any) -> None:
    """Write a refused Name 1 that only completes the supplied one.

    The Sol resolver only (`_promote_completed_name` is set by its finalise
    wrapper from ``ENRICHMENT_SOL_PROMOTE_COMPLETED_NAME``). Most refused
    Name 1 proposals are the record's own name with its missing words put
    back, and a reviewer was confirming them one by one. The rule that
    separates those from the rest is :func:`is_additive_completion`; nothing
    here judges a name any other way.

    What is written is a model-only name and is treated as one: the record is
    flagged `unverified-inference` with the supplied value named, the
    provenance is the model's, and no registry identifier comes with it — a
    registry match refused on region stays refused, only its spelling of the
    record's own name is taken.

    Name 1 only, and only while Name 1 still holds what the record supplied:
    a name a registry or a page wrote is not overruled by a refused one.
    Department lines are never promoted.
    """
    if not result.pop("_promote_completed_name", False):
        return
    shipped = str(result.get("name1_enriched") or "").strip()
    if not shipped:
        return
    _log = getattr(result, "provenance", None)
    if isinstance(_log, list):
        _log = log_from_dicts(_log)
    _scalar = derived_scalar(_log, "name1_enriched", result) if _log else None
    if not _scalar or _scalar.split(":", 1)[0] != "input":
        return

    def _fold(text: Any) -> str:
        return "".join(ch for ch in str(text or "").casefold() if ch.isalnum())

    context = (result.get("city"), result.get("region"))
    for s in sorted(
        (result.get("_ev_suggestions") or ()),
        key=lambda s: (s["rank"], s["seq"]),
    ):
        if s.get("field") != "name1" or s.get("reason") in _NEVER_PROMOTED:
            continue
        value = smart_title_case(s["value"]) or s["value"]
        # Punctuation and case alone are the output rules' business.
        if _fold(value) == _fold(shipped):
            continue
        if not is_additive_completion(shipped, value, context):
            continue
        _write(
            result,
            "name1_enriched",
            value,
            llm_evidence(
                ("llm_grounded",),
                tier=3,
                prompt_version="suggestion-promoted",
                deployment=str(s.get("lane") or ""),
                rule_id="suggestion:completed-name-promoted",
                extra={
                    "input_value": shipped,
                    "lane": s.get("lane"),
                    "refused_as": s.get("reason"),
                },
            ),
        )
        # The flag layer reads these, and all of them were settled for the
        # name this replaces. `undecidable` is the verdict that always
        # raises `unverified-inference`, which is the standing this has.
        result["name1_changed"] = True
        result.setdefault("_ev_name_verdict", {})["name1"] = VERDICT_UNDECIDABLE
        result.setdefault("_ev_name_was", {})["name1"] = str(
            result.get("name1_original") or shipped
        )
        _repairs = result.get("_ev_pure_repair")
        if _repairs:
            _repairs.discard("name1")
        _unchanged = result.get("_ev_low_conf_unchanged")
        if _unchanged:
            _unchanged.discard("name1")
        if result.get("unchanged_name1_state"):
            result["unchanged_name1_state"] = None
        logger.info(
            {
                "record_id": result.get("record_id"),
                "step": "suggestion_promoted",
                "was": shipped,
                "written": value,
                "lane": s.get("lane"),
                "refused_as": s.get("reason"),
            }
        )
        return


def _note_suggestion(
    result: Any,
    *,
    field: str,
    value: Any,
    lane: str,
    reason: str,
) -> None:
    """Record a name this record's pipeline proposed and did not write.

    Collected at the refusal sites that already exist, and nowhere else: this
    makes no judgement of its own, it reports one that was already made. The
    value is NEVER written to a name column and carries no provenance — it is
    steward-facing text, so that a reviewer confirming a flagged row is handed
    what the pipeline refused instead of having to research it.
    """
    if not value or not str(value).strip():
        return
    if reason not in _IDENTITY_REFUSALS:
        return
    result.setdefault("_ev_suggestions", []).append(
        {
            "field": field,
            "value": str(value).strip(),
            "lane": lane,
            "reason": reason,
            "rank": _SUGGESTION_RANK.get(lane, 3),
            "seq": len(result.get("_ev_suggestions") or ()),
        }
    )


#: A trailing site qualifier: "X at Y", "X - Y", "X, Y". The head is what a
#: registry indexes; the tail names which of that organisation's sites the
#: record is about, and no registry publishes it as part of the name.
#: A head made only of these is not a name — refusing it is what stops a
#: one-word or article-only query from colliding with everything in ROR.
_STOPWORD_HEAD_TOKENS: frozenset[str] = frozenset(
    {
        "of",
        "and",
        "for",
        "the",
        "in",
        "at",
        "a",
        "an",
        "&",
    }
)

#: Legal forms, lowercased and stripped of punctuation. A tail that is one of
#: these is not a site — see `_site_qualifier_head`.
_LEGAL_TAILS: frozenset[str] = frozenset(t.strip().strip(".,").lower() for t in LEGAL_SUFFIXES)

#: Legal forms that are also ordinary words or abbreviations in a unit name —
#: "Dept of Ag Economics", "Facilities SE". Read as a legal form only when
#: another legal form stands before them ("GmbH & Co. KG").
_AMBIGUOUS_LEGAL_TAILS: frozenset[str] = frozenset({"ag", "sa", "se", "ab", "kg"})


def _names_a_legal_entity(value: str | None) -> bool:
    """True when *value* ends in a legal form or carries a DBA marker.

    "Billerud Quinnesec LLC", "Flagship Pioneering Co", "DBA Microsemi
    Lowell". A value like that names a company — a subsidiary, a trading
    name, the rest of Name 1 — not a unit of the organisation, so it has no
    department web home. Trailing only: a legal form is a suffix.
    """
    if not value or not value.strip():
        return False
    if dba_payload(value) is not None:
        return True
    tokens = [t.strip(".,;:()").lower() for t in value.split() if t.strip(".,;:()&")]
    if not tokens:
        return False
    last = tokens[-1]
    if last in _LEGAL_TAILS and last not in _AMBIGUOUS_LEGAL_TAILS:
        return True
    return last in _AMBIGUOUS_LEGAL_TAILS and len(tokens) >= 2 and tokens[-2] in _LEGAL_TAILS


_SITE_QUALIFIER_RE = re.compile(
    r"^(?P<head>.+?)\s*(?:\s+at\s+|\s+[-\u2013\u2014]\s+|,\s*)(?P<tail>\S.*)$",
    re.IGNORECASE,
)


def _site_qualifier_head(name: str | None) -> str | None:
    """The head of a site-qualified name, or None.

    "UCSF Health at Mission Bay" -> "UCSF Health". A qualifier defeats the
    LOOKUP, not the identity: ROR indexes the organisation, not the building,
    so the full string misses and the head resolves.

    Returns None where stripping would not leave something worth querying —
    a single token, or a run of stopwords — because a one-word head is exactly
    the query that collides with everything.
    """
    if not name or not str(name).strip():
        return None
    m = _SITE_QUALIFIER_RE.match(str(name).strip())
    if not m:
        return None
    head = m.group("head").strip(" ,;-")
    if not m.group("tail").strip():
        return None
    tokens = [t for t in re.split(r"\s+", head) if t]
    if len(tokens) < 2:
        return None
    if all(t.lower() in _STOPWORD_HEAD_TOKENS for t in tokens):
        return None
    # "Belharra Therapeutics, Inc." is not a site-qualified name — the tail is
    # a LEGAL FORM, and stripping it would re-query the same organisation
    # under a shorter name the ladder already normalises for itself. Only the
    # comma shape needs this: nobody writes "Acme at Inc".
    tail = m.group("tail").strip().strip(".,")
    if tail.lower() in _LEGAL_TAILS:
        return None
    return head


#: Origins that mean the slot's value was RELOCATED into it — the record put
#: it somewhere else, or in another slot, and preprocessing moved it here.
_RELOCATED_ORIGINS: frozenset[str] = frozenset(
    {
        dept_block.ORIGIN_STREET,
        dept_block.ORIGIN_SPLIT,
        dept_block.ORIGIN_MOVED,
    }
)


def _stated_name(result: Any, slot: str) -> str | None:
    """What the RECORD states for *slot*, after a UC 0 merge.

    `{slot}_original` is the SAP column, and on a merged record that is a
    FRAGMENT of the name — `_init_result` runs before the merge on purpose, so
    the `*_changed` flags and the response's original columns keep reporting
    what SAP supplied. The identity question is a different one: 13044976
    supplied "University of Texas" / "Health Science Center" / "Central
    Receiving", UC 0 merged the first two into the name the record actually
    states, and everything that read `name1_original` afterwards saw only
    "University of Texas". ROR's 0.98 "The University of Texas at San Antonio
    Health Science Center" was refused as a DIFFERENT ENTITY against half a
    name, and the refusal path then restored that same half — so "Health
    Science Center", consumed out of Name 2 by the merge, shipped nowhere.
    Silently: the repack's overflow flag fires when a piece has no slot left,
    and this content was gone before there was anything to place.

    So: the merged value where the block was merged, the column otherwise.
    Empty for every record that arrived intact.
    """
    merged = (result.get("_uc0_merged") or {}).get("names") or {}
    value = merged.get(slot) or result.get(f"{slot}_original")
    return str(value).strip() if value and str(value).strip() else None


def _comparison_incumbent(result: Any, slot: str) -> str | None:
    """What an identity comparison for *slot* should be judged against.

    Normally the SUPPLIED text: a candidate is a rewrite of what the record
    said, and the record's own words are what it must be reconciled with.

    Not so for a RELOCATED slot. Record 13336873 supplied
    "ALLEGIANCE HEALTH" in both Name 1 and Name 2; UC 12 deleted the Name 2
    duplicate, the street router refilled the slot with "W A FOOTE MEM
    HOSPITAL" from Street 2, and the gate then judged the grounded lane's
    "W.A. Foote Memorial Hospital" against the deleted duplicate — a value the
    slot no longer held and that had been removed precisely because it was not
    this slot's content. The verdict was `different_entity`, and it was right
    about the two strings and wrong about the question.

    `_slot_origin` is what tells the two cases apart, which is the reason it
    was built. Origins `input` and anything preprocessing rewrote in place
    keep the supplied text exactly as before.
    """
    origin = (result.get("_slot_origin") or {}).get(slot)
    if origin in _RELOCATED_ORIGINS:
        held = result.get(f"{slot}_enriched")
        if held and str(held).strip():
            return str(held)
    return _slot_input_value(result, slot)


def _write(result: Any, field: str, value: Any, evidence: Evidence) -> None:
    """Write one field, attributing it when the field is in Phase 1 scope.

    A single funnel so the tier code reads the same whichever field it is
    writing. Scoped fields go through ``EnrichedRecord.write`` and raise
    without evidence; the name slots below Name 2 are out of Phase 1 scope and
    are written directly, which is the one line that changes when the scope is
    extended.

    It is also where `_slot_origin` is kept. The department block has 27 write
    sites — 26 `_write`/`transform` calls and one direct assignment — and a
    hand-maintained list of them is a list that goes stale. Recording the
    origin HERE makes completeness structural: a new lane that writes a
    department slot records its origin by construction, and one that bypasses
    the funnel is the single exception, called out where it happens.
    """
    incumbent = result.get(field) if field in DEPT_ENRICHED_FIELDS else None
    result.write(field, value, evidence)
    if field in DEPT_ENRICHED_FIELDS:
        origin = _origin_for(evidence)
        # THE ORIGIN INVARIANT: an origin may change only when the VALUE
        # changes.
        #
        # `_origin_for` answers "who performed this write". For a write that
        # changes nothing those are different questions — the writer is Tier 2,
        # the value still came from wherever it came from — and a passthrough
        # that declares `producer="input"` was overwriting the record of where
        # the value came from with a claim about who last touched it.
        #
        # Measured: seven records lost `relocated-unverified` this way, five of
        # them dropping out of review entirely, with their Name 2 byte-
        # identical on both sides (13333471, 13335858, 13140896, 13333600,
        # 13335245, 13335676, 13340639). The doubt was not answered — the fact
        # it was derived from was destroyed.
        #
        # A transform already expresses this ("the origin follows the VALUE",
        # `_origin_for`); this makes the same guarantee hold for any writer,
        # so a lane that passes a value through cannot silently re-attribute
        # it however it declares itself.
        if origin is not None and not _same_value_folded(value, incumbent):
            result.setdefault("_slot_origin", {})[field[: -len("_enriched")]] = origin


def _same_value_folded(a: Any, b: Any) -> bool:
    """True when two slot values are the same value written twice.

    Whitespace runs and case only — deliberately NOT `normalize_key`, which
    folds legal forms and would read "Delta Analytical Inc" and "Delta
    Analytical LLC" as one value (`batch_consensus._name_parts` records why
    that equivalence must not decide identity). Two values that differ by a
    period or a comma ARE different values here, and rightly re-attribute:
    "Emerson Climate Technologies, Inc" -> "... Inc." is a real edit.
    """
    if a is None or b is None:
        return a is None and b is None
    return " ".join(str(a).split()).casefold() == " ".join(str(b).split()).casefold()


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


# ── Output normalisation — one function, every exit path ──────────────────────

# Name fields. A short upper-case token defaults to an acronym here ("HCA",
# "UCI"), which is the long-standing behaviour of `smart_title_case`.
_CASE_NAME_FIELDS = ENRICHED_NAME_FIELDS
# Address / person fields. A short upper-case token defaults to a WORD here
# ("WAY", "OAK", "DR"), because that is what it almost always is in a street,
# a city or a person's name.
_CASE_TEXT_FIELDS = (
    "care_of_enriched",
    "contact_enriched",
    "street_cleaned",
    "street_2_cleaned",
    "street_3_cleaned",
    "street_4_cleaned",
    "street_5_cleaned",
    "city",
    "po_box_extracted",
    # The delivery point is a line of an address like any street line
    # ("UBOAT LAB MAIN DOCK" -> "Uboat Lab Main Dock").
    "unloading_point",
)


def normalise_output_fields(result: dict[str, Any]) -> dict[str, Any]:
    """Apply output casing to every field that carries free text.

    THE single normalisation entry point. Called at the end of :func:`finalise`
    — which every orchestrator return path funnels through, the UC 0 overflow
    early return included — and directly on the batch-level fail-safe path in
    :meth:`Orchestrator.enrich_batch`, which builds a result without running
    the pipeline and so never reaches ``finalise``.

    Casing only. No flag, reason, tier decision or field routing is touched,
    and no character is added or removed — see
    :func:`enrichment.names.casing.normalise_case`.

    A registry-owned name is skipped, exactly as the abbreviation-expansion
    pass above skips it: ROR and GLEIF are the authority on their own spelling,
    and title-casing "Massachusetts Institute of Technology" would yield
    "Massachusetts Institute Of Technology". Code fields (Country/Region Key,
    Region, Language Key, Postal Code, Account group, Customer) are never
    touched — they are codes, and their case is meaningful.
    """
    registry_named = result.get("_registry_name_fields") or set()
    for field in _CASE_NAME_FIELDS:
        if field[: -len("_enriched")] in registry_named:
            continue
        val = result.get(field)
        if val:
            _cased = normalise_case(str(val), mode="name")
            if isinstance(result, EnrichedRecord):
                result.transform(field, _cased, rule_id="rule7:output-casing")
            else:
                result[field] = _cased
    for field in _CASE_TEXT_FIELDS:
        val = result.get(field)
        if val:
            result[field] = normalise_case(str(val), mode="text")
    # An email address is case-insensitive by RFC and lower case by convention;
    # "ORDERS@MERIDIANLABS.COM" is never the right output form.
    email = result.get("email_enriched")
    if email:
        result["email_enriched"] = str(email).lower()
    return result


#: Every column that carries a Provenance Scheme B string. The six derived
#: scalars plus `operating_name_provenance`, which is written directly by the
#: page corroborator and the Wikidata witness path rather than derived from a
#: provenance event — and which is in the grammar's scope exactly like the
#: rest of them.
PROVENANCE_COLUMNS: tuple[str, ...] = (
    *DERIVED_SCALAR_FIELDS.values(),
    "operating_name_provenance",
)


def _scoped_scalars(result: Any) -> dict[str, str | None]:
    """The six derived scalar columns for *result*, regenerated from its log.

    Provenance Scheme B — ``source:confidence[+witness]``: ``ror:verified``,
    ``input:verified+web``, ``llm:provisional``, ``web:acme.com:provisional``.
    A null field carries a null scalar: there is no value to attribute. The
    grammar and the one confidence decision are in
    :mod:`enrichment.output.confidence`; the adapter that maps a recorded event onto
    it is :func:`enrichment.output.provenance.situation_for`.
    """
    log = result.provenance
    scalars: dict[str, str | None] = {}
    for field, column in DERIVED_SCALAR_FIELDS.items():
        value = result.get(field)
        scalars[column] = derived_scalar(log, field, result) if value not in (None, "") else None
    return scalars


def _raise_unattributed_flag(result: Any, fields: list[str]) -> None:
    """Add the gate's flag to a record whose flags were already computed.

    ``compute_flags`` is the single flag authority and runs earlier in
    ``finalise`` — before the classifier and the output casing, both of which
    write scoped fields. The gate can only run after those, so rather than move
    the flag decision it appends this one code, which is the only code that can
    be raised after ``compute_flags`` has run.
    """
    codes = list(result.get("flag_codes") or [])
    if UNATTRIBUTED_CODE not in codes:
        codes.append(UNATTRIBUTED_CODE)
    flagged = sorted(set(result.get("flagged_fields") or []) | set(fields))
    result["flag_codes"] = codes
    result["flagged_fields"] = flagged
    result["flag_for_review"] = True
    prose = f"{', '.join(fields)}: {UNATTRIBUTED_REASON}"
    existing = result.get("flag_reason")
    result["flag_reason"] = f"{existing}; {prose}" if existing else prose


#: Words that say WHAT KIND of unit a department slot names. Dropping one
#: changes the thing the slot points at, however tidy the result reads.
_UNIT_WORDS_KEPT = {
    "lab",
    "labs",
    "laboratory",
    "laboratories",
    "center",
    "centre",
    "institute",
    "group",
    "division",
    "department",
    "dept",
    "office",
    "facility",
    "plant",
    "works",
    "school",
    "faculty",
    "college",
    "clinic",
    "programme",
    "program",
    "unit",
    "branch",
    "section",
    "bureau",
}


def _identity_tokens_present(value: str | None) -> bool:
    """True when *value* carries at least one distinctive word.

    "Company" and "Inc" do not: they are the generic tail a repack leaves in
    the next slot, and they must never be mistaken for an alias of Name 1.
    """
    from enrichment.names.name_identity import _tokens as _identity_tokens

    return bool(_identity_tokens(value))


def _echoes_name1(value: str | None, name1: str | None) -> bool:
    """True when a department slot says nothing Name 1 does not already say.

    Exact equality is the obvious case and was the only one checked. The one
    the corpus actually contains is an ACRONYM: record 13345790 holds
    "Palo Alto Veterans Institute for Research" in Name 1 and "PAVIR" in
    Name 2, which is the same organisation written twice. Textually they
    share nothing, so a string comparison sees two different values and the
    slot ships — carrying a review flag asking a steward to confirm the
    canonical form of an abbreviation of the name directly above it.

    `classify_name_change` already answers this: it resolves an acronym
    against the tokens that spell it out, so "PAVIR" reads as SAME while
    "Ames Research Center" against NASA, or "Clinton Twp Facility" against
    ExxonMobil, read as DIFFERENT and are left alone. The comparison is run
    in the direction slot->Name 1, because the question is whether the SLOT
    adds anything, not whether Name 1 does.
    """
    if not (value and value.strip() and name1 and name1.strip()):
        return False
    if value.strip().lower() == name1.strip().lower():
        return True
    # An alias never carries MORE than the organisation name it abbreviates.
    if len(value.strip()) > len(name1.strip()):
        return False

    # A single-token fragment, compared RAW. The verdict below normalises
    # both sides first, and normalisation is what hides this case: LabCorp's
    # Name 2 arrives as "LAB", `expand_abbreviations` reads that as the word
    # "Laboratory", and "laboratory" no longer looks like the first syllable
    # of "labcorp". Restricted to a one-word value so a real unit — which
    # always says more than a fragment does — is never swallowed.
    raw = re.sub(r"[^A-Za-z0-9]", "", value).lower()
    if raw and " " not in value.strip():
        for token in re.findall(r"[A-Za-z0-9]+", name1.lower()):
            if len(raw) >= 3 and token.startswith(raw):
                return True

    # The SAME verdict only means "an alias" when the slot HAS identity to
    # compare. A value made entirely of generic words ("Company") reduces to
    # no distinctive tokens at all, and `classify_name_change` is permissive
    # by design on an empty side — it returns SAME, which here would read as
    # "this repeats Name 1" and clear the tail of a repacked name.
    if _identity_tokens_present(value) and (classify_name_change(value, name1) == VERDICT_SAME):
        return True
    # Every word of the slot already present in Name 1. The verdict above is
    # a two-way identity question and answers "no" here, correctly: Name 1
    # says more than the slot does ("Wayne State University" is not in
    # "School of Medicine"). But the question this rule asks is one-way — does
    # the SLOT add anything Name 1 has not already said — and for a slot that
    # merely repeats Name 1's own tail the answer is no.
    #
    # Safe against a repack continuation, which is the case that must NOT be
    # cleared: there Name 1 holds the head and the slot holds the TAIL, so the
    # tail's words are absent from Name 1 ("Company" is not in "ExxonMobil
    # Research and Engineering") and this returns False.
    return introduces_nothing_new(name1, value)


#: The one spelling of the accounts-payable desk. Every reference to it — with
#: a suffix ("Accounts Payable Dept"), abbreviated ("A/P", "Accts Payable"), or
#: bare — ships as this, because the desk has no other name to reach for.
AP_CANONICAL = "Accounts Payable"


def _is_ap_canonical(value: str | None) -> bool:
    """True when *value* is already the settled accounts-payable desk name."""
    return bool(value) and str(value).strip().lower() == AP_CANONICAL.lower()


def _dropped_unit_word(supplied: str | None, proposed: str | None) -> str | None:
    """The unit word *proposed* lost, or None.

    Only fires when the supplied value ENDS on a unit word — that is the
    position where the word states what the slot names ("Baytown Refinery
    Lab") rather than merely appearing in it ("Lab Services Group").
    """
    if not (supplied and proposed):
        return None
    tail = re.findall(r"[A-Za-z]+", supplied)
    if not tail:
        return None
    unit = tail[-1].lower().rstrip(".")
    if unit not in _UNIT_WORDS_KEPT:
        return None
    kept = {w.lower().rstrip(".") for w in re.findall(r"[A-Za-z]+", proposed)}
    if unit in kept:
        return None
    # An expansion of the same word is not a loss ("Lab" -> "Laboratory").
    for word in kept:
        if word.startswith(unit) or unit.startswith(word):
            if word in _UNIT_WORDS_KEPT:
                return None
    return tail[-1]


#: Label words a source system writes in FRONT of a value it is routing
#: somewhere ("email to: …", "REF# …", "Attn: …"). Once the value itself has
#: been extracted into its own column the label is all that remains, and a
#: label alone names no organisation.
_ROUTING_LABEL_WORDS = {
    "email",
    "e",
    "mail",
    "to",
    "ref",
    "reference",
    "attn",
    "attention",
    "no",
    "number",
    "num",
    "nbr",
    "id",
    "code",
    "c",
    "o",
    "care",
    "of",
    "cc",
    "fao",
    "re",
    "acct",
    "account",
}


def _slot_is_noise(
    value: str | None,
    city: str | None,
    region: str | None,
    captured_email: bool = False,
) -> str | None:
    """Why *value* names nothing, or None when it names something.

    Two shapes, both of which the corpus leaves behind after the deterministic
    passes have taken what they wanted:

    * a routing LABEL whose value has already been moved to its own column —
      "email to:" once UC 8 has the address, "REF#" once the reference is
      gone. What is left is punctuation and a preposition.
    * the record's own PLACE, restated. "Ashtabula, OH" in Name 2 of a record
      whose City is ASHTABULA and Region OH is the address written twice; it
      names no unit, and a reviewer asked to confirm it has nothing to check.
    """
    if not value or not value.strip():
        return None
    # An e-mail address the record routed mail to. UC 8 lifts the address
    # into the `email` column; what is left behind is the label that
    # introduced it ("email to:"), which names no unit. The address is
    # removed before the label test so the two are judged as what they are —
    # and only when the address was actually captured, so a slot is never
    # emptied of the only copy of something.
    text = value
    if captured_email:
        text = re.sub(r"[\w.+-]+@[\w-]+\.[\w.-]+", " ", text)

    words = [w.lower() for w in re.findall(r"[A-Za-z0-9]+", text)]
    if not words:
        return "punctuation only"
    if all(w in _ROUTING_LABEL_WORDS for w in words):
        return "routing label with no value"

    place = {
        w.lower() for source in (city, region) for w in re.findall(r"[A-Za-z0-9]+", source or "")
    }
    if place and all(w in place for w in words):
        return "restates the record's own city/region"
    return None


def _protected_name_fields(result: dict[str, Any]) -> set[str]:
    """Name fields whose spelling has already been settled by an authority.

    §3 — "a name that passed the gate is final". Three ways a field earns it:

    * a **registry** wrote it (``_registry_name_fields``) — ROR and GLEIF are
      the authority on their own entity's spelling;
    * the **gate** passed a candidate for it (``_ev_name_verdict``) — the
      value was compared against the record and accepted, and a cosmetic pass
      re-cutting it afterwards undoes the decision that was just taken;
    * Name 1 is ``input:verified+web`` — a page independently corroborated the
      record's own spelling, which is a stronger statement about the wording
      than any house style.

    Returned as OUTPUT field names (``name1_enriched``) because that is what
    the transform loops iterate.
    """
    protected: set[str] = set()
    for slot in result.get("_registry_name_fields") or ():
        protected.add(f"{slot}_enriched")
    for slot in result.get("_ev_name_verdict") or ():
        protected.add(f"{slot}_enriched")
    if result.get("unchanged_name1_state") == "unchanged-verified":
        protected.add("name1_enriched")
    return protected


def _repack_merged_name_block(result: dict[str, Any]) -> None:
    """UC 0, second half — write a merged name block back across the slots.

    Runs only for a record whose block was merged before enrichment (see the
    UC 0 branch in ``_enrich_single``). Every settled name value is cut into
    pieces of at most ``NAME_FIELD_WIDTH`` characters at a word boundary, and
    the pieces fill the block from Name 1 down in order — so the organisation
    name takes the slots it needs and the department slots take what is left.

    Placement in ``finalise`` is the whole of the correctness here. It runs:

    * AFTER every rule that reads a name as a name — canonicalisation,
      abbreviation expansion, the cross-source gate, the search-term
      derivation, the classifier. All of those match against a whole name, and
      a 32-character piece of one is not one.
    * BEFORE the output casing, which is per-field and character-preserving,
      so a piece cases exactly as the whole did.

    A piece with no slot left to go to is dropped and the record is flagged.
    That is the same defect ``overflow`` already names from the other end —
    content the SAP field split cannot place — so it raises the same code
    rather than a new one, late, through :func:`enrichment.output.flags.raise_after`.
    """
    merged_runs = (result.get("_uc0_merged") or {}).get("runs")
    if not merged_runs:
        return

    values = [result.get(f"{slot}_enriched") for slot in NAME_SLOTS]
    packed, dropped, origin = repack_name_block(values)
    if packed == values and not dropped:
        return

    for index, slot in enumerate(NAME_SLOTS):
        field = f"{slot}_enriched"
        if packed[index] == result.get(field):
            continue
        # A transform: the rewrite decides which slot each piece of the name
        # sits in, never what the name is. Attribution stays with whatever
        # produced the value — a ROR-verified name stays ROR-verified after
        # being cut across two columns.
        _write(
            result,
            field,
            packed[index],
            deterministic_evidence(
                "uc0:name-block-repacked",
                producer="finalise",
                evidence_ref={
                    "merged_runs": merged_runs,
                    "width": NAME_FIELD_WIDTH,
                    "replaced": result.get(field),
                },
                kind="transform",
            ),
        )

    # Registry ownership follows the value. Both halves of a name ROR spelled
    # are still ROR's spelling, and the casing pass below must skip them for
    # the same reason it skipped the whole.
    registry_named = result.get("_registry_name_fields") or set()
    if registry_named:
        result["_registry_name_fields"] = {
            NAME_SLOTS[dest]
            for dest, source in origin.items()
            if NAME_SLOTS[source] in registry_named
        }

    # Re-derived, not left standing: the flags computed earlier describe the
    # pre-rewrite slots, and after the rewrite a slot holds a different value
    # from the one that was compared against its original.
    for index, slot in enumerate(NAME_SLOTS):
        enriched = packed[index]
        original = result.get(f"{slot}_original")
        result[f"{slot}_changed"] = bool(
            enriched
            and enriched != original
            and str(enriched).casefold() != str(original or "").casefold()
        )

    # The flags this rewrite falsified, corrected the same way the registry
    # ownership above is: from the origin map, following the values.
    #
    # `compute_flags` runs EARLIER in `finalise` than this rewrite does, and
    # has to: every name rule it reads judges a whole name, and the pieces
    # laid out here are not names. So each flag names the slot its value sat
    # in when it was judged, and this rewrite has since moved some of those
    # values and cut others at the column edge. `resettle_slots` carries a
    # moved value's flags to where the value went, silences the continuation
    # slots (a field-width artefact is not a defect and has no doubt of its
    # own) and adds one clause to a flag whose slot now runs on below it. It
    # re-renders what already stands and never re-judges, so nothing can be
    # raised here and no name value is touched.
    _moved, _continuations, _truncated = classify_slots(origin)
    if _moved or _continuations:
        resettle_slots(result, _moved, _continuations, _truncated)
    # Read by the audit path, which sees the finished record and not this
    # function. `exclude=True` on the model, so no shipped column moves.
    if _continuations:
        result["uc0_continuation_slots"] = list(_continuations)

    if dropped:
        logger.info(
            {
                "record_id": result.get("record_id"),
                "step": "uc0_repack_dropped",
                "dropped": dropped,
            }
        )
        raise_after(result, OVERFLOW, NAME_SLOTS)


def _same_name_text(a: Any, b: Any) -> bool:
    """True when two name values are the same text.

    Whitespace and case only — this asks "is this still the value that was put
    here", not "do these name the same thing", so it must not accept a
    rewording. `None` on either side is never a match.
    """
    if not (a and str(a).strip()) or not (b and str(b).strip()):
        return False
    return (
        re.sub(r"\s+", " ", str(a).strip()).casefold()
        == re.sub(r"\s+", " ", str(b).strip()).casefold()
    )


def _slot_input_value(result: Any, slot: str) -> str | None:
    """What the RECORD states for *slot* — the raw SAP value, or the value
    preprocessing moved there out of another input field.

    `{slot}_original` alone is not that question. Preprocessing routes input
    content between slots: the unit split out of a parent-org Name 1 ("USDA -
    Kerrville MLRA Office" → Name 1 "United States Department of Agriculture",
    Name 2 "Kerrville MLRA Office") and a name the street routers lifted out of
    an address line both land in a slot whose `_original` is blank. The value
    is still the record's own — nothing inferred it — so the two rules that ask
    "was this slot blank in the input?" must see it: Tier 3's subject guard,
    which only protects a POPULATED slot, and finalise §6c, which drops an
    uncertain Tier 3 answer written INTO a blank one. Reading `_original` there
    let Tier 3 replace "Kerrville MLRA Office" with "Natural Resources
    Conservation Service" and §6c then drop that as invented — and the
    department passthrough restores `_original`, which is blank, so the office
    the record named shipped nowhere at all.

    Returns None when the slot genuinely carries no input value.
    """
    orig = result.get(f"{slot}_original")
    if orig and str(orig).strip():
        return str(orig).strip()
    placed = (result.get("_preprocess_populated") or {}).get(slot)
    if placed and str(placed).strip():
        return str(placed).strip()
    return None


def _is_droppable_tier3_guess(result: dict[str, Any], slot: str) -> bool:
    """True when *slot* holds a unit Tier 3 invented and `finalise` will drop.

    The input slot was blank, only Tier 3 filled it, and not with high
    confidence (item 6c). Shared so the department probe does not spend a
    page fetch and a SERP call looking up the web home of a unit the record
    is not going to ship.
    """
    return bool(
        result.get("tier_used") == 3
        and str(result.get("confidence") or "").lower() != "high"
        and result.get(f"_{slot}_from_tier3")
        and result.get(f"{slot}_enriched")
        and not _slot_input_value(result, slot)
    )


def finalise(result: dict[str, Any], start: float) -> dict[str, Any]:
    """Apply empty-string guards and compute changed flags.

    FIX(Bug 5): enriched name fields must NEVER be empty string "".
    They must be a non-empty string or None.

    FIX(Bug 8): changed flags are True only when enriched is not None
    AND enriched differs from original.
    """
    for field in ENRICHED_NAME_FIELDS:
        val = result.get(field)
        if val is not None and not str(val).strip():
            result.transform(field, None, rule_id="bug5:empty-string-guard")

    # Name slots that still hold the value preprocessing fetched out of a
    # street field. Read HERE, at the top, because the passes below rewrite
    # these fields in place — by the time the unit canonicaliser runs, the
    # value can no longer be compared against what the router placed. A slot a
    # tier has since answered for is not in this set: the tier's value is the
    # authority on its own wording, whatever it was before.
    _names_from_street = {
        slot
        for slot, placed in (result.get("_names_from_street") or {}).items()
        if _same_name_text(result.get(f"{slot}_enriched"), placed)
    }

    # Item 6c: a department slot that was blank in the input and was
    # populated ONLY by Tier 3 (LLM inference) is a guess. Require high
    # confidence, otherwise return null rather than emit a fabricated unit
    # (e.g. "St. Louis Site" invented from nothing). Applies to every slot
    # below Name 1 — a fabricated Name 4 is no more defensible than a
    # fabricated Name 2.
    for _slot in DEPT_SLOTS:
        if _is_droppable_tier3_guess(result, _slot):
            logger.info(
                "[%s] Tier 3 %s guess dropped (input blank, confidence=%s): %r",
                result.get("record_id"),
                _slot,
                result.get("confidence"),
                result.get(f"{_slot}_enriched"),
            )
            # No flag: the input slot was blank and the output slot is
            # blank. Nothing was dropped and nothing is uncertain — the
            # record simply has no unit there, which is not a defect.
            # Recorded as a write, not a transform: dropping the value is
            # a decision about the field, and the log is what shows a
            # reviewer that Tier 3 offered one and the rule refused it.
            _write(
                result,
                f"{_slot}_enriched",
                None,
                deterministic_evidence(
                    "item6c:tier3-guess-dropped",
                    producer="finalise",
                    tier=3,
                    evidence_ref={
                        "dropped": result.get(f"{_slot}_enriched"),
                        "confidence": result.get("confidence"),
                    },
                ),
            )

    # Normalise Name 1 when it was passed through uncanonicalised (a ROR miss
    # left the raw source value — often ALL-CAPS and abbreviated, e.g. "LARGO
    # MEDICAL CTR", "UNIVERSTIY OF FLORIDA"). Title-case + expand abbreviations
    # so passthrough rows are consistent with ROR-matched ones. ROR / LLM
    # canonical names are never ALL-CAPS, so for those we only run the (no-op
    # on mixed-case) title-case as a safety net and never touch their wording.
    name1_val = result.get("name1_enriched")
    # NOT skipped for a settled name, unlike the suffix rule above. §3 groups
    # casing with the transforms that overrule an authority, but the two are
    # not the same operation: `smart_title_case` fires only on an ALL-CAPS
    # value, and an ALL-CAPS value is precisely what GLEIF publishes as a
    # legal name ("BAYER AG"). Skipping it there would ship the registry's
    # shouting rather than protect its spelling. What §3 is really about —
    # not GUESSING a shape for a token — is fixed inside `_case_segment`,
    # where an unknown short token now keeps the case it arrived with.
    if name1_val:
        if result.get("source") == "passthrough":
            result.transform(
                "name1_enriched",
                clean_passthrough_org_name(name1_val),
                rule_id="rule7:passthrough-org-name-cleanup",
            )
        else:
            result.transform(
                "name1_enriched",
                smart_title_case(name1_val) or name1_val,
                rule_id="rule7:smart-title-case",
            )

    # UC 6, restated on the way out. Preprocessing normalises every
    # accounts-payable reference to `AP_CANONICAL`, and the two passes below
    # are the ones that would put a suffix back if any lane between here and
    # there had reintroduced one: `expand_abbreviations` turns a restored
    # "Dept" into "Department", and UC 5 turns "Accounts Payable Department"
    # into "Department of Accounts Payable". Neither is a spelling of the desk
    # — the desk is called "Accounts Payable" — so the invariant is asserted
    # here, ahead of both, rather than left to hold by luck along the path.
    # The one shape held back is UC 6's own exception: a field that is an
    # organisation AND a desk ("McLaren HealthCare Corp/Acct Pay"). UC 6 gives
    # the desk its own slot when one is free and otherwise leaves the field
    # alone deliberately — replacing it here would throw the customer away and
    # leave the record with no name to enrich.
    for field in DEPT_ENRICHED_FIELDS:
        val = result.get(field)
        if not val or _is_ap_canonical(val) or not is_ap_reference(val):
            continue
        if split_ap_suffix(val) or trailing_ap_phrase(val):
            continue
        result.transform(
            field,
            AP_CANONICAL,
            rule_id="uc6:accounts-payable-normalised",
        )

    # Expand organisational abbreviations in the OUTPUT name fields. Before
    # Fix 4 `expand_abbreviations` only ever reached an output name via
    # `clean_passthrough_org_name` (name1, and only when source ==
    # "passthrough") and via `canonicalise_unit_name` (name2..N, and only when
    # the value is a "<Unit> of X" construction), so "FL State Univ" and
    # "Cardinal Research GRP" shipped verbatim from every other path.
    #
    # This is the GLOBAL map only. The ROR-local `_INSTITUTION_ACRONYMS` /
    # `_US_STATE_ABBREVS` maps stay where they are — they exist to improve ROR
    # resolution and must never touch an output name or a search term.
    #
    # A name written from a registry is skipped: ROR and GLEIF are the
    # authority on their own spelling, and re-processing a verified official
    # name could only corrupt it.
    registry_named = result.get("_registry_name_fields") or set()
    for field in NAME_SLOTS:
        if field in registry_named:
            continue
        val = result.get(f"{field}_enriched")
        if val:
            result.transform(
                f"{field}_enriched",
                expand_abbreviations(val) or val,
                rule_id="fix4:expand-abbreviations",
            )

    # A name that is STILL only an acronym once every lane has run. A registry
    # hit spells it out on the way in (`_preferred_registry_variant` no longer
    # keeps ROR's "MIT"); this is the backstop for a record no registry
    # matched, and it expands only from `PARENT_ORG_ACRONYMS`, the one list
    # that asserts an official full name. An acronym with no known expansion
    # is left as written — guessing one is how a record gets renamed to a
    # different organisation. Registry-owned fields are skipped for the same
    # reason as above: there the registry itself displays the acronym.
    for field in NAME_SLOTS:
        if field in registry_named:
            continue
        val = result.get(f"{field}_enriched")
        letters = _acronym_token(val.strip()) if val and len(val.split()) == 1 else None
        full = PARENT_ORG_ACRONYMS.get(letters) if letters else None
        if full:
            result.transform(
                f"{field}_enriched",
                full,
                rule_id="acronym:expand-bare-acronym",
            )

    # Guarantee the short legal form on the final output regardless of source
    # (input passthrough, ROR, GLEIF, or LLM): "… Aktiengesellschaft" → "… AG",
    # "… Incorporated" → "… Inc". Preprocess (UC 17) already does this on the
    # input; this backstops any long form a downstream tier introduces.
    protected = _protected_name_fields(result)
    for field in ENRICHED_NAME_FIELDS:
        if field in protected:
            # §3. "Genzyme Corporation" is how the company writes its name and
            # how the registry records it; rewriting it to "Genzyme Corp"
            # afterwards is a house style overruling the source that was just
            # accepted as the authority. The backstop below still applies to
            # every field no authority settled.
            continue
        val = result.get(field)
        if val:
            result.transform(
                field,
                collapse_legal_suffix(val),
                rule_id="uc17:collapse-legal-suffix",
            )

    # Canonicalise academic unit names on the department slots only. name1
    # (the institution) is never a "Department of X", so we leave
    # it alone. This collapses "Chemistry Department",
    # "Dept of Chemistry", "Department of Chemistry" all to
    # "Department of Chemistry".
    # UC 5 scope: never canonicalise granular units (lab/group/
    # centre/facility) — leave them verbatim.
    # A street-sourced slot is canonicalised even when the value is granular.
    # UC 5 leaves a granular unit verbatim so the pipeline never rewords a
    # department someone typed into the name block — but nobody typed this one
    # there. It carries the address line's wording and casing ("Center For Def
    # Scnce Studies"), and shipping that verbatim is not respecting an input,
    # it is exporting an address line as a name.
    # An admin desk has no canonical form to reach for. "Accounts Payable Dept"
    # IS the name of that desk, so "Department of Accounts Payable" is not the
    # official spelling of anything — it is one the pipeline invented. The
    # granularity guard does not catch it (a desk is not a lab), so ask the
    # predicate the other three callers ask: §0 of search_terms, Tier 2 and
    # flags all decline to look for a canonical form here, and this, the fourth
    # caller, is the one that WRITES.
    # A value an AUTHORITY wrote is not a draft to be reworded. UC 5's
    # reorder exists to canonicalise the RECORD's own text — that is the rule
    # `test_name_from_street_canonical` states: a value the routers lifted out
    # of a street is the pipeline's own and is canonicalised, "and a value
    # that was supplied in the name block, or that a tier has since answered
    # for, is left alone". The street half was implemented; this half was not,
    # because before Phase 5 a tier rarely answered for a dept slot.
    #
    # 13034224: Tier 2 answered "GD" with "Geologic Division" — the correct
    # USGS unit — and the reorder turned it into "Division of Geologic",
    # which is not a name anyone writes. The reorder cannot tell a subject
    # noun ("Chemistry Department") from an adjective ("Geologic Division"),
    # and it does not have to: it should not be reading a tier's answer at
    # all.
    #
    # `RESOLVED_ORIGINS` is the same set Phase 5's eligibility test uses to
    # tell an answered slot from a moved one — one definition, both directions.
    _origins = result.get("_slot_origin") or {}
    for field in DEPT_ENRICHED_FIELDS:
        val = result.get(field)
        slot = field[: -len("_enriched")]
        if _origins.get(slot) in dept_block.RESOLVED_ORIGINS:
            continue
        if (
            val
            and not has_no_canonical_form(val, result)
            and (slot in _names_from_street or not is_granular_unit(val))
        ):
            canonical = canonicalise_unit_name(val)
            if canonical and canonical != val:
                result.transform(
                    field,
                    canonical,
                    rule_id="uc5:canonicalise-unit-name",
                )

    # A named building lifted out of a name field (see preprocess) fills the
    # Building output only when the address stage did not already extract one
    # from the street fields.
    pp_building = result.pop("_pp_building", None)
    if pp_building and not result.get("building"):
        result["building"] = pp_building

    preprocess_cleared = result.get("_preprocess_cleared") or set()

    # UC 0 — the block the pipeline actually ran on. On a merged record the
    # input block no longer maps slot-for-slot onto the output: Name 2's
    # fragment is part of Name 1's value now, and the slots below it moved up
    # when the block was packed. Restoring `name2_original` here would put the
    # fragment back and ship it twice, so the merged block is what a merged
    # record passes through. Empty for every record that arrived intact.
    merged_names = (result.get("_uc0_merged") or {}).get("names") or {}

    # Passthrough: if no tier enriched a department slot but the record had
    # one, retain the original value — UNLESS preprocessing deliberately
    # cleared the field (e.g. extracted an email, address, contact
    # name). Enrichment must never silently drop user-supplied fields
    # but must also respect preprocessing's decision to empty a field.
    for field in DEPT_SLOTS:
        if result.get(f"{field}_enriched") is None and field not in preprocess_cleared:
            orig = merged_names.get(field) if merged_names else result.get(f"{field}_original")
            if orig and str(orig).strip():
                # The input value IS the producer here. Attributing it to the
                # record itself is what separates "nothing found it, so the
                # supplied value stands" from "a tier confirmed it".
                _write(
                    result,
                    f"{field}_enriched",
                    str(orig).strip(),
                    deterministic_evidence(
                        "passthrough:input-retained",
                        producer="input",
                        evidence_ref={
                            "input_field": (
                                f"{field}:merged" if merged_names else f"{field}_original"
                            ),
                        },
                    ),
                )

    # Passthrough for care_of / contact / email / street fields: any
    # field that preprocessing / tiers did not touch retains its
    # original value in the enriched slot. This means "enriched"
    # always reflects the final state after the pipeline runs, not
    # only what changed.
    for base in (
        "care_of",
        "contact",
        "email",
        "street1",
        "street2",
        "street3",
        "street4",
        "street5",
    ):
        if result.get(f"{base}_enriched") is None:
            orig = result.get(f"{base}_original")
            if orig and str(orig).strip():
                result[f"{base}_enriched"] = str(orig).strip()

    # Address-in-name safety net. By this point a street address can still
    # be sitting in a name field: a tier wrote one into a department slot AFTER
    # preprocessing's UC 9 ran, or the passthrough above restored an
    # address-bearing original. The address stage handles the common case,
    # but it runs before this passthrough — so re-check the FINAL name
    # values here and pull any embedded street address into the first empty
    # street output slot. name1 (the institution) is never touched. Only
    # rewrite a name field when every fragment finds a slot, so a record
    # with all street slots full never silently drops part of an address.
    _street_out = (
        "street_cleaned",
        "street_2_cleaned",
        "street_3_cleaned",
        "street_4_cleaned",
        "street_5_cleaned",
    )
    for _nf in DEPT_ENRICHED_FIELDS:
        _nval = result.get(_nf)
        if not (_nval and str(_nval).strip()):
            continue
        # A value that is purely address sub-locations ("Wing C", "Annex D
        # Pod 2", "Floor 3 Room 12") is moved verbatim as one unit — these
        # are not street addresses, so extract_addresses misses them. Mirror
        # preprocessing: location fragment first, then embedded addresses.
        _frag = location_fragment(str(_nval))
        if _frag:
            _slot = next((s for s in _street_out if not result.get(s)), None)
            if _slot is not None:
                result[_slot] = normalise_street_value(_frag) or _frag
                _write(
                    result,
                    _nf,
                    None,
                    deterministic_evidence(
                        "uc9:location-fragment-moved-to-street",
                        producer="finalise",
                        evidence_ref={"moved": _frag, "into": _slot},
                    ),
                )
            continue
        _addrs, _cleaned = extract_addresses(str(_nval))
        if not _addrs:
            continue
        _placed_all = True
        for _addr in _addrs:
            _slot = next((s for s in _street_out if not result.get(s)), None)
            if _slot is None:
                _placed_all = False
                break
            result[_slot] = normalise_street_value(_addr) or _addr
        if _placed_all:
            _write(
                result,
                _nf,
                _cleaned or None,
                deterministic_evidence(
                    "uc9:address-in-name-extracted",
                    producer="finalise",
                    evidence_ref={"addresses": list(_addrs)},
                ),
            )

    # UC 11 safety net: if preprocessing rewrote a DBA variant in a name
    # field, the preprocessed value IS the canonical form. Restore it
    # over anything a downstream tier (company_canonical, tier2_canonical,
    # tier3) wrote — those LLMs treat DBA as noise and strip it, but the
    # marker is user intent (legal name vs. trading name).
    dba_values = result.get("_dba_values") or {}
    # The payload is the record's own statement of its trading name, so it is
    # an operating name — the field that exists to hold exactly that. It fills
    # only the empty case: the Wikidata label and the page corroborator's
    # `stated` name are WITNESSES, and a witness outranks a self-declaration.
    #
    # `input:verified+dba` rather than `input:low`: a DBA line is not an
    # unresolved guess the pipeline left alone, it is a first-party assertion
    # the record makes on purpose, and the marker is the warrant. Scheme B has
    # no witness-less `verified` outside the registries (hard rule 2), which is
    # correct — so the marker is named as the witness it is.
    if not (result.get("operating_name") or "").strip():
        for _slot, _marked in dba_values.items():
            _payload = dba_payload(_marked)
            if not _payload:
                continue
            result["operating_name"] = smart_title_case(_payload) or _payload
            result["operating_name_provenance"] = "input:verified+dba"
            result["_src_name_input_dba"] = result["operating_name"]
            logger.info(
                {
                    "record_id": result.get("record_id"),
                    "step": "operating_name_from_dba",
                    "slot": _slot,
                    "marked_value": _marked,
                    "operating_name": result["operating_name"],
                }
            )
            break

    for base, preprocessed in dba_values.items():
        if preprocessed and result.get(f"{base}_enriched") != preprocessed:
            _write(
                result,
                f"{base}_enriched",
                preprocessed,
                deterministic_evidence(
                    "uc11:dba-marker-is-user-intent",
                    producer="preprocess",
                    evidence_ref={"overrode": result.get(f"{base}_enriched")},
                ),
            )

    # Bracketed spans dropped from every OUTPUT name field — the same rule
    # preprocessing (UC 12) applies to the input, backstopping every value a
    # tier introduced after that ran. This is where "3M (Detroit)" and
    # "3M Corporate (Saint Paul)" are caught: ROR and GLEIF append a
    # disambiguating city or country to distinguish same-named records, and
    # that suffix is an artefact of THEIR keyspace, not part of the
    # organisation's name.
    #
    # A registry-owned name is NOT skipped here, unlike the abbreviation and
    # casing passes. Those defer to ROR/GLEIF on spelling; this rule removes a
    # span that is not spelling at all, and the registries are exactly the
    # source that adds it.
    for field in ENRICHED_NAME_FIELDS:
        val = result.get(field)
        if not val:
            continue
        stripped = strip_parentheticals(str(val))
        if stripped != val:
            result.transform(
                field,
                stripped,
                rule_id="uc12:strip-parentheticals",
            )

    # Post-tier dedup of the department slots. Preprocess already deduped, but
    # the tiers (especially the Tier 3 LLM) can set two department slots to the
    # same unit — or a near-duplicate/typo — AFTER that ran. Collapse
    # equivalent enriched name slots here (canonical + fuzzy match) and pack
    # the survivors leftward so a duplicate never reaches the output.

    # A slot whose SUPPLIED text has been absorbed by the slot above it was a
    # continuation of that value, not a unit of its own — whatever it was then
    # resolved to rests on a fragment. Texas A&M records state "ENGINEERING
    # Dept of Biomedical" in Name 2 and "Engineering" in Name 3: one unit
    # split across two columns. UC 0 asks the model whether that is an
    # overflow and it answered no, so the halves stayed apart, Name 2
    # canonicalised to "Department of Biomedical Engineering" — absorbing the
    # tail — and Name 3's leftover "Engineering" was independently resolved to
    # "College of Engineering", a real unit the record never named.
    #
    # Checked against the SUPPLIED value, and only once the slot above has
    # absorbed it: while Name 2 still reads "Department of Materials Science
    # and", its Name 3 "Engineering" is a genuine continuation and is kept.
    #
    # …and only while the slot still HOLDS what the record supplied. This is
    # the stale-incumbent family — the same defect the Foote package fixed by
    # making comparisons run against what the slot holds rather than what it
    # once held, and the same guard the Name 1 echo pass below already
    # carries. The test absorbs `_supplied`; the drop deletes `_val`; where
    # those are different values the rule has cleared something it never
    # compared. 13364434 is the worked example: UC 0 merged Name 1 and Name 2
    # and preprocessing moved the department into Name 3, so the slot's
    # supplied text is "Greenberg Lab" — absorbed by Name 2's "Greenberg
    # Laboratory" — while the slot itself holds "Department of Biological
    # Sciences", a real department that the absorb then deleted.
    #
    # So the drop needs one of two things to be true: what the slot HOLDS is
    # itself accounted for by the slot above (the duplicate case, and the
    # honest reading of "this slot adds nothing"), or the slot still holds the
    # supplied value and THAT was absorbed (the continuation case the rule was
    # written for).
    for _i, _f in enumerate(DEPT_ENRICHED_FIELDS):
        if _i == 0:
            continue
        _above = result.get(DEPT_ENRICHED_FIELDS[_i - 1])
        _val = result.get(_f)
        _supplied = _slot_input_value(result, _f.replace("_enriched", ""))
        if not (_above and _val and _supplied):
            continue
        _still_supplied = is_pure_repair(str(_supplied), str(_val))
        if introduces_nothing_new(str(_above), str(_val)) or (
            _still_supplied and introduces_nothing_new(str(_above), str(_supplied))
        ):
            logger.info(
                {
                    "record_id": result.get("record_id"),
                    "step": f"{_f}_continuation_absorbed",
                    "supplied": _supplied,
                    "absorbed_by": _above,
                    "dropped": _val,
                    "still_holds_supplied": _still_supplied,
                }
            )
            result.transform(
                _f,
                None,
                rule_id="dept-slot-continuation:absorbed",
            )

    # Compute all changed flags.
    #
    # Rule 5 + Fix 5 option (b): a difference that is ONLY letter case is not a
    # modification. The flag answers "did enrichment change this field's
    # content", and output casing (Rule 7) is applied to every free-text field
    # on every record — counting it here would set the flag on nearly every row
    # and destroy the flag's meaning. `Mayo Clinic FLA` -> `Mayo Clinic in
    # Florida` is still True; `GAINESVILLE MEDICAL` -> `Gainesville Medical`
    # is not. Nothing else about the rule changes: the value must still be
    # non-None and still differ from the original.
    def _changed(field: str) -> bool:
        enr = result.get(f"{field}_enriched")
        orig = result.get(f"{field}_original")
        if not enr or enr == orig:
            return False
        return str(enr).casefold() != str(orig or "").casefold()

    # A department slot that names no organisational thing is cleared (§3).
    # Placed here rather than in `_name_post_checks`: a slot the record KEPT
    # is populated by the passthrough above, so at the earlier point the
    # residue this catches is not yet in the field to be caught.
    # A department slot that only repeats Name 1 names nothing new — the same
    # organisation written twice, most often as its acronym ("Palo Alto
    # Veterans Institute for Research" / "PAVIR").
    _n1 = result.get("name1_enriched")
    if _n1:
        for _slot in DEPT_SLOTS:
            _val = result.get(f"{_slot}_enriched")
            # Tested against the value the record SUPPLIED as well as the one
            # the slot now holds. `expand_abbreviations` runs before this and
            # rewrites the abbreviation that made the echo visible: LabCorp's
            # Name 2 arrives as "LAB" — plainly a fragment of Name 1 — and by
            # the time this rule sees it, it reads "Laboratory", which is not
            # a fragment of anything and ships as though it were a department.
            # …but only while the slot still HOLDS what the record supplied.
            # On a merged record the original Name 2 was absorbed into Name 1
            # and the slot was refilled with something else entirely — the
            # supplied "National Security, LLC" echoes Name 1, the slot now
            # holds "Department of Chemistry", and testing one to drop the
            # other deletes a real department.
            _supplied = _slot_input_value(result, _slot)
            _same_value = bool(_supplied) and is_pure_repair(_supplied, _val)
            if _val and (
                _echoes_name1(_val, _n1) or (_same_value and _echoes_name1(_supplied, _n1))
            ):
                logger.info(
                    {
                        "record_id": result.get("record_id"),
                        "step": f"{_slot}_equals_name1_dropped",
                        "value": _val,
                    }
                )
                result.transform(
                    f"{_slot}_enriched",
                    None,
                    rule_id="dept-slot-echoes-name1:dropped",
                )

    _city, _region = result.get("city"), result.get("region")
    for _slot in DEPT_SLOTS:
        _value = result.get(f"{_slot}_enriched")
        _why = _slot_is_noise(
            _value,
            _city,
            _region,
            captured_email=bool(result.get("email_enriched") or result.get("email")),
        )
        if not _why:
            continue
        logger.info(
            {
                "record_id": result.get("record_id"),
                "step": f"{_slot}_noise_cleared",
                "value": _value,
                "reason": _why,
            }
        )
        result.transform(
            f"{_slot}_enriched",
            None,
            rule_id="name-post-check:slot-names-nothing",
        )

    # ── Phase 3 — the department block's single authority ────────────────
    #
    # `dept_block.normalise` runs after the LAST pass that moves name content
    # — which is the pass directly above, not the unit ordering further up.
    # Placed after the ordering it was inert: `dept-slot-echoes-name1:dropped`
    # and `name-post-check:slot-names-nothing` clear a slot BELOW that point,
    # so the authority saw a well-formed block, returned it unchanged, and the
    # hole was punched afterwards. It never logged once on 299 records.
    #
    # Here it sees what the record will actually ship. On a block the earlier
    # passes already settled it still finds nothing to do — that is what the
    # parity harness asserts — and where one of the two clearing passes has
    # opened a hole, it closes it. A hole is not "this record has no primary
    # unit": Name 2 empty above a populated Name 3 is a dropped slot nothing
    # re-packed, and a consumer cannot tell those apart.
    #
    # A transform, not a write: the authority decides which slot a value sits
    # in and whether the block still holds two copies of one unit. It never
    # decides what a value SAYS, so attribution stays with whatever produced
    # it, and the origin travels with the value.
    _origins_by_slot = result.get("_slot_origin") or {}
    _block = [result.get(f) for f in DEPT_ENRICHED_FIELDS]
    _block_origins = [
        _origins_by_slot.get(f[: -len("_enriched")], dept_block.ORIGIN_INPUT)
        for f in DEPT_ENRICHED_FIELDS
    ]
    _settled, _settled_origins, _block_log = dept_block.normalise(
        _block,
        _block_origins,
        result,
    )
    if _block_log:
        logger.info(
            {
                "record_id": result.get("record_id"),
                "step": "dept_block_normalised",
                "before": _block,
                "after": _settled,
                "log": _block_log,
            }
        )
    for _i, _field in enumerate(DEPT_ENRICHED_FIELDS):
        if _settled[_i] == _block[_i]:
            continue
        _write(
            result,
            _field,
            _settled[_i],
            deterministic_evidence(
                "dept-block:normalise",
                producer="finalise",
                evidence_ref={"replaced": _block[_i]},
                kind="transform",
            ),
        )
    if _slot_origin_map := result.get("_slot_origin"):
        # The origins the authority moved with the values it moved.
        for _i, _field in enumerate(DEPT_ENRICHED_FIELDS):
            _slot = _field[: -len("_enriched")]
            if _settled[_i] is not None:
                _slot_origin_map[_slot] = _settled_origins[_i]
            else:
                _slot_origin_map.pop(_slot, None)

    # Standardisation: a shipped name carries no punctuation except "&" and
    # the apostrophe. Every name slot, whoever wrote it — a registry, the
    # model, or the record itself on a row left as it arrived. Placed after
    # the last pass that moves or rewrites name content and before the changed
    # flags, so those flags, the review flags and the search terms all read
    # the value that ships.
    for _slot in NAME_SLOTS:
        _val = result.get(f"{_slot}_enriched")
        if not _val:
            continue
        _plain = strip_name_punctuation(_val)
        if _plain != _val:
            result.transform(
                f"{_slot}_enriched",
                _plain,
                rule_id="std:name-punctuation-removed",
            )

    for f in (
        *NAME_SLOTS,
        "care_of",
        "contact",
        "email",
        "street1",
        "street2",
        "street3",
        "street4",
        "street5",
    ):
        result[f"{f}_changed"] = _changed(f)

    # §1f — the two facts the flag layer needs about a CHANGED name, recorded
    # where the change is settled rather than re-derived inside the flag rules.
    #
    # `_ev_pure_repair`: the rewrite only expanded, completed or corrected the
    # record's own text. `_ev_name_was`: what the record arrived with, so a
    # flag can name it. Both are transient and never ship as columns.
    # Compared BLOCK against BLOCK, not slot against slot. Where a name
    # overflowed its column, UC 0 merges the halves and the repack lays the
    # result out again, so a slot's "original" and its "enriched" value are
    # not two versions of one string — they are two different cuts of the
    # block. Judged per slot, "Exxonmobil Research & Engineering" + "Co"
    # against "ExxonMobil Research and Engineering Company" makes "Company"
    # look invented, and a record whose only change was `&`->`and` and an
    # expanded `Co` shipped flagged as an unverified inference. Joined, the
    # question is the one that was actually asked: does the block say
    # anything the record did not?
    def _block(kind: str) -> str:
        return " ".join(
            str(result.get(f"{slot}_{kind}") or "").strip()
            for slot in NAME_SLOTS
            if str(result.get(f"{slot}_{kind}") or "").strip()
        )

    block_is_repair = introduces_nothing_new(
        _block("original"),
        _block("enriched"),
    )

    pure_repair: set[str] = set()
    name_was: dict[str, str] = {}
    for slot in NAME_SLOTS:
        if not result.get(f"{slot}_changed"):
            continue
        orig = result.get(f"{slot}_original")
        enr = result.get(f"{slot}_enriched")
        if orig:
            name_was[slot] = str(orig)
        if block_is_repair or is_pure_repair(orig, enr):
            pure_repair.add(slot)
    result["_ev_pure_repair"] = pure_repair
    result["_ev_name_was"] = name_was

    # Domain fallback: if ROR didn't supply a domain but a successful
    # tier produced a source_url, offer its host as a candidate. Tier 2A's
    # URLs are on-domain by construction (the contact's faculty page);
    # Tier 2B's may not be — an investor-relations or admissions sub-site is
    # not the organisation's domain — so the candidate goes through the same
    # ownership guard as every other write path.
    if not result.get("domain") and result.get("source_url"):
        _apply_domain(
            result,
            result["source_url"],
            serp_title=result.get("_source_title"),
            serp_h1=result.get("_source_h1"),
            serp_url=result.get("source_url"),
        )

    # Fix 2 — which of the three unchanged states Name 1 is in, decided once,
    # from the settled record. Must run AFTER the domain fallback above (the
    # accepted domain is one of the two corroborating evidence classes) and
    # BEFORE compute_flags, which is the thing it feeds.
    _resolve_unchanged_name1(result)

    # ── Fix D — the cross-source consistency gate ─────────────────────────
    # Before the flag decision, because the flag has to describe what this
    # did; before the search-term derivation, because Fix D(3) requires the
    # terms to come from the identity that SURVIVED rather than from a
    # registry entity that lost. After everything that can write an identity,
    # including the Stage 5 retry and the page read.
    #
    # No record ships two contradictory identities. See
    # enrichment/output/consistency.py.
    # The same threshold GLEIF's own name-verification guard uses, read the
    # way `tier1_ror` reads ROR_CONFIDENCE_THRESHOLD — `finalise` is a module
    # function with no Settings in hand, and a NEW threshold for this
    # comparison is exactly what the fix forbids.
    apply_cross_source_gate(
        result,
        float(os.getenv("LEI_NAME_MATCH_THRESHOLD", "88")),
    )
    _refuse_region_contradicted_registry_match(
        result,
        apply_registry_location_check(result),
    )

    # A "department domain" that reduces to the organisation's own domain is
    # not a department domain. `canonicalise_host` below strips the path, so a
    # stage-2b winner hosted on the base itself
    # ("boston.gov/departments/city-clerk") would ship as "https://boston.gov"
    # — a verbatim copy of the Domain column, naming the institution a second
    # time and the unit not at all. Every other probe stage already refuses a
    # base host (`_host_of` returns None for it); this makes stage 2b agree at
    # the emit point, and also catches the §5e case where the resolved probe
    # base is a subdomain and so never equalled `domain` inside the probe.
    #
    # Placed BEFORE compute_flags and derive_search_terms, the two readers that
    # would otherwise act on the duplicate: the value corroborates name2 out of
    # `unverified-inference` (flags §corroborated) purely by being non-null,
    # and `_dept_domain_to_search_term` would derive search_term_2 from the
    # institution host ("nasa" for Space Biosciences Research).
    #
    # §5i generalises that: the organisation's own domain is only the most
    # visible way for the surviving host to name the unit not at all. A
    # repository (`digitalcommons.usf.edu`), a course catalogue
    # (`catalog.smu.edu`), a library guide (`libguides.csun.edu`), an awards
    # page (`facultyhonors.umich.edu`), a parent brand's homepage
    # (`massgeneralbrigham.org`) and a third-party directory
    # (`bigfuture.collegeboard.org`) all host a page that genuinely describes
    # the unit — which is what verified them — and all of them ship a host
    # that names a service, a parent or a publisher instead. The test is the
    # one the scored stages already apply to a host, applied once more where
    # every route has to pass: what ships must name the unit.
    _dept_raw = (result.get("department_domain") or "").strip()
    if _dept_raw:
        _dept_host = canonicalise_host(_dept_raw)
        _org_domain = (result.get("domain") or "").strip().lower()
        _needles = _dept_needles(
            (result.get("name2_enriched") or "").strip()
            or (result.get("name2_original") or "").strip()
        )
        if not _dept_host or _dept_host == _org_domain:
            logger.info(
                "[%s] department_domain dropped: %r reduces to the organisation domain %r",
                result.get("record_id"),
                _dept_raw,
                result.get("domain"),
            )
            result["department_domain"] = None
        elif not _dept_host_is_admissible(
            _dept_host,
            _org_domain,
            _org_domain,
            _needles,
        ):
            logger.info(
                "[%s] department_domain dropped (§5i): %r names no unit — name2=%r needles=%s",
                result.get("record_id"),
                _dept_host,
                result.get("name2_enriched"),
                sorted(_needles),
            )
            result["department_domain"] = None

    # The candidate the ownership guard declined goes in the column. Runs
    # immediately before the flag decision and after everything that can
    # change a domain, so it sees the record's final answer and cannot
    # pre-empt a better one.
    _ship_unverified_domain(result)

    # A refused Name 1 that only completes the supplied one is written after
    # all (Sol resolver). After the region refusal above, which is the last
    # thing that can add a suggestion, and before the flag decision, which
    # has to describe the name the record ships.
    _promote_completed_name(result)

    # THE flag decision, taken once, here. Every name, contact and domain
    # field above has settled and the `*_changed` flags are computed, so the
    # codes describe the state the record ended in rather than the tiers that
    # ran to get there. Ordering against the rest of finalise: after the
    # domain fallback (which is the last thing that can raise
    # `_domain_unverified`) and before `_registry_name_fields` is stripped
    # below, which is what tells compute_flags that a name is registry-owned
    # and so not an unverified inference.
    compute_flags(result)

    # ── Suggested Name — steward-facing, never a written value ────────────
    #
    # One suggestion per record, elected from the proposals the pipeline
    # REFUSED. Populated only where the record is flagged, because that is the
    # row a steward opens; an unflagged row has nothing to confirm.
    #
    # Precedence is evidence weight: a registry refused a name it had matched,
    # the web lanes refused one they had read, a model refused one it recalled.
    # Ties break on collection order, so the election is deterministic.
    #
    # These two columns are NOT values. They carry no provenance, are never
    # read by dedup, batch consensus, the search terms or any downstream rule,
    # and nothing in the pipeline consumes them — they exist so that a steward
    # confirming a flagged row is handed what was refused instead of
    # researching it again.
    if result.get("flag_for_review"):
        _shipped = " ".join(str(result.get("name1_enriched") or "").split()).casefold()
        _elected = next(
            (
                s
                for s in sorted(
                    (result.get("_ev_suggestions") or ()),
                    key=lambda s: (s["rank"], s["seq"]),
                )
                if " ".join(str(s["value"]).split()).casefold() != _shipped
            ),
            None,
        )
        if _elected:
            result["suggested_name"] = _elected["value"]
            # Which name line the suggestion is for comes first: a refused
            # proposal can be about Name 1 or about a department line, and a
            # steward has to know which one to apply it to.
            _slot = re.fullmatch(r"name([1-5])", str(_elected.get("field") or ""))
            _line = f"Name {_slot.group(1)}" if _slot else str(_elected.get("field") or "Name 1")
            result["suggestion_source"] = (
                f"{_line}: {_elected['lane']}, refused: {_elected['reason']}"
            )
    result.pop("_ev_suggestions", None)

    # Compact search handles for downstream consumers. Runs here, near the end
    # of finalise, so the derivation sees ONLY settled post-enrichment values:
    # every name slot has been canonicalised, deduped and passed through, the
    # domain fallback above has run, and the department probe has written
    # department_domain (see _probe_department_url — it doesn't share
    # source_url with the tiers). Nothing pre-enrichment feeds either term.
    result["search_term_1"], result["search_term_2"] = derive_search_terms(result)

    # Emit department_domain as a full URL rather than a bare host. Done AFTER
    # derive_search_terms, which needs the host form.
    #
    # The host is canonicalised first (path, query, fragment and trailing slash
    # dropped): a stage-2b path winner would otherwise ship a deep link such as
    # medschool.umich.edu/departments/radiation-oncology. Subdomains are NOT
    # collapsed — a department domain legitimately IS a subdomain
    # (chemistry.stanford.edu, be.mit.edu), and collapsing would destroy the
    # Tier 2B output.
    dept_dom = (result.get("department_domain") or "").strip()
    if dept_dom:
        dept_host = canonicalise_host(dept_dom)
        result["department_domain"] = f"https://{dept_host}" if dept_host else None

    # Single classification authority — every tier before this point wrote
    # `routing_type`, never `record_type`.
    _classify_record(result)

    # UC 0, second half. Last of the rules that move name content, and after
    # every rule that reads a name as a whole. No-ops on a record whose block
    # was not merged, which is every record that arrived intact.
    _repack_merged_name_block(result)

    # Output casing, last. It runs AFTER the changed flags, the classifier and
    # the search-term derivation, so those three see exactly the values they
    # saw before this rule existed: casing decides nothing and flags nothing.
    # It runs BEFORE `_registry_name_fields` is stripped below, because that is
    # what tells it which names came from a registry and must not be re-cased.
    normalise_output_fields(result)

    # ── The admissibility gate (Fix 10, Step 5) ──────────────────────────
    # Last, because it has to see every write. Every non-null scoped field
    # must carry at least one provenance event; one that does not is
    # inadmissible and its value is reverted to the input value and flagged.
    # The record is NOT failed — shipping the original input is strictly
    # better than failing the batch, and strictly better than shipping a value
    # nothing is on record as having produced.
    reverted = enforce_admissibility(result)
    if reverted:
        _raise_unattributed_flag(result, reverted)

    # Two projections of one log. The events array is the record; the six
    # derived scalars are regenerated from it here and never maintained
    # separately, so they cannot drift from what the events say.
    result["provenance"] = result.provenance.as_dicts()
    result["provenance_rejected"] = result.provenance.rejections_as_dicts()
    result["provenance_rejected_omitted"] = dict(
        result.provenance.rejections_omitted,
    )
    result.update(_scoped_scalars(result))

    # ── The grammar assertion (Provenance Scheme B) ──────────────────────
    # Every provenance string this record ships must parse, and must satisfy
    # hard rules 1-2 (`llm` never reaches `verified`; a witness-less
    # `verified` is a registry's alone). An invalid string is raised, not
    # logged: a provenance column that does not parse is worse than an empty
    # one, because a consumer reads it as an attribution. `operating_name`
    # is in scope even though it is not one of the six write-locked fields —
    # the grammar is a property of the COLUMN, not of the write path.
    validate_provenance_strings(result.get(column) for column in PROVENANCE_COLUMNS)

    result["duration_ms"] = int((time.monotonic() - start) * 1000)
    # Strip transient non-schema keys before pydantic validation.
    result.pop("_preprocess_cleared", None)
    result.pop("_preprocess_populated", None)
    result.pop("_names_from_street", None)
    result.pop("_slot_origin", None)
    result.pop("_dba_values", None)
    result.pop("_pp_name1", None)
    result.pop("_uc0_merged", None)
    # One per department slot — set by _apply_tier3, read by finalise().
    for _slot in DEPT_SLOTS:
        result.pop(f"_{_slot}_from_tier3", None)
    result.pop("_ror_acronym", None)
    result.pop("_dept_acronym", None)
    result.pop("_website_raw", None)
    result.pop("_source_title", None)
    result.pop("_source_h1", None)
    result.pop("_tier1_query_name", None)
    result.pop("_tier1_country_code", None)
    # Fix 2 / Fix 3 evidence, consumed by `_resolve_unchanged_name1` above.
    result.pop("_canonical_proposal", None)
    result.pop("_page_corroboration", None)
    # Wikidata lane evidence: the corroboration marker `_resolve_unchanged_name1`
    # read above, the matched QID, and the P856 the deferred domain check
    # already consumed (popped here too, for the paths that never reached it).
    result.pop("_wikidata_corroboration", None)
    result.pop("_wikidata_qid", None)
    result.pop("_wikidata_website", None)
    result.pop("_registry_name_fields", None)
    # Fix D — the per-source identity claims the gate above consumed.
    for _src_key in SOURCE_KEYS:
        result.pop(_src_key, None)
    # Registry-vs-record_type disagreement surfaced by a retry hit. Logged at
    # the point of conflict and deliberately left unreconciled — record_type
    # assignment is out of scope here.
    result.pop("_tier1_retry_type_conflict", None)
    result.pop("_ror_is_research", None)
    result.pop("_gleif_category", None)
    result.pop("_gleif_sub_category", None)
    result.pop("_gleif_legal_form_id", None)
    result.pop("_gleif_legal_form_other", None)
    # The liveness pair. Dropped here like the classification evidence above,
    # and for the same reason: `_check_liveness` has already read them by the
    # time `finalise` runs, and neither is part of the response.
    result.pop("_gleif_entity_status", None)
    result.pop("_gleif_registration_status", None)
    return result


#: Registry guard name → the field the refused candidate would have written.
#: A refused ROR/GLEIF candidate would have supplied the identifier, the name
#: and the domain together, so the rejection is filed against the identity that
#: was declined rather than duplicated across all three.
_GUARD_FIELDS: dict[str, str] = {
    "ror_country": "ror_id",
    "distinctive_token": "ror_id",
    "identifier_token": "ror_id",
    "local_rescore": "ror_id",
    "gleif_country": "lei_id",
    "gleif_name_verification": "lei_id",
    "not_exact": "ror_id",
}


def _resolve_unchanged_name1(result: Any) -> None:
    """Decide Fix 2's unchanged-Name-1 state and make it visible.

    Two effects, both of them derived from one decision taken in
    :mod:`enrichment.output.unchanged_state`:

    * **Provenance.** A verified or confirmed record gets one further event on
      ``name1_enriched``, recording the value it already holds together with
      what allowed it to stand — so the derived scalar reads
      ``input:verified+web`` / ``input:provisional+llm`` instead of
      ``input:low``.
    * **Flagging.** ``_ev_low_conf_unchanged`` is set for ``name1`` iff the
      state is *unresolved*. This is the consistency fix: before it, whether an
      unchanged Name 1 was flagged depended on whether Tier 3 happened to run,
      which is why the chemspeed batch had five records with the same evidence
      class as flagged rows passing silently.

    Records whose Name 1 a tier rewrote are untouched — the three states do not
    describe them, and the per-slot marker Tier 3 leaves on Name 2..5 is not
    read here.
    """
    outcome = resolve_unchanged_name1(result)
    if outcome is None:
        return

    unchanged: set[str] = result.setdefault("_ev_low_conf_unchanged", set())
    if outcome.flagged:
        unchanged.add("name1")
    else:
        unchanged.discard("name1")
        evidence = unchanged_evidence(outcome, result["name1_enriched"])
        if evidence is not None:
            _write(result, "name1_enriched", result["name1_enriched"], evidence)

    # The status column is DATAshaper's severity input. A record Fix 2 declines
    # to flag must not still be asking for a manual review — or, as the first
    # run of this fix showed, reporting a process error because a new
    # short-circuit returned before any tier set the field.
    result["enrichment_status"] = unchanged_status(
        outcome,
        result.get("enrichment_status"),
    )
    result["unchanged_name1_state"] = outcome.state
    logger.info(
        {
            "record_id": result.get("record_id"),
            "step": "unchanged_name1_state",
            "state": outcome.state,
            "evidence": outcome.evidence,
            "evidence_ref": outcome.evidence_ref,
            "name1": result.get("name1_enriched"),
        }
    )


def _log_registry_rejections(
    result: Any,
    registry: str,
    res: dict[str, Any] | None,
) -> None:
    """Copy a registry client's guard rejections onto the record's log.

    Only guards — the ROR country guard, the distinctive- and identifier-token
    guards and GLEIF's name verification. Not the full candidate list from
    every lookup: that multiplies volume for little value, whereas a guard
    rejection is the pipeline refusing an answer it was confident about.
    Capped per field per record inside :meth:`ProvenanceLog.reject`, which
    keeps the count of anything beyond the cap.
    """
    if not res or not isinstance(res, dict):
        return
    for raw in res.get("guard_rejections") or ():
        guard = str(raw.get("guard"))
        field = _GUARD_FIELDS.get(guard, "ror_id")
        score = raw.get("score")
        result.reject(
            field,
            raw.get("candidate_name"),
            guard,
            reason=raw.get("detail"),
            evidence=Evidence(
                producer_chain=(registry,),
                tier=1,
                confidence_scale=(ROR_LOCAL if registry == "ror" else FUZZY_RATIO),
                confidence_value=score,
                evidence_ref={
                    "candidate_id": raw.get("candidate_id"),
                    "query": raw.get("query"),
                    "threshold": raw.get("threshold"),
                },
                rule_id=f"{registry}-guard:{guard}",
            ),
        )


def _record_gleif_evidence(result: dict[str, Any], lei_res: dict[str, Any]) -> None:
    """Carry GLEIF's entity metadata onto the record for classification.

    Transient (`_`-prefixed, dropped in finalise): the fields exist to let
    :func:`enrichment.names.classifier.classify` judge commercial status, and are not
    part of the response.
    """
    result["_gleif_category"] = lei_res.get("category")
    result["_gleif_sub_category"] = lei_res.get("sub_category")
    result["_gleif_legal_form_id"] = lei_res.get("legal_form_id")
    result["_gleif_legal_form_other"] = lei_res.get("legal_form_other")
    # The liveness pair, for `enrichment.web.liveness.gleif_verdict`. Carried on
    # the same transient convention and for the same reason as the fields
    # above: the values are already in the response the match was verified
    # against, so reading them costs nothing, and judging them here would put
    # a registry-semantics decision in a carrier function.
    result["_gleif_entity_status"] = lei_res.get("status")
    result["_gleif_registration_status"] = lei_res.get("registration_status")


def _classify_record(result: dict[str, Any]) -> None:
    """Decide ``record_type`` once, from ranked evidence. The ONLY place the
    field is written.

    Runs at the end of ``finalise`` so it sees every tier's evidence, including
    a name a later tier corrected and a registry id the Tier 1 re-lookup
    recovered. Everything before this point steers on ``routing_type``.
    """
    evidence = TypeEvidence(
        name1=_domain_evidence_name1(result),
        ror_is_research=result.get("_ror_is_research"),
        lei_id=result.get("lei_id"),
        gleif_category=result.get("_gleif_category"),
        gleif_legal_form_id=result.get("_gleif_legal_form_id"),
        gleif_legal_form_other=result.get("_gleif_legal_form_other"),
    )
    record_type, source = classify(evidence)
    # `record_type` is decided from RANKED evidence, not from a score: a ROR
    # research flag outranks a GLEIF category, which outranks a keyword. The
    # rule that fired is the attribution, and `record_type_source` names it.
    _write(
        result,
        "record_type",
        record_type,
        deterministic_evidence(
            f"classifier:{source}",
            producer="classifier",
            evidence_ref={
                "decided_by": source,
                "ror_is_research": result.get("_ror_is_research"),
                "lei_id": result.get("lei_id"),
                "gleif_category": result.get("_gleif_category"),
                "name1": evidence.name1,
            },
        ),
    )
    result["record_type_source"] = source
    routing = result.get("routing_type")
    # The record ran down a branch chosen from `routing`; where that disagrees
    # with the answer, tiers were gated on the wrong type (routed as a company,
    # so Tier 2B never ran, then finally classified research_institution). The
    # record is NOT re-run — the count just makes the size of it visible.
    result["routing_type_mismatch"] = bool(
        routing and routing != "unknown" and record_type != "unknown" and routing != record_type
    )
    if result["routing_type_mismatch"]:
        logger.info(
            {
                "record_id": result.get("record_id"),
                "step": "routing_type_mismatch",
                "routed_as": routing,
                "classified_as": record_type,
                "source": source,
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


# ── Child matching helper ─────────────────────────────────────────────────────

_CHILD_MATCH_THRESHOLD = 70  # rapidfuzz token_sort_ratio minimum


def _match_child_locally(
    name2: str,
    children: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Match *name2* against the parent org's children list using rapidfuzz.

    Returns the best-matching child dict (with added ``score`` key) if the
    score meets the threshold, otherwise None.  This avoids a second ROR API
    call for child matching.
    """
    if not children or not name2.strip():
        return None

    name2_lower = name2.strip().lower()
    best: dict[str, Any] | None = None
    best_score = 0.0

    for child in children:
        child_name = child.get("name", "")
        ratio = fuzz.token_sort_ratio(name2_lower, child_name.lower())
        if ratio > best_score:
            best_score = ratio
            best = child

    if best and best_score >= _CHILD_MATCH_THRESHOLD:
        return {**best, "score": best_score}
    return None


#: A registry match into a DEPT slot that nothing tied to this record.
REASON_REGISTRY_UNANCHORED = "registry_unanchored"

#: Verdicts from the registry clients' own locality comparator that count as
#: the registry contradicting the record about where the unit is.
_CONTRADICTED_LOCATION: frozenset[str] = frozenset({"contradicted"})


def _dept_registry_match_anchored(
    result: Any,
    slot: str,
    proposal: Any,
) -> tuple[bool, str | None]:
    """May this registry match be written into department slot *slot*?

    Name 1 is identified by the record's own name. A department is not: the
    lane hands the registry a bare unit string ("Department of Biomedical
    Engineering"), and both ROR endpoints answer it with whichever unit of
    that name scores highest ANYWHERE — so the answer says what the unit is
    called and nothing about whose it is. `_re_verify` asks only that the
    country agrees and that the identifier differs from Name 1's, and both are
    true of every department in the country. 13342181 supplied "Dept of
    Biomedical Engineering" in Miami and shipped UNC/NCSU's Raleigh department
    at `ror:verified`, with `bme.unc.edu` in Department Domain, onto a Florida
    International University record.

    So the match needs an anchor, and there are exactly two:

    (a) The record HAS a resolved `ror_id` and the matched unit publishes it
        as a parent. This is the same relationship block `_match_child_locally`
        reads from the parent's side, asked from the child's — it is ROR
        stating the containment, not the pipeline inferring it.

    (b) The record has NO registry identifier to hang the unit on (or the
        match came from a registry with no parent graph). Then the only thing
        that can identify the unit is the record's own words, so the
        `e396722` two-disagreement rule applies here as it does to Name 1: a
        match that is neither separator-fold exact against what the record
        states NOR registered where the record is has disagreed twice and does
        not write. The location half is the registry client's own
        `location_verdict`, computed on every match today and consulted by
        nothing.

    Returns ``(True, None)`` to allow, or ``(False, reason)``. The reason is
    an `_IDENTITY_REFUSALS` member so the refused match reaches the steward
    through `Suggested Name` rather than being discarded.
    """
    res = getattr(proposal, "registry_response", None) or {}
    registry = str(getattr(proposal, "registry", "") or "").upper()
    record_ror = str(result.get("ror_id") or "").strip()
    matched = str(getattr(proposal, "value", "") or "").strip()

    # ── (a) the registry states the containment ──────────────────────────
    if record_ror and registry == "ROR":
        parent_ids = {str(p.get("id") or "").strip() for p in (res.get("parents") or [])}
        if record_ror in parent_ids:
            return True, None
        logger.info(
            {
                "record_id": result.get("record_id"),
                "step": "dept_registry_match_unanchored",
                "field": slot,
                "registry": registry,
                "matched": matched,
                "matched_id": getattr(proposal, "registry_id", None),
                "matched_parents": sorted(parent_ids) or None,
                "record_ror_id": record_ror,
            }
        )
        return False, REASON_REGISTRY_UNANCHORED

    # ── (b) no identifier to anchor to: the two-disagreement rule ────────
    #
    # Compared against BOTH what the record supplied for the slot and what the
    # slot holds going in: either being the registry's own name is the record
    # stating it, which is the exactness arm the rule allows.
    supplied = _slot_input_value(result, slot)
    incumbent = _comparison_incumbent(result, slot)
    fold_exact = any(
        separator_fold_exact(candidate, matched)
        for candidate in (supplied, incumbent)
        if candidate and str(candidate).strip()
    )
    contradicted = str(res.get("location_verdict") or "") in _CONTRADICTED_LOCATION
    if fold_exact or not contradicted:
        return True, None
    logger.info(
        {
            "record_id": result.get("record_id"),
            "step": "dept_registry_match_region_contradicted",
            "field": slot,
            "registry": registry,
            "matched": matched,
            "matched_id": getattr(proposal, "registry_id", None),
            "supplied": supplied,
            "location_detail": res.get("location_detail"),
            "location_scope": res.get("location_scope"),
        }
    )
    return False, REASON_REGISTRY_REGION_MISMATCH


def _refuse_dept_registry_match(
    result: Any,
    slot: str,
    proposal: Any,
    reason: str,
) -> None:
    """Record a refused department match without emptying the slot.

    The refusal is about the CANDIDATE, not the column: the value the slot
    already holds — Tier 2's expansion of what the record supplied — is the
    record's own answer and stands untouched. The registry's name goes to
    `Suggested Name` so the steward is handed what was refused, and the
    identifier and its Department Domain go with it, because they name the
    same wrong unit.
    """
    _note_suggestion(
        result,
        field=slot,
        value=getattr(proposal, "value", None),
        lane=str(getattr(proposal, "registry", "") or "ror").lower(),
        reason=reason,
    )
    result.setdefault("_ev_name_suggestion", {})[slot] = getattr(
        proposal,
        "value",
        None,
    )


def _keep_unit_construction(result: Any, slot: str, proposal: str | None) -> Any:
    """A dept proposal may not drop the unit word the record itself stated.

    The lanes reassemble a department that overflowed two SAP columns —
    "ENGINEERING Dept of Mechanical" / "Engineering" — and answer with the
    subject alone, "Mechanical Engineering". Tier 2 gets this right and says
    "Department of Mechanical Engineering"; the dept fall-through then adopts
    a bare name read off the faculty page and overwrites it. The record's own
    "Dept of" is discarded by a lane that was never asked to rule on it.

    Completion is closed and deterministic — `complete_unit_construction`
    takes the unit word and its preposition from the SUPPLIED value and can
    restore only what the record already said. It cannot invent one where the
    input had none.

    Admin desks are the stated exception, on the predicate the rest of the
    pipeline already uses: "Office of Purchasing" is not a draft of anything,
    and `has_no_canonical_form` is what §0, Tier 2 and the flag layer all read
    to leave those alone.
    """
    text = str(proposal or "").strip()
    if not text:
        return proposal
    supplied = _slot_input_value(result, slot)
    if not supplied:
        return proposal
    if has_no_canonical_form(supplied, result) or has_no_canonical_form(text, result):
        return proposal
    # The proposal must be the SUBJECT of the record's own construction and
    # nothing more. A lane that rewrote the unit rather than reassembling it
    # has produced a name of its own, and prefixing the record's unit word to
    # that composes a third thing neither of them said: 13356689 supplied
    # "College of Engr at Sugar land", the lane answered "UH Engineering at
    # Sugar Land" — already a complete name, qualified by the institution's
    # acronym instead of by "College of" — and completion made "College of UH
    # Engineering at Sugar Land". `introduces_nothing_new` against the
    # record's whole name block is the existing test for exactly this, and it
    # already understands acronym expansion, so "Engr" -> "Engineering"
    # passes and an introduced "UH" does not.
    block = " ".join(
        str(_slot_input_value(result, _s) or "").strip()
        for _s in NAME_SLOTS
        if str(_slot_input_value(result, _s) or "").strip()
    )
    if not introduces_nothing_new(block, text):
        return proposal
    completed = complete_unit_construction(supplied, text)
    if completed == text:
        return proposal
    logger.info(
        {
            "record_id": result.get("record_id"),
            "step": "dept_unit_construction_restored",
            "field": slot,
            "supplied": supplied,
            "proposal": text,
            "completed": completed,
        }
    )
    return completed


# ── Tier result application helpers ───────────────────────────────────────────


def _apply_tier2a(
    result: dict,
    tier2a: Tier2AResult,
    mode: str,
    deployment: str = "unknown",
) -> None:
    """Transfer Tier 2A outcome into the result dict."""
    result["tier_used"] = 2
    result["tier2_mode"] = tier2a.mode
    result["contact_used"] = True
    result["source"] = tier2a.source
    result["source_url"] = tier2a.source_url
    # Transient evidence for the domain ownership guard, should the domain end
    # up being derived from this page in finalise().
    result["_source_title"] = tier2a.source_title
    result["confidence"] = tier2a.confidence
    result["enrichment_status"] = tier2a.enrichment_status
    result["name2_match_result"] = tier2a.name2_match
    if tier2a.low_conf_unchanged:
        result.setdefault("_ev_low_conf_unchanged", set()).update(
            tier2a.low_conf_unchanged,
        )

    if tier2a.name2_enriched and tier2a.name2_enriched.strip():
        # `2A_population` means the slot was EMPTY and this value came from
        # the contact's own affiliation — the record never stated a
        # department, and what ships is an inference about the individual in
        # the Contact column. That is the same kind of claim `dept-via-lab`
        # exists to caveat (a parent inferred from a lab's page rather than
        # read from a stated department), so it is reported the same way.
        #
        # `2A_verification` is deliberately NOT marked: there the record
        # stated a department and this lane confirmed it, which is the
        # opposite situation — evidence for a value the record already had.
        if tier2a.mode == "2A_population":
            result["_ev_dept_via_person"] = True

        # One value, produced by three tools in sequence: the search that found
        # the contact's page, the fetch that retrieved it, and the model that
        # read the department off its structured elements.
        _write(
            result,
            "name2_enriched",
            tier2a.name2_enriched.strip(),
            llm_evidence(
                ("serp", "fetch", "llm_tier2a"),
                tier=2,
                prompt_version=TIER2A_PROMPT_VERSION,
                deployment=deployment,
                self_reported=tier2a.confidence,
                source_url=tier2a.source_url,
                rule_id=f"tier2a:{tier2a.mode}",
                extra={"name2_match": tier2a.name2_match},
            ),
        )
    # Only populate name3 if the input record originally had one.
    # Tier 2A opportunistically extracts groups/programs from the
    # contact's page — but we should not introduce a name3 the user
    # didn't ask for.
    if (
        tier2a.name3_enriched
        and tier2a.name3_enriched.strip()
        and result.get("name3_original")
        and str(result["name3_original"]).strip()
    ):
        result["name3_enriched"] = tier2a.name3_enriched.strip()
        # The one dept-slot write that does not go through `_write`, so the
        # one origin the funnel cannot record for itself.
        result.setdefault("_slot_origin", {})["name3"] = dept_block.ORIGIN_LLM


def _apply_tier3(
    result: dict,
    tier3: Tier3Result,
    deployment: str = "unknown",
) -> None:
    """Transfer Tier 3 outcome into the result dict."""
    result["tier_used"] = 3
    result["source"] = "LLM"
    result["confidence"] = tier3.confidence
    result["enrichment_status"] = tier3.enrichment_status

    # Which fields Tier 3 actually wrote. Tier 3 has no external evidence —
    # it relies entirely on the LLM's training data — so anything it writes
    # is an unverified inference regardless of the model's stated confidence.
    # Finalisation decides that; recording the fields is all that happens here.
    # A low-confidence run writes nothing, so this stays empty and the record
    # is described as unchanged instead.
    written: set[str] = result.setdefault("_ev_tier3_wrote", set())

    if tier3.success:
        if not (tier3.name1_suggestion and tier3.name1_suggestion.strip()):
            # The model was asked and returned nothing for this field. §1f
            # makes this the ONLY state in which "left exactly as supplied"
            # is a true sentence, so it is recorded rather than inferred.
            result.setdefault("_ev_llm_returned_null", set()).add("name1")
            counts = result.get("_name_counts")
            if counts is not None:
                counts["llm_returned_null"] += 1
        # THE ORIGIN INVARIANT, in the one slot `_write` does not cover.
        #
        # `_write` already refuses to re-attribute a DEPARTMENT slot whose
        # value did not change ("an origin may change only when the VALUE
        # changes"). Name 1 has no `_slot_origin` entry, so that guard never
        # reaches it, and a suggestion identical to the value already in the
        # slot still writes — replacing a registry producer with `llm_tier3`
        # at confidence 0.7 for the same string.
        #
        # Measured on 13342217: GLEIF wrote "Merck Sharp & Dohme Corp." under
        # `tier1-lei:name-verified` at confidence 1.0, Tier 3 proposed the
        # identical string with verdict "same", and the record shipped
        # `name1_provenance` = 'llm:provisional'. Nothing about the name was
        # less certain than before — provenance simply reported the weaker of
        # two sources, and a reviewer reading it would re-verify a name GLEIF
        # had already verified.
        #
        # Compared against the value in the SLOT, not `name1_original`: the
        # incumbent is whatever would be overwritten, which after a registry
        # lane is the registry's spelling rather than the record's. Folded on
        # whitespace and case only — `_same_value_folded`, the same predicate
        # `_write` asks — so a real edit ("... Inc" -> "... Inc.") still
        # writes and still re-attributes.
        #
        # Only the name1 write is declined. The department slots below are a
        # separate question and are applied exactly as before.
        name1_is_incumbent = bool(
            tier3.name1_suggestion and tier3.name1_suggestion.strip()
        ) and _same_value_folded(
            tier3.name1_suggestion.strip(),
            result.get("name1_enriched") or result.get("name1_original"),
        )
        if name1_is_incumbent:
            logger.info(
                "[%s] Tier 3: name1 suggestion matches the incumbent (%r) — "
                "keeping it and its provenance",
                result.get("record_id"),
                result.get("name1_enriched") or result.get("name1_original"),
            )
        if tier3.name1_suggestion and tier3.name1_suggestion.strip() and not name1_is_incumbent:
            suggestion = tier3.name1_suggestion.strip()
            # §2 — the one gate. It used to be `canonical_preserves_identity`,
            # a boolean that collapsed "this is another entity" and "the
            # record states codes this name does not repeat" into a single
            # rejection. "VA MC West LA Visn 22" → "VA Greater Los Angeles
            # Healthcare System" is the second of those, and it was discarded
            # as though it were the first — the record then shipped its raw
            # input saying the canonical form could not be established, about
            # a form Tier 3 had just established.
            original_name1 = result.get("name1_original")
            decision = name_gate.evaluate(
                result,
                "name1",
                suggestion,
                incumbent=original_name1,
                street=result.get("street1_original"),
                country=result.get("country_region_key") or result.get("country"),
                settings=_settings_for(result),
            )
            if decision.allow:
                _write(
                    result,
                    "name1_enriched",
                    suggestion,
                    llm_evidence(
                        ("llm_tier3",),
                        tier=3,
                        prompt_version=TIER3_PROMPT_VERSION,
                        deployment=deployment,
                        self_reported=tier3.confidence,
                        rule_id="tier3:name1_suggestion",
                        extra={
                            "input_value": original_name1,
                            "verdict": decision.verdict,
                        },
                    ),
                )
                written.add("name1")
                result.setdefault("_ev_name_verdict", {})["name1"] = decision.verdict
                counts = result.get("_name_counts")
                if counts is not None:
                    counts["llm_name_written"] += 1
                    if decision.verdict == VERDICT_UNDECIDABLE:
                        counts["flagged_undecidable"] += 1
                    if tier3.confidence == "low":
                        counts["flagged_low"] += 1
            else:
                # Refused, and SAID so. The candidate goes to the flag detail
                # rather than into a log line no reviewer reads.
                result.setdefault("_ev_name_suggestion", {})["name1"] = (
                    decision.suggestion or suggestion
                )
                _note_suggestion(
                    result,
                    field="name1",
                    value=decision.suggestion or suggestion,
                    lane="llm",
                    reason=str(decision.reason or "refused"),
                )
                counts = result.get("_name_counts")
                if counts is not None:
                    counts["suggestion_only"] += 1
                logger.warning(
                    "[%s] Tier 3: REJECTED name1 '%s' → '%s' (%s)",
                    result.get("record_id"),
                    original_name1,
                    suggestion,
                    decision.reason,
                )
        # Every department slot takes its suggestion the same way. Name 2
        # additionally records that Tier 3 authored it, because finalisation
        # drops a Tier-3-invented department when the input slot was blank
        # and the model was not certain — the same doubt applies to the
        # slots below it, so they are marked too.
        for slot in DEPT_SLOTS:
            suggestion = getattr(tier3, f"{slot}_suggestion", None)
            if suggestion and suggestion.strip():
                # Identity guard, the department-slot half of the one Name 1
                # has carried since Fix 2. A slot the record FILLED states a
                # unit; Tier 3 is asked to canonicalise its wording, not to
                # answer with a different unit. Without this, "Edwards Air
                # Force Base" shipped as "412th Test Wing" — a real unit at
                # that base, inferred from the model's training data, stated
                # nowhere in the record and contradicting what the source
                # system said. `unverified-inference` flagged it, but the
                # invented value was already in the output field.
                #
                # Only a POPULATED slot is guarded. A blank slot has no
                # identity to preserve and inventing into one is a feature
                # the prompt deliberately asks for; finalise §6c is what
                # governs that case, and it is untouched here.
                #
                # `canonical_preserves_identity` is NOT the test: it is tuned
                # for company names and rejects "Engineering" → "Department
                # of Engineering" along with everything else Tier 3 legitimately
                # does here. `subject_preserved` asks the narrower question
                # Tier 2 already asks of its own medium-confidence answers.
                original = _slot_input_value(result, slot)
                # A DBA-marked slot is compared on its payload, for the reason
                # `name_gate.evaluate` gives: the marker and the SAP
                # abbreviation are tokens no canonical name accounts for, and
                # neither says which unit the record names. The shipped value
                # is untouched — UC 11 restores the marker in finalise.
                _dba_here = (result.get("_dba_values") or {}).get(slot)
                _payload = dba_payload(_dba_here) if _dba_here else None
                _compare_against = _payload if _payload and _dba_here == original else original
                if original and not subject_preserved(_compare_against, suggestion):
                    # No write, so the slot stays None and finalise's
                    # department passthrough restores the input value with
                    # `input`, not `llm`, provenance — the same end state as
                    # Tier 3 having declined to answer, which is exactly what
                    # a rejected answer means.
                    logger.warning(
                        "[%s] Tier 3: REJECTED %s '%s' → '%s' "
                        "(different unit — subject not preserved)",
                        result.get("record_id"),
                        slot,
                        original,
                        suggestion.strip(),
                    )
                    continue
                _write(
                    result,
                    f"{slot}_enriched",
                    suggestion.strip(),
                    llm_evidence(
                        ("llm_tier3",),
                        tier=3,
                        prompt_version=TIER3_PROMPT_VERSION,
                        deployment=deployment,
                        self_reported=tier3.confidence,
                        rule_id=f"tier3:{slot}_suggestion",
                    ),
                )
                result[f"_{slot}_from_tier3"] = True
                written.add(slot)

    # Tier 3 is the last resort. A field it was asked about and declined to
    # write leaves the pipeline holding exactly what the record supplied, with
    # nothing having confirmed it — 8f's other half. A field an earlier tier
    # already rewrote is excluded: that value was settled before Tier 3 ran.
    #
    # Name 1 is NOT marked here since Fix 2. "Tier 3 declined to rewrite it" is
    # one of several ways to arrive at a retained Name 1, and marking only the
    # ones Tier 3 saw is exactly what made two records with the same evidence
    # get different treatment. The decision moved to finalise, where it is
    # taken once from the settled record — see enrichment/output/unchanged_state.py.
    # The department slots keep this marker: there is no corroborating evidence
    # class for a unit name, so there is nothing for a three-state split to
    # read.
    unchanged: set[str] = result.setdefault("_ev_low_conf_unchanged", set())
    for field in DEPT_SLOTS:
        if field in written:
            continue
        enriched = result.get(f"{field}_enriched")
        original = result.get(f"{field}_original")
        if enriched and (
            str(enriched).strip().casefold() != str(original or "").strip().casefold()
        ):
            continue
        unchanged.add(field)


# ── The Sol resolver: per-record state ────────────────────────────────────────


class _SolRestart(Exception):
    """The record call decided something the rules had left open and that
    changes what the registries are asked: a name line continues the line
    above it, or a line is a person's name. The record is run again from the
    top with the decision in hand, once (see :meth:`Orchestrator._enrich_single`).
    """


@dataclasses.dataclass
class _SolContext:
    """What the Sol resolver knows about one record, across both passes."""

    #: The one record call's answer, once it has been asked.
    answer: sol.SolAnswer | None = None
    #: A call with web search has been made for this record.
    search_asked: bool = False
    #: The record is on its second pass (decisions injected, no restart).
    restarted: bool = False
    #: Pairs the rule gate could not decide on this pass.
    undecided_pairs: list[tuple[str, str]] = dataclasses.field(default_factory=list)
    #: ``(upper slot, lower slot) -> one name?`` for the pairs the record
    #: call was asked about. Slots are the SUPPLIED block's, which is the same
    #: on both passes.
    overflow: dict[tuple[str, str], bool] = dataclasses.field(default_factory=dict)
    #: The plain names preprocessing could not classify on this pass.
    suspicious: list[str] = dataclasses.field(default_factory=list)
    #: ``lowercased name -> is a person`` from the record call.
    persons: dict[str, bool] = dataclasses.field(default_factory=dict)
    #: ``street-line leftover -> (class, confidence)`` from the address
    #: stage's street-line question. The stage runs early (to find a
    #: department in a street line) and again at the end; each leftover is
    #: asked about once, across both runs and both passes.
    address_memo: dict[str, tuple[str, float]] = dataclasses.field(
        default_factory=dict,
    )


#: Characters of page text kept either side of a name, as the evidence line.
_SOL_NAME_WINDOW = 120
#: Pages of one answer fetched to check it (the grounded lane's budget).
_SOL_MAX_VERIFY_FETCHES = 3
#: Characters kept of a page fetched to check an answer. The pipeline's page
#: budget cuts a page off before its footer, where a legal name usually is.
_SOL_VERIFY_PAGE_CHARS = 200_000


def _sol_page_text(page: Any) -> str:
    """Everything a fetched page says, for the "is the name written on it"
    check: title, main heading, body and footer."""
    if page is None:
        return ""
    return " ".join(
        str(part)
        for part in (
            getattr(page, "page_title", ""),
            getattr(page, "h1", ""),
            getattr(page, "body_text", ""),
            getattr(page, "footer_text", ""),
        )
        if part
    )


def _sol_name_window(text: str, name: str) -> str:
    """The passage of *text* that states *name* (case and punctuation
    ignored), or ''. This is the code check "the page names the organisation":
    the model's answer is only evidence when our own fetch finds it written."""
    words = [re.escape(w) for w in re.findall(r"\w+", name or "")]
    if not words or not text:
        return ""
    match = re.search(r"[\W_]*".join(words), text, re.IGNORECASE)
    if not match:
        return ""
    start = max(0, match.start() - _SOL_NAME_WINDOW)
    return " ".join(text[start : match.end() + _SOL_NAME_WINDOW].split())


def _sol_fold(value: Any) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", str(value or "").casefold()))


# ── Orchestrator ──────────────────────────────────────────────────────────────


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
