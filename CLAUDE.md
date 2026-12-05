# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A FastAPI service that cleans and enriches SAP customer master-data name/address
records (Bruker DATAshaper MDM pipeline). Three parts behind one app:

- **Enrichment** (`enrichment/`): takes `Name1`/`Name2`/`Name3` + address,
  resolves the organisation against registries and the web, and returns canonical
  names, `domain`, `record_type`, `ror_id`, `lei_id`, plus review flags and
  per-field provenance.
- **Dedup** (`dedup/`): clusters already-enriched rows into entities
  (LLM adjudicator) and elects a golden record per cluster (deterministic scoring).
- **VAT validation** (`vat/`, routes in `api/vat_routes.py`): looks up and
  validates VAT numbers. It shares `clients/`, `cache/`, parts of `enrichment/` and `config.py`
  with enrichment and is **not covered by the golden gate** below. The issue
  audit, consolidation and scoring are covered by the gate's deterministic set.

`README.md` is the short overview (endpoints, setup, testing, deployment).
`docs/REFERENCE.md` is the full design spec — pipeline stages, use-case table,
flag/issue catalogues, env vars — moved there unedited from the old README on
2026-12-05. Read the relevant section before changing behaviour; it explains
*why* almost every guard exists. Parts of it predate the Sol resolver; where it
and the code disagree, the code is right. Code comments that cite `README.md`
section names now refer to `docs/REFERENCE.md`; comments that cite
`docs/thesis/…` refer to thesis material kept locally, not in the repository.

## Commands

The venv is `.venv/` (Python 3.13). On Windows, `.venv\Scripts\python.exe` works
without activating; use it rather than the system Python, which lacks `yaml`.
`requirements.txt` holds minimum versions, because the Function App installs it on
its own (older) Python; `requirements.lock.txt` is the exact 3.13 environment that
recorded the golden baseline. **Keep the code runnable on Python 3.9**: in pydantic
models, FastAPI route signatures and runtime aliases use `Optional`/`Union`, not
`X | None`; use `timezone.utc`, not `datetime.UTC`. ruff targets py39 with
`keep-runtime-typing` so it does not rewrite these. On 2026-12-05 those two
constructs (and 3.13-only pins) stopped the deployed app from starting.

```powershell
pip install -r requirements-dev.txt      # includes requirements.txt

# Run locally
$env:ENV="local"; python main.py                                   # uvicorn :8000, reload
$env:ENV="local"; $env:MOCK_EXTERNAL_CALLS="true"; python main.py  # no API keys needed

# Tests (fully mocked)
pytest tests/ -q
pytest tests/enrichment/test_orchestrator.py -v
pytest "tests/enrichment/test_orchestrator.py::TestOrchestrator::test_tier1_full_resolution" -v
```

Most tests live inside a `TestX` class — a bare `file.py::test_name` node id will
not resolve.

**Known pre-existing failures** are listed in `tests/KNOWN_FAILURES.md` (12 on a
clean tree; a local `.env` with the `DEDUP_V2_*` flags on changes the set).
Compare the failing *set* against that manifest, not against zero.

### The golden gate — run it before merging any change

```powershell
python scripts/gate.py            # offline, under a minute, no secrets needed
python scripts/gate.py --record   # deliberate behaviour change: live calls, new baseline
```

`scripts/gate.py` runs three sets and diffs the results against
`tests/golden/`: **tricky-100 through enrichment** (`scripts/run_batch.py
--frozen`), **the enriched stress-200 through dedup** (`scripts/run_dedup.py
--replay`), and **the deterministic stages** (`scripts/run_deterministic.py`:
the issue audit on three files, consolidation and scoring of the deduplicated
stress-200; no recordings needed, scoring's reference year pinned). It fails on
any differing field (the `retrieved_at` timestamp aside), on a missing
recording, and on any network call. `--only enrichment|dedup|deterministic`
runs one set. VAT and the HTTP routes are not covered; unit tests protect them.

- A **refactor** must pass with zero differences. A missing recording means a
  prompt or a request changed, which is a behaviour change.
- A **behaviour change** is made on purpose, in its own change, re-records the
  baseline with `--record`, and commits the new `tests/golden/` files with it.
  Never mix the two in one change.
- The recordings are **not in git**. They live on the recording machine under
  `tests/fixtures/` (the evidence cache, one JSON file per external answer) and
  `tests/fixtures/dedup_golden/`. Do not delete them: re-recording costs live
  model and search calls. `tests/golden/gate.env` holds the non-secret settings
  the baseline was recorded under.

### Offline batch runs

```powershell
python scripts/run_batch.py in.xlsx --out out.xlsx --json out.json --concurrency 5
python scripts/run_dedup.py enriched.xlsx --out out.xlsx --json out.json
python tools/run_diff.py run1.json run2.json
```

`run_batch.py` and `run_dedup.py` drive the real pipeline without the API,
reusing the same helpers as `POST /enrich/file` and `POST /api/dedup/file`.
`--frozen` sets `CACHE_FROZEN=true`, turning a cache miss into a recorded
`evidence-unavailable-frozen` rather than a network call; the record then
proceeds without that evidence, so check `evidence_frozen_misses` in the batch
summary. The Sol deployment rate-limits above one call at a time: use
`--concurrency 1` for a live run, or re-run until `sol_calls_failed` is 0.
`tools/run_diff.py` joins two run artefacts on `(name1_original, city)` and
diffs every output column.

## Architecture

`main.py` (uvicorn) and `function_app.py` (Azure Functions v2 ASGI catch-all)
both wrap the *same* `api/app.py` FastAPI instance — never duplicate route or
pipeline logic between them. Because a single catch-all function fronts the app,
all endpoints share one auth level; there is no per-route auth in app code.

Routes live in the `api/routes/` package, one module per area:
`health.py` (`/health`, `/tiers`, `/diag/llm`, `/diag/dedup-llm`),
`enrichment.py` (`/enrich`, `/enrich/file`), `issues.py` (`/issues`,
`/issues/json`, `/issues/compare`), `preprocess.py`
(`/api/preprocess/consolidate`, `/api/preprocess/consolidate/file`) and
`dedup.py` (`/api/dedup/cluster-block`, `/api/dedup/file`, `/api/dedup/score`,
`/api/dedup/score/file`). `_uploads.py` holds the upload check and the XLSX
download response they share. VAT routes (`api/vat_routes.py`) are under
`/api/validate/vat`, including the file jobs that a timer in `function_app.py`
resumes every minute.

A route reads the request, calls `services/` and shapes the response. The work
is in `services/`: `workbook.py` (parse and write XLSX), `enrichment_service.py`
(build the orchestrator, rows to records, result workbook), `issues_service.py`
(the audit and its workbooks), `dedup_service.py` (dedup LLM, rows to
`DedupRow`, clustering call, result workbook) and `mock_clients.py` (the only
place that reaches into `tests/mocks`). The scripts in `scripts/` and `tools/`
call the same service functions, so add shared logic there, not in a route.
These helpers still raise `HTTPException` for a bad file; that is unchanged
from before the split.

Package layout: `clients/` (model and search clients), `cache/evidence.py`
(the evidence cache), `enrichment/` split into `pipeline/`, `registries/`,
`web/`, `names/`, `address/`, `output/` (plus `enrichment/prompts.py`),
`issues/issue_detection.py`, `dedup/` split into `clustering/`, `scoring/`,
`consolidate/`. Tests mirror it under `tests/<package>/`.

The former large modules are split by section, contents unedited:
`api/models/` (enrichment, health, issues); `enrichment/names/preprocess.py`
keeps `preprocess_record` and the use-case rules are in
`enrichment/names/rules/` (shared patterns in `rules/common.py`,
`PreprocessResult` in `names/preprocess_result.py`); `names/text_utils.py`
keeps the general helpers, with `cleanup`, `title_case`, `casing`, `units` and
`canonical_checks` beside it; `enrichment/address/address_processing.py`
keeps `process_address`, with one module per step; `issues/issue_detection.py`
keeps `detect_issues`, with `catalogue`, `checks`, `detectors/g1..g5` and
`flag_codes`. A module-level name has a leading underscore only if no other
application module imports it (tests may). Loggers use
`__name__`, so a log filter must use the full new module path (for example
`enrichment.registries.tier1_ror`); the `enrichment.trace.*` loggers have fixed
names. `config/vat_prices.yaml` stays where it is because `VAT_PRICES_FILE`
points at it by relative path in deployed settings.

### Enrichment pipeline

`enrichment/pipeline/orchestrator.py` is the controller: `enrich_batch` and the per-record
waterfall (`_enrich_single_pass`, one method per stage). Records in a batch run
concurrently under an `asyncio.Semaphore`. The stages it calls live beside it, as mixins
`Orchestrator` inherits (`website_stage.py`, `grounded_stage.py`, `retry_stage.py`,
`wikidata_stage.py`, `domain_stage.py`, `liveness_stage.py`, `sol_stage.py`,
`batch_counters.py`), and the record-level helpers are module functions (`record.py`
holds the result record and the single field write `_write`; `registry_writes.py`,
`domain_writes.py`, `tier_results.py`, `suggestions.py`, `dept_url.py`, `finalise.py`).
A test that patches a name a stage calls patches the stage's module, not `orchestrator`.

**Two resolvers, chosen by `ENRICHMENT_RESOLVER`.** `sol` is the default and what
production runs: rules and registries first, then **one** GPT-6-Sol record call
with web search (`enrichment/pipeline/sol_resolver.py`; locked lines in
`enrichment/pipeline/locks.py`; the rule gate in `enrichment/output/overflow_check.py`).
`legacy` is the earlier tier escalation below, unchanged; the unit-test suite
pins `legacy` in `tests/conftest.py` and the Sol tests select `sol` explicitly.

The legacy escalation — cheapest and most deterministic first, escalate only on
failure:

```
Stage 0  overflow_check      UC 0 — is Name1+Name2 one split name?
Stage 1  preprocess          UC 6-12, 14, 15 — regex only, no network/LLM
Stage 2  tier1_ror           institutions: ROR API
         tier1_lei           companies: GLEIF/LEI registry
Stage 2c wikidata            crosswalk lane — pointer or single witness, never an authority
Stage 2b person_affiliation  contact -> employer
Stage 3  tier2a_contact / tier2_canonical / lab_resolver
Stage 4  grounded_resolver   SERP + one grounded LLM read + registry re-verification
         tier3_llm           last resort; anything it writes is `unverified-inference`
Stage 5  tier1 re-lookup after canonicalisation
Stage 5b page_corroborator   open the candidate site and see if it names this record
Stage 5c liveness            does this organisation still exist?
         finalise()          the convergence point (see below)
Stage 6  batch_consensus     one identity per organisation per address, across the batch
```

`address_processing.py` runs as its own stage after name enrichment.

### Invariants — the part that matters most

Nearly every subtle bug this codebase has fixed was "two places wrote the same
field". The response is a set of **single authorities**. Do not add a second
writer; extend the authority.

- **`enrichment/output/provenance.py` — write-locked fields.** `_init_result` returns an
  `EnrichedRecord` (dict subclass) on which six keys are write-locked:
  `name1_enriched`, `name2_enriched`, `domain`, `record_type`, `ror_id`, `lei_id`
  (`SCOPED_FIELDS`). `record["domain"] = x` and `record.update(...)` raise
  `UnattributedWriteError`. The only write path is
  `record.write(field, value, evidence)`. An admissibility gate drops values whose
  origin cannot be reconstructed.
- **`enrichment/output/confidence.py` — Provenance Scheme B.** The exported grammar is
  `source:confidence[+witness]`, validated by `PROVENANCE_PATTERN` and asserted in
  `finalise` for all seven provenance columns. `compute_confidence()` is the only
  thing that assigns a confidence. Hard rules: `llm` never reaches `verified`; a
  witness-less `verified` belongs to a registry alone. **`web:acme.com:provisional`
  contains two colons — call `confidence.parse()`, never `split(":")`.**
- **`enrichment/output/flags.py` — flags are rebuilt, never appended.** `compute_flags()`
  runs *once*, from `finalise`, from the record's final state. Tiers record
  evidence as transient `_ev_*` keys; they never write a flag. `retract()` is the
  only post-finalise recourse (batch consensus), and it can only withdraw.
- **`enrichment/names/classifier.py` — `record_type` vs `routing_type`.** `routing_type`
  is provisional, internal, never serialised, and gates behaviour during the run.
  `record_type` is decided once, at the end of `finalise`, from ranked evidence.
- **`enrichment/web/domain_resolver.py` — the only writer of `domain` / `website_url`.**
  `canonicalise_domain()` reduces to the registrable domain; `canonicalise_host()`
  keeps the subdomain for department domains. `resolve_domain()` is the ownership
  guard — a candidate needs registry provenance, a name match, corroborating
  email, or on-domain search evidence, else `domain` stays empty and the record
  gets `domain-unverified`.
- **`enrichment/registries/registry_match.py` — candidate selection, shared by ROR + GLEIF.**
  Total order `(score DESC, canonical registry id ASC)`; a near-tie inside
  `REGISTRY_AMBIGUITY_MARGIN` returns *no* match; a collision-prone short name
  needs a second independent signal. The same ordering shape governs SERP
  selection in `website_resolver`, Tier 2A/2B and the department probes.
- **`enrichment/address/locality.py` — the one locality comparator**, shared by the page
  read, ROR, GLEIF and Wikidata. Silence is not evidence; only a *stated*
  differing place is a contradiction.
- **`enrichment/output/consistency.py` — the cross-source gate**, run once in `finalise`
  before `compute_flags`. Registries agreeing is a double-witness confirmation
  (keep both, no flag); disagreeing means keep one, null the other, flag
  `source-conflict`.
- **`api/output_columns.py` — one output schema.** The mapping is both the XLSX
  header and the JSON serialization alias, so `/enrich` and `/enrich/file` can
  never drift. Rename a column here and nowhere else.

`finalise()` in `enrichment/pipeline/finalise.py` is where all of this converges: cross-source
gate → `record_type` classification → `compute_flags` → search-term derivation →
provenance validation. Behaviour that must see the record's *settled* state
belongs there, not in a tier.

### Determinism

Two runs of the same 101-row batch on the same code once produced 7 different
records. The controls that followed:

- **Sampling params are module constants, not env knobs** — `LLM_TEMPERATURE=0.0`,
  `LLM_TOP_P=1.0`, `LLM_SEED=42` in `clients/llm/openai_client.py` (and `TEMPERATURE` in
  `dedup/clustering/llm.py`). A reproducibility control that varies per environment is not a
  control. Do not make them configurable.
- **No prompt may interpolate a clock, run id or record id**, and every evidence
  list injected into a prompt must be sorted by a stable key before rendering.
  `tests/enrichment/test_determinism.py` asserts both structurally.
- **`cache/evidence.py` — the evidence cache.** Every external answer (SERP, page
  fetch, Wikidata, ROR, GLEIF, *and the LLM*) is recorded under a key that is a
  pure function of the request — no run/batch/record ids, no dates. Entries are
  immutable. `cache.evidence.cached_serp` and `PageFetcher(store=…)` are the only
  ways to issue a search or a fetch. `clients.search.base.SearchUnavailable` distinguishes
  "the provider failed" from "no results" so a dropped TLS handshake is never
  cached as "this organisation has no web presence".

## Testing conventions

`tests/conftest.py` forces `MOCK_EXTERNAL_CALLS=true`,
`WIKIDATA_FIXTURE_REPLAY_ONLY=true`, and roots every cache namespace in a
throwaway temp dir, with an autouse fixture clearing the process-global evidence
cache between tests. Nothing in the suite reaches a live API, and no test reads a
committed page/Wikidata recording — they all inject a double from `tests/mocks/`.

Because the six scoped fields are write-locked, tests build records through
conftest helpers rather than dict literals:

- `make_record(**fields)` — an `EnrichedRecord` in a stated post-tier state for
  `finalise()` tests.
- `seed(record, evidence=None, **values)` — the `result.update(...)` equivalent,
  routing scoped keys through `write`.
- `fixture_evidence()` — for a value the test wrote but is not testing (renders
  `input:verified+web`). `tier3_evidence()` — when the test is standing in for
  Tier 3, so the `unverified-inference` flag derives correctly.

Injecting a partial `mock_clients` dict is normal; the missing lanes report
unavailable rather than calling out.

## Configuration

`config.py` loads a frozen `Settings` dataclass from env (via `python-dotenv`
locally, Azure Application Settings in production). Every threshold, timeout and
feature flag is centralised there — add new ones to `Settings`, not to
`os.getenv` at a call site. `.env` is gitignored; `.env.example` is the template.
`EVIDENCE_CACHE_DIR` defaults to `tests/fixtures`; every namespace under it
(`serp/`, `registry/`, `fetch/`, `llm/`, `page_reads/`, `wikidata/`, `sol*/`)
is gitignored. `tests` and `scripts` are excluded from the deployment package
(`.funcignore`), so runtime code must not import from them.

## Working rules

- Work on a branch and run `scripts/gate.py` before merging to `main`.
- A broad `except` that swallows an exception logs it at DEBUG with
  `exc_info=True` and the function name; one that matters logs higher or
  records the failure in the result. Do not narrow an existing `except` in a
  refactor: that changes behaviour.
- Lint (`ruff check .`) is clean apart from rules whose fixes change
  behaviour (`B905` zip strictness, `B008`, `B023` and a few others) and the
  known `log_from_dicts` bug; do not use `--unsafe-fixes`.
- Customer exports, run outputs and workbooks are not committed (`.gitignore`);
  the only tracked workbooks are test fixtures and the two gate inputs.
- Git Bash commands that walk `logs/` or `tests/fixtures/` can take minutes on
  Windows (tens of thousands of small files); scope searches to code folders.
