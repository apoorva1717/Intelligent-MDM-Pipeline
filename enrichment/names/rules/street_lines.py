"""Street lines that carry an organisation, a department or several parts: detection and routing."""

from __future__ import annotations

import re

from enrichment.names.name_slots import DEPT_SLOTS
from enrichment.names.preprocess_result import STREET_SLOTS, PreprocessResult
from enrichment.names.rules.common import (
    _CO_ATTN_PREFIX_RE,
    _extract_addresses,
    _is_ap_reference,
    _is_recg_reference,
    _looks_like_institution,
    _looks_like_name_content,
    _named_building,
    _segment_is_address,
    _segment_is_org,
)
from enrichment.names.rules.opaque_codes import _strip_redundant_acronym
from enrichment.names.units import is_granular_unit, is_unit_construction
from enrichment.names.canonical_checks import is_logistics_location
from enrichment.names.title_case import smart_title_case


def _first_empty_street_slot(res: PreprocessResult) -> str | None:
    for slot in STREET_SLOTS:
        if not getattr(res, slot):
            return slot
    return None


def _first_empty_name_slot(res: PreprocessResult) -> str | None:
    for slot in DEPT_SLOTS:
        val = getattr(res, slot)
        if not (val and val.strip()):
            return slot
    return None


def _mark_from_street(res: PreprocessResult, value: str | None) -> None:
    """Record that *value* was fetched out of a street field.

    The name block is where a name someone typed lives; a value that reaches it
    through one of the street→name routers is only there because the pipeline
    put it there, and it still carries the address line's own wording and
    casing. Downstream that difference decides how the value may be rewritten —
    see :func:`enrichment.pipeline.orchestrator.finalise`, which canonicalises a
    street-sourced unit name that UC 5 would otherwise leave exactly as
    supplied.
    """
    v = re.sub(r"\s+", " ", value.strip()) if value and value.strip() else ""
    if v:
        res.street_sourced_values.append(v)


# Functional business units ("Finance", "Procurement") that name a desk, not an
# address. Recognised even slash/comma/and-separated ("Finance/Procurement").
_FUNCTIONAL_UNIT_WORDS = {
    "finance",
    "procurement",
    "accounting",
    "purchasing",
    "payroll",
    "legal",
    "logistics",
    "operations",
    "marketing",
    "sales",
    "administration",
    "admin",
    "hr",
    "human resources",
    "accounts payable",
    "accounts receivable",
    "it",
    "information technology",
    "shipping",
    "receiving",
}


def _is_functional_dept(value: str | None) -> bool:
    """True when a value is only functional-unit words, optionally slash/comma/
    and-separated ("Finance/Procurement", "Finance & Procurement")."""
    if not value or not value.strip():
        return False
    parts = re.split(r"[/,&]|\band\b", value.strip(), flags=re.IGNORECASE)
    parts = [p.strip().lower() for p in parts if p.strip()]
    return bool(parts) and all(p in _FUNCTIONAL_UNIT_WORDS for p in parts)


def _street_is_department(value: str | None) -> bool:
    """True when a STREET value is actually a department / academic unit
    ("Department of Neuroscience", "Smith Lab"), not an address.

    A logistics facility ("Southeast Distribution Ctr") is excluded — it
    reads as a "...Center" unit but is an unloading point, not a department.
    """
    if not value or not value.strip():
        return False
    v = value.strip()
    if re.match(r"^\s*\d", v):
        return False
    if is_logistics_location(v):
        return False
    addrs, _ = _extract_addresses(v)
    if addrs:
        return False
    # "Accounts Payable" / "A/P Dept" is an accounting desk, not an address —
    # route it to a Name slot (Name 2) like any other department.
    return (
        is_unit_construction(v)
        or is_granular_unit(v)
        or _is_ap_reference(v)
        or _is_recg_reference(v)
        or _is_functional_dept(v)
    )


def _split_pipe_street(value: str | None) -> tuple[str | None, list[str]] | None:
    """Route the ORGANISATION/DEPARTMENT segments of a pipe-delimited street to
    the Name block, classifying each segment individually.

    SAP exports sometimes dump an org hierarchy, a c/o line, a building and the
    address into one pipe-separated Street field:

        "MRC - Medical Research Council | C/O RCUK SSC Ltd | Polaris House |
         North Star House | North Star Avenue"

    Only org/department segments move to the Name block. Every other kind of
    segment — a c/o line, a named building, the street address, a campus
    fragment — is kept in the street field (pipe separators dropped) for the
    late address stage (``process_address``) to place into its own output field
    per the scope table. This is the correct direction: earlier the splitter
    routed an unsplit blob to a Name slot and left the org name in the street.

    Returns ``(street_remainder, org_parts)`` — ``street_remainder`` is the kept
    segments rejoined with ", " (or None), ``org_parts`` the org/department
    segments in order. Returns None when no segment is an org/department (a
    plain multi-line address keeps its pipes for ``process_address`` to strip).
    """
    if not value or "|" not in value:
        return None
    parts = [p.strip(" ,;-") for p in value.split("|")]
    parts = [p for p in parts if p]
    if len(parts) < 2:
        return None
    org_parts: list[str] = []
    keep_parts: list[str] = []
    for part in parts:
        if _CO_ATTN_PREFIX_RE.match(part) or _named_building(part):
            # c/o line or a named building → leave for the address stage.
            keep_parts.append(part)
        elif _looks_like_name_content(part):
            org_parts.append(part)
        else:
            # Address, campus/site fragment, mail code, bare residue.
            keep_parts.append(part)
    if not org_parts:
        return None
    street_remainder = ", ".join(keep_parts) if keep_parts else None
    return street_remainder, org_parts


def _route_org_parts_to_names(res: "PreprocessResult", parts: list[str], slot: str) -> None:
    """Route org/department segments to the Name block. The institution (if any)
    always takes Name 1 when Name 1 is empty; the remaining segments fill the
    next empty Name slots in order. Overflow past the last slot is dropped
    and noted.
    """
    # Strip a redundant acronym dash form on each routed segment ("MRC -
    # Medical Research Council" → "Medical Research Council"). The name1 acronym
    # dedupe pass has already run by the time a street segment lands in a Name
    # slot, so apply it here too.
    remaining = [(_strip_redundant_acronym(p) or p) for p in parts]
    if remaining and not (res.name1 and res.name1.strip()):
        inst_idx = next(
            (i for i, p in enumerate(remaining) if _looks_like_institution(p)),
            None,
        )
        idx = inst_idx if inst_idx is not None else 0
        res.name1 = remaining.pop(idx)
        _mark_from_street(res, res.name1)
        res.note(16, f"institution from {slot} → name1 ({res.name1!r})")
    for part in remaining:
        target = _first_empty_name_slot(res)
        if target is None:
            # No empty Name slot — do NOT silently drop. Raise the same
            # slots-full flag the orchestrator turns into flag_for_review
            # (see orchestrator's preprocessing-flag handling).
            if "name-slots-full" not in res.flags:
                res.flags.append("name-slots-full")
            res.note(16, f"name slots full — segment left for review: {part!r}")
            continue
        setattr(res, target, part)
        _mark_from_street(res, part)
        res.note(16, f"street segment {part!r} from {slot} → {target}")


def _split_comma_street(
    value: str | None,
) -> tuple[str | None, list[str], list[str]] | None:
    """Split a comma-delimited street value that mixes org/department names
    with a real address, e.g.

        "Institute of ... Chemistry, Faculty of Sustainability,
         Scharnhorststraße 1 C13.217"
        "Room number: F107, Wolfson Research Institute, Queens Campus"

    Returns ``(address, name_parts)`` where address is the address segment(s)
    rejoined (kept in the street field) and name_parts are the org/department
    (and other non-address) segments in order (routed to Name slots).

    Only fires when the value contains BOTH a recognised org/department
    segment AND a recognised address segment — a plain address ("51 Sleeper
    Street, 7th Floor", "200 Clarendon Street, Boston, MA 02210") has no org
    segment and is therefore left untouched.
    """
    if not value or "," not in value:
        return None
    segments = [s.strip(" ;-") for s in value.split(",")]
    segments = [s for s in segments if s]
    if len(segments) < 2:
        return None
    if not any(_segment_is_org(s) for s in segments):
        return None
    # Fire when an org coexists with an address OR a named building (a value
    # like "ICB&DD ... Laboratory, Lab 576, Chemistry Bldg" has no street at all
    # but still needs the org routed to a Name and the building/room left for
    # the address stage). A plain address ("51 Sleeper Street, 7th Floor") has
    # no org segment and is left untouched.
    if not any(_segment_is_address(s) or _named_building(s) for s in segments):
        return None
    addr_parts: list[str] = []
    name_parts: list[str] = []
    other_parts: list[str] = []
    for seg in segments:
        if _segment_is_address(seg):
            addr_parts.append(seg)
        elif _looks_like_name_content(seg):
            name_parts.append(seg)
        else:
            # Neither address nor org — a named building ("Chemistry Bldg"), a
            # room code ("Lab 576"), or a bare location fragment ("Queens
            # Campus"). Kept as a street line for the address stage to place.
            other_parts.append(seg)
    if not name_parts or (not addr_parts and not other_parts):
        return None
    address = ", ".join(addr_parts) if addr_parts else None
    return address, name_parts, other_parts


# A bare institution acronym as a street segment ("UCSF", "MIT", "UCLA", "NIH").
_ORG_ACRONYM_RE = re.compile(r"^[A-Z]{2,6}$")


def _looks_like_org_acronym(seg: str) -> bool:
    """True for a bare institution acronym ("UCSF"). Used only for the
    semicolon splitter, where a short all-caps token before an address is
    reliably an organisation label rather than an address line."""
    return bool(seg and _ORG_ACRONYM_RE.match(seg.strip()))


def _split_semicolon_street(
    value: str | None,
) -> tuple[str | None, list[str], list[str]] | None:
    """Split a semicolon-delimited street that puts an organisation/building
    label before the address, e.g. "UCSF; 600 16th Avenue".

    Semicolons in these SAP street dumps reliably separate an org label from
    the address, so the non-address segment can be a bare acronym ("UCSF") that
    the comma splitter would not recognise as an org. Returns
    ``(address, name_parts, other_parts)`` like ``_split_comma_street``. Fires
    only when a segment is address-like AND another is name content or an
    institution acronym — a semicolon between two address lines is untouched.
    """
    if not value or ";" not in value:
        return None
    segments = [s.strip(" ,-") for s in value.split(";")]
    segments = [s for s in segments if s]
    if len(segments) < 2:
        return None
    if not any(_segment_is_address(s) for s in segments):
        return None
    addr_parts: list[str] = []
    name_parts: list[str] = []
    other_parts: list[str] = []
    for seg in segments:
        if _segment_is_address(seg):
            addr_parts.append(seg)
        elif _looks_like_name_content(seg) or _looks_like_org_acronym(seg):
            name_parts.append(seg)
        else:
            other_parts.append(seg)
    if not addr_parts or not name_parts:
        return None
    return ", ".join(addr_parts), name_parts, other_parts


def _name_block_has_department(res: PreprocessResult) -> bool:
    """True when a DEPARTMENT slot already holds a department / group / unit.

    Only Name 2..N are checked — Name 1 is the institution slot, and many
    institution names ("School of Medicine", "Scripps Research Institute",
    "Moffitt Cancer Center") read as unit/granular constructions; counting
    them here would wrongly drop a real department found in a street field.
    """
    for slot in DEPT_SLOTS:
        val = getattr(res, slot)
        if val and (is_unit_construction(val) or is_granular_unit(val)):
            return True
    return False


# Title-casing of ALL-CAPS names now lives in enrichment.names.text_utils so the
# orchestrator's passthrough cleanup and preprocessing share one implementation.
_smart_title_case = smart_title_case
