"""Application configuration loaded from environment variables.

For local development, set ENV=local to auto-load a .env file via python-dotenv.
In production (Azure Functions), environment variables are set via Application Settings.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field

import certifi
from dotenv import load_dotenv

# Always attempt to load .env — the file may not exist in production
# (Azure Functions uses Application Settings instead), and load_dotenv()
# silently no-ops when the file is missing.  The old conditional
# `if os.getenv("ENV") == "local"` was a chicken-and-egg bug: ENV=local
# lived inside the .env file that hadn't been loaded yet.
load_dotenv()

logger = logging.getLogger(__name__)


def _sanitize_ssl_env() -> None:
    """Override bogus SSL_CERT_FILE / REQUESTS_CA_BUNDLE env vars at
    process startup.

    Windows corp environments often pre-set these to a placeholder
    path (e.g. ``C:\\path\\to\\corp-ca-bundle.pem``) that doesn't
    actually exist. Every library that uses ``requests`` (SerpAPI,
    page fetching, etc.) then fails with::

        OSError: Could not find a suitable TLS CA certificate bundle,
        invalid path: …

    The ROR client, OpenAI client, and PageFetcher already work
    around this by passing ``verify=certifi.where()`` explicitly,
    but third-party SDKs we don't control (e.g. ``serpapi``) can't
    be patched the same way. Overriding the env vars here makes the
    workaround global.

    On a TLS-inspecting corporate VPN, certifi alone is not enough — the
    inspected hosts present certs signed by the corp CA. So when a corp CA
    bundle is configured (``AZURE_OPENAI_CA_BUNDLE``, e.g. certifi + corp
    roots), prefer it as the replacement so every requests-based client
    (ROR, SerpAPI, page fetch) survives the VPN too. Fall back to certifi
    when no corp bundle is available.
    """
    certifi_path = certifi.where()
    corp_bundle = os.environ.get("AZURE_OPENAI_CA_BUNDLE")
    replacement = corp_bundle if (corp_bundle and os.path.isfile(corp_bundle)) else certifi_path
    for var in ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE"):
        current = os.environ.get(var)
        if current and not os.path.isfile(current):
            os.environ[var] = replacement
            logger.warning(
                "%s pointed to non-existent path %r; overriding to %s",
                var,
                current,
                replacement,
            )


_sanitize_ssl_env()


def _bool(val: str | None, default: bool = False) -> bool:
    if val is None:
        return default
    return val.strip().lower() in ("true", "1", "yes")


def _cache_dir(override_var: str, subdir: str) -> str:
    """Resolve one evidence-cache namespace directory.

    An explicit per-namespace variable wins (``PAGE_FIXTURE_DIR`` and
    ``WIKIDATA_FIXTURE_DIR`` predate the shared root and their recordings are
    already committed under those paths). Otherwise the namespace is a
    subdirectory of ``EVIDENCE_CACHE_DIR``, so moving the whole cache is one
    variable rather than five. An empty root means memory-only and must not
    become an absolute ``/subdir``.
    """
    explicit = os.getenv(override_var)
    if explicit is not None:
        return explicit
    root = os.getenv("EVIDENCE_CACHE_DIR", "tests/fixtures").strip().rstrip("/\\")
    return f"{root}/{subdir}" if root else ""


# ── LLM provider ─────────────────────────────────────────────────────────────
# Two ways to reach the model, chosen from what is configured:
#   * Azure OpenAI — when AZURE_OPENAI_API_KEY *and* AZURE_OPENAI_ENDPOINT are
#     set. Exactly the historical behaviour: AZURE_OPENAI_DEPLOYMENT,
#     AZURE_OPENAI_API_VERSION, the same cache keys.
#   * OpenAI direct (api.openai.com) — otherwise, when OPENAI_API_KEY is set.
#     The model is OPENAI_MODEL; OPENAI_BASE_URL optionally overrides the URL.
#   * Anthropic (Claude) — only when neither of the above is configured and
#     ANTHROPIC_API_KEY is set. The model is ANTHROPIC_MODEL (dedup too, unless
#     ANTHROPIC_MODEL_DEDUP is set); see clients/llm/anthropic_client.py.
# Azure wins whenever more than one is configured, then OpenAI direct.
AZURE = "azure"
OPENAI = "openai"
ANTHROPIC = "anthropic"
DEFAULT_ANTHROPIC_MODEL = "claude-opus-5-5"


def llm_provider() -> str | None:
    """``"azure"``, ``"openai"``, ``"anthropic"`` or None (nothing configured)."""
    if (
        os.getenv("AZURE_OPENAI_API_KEY", "").strip()
        and os.getenv("AZURE_OPENAI_ENDPOINT", "").strip()
    ):
        return AZURE
    if os.getenv("OPENAI_API_KEY", "").strip():
        return OPENAI
    if os.getenv("ANTHROPIC_API_KEY", "").strip():
        return ANTHROPIC
    return None


def llm_model(purpose: str = "default") -> str:
    """The model to call: the Azure *deployment* name, or the OpenAI / Anthropic
    *model* name. ``purpose="dedup"`` honours the dedup-specific overrides."""
    provider = llm_provider()
    if provider == ANTHROPIC:
        if purpose == "dedup" and os.getenv("ANTHROPIC_MODEL_DEDUP", "").strip():
            return os.environ["ANTHROPIC_MODEL_DEDUP"].strip()
        return os.getenv("ANTHROPIC_MODEL", "").strip() or DEFAULT_ANTHROPIC_MODEL
    if provider == OPENAI:
        if purpose == "dedup" and os.getenv("OPENAI_MODEL_DEDUP"):
            return os.environ["OPENAI_MODEL_DEDUP"]
        return os.getenv("OPENAI_MODEL") or "gpt-5.4"
    if purpose == "dedup" and os.getenv("AOAI_DEPLOYMENT_DEDUP"):
        return os.environ["AOAI_DEPLOYMENT_DEDUP"]
    return os.getenv("AZURE_OPENAI_DEPLOYMENT") or "gpt-5.4"


# ── Environment variable validation ──────────────────────────────────────────

#: One of the two LLM providers must be configured (see llm_provider).
REQUIRED_VARS = [
    "AZURE_OPENAI_API_KEY",
    "AZURE_OPENAI_ENDPOINT",
]

OPTIONAL_VARS_WITH_DEFAULTS = {
    "AZURE_OPENAI_DEPLOYMENT": "gpt-5.4",
    # OpenAI direct — used only when Azure is not configured (see llm_provider).
    "OPENAI_MODEL": "gpt-5.4",
    "OPENAI_BASE_URL": "",
    # Anthropic — used only when neither Azure nor OpenAI is configured.
    "ANTHROPIC_MODEL": DEFAULT_ANTHROPIC_MODEL,
    "ROR_API_BASE": "https://api.ror.org/v2/organizations",
    "ROR_CONFIDENCE_THRESHOLD": "0.8",
    "LEI_LOOKUP_ENABLED": "true",
    "GLEIF_API_BASE": "https://api.gleif.org/api/v1",
    "GLEIF_TIMEOUT_SECONDS": "15",
    "LEI_NAME_MATCH_THRESHOLD": "88",
    "LEI_MAX_RETRIES": "2",
    "DOMAIN_NAME_MATCH_THRESHOLD": "82",
    "DOMAIN_OWNERSHIP_GUARD_ENABLED": "true",
    "FUZZY_MATCH_THRESHOLD": "80",
    # The name-acceptance rework (§1). Off restores the legacy gates — the
    # `confidence=="high"` floors, the binary identity guard, the
    # established-nothing passthrough — so the thesis can A/B the two
    # acceptance policies against one batch without two checkouts.
    "LLM_FALLBACK_AUTHORITATIVE": "true",
    # Whether an `undecidable` verdict WRITES (flagged `unverified-inference`,
    # one steward click from a revert) or is held back as a suggestion. On is
    # the policy the rework argues for; off narrows writes to `same` only.
    "UNDECIDABLE_WRITES": "on",
    "MAX_PAGE_CONTENT_CHARS": "3000",
    "DEFAULT_MAX_CONCURRENCY": "5",
    # Golden-record election: a duplicate merge whose adjudication confidence is
    # below this is reported as a low_confidence_merge issue; the election
    # itself is unchanged. Retuning it never re-runs the LLM — scoring reads
    # the confidence persisted by clustering.
    "CONFIDENCE_MERGE_THRESHOLD": "0.95",
    # Dedup candidate NOMINATION (residue pass). A pair of signatures becomes an
    # LLM adjudication candidate when suffix-stripped name similarity (Jaro-
    # Winkler) reaches NAME_CANDIDATE_THRESHOLD, or token-set Jaccard reaches
    # TOKEN_CANDIDATE_THRESHOLD, or their ROR/LEI converge. Nomination never
    # merges — the LLM verdict decides. MAX_CANDIDATES_PER_BLOCK caps LLM calls
    # per block; over the cap the block routes to manual_review.
    "NAME_CANDIDATE_THRESHOLD": "0.85",
    "TOKEN_CANDIDATE_THRESHOLD": "0.6",
    "MAX_CANDIDATES_PER_BLOCK": "50",
    "PAGE_FETCH_TIMEOUT_SECONDS": "10",
    # Fix 3 — page-read corroborator.
    "PAGE_CORROBORATION_ENABLED": "true",
    "PAGE_NAME_MATCH_THRESHOLD": "88",
    "PAGE_READ_TIMEOUT_SECONDS": "8",
    # Fix B — the shared evidence cache.
    "EVIDENCE_CACHE_DIR": "tests/fixtures",
    "CACHE_FROZEN": "false",
    "PAGE_FIXTURE_DIR": "tests/fixtures/page_reads",
    "PAGE_FIXTURE_REPLAY_ONLY": "false",
    "PAGE_EXTRACT_FEEDS_RETRY": "false",
    # Wikidata crosswalk lane (enrichment/registries/wikidata.py).
    "WIKIDATA_ENABLED": "true",
    "WIKIDATA_DOMAIN_CORROBORATION": "true",
    "WIKIDATA_API_BASE": "https://www.wikidata.org/w/api.php",
    "WIKIDATA_CONTACT": "",
    "WIKIDATA_TIMEOUT_SECONDS": "10",
    "WIKIDATA_MAX_RETRIES": "2",
    "WIKIDATA_SEARCH_LIMIT": "5",
    "WIKIDATA_FIXTURE_DIR": "tests/fixtures/wikidata",
    "WIKIDATA_FIXTURE_REPLAY_ONLY": "false",
    "WIKIDATA_RECORD_UNAVAILABLE": "false",
    "WIKIDATA_TRACE": "false",
    "LIVENESS_ENABLED": "true",
    "LIVENESS_ROR_PROBE_ENABLED": "true",
    "LIVENESS_REDIRECT_CHECK_ENABLED": "true",
    "LIVENESS_REDIRECT_NAME_THRESHOLD": "60",
    "MOCK_EXTERNAL_CALLS": "false",
    "ENV": "production",
    "LOG_LEVEL": "INFO",
    "DEPT_PROBE_CROSS_DOMAIN": "false",
    # Diagnostic-only: when true, the Path B / Path C website resolver emits a
    # structured per-candidate JSON trace on the `enrichment.trace.website`
    # logger. Purely additive — resolution behaviour is unchanged. Default off.
    "WEBSITE_TRACE": "false",
    # Diagnostic-only: when true, the Tier 1 re-lookup after canonicalisation
    # emits one structured JSON line per finalised record on the
    # `enrichment.trace.retry` logger — whether the retry was reached, why it
    # was skipped, which registries it queried, which guards rejected what.
    # Purely additive — retry behaviour is unchanged. Default off.
    "RETRY_TRACE": "false",
    # VAT ID validation against VIES (vat/vies_client.py, POST /api/validate/vat).
    "VIES_API_BASE": "https://ec.europa.eu/taxation_customs/vies/rest-api",
    "VIES_TIMEOUT_SECONDS": "15",
    "VIES_MAX_ATTEMPTS": "3",
    "VIES_BACKOFF_SECONDS": "1.0",
    "VIES_MAX_CONCURRENCY": "1",
    "VIES_MIN_INTERVAL_MS": "500",
    "VIES_REQUESTER_VAT": "",
}


def validate_env() -> None:
    """Warn about missing required environment variables at startup.

    Does not raise — allows the app to start so health checks still work,
    but LLM calls will fail until the variables are set.
    """
    provider = llm_provider()
    if provider is None:
        logger.warning(
            "No LLM provider configured: set AZURE_OPENAI_API_KEY + "
            "AZURE_OPENAI_ENDPOINT (Azure OpenAI), OPENAI_API_KEY (OpenAI "
            "direct) or ANTHROPIC_API_KEY (Anthropic). LLM calls will fail "
            "until one is set. Copy .env.example "
            "to .env and fill in values."
        )
    else:
        logger.info("LLM provider: %s (model/deployment %s)", provider, llm_model())

    serpapi_key = os.getenv("SERPAPI_KEY", "").strip()
    if serpapi_key:
        logger.info("Search provider: SerpAPI (key configured)")
    else:
        logger.warning(
            "SERPAPI_KEY is not set — falling back to DuckDuckGo. "
            "DuckDuckGo returns lower-quality results. "
            "Set SERPAPI_KEY in .env for better department search."
        )


# ── Settings dataclass ───────────────────────────────────────────────────────


@dataclass(frozen=True)
class Settings:
    """Immutable snapshot of all configuration values."""

    # LLM — Azure OpenAI when configured, otherwise OpenAI direct, otherwise
    # Anthropic (llm_provider). The field names predate the other providers.
    openai_api_key: str = field(
        default_factory=lambda: {
            AZURE: os.getenv("AZURE_OPENAI_API_KEY", ""),
            ANTHROPIC: os.getenv("ANTHROPIC_API_KEY", ""),
        }.get(llm_provider(), os.getenv("OPENAI_API_KEY", ""))
    )
    azure_openai_endpoint: str = field(
        default_factory=lambda: os.getenv("AZURE_OPENAI_ENDPOINT", "")
    )
    #: The Azure deployment or the OpenAI / Anthropic model, whichever is in use.
    openai_model: str = field(default_factory=llm_model)

    # Search
    serpapi_key: str = field(default_factory=lambda: os.getenv("SERPAPI_KEY", ""))
    # VAT missing-ID lookup. When False (default) the grounded engine
    # (SerpAPI + page read) never runs — not as a mode, not side by side,
    # not as a fallback — and every lookup is llm_web. True allows all three;
    # llm_web then falls back to it when the model's web search is unavailable.
    vat_grounded_fallback: bool = field(
        default_factory=lambda: _bool(os.getenv("VAT_GROUNDED_FALLBACK"), default=False)
    )
    # VAT missing-ID lookup: when the web result is not AUTO_ACCEPT, look the
    # entity up in the public Peppol Directory (vat/peppol.py). Never called
    # under MOCK_EXTERNAL_CALLS.
    vat_peppol_enabled: bool = field(
        default_factory=lambda: _bool(os.getenv("VAT_PEPPOL_ENABLED"), default=True)
    )
    # VAT llm_web cost limits (vat/lookup_web.py, vat/llm_cache.py). Hard
    # limits, enforced in code and stated in the prompt.
    #: How the searches are made: "hybrid" (search 1 built by code, search 2
    #: by the model, pages fetched and cut by our code, the model reads them)
    #: or "model" (the model searches and opens pages itself, Step X).
    vat_web_query_mode: str = field(
        default_factory=lambda: os.getenv("VAT_WEB_QUERY_MODE", "hybrid").strip().lower()
    )
    #: Web searches per entity. A page opened is not a search.
    vat_web_max_searches: int = field(
        default_factory=lambda: int(os.getenv("VAT_WEB_MAX_SEARCHES", "2"))
    )
    #: "model" mode only: pages the model may open itself, on top of the
    #: searches (the API caps searches + opens together at their sum).
    vat_web_max_opens: int = field(default_factory=lambda: int(os.getenv("VAT_WEB_MAX_OPENS", "3")))
    #: "hybrid" mode: characters around each USt-IdNr / VAT / Impressum
    #: mention given to the reader, and the total kept per page.
    vat_web_section_window: int = field(
        default_factory=lambda: int(os.getenv("VAT_WEB_SECTION_WINDOW", "1500"))
    )
    vat_web_sections_chars: int = field(
        default_factory=lambda: int(os.getenv("VAT_WEB_SECTIONS_CHARS", "12000"))
    )
    #: Pages our own code fetches per entity, and the characters kept of each
    #: after HTML stripping (the VAT / Impressum / procurement section first).
    vat_web_max_fetches: int = field(
        default_factory=lambda: int(os.getenv("VAT_WEB_MAX_FETCHES", "4"))
    )
    #: "hybrid" (Step AF-2): an entity whose search-1 results show at least
    #: VAT_WEB_MANY_OWN_HOSTS of its own hosts gets this many fetches instead.
    vat_web_max_fetches_many_hosts: int = field(
        default_factory=lambda: int(os.getenv("VAT_WEB_MAX_FETCHES_MANY_HOSTS", "6"))
    )
    vat_web_many_own_hosts: int = field(
        default_factory=lambda: int(os.getenv("VAT_WEB_MANY_OWN_HOSTS", "3"))
    )
    #: "hybrid": links followed per entity on an own host (Impressum,
    #: Steuern, Lieferanten …), on top of the fetches.
    vat_web_max_follows: int = field(
        default_factory=lambda: int(os.getenv("VAT_WEB_MAX_FOLLOWS", "2"))
    )
    vat_web_page_chars: int = field(
        default_factory=lambda: int(os.getenv("VAT_WEB_PAGE_CHARS", "8000"))
    )
    vat_web_reasoning_effort: str = field(
        default_factory=lambda: os.getenv("VAT_WEB_REASONING_EFFORT", "medium")
    )
    #: Output cap of the search call, reasoning included.
    vat_web_max_output_tokens: int = field(
        default_factory=lambda: int(os.getenv("VAT_WEB_MAX_OUTPUT_TOKENS", "1500"))
    )
    #: First wait before retrying a model call that got HTTP 429 / 5xx with no
    #: Retry-After; doubled per retry, at most 60 s (vat/llm_cache.py).
    vat_web_retry_backoff_seconds: float = field(
        default_factory=lambda: float(os.getenv("VAT_WEB_RETRY_BACKOFF_SECONDS", "5"))
    )
    #: Retries of a model call after HTTP 429 / 5xx (all waits together at
    #: most 180 s). The calls are paced to the quota first (vat/rate_limit.py:
    #: VAT_AZURE_TPM / VAT_AZURE_RPM, per deployment VAT_AZURE_TPM_<NAME>,
    #: else Azure's x-ratelimit headers; VAT_AZURE_QUOTA_SHARE 0.85).
    vat_azure_max_retries: int = field(
        default_factory=lambda: int(os.getenv("VAT_AZURE_MAX_RETRIES", "6"))
    )
    #: Large uploads as jobs (vat/jobs.py): the job folders (the
    #: Function's persistent /home storage on Azure), rows per chunk.
    vat_job_dir: str = field(default_factory=lambda: os.getenv("VAT_JOB_DIR", "logs/vat_jobs"))
    vat_job_chunk_rows: int = field(
        default_factory=lambda: int(os.getenv("VAT_JOB_CHUNK_ROWS", "200"))
    )
    #: Seconds a job's worker lease lasts without renewal; after that the
    #: timer trigger takes the job over.
    vat_job_lease_seconds: int = field(
        default_factory=lambda: int(os.getenv("VAT_JOB_LEASE_SECONDS", "900"))
    )
    #: /enrich as a job (services/enrichment_jobs.py): the job folders. On
    #: Azure point it at persistent, shared storage (/home/...), so a poll
    #: that lands on another instance, or after a restart, finds the job.
    enrich_job_dir: str = field(
        default_factory=lambda: os.getenv("ENRICH_JOB_DIR", "logs/enrich_jobs")
    )
    #: Seconds without a heartbeat after which a running job counts as
    #: orphaned (its worker restarted) and the next poll runs it again.
    enrich_job_lease_seconds: int = field(
        default_factory=lambda: int(os.getenv("ENRICH_JOB_LEASE_SECONDS", "300"))
    )
    #: Finished job folders older than this are deleted (hours).
    enrich_job_keep_hours: int = field(
        default_factory=lambda: int(os.getenv("ENRICH_JOB_KEEP_HOURS", "168"))
    )
    #: Stop issuing model calls once the run's cost passes this (USD; 0 = no
    #: limit). Cost is tokens plus search calls, from the API usage fields
    #: and the price table (vat/costs.py).
    vat_web_budget_usd: float = field(
        default_factory=lambda: float(os.getenv("VAT_WEB_BUDGET_USD", "0"))
    )
    #: The price table (config/vat_prices.yaml when empty).
    vat_prices_file: str = field(default_factory=lambda: os.getenv("VAT_PRICES_FILE", ""))
    #: The deployment the calls are priced as (the LLM deployment when empty).
    vat_price_deployment: str = field(default_factory=lambda: os.getenv("VAT_PRICE_DEPLOYMENT", ""))
    #: The small model for the VAT helper calls (ranking, Name-2 classifier),
    #: run with reasoning minimal; search and reading stay on the LLM deployment.
    vat_helper_model: str = field(
        default_factory=lambda: os.getenv("VAT_HELPER_MODEL", "MDM-Apoorva-gpt-5.4-mini")
    )
    #: Hybrid mode's page order: "model" (the helper model ranks the results,
    #: rule 8 for the rest and on failure) or "heuristic" (rule 8 alone).
    vat_web_ranking: str = field(default_factory=lambda: os.getenv("VAT_WEB_RANKING", "model"))
    #: The Name-2 classifier on the helper model (rule 10b).
    vat_name2_classifier: bool = field(
        default_factory=lambda: _bool(os.getenv("VAT_NAME2_CLASSIFIER"), default=True)
    )
    #: The last-step directory search on unternehmensverzeichnis.org (rule 17).
    vat_aggregator_fallback: bool = field(
        default_factory=lambda: _bool(os.getenv("VAT_AGGREGATOR_FALLBACK"), default=True)
    )
    #: Step AH: follow the operator / Träger / parent a legal notice names to
    #: its Impressum (one fetch; a number there is PARENT_ENTITY_CANDIDATE).
    vat_web_operator_follow: bool = field(
        default_factory=lambda: _bool(os.getenv("VAT_WEB_OPERATOR_FOLLOW"), default=True)
    )
    #: Step AH: an own host answered with no number: one site: search for the
    #: USt-IdNr on it, as search 2 (PDFs allowed).
    #: An own host that answered but showed no Impressum: its probe also tries
    #: the language and file variants (/de-de/impressum, /impressum.html,
    #: /legal-notice …), still one fetch of the budget. Off until tested
    #: (2026-11-13: 4 of 18 "no website" rows had a site whose Impressum the
    #: two root probes missed).
    vat_web_extended_probes: bool = field(
        default_factory=lambda: _bool(os.getenv("VAT_WEB_EXTENDED_PROBES"), default=False)
    )
    vat_web_site_search: bool = field(
        default_factory=lambda: _bool(os.getenv("VAT_WEB_SITE_SEARCH"), default=True)
    )
    #: Step AL: a candidate on a page in another town that names another or a
    #: similar company (Name_Check SIMILAR / DIFFERENT_NAME) is withdrawn:
    #: NOT_FOUND:ONLY_OTHER_COMPANY_FOUND, the number in VAT_Withdrawn_*. The
    #: same name in another town stays a review candidate. Off since
    #: 2026-11-13: in the reviewer's 80-row check it would have withdrawn 14
    #: numbers, 9 of them right (branches, departments, public bodies).
    vat_reject_other_name_other_town: bool = field(
        default_factory=lambda: _bool(os.getenv("VAT_REJECT_OTHER_NAME_OTHER_TOWN"), default=False)
    )
    #: Step AL: an entity with a legal form whose search 1 (name + town)
    #: gives no candidate in SAP's town gets one more search by its exact
    #: legal name, without the town, instead of the model's search 2. Off
    #: until Step AL's results show its hit rate and cost.
    vat_exact_name_search: bool = field(
        default_factory=lambda: _bool(os.getenv("VAT_EXACT_NAME_SEARCH"), default=False)
    )
    #: Which rows the missing-VAT lookup runs on when a request / run does not
    #: say (``scope``): off (default) only rows with no VAT Registration No.;
    #: on every row, VAT ID or not, each proposal compared with the SAP value.
    #: Rows outside Country/Region Key DE are never looked up.
    vat_lookup_all_rows: bool = field(
        default_factory=lambda: _bool(os.getenv("VAT_LOOKUP_ALL_ROWS"), default=False)
    )
    #: The research log columns (VAT_Log_*: search name, queries, hosts, pages
    #: …) and VAT_Found_Entity_Status (dissolved, merged, a parent's or
    #: sibling's number …) on every looked-up row. Read from what the lookup
    #: gathered: no extra call, no cost. Off by default since the reviewer's
    #: columns (2026-11-08); on, they follow them.
    vat_log_columns: bool = field(
        default_factory=lambda: _bool(os.getenv("VAT_LOG_COLUMNS"), default=False)
    )
    #: Which result columns are written after the input (vat/validate.py
    #: select_output): ``review`` (default) — the reviewer's columns
    #: (vat/review_columns.py) and the cost columns; ``full`` — those, then
    #: every technical column (VAT_Found_*, the VIES check of SAP's own VAT ID).
    vat_output_columns: str = field(
        default_factory=lambda: (
            os.getenv("VAT_OUTPUT_COLUMNS", "review").strip().lower() or "review"
        )
    )
    #: Step AG: after the hybrid lookup, the agentic pass (vat/lookup_agent.py)
    #: on the rows still NOT_FOUND / LOOKUP_INCOMPLETE. Off by default; the
    #: endpoints take ``agent_pass`` per request, the runner ``--agent-pass``.
    vat_agent_pass: bool = field(
        default_factory=lambda: _bool(os.getenv("VAT_AGENT_PASS"), default=False)
    )
    #: The agent pass's own stop limit per run / request, in USD (Step AG: 8).
    vat_agent_budget_usd: float = field(
        default_factory=lambda: float(os.getenv("VAT_AGENT_BUDGET_USD", "8"))
    )
    #: Ask VIES inside the lookup, per candidate (the behaviour before Step
    #: AF-2). Off: a candidate leaves the lookup PENDING and the queue
    #: (vat/vies_retry.py) verifies it in batches at the end of the run.
    vat_vies_in_lookup: bool = field(
        default_factory=lambda: _bool(os.getenv("VAT_VIES_IN_LOOKUP"), default=False)
    )
    # When False (default) the department-domain probe issues at most one
    # SERP call (the site-restricted query). The cross-domain fallback
    # query — which catches departments hosted on a separate brand domain
    # (e.g. hopkinsmedicine.org) — only runs when this is enabled, so the
    # common case stays at one SERP call per record.
    dept_probe_cross_domain: bool = field(
        default_factory=lambda: _bool(os.getenv("DEPT_PROBE_CROSS_DOMAIN"), default=False)
    )

    # ROR
    ror_api_base: str = field(
        default_factory=lambda: os.getenv("ROR_API_BASE", "https://api.ror.org/v2/organizations")
    )
    # FIX(Bug 1): single confidence threshold for all record types.
    # Was: separate 0.8 for institutions, 0.9 for companies.
    ror_confidence_threshold: float = field(
        default_factory=lambda: float(os.getenv("ROR_CONFIDENCE_THRESHOLD", "0.8"))
    )

    # ── The Sol resolver (enrichment/pipeline/sol_resolver.py) ────────────────────
    # Which design resolves what the rules and the registries leave open.
    #   "sol"    — rules, then registries, then ONE record call to the
    #              web-search model (2 searches + 2 page opens), answers
    #              checked in code. Departments keep the SerpAPI lane, asked
    #              on the organisation's own site first.
    #   "legacy" — the previous design: SerpAPI + several model calls.
    enrichment_resolver: str = field(
        default_factory=lambda: os.getenv("ENRICHMENT_RESOLVER", "sol").strip().lower() or "sol"
    )
    #: The deployment for the record call. Empty: the pipeline's own
    #: deployment (AZURE_OPENAI_DEPLOYMENT / OPENAI_MODEL).
    sol_model: str = field(default_factory=lambda: os.getenv("ENRICHMENT_SOL_MODEL", "").strip())
    sol_reasoning_effort: str = field(
        default_factory=lambda: (
            os.getenv("ENRICHMENT_SOL_REASONING_EFFORT", "medium").strip() or "medium"
        )
    )
    #: Hard limits of one record call. The API has one cap for both
    #: (searches + opens); the split is stated here and in the usage.
    sol_max_searches: int = field(
        default_factory=lambda: int(os.getenv("ENRICHMENT_SOL_MAX_SEARCHES", "2"))
    )
    sol_max_opens: int = field(
        default_factory=lambda: int(os.getenv("ENRICHMENT_SOL_MAX_OPENS", "2"))
    )
    sol_max_output_tokens: int = field(
        default_factory=lambda: int(os.getenv("ENRICHMENT_SOL_MAX_OUTPUT_TOKENS", "2000"))
    )
    #: Days an organisation's stored answer is reused before it is asked
    #: again (organisations are renamed and acquired). 0: never expires.
    sol_org_ttl_days: int = field(
        default_factory=lambda: int(os.getenv("ENRICHMENT_SOL_ORG_TTL_DAYS", "270"))
    )
    #: Stop making live record calls once this much has been spent in one
    #: process (USD; 0 = no limit). Recorded answers still replay.
    sol_budget_usd: float = field(
        default_factory=lambda: float(os.getenv("ENRICHMENT_SOL_BUDGET_USD", "0") or 0)
    )
    #: When our own fetch of the page the model cites is blocked, accept the
    #: page the model itself opened as the evidence. Off: the name is not
    #: written and travels as a suggestion (the stricter reading of "checked
    #: in code"). The written value is flagged for review either way.
    sol_trust_model_opened_page: bool = field(
        default_factory=lambda: _bool(
            os.getenv("ENRICHMENT_SOL_TRUST_MODEL_OPENED_PAGE"),
            default=False,
        )
    )
    #: A name the record call found but no page we fetched states (the cited
    #: page refused our fetch, or does not carry the name) is still written
    #: when it passes the identity gate the previous design applied to its
    #: own model's names: the same organisation, respelled or expanded. It is
    #: written as a model-only name (never as page-verified), the registries
    #: are then asked about it, and a name the gate refuses is shown to the
    #: reviewer as a suggestion. Off: such a name is only ever a suggestion.
    sol_accept_unverified_name: bool = field(
        default_factory=lambda: _bool(
            os.getenv("ENRICHMENT_SOL_ACCEPT_UNVERIFIED_NAME"),
            default=True,
        )
    )
    #: A Name 1 the checks refused is written after all when it only
    #: completes the supplied name: every supplied word kept, words added, no
    #: added place (`enrichment.names.name_identity.is_additive_completion`). Written as
    #: a model-only name and always flagged for review; no registry id comes
    #: with it. Off: every refused name stays in Suggested Name.
    sol_promote_completed_name: bool = field(
        default_factory=lambda: _bool(
            os.getenv("ENRICHMENT_SOL_PROMOTE_COMPLETED_NAME"),
            default=True,
        )
    )
    #: Act on what the record call says a name line is: a line that repeats
    #: Name 1 is cleared, an address line goes to the street block, a c/o
    #: line to Care Of. High confidence only, never a locked line. Off: the
    #: judgement is logged and nothing is moved.
    sol_line_actions: bool = field(
        default_factory=lambda: _bool(
            os.getenv("ENRICHMENT_SOL_LINE_ACTIONS"),
            default=True,
        )
    )
    #: A department found in a street line by the address stage (its
    #: street-line question, or a c/o payload that names a unit) is put in
    #: the name block BEFORE the registries and the department lanes run, so
    #: it is looked up like any other department line. Off: it is placed at
    #: the very end, as in the previous design, and nothing looks it up.
    #: Sol resolver only.
    street_department_early: bool = field(
        default_factory=lambda: _bool(
            os.getenv("ENRICHMENT_STREET_DEPT_EARLY"),
            default=True,
        )
    )
    #: Contact lookup, Name 2 empty: when the page read returns a lab, group,
    #: centre or facility (which the lookup may not write to Name 2), the same
    #: page is read once more for the person's DEPARTMENT. The answer is used
    #: only when it is written on that page. No extra search. Off: the first
    #: answer stands and is rejected, leaving Name 2 empty.
    contact_dept_second_read: bool = field(
        default_factory=lambda: _bool(
            os.getenv("CONTACT_DEPT_SECOND_READ"),
            default=True,
        )
    )
    #: Ask the department search on the organisation's own website first
    #: (`site:<domain>`), and the open web only when that finds nothing.
    dept_search_on_domain_first: bool = field(
        default_factory=lambda: _bool(
            os.getenv("DEPT_SEARCH_ON_DOMAIN_FIRST"),
            default=True,
        )
    )

    # ── Name acceptance (§1) ────────────────────────────────────────────
    # "Write unless disproven". When False every gate below reverts to the
    # legacy "reject unless certain" behaviour, which is the A/B baseline.
    llm_fallback_authoritative: bool = field(
        default_factory=lambda: _bool(
            os.getenv("LLM_FALLBACK_AUTHORITATIVE"),
            default=True,
        )
    )
    # `undecidable` — unmatchable tokens, no contradiction — writes by
    # default. Accepts on/off as well as true/false: the switch is described
    # as `UNDECIDABLE_WRITES: on|off` wherever the policy is documented.
    undecidable_writes: bool = field(
        default_factory=lambda: _bool(
            (os.getenv("UNDECIDABLE_WRITES") or "").replace("on", "true").replace("off", "false")
            or None,
            default=True,
        )
    )

    # Phase 5 — origin-based Tier 2 eligibility. OFF by default.
    #
    # `_slot_origin` says where a department slot's value came from. With this
    # on, "has this slot got a value" stops meaning "this slot is settled":
    # only a value an AUTHORITY produced (registry / llm / grounded) is
    # settled, and one preprocessing merely SPLIT off Name 1, lifted out of a
    # street or moved between slots is still the record's own words and is
    # eligible for canonicalisation. That is the `Dept of Biologica` case —
    # the fragment reached Name 4 with no tier ever asked about it, because
    # the slot was non-empty.
    #
    # Off by default. The spend is one Tier 2 call per newly eligible slot,
    # measured at 17 across the four gated workbooks (t100 +5, S1 +2, S4 +8,
    # S5 +2 — totals 34/60/29/10 against 29/58/21/8 with it off); the earlier
    # note's "3 rows, all in the academic stratum" was the smaller baseline
    # set, before S4/S5 joined the corpora.
    #
    # A flip to `True` was gated and REVERTED. The lane's protections held —
    # 51 admin-desk slots untouched, no slot rewritten to a different unit —
    # but three outcomes fell outside the allow-list, and two of them lose
    # information a steward had:
    #
    #   * 13335676 Name 2 "Davie Medical Center" -> EMPTY, Search Term 2
    #     "DAVIE MEDICAL" -> empty. The canonicaliser's answer was refused and
    #     the slot was cleared instead of falling back to the record's value;
    #   * 13333471 lost `Suggested Name` / `Suggestion Source` ("JFK Medical
    #     Center", "llm, refused: different_entity") — the column that exists
    #     to make identity refusals steward-visible;
    #   * 13034224 Name 2 "GD" -> "Division of Geologic", the right unit
    #     (USGS's Geologic Division) in a form nobody writes.
    #
    # Re-landing needs the refusal path to fall back to the supplied value
    # rather than empty the slot. See the post-thesis list.
    dept_split_canonicalises: bool = field(
        default_factory=lambda: _bool(
            os.getenv("DEPT_SPLIT_CANONICALISES"),
            default=True,
        )
    )

    # GLEIF / LEI (Tier 1 company registry — the company counterpart to ROR)
    # Feature flag so the lookup can be A/B tested or disabled cheaply; when
    # off the company branch behaves exactly as before (straight to the LLM).
    lei_lookup_enabled: bool = field(
        default_factory=lambda: _bool(os.getenv("LEI_LOOKUP_ENABLED"), default=True)
    )
    gleif_api_base: str = field(
        default_factory=lambda: os.getenv("GLEIF_API_BASE", "https://api.gleif.org/api/v1")
    )
    gleif_timeout_seconds: float = field(
        default_factory=lambda: float(os.getenv("GLEIF_TIMEOUT_SECONDS", "15"))
    )
    # rapidfuzz token_sort_ratio (0-100). GLEIF's legalName filter is fulltext,
    # not exact, so a candidate below this is rejected to avoid fabricated
    # matches (e.g. "Personalvorsorgestiftung der Pfizer AG" for "Pfizer AG").
    lei_name_match_threshold: float = field(
        default_factory=lambda: float(os.getenv("LEI_NAME_MATCH_THRESHOLD", "88"))
    )
    lei_max_retries: int = field(default_factory=lambda: int(os.getenv("LEI_MAX_RETRIES", "2")))

    # Domain ownership guard (enrichment/web/domain_resolver.py) — the domain-path
    # counterpart to ROR's country guard and GLEIF's name verification.
    # rapidfuzz token_sort_ratio (0-100) that Name 1 must reach against the
    # candidate's domain label before a web-derived domain is attributed to the
    # organisation. Tuned on the demo batch: the highest wrong-owner pair scores
    # 81.8 ("Acme Biotech" → aumbiotech.com) and the lowest right-owner pair
    # 82.4 ("Lockheed Martin Corp" → lockheedmartin.com), so 82 is the smallest
    # value that separates them. Registry provenance, email evidence and
    # on-domain search evidence each bypass this check.
    domain_name_match_threshold: float = field(
        default_factory=lambda: float(os.getenv("DOMAIN_NAME_MATCH_THRESHOLD", "82"))
    )
    # Feature flag so the guard can be A/B disabled. When off, candidates are
    # still canonicalised to the registrable domain — only the ownership
    # conditions are skipped.
    domain_ownership_guard_enabled: bool = field(
        default_factory=lambda: _bool(os.getenv("DOMAIN_OWNERSHIP_GUARD_ENABLED"), default=True)
    )
    # Country gate: refuse a candidate whose ccTLD places it in a country other
    # than the record's (`enrichment.web.domain_resolver.country_conflict`). Separate
    # from the ownership guard because it answers a different question — the
    # guard asks "can this domain be tied to the organisation", the gate asks
    # "can it be this record's site at all" — and a multinational passes the
    # first while failing the second (`unilever.be` for a US record).
    # Feature-flagged so it can be A/B disabled like the guard above.
    domain_country_gate_enabled: bool = field(
        default_factory=lambda: _bool(os.getenv("DOMAIN_COUNTRY_GATE_ENABLED"), default=True)
    )
    # Send the record's country to the search provider as a geo parameter
    # (SerpAPI `gl`), so the SERP is ranked for that country instead of the
    # provider's default. The country was already collected and already part of
    # the SERP cache key; it was never part of the request. Off restores the
    # un-localised search exactly.
    serp_country_localisation_enabled: bool = field(
        default_factory=lambda: _bool(os.getenv("SERP_COUNTRY_LOCALISATION_ENABLED"), default=True)
    )

    # Fuzzy matching
    fuzzy_match_threshold: int = field(
        default_factory=lambda: int(os.getenv("FUZZY_MATCH_THRESHOLD", "80"))
    )

    # Page fetching
    max_page_content_chars: int = field(
        default_factory=lambda: int(os.getenv("MAX_PAGE_CONTENT_CHARS", "1500"))
    )
    page_fetch_timeout_seconds: int = field(
        default_factory=lambda: int(os.getenv("PAGE_FETCH_TIMEOUT_SECONDS", "10"))
    )

    # ── Fix B — the shared evidence cache (cache/evidence.py) ────────────────
    # ONE directory for every external answer the pipeline reads: SERP results,
    # page reads, Wikidata items, ROR and GLEIF lookups. Each namespace gets a
    # subdirectory (`page_reads/`, `wikidata/`, `serp/`, `registry/`), and every
    # key is a pure function of the request — never a run id, a batch id or a
    # date. Before this, the SERP and registry caches lived only in memory and
    # were cleared per batch, so a second run of a batch re-issued every call it
    # had already paid for; eleven rows of the two diffed chemspeed runs
    # differed only in an extraction date, which is what that looks like from
    # the outside.
    #
    # PAGE_FIXTURE_DIR / WIKIDATA_FIXTURE_DIR still override their own
    # namespaces (they predate this and their recordings are already committed
    # under those paths); everything else is derived from here. Set to "" for a
    # memory-only run.
    evidence_cache_dir: str = field(
        default_factory=lambda: os.getenv("EVIDENCE_CACHE_DIR", "tests/fixtures")
    )
    # The evaluation freeze switch, and the direct analogue of freezing
    # `dedup/scoring/weights.json` before a measurement. When true a cache miss is an
    # ERROR rather than a network call: the miss is recorded per record as
    # `evidence-unavailable-frozen` on the `enrichment.trace.cache` logger and
    # counted in the batch summary, and the record proceeds without that piece
    # of evidence. It applies to every namespace at once — freezing three of
    # five sources would not freeze the run.
    cache_frozen: bool = field(
        default_factory=lambda: _bool(os.getenv("CACHE_FROZEN"), default=False)
    )

    # ── Fix 3 — page-read corroborator (enrichment/web/page_corroborator.py) ──
    # Feature flag, following LEI_LOOKUP_ENABLED / DOMAIN_OWNERSHIP_GUARD_ENABLED.
    # When off the step does not run and no page is fetched.
    page_corroboration_enabled: bool = field(
        default_factory=lambda: _bool(
            os.getenv("PAGE_CORROBORATION_ENABLED"),
            default=True,
        )
    )
    # rapidfuzz token_sort_ratio (0-100) an extracted page name must reach
    # against Name 1 before the page counts as naming this organisation.
    #
    # DERIVATION: this is a supplied-name-vs-stated-legal-name comparison — the
    # same shape as GLEIF's name-verification guard, and it reuses that guard's
    # scorer verbatim (`enrichment.registries.tier1_lei.name_match_score`: token_sort_ratio,
    # max of raw and legal-form-stripped). It therefore inherits that guard's
    # threshold and its derivation (LEI_NAME_MATCH_THRESHOLD = 88, tuned so
    # "Personalvorsorgestiftung der Pfizer AG" does not verify as "Pfizer AG").
    # It is a SEPARATE knob rather than a reference so that retuning the
    # registry guard does not silently retune what counts as a corroborating
    # page, and vice versa; the default is deliberately identical.
    #: PARKED — §A of the Heart of TX package. Withdraw an ACCEPTED domain on
    #: a name mismatch paired with a CITY-level location contradiction. Off by
    #: default because the escape set cannot currently tell
    #: `heartoftexasdpc.com` (wrong organisation, shares the token "heart")
    #: from `fishersci` / `ucsd` / `darylflood` (right organisation, partial
    #: cover). The rule and its cascade are built and tested; only the trigger
    #: is disabled. See the post-thesis list.
    accepted_domain_city_withdrawal_enabled: bool = field(
        default_factory=lambda: (
            os.getenv(
                "ACCEPTED_DOMAIN_CITY_WITHDRAWAL_ENABLED",
                "false",
            )
            .strip()
            .lower()
            == "true"
        )
    )
    page_name_match_threshold: float = field(
        default_factory=lambda: float(os.getenv("PAGE_NAME_MATCH_THRESHOLD", "88"))
    )
    # Hard per-request timeout for a corroboration fetch. Shorter than
    # PAGE_FETCH_TIMEOUT_SECONDS because this step is optional evidence on a
    # path that already has an answer: up to five requests may be issued per
    # domain (root plus the imprint probe), and a slow host must not dominate
    # the record's latency.
    page_read_timeout_seconds: int = field(
        default_factory=lambda: int(os.getenv("PAGE_READ_TIMEOUT_SECONDS", "8"))
    )
    # Where page reads are recorded, one JSON file per domain. A page read is a
    # claim about what a site said on a given day, so it is kept on disk and
    # not only in memory: re-running a thesis batch must reproduce its
    # corroboration decisions rather than re-litigate them against today's web.
    # Set to "" to disable the fixture store (memory-only).
    page_fixture_dir: str = field(
        default_factory=lambda: _cache_dir("PAGE_FIXTURE_DIR", "page_reads")
    )
    # Refuse to fetch anything not already recorded. A missing fixture then
    # surfaces as `fetch_unavailable` instead of a silent new network call —
    # what an offline re-analysis or a CI run wants.
    page_fixture_replay_only: bool = field(
        default_factory=lambda: _bool(
            os.getenv("PAGE_FIXTURE_REPLAY_ONLY"),
            default=False,
        )
    )
    # Optional: offer a page-extracted legal name to the Stage 5 Tier 1 retry
    # as a lookup candidate. OFF by default and deliberately so — Fix 1's trace
    # shows Stage 5's yield is bounded by GLEIF's coverage of private US SMBs,
    # not by the supply of candidate names, so this buys API calls before it
    # buys identifiers. Every retry guard still applies when it is on.
    page_extract_feeds_retry: bool = field(
        default_factory=lambda: _bool(
            os.getenv("PAGE_EXTRACT_FEEDS_RETRY"),
            default=False,
        )
    )

    # ── Wikidata crosswalk lane (enrichment/registries/wikidata.py) ─────────────────
    # Feature flag, following LEI_LOOKUP_ENABLED / PAGE_CORROBORATION_ENABLED.
    # When off the lane does not run, no Wikidata call is made, and the
    # pipeline's output is byte-identical to a build without the lane — which
    # is asserted, not assumed, by
    # `tests/enrichment/test_wikidata.py::TestTheLaneIsAPureInsert`.
    wikidata_enabled: bool = field(
        default_factory=lambda: _bool(os.getenv("WIKIDATA_ENABLED"), default=True)
    )
    # The lane's SECOND role, added by the domain-witness calibration. The
    # crosswalk lane proper never runs on a record that already holds a
    # registry identifier — a register outranks a wiki, and a record with an
    # identity has nothing to gain from a pointer to one. It does have
    # something to gain from the item's `P856`: an independent statement of
    # the organisation's official website, which is the one piece of evidence
    # that can verify a candidate domain a name comparison cannot reach
    # (an acronym host, a contraction, a brand domain).
    #
    # So on a registry-resolved record the lane runs in a CORROBORATION-only
    # mode: the gauntlet is unchanged, and the only thing retained is the
    # website claim. Nothing is written, no pointer is followed, no name is
    # proposed. It costs one search plus one entity fetch against a free
    # public API, and it is a flag rather than unconditional because it IS a
    # call the pipeline did not previously make — set it false to A/B the
    # domain-witness path back out.
    wikidata_domain_corroboration: bool = field(
        default_factory=lambda: _bool(
            os.getenv("WIKIDATA_DOMAIN_CORROBORATION"),
            default=True,
        )
    )
    # The MediaWiki Action API. The SPARQL endpoint is deliberately NOT used
    # anywhere in this lane: it is separately rate-limited, frequently
    # unavailable, and a query language is a far larger surface than a search
    # plus an entity fetch needs.
    wikidata_api_base: str = field(
        default_factory=lambda: os.getenv(
            "WIKIDATA_API_BASE",
            "https://www.wikidata.org/w/api.php",
        )
    )
    # Who to contact about this client: a URL or an email address, sent in the
    # User-Agent. Wikimedia's robot policy asks every automated client for
    # one and answers 403 to a client without it, which the lane reports as
    # `wikidata_unavailable` on every record. Empty: the old header is sent.
    wikidata_contact: str = field(default_factory=lambda: os.getenv("WIKIDATA_CONTACT", "").strip())
    # Hard per-request timeout. Short for the same reason the page read's is:
    # this lane is optional evidence on a record that will proceed to the web
    # lane regardless, so a slow host must not dominate the record's latency.
    wikidata_timeout_seconds: float = field(
        default_factory=lambda: float(os.getenv("WIKIDATA_TIMEOUT_SECONDS", "10"))
    )
    wikidata_max_retries: int = field(
        default_factory=lambda: int(os.getenv("WIKIDATA_MAX_RETRIES", "2"))
    )
    # Candidates `wbsearchentities` returns. Five is the collision window: the
    # gauntlet is run over ALL of them (in one batched entity call) so that two
    # survivors can be detected as an ambiguity rather than silently resolved
    # by taking the first.
    wikidata_search_limit: int = field(
        default_factory=lambda: int(os.getenv("WIKIDATA_SEARCH_LIMIT", "5"))
    )
    # Where the lane's API responses are recorded, one JSON file per key
    # (`wikidata_search_….json`, `wikidata_entity_q….json`). Wikidata is an
    # open wiki whose items change under you, so a matching decision is a claim
    # about what it said on a day — exactly the reasoning behind
    # PAGE_FIXTURE_DIR. Set to "" for memory-only.
    wikidata_fixture_dir: str = field(
        default_factory=lambda: _cache_dir("WIKIDATA_FIXTURE_DIR", "wikidata")
    )
    # Refuse to call anything not already recorded; a missing fixture surfaces
    # as `wikidata_unavailable` rather than as a silent new network call.
    wikidata_fixture_replay_only: bool = field(
        default_factory=lambda: _bool(
            os.getenv("WIKIDATA_FIXTURE_REPLAY_ONLY"),
            default=False,
        )
    )
    # Record a failed lookup (a 403, a timeout, a malformed body) next to the
    # successful ones, so a frozen re-run replays "could not look" instead of
    # counting a cache miss. For recording an evaluation baseline only. Off: a
    # failure is never recorded and a recorded one is asked again, so a
    # production run is not held to an old outage.
    wikidata_record_unavailable: bool = field(
        default_factory=lambda: _bool(
            os.getenv("WIKIDATA_RECORD_UNAVAILABLE"),
            default=False,
        )
    )
    # Diagnostic-only per-record trace of the crosswalk lane, mirroring
    # RETRY_TRACE / WEBSITE_TRACE. Off by default; enabling it only adds one
    # JSON line per lane invocation on `enrichment.trace.wikidata` and never
    # changes what the lane matches or writes. The batch-summary counters are
    # maintained unconditionally (as the page-read counters are), so a report
    # run does not have to remember to turn this on to get its numbers.
    wikidata_trace: bool = field(
        default_factory=lambda: _bool(os.getenv("WIKIDATA_TRACE"), default=False)
    )

    # ── Liveness lane (enrichment/web/liveness.py) ───────────────────────────
    # "Does the organisation this record names still exist?", asked after
    # identity is settled rather than as a consolation prize for not
    # resolving one. Feature flag, following WIKIDATA_ENABLED: with it off
    # no probe is made, no redirect is followed, and the lane can only ever
    # have ADDED an `entity-superseded` flag, so the output is identical to
    # a build without it.
    liveness_enabled: bool = field(
        default_factory=lambda: _bool(os.getenv("LIVENESS_ENABLED"), default=True)
    )
    # The ROR half, separately switchable because it is the only part of the
    # lane that costs a network call: one query per distinct (name, country)
    # in the batch. ROR's default index omits non-active organisations, so
    # this re-asks with `all_status=` — the only way to see the record that
    # holds the answer.
    liveness_ror_probe_enabled: bool = field(
        default_factory=lambda: _bool(
            os.getenv("LIVENESS_ROR_PROBE_ENABLED"),
            default=True,
        )
    )
    # The redirect half. Free: it reuses the resolution the department probe
    # already performs and shares its BatchCache entry.
    liveness_redirect_check_enabled: bool = field(
        default_factory=lambda: _bool(
            os.getenv("LIVENESS_REDIRECT_CHECK_ENABLED"),
            default=True,
        )
    )
    # Above this, a cross-domain redirect is a MOVE and is ignored; below it,
    # the landing domain names a different organisation. The one new number in
    # the lane, and the only one no existing threshold could supply — see
    # `enrichment.web.liveness.redirect_verdict` for the measured 16.7/66.7 gap it
    # sits inside and for why LEI_NAME_MATCH_THRESHOLD (88) cannot be reused.
    liveness_redirect_name_threshold: float = field(
        default_factory=lambda: float(os.getenv("LIVENESS_REDIRECT_NAME_THRESHOLD", "60"))
    )

    # Concurrency
    default_max_concurrency: int = field(
        default_factory=lambda: int(os.getenv("DEFAULT_MAX_CONCURRENCY", "5"))
    )

    # Golden-record election (Phase 2 Pass 3). A merge below this confidence is
    # reported as a low_confidence_merge issue; the threshold is a pure data
    # retune (no LLM re-run).
    confidence_merge_threshold: float = field(
        default_factory=lambda: float(os.getenv("CONFIDENCE_MERGE_THRESHOLD", "0.95"))
    )

    # Dedup candidate nomination (residue pass). Nominate-only thresholds — the
    # LLM verdict still decides; nomination never merges.
    name_candidate_threshold: float = field(
        default_factory=lambda: float(os.getenv("NAME_CANDIDATE_THRESHOLD", "0.85"))
    )
    token_candidate_threshold: float = field(
        default_factory=lambda: float(os.getenv("TOKEN_CANDIDATE_THRESHOLD", "0.6"))
    )
    max_candidates_per_block: int = field(
        default_factory=lambda: int(os.getenv("MAX_CANDIDATES_PER_BLOCK", "50"))
    )

    # Feature flags
    mock_external_calls: bool = field(
        default_factory=lambda: _bool(os.getenv("MOCK_EXTERNAL_CALLS"), default=False)
    )
    env: str = field(default_factory=lambda: os.getenv("ENV", "production"))
    log_level: str = field(default_factory=lambda: os.getenv("LOG_LEVEL", "INFO"))
    # Diagnostic-only per-candidate website-resolution trace (Path B / Path C).
    # Off by default; enabling it only adds logging, never changes resolution.
    website_trace: bool = field(
        default_factory=lambda: _bool(os.getenv("WEBSITE_TRACE"), default=False)
    )
    # Diagnostic-only per-record trace of the Tier 1 re-lookup after
    # canonicalisation (Stage 5). Off by default; enabling it only adds a JSON
    # line per finalised record on `enrichment.trace.retry` and never changes
    # whether a retry fires, which registry it queries, or what it writes.
    retry_trace: bool = field(
        default_factory=lambda: _bool(os.getenv("RETRY_TRACE"), default=False)
    )
    # Log file path. None => configure_logging uses its default
    # (logs/enrichment_api.log); set LOG_FILE="" to disable file logging.
    log_file: str | None = field(default_factory=lambda: os.getenv("LOG_FILE"))

    # ── VAT ID validation against VIES (vat/vies_client.py) ──────────────────
    # The European Commission's VIES REST API. Responses are cached in the
    # `vies/` namespace of EVIDENCE_CACHE_DIR and CACHE_FROZEN applies to it.
    vies_api_base: str = field(
        default_factory=lambda: os.getenv(
            "VIES_API_BASE",
            "https://ec.europa.eu/taxation_customs/vies/rest-api",
        )
    )
    vies_timeout_seconds: float = field(
        default_factory=lambda: float(os.getenv("VIES_TIMEOUT_SECONDS", "15"))
    )
    # Attempts per VAT number, first call included. Only transient answers
    # (MS_UNAVAILABLE, TIMEOUT, *_MAX_CONCURRENT_REQ*, network, 5xx) retry.
    vies_max_attempts: int = field(default_factory=lambda: int(os.getenv("VIES_MAX_ATTEMPTS", "3")))
    # Backoff before retry n is VIES_BACKOFF_SECONDS * 2**(n-1).
    vies_backoff_seconds: float = field(
        default_factory=lambda: float(os.getenv("VIES_BACKOFF_SECONDS", "1.0"))
    )
    # VIES is "designed for single requests" (its FAQ) and publishes no rate
    # limit, only MS_MAX_CONCURRENT_REQ when one is hit — so one at a time.
    vies_max_concurrency: int = field(
        default_factory=lambda: int(os.getenv("VIES_MAX_CONCURRENCY", "1"))
    )
    # Minimum gap between the starts of two VIES HTTP calls (retries
    # included), across all in-flight lookups. Cache replays are not paced.
    vies_min_interval_ms: int = field(
        default_factory=lambda: int(os.getenv("VIES_MIN_INTERVAL_MS", "500"))
    )
    # Optional: the requester's own EU VAT ID (e.g. "DE123456789"). When set,
    # VIES returns a consultation number (requestIdentifier). Never hardcoded.
    vies_requester_vat: str = field(
        default_factory=lambda: os.getenv("VIES_REQUESTER_VAT", "").strip()
    )


def get_settings() -> Settings:
    """Create a fresh Settings instance from current environment."""
    return Settings()
