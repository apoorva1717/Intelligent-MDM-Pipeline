"""VAT ID validation for rows in the SAP export format.

* ``POST /api/validate/vat`` — JSON rows in, JSON rows out.
* ``POST /api/validate/vat/file`` — an XLSX upload in, the same workbook out
  with the ``VAT_*`` columns and a ``Summary`` sheet (``vat/xlsx.py``, the same
  code ``tools/vat_validate_xlsx.py`` runs).
* ``POST /api/validate/vat/llm-only-experiment`` — the JSON endpoint with
  the LLM lookup, so both lookup modes are easy to call side by side.
  Proposals only, never written to SAP.
* ``POST /api/validate/vat/llm-only-experiment/file`` — the same for an XLSX
  upload, but VIES is never called: every VIES status is NOT_CHECKED.
* ``POST /api/validate/vat/file/jobs`` — ``/file`` for large uploads, as a
  background job (``vat/jobs.py``): ``GET …/jobs/{id}`` (progress),
  ``GET …/jobs/{id}/result``, ``POST …/jobs/{id}/resume``,
  ``DELETE …/jobs/{id}`` (cancel). The Function's timer trigger continues a
  job whose worker is gone (:func:`resume_vat_jobs`).

``lookup_missing`` (``none`` | ``grounded`` | ``llm_web`` | ``llm_only``;
default ``llm_web``) proposes VAT IDs for rows whose VAT Registration No. is
empty and whose Country/Region Key is DE, in the ``VAT_Found_*`` columns
(``vat/lookup.py``). ``none`` is the behaviour from before the lookups
existed, unchanged. ``grounded`` — as a mode, side by side, or as llm_web's
fallback — runs only with ``VAT_GROUNDED_FALLBACK=true``; otherwise asking
for it is a 400 (``vat/lookup_engines.py``).

**The VAT endpoints never answer from memory.** The LLM lookup here is
``llm_web`` (``vat/lookup_web.py``): the model searches the web with high
reasoning effort and the code checks the page it cites. ``llm_only`` is
accepted for compatibility and runs ``llm_web``; the memory-recall experiment
(``vat/lookup_llm_only.py``) is reachable only offline
(``tools/vat_lookup_compare.py``).

Standalone: not called by ``/enrich``, ADF or DATAshaper, and nothing it
returns is read by enrichment, issues, dedup or scoring. Like every other
route it has no auth of its own; access is whatever the Function App applies.
"""

from __future__ import annotations

import io
import logging
from typing import Any, Literal, Optional

from fastapi import APIRouter, File, HTTPException, Query, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from config import Settings, get_settings
from vat.lookup import COMPARE_COLUMNS, LOOKUP_COLUMNS, LookupEngine
from vat.lookup_engines import GroundedDisabled, make_lookup
from vat.validate import VAT_COLUMNS, result_columns, validate_rows
from vat.vies_client import VIESClient
from vat.xlsx import validate_workbook

logger = logging.getLogger(__name__)

router = APIRouter()

LookupMode = Literal["none", "grounded", "llm_web", "llm_only"]

#: The endpoints never answer from memory: ``llm_only`` runs ``llm_web``.
_ENDPOINT_MODES = {"llm_only": "llm_web"}


def _endpoint_mode(mode: str | None) -> str | None:
    return _ENDPOINT_MODES.get(mode, mode) if mode else mode


LookupScope = Literal["missing", "all"]

#: Plain endpoints: the scope VAT_LOOKUP_ALL_ROWS sets (off: only rows with
#: no VAT ID), unless the request says.
_SCOPE_MISSING_DEFAULT = Query(
    default=None,
    description="missing: only rows with no VAT ID. all: every DE row, VAT ID or not, "
    "with the proposal compared to the SAP value. Default: all when "
    "VAT_LOOKUP_ALL_ROWS is on, else missing.",
)


def _scope(scope: Optional[str]) -> str:
    from vat.lookup import default_scope

    return scope or default_scope(get_settings())


#: Experiment endpoints: every DE row, so each proposal can be scored against SAP.
_SCOPE_ALL_DEFAULT = Query(
    default="all",
    description="all (default): every DE row, VAT ID or not, compared with the SAP value "
    "(VAT_Found_vs_SAP, VAT_Grounded_vs_SAP). missing: only rows with no VAT ID.",
)


class VatValidationRequest(BaseModel):
    """Rows exactly as exported: column header → cell value. The columns the
    validator reads are ``Customer``, ``Country/Region Key`` and ``VAT
    Registration No.``; every other column is passed through unchanged."""

    rows: list[dict[str, Any]] = Field(..., min_length=1)
    #: Step AG: the agentic pass on the rows the lookup left without a number
    #: (NOT_FOUND / LOOKUP_INCOMPLETE). None: VAT_AGENT_PASS (off by default).
    agent_pass: Optional[bool] = None
    #: Propose VAT IDs for rows with an empty VAT Registration No. and key DE.
    #: ``llm_only`` runs ``llm_web`` (web search; never from memory).
    lookup_missing: LookupMode = "llm_web"


class VatValidationResponse(BaseModel):
    #: Every input row, unchanged, with the VAT result columns appended.
    rows: list[dict[str, Any]]
    #: The appended columns, in order.
    columns: list[str] = Field(default_factory=lambda: list(VAT_COLUMNS))
    summary: dict[str, Any]


def _get_vies_client(settings: Settings | None = None) -> VIESClient:
    """Build the VIES client from config. Patched in tests."""
    return VIESClient(settings or get_settings())


def _client_or_500() -> VIESClient:
    try:
        return _get_vies_client()
    except ValueError as exc:  # VIES_REQUESTER_VAT misconfigured
        raise HTTPException(status_code=500, detail=str(exc)) from exc


def _get_lookup(mode: str, client: VIESClient) -> LookupEngine | None:
    """Build the missing-VAT lookup engine for *mode*. Patched in tests."""
    return make_lookup(mode, get_settings(), client)


def _engines(mode: str | None, compare_mode: str | None, client: VIESClient):
    """``(lookup, compare)``. A grounded request while it is switched off is a 400."""
    try:
        lookup = _get_lookup(mode, client)
        compare = (
            _get_lookup(compare_mode, client) if (lookup is not None and compare_mode) else None
        )
    except GroundedDisabled as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return lookup, compare


#: Step AG on the endpoints: per request, else VAT_AGENT_PASS.
_AGENT_PASS = Query(
    default=None,
    description="Run the agentic pass (Step AG: the model searches and opens pages itself, 5 searches / "
    "8 opens, gated like the lookup) on the rows the lookup left NOT_FOUND or LOOKUP_INCOMPLETE. "
    "Not on rows where no VAT ID is expected. Default: VAT_AGENT_PASS (off). Its stop limit is "
    "VAT_AGENT_BUDGET_USD per request.",
)


def _agent_or_none(
    agent_pass: Optional[bool], mode: str | None, lookup: LookupEngine | None, client: VIESClient
):
    """The agent engine when the pass is asked for (and there is an llm_web lookup to follow)."""
    from vat.lookup import LLM_WEB
    from vat.lookup_agent import make_agent

    settings = get_settings()
    wanted = settings.vat_agent_pass if agent_pass is None else agent_pass
    if not wanted or lookup is None:
        return None
    if mode != LLM_WEB:
        raise HTTPException(status_code=400, detail="agent_pass needs lookup_missing=llm_web.")
    return make_agent(settings, client)


async def _close(*engines: LookupEngine | None) -> None:
    for engine in engines:
        if engine is not None:
            await engine.aclose()


async def _validate_json(
    rows: list[dict[str, Any]],
    mode: str,
    compare_mode: str | None = None,
    scope: str = "missing",
    agent_pass: Optional[bool] = None,
) -> VatValidationResponse:
    client = _client_or_500()
    mode = _endpoint_mode(mode)
    lookup, compare = _engines(mode, compare_mode, client)
    agent = _agent_or_none(agent_pass, mode, lookup, client)
    logger.info(
        "VAT validation request received: %d rows, lookup_missing=%s, compare=%s, agent_pass=%s",
        len(rows),
        mode,
        compare_mode,
        agent is not None,
    )
    try:
        out, summary = await validate_rows(
            rows,
            client,
            lookup=lookup,
            compare_lookup=compare,
            scope=scope,
            agent=agent,
            log_columns=get_settings().vat_log_columns,
            output_columns=get_settings().vat_output_columns,
        )
    except ValueError as exc:  # no VAT column
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    finally:
        await _close(lookup, compare, agent)
    return VatValidationResponse(rows=out, columns=result_columns(out), summary=summary)


@router.post("/api/validate/vat", response_model=VatValidationResponse)
async def validate_vat(
    request: VatValidationRequest,
    lookup_missing: Optional[LookupMode] = Query(
        default=None,
        description="Overrides the body's lookup_missing (default llm_web). none: no lookup.",
    ),
    scope: Optional[LookupScope] = _SCOPE_MISSING_DEFAULT,
    agent_pass: Optional[bool] = _AGENT_PASS,
) -> VatValidationResponse:
    """Normalise and format-check every row's VAT Registration No., ask VIES
    once per unique valid-format number, and fan the answer out to every row
    of the customer. A VIES outage is ``SERVICE_UNAVAILABLE``, never
    ``INVALID``. ``lookup_missing`` (query or body) adds the ``VAT_Found_*``
    proposals for rows with no VAT ID; ``agent_pass`` (query or body) the
    agentic pass on the rows it found nothing for."""
    return await _validate_json(
        request.rows,
        lookup_missing or request.lookup_missing,
        scope=_scope(scope),
        agent_pass=agent_pass if agent_pass is not None else request.agent_pass,
    )


_WITH_GROUNDED = Query(
    default=False,
    description="Also run the grounded lookup (SerpAPI + page read) on the same rows and add "
    "VAT_Grounded_* and VAT_LLM_vs_Grounded for a side-by-side comparison. "
    "Needs VAT_GROUNDED_FALLBACK=true; otherwise true is a 400.",
)


@router.post("/api/validate/vat/llm-only-experiment", response_model=VatValidationResponse)
async def validate_vat_llm_only_experiment(
    request: VatValidationRequest,
    with_grounded: bool = _WITH_GROUNDED,
    scope: LookupScope = _SCOPE_ALL_DEFAULT,
) -> VatValidationResponse:
    """Proposals only — not to be written to SAP. The same as
    ``/api/validate/vat`` with ``lookup_missing=llm_web``: the model searches
    the web for missing VAT IDs (never from memory) and the code checks the
    page it cites (``vat/lookup_web.py``).

    With ``with_grounded`` (off by default; needs VAT_GROUNDED_FALLBACK) the
    grounded lookup runs on the same rows and its result is added next to it (``VAT_Grounded_*``,
    ``VAT_LLM_vs_Grounded``), so the two can be compared in one response."""
    return await _validate_json(
        request.rows,
        "llm_web",
        "grounded" if with_grounded else None,
        scope=scope,
    )


@router.post("/api/validate/vat/file")
async def validate_vat_file(
    file: UploadFile = File(
        ..., description="SAP export XLSX (sheet 'Data') with a VAT Registration No. column"
    ),
    lookup_missing: LookupMode = Query(
        default="llm_web",
        description="Missing-VAT lookup mode (default llm_web). none: no lookup.",
    ),
    scope: Optional[LookupScope] = _SCOPE_MISSING_DEFAULT,
    agent_pass: Optional[bool] = _AGENT_PASS,
) -> StreamingResponse:
    """VAT validation for an uploaded workbook; returns the workbook.

    Reads sheet ``Data`` (or the active sheet when there is none), appends the
    ``VAT_*`` columns to it and adds a ``Summary`` sheet; every other sheet and
    every input cell is returned unchanged. Same rules as the JSON endpoint.
    ``X-VAT-Service-Unavailable`` carries the number of unique VAT IDs VIES
    did not answer — non-zero means a re-run is worthwhile, and it will ask
    VIES for only those.
    """
    return await _validate_upload(
        file, lookup_missing, out_suffix="_vat", scope=_scope(scope), agent_pass=agent_pass
    )


@router.post("/api/validate/vat/llm-only-experiment/file")
async def validate_vat_file_llm_only_experiment(
    file: UploadFile = File(
        ..., description="SAP export XLSX (sheet 'Data') with a VAT Registration No. column"
    ),
    with_grounded: bool = _WITH_GROUNDED,
    scope: LookupScope = _SCOPE_ALL_DEFAULT,
) -> StreamingResponse:
    """Proposals only — not to be written to SAP. The same as
    ``/api/validate/vat/file`` with ``lookup_missing=llm_web``: the model
    searches the web for missing VAT IDs (never from memory) and the code
    checks the page it cites (``vat/lookup_web.py``). The returned file is
    named ``<name>_vat_llm_web.xlsx``. With ``with_grounded`` (off by default;
    needs VAT_GROUNDED_FALLBACK) the grounded lookup's result is added next to it.

    VIES is not called on this endpoint — not for the SAP VAT IDs, the LLM
    lookup's candidates or the grounded ones. Every VIES status is
    NOT_CHECKED, so a hit that passes its gates is
    ``FOUND_UNVERIFIED:VIES_NOT_CHECKED``."""
    return await _validate_upload(
        file,
        "llm_web",
        out_suffix="_vat_llm_web",
        compare_mode="grounded" if with_grounded else None,
        scope=scope,
        vies=False,
    )


# ── Large uploads as jobs (vat/jobs.py, 2026-11-08) ──────────────────────────

_XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _job_store():
    from vat.jobs import JobStore

    return JobStore(get_settings().vat_job_dir)


def _job_engines(options: dict[str, Any]):
    """The engines one chunk (or the assembly) of a job runs with: the same
    factories as ``/file``. No stop limit inside a chunk: the job's cap is
    checked between chunks (vat/jobs.py)."""
    from vat.jobs import Engines

    client = _get_vies_client()
    client.enabled = bool(options.get("vies", True))
    mode = options["mode"]
    lookup, compare = _engines(mode, options.get("compare_mode"), client)
    agent = _agent_or_none(options.get("agent_pass"), mode, lookup, client)
    for engine in (lookup, compare):
        meter = getattr(engine, "meter", None)
        if meter is not None:
            meter.budget = 0.0
    return Engines(client, lookup, compare, agent)


def _job_or_404(job_id: str) -> dict[str, Any]:
    try:
        return _job_store().read(job_id)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"No VAT job {job_id}.") from None


def resume_vat_jobs() -> Optional[str]:
    """The Function's timer trigger (function_app.py): continue a waiting job,
    or one whose worker is gone, in the background. The job id, or None."""
    from vat.jobs import resume_jobs

    return resume_jobs(_job_store(), _job_engines, get_settings().vat_job_lease_seconds)


@router.post("/api/validate/vat/file/jobs", status_code=202)
async def create_vat_file_job(
    file: UploadFile = File(
        ..., description="SAP export XLSX (sheet 'Data') with a VAT Registration No. column"
    ),
    lookup_missing: LookupMode = Query(
        default="llm_web",
        description="Missing-VAT lookup mode (default llm_web). none: no lookup.",
    ),
    scope: Optional[LookupScope] = _SCOPE_MISSING_DEFAULT,
    agent_pass: Optional[bool] = _AGENT_PASS,
    max_cost_usd: Optional[float] = Query(
        default=None,
        ge=0,
        description="Stop the job once its new spend reaches this (USD), checked between chunks; resume with "
        "a higher cap. Default: VAT_WEB_BUDGET_USD (0 = no cap).",
    ),
    vies_after: bool = Query(
        default=True,
        description="At the end, ask VIES for the proposed numbers and write the answers into the result "
        "(VIES, VAT_Decision, VAT_Why). Off: the result equals /file's exactly.",
    ),
) -> dict[str, Any]:
    """``/file`` for large uploads: the same input, options and result, worked
    in the background. Answers at once with the job id; poll
    ``GET …/jobs/{id}`` and download ``GET …/jobs/{id}/result``. A restart
    of the app does not lose the job: it continues from its next chunk."""
    from vat.jobs import create_job, progress, start

    filename = file.filename or ""
    if not filename.lower().endswith((".xlsx", ".xlsm")):
        raise HTTPException(
            status_code=400, detail="Uploaded file must be an .xlsx (or .xlsm) workbook."
        )
    contents = await file.read()
    if not contents:
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")
    settings = get_settings()
    options = {
        "mode": _endpoint_mode(lookup_missing),
        "scope": _scope(scope),
        "agent_pass": agent_pass,
        "vies": True,
        "vies_after": vies_after,
        "log_columns": settings.vat_log_columns,
        "output_columns": settings.vat_output_columns,
    }
    await _job_engines(options).aclose()  # a bad option is a 400 now, not a failed job later
    store = _job_store()
    try:
        job = create_job(
            store,
            contents,
            filename,
            options,
            settings.vat_job_chunk_rows,
            max_cost_usd if max_cost_usd is not None else (settings.vat_web_budget_usd or None),
        )
    except Exception as exc:  # noqa: BLE001 - unreadable workbook, no rows, no VAT column
        raise HTTPException(status_code=422, detail=f"Could not use the upload: {exc}") from exc
    started = start(store, _job_engines, settings.vat_job_lease_seconds, job["id"])
    logger.info(
        "VAT job %s created: %s, %d rows, %d companies, %d chunks, est. $%.2f%s",
        job["id"],
        filename,
        job["rows"],
        job["unique_companies"],
        len(job["chunks"]),
        job["estimated_cost_usd"],
        "" if started else " (queued behind the running job)",
    )
    return progress(job)


@router.get("/api/validate/vat/file/jobs/{job_id}")
async def get_vat_file_job(job_id: str) -> dict[str, Any]:
    """Status and progress: chunks and rows done, companies per minute,
    retries after HTTP 429 / 5xx, spend so far, estimated seconds left."""
    from vat.jobs import progress

    return progress(_job_or_404(job_id))


@router.get("/api/validate/vat/file/jobs/{job_id}/result")
async def get_vat_file_job_result(
    job_id: str,
    partial: bool = Query(
        default=False, description="The finished chunks' rows so far (no Summary sheet)."
    ),
) -> StreamingResponse:
    """The finished workbook, as ``/file`` returns it. 409 while the job is
    not done (``partial=true``: the rows finished so far)."""
    from vat.jobs import DONE, partial_workbook

    job = _job_or_404(job_id)
    stem = job["filename"].rsplit("/", 1)[-1].rsplit(".", 1)[0] or "export"
    if partial:
        body, name = partial_workbook(_job_store(), job_id), f"{stem}_vat_partial.xlsx"
    elif job["status"] != DONE:
        raise HTTPException(
            status_code=409,
            detail=f"VAT job {job_id} is {job['status']}; "
            "partial=true gives the rows finished so far.",
        )
    else:
        body, name = (_job_store().path(job_id) / "result.xlsx").read_bytes(), f"{stem}_vat.xlsx"
    return StreamingResponse(
        io.BytesIO(body),
        media_type=_XLSX,
        headers={
            "Content-Disposition": f'attachment; filename="{name}"',
            "X-VAT-Job-Status": job["status"],
        },
    )


@router.post("/api/validate/vat/file/jobs/{job_id}/resume", status_code=202)
async def resume_vat_file_job(
    job_id: str,
    max_cost_usd: Optional[float] = Query(
        default=None, ge=0, description="A new cap (USD); 0 = none."
    ),
) -> dict[str, Any]:
    """Continue a job that stopped (budget cap, cancel, failure) from its next
    unfinished chunk; finished chunks are kept."""
    from vat.jobs import DONE, QUEUED, progress, start

    job = _job_or_404(job_id)
    if job["status"] == DONE:
        raise HTTPException(status_code=409, detail=f"VAT job {job_id} is done.")
    store = _job_store()
    fields: dict[str, Any] = {
        "status": QUEUED,
        "cancel": False,
        "finished_at": None,
        "assembly_attempts": 0,
        "chunks": [dict(c, attempts=0) for c in job["chunks"]],
    }
    if max_cost_usd is not None:
        fields["max_cost_usd"] = max_cost_usd or None
    job = store.update(job_id, **fields)
    start(store, _job_engines, get_settings().vat_job_lease_seconds, job_id)
    return progress(job)


@router.delete("/api/validate/vat/file/jobs/{job_id}")
async def cancel_vat_file_job(
    job_id: str,
    purge: bool = Query(
        default=False, description="Also delete the job's files (only once it has stopped)."
    ),
) -> dict[str, Any]:
    """Cancel a job: it stops after the chunk it is working on (finished
    chunks are kept; resume continues). With ``purge`` a stopped job's files
    are deleted."""
    from vat.jobs import CANCELLED, FINAL, QUEUED, progress

    job = _job_or_404(job_id)
    store = _job_store()
    if purge:
        if job["status"] not in FINAL:
            raise HTTPException(
                status_code=409, detail="Cancel the job first; purge once it has stopped."
            )
        store.delete(job_id)
        return {"id": job_id, "deleted": True}
    if job["status"] == QUEUED and not job.get("lease"):  # no worker to notice the flag
        return progress(store.update(job_id, cancel=True, status=CANCELLED))
    return progress(store.update(job_id, cancel=True))


async def _validate_upload(
    file: UploadFile,
    mode: str,
    *,
    out_suffix: str,
    compare_mode: str | None = None,
    scope: str = "missing",
    vies: bool = True,
    agent_pass: Optional[bool] = None,
) -> StreamingResponse:
    """The shared body of both file endpoints."""
    from openpyxl import load_workbook

    filename = file.filename or ""
    if not filename.lower().endswith((".xlsx", ".xlsm")):
        raise HTTPException(
            status_code=400,
            detail="Uploaded file must be an .xlsx (or .xlsm) workbook.",
        )
    contents = await file.read()
    if not contents:
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")
    try:
        wb = load_workbook(io.BytesIO(contents))
    except Exception as exc:  # noqa: BLE001 - any parse failure is a bad upload
        raise HTTPException(
            status_code=400,
            detail=f"Could not read uploaded file as XLSX: {exc}",
        ) from exc

    client = _client_or_500()
    client.enabled = vies
    mode = _endpoint_mode(mode)
    lookup, compare = _engines(mode, compare_mode, client)
    agent = _agent_or_none(agent_pass, mode, lookup, client)
    logger.info(
        "VAT validation file request received: %s, lookup_missing=%s, compare=%s, vies=%s, "
        "agent_pass=%s",
        filename,
        mode,
        compare_mode,
        vies,
        agent is not None,
    )
    try:
        summary = await validate_workbook(
            wb,
            client,
            source=filename,
            lookup=lookup,
            compare_lookup=compare,
            scope=scope,
            agent=agent,
            log_columns=get_settings().vat_log_columns,
            output_columns=get_settings().vat_output_columns,
        )
    except ValueError as exc:  # no header / no rows / no VAT column
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    finally:
        await _close(lookup, compare, agent)

    out = io.BytesIO()
    wb.save(out)
    out.seek(0)
    stem = filename.rsplit("/", 1)[-1].rsplit(".", 1)[0] or "export"
    return StreamingResponse(
        out,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f'attachment; filename="{stem}{out_suffix}.xlsx"',
            "X-VAT-Rows": str(summary["rows"]),
            "X-VAT-Service-Unavailable": str(summary["vies_service_unavailable_vat_ids"]),
            "X-VAT-Lookup-Mode": mode,
            "X-VAT-Agent-Found": str(
                ((summary.get("lookup") or {}).get("agent_pass") or {}).get("found", "")
            ),
        },
    )
