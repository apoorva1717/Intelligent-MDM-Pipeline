"""Address Stage 1 — clean, extract, route, cross-check, classify, normalise.

Runs after name enrichment inside ``POST /enrich``. The single entry point
is :func:`process_address`, which takes the post-name-enrichment record
state plus an LLM client and returns an :class:`AddressResult`. No
network or external API call is issued beyond an optional LLM residual
classification on ambiguous values in the secondary street slots
(street_2 … street_5).

Pipeline order per record:

    1. Clean    — trim/collapse whitespace, strip stray punctuation
    2. Extract  — regex pulls PO Box, sub-locations, c/o, logistics,
                  mail codes from street/street_2 … street_5; splits a
                  full address jammed into one field into components
    3. Cross    — flag-only checks on duplicates, conflicts, org/name
                  bleed-through (no field moves)
    4. LLM      — GPT-4o-mini classifies residual values that don't
                  look like real street addresses; high-confidence
                  classifications act on the value, low confidence
                  raises an information code only
    5. Normalise — abbreviation/directional whole-word replacements on
                  the cleaned street fields
"""

from __future__ import annotations

import logging
import re

from clients.llm.openai_client import OpenAIClient
from enrichment.address.address_result import AddressResult
from enrichment.address.cross_field import (
    NAMED_BUILDING_AMBIGUOUS_MARKERS,
    cross_field_checks,
    is_address_shaped,
    is_campus_fragment,
    looks_like_street,
    named_building_value,
    segment_is_location_only,
    split_location_qualifier,
)
from enrichment.address.extractors import (
    ATTN_LOADING_DOCK_RE,
    CARE_OF_RE,
    _clean,
    extract_care_of,
    extract_logistics,
    extract_mail_code,
    extract_po_box,
    extract_sublocations,
    looks_like_department,
    scrub_street,
    split_full_address,
    strip_residue,
    trim_fragment,
)
from enrichment.address.normalise import normalise_street_value
from enrichment.address.residual_llm import apply_residual_llm
from enrichment.address.street_patterns import STREET_TYPE_WORD_RE
from enrichment.names.name_slots import DEPT_SLOTS
from enrichment.names.rules.care_of import site_fragment
from enrichment.names.rules.common import extract_addresses
from enrichment.names.title_case import smart_title_case

logger = logging.getLogger(__name__)


def _reduce_primary_street(
    res: AddressResult,
    primary: str | None,
    *,
    city: str | None,
    state: str | None,
    zip_code: str | None,
    name_1: str | None = None,
) -> list[str] | None:
    """Per-segment reduction of a mixed primary street value, per the scope
    table. Runs only for the complex cases — a c/o line, a named building, or a
    pipe separator present — so simple "51 Sleeper St, 7th" values keep their
    existing per-value extraction path.

    Splits the value on pipe/comma and routes each segment: a c/o line →
    Care Of, a named building → Building (a second building overflows to the
    next street slot), a city/region/postcode → dropped, a campus/park →
    its own street slot. Returns the ordered street lines (main street(s) first,
    then campus fragments, then overflow buildings/residue), or None when the
    value is a simple case the caller should handle as before.
    """
    if not primary:
        return None
    has_pipe = "|" in primary
    segs = [s.strip(" ;-") for s in re.split(r"[|,]", primary) if s and s.strip(" ;-")]
    if len(segs) < 2:
        return None
    has_building = any(named_building_value(s, name_1) for s in segs)
    has_care_of = any(CARE_OF_RE.match(s) for s in segs)
    if not (has_pipe or has_building or has_care_of):
        return None

    addresses: list[str] = []
    campuses: list[str] = []
    overflow: list[str] = []
    for seg in segs:
        # A bare campus mail code ("3120 TAMU"): digits + an all-caps code.
        if re.match(r"^\d{3,4}\s+[A-Z]{2,5}$", seg):
            if res.mail_code is None:
                res.mail_code = seg
            continue
        # A numbered building ("5045 Emerging Technologies Building"): the
        # leading number is a building number, not a street house number (there
        # is no street-type word). Restricted to Building/Bldg so a campus
        # street like "104 Rhines Hall" stays a street address.
        num_bldg = re.match(r"^\d+\s+(.+\b(?:Building|Bldg))\.?$", seg, re.IGNORECASE)
        if num_bldg and not STREET_TYPE_WORD_RE.search(seg):
            b = smart_title_case(num_bldg.group(1)) or num_bldg.group(1)
            if res.building is None:
                res.building = b
            else:
                overflow.append(b)
            continue
        m = CARE_OF_RE.match(seg)
        if m:
            payload = m.group(1).strip(" ,;-.")
            if looks_like_department(payload):
                if res.department_addendum is None:
                    res.department_addendum = payload
            elif not (res.care_of_enriched and res.care_of_enriched.strip()):
                res.care_of_enriched = payload or None
            continue
        nb = named_building_value(seg, name_1)
        if nb:
            building = smart_title_case(nb.building) or nb.building
            if res.building is None:
                res.building = building
            else:
                overflow.append(building)  # 2nd building → next free street slot
            continue
        if segment_is_location_only(seg, city, state, zip_code):
            continue
        if is_campus_fragment(seg):
            campuses.append(seg)
            continue
        # A department segment ("Chemistry Dept.") → a Name slot (via the
        # department addendum), not the street.
        if looks_like_department(seg):
            if res.department_addendum is None:
                res.department_addendum = seg.strip(" .")
            else:
                overflow.append(seg)
            continue
        # The main street line: a house-numbered street OR a bare street name
        # ("North Star Avenue") — its street-type word marks it as the street.
        if looks_like_street(seg) or STREET_TYPE_WORD_RE.search(seg):
            addresses.append(seg)
            continue
        overflow.append(seg)

    if len(addresses) >= 2:
        res.issue("G3-ADDR-013")  # a second, distinct street address
    return addresses + campuses + overflow


async def process_address(
    *,
    record_id: str,
    name1: str | None,
    name2: str | None,
    name3: str | None,
    street: str | None,
    street_2: str | None,
    street_3: str | None,
    name4: str | None = None,
    name5: str | None = None,
    street_4: str | None = None,
    street_5: str | None = None,
    city: str | None,
    state: str | None,
    zip_code: str | None,
    country: str | None,
    po_box: str | None,
    care_of_enriched: str | None,
    llm_client: OpenAIClient | None,
    residual_memo: dict[str, tuple[str, float]] | None = None,
) -> AddressResult:
    """Run cleaning, extraction, routing, cross-checks, LLM residual,
    and normalisation. See module docstring for the full sequence.

    Parameters mirror the post-name-enrichment record state so the
    orchestrator can pass the already-preprocessed name/street values
    in directly.
    """
    res = AddressResult()
    if care_of_enriched and care_of_enriched.strip():
        res.care_of_enriched = care_of_enriched.strip()

    _dept_values, slots = _clean_address_slots(
        name2, name3, name4, name5, res, street, street_2, street_3, street_4, street_5
    )

    po_box_present = _elect_primary_street(city, name1, po_box, res, slots, state, zip_code)

    po_box_present = _extract_from_street_slots(name1, po_box_present, res, slots)

    _po_box_and_cross_checks(_dept_values, name1, po_box, po_box_present, res, slots)

    await _classify_residual_lines(city, country, llm_client, name1, res, residual_memo, slots)

    _finish_street_fields(res, slots)

    logger.info(
        {
            "record_id": record_id,
            "step": "address_stage1",
            "issues": res.address_issues,
            "po_box": bool(res.po_box_extracted),
            "suite": bool(res.suite),
            "mail_code": bool(res.mail_code),
            "care_of": bool(res.care_of_enriched),
            "unloading_point": bool(res.unloading_point),
        }
    )
    return res


def _clean_address_slots(
    name2: str | None,
    name3: str | None,
    name4: str | None,
    name5: str | None,
    res,
    street: str | None,
    street_2: str | None,
    street_3: str | None,
    street_4: str | None,
    street_5: str | None,
):
    """Steps 1 and 1b: clean every input slot, and pull a street address a tier wrote into a name field."""
    # Step 1 — clean every input we care about, then scrub non-address
    # junk (URLs, phones, emails, stray person references) so the cleaned
    # street output is never polluted, even when the orchestrator fell back
    # to the raw original street value.
    slots: dict[str, str | None] = {
        "s1": scrub_street(_clean(street)),
        "s2": scrub_street(_clean(street_2)),
        "s3": scrub_street(_clean(street_3)),
        "s4": scrub_street(_clean(street_4)),
        "s5": scrub_street(_clean(street_5)),
    }

    # Step 1b — pull a street address that a tier wrote into a name field.
    # Preprocessing (UC 9) already routes addresses embedded in name fields
    # to street slots, but a later tier (e.g. the Tier 3 LLM) can write a
    # campus-style address such as "104 Rhines Hall" into Name 2 AFTER
    # preprocessing ran. Re-run the same extraction on the final name values
    # so the address lands in an empty street slot instead of the name
    # output. Name 1 is the institution and is left untouched.
    _slot_order = ("s1", "s2", "s3", "s4", "s5")
    _dept_values: dict[str, str | None] = {
        "name2": name2,
        "name3": name3,
        "name4": name4,
        "name5": name5,
    }
    for _name_field in DEPT_SLOTS:
        _name_val = _dept_values.get(_name_field)
        if not (_name_val and _name_val.strip()):
            continue
        # A bare campus / site label ("Sarasota Campus") is a street line, not
        # a department — the same routing preprocessing applies, repeated here
        # for a value a later tier put back into the name block.
        _site = site_fragment(_name_val)
        if _site:
            _target = next((k for k in _slot_order if not slots[k]), None)
            if _target is not None:
                slots[_target] = scrub_street(_clean(_site)) or _site
                res.name_overrides[_name_field] = None
                _dept_values[_name_field] = None
                continue
        _addrs, _cleaned = extract_addresses(_name_val)
        if not _addrs:
            continue
        _placed_all = True
        for _addr in _addrs:
            _target = next((k for k in _slot_order if not slots[k]), None)
            if _target is None:
                _placed_all = False
                break
            slots[_target] = scrub_street(_clean(_addr)) or _addr
        # Only rewrite the name field when every fragment found a home, so a
        # full-slots record never silently drops part of an address.
        if _placed_all:
            res.name_overrides[_name_field] = _cleaned or None
            _dept_values[_name_field] = _cleaned or None
    return _dept_values, slots


def _elect_primary_street(
    city: str | None,
    name1: str | None,
    po_box: str | None,
    res,
    slots,
    state: str | None,
    zip_code: str | None,
):
    """Step 2: elect the primary street, split a full address jammed into street 1, and reduce a mixed one."""
    # Step 2 — elect the primary street.
    #
    # Which slot a line arrived in says nothing about what it IS. Records
    # 13333689 and 13337503 carry the same two lines in opposite slots
    # ("Laboratory/Ste 150" and "10300 Campus Point Drive") and diverged the
    # whole way down: one parsed a suite fragment as its primary street, took a
    # different `allow_bare` mail-code path, and formed a different block id.
    #
    # So the line that parses as an address becomes Street 1, and non-address
    # residue falls to the secondary slots where the existing addendum rules
    # already route it. This is a STABLE partition: slot position remains the
    # tiebreak among address-shaped lines, the residue keeps its relative
    # order, and a record with no address-shaped line at all is left exactly
    # as it arrived.
    _elect_keys = ("s1", "s2", "s3", "s4", "s5")
    _lines = [slots[k] for k in _elect_keys if slots[k]]
    if any(is_address_shaped(v) for v in _lines):
        _ordered = [v for v in _lines if is_address_shaped(v)] + [
            v for v in _lines if not is_address_shaped(v)
        ]
        if _ordered != _lines:
            for _i, _k in enumerate(_elect_keys):
                slots[_k] = _ordered[_i] if _i < len(_ordered) else None

    # Step 2a — full address jammed into street1 → split.
    if slots["s1"]:
        split_street, city_inf, state_inf, zip_inf = split_full_address(slots["s1"])
        if city_inf or state_inf or zip_inf:
            slots["s1"] = split_street
            if city_inf and not (city and city.strip()):
                res.city_inferred = city_inf
            if state_inf and not (state and state.strip()):
                res.state_inferred = state_inf
            if zip_inf and not (zip_code and zip_code.strip()):
                res.zip_inferred = zip_inf

    po_box_present = bool(po_box and po_box.strip())

    # Step 2a.5 — per-segment reduction of a mixed primary street (c/o line,
    # named building, or pipe). Routes buildings / c-o / campus / location-only
    # segments per the scope table and rebuilds the street slots from the
    # ordered street lines it returns (main street → Street 1, a second street →
    # Street 2, campus/overflow buildings → later slots). Existing populated
    # secondary slots are appended after. Simple values return None and fall
    # through to the per-value extractors below unchanged.
    reduced = _reduce_primary_street(
        res,
        slots["s1"],
        city=city,
        state=state,
        zip_code=zip_code,
        name_1=name1,
    )
    if reduced is not None:
        tail = [slots[k] for k in ("s2", "s3", "s4", "s5") if slots[k]]
        lines = reduced + tail
        keys = ("s1", "s2", "s3", "s4", "s5")
        for i, k in enumerate(keys):
            slots[k] = lines[i] if i < len(lines) else None
        if len(lines) > len(keys):
            res.issue("G3-ADDR-011")  # street slots full — content left over
    return po_box_present


def _extract_from_street_slots(name1: str | None, po_box_present, res, slots):
    """Step 2b: run the extractors over each street slot."""
    # Step 2b — extractors over each street slot.
    for slot_name in ("s1", "s2", "s3", "s4", "s5"):
        value = slots[slot_name]
        if not value:
            continue

        # A slot that names a building ("Chemistry Bldg", "Aster House",
        # "Heroy Bldg/Rm 450", "Equad A302") → Building field (the first one; a
        # second building is left in its street slot per the scope table).
        #
        # Street 1 is detect-only for the shapes that leave a remainder: the
        # value stays put and G1-ADDR-003 reports it. Splitting a Street 1
        # value would move the primary address line, which no rule here owns.
        nb = named_building_value(
            value,
            name1,
            allow_rest=slot_name != "s1",
        )
        if nb and res.building is None:
            res.building = smart_title_case(nb.building) or nb.building
            # A remainder ("Rm 450") goes back to the slot and falls through to
            # the extractors below, which own Room / Suite / Floor. That also
            # keeps the marker-first `Bldg <id>` entry from reading the "Rm" of
            # "Heroy Bldg Rm 450" as the building id.
            slots[slot_name] = nb.rest or None
            # A named building whose marker doubles as an ordinary word is
            # reported so a steward can confirm it.
            if nb.marker.lower() in NAMED_BUILDING_AMBIGUOUS_MARKERS:
                res.issue("G1-ADDR-003")
            if not nb.rest:
                continue
            value = nb.rest

        work = value

        # PO Box. Spec: if a po_box is already populated AND we find
        # ANOTHER one in a street field → conflict. Otherwise populate.
        work, pob = extract_po_box(work)
        if pob:
            if res.po_box_extracted or po_box_present:
                res.issue("G3-ADDR-005")
            else:
                res.po_box_extracted = pob
                po_box_present = True

        # c/o + ATTN. A payload that names a department/division goes to
        # the next empty name slot (handled by merge_into_result), not
        # to care_of_enriched.
        before_co = work
        work, co = extract_care_of(work)
        if co:
            if looks_like_department(co):
                if res.department_addendum is None:
                    res.department_addendum = co.strip()
            elif ATTN_LOADING_DOCK_RE.match(co.strip()):
                # "Attn: Loading Dock" — the attention line addresses a place,
                # not a party. The dock is where the delivery goes, so it is an
                # unloading point; routing it to Care Of names the loading dock
                # as the recipient (13190988 shipped exactly that).
                #
                # It has to be caught HERE rather than left to the logistics
                # extractor below: `extract_care_of` has already taken the
                # payload out of `work`, so `extract_logistics` would be
                # handed the empty remainder and never see it. That ordering —
                # care-of extraction before logistics extraction, a few lines
                # below — is why a bare "Loading Dock" reaches Unloading Point
                # today and a marked one does not.
                if res.unloading_point:
                    # Occupied. Consuming the payload with nowhere to write it
                    # would delete it — the write and the clear have to stand
                    # or fall together, the same asymmetry the mail-code and
                    # PO-Box branches guard. Put the slot text back untouched
                    # and report rather than drop.
                    work = before_co
                    res.issue("G3-ADDR-011")  # second unloading point, kept in slot
                else:
                    res.unloading_point = co.strip()
            elif res.care_of_enriched and res.care_of_enriched.strip():
                if co.strip().lower() != res.care_of_enriched.strip().lower():
                    res.care_of_enriched = f"{res.care_of_enriched.strip()} | {co.strip()}"
            else:
                res.care_of_enriched = co.strip()

        # Logistics / unloading point.
        work, logistics = extract_logistics(work)
        if logistics and not res.unloading_point:
            res.unloading_point = logistics.strip()

        # Mail codes. Bare-token form only allowed in the secondary
        # street slots (street_2 … street_5), never in street_1.
        allow_bare = slot_name != "s1"
        work, code = extract_mail_code(work, allow_bare=allow_bare)
        if code and not res.mail_code:
            res.mail_code = code

        # Sub-locations.
        work, found, bare_marker = extract_sublocations(work)
        for target, val in found.items():
            if getattr(res, target) is None:
                setattr(res, target, val)
        if bare_marker:
            res.issue("G4-ADDR-008")

        # Persist the trimmed remainder back to the slot. `trim_fragment`
        # also removes a trailing "/" — the split's own punctuation, which
        # `strip_residue` leaves behind ("Heroy Bldg/") — and blanks a slot
        # that is nothing but separators.
        slots[slot_name] = trim_fragment(strip_residue(work))
    return po_box_present


def _po_box_and_cross_checks(
    _dept_values, name1: str | None, po_box: str | None, po_box_present, res, slots
):
    """The PO Box output (preserve-on-blank) and Step 3, the cross-field checks (flag only)."""
    # PO Box output — preserve-on-blank.
    #
    # `po_box_extracted` is populated ONLY by street extraction (the branch
    # above, unchanged). A PO Box that arrived in the record's own PO Box
    # column was read into `po_box_present` for the G3-ADDR-005 conflict check
    # and then went nowhere, so the "PO Box" output column — which maps to this
    # field (`api/output_columns.py`) — shipped BLANK on every such record:
    # 62 of 62 across S1-S5 and dedup_STRESS_200_v1.
    #
    # Preserve-on-blank held one layer down, in `usp_MergeLegacyEnriched`
    # (`docs/thesis/05_DATA_MODEL.md`), so the database kept its incumbent
    # value; it was the API response and the enriched workbook that dropped it.
    # This fills the output layer only — the merge proc is untouched.
    #
    # The input is carried VERBATIM. There is no normaliser for this column
    # (no validator on `EnrichmentRecord.po_box`, nothing in preprocess), and
    # the two sources differ in shape by design: `extract_po_box` returns the
    # whole match ("PO Box 2000") while the column carries a bare id
    # ("750162"). Output casing then applies to it through the same
    # `_CASE_TEXT_FIELDS` pass that already covers the extracted value.
    #
    # Street extraction still wins when it found something, and a conflict is
    # still reported rather than resolved: on both-set-and-differ the branch
    # above has already raised G3-ADDR-005 and left `po_box_extracted` unset,
    # so the input value is what ships.
    po_box_out = res.po_box_extracted or (po_box.strip() if po_box else None)
    if res.po_box_extracted is None and po_box_out:
        res.po_box_extracted = po_box_out

    # Step 3 — cross-field checks (flag only).
    cross_field_checks(
        res,
        street_cleaned=slots["s1"],
        street_2_cleaned=slots["s2"],
        name1=name1,
        dept_names=[_dept_values[slot] for slot in DEPT_SLOTS],
        po_box_present=po_box_present,
    )


async def _classify_residual_lines(
    city: str | None,
    country: str | None,
    llm_client: OpenAIClient | None,
    name1: str | None,
    res,
    residual_memo: dict[str, tuple[str, float]] | None,
    slots,
):
    """Step 4: LLM residual classification of the secondary slots, and Step 4b, trailing access qualifiers."""
    # Step 4 — LLM residual classification on the secondary slots
    # (street_2 … street_5).
    secondary = await apply_residual_llm(
        res,
        {k: slots[k] for k in ("s2", "s3", "s4", "s5")},
        name1=name1,
        street=slots["s1"],
        city=city,
        country=country,
        llm_client=llm_client,
        residual_memo=residual_memo,
    )
    slots.update(secondary)

    # Step 4b — split a trailing access/location qualifier off a street value
    # into the next empty street slot ("300 Tech Park Dr NEAR LOADING DOCK B"
    # → "300 Tech Park Dr" + "NEAR LOADING DOCK B"). Runs after extraction so
    # the qualifier stays a street line rather than being pulled into
    # unloading_point, and only when an empty slot is available.
    _slot_keys = ("s1", "s2", "s3", "s4", "s5")
    for slot_name in [k for k in _slot_keys if slots[k]]:
        split = split_location_qualifier(slots[slot_name])
        if not split:
            continue
        street_part, qualifier = split
        target = next((k for k in _slot_keys if not slots[k]), None)
        if target is None:
            continue  # no free slot — leave the value combined rather than lose it
        slots[slot_name] = street_part
        slots[target] = qualifier


def _finish_street_fields(res, slots):
    """Steps 5-7: normalise, dedupe and left-pack the street fields."""
    # Step 5 — normalise abbreviations on the cleaned street fields.
    res.street_cleaned = normalise_street_value(slots["s1"])
    res.street_2_cleaned = normalise_street_value(slots["s2"])
    res.street_3_cleaned = normalise_street_value(slots["s3"])
    res.street_4_cleaned = normalise_street_value(slots["s4"])
    res.street_5_cleaned = normalise_street_value(slots["s5"])

    # Step 6 — dedupe identical street lines across slots. SAP exports often
    # copy the same address line into Street 1-5; keep the first occurrence
    # and blank later slots that merely repeat it so the output does not show
    # the same street more than once. G3-ADDR-012 records that a duplicate was
    # dropped.
    # A line that repeats another one WITHOUT its house number ("6860 N Dallas
    # Pkwy" / "N Dallas Pkwy") is the same street line too: the numbered one
    # is kept.
    _seen: set[str] = set()
    _street_fields = (
        "street_cleaned",
        "street_2_cleaned",
        "street_3_cleaned",
        "street_4_cleaned",
        "street_5_cleaned",
    )
    _keys = {
        _slot: re.sub(r"\s+", " ", getattr(res, _slot).strip()).lower()
        for _slot in _street_fields
        if getattr(res, _slot)
    }
    _numberless = {
        re.sub(r"^\d+[a-z]?\s+", "", _key)
        for _key in _keys.values()
        if re.match(r"^\d+[a-z]?\s+\S", _key)
    }
    for _slot in _street_fields:
        _val = getattr(res, _slot)
        if not _val:
            continue
        _key = _keys[_slot]
        if _key in _seen or (_key in _numberless and not re.match(r"^\d", _key)):
            setattr(res, _slot, None)
            res.issue("G3-ADDR-012")  # duplicate street value across slots
        else:
            _seen.add(_key)

    # Step 7 — left-pack the street fields so there are no gaps (an empty
    # Street 1 with a populated Street 2 moves up; a slot blanked by extraction
    # or dedupe is closed). Relative order is preserved.
    _street_slots = (
        "street_cleaned",
        "street_2_cleaned",
        "street_3_cleaned",
        "street_4_cleaned",
        "street_5_cleaned",
    )
    _packed = [getattr(res, s) for s in _street_slots if getattr(res, s)]
    _packed += [None] * (len(_street_slots) - len(_packed))
    for _slot, _val in zip(_street_slots, _packed):
        setattr(res, _slot, _val)
