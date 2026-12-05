"""Run the deterministic stages over the golden inputs and dump every result.

The issue audit, consolidation and scoring make no model or web call, so their
golden set needs no recordings: fixed input files in, every output value out.
``scripts/gate.py`` runs this and diffs the JSON against
``tests/golden/deterministic/expected.json``.

What it covers, in pipeline order:

* **Issue audit** (``/issues``, ``/issues/json``, ``/issues/compare``): the
  raw tricky-100, the enriched tricky-100 and the enriched stress-200, the
  annotated workbook, the JSON path, and the before/after report.
* **Consolidation** (``/api/preprocess/consolidate`` and ``/file``): the
  stress-200 dedup output, row grain to customer grain.
* **Scoring and election** (``/api/dedup/score/file``): the consolidated
  workbook.

Usage::

    python scripts/run_deterministic.py --json out.json
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import io
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

GOLDEN = ROOT / "tests" / "golden"
TRICKY_RAW = GOLDEN / "enrichment" / "tricky_100_pre.xlsx"
STRESS_ENRICHED = GOLDEN / "dedup" / "stress_200_enriched.xlsx"
#: Frozen outputs of the enrichment and dedup gate runs, committed as inputs so
#: this set does not depend on the recordings.
TRICKY_ENRICHED = GOLDEN / "deterministic" / "tricky_100_enriched.xlsx"
STRESS_DEDUPED = GOLDEN / "deterministic" / "stress_200_dedup.xlsx"


#: The date the scoring baseline was recorded on (see ``_pin_scoring_year``).
SCORING_REFERENCE_DATE = dt.date(2026, 12, 5)


def _pin_scoring_year(on: dt.date) -> None:
    """Make the scoring module's ``datetime.date.today()`` return ``on``."""
    import types

    import dedup.scoring.scoring as scoring

    class _Pinned(dt.date):
        @classmethod
        def today(cls) -> dt.date:
            return on

    pinned = types.SimpleNamespace(**{k: getattr(dt, k) for k in dir(dt) if not k.startswith("_")})
    pinned.date = _Pinned
    scoring.datetime = pinned


def _value(cell: object) -> object:
    if isinstance(cell, (dt.datetime, dt.date, dt.time)):
        return cell.isoformat()
    if cell is None or isinstance(cell, (str, int, float, bool)):
        return cell
    return str(cell)


def _sheets(contents: bytes) -> dict[str, list[list[object]]]:
    """Every sheet's cell values, row by row."""
    from openpyxl import load_workbook

    wb = load_workbook(io.BytesIO(contents), read_only=True, data_only=True)
    out = {
        ws.title: [[_value(c) for c in row] for row in ws.iter_rows(values_only=True)]
        for ws in wb.worksheets
    }
    wb.close()
    return out


def _norm(value: object) -> str:
    """A cell as text, so an echoed input value compares equal to its source
    (the parser stringifies cells and writes blanks as empty strings)."""
    return "" if value is None else str(value)


def _changes(source: bytes, output: bytes) -> dict[str, object]:
    """What a stage did to a workbook that echoes its input.

    Per output sheet: a hash over every cell, so any change at all fails the
    gate, and, readable for a diff, only the columns the stage added or whose
    values differ from the input sheet of the same name, keyed by header. The
    unchanged input columns are left out; the hash still covers them.
    """
    before = _sheets(source)
    out: dict[str, object] = {}
    for title, rows in _sheets(output).items():
        digest = hashlib.sha256(json.dumps(rows, default=str).encode()).hexdigest()
        if not rows:
            out[title] = {"sha256": digest, "rows": 0, "columns": {}}
            continue
        src = before.get(title)
        src_cols: dict[str, list[str]] = {}
        if src:
            for i, header in enumerate(src[0]):
                src_cols.setdefault(
                    _norm(header), [_norm(r[i]) if i < len(r) else "" for r in src[1:]]
                )
        columns = {}
        for i, header in enumerate(rows[0]):
            values = [r[i] if i < len(r) else None for r in rows[1:]]
            if src_cols.get(_norm(header)) != [_norm(v) for v in values]:
                columns[_norm(header)] = values
        out[title] = {"sha256": digest, "rows": len(rows) - 1, "columns": columns}
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--json", dest="json_out", required=True, help="Where to write the results.")
    args = ap.parse_args()

    from dedup.consolidate.consolidate import consolidate_rows
    from dedup.consolidate.consolidate_xlsx import consolidate_workbook
    from dedup.scoring.scoring_xlsx import score_workbook
    from services.issues_service import (
        audit_rows,
        audit_workbook,
        build_comparison_xlsx,
        build_issues_xlsx,
        json_rows,
    )
    from services.workbook import parse_xlsx

    result: dict[str, object] = {}

    # --- Issue audit -------------------------------------------------------
    audits = {}
    for name, path in (
        ("tricky_raw", TRICKY_RAW),
        ("tricky_enriched", TRICKY_ENRICHED),
        ("stress_enriched", STRESS_ENRICHED),
    ):
        headers, row_dicts = parse_xlsx(path.read_bytes())
        records, issues = audit_rows(headers, row_dicts)
        audits[name] = [
            {"record_id": record.record_id, "issues": codes}
            for record, codes in zip(records, issues)
        ]
        if name == "tricky_raw":
            result["issues_workbook"] = _changes(
                path.read_bytes(), build_issues_xlsx(headers, row_dicts, issues)
            )
            # The JSON route's path: the same rows sent as JSON objects.
            j_headers, j_rows = json_rows(row_dicts)
            j_records, j_issues = audit_rows(j_headers, j_rows)
            result["issues_json"] = [
                {"record_id": record.record_id, "issues": codes}
                for record, codes in zip(j_records, j_issues)
            ]
    result["issues"] = audits
    result["issues_compare"] = _sheets(
        build_comparison_xlsx(
            audit_workbook(TRICKY_RAW.read_bytes(), TRICKY_RAW.name),
            audit_workbook(TRICKY_ENRICHED.read_bytes(), TRICKY_ENRICHED.name),
        )
    )

    # --- Consolidation -----------------------------------------------------
    deduped = STRESS_DEDUPED.read_bytes()
    consolidated, c_summary = consolidate_workbook(deduped, None)
    result["consolidate_file"] = {
        "summary": c_summary.model_dump(mode="json"),
        "sheets": _changes(deduped, consolidated),
    }
    _, row_dicts = parse_xlsx(deduped)
    c_rows, c_json_summary = consolidate_rows(row_dicts, warn_batch_boundary=True)
    # Every input row comes back with the consolidated columns appended; the
    # echoed input is covered by a hash, the added columns are listed.
    added = [{k: v for k, v in row.items() if k not in src} for row, src in zip(c_rows, row_dicts)]
    result["consolidate_json"] = {
        "summary": c_json_summary.model_dump(mode="json"),
        "rows": len(c_rows),
        "echoed_sha256": hashlib.sha256(
            json.dumps(
                [{k: row[k] for k in src} for row, src in zip(c_rows, row_dicts)],
                default=str,
                sort_keys=True,
            ).encode()
        ).hexdigest(),
        "added": added,
    }

    # --- Scoring and election ---------------------------------------------
    # Scoring bands "last used" by years before today's year, so the golden
    # result would change every 1 January. Pin it to the year the baseline was
    # recorded in; only this script sees the pinned date.
    _pin_scoring_year(SCORING_REFERENCE_DATE)
    scored, s_summary = score_workbook(consolidated)
    result["score_file"] = {
        "summary": s_summary.model_dump(mode="json"),
        "sheets": _changes(consolidated, scored),
    }

    Path(args.json_out).write_text(
        json.dumps(result, indent=1, ensure_ascii=False, default=str) + "\n", encoding="utf-8"
    )
    print(
        f"issues: {sum(len(v) for v in audits.values())} records audited; "
        f"consolidated {c_summary.rows_out} rows; "
        f"scored {s_summary.rows_in} rows into {s_summary.clusters} clusters"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
