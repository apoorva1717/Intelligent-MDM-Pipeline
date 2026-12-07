# SAP Customer Master Data Enrichment API

A FastAPI service, deployed as an Azure Function, that cleans SAP customer master
data for Bruker's DATAshaper MDM pipeline. Azure Data Factory calls it; it can
also be called directly with JSON or an XLSX upload.

| Part | What it does | Endpoints |
|---|---|---|
| **Enrichment** | Resolves each record's organisation against registries (ROR, GLEIF, Wikidata) and the web. Returns canonical names, `domain`, `record_type`, `ror_id`, `lei_id`, review flags and per-field provenance. | `/enrich`, `/enrich/file` |
| **Issue audit** | Checks records against the Issue Catalogue and compares a file before and after enrichment. No external calls. | `/issues`, `/issues/json`, `/issues/compare` |
| **Preprocess** | Consolidates company codes and sales orgs from row grain to customer grain, before clustering. | `/api/preprocess/consolidate`, `/api/preprocess/consolidate/file` |
| **Dedup** | Clusters enriched, address-gated rows into entities with an LLM adjudicator, then elects a golden record per cluster by deterministic scoring. | `/api/dedup/cluster-block`, `/api/dedup/file`, `/api/dedup/score`, `/api/dedup/score/file` |
| **VAT validation** | Looks up and validates VAT numbers. Large files run as background jobs. | `/api/validate/vat`, `/api/validate/vat/file`, `/api/validate/vat/file/jobs/…` |
| **Operations** | Health, current thresholds, and one-call LLM diagnostics for when logs are not available. | `/health`, `/tiers`, `/diag/llm`, `/diag/dedup-llm` |

Interactive API docs are served at `/docs` once the app is running.

## How enrichment works, in brief

Enrichment runs **rules first, registries second, and a model only for what is
still open** (the *Sol resolver*, `ENRICHMENT_RESOLVER=sol`, the default):

1. **Rules.** Deterministic preprocessing cleans the name and address lines and
   locks lines it can settle (admin desks, DBA lines, registry-written lines).
2. **Registries.** ROR for institutions, GLEIF for companies, Wikidata as a
   crosswalk, each behind name, country and address guards.
3. **One record call**, only when something is still open: at most one model call
   per record, with web search only when the organisation is unknown.
4. **Checks in code.** The page the model cites is fetched and must state the name;
   the registries are asked again with the answer; nothing is written that the
   guards reject.
5. **Departments** come from the department lanes (canonicalisation, lab to parent,
   contact lookup).

The service never invents data: an answer it cannot verify is flagged for review,
not written. A failed external call leaves the record as rules and registries left
it, and the next run tries again.

The full design, with every stage, guard, flag and setting and why it exists, is in
[docs/REFERENCE.md](docs/REFERENCE.md).

## Getting started

Runs on Python 3.9 or later (the Azure Function App's runtime; keep the code
compatible with it), and, for live runs, Azure OpenAI credentials. The golden
baseline was recorded on Python 3.13; use that version to run the gate.

```bash
python -m venv .venv
.venv\Scripts\activate            # Windows (source .venv/bin/activate elsewhere)
pip install -r requirements-dev.txt
cp .env.example .env              # then fill in the keys
```

`requirements.txt` lists minimum versions: it is what the Function App installs on
its own Python version, so it must not carry pins that only install on a newer
Python. `requirements.lock.txt` is the exact local Python 3.13 environment that
recorded the golden baseline (for the gate only), and `requirements-dev.txt` adds
the test and lint tools.

### Run locally

```powershell
$env:ENV="local"; python main.py                                   # http://localhost:8000
$env:ENV="local"; $env:MOCK_EXTERNAL_CALLS="true"; python main.py  # no keys, no network
```

Mock mode swaps every external client for an offline double from `tests/mocks/`.
It is for local work and tests only; the deployed app does not contain `tests/`.

### Configuration

Every setting is an environment variable, read through `config.py`. **`.env.example`
lists them all with their defaults**, grouped by area. The essentials:

| Variable | Purpose |
|---|---|
| `AZURE_OPENAI_API_KEY`, `AZURE_OPENAI_ENDPOINT` | Required for any model call |
| `AZURE_OPENAI_DEPLOYMENT`, `ENRICHMENT_SOL_MODEL`, `AOAI_DEPLOYMENT_DEDUP` | Model deployments for enrichment, the Sol record call and dedup |
| `SERPAPI_KEY` | Web search; without it DuckDuckGo is used |
| `ENRICHMENT_RESOLVER` | `sol` (default) or `legacy` |
| `EVIDENCE_CACHE_DIR`, `CACHE_FROZEN` | Where external answers are cached; `CACHE_FROZEN=true` forbids network calls |
| `MOCK_EXTERNAL_CALLS`, `ENV`, `LOG_LEVEL`, `LOG_FILE` | Local-run switches and logging |

Behind a corporate VPN that inspects TLS, point `AZURE_OPENAI_CA_BUNDLE` at the
corporate root CA; see *TLS and Corporate VPN* in
[docs/REFERENCE.md](docs/REFERENCE.md).

## Project layout

```
function_app.py     Azure Functions entry point (wraps api/app.py; timer resumes VAT jobs)
main.py             Local entry point (uvicorn)
config.py           All settings, read from the environment
host.json           Functions host settings (no /api route prefix)
api/                HTTP layer: app, routes/ and models/ (one module per area), middleware, VAT routes
services/           What the routes do, apart from HTTP; the scripts call the same functions
enrichment/         The enrichment pipeline, plus prompts.py:
  pipeline/           orchestrator and its stage modules, finalise, Sol resolver, batch consensus, line locks
  registries/         ROR, GLEIF/LEI, Wikidata, registry selection rules
  web/                contact lookup, website and domain resolution, grounded reads, page checks, liveness
  names/              preprocessing (rules/ has one module per use case), casing, units, canonicalisation
  address/            address processing: one module per step, plus locality comparison
  output/             flags, provenance, confidence, consistency, unchanged-state, overflow check
issues/             Issue Catalogue audit: catalogue, shared checks, detectors/ (one per group G1-G5)
dedup/              clustering/ (LLM adjudicator), scoring/ (election, weights.json), consolidate/
vat/                VAT validation
clients/            Model clients (llm/) and web-search and page-fetch clients (search/)
cache/              The shared evidence cache (one store for every external answer)
config/             vat_prices.yaml, the model price table (VAT and Sol cost reporting)
eval/               Dedup evaluation harness
deploy/             Data Factory pipelines (adf/) and the SQL merge procedures they call (sql/)
scripts/            Operational scripts: the gate, offline batch runs, local smoke test
tools/              Analysis and VAT tooling: run diffs, eval report, app-settings export
tests/              Unit tests by package (enrichment/, dedup/, vat/, ...), mocks, golden gate sets
docs/               Design reference and topic dossiers
```

## Testing

```powershell
pytest tests/ -q                                   # unit tests, fully mocked
python scripts/gate.py                             # golden gate, offline
python scripts/test_local.py --mock                # start the API and run sample requests
```

**Known failures.** A few unit tests fail on a clean tree; they are listed in
`tests/KNOWN_FAILURES.md`. Compare the failing *set* against that list, not
against zero. Tests in `test_llm_provider.py::TestAnthropic` also fail when the
optional `anthropic` package is not installed.

**The golden gate** (`scripts/gate.py`) is the check that a change did not alter
results. It runs three sets and compares every output field with `tests/golden/`:
the tricky-100 file through enrichment, the enriched stress-200 file through dedup
(both replayed from recordings), and the issue audit, consolidation and scoring
(deterministic, no recordings needed). It fails on any difference, on a missing
recording, and on any network call.

- A **refactor** must pass with zero differences.
- A **behaviour change** is made on purpose in its own change, re-records the
  baseline with `python scripts/gate.py --record` (this makes live, paid calls), and
  commits the new expected files with it.
- The recordings are **not in git**. They live on the recording machine under
  `tests/fixtures/` and `tests/fixtures/dedup_golden/`, so the gate runs only there.
- The gate does **not** cover VAT or the HTTP routes; unit tests protect those.

### Offline batch runs

```powershell
python scripts/run_batch.py in.xlsx --out out.xlsx --json out.json --concurrency 5
python scripts/run_batch.py in.xlsx --out out.xlsx --json out.json --frozen   # no network
python scripts/run_dedup.py enriched.xlsx --out out.xlsx --json out.json
python tools/run_diff.py run1.json run2.json                                  # compare two runs
```

These run the real pipeline without the API, using the same service functions as
`/enrich/file` and `/api/dedup/file`. The Sol deployment rate-limits above one call
at a time, so use `--concurrency 1` for a live run whose results matter.

## Deployment

The app deploys as an **Azure Function (Python, v2 model)**. `function_app.py`
sends every HTTP request to the FastAPI app through one catch-all route, so all
endpoints share one auth level, currently **anonymous**. `host.json` removes the
default `/api` prefix, so routes are served at their FastAPI paths. A timer
function resumes VAT file jobs every minute.

- `.funcignore` keeps tests, scripts, tools, data, logs and docs out of the package.
- Settings come from **Azure Application Settings**, not `.env`.
  `python tools/env_to_appsettings.py` turns a `.env` into the JSON that
  `az functionapp config appsettings set` takes; it writes outside the repo and
  leaves out local-only and secret-path settings.
- Application Insights is enabled in `host.json`.

In production, Azure Data Factory calls the API (`deploy/adf/` holds the pipeline
definitions; `deploy/sql/` the merge procedures that write results back). Preprocess runs
once over the whole extract, then enrichment, then DATAshaper's address gates,
then dedup and scoring. *ADF Integration and DATAshaper Mapping* in
[docs/REFERENCE.md](docs/REFERENCE.md) covers the flow and the status-to-severity
mapping.

### Enrichment as a job (`/enrich/jobs`)

Azure's HTTP front end drops a request after about 230 s, so a large `/enrich`
batch fails even when the work would finish. `POST /enrich/jobs` takes the same
body, answers `202 Accepted` with a `Location` header, and runs the batch in the
background. `GET /enrich/jobs/{id}` answers `202` while it runs, `200` with exactly
the `/enrich` response body when done, and `500` if the job failed. The enrichment is
the same call as `/enrich` (`services/enrichment_jobs.py`).

ADF's Web activity follows this by itself: point it at `/enrich/jobs`, keep
"Disable async pattern" off, and set the activity timeout (Policy → Timeout) to the
longest a batch may take. Web1's output, and so Merge Back's input, is the same as before.

Dedup and the issue audit have the same twin: `POST /api/dedup/cluster-block/jobs` and
`GET /api/dedup/cluster-block/jobs/{id}` (the `/api/dedup/cluster-block` body and
response), and `POST /issues/json/jobs` and `GET /issues/json/jobs/{id}` (the
`/issues/json` body and response), with the same settings below. Batch dedup calls by whole `Block ID` (rows are
only compared within a block). Scoring needs no job: it makes no model call; batch it
by whole `Cluster ID` so ADF's Lookup (5,000 rows / 4 MB) and Web activity (4 MB) limits hold.

| Setting | Default | Meaning |
|---|---|---|
| `ENRICH_JOB_DIR` | `logs/enrich_jobs` | Job folders. On Azure use shared, persistent storage (`/home/enrich_jobs`). |
| `ENRICH_JOB_LEASE_SECONDS` | `300` | A running job without a heartbeat this long lost its worker; the next poll runs it again. |
| `ENRICH_JOB_KEEP_HOURS` | `168` | Job folders older than this are deleted when a new job is created. |

## Further documentation

| Document | Contents |
|---|---|
| [docs/REFERENCE.md](docs/REFERENCE.md) | The full design: pipeline stages, guards, flags, provenance, determinism, data models, endpoint details, dedup algorithm, all settings |
| [docs/enrichment-walkthrough/](docs/enrichment-walkthrough/ENRICHMENT_WALKTHROUGH.md) | A guided walkthrough of enrichment, with diagrams |
| [docs/13_CLUSTERING_DOSSIER.md](docs/13_CLUSTERING_DOSSIER.md) | Dedup clustering in depth |
| [docs/14_SCORING_DOSSIER.md](docs/14_SCORING_DOSSIER.md) | Scoring and golden-record election |
| [docs/15_ISSUES_DOSSIER.md](docs/15_ISSUES_DOSSIER.md) | The issue audit and its catalogue |
| [docs/VAT_VALIDATION.md](docs/VAT_VALIDATION.md) | VAT validation |
| [docs/FLAG_CODES.pdf](docs/FLAG_CODES.pdf) | Review flag codes |
| [CLAUDE.md](CLAUDE.md) | Working rules for changing this code (also read by Claude Code) |
