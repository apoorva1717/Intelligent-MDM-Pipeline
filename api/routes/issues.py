"""Issue-audit routes: annotate a file, audit JSON, compare before and after."""

from __future__ import annotations

import logging

from fastapi import APIRouter, File, Request, UploadFile
from fastapi.responses import JSONResponse, StreamingResponse

from api.models.issues import IssueDetectionRequest, IssueDetectionResponse
from api.routes import _jobs
from api.routes._uploads import output_name, read_workbook_upload, xlsx_attachment
from services import enrichment_jobs
from services.issues_service import (
    audit_json,
    audit_rows,
    audit_workbook,
    build_comparison_xlsx,
    build_issues_xlsx,
)
from services.workbook import parse_xlsx

logger = logging.getLogger(__name__)

router = APIRouter()


@router.post("/issues")
async def detect_file_issues(
    file: UploadFile = File(..., description="XLSX file of customer master data records"),
) -> StreamingResponse:
    """Audit an XLSX upload against the Issue Catalogue and return it annotated.

    Each data row is checked against the deterministic issue-detection rules
    (see ``issues.issue_detection``). The uploaded sheet is returned
    unchanged with a single appended ``Issues`` column listing every issue
    code found on that row (semicolon-separated, codes only). This is a pure
    audit: no enrichment, LLM, or external call is made.
    """
    filename, contents = await read_workbook_upload(file)

    headers, row_dicts = parse_xlsx(contents)
    records, issues_per_row = audit_rows(headers, row_dicts)

    logger.info(
        "Issues file request received: %s, %d records, %d with issues",
        filename,
        len(records),
        sum(1 for issues in issues_per_row if issues),
    )

    output_bytes = build_issues_xlsx(headers, row_dicts, issues_per_row)

    return xlsx_attachment(output_bytes, output_name(filename, "issues"))


@router.post("/issues/json", response_model=IssueDetectionResponse)
async def detect_json_issues(request: IssueDetectionRequest) -> IssueDetectionResponse:
    """JSON twin of ``POST /issues`` — audit records against the Issue Catalogue.

    Takes the same content the file endpoint takes, as JSON: one object per
    row carrying the file's columns keyed by header (``"Customer"``,
    ``"Name 1"``, ``"Postal Code"`` …). Returns one ``{record_id, issues}``
    entry per record, in request order, where ``issues`` holds the codes
    detected for that record — the same list the file endpoint writes into
    its ``Issues`` column.

    Detection is column-aware over the union of keys present across the
    request's records, so send every column the row has (including empty
    ones) to get the same verdict the workbook would produce. This is a pure
    audit: no enrichment, LLM, or external call is made.
    """
    return audit_json(request.records)


@router.post("/issues/json/jobs", status_code=202)
async def create_issues_job(request: IssueDetectionRequest, http_request: Request) -> JSONResponse:
    """``/issues/json`` as a background job: the same request body, answered
    at once with ``202 Accepted`` and a ``Location`` to poll.

    ``GET`` on that URL answers ``202`` while the audit runs and ``200`` with
    exactly the body ``/issues/json`` returns once it is done (``500`` if the
    job failed). Azure Data Factory's Web activity follows this by itself.
    """
    job = await _jobs.create(http_request, enrichment_jobs.ISSUES, request, len(request.records))
    logger.info("Issues job %s created: %d records", job["id"], len(request.records))
    return _jobs.accepted(http_request, "get_issues_job", job)


@router.get("/issues/json/jobs/{job_id}", name="get_issues_job")
async def get_issues_job(job_id: str, http_request: Request) -> JSONResponse:
    """The job: ``202`` while it runs, ``200`` with the ``/issues/json``
    response body when done, ``500`` when it failed, ``404`` when unknown."""
    return _jobs.poll(http_request, "get_issues_job", enrichment_jobs.ISSUES, job_id)


@router.post("/issues/compare")
async def compare_file_issues(
    original: UploadFile = File(..., description="Raw (pre-enrichment) XLSX"),
    enriched: UploadFile = File(..., description="Enriched (post-pipeline) XLSX"),
) -> StreamingResponse:
    """Audit two files and report how many issues the pipeline reduced.

    Runs the deterministic issue detector over both the ``original`` and the
    ``enriched`` workbook, joins their rows by record id, and returns an XLSX
    report: a summary (totals + per-code Before/After/Delta) and a per-record
    breakdown of which issues were resolved vs newly introduced.

    Detection is column-aware, so a required-field rule never counts a column
    as "missing" in a file that simply doesn't carry it (e.g. the enriched
    export dropping Postal Code) — the before/after counts stay apples-to-apples.
    """
    before_name, before_contents = await read_workbook_upload(original, name_in_error=True)
    before_map = audit_workbook(before_contents, before_name)
    after_name, after_contents = await read_workbook_upload(enriched, name_in_error=True)
    after_map = audit_workbook(after_contents, after_name)

    logger.info(
        "Issues compare request: original=%s (%d records), enriched=%s (%d records)",
        original.filename,
        len(before_map),
        enriched.filename,
        len(after_map),
    )

    output_bytes = build_comparison_xlsx(before_map, after_map)
    return xlsx_attachment(output_bytes, "issue_reduction_report.xlsx")
