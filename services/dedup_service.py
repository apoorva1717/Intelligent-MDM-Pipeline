"""Dedup outside HTTP: building the adjudicator LLM, turning sheet rows into
DedupRows, running the clustering, and writing the result workbook."""

from __future__ import annotations

import io
import logging

from fastapi import HTTPException
from pydantic import ValidationError

from config import Settings
from dedup.clustering.adjudicator import cluster_blocks
from dedup.clustering.flags import v2_blocking, v2_id_conflict, v2_name2
from dedup.clustering.llm import DedupLLM
from dedup.clustering.models import DedupResponse, DedupRow
from dedup.clustering.prompts import prompt_version
from services.workbook import copy_extra_sheets, norm_header

logger = logging.getLogger(__name__)


def get_dedup_llm(settings: Settings):
    """Build the dedup adjudicator LLM, real or mock based on config.

    Mirrors ``get_orchestrator`` — when ``MOCK_EXTERNAL_CALLS`` is set the
    mock client is used so the endpoint runs offline.
    """
    from dedup.clustering.cache import wrap_if_enabled

    if settings.mock_external_calls:
        from services.mock_clients import dedup_mock_llm

        logger.info("Mock mode enabled — using mock dedup LLM")
        return dedup_mock_llm()
    # Unwrapped unless DEDUP_FIXTURE_CACHE_DIR is set, so the shipped path is
    # unchanged; set it to record or replay a run (see dedup/clustering/cache.py).
    return wrap_if_enabled(DedupLLM(settings))


async def cluster_rows(rows: list[DedupRow], llm, settings: Settings) -> DedupResponse:
    """Cluster the rows, then release the LLM's HTTP client.

    The one clustering call behind ``/api/dedup/cluster-block``,
    ``/api/dedup/file`` and ``scripts/run_dedup.py``.
    """
    try:
        return await cluster_blocks(rows, llm, settings=settings)
    finally:
        # Release the cached AsyncAzureOpenAI HTTP client cleanly, matching
        # the orchestrator's lifecycle handling. Mocks expose aclose only
        # when present.
        aclose = getattr(llm, "aclose", None)
        if callable(aclose):
            try:
                await aclose()
            except Exception as exc:  # noqa: BLE001
                logger.info("Dedup LLM aclose failed (non-fatal): %s", exc)


# Normalised header (alnum, lowercase — see ``norm_header``) → DedupRow
# field. Accepts both the human SAP headers used by the enriched export
# ("Customer", "Name 1", "Street 1", …) and the snake_case DedupRow field
# names, so the file produced by /enrich/file can be fed straight in.
DEDUP_HEADER_ALIASES: dict[str, str] = {
    "rowid": "row_id",
    "recordid": "row_id",
    "customer": "row_id",
    "blockid": "block_id",
    "name1": "name1",
    "name2": "name2",
    "name3": "name3",
    "name4": "name4",
    "name5": "name5",
    "street": "street",
    "street1": "street",
    "streetcleaned": "street",
    "houseno": "house_no",
    "housenumber": "house_no",
    "postalcode": "postal_code",
    "zip": "postal_code",
    "city": "city",
    "country": "country",
    "countryregionkey": "country",
    "rorid": "ror_id",
    # "LEI ID" is what /enrich/file writes (api.output_columns.RESPONSE_COLUMNS),
    # and it normalises to the same key as "lei id" / "lei_id" / "LEI_ID".
    # Without this the column bound to nothing and the adjudicator ran without
    # the company legal-entity signal the JSON route carries.
    "leiid": "lei_id",
    "lei": "lei_id",
    "enrichedname": "enriched_name",
    # v2 (C.4). Six columns /enrich/file writes that adjudication never saw.
    # The first three are alternate names and the institution/company verdict —
    # the signals the slot classifier and the acronym/cross-slot candidate
    # rules read. The two provenance columns let an id conflict say WHY it is
    # a conflict rather than only that it is one. "Building" is bound as a
    # hint: it is shown to the model and kept out of blocking and the
    # signature key, because a building is not an entity.
    "operatingname": "operating_name",
    "suggestedname": "suggested_name",
    "recordtype": "record_type",
    "roridprovenance": "ror_id_provenance",
    "leiidprovenance": "lei_id_provenance",
    "building": "building",
}


def rows_to_dedup_rows(row_dicts: list[dict[str, str]]) -> list[DedupRow]:
    """Validate parsed XLSX rows into DedupRows.

    Headers are normalised to their DedupRow field name first (see
    ``DEDUP_HEADER_ALIASES``) so a column written as "Customer", "row_id",
    or "Name 1" is recognised. ``row_id`` is required by the model; a row
    missing it surfaces as a validation error rather than being dropped.

    A header the alias table does not know binds to nothing. That is correct
    for the CRM/scoring columns this stage only passes through, but it is also
    how a missing alias hides: the column is simply discarded and adjudication
    runs one signal short, with no error. Every unrecognised header is
    therefore named once at WARNING level.
    """
    rows: list[DedupRow] = []
    errors: list[str] = []
    unrecognised: dict[str, None] = {}  # insertion-ordered set of raw headers
    for index, row_dict in enumerate(row_dicts, start=1):
        normalised: dict[str, str] = {}
        for header, value in row_dict.items():
            field = DEDUP_HEADER_ALIASES.get(norm_header(header))
            if field is None:
                unrecognised.setdefault(header, None)
                continue
            if field in normalised:
                continue
            normalised[field] = value
        try:
            rows.append(DedupRow.model_validate(normalised))
        except ValidationError as exc:
            errors.append(f"row {index}: {exc.errors()[0].get('msg', str(exc))}")

    if unrecognised:
        logger.warning(
            "dedup file: %d column header(s) matched no DedupRow field and "
            "were not used for adjudication (passed through to the output "
            "unchanged): %s",
            len(unrecognised),
            ", ".join(repr(h) for h in unrecognised),
        )

    if errors:
        raise HTTPException(
            status_code=422,
            detail={"message": "Some rows failed validation", "errors": errors},
        )
    return rows


# Main-sheet result columns. Exactly ONE cluster key is exposed here —
# "Cluster ID" (the stable content hash). Internal keys (Block ID, Signature
# ID) live on the "Dedup Debug" sheet so an approver sees a single cluster
# column and can never confuse which one is authoritative.
DEDUP_RESULT_COLUMNS = ["Cluster ID", "Routing", "LLM Flag", "Confidence", "Reasoning"]
DEDUP_DEBUG_SHEET = "Dedup Debug"
DEDUP_DEBUG_COLUMNS = ["row_id", "Cluster ID", "Block ID", "Signature ID"]

# v2 adds one column, and only while a v2 flag is on: with all three off the
# workbook must have exactly v1's columns. "Link ID" sits beside "Cluster ID"
# because a reader comparing the two is asking the question the pair exists to
# answer — same record, or merely same organisation?
DEDUP_RESULT_COLUMNS_V2 = [
    "Cluster ID",
    "Link ID",
    "Routing",
    "LLM Flag",
    "Confidence",
    "Reasoning",
]
DEDUP_DEBUG_COLUMNS_V2 = [
    "row_id",
    "Cluster ID",
    "Link ID",
    "Block ID",
    "Signature ID",
]

#: Written to every dedup workbook, v1 and v2 alike.
DEDUP_RUN_SHEET = "Run"


def dedup_run_metadata(response: DedupResponse) -> list[tuple[str, str]]:
    """What produced this workbook.

    Until now the output carried no record of the configuration behind it: no
    prompt version, no flag values, no model, no cache mode. Two workbooks
    could differ in every cluster and look identical in provenance, and the
    only way to tell a v1 run from a v2 one was to notice a missing column —
    which is exactly how a run with the flags unset gets mistaken for a run
    with them set.

    Read off the response rather than off the environment where it can be, so
    the sheet reports what the run DID rather than what the process was
    configured to do afterwards.
    """
    from dedup.clustering.cache import current_mode
    from dedup.clustering.flags import BLOCKING, ID_CONFLICT, NAME2, v2_any

    first = response.rows[0] if response.rows else None
    return [
        ("prompt_version", first.prompt_version if first else prompt_version()),
        ("model", first.model if first else ""),
        ("model_version", first.model_version if first else ""),
        (BLOCKING, str(v2_blocking()).lower()),
        (NAME2, str(v2_name2()).lower()),
        (ID_CONFLICT, str(v2_id_conflict()).lower()),
        ("dedup_v2_active", str(v2_any()).lower()),
        ("fixture_cache", current_mode()),
        ("rows_in", str(response.summary.rows_in)),
        ("blocks", str(response.summary.blocks)),
        ("llm_calls", str(response.summary.llm_calls)),
        ("rows_clustered", str(response.summary.rows_clustered)),
        ("rows_unique", str(response.summary.rows_unique)),
        ("rows_manual_review", str(response.summary.rows_manual_review)),
    ]


def build_dedup_xlsx(
    headers: list[str],
    row_dicts: list[dict[str, str]],
    rows: list[DedupRow],
    response: DedupResponse,
    source_contents: bytes | None = None,
) -> bytes:
    """Echo the uploaded sheet with cluster-assignment columns appended.

    The original header row and cell values are preserved verbatim, then the
    result columns in ``DEDUP_RESULT_COLUMNS`` are appended and joined onto
    each row by its ``row_id`` — with a SINGLE cluster key ("Cluster ID", the
    stable content hash). Internal keys (Block ID, Signature ID) are written to
    a separate "Dedup Debug" sheet. Rows the adjudicator did not return (should
    not happen) get blank result cells rather than being dropped. Extra sheets
    (e.g. the scoring "Weights" sheet) are copied over so the downstream
    /api/dedup/score/file stage still sees them.
    """
    from openpyxl import Workbook

    from dedup.clustering.flags import v2_any

    linked = v2_any()
    result_columns = DEDUP_RESULT_COLUMNS_V2 if linked else DEDUP_RESULT_COLUMNS
    debug_columns = DEDUP_DEBUG_COLUMNS_V2 if linked else DEDUP_DEBUG_COLUMNS

    result_by_id = {r.row_id: r for r in response.rows}

    wb = Workbook()
    ws = wb.active
    ws.append([*headers, *result_columns])

    debug_ws = wb.create_sheet(DEDUP_DEBUG_SHEET)
    debug_ws.append(debug_columns)

    # Additive in both directions: v1's data sheets are untouched, and a v1
    # workbook gains the same sheet saying so.
    run_ws = wb.create_sheet(DEDUP_RUN_SHEET)
    run_ws.append(["setting", "value"])
    for setting, value in dedup_run_metadata(response):
        run_ws.append([setting, value])

    for row_dict, parsed in zip(row_dicts, rows):
        values = [row_dict.get(header, "") for header in headers]
        res = result_by_id.get(parsed.row_id)
        if res is None:
            ws.append([*values, *([""] * len(result_columns))])
            continue
        ws.append(
            [
                *values,
                res.cluster_id,
                *([res.link_id] if linked else []),
                res.routing,
                res.llm_flag,
                res.confidence,
                res.reasoning,
            ]
        )
        debug_ws.append(
            [
                res.row_id,
                res.cluster_id,
                *([res.link_id] if linked else []),
                res.block_id,
                res.signature_id,
            ]
        )

    if source_contents is not None:
        copy_extra_sheets(source_contents, wb)

    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()
