"""Rows in the SAP export format → the same rows with VAT result columns.

Shared by ``POST /api/validate/vat`` and ``tools/vat_validate_xlsx.py``.

**Customer-level fan-out.** The extract has one row per company code / sales
organisation, but the VAT ID (KNA1-STCEG) belongs to the customer. Every row
is format-checked; VIES is asked once per unique normalised VAT across the
whole batch, and that one answer is written to every row carrying it — which
is every row of a consistent customer.

**A conflict is flagged, never resolved.** When one Customer's rows do not all
carry the same normalised VAT (a typo on one row, a blank on another), every
row of that customer is flagged ``CUSTOMER_VAT_CONFLICT`` and each row keeps
the result for its own value. No row's value is preferred over another's.

The Customer value is grouped on exactly as read (whitespace-trimmed, as the
upload reader trims every cell) — no zero-stripping, no padding.
"""

from __future__ import annotations

import asyncio
from collections import Counter, defaultdict
from dataclasses import replace
from typing import Any
from collections.abc import Iterable, Mapping

from pydantic import AliasChoices

from api.models.enrichment import EnrichmentRecord
from services.workbook import norm_header
from vat.lookup import AGREEMENT_COLUMN, BLANK_COLUMNS, agreement, grounded_compare_columns
from vat.lookup import (
    COMPARE_COLUMNS,
    FOUND_VS_SAP,
    GROUNDED_VS_SAP,
    LOOKUP_COLUMNS,
    SCOPE_ALL,
    SCOPE_MISSING,
    vs_sap,
)
from vat.costs import COST_COLUMNS, cost_columns
from vat.lookup_log import LOG_COLUMNS, log_columns as research_log
from vat.review_columns import REVIEW_COLUMNS, review_columns
from vat.entity_match import NAME_EXACT, SAP_VAT_OUTDATED, TRUSTED_CLASSES
from vat.lookup import DIFFERS_FROM_SAP, FoundResult
from vat.lookup import (
    LookupEngine,
    LookupInput,
    in_scope,
    lookup_kpis,
    reject_invalid_number,
    reject_other_name_other_town,
    run_lookups,
)
from vat.name_match import NameMatch, match_name
from vat.normalize import VatFormat, assess_format

#: VAT_VIES_Status for a row VIES was not asked about (not FORMAT_OK, or VIES
#: switched off). Defined in vies_client; re-exported here for its importers.
from vat.vies_client import ERROR, NOT_CHECKED, SERVICE_UNAVAILABLE, VIESClient, ViesResult

#: Output columns, appended after every input column, in this order.
VAT_COLUMNS: list[str] = [
    "VAT_Normalized",
    "VAT_Format_Status",
    "VAT_VIES_Status",
    "VAT_VIES_Name",
    "VAT_VIES_Address",
    "VAT_Name_Disclosed",
    "VAT_Name_Match",
    "VAT_Request_Date",
    "VAT_Consultation_No",
    "VAT_Flags",
]

#: One Customer, more than one VAT value across its rows.
CUSTOMER_VAT_CONFLICT = "CUSTOMER_VAT_CONFLICT"
#: The "; " join used for Flag Codes elsewhere in the pipeline.
FLAG_SEPARATOR = "; "

#: Input roles → the EnrichmentRecord field whose accepted headers they reuse.
_ROLE_FIELDS = {
    "customer": "customer",
    "country": "country_region_key",
    "vat": "vat_registration_no",
    "name_1": "name_1",
    "name_2": "name_2",
    "name_3": "name_3",
    "name_4": "name_4",
}
#: Read only when a missing-VAT lookup runs (vat/lookup.py), so the summary's
#: "columns" — and so the default output — is unchanged without one.
_LOOKUP_ROLE_FIELDS = {
    "street": "street_1",
    "house_number": "house_number",
    "postal_code": "postal_code",
    "city": "city",
    # Optional inputs of the design paper (§2). Not SAP export columns: read
    # when a workbook carries them, ignored otherwise.
    "website": "website",
    "email": "email",
    # Step AL (2026-11-11): the SAP export's second address, the clerk's.
    "email_2": "email_2",
    "register_number": "register_number",
    # SAP's Central Deletion Flag: an archive snapshot may be a source.
    "deleted": "central_deletion_flag",
}
#: Headers EnrichmentRecord does not accept: the SAP export's first name
#: column is a bare "Name", not "Name 1"; website and register number are
#: not EnrichmentRecord fields at all.
_EXTRA_HEADERS = {
    "name_1": ("Name",),
    "website": ("Website", "Web Site", "Homepage", "URL", "Domain", "Email Domain"),
    # Step AL (2026-11-11): the SAP export's columns, unread before (the
    # lookup took only "email" / "Email", so company_domain never saw one).
    "email": ("E-Mail Address",),
    "email_2": ("Clrk's internet add.",),
    "register_number": (
        "Commercial Register Number",
        "Commercial Register No.",
        "Register Number",
        "Handelsregisternummer",
        "Handelsregister",
        "Registernummer",
        "HRB",
    ),
}


def _accepted_headers(field: str) -> set[str]:
    names: list[str] = []
    if field in EnrichmentRecord.model_fields:
        alias = EnrichmentRecord.model_fields[field].validation_alias
        names = list(alias.choices) if isinstance(alias, AliasChoices) else [alias or field]
    names += _EXTRA_HEADERS.get(field, ())
    return {norm_header(n) for n in [*names, field]}


def resolve_columns(
    headers: Iterable[str],
    roles: Mapping[str, str] = _ROLE_FIELDS,
) -> dict[str, str | None]:
    """The input header that carries each role, matched the way the upload
    reader matches (case, spacing and punctuation ignored). First match wins."""
    found: dict[str, str | None] = {role: None for role in roles}
    accepted = {role: _accepted_headers(f) for role, f in roles.items()}
    for header in headers:
        norm = norm_header(header)
        for role, names in accepted.items():
            if found[role] is None and norm in names:
                found[role] = header
    return found


def _cell(row: Mapping[str, Any], header: str | None) -> str | None:
    if header is None:
        return None
    value = row.get(header)
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _flag_set(value: str | None) -> bool:
    """SAP's ``X`` (and the usual spellings of true)."""
    return (value or "").strip().lower() in ("x", "true", "1", "yes", "ja")


def _sap_outdated(result: FoundResult | None, sap_normalized: str | None, country: str | None):
    """The result, with ``SAP_VAT_OUTDATED`` when SAP's VAT ID is not the one
    found: a different, VIES-valid number from a class A / B source naming
    the exact entity. Only scope ``all`` compares with SAP."""
    if (
        result is None
        or vs_sap(result.value, sap_normalized, country) != DIFFERS_FROM_SAP
        or result.validation_status != "VALID"
        or result.name_match != NAME_EXACT
        or result.source_class not in TRUSTED_CLASSES
    ):
        return result
    return replace(result, issues=(*result.issues, SAP_VAT_OUTDATED))


def _conflicting_customers(
    customers: list[str | None],
    formats: list[VatFormat],
) -> set[str]:
    values: dict[str, set[str | None]] = defaultdict(set)
    for customer, fmt in zip(customers, formats):
        if customer is not None:
            values[customer].add(fmt.normalized)
    return {c for c, seen in values.items() if len(seen) > 1}


def _flags(
    fmt: VatFormat,
    vies: ViesResult | None,
    name: NameMatch,
    conflict: bool,
) -> str | None:
    flags = list(fmt.flags)
    if fmt.format_error:
        flags.append(f"FORMAT_ERROR:{fmt.format_error}")
    if vies is not None and vies.error_code:
        flags.append(f"VIES:{vies.error_code}")
    flags.append(name.flag)
    if conflict:
        flags.append(CUSTOMER_VAT_CONFLICT)
    return FLAG_SEPARATOR.join(flags) or None


def _result_columns(
    fmt: VatFormat,
    vies: ViesResult | None,
    names: list[str | None],
    conflict: bool,
) -> dict[str, Any]:
    vies_status = vies.status if vies else NOT_CHECKED
    name = match_name(vies_status, vies.name if vies else None, names[0], names[1:])
    return {
        "VAT_Normalized": fmt.normalized,
        "VAT_Format_Status": fmt.status,
        "VAT_VIES_Status": vies_status,
        "VAT_VIES_Name": vies.name if vies else None,
        "VAT_VIES_Address": vies.address if vies else None,
        "VAT_Name_Disclosed": vies.name_disclosed if vies else None,
        "VAT_Name_Match": name.status,
        "VAT_Request_Date": vies.request_date if vies else None,
        "VAT_Consultation_No": vies.consultation_number if vies else None,
        "VAT_Flags": _flags(fmt, vies, name, conflict),
    }


def _email(*values: str | None) -> str | None:
    """The address whose domain is the company's (not a mailbox provider's),
    else the first one given."""
    from vat.entity_match import company_domain

    given = [v for v in values if v]
    return next((v for v in given if company_domain(None, v)), given[0] if given else None)


def _lookup_input(
    row: Mapping[str, Any],
    cols: dict[str, str | None],
    lcols: dict[str, str | None],
    customer: str | None,
    fmt: Any,
) -> LookupInput:
    """The lookup's view of one row: names and address, never the VAT ID."""
    return LookupInput(
        customer=customer,
        names=tuple(_cell(row, cols[f"name_{n}"]) for n in range(1, 5)),
        street=_cell(row, lcols["street"]),
        house_number=_cell(row, lcols["house_number"]),
        postal_code=_cell(row, lcols["postal_code"]),
        city=_cell(row, lcols["city"]),
        country=fmt.country_key,
        website=_cell(row, lcols["website"]),
        email=_email(_cell(row, lcols["email"]), _cell(row, lcols["email_2"])),
        register_number=_cell(row, lcols["register_number"]),
        deleted=_flag_set(_cell(row, lcols["deleted"])),
    )


def row_groups(
    rows: list[Mapping[str, Any]], scope: str = SCOPE_MISSING
) -> tuple[list[list[int]], int]:
    """Rows that must be validated together, as lists of row indexes in
    input order: one group per set of rows linked by a Customer or a legal
    entity (:func:`vat.lookup.entity_key`; also the rows with a VAT ID, the
    agent pass's and the research log's siblings). A job (``vat/jobs.py``)
    cuts its chunks only between groups, so chunking never changes which
    record is an entity's first, what is looked up together, or a sibling.
    Also returns the number of legal entities in scope (lookups to make).

    Raises ``ValueError`` when no row has a VAT Registration No. column."""
    from vat.lookup import entity_key

    headers: dict[str, None] = {}
    for row in rows:
        headers.update(dict.fromkeys(row))
    cols = resolve_columns(headers)
    if cols["vat"] is None:
        raise ValueError("No 'VAT Registration No.' column in the input rows.")
    lcols = resolve_columns(headers, _LOOKUP_ROLE_FIELDS)
    parent = list(range(len(rows)))

    def root(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    first: dict[Any, int] = {}
    entities: set[Any] = set()
    for i, row in enumerate(rows):
        customer = _cell(row, cols["customer"])
        fmt = assess_format(_cell(row, cols["vat"]), _cell(row, cols["country"]))
        inp = _lookup_input(row, cols, lcols, customer, fmt)
        entity = entity_key(inp)
        if in_scope(fmt, scope):
            entities.add(("entity", entity) if entity else ("row", i))
        for key in (
            ("customer", customer) if customer else None,
            ("entity", entity) if entity else None,
        ):
            if key is None:
                continue
            if key in first:
                parent[root(i)] = root(first[key])
            else:
                first[key] = i
    groups: dict[int, list[int]] = {}
    for i in range(len(rows)):
        groups.setdefault(root(i), []).append(i)
    return sorted(groups.values(), key=lambda g: g[0]), len(entities)


async def validate_rows(
    rows: list[Mapping[str, Any]],
    client: VIESClient,
    lookup: LookupEngine | None = None,
    compare_lookup: LookupEngine | None = None,
    scope: str = SCOPE_MISSING,
    agent: Any = None,
    log_columns: bool = False,
    output_columns: str = "full",
    reject_invalid: bool = True,
    reject_other_town: bool | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Every row, unchanged, with :data:`VAT_COLUMNS` appended; plus a summary.

    A found number that cannot be the record's VAT ID (format, check digit,
    another country's prefix) is never proposed
    (:func:`vat.lookup.reject_invalid_number`); *reject_invalid* False keeps
    it, for ``tools/vat_lookup_compare.py``, which measures what an engine
    proposes. A number from a page in another town that names another or a
    similar company is withdrawn (:func:`vat.lookup.reject_other_name_other_town`)
    when *reject_other_town* is true (None: ``VAT_REJECT_OTHER_NAME_OTHER_TOWN``).

    With a *lookup* engine (``vat/lookup.py``), the :data:`LOOKUP_COLUMNS` are
    appended too, filled for in-scope rows (VAT blank, key DE) and blank for
    the rest. Without one the output is exactly as before.

    With a *compare_lookup* as well (the grounded lookup next to the LLM-only
    experiment), the same in-scope rows are looked up a second time and
    :data:`vat.lookup.COMPARE_COLUMNS` are appended: that engine's result and
    ``VAT_LLM_vs_Grounded``.

    With an *agent* (``vat.lookup_agent.make_agent``), the agentic pass of
    Step AG runs after the lookup on every row it left NOT_FOUND or
    LOOKUP_INCOMPLETE (never NOT_FOUND_NO_VAT_EXPECTED), with the lookup's
    result and the VAT IDs on the upload's other records of the same entity
    as context; a number it finds replaces the row's result, gated like the
    lookup's. ``summary.lookup.agent_pass`` reports it.

    *scope* ``all`` (evaluation) looks up every DE row, VAT ID or not, and adds
    ``VAT_Found_vs_SAP`` (and ``VAT_Grounded_vs_SAP``): each proposal against
    the SAP value. The lookups never see that value — :class:`LookupInput`
    carries name and address only.

    With *log_columns* (``VAT_LOG_COLUMNS``) every looked-up row also gets
    :data:`vat.lookup_log.LOG_COLUMNS`: the research log (search name,
    queries, hosts, pages …) and ``VAT_Found_Entity_Status`` (dissolved,
    merged, a parent's or sibling's number …), read from what the lookup
    already gathered — no extra call.

    Raises ``ValueError`` when no row has a VAT Registration No. column.
    """
    headers: dict[str, None] = {}
    for row in rows:
        headers.update(dict.fromkeys(row))
    cols = resolve_columns(headers)
    if cols["vat"] is None:
        raise ValueError("No 'VAT Registration No.' column in the input rows.")

    customers = [_cell(r, cols["customer"]) for r in rows]
    formats = [assess_format(_cell(r, cols["vat"]), _cell(r, cols["country"])) for r in rows]
    conflicts = _conflicting_customers(customers, formats)
    vies = await client.check_many(formats)

    out: list[dict[str, Any]] = []
    for row, customer, fmt in zip(rows, customers, formats):
        result = vies.get(fmt.normalized) if fmt.vies_eligible else None
        names = [_cell(row, cols[f"name_{n}"]) for n in range(1, 5)]
        out.append({**row, **_result_columns(fmt, result, names, customer in conflicts)})
    summary = summarize(out, customers, cols, vies)

    if lookup is not None:
        lcols = resolve_columns(headers, _LOOKUP_ROLE_FIELDS)
        inputs = [
            _lookup_input(row, cols, lcols, customer, fmt) if in_scope(fmt, scope) else None
            for row, customer, fmt in zip(rows, customers, formats)
        ]
        if compare_lookup is not None:
            # Independent of each other: run side by side, not one after the other.
            found, second = await asyncio.gather(
                run_lookups(lookup, inputs),
                run_lookups(compare_lookup, inputs),
            )
        else:
            found, second = await run_lookups(lookup, inputs), None
        # A number that cannot be the record's VAT ID is never proposed (and
        # the agent pass, below, looks again for it).
        if reject_invalid:
            found = _valid_numbers_only(found, inputs)
            if second is not None:
                second = _valid_numbers_only(second, inputs)
        if reject_other_town is None:
            from config import get_settings

            reject_other_town = get_settings().vat_reject_other_name_other_town
        if reject_other_town:
            # Step AL: another company's number in another town is withdrawn
            # (and the agent pass, below, looks again), here and after the pass.
            found = [reject_other_name_other_town(r) if r is not None else r for r in found]
        agent_summary = None
        siblings = (
            _siblings(rows, cols, lcols, customers, formats, inputs)
            if agent is not None or log_columns
            else {}
        )
        if agent is not None:
            from vat.lookup_agent import agent_pass

            found, agent_summary = await agent_pass(
                agent,
                inputs,
                found,
                sap=[f.normalized if scope == SCOPE_ALL else None for f in formats],
                siblings={c: sorted({v for _, v in pairs}) for c, pairs in siblings.items()},
            )
            if reject_other_town:
                found = [reject_other_name_other_town(r) if r is not None else r for r in found]
        if scope == SCOPE_ALL:
            found = [_sap_outdated(r, f.normalized, f.country_key) for r, f in zip(found, formats)]
            if second is not None:
                second = [
                    _sap_outdated(r, f.normalized, f.country_key) for r, f in zip(second, formats)
                ]
        queued = 0
        if client.enabled and not client.frozen:
            from vat.vies_retry import ViesRetryQueue, enqueue

            queue = ViesRetryQueue.for_client(client)
            queued = enqueue(queue, [*found, *(second or [])])
            if queued:
                queue.save()
        priced = any(r is not None and "costs" in (r.usage or {}) for r in found)
        for row, result, inp in zip(out, found, inputs):
            row.update(result.columns() if result else BLANK_COLUMNS)
            row.update(
                review_columns(
                    result,
                    " ".join(n for n in inp.names if n) if inp is not None else None,
                    inp.postal_code if inp is not None else None,
                    inp.city if inp is not None else None,
                )
            )
            if priced:  # the engine reports cost lines (llm_web): every row gets the columns
                row.update(cost_columns((result.usage or {}).get("costs") if result else None))
        if log_columns:
            for row, inp, fmt, result in zip(out, inputs, formats, found):
                row.update(
                    research_log(
                        result,
                        siblings.get(str(inp.customer)) if inp is not None else None,
                        deleted=inp is not None and inp.deleted,
                        sap_vat=fmt.normalized if scope == SCOPE_ALL else None,
                        names=inp.names if inp is not None else (),
                    )
                )
        if scope == SCOPE_ALL:
            for row, inp, fmt, a in zip(out, inputs, formats, found):
                row[FOUND_VS_SAP] = (
                    vs_sap(a.value if a else None, fmt.normalized, inp.country)
                    if inp is not None
                    else None
                )
        summary["lookup"] = {
            "mode": lookup.mode,
            "scope": scope,
            "rows_in_scope": sum(f is not None for f in found),
            "status": dict(Counter(r["VAT_Found_Status"] for r in out if r["VAT_Found_Status"])),
            "kpis": lookup_kpis(found),
            "cost": lookup.stats(),
            "vies_retry_queued": queued,
        }
        if agent_summary is not None:
            summary["lookup"]["agent_pass"] = agent_summary
            summary["lookup"]["agent_cost"] = agent.stats()
        if scope == SCOPE_ALL:
            summary["lookup"]["vs_sap"] = dict(
                Counter(r[FOUND_VS_SAP] for r in out if r[FOUND_VS_SAP])
            )
        if compare_lookup is not None:
            for row, inp, fmt, a, b in zip(out, inputs, formats, found, second):
                row.update(grounded_compare_columns(b))
                row[AGREEMENT_COLUMN] = (
                    agreement(a.value if a else None, b.value if b else None, inp.country)
                    if inp is not None
                    else None
                )
                if scope == SCOPE_ALL:
                    row[GROUNDED_VS_SAP] = (
                        vs_sap(b.value if b else None, fmt.normalized, inp.country)
                        if inp is not None
                        else None
                    )
            summary["compare_lookup"] = {
                "mode": compare_lookup.mode,
                "status": dict(
                    Counter(r["VAT_Grounded_Status"] for r in out if r["VAT_Grounded_Status"])
                ),
                "agreement": dict(Counter(r[AGREEMENT_COLUMN] for r in out if r[AGREEMENT_COLUMN])),
                "kpis": lookup_kpis(second),
                "cost": compare_lookup.stats(),
            }
            if scope == SCOPE_ALL:
                summary["compare_lookup"]["vs_sap"] = dict(
                    Counter(r[GROUNDED_VS_SAP] for r in out if r[GROUNDED_VS_SAP])
                )
    # After the lookup: its writes go through the same cache and counter.
    summary["cache_write_failures"] = client.write_failures.count
    return select_output(out, output_columns), summary


def _valid_numbers_only(
    found: list[FoundResult | None], inputs: list[LookupInput | None]
) -> list[FoundResult | None]:
    """:func:`vat.lookup.reject_invalid_number` on each row's result."""
    return [
        reject_invalid_number(r, inp.country) if r is not None and inp is not None else r
        for r, inp in zip(found, inputs)
    ]


def _siblings(rows, cols, lcols, customers, formats, inputs) -> dict[str, list[tuple[str, str]]]:
    """``customer → [(other customer, VAT ID)]`` (FORMAT_OK, normalised) on
    the upload's other records of the same entity key, for the looked-up
    customers (Step AG's context and VAT_Found_Entity_Status; the record's
    own number is never in it)."""
    from vat.lookup import entity_key

    wanted = {str(i.customer): entity_key(i) for i in inputs if i is not None}
    if not wanted:
        return {}
    by_key: dict[str, set[tuple[str, str]]] = {}
    for row, customer, fmt in zip(rows, customers, formats):
        if not (fmt.vies_eligible and fmt.normalized):
            continue
        key = entity_key(
            LookupInput(
                customer=customer,
                names=tuple(_cell(row, cols[f"name_{n}"]) for n in range(1, 5)),
                street=None,
                house_number=None,
                postal_code=None,
                city=_cell(row, lcols["city"]),
                country=fmt.country_key,
            )
        )
        if key:
            by_key.setdefault(key, set()).add((str(customer), fmt.normalized))
    return {
        c: sorted({(o, v) for o, v in by_key.get(k, ()) if o != c}) for c, k in wanted.items() if k
    }


#: Every result column, in output order. Which of them a result carries
#: depends on the run (lookup mode, side-by-side, scope).
_TECHNICAL_COLUMNS: list[str] = (
    VAT_COLUMNS
    + LOOKUP_COLUMNS
    + list(COST_COLUMNS.values())
    + [FOUND_VS_SAP]
    + LOG_COLUMNS
    + COMPARE_COLUMNS
    + [GROUNDED_VS_SAP]
)
#: The reviewer's columns that are not technical ones under another name.
_REVIEW_ONLY = [c for c in REVIEW_COLUMNS if c not in _TECHNICAL_COLUMNS]
ALL_RESULT_COLUMNS: list[str] = _TECHNICAL_COLUMNS + _REVIEW_ONLY

#: VAT_OUTPUT_COLUMNS (2026-11-08): ``review`` — after the input, the
#: reviewer's columns (vat/review_columns.py) and the cost columns, nothing
#: technical; ``full`` — the technical columns as before 2026-11-08.
OUTPUT_REVIEW, OUTPUT_FULL = "review", "full"
#: What ``review`` keeps besides the reviewer's and cost columns, when a run
#: produced them: the evaluation and side-by-side columns, the research log.
_REVIEW_EXTRAS = [FOUND_VS_SAP, *LOG_COLUMNS, *COMPARE_COLUMNS, GROUNDED_VS_SAP]


def select_output(out: list[dict[str, Any]], mode: str = OUTPUT_FULL) -> list[dict[str, Any]]:
    """The rows as written: every input column, then the result columns
    *mode* keeps. Without a lookup (validation of SAP's own VAT IDs only)
    both modes write the VIES columns."""
    if not out or "VAT_Proposed" not in out[0]:
        return out
    if mode != OUTPUT_REVIEW:
        return [{k: v for k, v in row.items() if k not in _REVIEW_ONLY} for row in out]
    keep = [c for c in dict.fromkeys(REVIEW_COLUMNS + list(COST_COLUMNS.values()) + _REVIEW_EXTRAS)]
    results = set(ALL_RESULT_COLUMNS)
    # The input as it came, then the kept result columns in the reviewer's order.
    return [
        {
            **{k: v for k, v in row.items() if k not in results},
            **{c: row[c] for c in keep if c in row},
        }
        for row in out
    ]


def result_columns(out: list[dict[str, Any]]) -> list[str]:
    """The result columns these rows carry, in output order."""
    present = set(out[0]) if out else set()
    # The reviewer's layout: their columns first, the rest in the usual order.
    order = (
        list(dict.fromkeys(REVIEW_COLUMNS + ALL_RESULT_COLUMNS))
        if "VAT_Proposed" in present
        else ALL_RESULT_COLUMNS
    )
    return [c for c in order if c in present]


def summarize(
    out: list[dict[str, Any]],
    customers: list[str | None],
    cols: dict[str, str | None],
    vies: Mapping[str, ViesResult],
) -> dict[str, Any]:
    """Counts for the response body and the runner's Summary sheet."""
    by_country: dict[str, dict[str, Counter]] = defaultdict(
        lambda: {"format_status": Counter(), "vies_status": Counter()},
    )
    for row in out:
        country = _cell(row, cols["country"]) or "(blank)"
        by_country[country]["format_status"][row["VAT_Format_Status"]] += 1
        by_country[country]["vies_status"][row["VAT_VIES_Status"]] += 1
    # Numbers VIES did not answer. Neither state is cached, so a re-run asks
    # VIES again for exactly these and replays every VALID / INVALID.
    rows_per_vat = Counter(r["VAT_Normalized"] for r in out if r["VAT_VIES_Status"] != NOT_CHECKED)
    unanswered = [
        {"vat": vat, "status": r.status, "error_code": r.error_code, "rows": rows_per_vat[vat]}
        for vat, r in sorted(vies.items())
        if r.status in (SERVICE_UNAVAILABLE, ERROR)
    ]
    return {
        "rows": len(out),
        "unique_customers": len({c for c in customers if c is not None}),
        "rows_without_customer": sum(c is None for c in customers),
        "unique_vies_lookups": len(vies),
        "vies_network_calls": sum(r.attempts for r in vies.values()),
        "vies_from_cache": sum(r.from_cache for r in vies.values()),
        "vies_service_unavailable_vat_ids": sum(
            u["status"] == SERVICE_UNAVAILABLE for u in unanswered
        ),
        "vies_service_unavailable_rows": sum(
            u["rows"] for u in unanswered if u["status"] == SERVICE_UNAVAILABLE
        ),
        "vies_unanswered": unanswered,
        "customers_with_vat_conflict": len(
            {
                c
                for c, row in zip(customers, out)
                if row["VAT_Flags"] and CUSTOMER_VAT_CONFLICT in row["VAT_Flags"]
            }
        ),
        "format_status": dict(Counter(r["VAT_Format_Status"] for r in out)),
        "vies_status": dict(Counter(r["VAT_VIES_Status"] for r in out)),
        "name_match": dict(Counter(r["VAT_Name_Match"] for r in out)),
        "by_country": {
            k: {kind: dict(c) for kind, c in v.items()} for k, v in sorted(by_country.items())
        },
        "columns": cols,
    }
