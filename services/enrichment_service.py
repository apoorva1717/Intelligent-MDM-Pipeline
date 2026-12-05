"""Enrichment outside HTTP: building the orchestrator, turning sheet rows into
records, and writing the result workbook."""

from __future__ import annotations

import io
import logging

from fastapi import HTTPException
from pydantic import AliasChoices, ValidationError

from api.models.enrichment import EnrichmentRecord, EnrichmentResult
from api.output_columns import RESPONSE_COLUMNS
from config import Settings, get_settings
from enrichment.pipeline.orchestrator import Orchestrator
from services.workbook import cell_value, copy_extra_sheets, norm_header

logger = logging.getLogger(__name__)


def get_orchestrator(settings: Settings | None = None) -> Orchestrator:
    """Build an Orchestrator with real or mock clients based on config."""
    if settings is None:
        settings = get_settings()

    mock_clients = None
    if settings.mock_external_calls:
        from services.mock_clients import enrichment_mock_clients

        mock_clients = enrichment_mock_clients(settings)
        logger.info("Mock mode enabled — using mock clients")

    return Orchestrator(settings, mock_clients=mock_clients)


def input_alias_to_field() -> dict[str, str]:
    """Reverse-map every accepted input header/alias (normalised) to its
    model field name."""
    alias_to_field: dict[str, str] = {}
    for field_name, field in EnrichmentRecord.model_fields.items():
        alias = field.validation_alias
        if isinstance(alias, AliasChoices):
            names = list(alias.choices)
        elif isinstance(alias, str):
            names = [alias]
        else:
            names = []
        names.append(field_name)  # populate_by_name is enabled
        for name in names:
            alias_to_field.setdefault(norm_header(name), field_name)
    return alias_to_field


def present_fields(headers: list[str]) -> set[str]:
    """Map a file's header row onto the set of EnrichmentRecord field names it
    actually carries.

    Used by the issue endpoints so the required-field rules only judge columns
    that exist in the file (an enriched export that drops, say, Postal Code is
    not reported as "missing" it).
    """
    alias_to_field = input_alias_to_field()
    present: set[str] = set()
    for header in headers:
        field = alias_to_field.get(norm_header(header))
        if field is not None:
            present.add(field)
    return present


def rows_to_records(row_dicts: list[dict[str, str]]) -> list[EnrichmentRecord]:
    """Validate row dicts into EnrichmentRecords using the shared model.

    Headers are normalised to their canonical model field name first, so a
    column written as "NAME 1", "Name1", or " name 1 " is still recognised
    as the same input field (model_validate alone only honours the exact
    declared aliases).
    """
    alias_to_field = input_alias_to_field()
    records: list[EnrichmentRecord] = []
    errors: list[str] = []
    for index, row_dict in enumerate(row_dicts, start=1):
        # Map each raw header onto the model field it populates; keep the
        # first non-empty value when several headers resolve to one field.
        normalised: dict[str, str] = {}
        for header, value in row_dict.items():
            field = alias_to_field.get(norm_header(header))
            key = field if field is not None else header
            if key not in normalised:
                normalised[key] = value
        try:
            records.append(EnrichmentRecord.model_validate(normalised))
        except ValidationError as exc:
            errors.append(f"row {index}: {exc.errors()[0].get('msg', str(exc))}")

    if errors:
        raise HTTPException(
            status_code=422,
            detail={"message": "Some rows failed validation", "errors": errors},
        )
    return records


def _passthrough_headers(input_headers: list[str], output_headers: list[str]) -> list[str]:
    """Input columns that enrichment neither consumes nor re-emits.

    These are carried through verbatim (e.g. the CRM/scoring columns —
    Sales_Order_*, SleepingCustomer, SF_ID_*, score_* — that
    /api/dedup/score/file needs at the end of the pipeline) so no field is
    lost before it reaches the stage that uses it.
    """
    known = {norm_header(h) for h in output_headers}
    known |= set(input_alias_to_field())
    passthrough: list[str] = []
    seen: set[str] = set()
    for header in input_headers:
        key = norm_header(header)
        if not key or key in known or key in seen:
            continue
        seen.add(key)
        passthrough.append(header)
    return passthrough


def build_output_xlsx(
    results: list[EnrichmentResult],
    input_headers: list[str] | None = None,
    row_dicts: list[dict[str, str]] | None = None,
    source_contents: bytes | None = None,
) -> bytes:
    """Build the result workbook.

    One column per field in the /enrich response body (see
    api.output_columns.RESPONSE_COLUMNS), one row per enriched record.
    Unconsumed input columns are appended verbatim (results arrive in input
    order — see enrich_batch's asyncio.gather — so passthrough values join
    by position) and extra sheets such as "Weights" are copied over, so the
    downstream dedup and scoring stages never lose fields.
    """
    from openpyxl import Workbook

    fields = list(RESPONSE_COLUMNS.keys())
    headers = [RESPONSE_COLUMNS[f] for f in fields]
    passthrough = (
        _passthrough_headers(input_headers, headers)
        if input_headers and row_dicts is not None
        else []
    )

    wb = Workbook()
    ws = wb.active
    ws.append([*headers, *passthrough])

    for index, result in enumerate(results):
        data = result.model_dump()
        row_dict = row_dicts[index] if row_dicts is not None else {}
        ws.append(
            [cell_value(data.get(field)) for field in fields]
            + [row_dict.get(header) for header in passthrough]
        )

    if source_contents is not None:
        copy_extra_sheets(source_contents, wb)

    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()
