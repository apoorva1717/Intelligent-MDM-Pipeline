"""Merges an address result into the enrichment result; called by the orchestrator."""

from __future__ import annotations

from typing import Any

from enrichment.address.address_result import AddressResult
from enrichment.address.extractors import _trim_fragment
from enrichment.address.residual_llm import _residual_may_relocate
from enrichment.names.dept_block import ORIGIN_STREET
from enrichment.names.name_slots import DEPT_SLOTS
from enrichment.output.provenance import deterministic_evidence


def _write_name(
    result_dict: dict[str, Any],
    field: str,
    value: Any,
    rule_id: str,
    evidence_ref: Any = None,
) -> None:
    """Write a name slot, attributing it when the record enforces provenance.

    The address stage is also exercised directly against plain dicts (see
    ``tests/enrichment/test_address_cleanup.py``), so this tolerates both — an
    ``EnrichedRecord`` takes the write path, anything else is a plain
    assignment.
    """
    write = getattr(result_dict, "write", None)
    if write is None:
        result_dict[field] = value
        return
    write(
        field,
        value,
        deterministic_evidence(
            rule_id,
            producer="address_stage",
            evidence_ref=evidence_ref,
        ),
    )


def merge_into_result(
    result_dict: dict[str, Any],
    addr: AddressResult,
) -> None:
    """Copy AddressResult into the EnrichmentResult dict in-place.

    ``care_of_enriched`` is appended-into rather than overwritten: the
    name-enrichment stage may already have populated it, in which case
    the address stage's contribution is merged with ``" | "``.
    """
    for field_name in (
        "street_cleaned",
        "street_2_cleaned",
        "street_3_cleaned",
        "street_4_cleaned",
        "street_5_cleaned",
        "suite",
        "building",
        "floor",
        "room",
        "unit",
        "mail_stop",
        "po_box_extracted",
        "unloading_point",
        "mail_code",
        "unclear_address_info",
    ):
        val = getattr(addr, field_name)
        if val is not None:
            result_dict[field_name] = val

    # ``addr.care_of_enriched`` was seeded from result_dict at the start
    # of process_address and any new c/o token found in a street field
    # has already been appended with " | " inside the address pipeline.
    # Assign directly; the orchestrator hands us the authoritative value.
    if addr.care_of_enriched is not None:
        result_dict["care_of_enriched"] = addr.care_of_enriched

    # Apply name-field rewrites: a street address that was sitting in a name
    # field (e.g. "104 Rhines Hall" in Name 2) has been moved into a street
    # slot above, leaving the cleaned remainder (or None) here. Mark a now-
    # empty slot as cleared so finalise() does not restore the original.
    for name_field, new_val in addr.name_overrides.items():
        new_val = _trim_fragment(new_val)
        _write_name(
            result_dict,
            f"{name_field}_enriched",
            new_val,
            "uc9:address-moved-out-of-name-field",
            {"remainder": new_val},
        )
        if not (new_val and str(new_val).strip()):
            cleared = result_dict.setdefault("_preprocess_cleared", set())
            cleared.add(name_field)

    # Place a detected department into the first empty name slot, walking
    # the block downward from name2. A slot is "empty" only when both the
    # enriched and the original value are blank. If every department slot is
    # filled, the address_issues flag is the only record of the finding.
    # The relocation fallback: the one site whose only job is putting a value
    # into a name slot. Every route to `department_addendum` funnels through
    # here, so the digit test is repeated on the way in — the DEPARTMENT
    # branch is not the only writer, and a rule that holds at one of two
    # writers is not an invariant.
    _addendum = _trim_fragment(addr.department_addendum)
    if _addendum and _residual_may_relocate(_addendum):
        for target in DEPT_SLOTS:
            enr = result_dict.get(f"{target}_enriched")
            orig = result_dict.get(f"{target}_original")
            slot_empty = not (enr and str(enr).strip()) and not (orig and str(orig).strip())
            if slot_empty:
                _write_name(
                    result_dict,
                    f"{target}_enriched",
                    _addendum,
                    "address:department-addendum-placed",
                    {"from": "address_stage"},
                )
                # Moved from the address block into a name slot — the same
                # fact the preprocess street router records, so the same
                # token. The origin says WHERE the value came from; the trail
                # already says which pass moved it, and a consumer asking
                # "did the record put this here?" needs only the first.
                #
                # The sibling writer above (`uc9:address-moved-out-of-name-
                # field`) is the opposite direction — it takes an address OUT
                # of a name slot and leaves the remainder — so it records no
                # origin: the remainder is the record's own text, in the slot
                # the record put it in.
                if hasattr(result_dict, "setdefault"):
                    result_dict.setdefault("_slot_origin", {})[target] = ORIGIN_STREET
                break

    if addr.address_issues:
        existing_issues = result_dict.get("address_issues") or []
        merged = list(existing_issues)
        for code in addr.address_issues:
            if code not in merged:
                merged.append(code)
        result_dict["address_issues"] = merged
