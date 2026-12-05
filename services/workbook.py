"""Reading and writing XLSX workbooks: the parts every file endpoint shares."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from openpyxl.workbook.workbook import Workbook

import io
import logging

from fastapi import HTTPException

logger = logging.getLogger(__name__)


def norm_header(name: str) -> str:
    """Normalise a column header for tolerant matching.

    Real spreadsheet exports vary in case, surrounding/internal whitespace,
    and punctuation (e.g. "Name 1" vs "name1" vs "NAME 1 "). Collapsing
    those differences lets enriched values land back on the right original
    column instead of being appended as a duplicate.
    """
    return "".join(ch for ch in str(name).lower() if ch.isalnum())


def parse_xlsx(contents: bytes) -> tuple[list[str], list[dict[str, str]]]:
    """Parse an uploaded XLSX into (headers, row dicts).

    The first non-empty row is the header row; its cells map onto the SAP
    column names accepted by EnrichmentRecord (e.g. "Name 1", "Customer").
    Each subsequent non-blank row becomes a dict keyed by header.
    """
    try:
        from openpyxl import load_workbook
    except ImportError as exc:  # pragma: no cover - dependency guard
        raise HTTPException(
            status_code=500,
            detail="openpyxl is required to parse XLSX uploads but is not installed.",
        ) from exc

    try:
        workbook = load_workbook(io.BytesIO(contents), read_only=True, data_only=True)
    except Exception as exc:  # noqa: BLE001 - any parse failure is a bad upload
        raise HTTPException(
            status_code=400,
            detail=f"Could not read uploaded file as XLSX: {exc}",
        ) from exc

    sheet = workbook.active
    rows = sheet.iter_rows(values_only=True)

    # Locate the header row (skip leading fully-empty rows).
    headers: list[str] = []
    for raw_header in rows:
        if raw_header is None:
            continue
        candidate = [str(cell).strip() if cell is not None else "" for cell in raw_header]
        if any(candidate):
            headers = candidate
            break

    if not headers:
        workbook.close()
        raise HTTPException(status_code=400, detail="Uploaded XLSX has no header row.")

    row_dicts: list[dict[str, str]] = []
    for raw_row in rows:
        if raw_row is None:
            continue
        row_dict: dict[str, str] = {}
        for header, cell in zip(headers, raw_row):
            if not header or cell is None:
                continue
            value = str(cell).strip()
            if value:
                row_dict[header] = value
        if row_dict:  # skip entirely blank rows
            row_dicts.append(row_dict)

    workbook.close()

    if not row_dicts:
        raise HTTPException(status_code=400, detail="No data rows found in uploaded XLSX.")

    return headers, row_dicts


def copy_extra_sheets(contents: bytes, wb: Workbook) -> None:
    """Copy every sheet except the data sheet (values only) from the uploaded
    workbook into ``wb``.

    The pipeline is /enrich/file -> /api/dedup/file -> /api/dedup/score/file,
    and the scoring workbook ships a "Weights" sheet the last stage reads.
    Rebuilding the output workbook must not silently drop such sheets on the
    way through.
    """
    from openpyxl import load_workbook

    try:
        src = load_workbook(io.BytesIO(contents), read_only=True, data_only=True)
    except Exception:  # noqa: BLE001 - the upload already parsed once; be lenient
        logger.debug("copy_extra_sheets: exception ignored", exc_info=True)
        return
    active_title = src.active.title if src.active else None
    for sheet in src.worksheets:
        if sheet.title == active_title:
            continue
        out = wb.create_sheet(sheet.title)
        for row in sheet.iter_rows(values_only=True):
            out.append(list(row))
    src.close()


def cell_value(value: object) -> object:
    """Render one response value as an XLSX cell.

    openpyxl accepts only scalars, so a list-valued response field
    (``flag_codes``, ``flagged_fields``) is joined into the semicolon-separated
    form the other multi-value columns already use. Every other value is
    written unchanged — this is a serialisation adapter, not a transform.
    """
    if isinstance(value, (list, tuple)):
        return "; ".join(str(v) for v in value) or None
    return value
