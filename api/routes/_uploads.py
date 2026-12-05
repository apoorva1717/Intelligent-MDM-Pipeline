"""What every XLSX-in, XLSX-out route does with its upload and its response."""

from __future__ import annotations

import io

from fastapi import HTTPException, UploadFile
from fastapi.responses import StreamingResponse

XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


async def read_workbook_upload(
    file: UploadFile, *, name_in_error: bool = False
) -> tuple[str, bytes]:
    """Check the upload is a non-empty workbook and return ``(filename, bytes)``.

    ``name_in_error`` puts the file's own name in the 400 message, for the
    route that takes two uploads and has to say which one was wrong.
    """
    filename = file.filename or ""
    subject = (filename or "Uploaded file") if name_in_error else "Uploaded file"
    if not filename.lower().endswith((".xlsx", ".xlsm")):
        raise HTTPException(
            status_code=400,
            detail=f"{subject} must be an .xlsx (or .xlsm) workbook.",
        )

    contents = await file.read()
    if not contents:
        raise HTTPException(status_code=400, detail=f"{subject} is empty.")
    return filename, contents


def output_name(filename: str, suffix: str) -> str:
    """``<upload stem>_<suffix>.xlsx``, or ``records_<suffix>.xlsx`` for a nameless upload."""
    stem = filename.rsplit("/", 1)[-1].rsplit(".", 1)[0] or "records"
    return f"{stem}_{suffix}.xlsx"


def xlsx_attachment(
    output_bytes: bytes, out_name: str, extra_headers: dict[str, str] | None = None
) -> StreamingResponse:
    """The workbook as a file download."""
    return StreamingResponse(
        io.BytesIO(output_bytes),
        media_type=XLSX_MEDIA_TYPE,
        headers={
            "Content-Disposition": f'attachment; filename="{out_name}"',
            **(extra_headers or {}),
        },
    )
