"""Dedup routes: clustering (JSON and XLSX) and scoring with golden-record
election (JSON and XLSX)."""

from __future__ import annotations

import logging
import time

from fastapi import APIRouter, File, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, StreamingResponse

from api.routes import _jobs
from api.routes._uploads import output_name, read_workbook_upload, xlsx_attachment
from config import get_settings
from dedup.clustering.models import DedupRequest, DedupResponse
from dedup.scoring.scoring import (
    DuplicateRowIdError,
    ScoringRequest,
    ScoringResponse,
    build_summary,
    coerce_weights,
    elect_golden_records,
    load_weights,
)
from dedup.scoring.scoring import (
    detect_issues as detect_dedup_issues,
)
from dedup.scoring.scoring_xlsx import ScoringFileError, score_workbook
from services import enrichment_jobs
from services.dedup_service import (
    build_dedup_xlsx,
    cluster_rows,
    dedup_run_metadata,
    get_dedup_llm,
    rows_to_dedup_rows,
)
from services.workbook import parse_xlsx

logger = logging.getLogger(__name__)

router = APIRouter()


@router.post("/api/dedup/cluster-block", response_model=DedupResponse)
async def dedup_cluster_block(request: DedupRequest) -> DedupResponse:
    """Phase 2 "Pass 2" deduplication adjudicator.

    Takes address-gated candidate rows (already cleared by DATAshaper's
    address gates — same country + postal code + street) grouped into one or
    more blocks, decides which rows refer to the same (institution,
    department) entity, and returns cluster assignments. Auth is inherited
    from the Azure Function App (same key/function-auth pattern as the other
    endpoints); the function is JSON in / JSON out and never reads files.
    """
    settings = get_settings()
    llm = get_dedup_llm(settings)

    logger.info("Dedup request received: %d rows", len(request.rows))

    return await cluster_rows(request.rows, llm, settings)


@router.post("/api/dedup/cluster-block/jobs", status_code=202)
async def create_dedup_job(request: DedupRequest, http_request: Request) -> JSONResponse:
    """``/api/dedup/cluster-block`` as a background job: the same request
    body, answered at once with ``202 Accepted`` and a ``Location`` to poll.

    ``GET`` on that URL answers ``202`` while the rows are clustered and
    ``200`` with exactly the body ``/api/dedup/cluster-block`` returns once it
    is done (``500`` if the job failed). Azure Data Factory's Web activity
    follows this by itself, so no request is held open past Azure's 230 s limit.
    """
    job = await _jobs.create(http_request, enrichment_jobs.DEDUP, request, len(request.rows))
    logger.info("Dedup job %s created: %d rows", job["id"], len(request.rows))
    return _jobs.accepted(http_request, "get_dedup_job", job)


@router.get("/api/dedup/cluster-block/jobs/{job_id}", name="get_dedup_job")
async def get_dedup_job(job_id: str, http_request: Request) -> JSONResponse:
    """The job: ``202`` while it runs, ``200`` with the
    ``/api/dedup/cluster-block`` response body when done, ``500`` when it
    failed, ``404`` when unknown."""
    return _jobs.poll(http_request, "get_dedup_job", enrichment_jobs.DEDUP, job_id)


@router.post("/api/dedup/file")
async def dedup_file(
    file: UploadFile = File(..., description="XLSX file of address-gated candidate rows"),
) -> StreamingResponse:
    """Dedup adjudicator that takes an XLSX upload and returns an XLSX.

    The spreadsheet uses the same fields as the /api/dedup/cluster-block
    request rows — it accepts the human SAP headers emitted by /enrich/file
    ("Customer", "Name 1", "Street 1", …) or the snake_case DedupRow field
    names. Each data row becomes one DedupRow, the rows are clustered exactly
    as the JSON endpoint does, and the uploaded sheet is returned with the
    cluster-assignment columns appended (one row per input row).
    """
    filename, contents = await read_workbook_upload(file)

    headers, row_dicts = parse_xlsx(contents)
    rows = rows_to_dedup_rows(row_dicts)

    settings = get_settings()
    llm = get_dedup_llm(settings)

    logger.info("Dedup file request received: %s, %d rows", filename, len(rows))

    response = await cluster_rows(rows, llm, settings)

    output_bytes = build_dedup_xlsx(headers, row_dicts, rows, response, source_contents=contents)

    # The same facts as the "Run" sheet, on the response itself, so a caller
    # piping the body to a file can tell which configuration produced it
    # without opening the workbook.
    run = dict(dedup_run_metadata(response))
    return xlsx_attachment(
        output_bytes,
        output_name(filename, "dedup"),
        extra_headers={
            "X-Dedup-Prompt-Version": run["prompt_version"],
            "X-Dedup-Model": run["model"],
            "X-Dedup-V2-Blocking": run["DEDUP_V2_BLOCKING"],
            "X-Dedup-V2-Name2": run["DEDUP_V2_NAME2"],
            "X-Dedup-V2-Id-Conflict": run["DEDUP_V2_ID_CONFLICT"],
            "X-Dedup-Fixture-Cache": run["fixture_cache"],
        },
    )


# ---------------------------------------------------------------------------
# Scoring + golden-record election (Phase 2 "Pass 3")
# ---------------------------------------------------------------------------


@router.post("/api/dedup/score", response_model=ScoringResponse)
async def dedup_score(request: ScoringRequest) -> ScoringResponse:
    """Deterministic scoring + golden-record election.

    Separate from /api/dedup/cluster-block on purpose: clustering and
    election have different inputs, cadences, and cost profiles — election
    is pure arithmetic over dedup/scoring/weights.json and can be re-run on retuned
    weights without paying for LLM adjudication again. No LLM is involved.

    An empty rows list returns 200 with an empty result and zeroed summary;
    a duplicated row_id returns 400 (a duplicated BP number means a broken
    upstream join; scoring it would double-elect).
    """
    request_start = time.perf_counter()
    logger.info("Scoring request received: %d rows", len(request.rows))

    # Optional weights override — same all-or-nothing semantics as the
    # /api/dedup/score/file Weights sheet: a valid override applies wholesale,
    # a malformed one is ignored wholesale with a warning (never a hard error).
    weights = None
    request_warnings: list[str] = []
    if request.weights is not None:
        weights, reason = coerce_weights(request.weights, load_weights(), source="Weights payload")
        if weights is None:
            request_warnings.append(reason)
            logger.warning("scoring request: %s", reason)

    try:
        results = elect_golden_records(request.rows, weights)
    except DuplicateRowIdError as exc:
        raise HTTPException(
            status_code=400,
            detail=f"Duplicate row_id(s) in request: {', '.join(exc.row_ids)}",
        ) from exc

    summary = build_summary(results, warnings=request_warnings)
    issues = detect_dedup_issues(request.rows, results)
    logger.info(
        "scoring_request",
        extra={
            "summary": summary.model_dump(),
            "issues": len(issues),
            "total_latency_ms": int((time.perf_counter() - request_start) * 1000),
        },
    )
    return ScoringResponse(rows=results, summary=summary, issues=issues)


@router.post("/api/dedup/score/file")
async def dedup_score_file(
    file: UploadFile = File(..., description="Scoring XLSX (dedup test data with score_* columns)"),
) -> StreamingResponse:
    """Scoring + election endpoint that takes an XLSX upload and returns it filled.

    The uploaded workbook is edited IN PLACE with openpyxl — the "Weights"
    sheet and every original column survive untouched; only the empty
    score_*/derived/election columns are written (located by header name,
    never by index). A parseable Weights sheet overrides dedup/scoring/weights.json
    wholesale; a broken one is ignored wholesale with a warning in the
    logged summary. Rows with a blank Customer cell are skipped and counted
    in summary.errors.
    """
    request_start = time.perf_counter()
    filename, contents = await read_workbook_upload(file)

    try:
        output_bytes, summary = score_workbook(contents)
    except DuplicateRowIdError as exc:
        raise HTTPException(
            status_code=400,
            detail=f"Duplicate Customer number(s) in file: {', '.join(exc.row_ids)}",
        ) from exc
    except ScoringFileError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    logger.info(
        "scoring_request",
        extra={
            "summary": summary.model_dump(),
            # "filename" is a reserved LogRecord attribute — use upload_name.
            "upload_name": filename,
            "total_latency_ms": int((time.perf_counter() - request_start) * 1000),
        },
    )

    return xlsx_attachment(output_bytes, output_name(filename, "scored"))
