"""Add the supplied ("before") name columns to an enriched workbook and
highlight every name cell the enrichment changed.

For each of Name 1 to Name 5 a column "Name N (before)" is put directly to the
left of "Name N", filled from the input workbook (rows matched on "Customer").
The enriched cell is then highlighted:

* yellow  - the text changed (rewritten, filled, moved or emptied);
* grey    - only upper / lower case changed.

Running it again on the same workbook refreshes the columns instead of adding
them a second time.

Usage::

    python tools/add_before_names.py data/eval/tricky_100_pre.xlsx \
        data/eval/tricky_100_post_sol.xlsx
"""

from __future__ import annotations

import argparse
import sys

import openpyxl
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter

NAMES = ["Name 1", "Name 2", "Name 3", "Name 4", "Name 5"]
KEY = "Customer"
CHANGED = PatternFill(fill_type="solid", start_color="FFFFE066", end_color="FFFFE066")
CASE_ONLY = PatternFill(fill_type="solid", start_color="FFE3E3E3", end_color="FFE3E3E3")
NO_FILL = PatternFill(fill_type=None)
BEFORE_FONT = Font(color="FF666666")
WIDTH = 34


def _text(value) -> str:
    return " ".join(str(value).split()) if value is not None else ""


def _header_index(ws) -> dict[str, int]:
    return {
        str(cell.value).strip(): cell.column
        for cell in ws[1] if cell.value is not None
    }


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("input", help="The workbook that was enriched (supplied values).")
    ap.add_argument("output", help="The enriched workbook; changed in place.")
    ap.add_argument("--sheet", default=None, help="Sheet in the enriched workbook (default: the first).")
    ap.add_argument("--out", default=None,
                    help="Write the result here instead of changing the enriched "
                         "workbook in place (use when it is open in Excel).")
    args = ap.parse_args()
    target = args.out or args.output

    src = openpyxl.load_workbook(args.input, read_only=True).worksheets[0]
    rows = src.iter_rows(values_only=True)
    head = [str(h).strip() if h is not None else "" for h in next(rows)]
    missing = [c for c in [KEY, *NAMES] if c not in head]
    if missing:
        sys.exit(f"{args.input}: missing column(s) {missing}")
    before: dict[str, dict[str, str]] = {}
    for row in rows:
        rec = dict(zip(head, row))
        if rec.get(KEY) is None:
            continue
        before[_text(rec[KEY])] = {n: _text(rec.get(n)) for n in NAMES}

    wb = openpyxl.load_workbook(args.output)
    ws = wb[args.sheet] if args.sheet else wb.worksheets[0]
    cols = _header_index(ws)
    if KEY not in cols:
        sys.exit(f"{args.output}: no '{KEY}' column")

    # Insert right to left so the positions still to be used do not shift.
    for name in reversed(NAMES):
        if name not in cols:
            sys.exit(f"{args.output}: no '{name}' column")
        if f"{name} (before)" not in cols:
            ws.insert_cols(cols[name])
            ws.cell(row=1, column=cols[name], value=f"{name} (before)")
            cols = _header_index(ws)
    cols = _header_index(ws)

    counts = {n: {"changed": 0, "case": 0} for n in NAMES}
    unmatched = 0
    for r in range(2, ws.max_row + 1):
        key = _text(ws.cell(row=r, column=cols[KEY]).value)
        if not key:
            continue
        supplied = before.get(key)
        if supplied is None:
            unmatched += 1
            continue
        for name in NAMES:
            b_cell = ws.cell(row=r, column=cols[f"{name} (before)"])
            a_cell = ws.cell(row=r, column=cols[name])
            b = supplied[name]
            a = _text(a_cell.value)
            b_cell.value = b or None
            b_cell.font = BEFORE_FONT
            if a == b:
                a_cell.fill = NO_FILL
            elif a.casefold() == b.casefold():
                a_cell.fill = CASE_ONLY
                counts[name]["case"] += 1
            else:
                a_cell.fill = CHANGED
                counts[name]["changed"] += 1

    for name in NAMES:
        for col in (cols[f"{name} (before)"], cols[name]):
            ws.column_dimensions[get_column_letter(col)].width = WIDTH
        ws.cell(row=1, column=cols[f"{name} (before)"]).font = Font(bold=True, color="FF666666")

    if "Read me" in wb.sheetnames:
        notes = wb["Read me"]
        label = "Before / after names"
        text = (
            "Name N (before) is the value supplied in the input; Name N is the "
            "enriched value. Yellow: the text changed (rewritten, filled, moved "
            "or emptied). Grey: only upper / lower case changed. No colour: "
            "unchanged."
        )
        row = next(
            (r for r in range(1, notes.max_row + 1)
             if notes.cell(row=r, column=1).value == label),
            notes.max_row + 1,
        )
        notes.cell(row=row, column=1, value=label)
        notes.cell(row=row, column=2, value=text)

    try:
        wb.save(target)
    except PermissionError:
        sys.exit(
            f"{target} cannot be written (is it open in Excel?). Close it, or "
            "pass --out <another file>."
        )
    for name in NAMES:
        print(f"{name}: {counts[name]['changed']} changed, {counts[name]['case']} case only")
    if unmatched:
        print(f"{unmatched} row(s) had no match in the input on '{KEY}'")
    print(f"saved -> {target}")


if __name__ == "__main__":
    main()
