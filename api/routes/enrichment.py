"""Enrichment routes: JSON in and out, and the XLSX twin."""

from __future__ import annotations

import logging
from typing import Literal, Optional

from fastapi import APIRouter, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import JSONResponse, StreamingResponse

from api.models.enrichment import EnrichmentOptions, EnrichmentRequest, EnrichmentResponse
from api.routes._uploads import output_name, read_workbook_upload, xlsx_attachment
from config import get_settings
from services import enrichment_jobs
from services.enrichment_service import build_output_xlsx, get_orchestrator, rows_to_records
from services.workbook import parse_xlsx

logger = logging.getLogger(__name__)

router = APIRouter()


@router.post("/enrich", response_model=EnrichmentResponse)
async def enrich_records(request: EnrichmentRequest) -> EnrichmentResponse:
    """Main enrichment endpoint — processes a batch of customer master data records.

    Always returns HTTP 200 for valid requests.  Per-record errors are
    reported in each result's `error` field.  HTTP 422 for validation
    errors (Pydantic).  HTTP 400 only for empty records array (handled
    by Pydantic min_length=1).
    """
    settings = get_settings()
    orchestrator = get_orchestrator(settings)

    logger.info(
        "Enrichment request received: %d records, concurrency=%d",
        len(request.records),
        request.options.max_concurrency,
    )

    response = await orchestrator.enrich_batch(request.records, request.options)
    return response


# ── /enrich as a job (services/enrichment_jobs.py) ───────────────────────────

#: Seconds a poller is asked to wait before the next poll.
_POLL_AFTER_SECONDS = "10"


def _job_url(http_request: Request, job_id: str) -> str:
    """The absolute URL to poll. Behind a proxy that ends TLS, the forwarded
    scheme and host are the ones the caller used."""
    url = http_request.url_for("get_enrich_job", job_id=job_id)
    proto = http_request.headers.get("x-forwarded-proto")
    host = http_request.headers.get("x-forwarded-host")
    if proto:
        url = url.replace(scheme=proto.split(",")[0].strip())
    if host:
        url = url.replace(netloc=host.split(",")[0].strip())
    return str(url)


def _accepted(http_request: Request, job: dict) -> JSONResponse:
    return JSONResponse(
        status_code=202,
        content=enrichment_jobs.status(job),
        headers={
            "Location": _job_url(http_request, job["id"]),
            "Retry-After": _POLL_AFTER_SECONDS,
        },
    )


@router.post("/enrich/jobs", status_code=202)
async def create_enrich_job(request: EnrichmentRequest, http_request: Request) -> JSONResponse:
    """``/enrich`` as a background job: the same request body, answered at
    once with ``202 Accepted`` and a ``Location`` header to poll.

    ``GET`` on that URL answers ``202`` while the batch runs and ``200`` with
    exactly the body ``/enrich`` returns once it is done (``500`` if the job
    failed). Azure Data Factory's Web activity follows this by itself, so no
    request is held open past Azure's 230 s limit.
    """
    settings = get_settings()
    store = enrichment_jobs.store_from_settings(settings)
    enrichment_jobs.purge_old(store, settings.enrich_job_keep_hours)
    job = enrichment_jobs.create_job(store, await http_request.body(), len(request.records))
    enrichment_jobs.start(store, job["id"], settings.enrich_job_lease_seconds, request)
    logger.info(
        "Enrichment job %s created: %d records, concurrency=%d",
        job["id"],
        len(request.records),
        request.options.max_concurrency,
    )
    return _accepted(http_request, store.read(job["id"]))


@router.get("/enrich/jobs/{job_id}", name="get_enrich_job")
async def get_enrich_job(job_id: str, http_request: Request) -> JSONResponse:
    """The job: ``202`` while it runs, ``200`` with the ``/enrich`` response
    body when done, ``500`` when it failed, ``404`` when unknown."""
    settings = get_settings()
    store = enrichment_jobs.store_from_settings(settings)
    try:
        job = enrichment_jobs.poll(store, job_id, settings.enrich_job_lease_seconds)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"No enrichment job {job_id}.") from None
    if job["status"] == enrichment_jobs.DONE:
        return JSONResponse(status_code=200, content=enrichment_jobs.result(store, job_id))
    if job["status"] == enrichment_jobs.FAILED:
        return JSONResponse(
            status_code=500,
            content={"detail": f"Enrichment job {job_id} failed: {job.get('error')}"},
        )
    return _accepted(http_request, job)


@router.post("/enrich/file")
async def enrich_file(
    file: UploadFile = File(..., description="XLSX file of customer master data records"),
    max_concurrency: int = Query(default=5, ge=1, le=20),
    serp_provider: Literal["serpapi", "duckduckgo"] = Query(default="serpapi"),
    skip_tier: Optional[int] = Query(default=None),
) -> StreamingResponse:
    """Enrichment endpoint that takes an XLSX upload and returns an XLSX.

    The spreadsheet uses the same input fields as the /enrich request
    records (SAP column headers). Each data row is turned into one
    EnrichmentRecord, the records are enriched exactly as the JSON /enrich
    endpoint does, and the results are written to a workbook with one column
    per field in the /enrich response body (see api.output_columns).
    """
    filename, contents = await read_workbook_upload(file)

    headers, row_dicts = parse_xlsx(contents)
    records = rows_to_records(row_dicts)
    options = EnrichmentOptions(
        max_concurrency=max_concurrency,
        serp_provider=serp_provider,
        skip_tier=skip_tier,
    )
    request = EnrichmentRequest(records=records, options=options)

    settings = get_settings()
    orchestrator = get_orchestrator(settings)

    logger.info(
        "Enrichment file request received: %s, %d records, concurrency=%d",
        filename,
        len(request.records),
        request.options.max_concurrency,
    )

    response = await orchestrator.enrich_batch(request.records, request.options)

    output_bytes = build_output_xlsx(response.results, headers, row_dicts, source_contents=contents)

    return xlsx_attachment(output_bytes, output_name(filename, "enriched"))
