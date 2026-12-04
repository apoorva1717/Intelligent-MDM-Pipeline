"""Conflict groups (vat/review_groups.py::conflict_group) on the review-ready workbook.

Usage::

    python tools/vat_conflict_groups.py [--sample 20] [--seed 13]

Input: data/VAT/DE_VAT_FINAL_einvoicing_ALL_review_ready_v2.xlsx, only read.
Output: data/VAT/DE_VAT_FINAL_einvoicing_ALL_review_ready_v3.xlsx (not
committed): the same workbook with ``Review_Group`` and ``Review_Group_Why``
on every Conflict row — "1 likely right (own page, only number)", "3
doubtful" or "4 likely wrong". No row moves. A new sheet "Conflict sample to
check" holds ``--sample`` random likely-right and as many likely-wrong rows
with empty columns for the reviewer's verdict, so the groups can be checked
before any row is moved. No calls (no model, no VIES).
"""

from __future__ import annotations

import argparse
import random
import sys
from collections import Counter
from copy import copy
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

INPUT = _ROOT / "data" / "VAT" / "DE_VAT_FINAL_einvoicing_ALL_review_ready_v2.xlsx"
OUT = _ROOT / "data" / "VAT" / "DE_VAT_FINAL_einvoicing_ALL_review_ready_v3.xlsx"
CONFLICT = " - Conflict"
COLUMNS = ("Review_Group", "Review_Group_Why")
SAMPLE_SHEET = "Conflict sample to check"
SAMPLE_COLUMNS = [
    "Sheet",
    "Customer",
    "Name",
    "Name 2",
    "Street",
    "Postal Code",
    "City",
    "VAT_Proposed",
    "VAT_Found_Source_URL",
    "Page_DE_Numbers",
    "Name_Check",
    "Address_Check",
    "Issue_Flags",
    "Review_Group",
    "Review_Group_Why",
    "VAT_Why",
    "Your verdict (right / wrong / unsure)",
    "Your note",
]


def _header(ws) -> list:
    h = [c.value for c in ws[1]]
    while h and h[-1] is None:
        h.pop()
    return h


def _add_columns(ws, h: list) -> None:
    """Append the group columns to the header, styled like its last cell."""
    src = ws.cell(row=1, column=len(h))
    for name in COLUMNS:
        if name in h:
            continue
        cell = ws.cell(row=1, column=len(h) + 1, value=name)
        cell.font, cell.fill, cell.alignment, cell.border = (
            copy(src.font),
            copy(src.fill),
            copy(src.alignment),
            copy(src.border),
        )
        h.append(name)


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--sample", type=int, default=20, help="Rows per group in the sample sheet.")
    ap.add_argument("--seed", type=int, default=13)
    args = ap.parse_args()

    from openpyxl import load_workbook

    from vat.review_groups import CONFLICT_RIGHT, WRONG, conflict_group

    wb = load_workbook(INPUT)
    counts: Counter = Counter()
    pool: dict[str, list[dict]] = {CONFLICT_RIGHT: [], WRONG: []}
    for ws in [w for w in wb.worksheets if w.title.endswith(CONFLICT)]:
        h = _header(ws)
        _add_columns(ws, h)
        col_group, col_why = h.index(COLUMNS[0]) + 1, h.index(COLUMNS[1]) + 1
        for r in range(2, ws.max_row + 1):
            row = {name: ws.cell(row=r, column=j + 1).value for j, name in enumerate(h)}
            if not any(v is not None for k, v in row.items() if k not in COLUMNS):
                continue
            group, why = conflict_group(row)
            ws.cell(row=r, column=col_group, value=group)
            ws.cell(row=r, column=col_why, value=why)
            counts[(ws.title, group)] += 1
            if group in pool:
                pool[group].append(
                    {**row, "Sheet": ws.title, "Review_Group": group, "Review_Group_Why": why}
                )
        if ws.auto_filter.ref:
            ws.auto_filter.ref = ws.dimensions

    if SAMPLE_SHEET in wb.sheetnames:
        del wb[SAMPLE_SHEET]
    sample = wb.create_sheet(SAMPLE_SHEET)
    sample.append(SAMPLE_COLUMNS)
    rng = random.Random(args.seed)
    for group in (CONFLICT_RIGHT, WRONG):
        rows = pool[group]
        for row in rng.sample(rows, min(args.sample, len(rows))):
            sample.append([row.get(c) for c in SAMPLE_COLUMNS])
    sample.freeze_panes = "A2"
    sample.auto_filter.ref = sample.dimensions
    wb.save(OUT)

    for (sheet, g), n in sorted(counts.items()):
        print(f"  {sheet}: {g}: {n}")
    total = Counter()
    for (_, g), n in counts.items():
        total[g] += n
    print(f"Conflict rows by group: {dict(total)}")
    print(f"Sample: {sample.max_row - 1} rows on '{SAMPLE_SHEET}'")
    print(f"Wrote {OUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
