"""The issue audit outside HTTP: detecting issue codes for a sheet or a JSON
payload, and writing the annotated and before/after workbooks."""

from __future__ import annotations

import io
import logging
from collections import Counter
from typing import Any

from api.models.enrichment import EnrichmentRecord
from api.models.issues import IssueDetectionResponse, IssueDetectionResult
from issues.catalogue import ISSUE_CATALOGUE
from issues.flag_codes import flag_for_review_is_set, split_flag_codes
from issues.issue_detection import detect_issues
from services.enrichment_service import present_fields, rows_to_records
from services.workbook import norm_header, parse_xlsx

logger = logging.getLogger(__name__)


def read_flag_for_review(row: dict[str, str], headers: list[str]) -> bool | None:
    """The row's ``Flag for Review`` value, or ``None`` when the file has no
    such column.

    ``None`` and ``False`` are not interchangeable here: ``None`` means "this
    is a raw input file, the question does not apply", while ``False`` means
    "this is an enriched file and the pipeline did not flag this record".
    G7-VERIFY-001, the code this used to drive, is withdrawn; the value is
    still read and still passed to ``detect_issues``, which no longer acts
    on it.
    """
    for header in headers:
        if norm_header(header) == norm_header("Flag for Review"):
            return flag_for_review_is_set(row.get(header))
    return None


def read_flag_codes(row: dict[str, str], headers: list[str]) -> list[str] | None:
    """The row's enrichment flag codes, or ``None`` when this is a raw file.

    ``None`` and ``[]`` carry the same distinction as in :func:`read_flag_for_review`:
    ``None`` means "no enrichment output here, the flag-derived codes cannot
    apply", ``[]`` means "enrichment ran and flagged nothing". Both suppress
    every code in :data:`FLAG_CODE_ISSUES` that has no content detector; only
    ``None`` says the question was never asked.

    **``Flag Codes`` is read as-is, and nothing else is consulted.** There
    used to be a second path here: when the column was empty or absent, this
    re-derived ``low-confidence-unchanged`` from ``Name 1 / Name 2
    Provenance`` reading ``input:low``. It existed because ``render`` computed
    that token and then dropped it before it reached the column, so an export
    could carry the state and not the code.

    It is gone because the premise is gone — ``render`` puts the token in
    ``flag_codes`` with every other code — and because the two were never
    equivalent. ``render`` reaches the doubt through five gates (the admin-desk
    exemption, whether the value was still as supplied, opaque fields, the
    Name 1 rules); the re-derivation asked one question, "does this column say
    ``low``", and so raised the doubt on rows the pipeline had deliberately
    exempted. An audit reports what the file says. If the column is absent,
    the flag-derived codes are simply not raised.
    """
    for header in headers:
        if norm_header(header) == norm_header("Flag Codes"):
            return split_flag_codes(row.get(header))
    return None


def audit_rows(
    headers: list[str], row_dicts: list[dict[str, str]]
) -> tuple[list[EnrichmentRecord], list[list[str]]]:
    """Validate a parsed sheet and detect the audit issue codes for each row.

    The one detection path behind both ``/issues`` and ``/issues/json``: same
    column-awareness, same ``Flag for Review`` and ``Flag Codes`` handling, so
    the two representations of the audit cannot drift apart. The validated
    records come back with the codes because the JSON response keys on
    ``record.record_id``.

    Nothing is withheld from the result. A suppression set used to drop four
    codes from the audit column; every code it hid on the grounds that no
    automated path resolves it is now withdrawn from the catalogue outright,
    and the one survivor — G2-NAME-012 — is reported like any other.
    """
    records = rows_to_records(row_dicts)
    present = present_fields(headers)
    issues_per_row = [
        detect_issues(
            record,
            present,
            flag_for_review=read_flag_for_review(row, headers),
            flag_codes=read_flag_codes(row, headers),
        )
        for record, row in zip(records, row_dicts)
    ]
    return records, issues_per_row


def json_rows(records: list[dict[str, Any]]) -> tuple[list[str], list[dict[str, str]]]:
    """Turn JSON record objects into the (headers, row dicts) shape the audit
    helpers already speak.

    Mirrors ``parse_xlsx`` cell-for-cell: values are stringified and stripped,
    and empty ones are dropped so a blank string and an absent key mean the
    same thing they do in a workbook. The header list is the union of the keys
    across all records, in first-seen order — the JSON equivalent of the sheet's
    header row, which is what makes detection column-aware (a payload where no
    record carries ``Postal Code`` is not reported as missing it).

    An integral JSON float is rendered without its ``.0``: openpyxl hands back
    a whole-numbered cell as an ``int``, so a postal code sent as ``12345.0``
    has to reach the detector as ``"12345"`` and not as ``"12345.0"`` — which
    would otherwise be read as a malformed postal code the workbook never saw.

    Unlike ``parse_xlsx`` this keeps an all-empty record instead of skipping
    it. A blank spreadsheet row is a parsing artefact; an empty JSON object was
    deliberately sent, and the response is positional — one result per request
    record — so dropping it would silently misalign the caller's join.
    """
    headers: list[str] = []
    seen: set[str] = set()
    row_dicts: list[dict[str, str]] = []
    for record in records:
        row: dict[str, str] = {}
        for key, value in record.items():
            header = str(key).strip()
            if not header:
                continue
            if header not in seen:
                seen.add(header)
                headers.append(header)
            if value is None:
                continue
            if isinstance(value, float) and not isinstance(value, bool) and value.is_integer():
                value = int(value)
            text = str(value).strip()
            if text:
                row[header] = text
        row_dicts.append(row)
    return headers, row_dicts


def audit_json(records: list[dict[str, Any]]) -> IssueDetectionResponse:
    """The ``POST /issues/json`` response for *records* (also its job)."""
    headers, row_dicts = json_rows(records)
    audited, issues_per_row = audit_rows(headers, row_dicts)
    logger.info(
        "Issues JSON request received: %d records, %d with issues",
        len(audited),
        sum(1 for issues in issues_per_row if issues),
    )
    return IssueDetectionResponse(
        results=[
            IssueDetectionResult(record_id=record.record_id, issues=issues)
            for record, issues in zip(audited, issues_per_row)
        ]
    )


def audit_workbook(contents: bytes, filename: str) -> dict[str, list[str]]:
    """Parse and audit one XLSX into ``{record_id: [codes]}``.

    Detection is column-aware (see ``present_fields``). Rows without a record
    id cannot be joined across files and are excluded (logged, not silently
    dropped). The first occurrence wins for a duplicated id.
    """
    headers, row_dicts = parse_xlsx(contents)
    records = rows_to_records(row_dicts)
    present = present_fields(headers)

    issue_map: dict[str, list[str]] = {}
    excluded = 0
    for record, row in zip(records, row_dicts):
        rid = record.record_id
        if not rid:
            excluded += 1
            continue
        issue_map.setdefault(
            rid,
            detect_issues(
                record,
                present,
                flag_for_review=read_flag_for_review(row, headers),
                flag_codes=read_flag_codes(row, headers),
            ),
        )

    if excluded:
        logger.info(
            "issues/compare: %s — %d row(s) without a record id excluded from join",
            filename,
            excluded,
        )
    return issue_map


def build_issues_xlsx(
    headers: list[str],
    row_dicts: list[dict[str, str]],
    issues_per_row: list[list[str]],
) -> bytes:
    """Echo the uploaded sheet with appended ``Issue Names`` and ``Issues`` columns.

    The original header row and cell values are preserved verbatim (blanks
    filled where a cell was empty); a trailing ``Issues`` column holds the
    semicolon-joined issue codes detected for that row (empty when clean).
    """
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    # ``Issue Names`` is the readable twin of ``Issues``: the same issues in
    # the same order, each written as "<code> <catalogue name>". ``Issues``
    # stays last and codes-only, because that is the column other tools read.
    ws.append([*headers, "Issue Names", "Issues"])

    for row_dict, codes in zip(row_dicts, issues_per_row):
        values = [row_dict.get(header, "") for header in headers]
        names = "; ".join(
            f"{code} {ISSUE_CATALOGUE[code].name}" if code in ISSUE_CATALOGUE else code
            for code in codes
        )
        ws.append([*values, names, "; ".join(codes)])

    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


def build_comparison_xlsx(
    before_map: dict[str, list[str]],
    after_map: dict[str, list[str]],
) -> bytes:
    """Build the before/after issue-reduction report.

    The report is **segmented by catalogue group**, because a single "issues
    remaining" total conflates three things that mean different things:

    * **Reduced** (G1-G5) — the actual story. These codes have a remediation
      path, so a code present before and absent after is work the pipeline did.
      The headline reduction percentage is computed over these groups alone.
    * **Expected to persist** (G6) — "Not Resolvable by Enrichment": no
      automated path exists to supply the value, so these codes are *supposed*
      to survive to the enriched file and be routed to a steward. Folding them
      into the reduction total counts the pipeline down for defects it was
      never able to fix.
    * **Verification** (G7) — raised *by* successful enrichment, not by a
      defect. Counting it would inflate the post-pipeline total in proportion
      to how well enrichment performed, inverting the meaning of the delta. It
      is reported on its own and never enters any reduction figure.

    Sheet 1 (Summary): the three blocks above + a per-code Before/After/Delta
    table carrying each code's group and segment.
    Sheet 2 (Per Record): every matched record's before codes, after codes,
    which issues were resolved, and which were newly introduced.
    Sheet 3 (Remaining Issues): for every issue still present after
    enrichment, the customer id of each record that still has it (one row
    per code/customer pairing), labelled with its segment.
    Comparison is over records present in BOTH files (joined by record id).
    """
    from openpyxl import Workbook

    matched_ids = [rid for rid in before_map if rid in after_map]
    only_before = [rid for rid in before_map if rid not in after_map]
    only_after = [rid for rid in after_map if rid not in before_map]

    def segment(code: str) -> str:
        """Which of the three report blocks *code* belongs to.

        Decided from ``raised`` and ``remedy``, never from the group. The
        group says what kind of defect a code is; these two say what a
        before/after comparison should do with it, and reading the first to
        answer the second is what put a rule-fixable code and a
        steward-only one in the same bucket because both start with "G2".

        The order matters and the two tests do not overlap: no code with a
        ``rule`` or ``enrichment`` remedy is ``raised="enriched"``, so taking
        the verification test first cannot pull anything out of the reduction
        metric.
        """
        entry = ISSUE_CATALOGUE[code]
        if entry.raised == "enriched":
            # Absent before and present after is the normal case for these:
            # the raw file could not have carried them.
            return "Verification"
        if entry.remedy == "steward":
            return "Expected to persist"
        return "Reduced"

    code_before: Counter = Counter()
    code_after: Counter = Counter()
    per_record_rows: list[list[str]] = []
    # Per-segment tallies. Only "Reduced" feeds the headline percentage.
    seg_before: Counter = Counter()
    seg_after: Counter = Counter()
    seg_resolved: Counter = Counter()
    seg_introduced: Counter = Counter()

    for rid in matched_ids:
        before = before_map[rid]
        after = after_map[rid]
        bset, aset = set(before), set(after)
        # Order resolved/introduced by catalogue order for stable output.
        resolved = [c for c in ISSUE_CATALOGUE if c in bset - aset]
        introduced = [c for c in ISSUE_CATALOGUE if c in aset - bset]

        for code in bset:
            seg_before[segment(code)] += 1
        for code in aset:
            seg_after[segment(code)] += 1
        for code in resolved:
            seg_resolved[segment(code)] += 1
        for code in introduced:
            seg_introduced[segment(code)] += 1
        code_before.update(bset)
        code_after.update(aset)

        per_record_rows.append(
            [
                rid,
                "; ".join(before),
                "; ".join(after),
                "; ".join(resolved),
                "; ".join(introduced),
            ]
        )

    reduced_before = seg_before["Reduced"]
    reduced_after = seg_after["Reduced"]
    net = reduced_before - reduced_after
    pct = (net / reduced_before * 100) if reduced_before else 0.0

    wb = Workbook()
    summary = wb.active
    summary.title = "Summary"
    summary.append(["Issue Reduction Summary"])
    summary.append([])
    summary.append(["Records matched (joined by id)", len(matched_ids)])
    summary.append(["Records only in original", len(only_before)])
    summary.append(["Records only in enriched", len(only_after)])
    summary.append([])

    # --- Block 1: the reduction metric (remedy = rule or enrichment) ---
    # Labels are block-prefixed and unique across the sheet: three blocks each
    # carrying a bare "Issues before" would be ambiguous to a reader and would
    # collide for anything reading the sheet as label -> value pairs.
    summary.append(["Reduced — remedy is a rule or the pipeline (the reduction metric)"])
    summary.append(["Reduced: issues before", reduced_before])
    summary.append(["Reduced: issues after", reduced_after])
    summary.append(["Reduced: issues resolved", seg_resolved["Reduced"]])
    summary.append(["Reduced: issues introduced", seg_introduced["Reduced"]])
    summary.append(["Reduced: net reduction", net])
    summary.append(["Reduction %", round(pct, 1)])
    summary.append([])

    # --- Block 2: remedy = steward, where persistence is the correct outcome ---
    summary.append(["Expected to persist — remedy is a data steward"])
    summary.append(
        [
            "These codes have no automated remediation path. They are routed to a "
            "data steward, and their survival to the enriched file is correct "
            "behaviour — not an unreduced defect. Excluded from the reduction %."
        ]
    )
    summary.append(["Expected to persist: issues before", seg_before["Expected to persist"]])
    summary.append(["Expected to persist: issues after", seg_after["Expected to persist"]])
    summary.append(
        [
            "Expected to persist: persisted as expected",
            seg_before["Expected to persist"] - seg_resolved["Expected to persist"],
        ]
    )
    summary.append(
        [
            "Expected to persist: newly raised after enrichment",
            seg_introduced["Expected to persist"],
        ]
    )
    summary.append([])

    # --- Block 3: raised only after enrichment, never part of any reduction figure ---
    summary.append(["Verification — raised only after enrichment (reported separately)"])
    summary.append(
        [
            "Raised BY enrichment so DATAshaper can assign the record to a "
            "steward — G6 to confirm a value the pipeline wrote, G7 where it "
            "could not establish one. A raw file cannot carry them, so absent "
            "before and present after is normal rather than a regression. Not "
            "quality issues and never counted in the reduction metric; see the "
            "Flag Reason column for the per-record trigger."
        ]
    )
    summary.append(["Verification: records requiring verification", seg_after["Verification"]])
    summary.append([])

    summary.append(["Code", "Name", "Group", "Segment", "Before", "After", "Delta"])
    for code, entry in ISSUE_CATALOGUE.items():
        before_count = code_before.get(code, 0)
        after_count = code_after.get(code, 0)
        if before_count or after_count:
            summary.append(
                [
                    code,
                    entry.name,
                    entry.group,
                    segment(code),
                    before_count,
                    after_count,
                    after_count - before_count,
                ]
            )

    per_record = wb.create_sheet("Per Record")
    per_record.append(["record_id", "Issues Before", "Issues After", "Resolved", "Introduced"])
    for row in per_record_rows:
        per_record.append(row)

    # Sheet 3 — Remaining Issues. For every issue still present after
    # enrichment, list the customer id of each record that still has it.
    # One row per (code, customer) so the sheet can be filtered or pivoted
    # by either column. Ordered by catalogue order, then customer id.
    # Covers every record in the enriched file (matched + enriched-only),
    # so no remaining issue is omitted. The Segment column separates a real
    # unreduced defect from an expected-persistence one and from a
    # verification disposition.
    remaining = wb.create_sheet("Remaining Issues")
    remaining.append(["Code", "Name", "Group", "Segment", "Customer"])
    for code, entry in ISSUE_CATALOGUE.items():
        ids = sorted(rid for rid, codes in after_map.items() if code in codes)
        for rid in ids:
            remaining.append([code, entry.name, entry.group, segment(code), rid])

    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()
