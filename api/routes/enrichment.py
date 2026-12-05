"""Enrichment routes: JSON in and out, and the XLSX twin."""

from __future__ import annotations

import logging
from typing import Literal, Optional

from fastapi import APIRouter, File, Query, UploadFile
from fastapi.responses import StreamingResponse

from api.models.enrichment import EnrichmentOptions, EnrichmentRequest, EnrichmentResponse
from api.routes._uploads import output_name, read_workbook_upload, xlsx_attachment
from config import get_settings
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
