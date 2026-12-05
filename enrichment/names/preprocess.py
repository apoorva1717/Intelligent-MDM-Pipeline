"""Deterministic preprocessing — UC 6, 7, 8, 9, 10, 11, 12, 14, 15.

Runs BEFORE any network/LLM call and is entirely pattern-based. The
preprocessing stage cleans up name fields by pulling out content that
clearly belongs elsewhere (emails, addresses, contact names, AP
references, c/o + ATTN routing) and moving it to the correct field.
No SerpAPI, no ROR, no LLM on the hot path. An optional LLM person-
vs-org classifier is only called when a name-like token pattern is
found with no title prefix and no other signals.

The shape of the returned dict mirrors the mutable subset of an
``EnrichmentRecord``:
    {
      "name1": ..., "name2": ..., ... "name5": ...,
      "care_of": ..., "contact": ..., "email": ...,
      "street1": ..., "street2": ..., "street3": ...,
    }
plus bookkeeping:
    {
      "use_cases": [6, 7, 8, 9, 15, ...],
      "flags": [("reason string"), ...],
      "trigger_dept_lookup": True if UC 15 Case A fired,
    }
"""

from __future__ import annotations

import re

from rapidfuzz import fuzz

from enrichment.address.locality import split_site_suffix
from enrichment.names import dept_block
from enrichment.names.cleanup import strip_parentheticals
from enrichment.names.name_slots import DEPT_SLOTS, NAME_SLOTS
from enrichment.names.preprocess_result import STREET_SLOTS, PreprocessResult
from enrichment.names.rules.address_in_name import (
    duplicates_existing_street,
    record_site_conflict,
    split_street_access_qualifier,
)
from enrichment.names.rules.care_of import (
    extract_co_attn_from_names,
    leading_bracketed_name,
    location_fragment,
    normalise_legal_suffix,
    site_fragment,
)
from enrichment.names.rules.common import (
    RECG_CANONICAL,
    extract_addresses,
    is_ap_reference,
    is_recg_reference,
    looks_like_institution,
    looks_like_name_content,
    named_building,
    street_is_org_name,
)
from enrichment.names.rules.contacts import (
    ATTN_RE,
    ORG_SIGNAL_RE,
    extract_contact_from_field,
    person_candidate,
    strip_contact_trailing_junk,
    titlecase_person,
)
from enrichment.names.rules.dba import normalise_dba
from enrichment.names.rules.desk_lines import (
    is_labelled_receiving_desk,
    normalise_recg,
    split_ap_suffix,
    trailing_ap_phrase,
)
from enrichment.names.rules.emails import EMAIL_RE, find_emails, is_email_label_only
from enrichment.names.rules.opaque_codes import (
    DEPT_PHRASE_RE,
    INSTITUTION_PREFIX_RE,
    collapse_repeated_phrase,
    insert_dept_value,
    is_opaque_code,
    parent_org_split,
    street_person_name,
    strip_dept_slot_junk,
    strip_leading_opaque_code,
    strip_redundant_acronym,
    strip_street_junk,
    syllabic_dash_abbrev,
)
from enrichment.names.rules.street_lines import (
    _smart_title_case,
    first_empty_name_slot,
    first_empty_street_slot,
    looks_like_org_acronym,
    mark_from_street,
    name_block_has_department,
    route_org_parts_to_names,
    split_comma_street,
    split_pipe_street,
    split_semicolon_street,
    street_is_department,
)
from enrichment.names.units import canonicalise_unit_name, is_unit_construction
from enrichment.web.domain_resolver import split_emails


def preprocess_record(
    name1: str | None,
    name2: str | None,
    name3: str | None,
    contact: str | None,
    email: str | None,
    street1: str | None,
    street2: str | None,
    street3: str | None,
    name4: str | None = None,
    name5: str | None = None,
    street4: str | None = None,
    street5: str | None = None,
    house_number: str | None = None,
    city: str | None = None,
    region: str | None = None,
    llm_person_verdicts: dict[str, str] | None = None,
) -> PreprocessResult:
    """Run all deterministic preprocessing.

    The LLM person classifier (UC 7 Pattern B2) cannot be called
    synchronously from here, so the orchestrator runs an async
    pre-pass over suspicious name fields and passes the verdicts in
    via ``llm_person_verdicts`` (keyed by lowercased text).

    ``city`` / ``region`` are the record's own place, read by UC 12 to decide
    whether a trailing "- <City>, <ST>" on a name names a place at all. They
    are optional: without them the suffix rule keeps only its shape test and
    accepts strictly less (see
    :func:`enrichment.address.locality.split_site_suffix`).
    """
    res = PreprocessResult(
        name1=name1,
        name2=name2,
        name3=name3,
        name4=name4,
        name5=name5,
        contact=contact,
        email=email,
        street1=street1,
        street2=street2,
        street3=street3,
        street4=street4,
        street5=street5,
    )
    llm_person_verdicts = llm_person_verdicts or {}
    # The name block as SUPPLIED, before any router touches it. Read at the
    # end to answer "did this value change slot?", which is what separates a
    # value preprocessing MOVED from one that simply stayed where it was.
    supplied_block = (name1, name2, name3, name4, name5)

    _clean_name_text(res)

    co_attn_handled = _extract_co_attn_and_places(llm_person_verdicts, res)

    _route_street_slots(res)

    _normalise_attn_and_ap(co_attn_handled, res)

    _extract_emails_and_addresses(house_number, res)

    _normalise_name_forms(city, region, res)

    _extract_contact_and_units(llm_person_verdicts, res)

    _consolidate_name_slots(res)

    _resolve_slot_origins(res, supplied_block)

    # ── The shipped Email column, checked once ────────────────────────────
    # `email-conflict` says "the record states more than one email address,
    # and both ship" — a statement about the COLUMN, not about how the second
    # address got there. The two `add_email` sites above raise it only when a
    # second address is DISCOVERED in a name or street slot and appended; a
    # record that simply arrives with "ap@acme.com; ap2@acme.com" already in
    # Email calls `add_email` for neither, so it shipped both addresses and no
    # flag, and no steward was ever asked which one the mail is for.
    #
    # Read off the final value so there is one rule for the one state, and so
    # it cannot disagree with what the column holds. Compared case-insensitively:
    # a source system writing the same address twice in different case states
    # one address, not two.
    if len({address.lower() for address in split_emails(res.email)}) > 1:
        if "email-conflict" not in res.flags:
            res.flags.append("email-conflict")

    return res


def _clean_name_text(res):
    """UC 6 receiving-code spelling, opaque prefixes, repeated phrases, parent-org sub-units and acronym dedupe."""
    # ---------------------------------------------------------------
    # UC 6 — the receiving code spelled out, in every slot and position.
    # Runs FIRST so every router below — the opaque-code strip, UC 15's attn
    # classifier, UC 7's contact guard, the street→name router — reads the
    # word "Receiving" and never the code.
    # ---------------------------------------------------------------
    for slot in (*NAME_SLOTS, *STREET_SLOTS):
        val = getattr(res, slot)
        spelled = normalise_recg(val)
        if spelled != val:
            setattr(res, slot, spelled)
            res.note(6, f"RECG spelled out as {RECG_CANONICAL} in {slot} (was {val!r})")

    # ---------------------------------------------------------------
    # Leading opaque-code strip. A stray account/customer code prefixed
    # onto a name field ("B800000123 c/o Dr. Mark Adams") is removed so the
    # real content is exposed — in particular so a following c/o clause
    # becomes a prefix that UC 15 can route. Runs FIRST, before UC 15.
    # ---------------------------------------------------------------
    for slot in NAME_SLOTS:
        val = getattr(res, slot)
        stripped = strip_leading_opaque_code(val)
        if stripped != val:
            # The separator that tied the code to the content goes with it
            # ("Lb169 - Manesh Gopinadhan"): left behind, "- Manesh
            # Gopinadhan" is not a plain name to the person rule below.
            stripped = (stripped or "").lstrip(" -–—:,;").strip()
            setattr(res, slot, stripped or None)
            res.note(10, f"leading opaque code stripped from {slot} (was {val!r})")

    # ---------------------------------------------------------------
    # Collapse a phrase repeated back-to-back within a single field
    # ("Department of Central Receiving Department of Central Receiving"
    # → "Department of Central Receiving"). Applies to name and street slots.
    # ---------------------------------------------------------------
    for slot in (*NAME_SLOTS, *STREET_SLOTS):
        val = getattr(res, slot)
        collapsed = collapse_repeated_phrase(val)
        if collapsed != val:
            setattr(res, slot, collapsed)
            res.note(12, f"repeated phrase collapsed in {slot} (was {val!r})")

    # ---------------------------------------------------------------
    # Parent organisation + sub-unit. When Name 1 leads with the acronym of a
    # known parent organisation followed by one of its units ("USDA -
    # Kerrville MLRA Office", "NASA Ames Research Center"), the field holds two
    # things: the organisation that owns the record and the unit inside it.
    # Expand the acronym into Name 1 — the organisation slot — and move the
    # unit into the department block, where the dept tiers look for it.
    #
    # Runs BEFORE the dedupe below, which reads any short leading token beside
    # a longer phrase as a restatement of it and deletes the token. That is
    # right when the two name one entity and wrong here: it shipped
    # "Kerrville MLRA Office" for a USDA field office and "Ames Research
    # Center" for a NASA centre, with the owning agency nowhere in the row.
    # ---------------------------------------------------------------
    if res.name1 and res.name1.strip():
        split = parent_org_split(res.name1)
        if split:
            parent, unit = split
            original = res.name1
            res.name1 = parent
            overflow = insert_dept_value(res, unit)
            res.note(
                14,
                f"parent organisation expanded into name1 (was {original!r}); "
                f"unit {unit!r} moved to the department block",
            )
            for lost in overflow:
                # The block is full. Say which value was pushed out rather
                # than losing it silently — the unit that prompted the split
                # is the one thing that must not be dropped, so it goes in at
                # the head and whatever sat in the last slot is what reports.
                res.flags.append(
                    f"name-block-overflow: {lost!r} dropped to make room for "
                    f"the unit split out of name1"
                )

    # ---------------------------------------------------------------
    # Name 1 acronym + full-form dedupe. When Name 1 carries BOTH an
    # abbreviation and its expansion for the same entity ("MIT Massachusetts
    # Institute of Technology", "Massachusetts Institute of Technology (MIT)"),
    # keep only the full form.
    # ---------------------------------------------------------------
    # A trailing "- A/P" is the accounts-payable desk, not an abbreviation of
    # the name in front of it: UC 6 below moves it into its own slot, so the
    # dedupe must not read it as a restatement and delete it first.
    if res.name1 and res.name1.strip() and not split_ap_suffix(res.name1):
        original = res.name1
        deduped = strip_redundant_acronym(original)
        if deduped and deduped != original:
            res.name1 = deduped
            # When the removed abbreviation was syllabic (not a verified
            # initialism, e.g. "Tuhh - Hamburg University of Technology") the
            # full form is kept but the assumed match is flagged for review.
            syllabic = syllabic_dash_abbrev(original)
            if syllabic:
                res.flags.append(f"acronym-ambiguous: {syllabic}")
            else:
                res.note(12, f"redundant acronym dropped from name1 (was {original!r})")


def _extract_co_attn_and_places(llm_person_verdicts: dict[str, str] | None, res):
    """UC 15 c/o and ATTN extraction, named buildings, and location fragments in name slots."""
    # ---------------------------------------------------------------
    # UC 15 — c/o + ATTN extraction from the department slots (5-case
    # classifier). Runs FIRST so the legacy UC 7 Pattern A loop and UC 6
    # AP normalisation see the already-routed state. Touches Name 2..N,
    # care_of, contact and email only — Name 1 holds the organisation and
    # is never routing text, so it is left alone.
    # ---------------------------------------------------------------
    co_attn_handled = extract_co_attn_from_names(res, llm_person_verdicts)

    # ---------------------------------------------------------------
    # Named building → Building field. A name OR street slot whose value is a
    # named building ("Neil Armstrong Operations and Checkout Building") is a
    # physical location, not a department or a street line. Move the first
    # such value to the Building output and clear the slot. Name slots are
    # checked first. Runs BEFORE contact/AP/unit logic so the building (which
    # may contain a person-like prefix, e.g. "Neil Armstrong …") is not
    # misread as a contact or department. name1 is left alone — the
    # institution name is not an address field.
    # ---------------------------------------------------------------
    for slot in (*DEPT_SLOTS, *STREET_SLOTS):
        bldg = named_building(getattr(res, slot))
        if bldg:
            res.building = bldg
            setattr(res, slot, None)
            res.note(9, f"named building moved from {slot} to Building ({bldg!r})")
            break

    # ---------------------------------------------------------------
    # Location fragment → street slot. A name slot that is purely address
    # sub-locations ("Wing C", "Annex D Pod 2") or a bare campus / site label
    # ("Sarasota Campus", "Oxford Science Park") is moved verbatim to the first
    # empty street slot — it says where the organisation sits, not which part
    # of it this record is. Runs before contact/dept logic so the descriptors
    # are not misread as a department.
    # ---------------------------------------------------------------
    for slot in DEPT_SLOTS:
        frag = location_fragment(getattr(res, slot)) or site_fragment(getattr(res, slot))
        if not frag:
            continue
        target = first_empty_street_slot(res)
        if target is None:
            res.flags.append("street-slots-full")
            res.note(9, f"location fragment in {slot} but all street slots full ({frag!r})")
        else:
            setattr(res, target, frag)
            setattr(res, slot, None)
            res.note(9, f"location fragment moved from {slot} to {target} ({frag!r})")
    return co_attn_handled


def _route_street_slots(res):
    """Route what a street slot carries that is not a street: org hierarchies, departments, DBAs."""
    # ---------------------------------------------------------------
    # Pipe-delimited street that concatenates an org hierarchy with the
    # address ("Dept X | Division Y | ... | U.S. FDA | 5100 Paint Branch Pkwy").
    # Keep the address segment(s) in the street field and route each org /
    # department segment to the first empty Name slot; overflow past the last
    # slot is dropped (redundant hierarchy) and noted. Runs BEFORE the single-value
    # org/dept routers below.
    # ---------------------------------------------------------------
    for slot in STREET_SLOTS:
        split = split_pipe_street(getattr(res, slot))
        if not split:
            continue
        address, name_parts = split
        setattr(res, slot, address or None)
        route_org_parts_to_names(res, name_parts, slot)

    # ---------------------------------------------------------------
    # Comma-delimited street that MIXES org/department names with a real
    # address ("Institute ... Chemistry, Faculty of Sustainability,
    # Scharnhorststraße 1 C13.217"). Keep the address segment(s) in the street
    # field and route the org/department (and other non-address) segments to
    # Name slots. Only fires when both an org segment and an address segment
    # are present, so a plain address ("51 Sleeper Street, 7th Floor") is never
    # split. Runs after the pipe split, before the single-value org/dept routers.
    # ---------------------------------------------------------------
    for slot in STREET_SLOTS:
        split = split_comma_street(getattr(res, slot))
        if not split:
            continue
        address, name_parts, other_parts = split
        setattr(res, slot, address or None)
        route_org_parts_to_names(res, name_parts, slot)
        # Bare location fragments ("Queens Campus") are kept as street lines in
        # the next empty street slot(s), not routed to a Name field.
        for frag in other_parts:
            target = first_empty_street_slot(res)
            if target is None:
                if "street-slots-full" not in res.flags:
                    res.flags.append("street-slots-full")
                res.note(16, f"street slots full — fragment left for review: {frag!r}")
                continue
            setattr(res, target, frag)
            res.note(16, f"location fragment {frag!r} from {slot} → {target}")

    # ---------------------------------------------------------------
    # Semicolon-delimited street that puts an org/building label before the
    # address ("UCSF; 600 16th Avenue"). Like the comma split, but the
    # non-address segment may be a bare acronym. Keep the address in the street
    # field and route the org segment(s) to Name slots.
    # ---------------------------------------------------------------
    for slot in STREET_SLOTS:
        split = split_semicolon_street(getattr(res, slot))
        if not split:
            continue
        address, name_parts, other_parts = split
        setattr(res, slot, address or None)
        route_org_parts_to_names(res, name_parts, slot)
        for frag in other_parts:
            target = first_empty_street_slot(res)
            if target is None:
                if "street-slots-full" not in res.flags:
                    res.flags.append("street-slots-full")
                res.note(16, f"street slots full — fragment left for review: {frag!r}")
                continue
            setattr(res, target, frag)
            res.note(16, f"location fragment {frag!r} from {slot} → {target}")

    # ---------------------------------------------------------------
    # Organisation name in a street slot → name block. An institution name
    # that landed in a street field ("University of Miami Hospital") belongs
    # in the names. If the name block has no institution (Name 1 is blank or
    # is only a department), it becomes Name 1 — pushing any department in
    # Name 1 down to the next empty name slot. Otherwise it goes to the first
    # empty name slot. Only the first such street value is moved.
    # ---------------------------------------------------------------
    for slot in STREET_SLOTS:
        val = getattr(res, slot)
        if not street_is_org_name(val):
            continue
        org = val.strip()
        name1 = (res.name1 or "").strip()
        has_institution = bool(name1) and not is_unit_construction(name1)
        if has_institution:
            target = first_empty_name_slot(res)
            if target is None:
                continue  # nowhere to put it — leave in street
            setattr(res, target, org)
            res.note(16, f"organisation in {slot} moved to {target} ({org!r})")
        else:
            # Name 1 is empty or only a department → org becomes Name 1.
            if name1:  # a department currently in Name 1 — preserve it
                dept_target = first_empty_name_slot(res)
                if dept_target:
                    setattr(res, dept_target, name1)
            res.name1 = org
            res.note(16, f"organisation in {slot} promoted to Name 1 ({org!r})")
        mark_from_street(res, org)
        setattr(res, slot, None)
        break

    # ---------------------------------------------------------------
    # Department in a street slot → name block (or removed). A department /
    # academic unit that landed in a street field ("Department of
    # Neuroscience") is redundant when the name block already has a
    # department/group — drop it. Otherwise move it to the first empty name
    # slot. Processed in order so once one department fills a name slot, any
    # further street departments are treated as redundant.
    # ---------------------------------------------------------------
    for slot in STREET_SLOTS:
        val = getattr(res, slot)
        # The receiving desk, bare or behind an Attn marker ("Attn:
        # Receiving"). It is the delivery desk, not the record's department,
        # so a department already in the name block does not make it
        # redundant — it takes the next empty slot. Only a Receiving already
        # in the block does, since that is the same value twice.
        if val and is_labelled_receiving_desk(val):
            names = {(getattr(res, s) or "").strip().lower() for s in NAME_SLOTS}
            if RECG_CANONICAL.lower() in names:
                setattr(res, slot, None)
                res.note(
                    16, f"receiving desk in {slot} already in the name block — removed ({val!r})"
                )
                continue
            target = first_empty_name_slot(res)
            if target is None:
                continue  # no empty name slot — leave it in the street
            setattr(res, target, RECG_CANONICAL)
            setattr(res, slot, None)
            mark_from_street(res, RECG_CANONICAL)
            res.note(16, f"receiving desk in {slot} moved to {target} (was {val!r})")
            continue
        if not street_is_department(val):
            continue
        dept = val.strip()
        if name_block_has_department(res):
            setattr(res, slot, None)
            res.note(16, f"redundant department in {slot} removed ({dept!r})")
        else:
            target = first_empty_name_slot(res)
            if target is None:
                continue  # no empty name slot — leave it in the street
            # Title-case all-caps input ("CHEMISTRY DEPARTMENT" →
            # "Chemistry Department") so finalise() canonicalises it cleanly
            # to "Department of Chemistry".
            dept_name = _smart_title_case(dept)
            setattr(res, target, dept_name)
            setattr(res, slot, None)
            mark_from_street(res, dept_name)
            res.note(16, f"department in {slot} moved to {target} ({dept_name!r})")

    # ---------------------------------------------------------------
    # DBA in a street slot → name block. The sibling of the department
    # router above, and for the same reason: a value in a street field that
    # is not an address belongs in the name block, and which slot the export
    # put it in says nothing about what it IS.
    #
    # Record 13333920 arrived with "MCGREGOR LAB" in Street 1, "DBA WACO
    # FAMILY MEDICINE" in Street 2 and the actual address in Street 3. The
    # department router lifted the lab; the DBA line had no router at all and
    # shipped as a street, so Operating Name was empty on a record that states
    # its trading name in so many words.
    #
    # No new judgement: the test is `normalise_dba`, which UC 11 below
    # already applies to every name slot. Moving the line into a slot is the
    # whole change — UC 11 then normalises the marker and records the slot in
    # `dba_fields`, and the existing Operating Name writer
    # (`orchestrator`, "UC 11 safety net") fills the field at
    # `input:verified+dba`. Every UC 11 protection applies because the value
    # is now in the block UC 11 owns.
    #
    # Runs AFTER the department arm so a record carrying both keeps the
    # department's claim on the first empty slot, exactly as it would have if
    # both had been supplied in the name block.
    # ---------------------------------------------------------------
    for slot in STREET_SLOTS:
        val = getattr(res, slot)
        if not val or not val.strip():
            continue
        _normalised, _is_dba = normalise_dba(val.strip())
        if not _is_dba:
            continue
        target = first_empty_name_slot(res)
        if target is None:
            continue  # nowhere to put it — leave it in the street
        # The slot keeps the MARKED string: the marker is what tells UC 11
        # this is a trading name, and `dba_payload` strips it when it writes
        # the operating name. Cased with the name rules rather than the street
        # rules — that is the difference between "DBA" and "Dba".
        _dba_name = _smart_title_case(_normalised)
        setattr(res, target, _dba_name)
        setattr(res, slot, None)
        mark_from_street(res, _dba_name)
        res.note(16, f"DBA in {slot} moved to {target} ({_dba_name!r})")
        break


def _normalise_attn_and_ap(co_attn_handled, res):
    """UC 7 Pattern A (Attn prefix) and UC 6 accounts-payable normalisation."""
    # ---------------------------------------------------------------
    # UC 7 Pattern A (Attn prefix) — runs BEFORE UC 6 so that a field
    # like "Accounts Payable - ATTN: Christina Boske" yields both
    # contact="Christina Boske" AND name2="Accounts Payable". If UC 6
    # ran first it would replace the whole field with "Accounts
    # Payable" and lose the contact information.
    #
    # Guard: the Attn payload must look like a PERSON name. A payload
    # that contains organisation signals (Lab, Dept, Group, Center,
    # Facility, Division, Office, etc.) is a department/desk label,
    # not a contact — leave the field untouched in that case.
    # e.g. "Attn: FISH LAB" → NOT a contact.
    # ---------------------------------------------------------------
    for field_name in NAME_SLOTS:
        # Slots UC 15 above already routed (5-case classifier) are settled.
        if field_name in co_attn_handled:
            continue
        val = getattr(res, field_name)
        if not val:
            continue
        m = ATTN_RE.search(val)
        if not m:
            continue
        raw = m.group(1).strip()
        cleaned = strip_contact_trailing_junk(raw)
        if not cleaned:
            continue
        # Reject Attn payloads that look like org/department labels —
        # keep them in the name field (they ARE the department) but
        # strip the leading "Attn:" metadata prefix so the canonical
        # value is just the unit name (e.g. "Attn: Candelario Lab" →
        # "Candelario Lab").
        if ORG_SIGNAL_RE.search(cleaned):
            # Remove only the Attn prefix, keep the payload.
            remaining_prefix = val[: m.start()]
            new_val = (remaining_prefix + cleaned).strip()
            new_val = re.sub(r"\s+", " ", new_val).strip(" ,;/|-")
            setattr(res, field_name, new_val or None)
            res.flags.append(
                f"attn prefix stripped from {field_name}; payload "
                f"({cleaned!r}) is a department label, not a person"
            )
            continue
        # Remove only the Attn clause from the field, keeping anything
        # that precedes it (so "Accounts Payable - Attn: X" → "Accounts
        # Payable -").
        remaining = val[: m.start()] + val[m.end() :]
        remaining = re.sub(r"\s+", " ", remaining).strip(" ,;/|-")
        if res.contact and res.contact.strip():
            res.note(
                7,
                f"contact '{cleaned}' in {field_name} but Contact already populated — flag for review",
            )
            res.flags.append("contact-conflict")
        else:
            res.contact = cleaned
            res.note(7, f"extracted contact from {field_name} (attn-prefix)")
        setattr(res, field_name, remaining or None)

    # ---------------------------------------------------------------
    # UC 6 — Accounts Payable normalisation
    # ---------------------------------------------------------------
    for field_name in NAME_SLOTS:
        val = getattr(res, field_name)
        if not (val and val.strip()):
            continue
        # "McLaren HealthCare Corp/Acct Pay" is an organisation AND a desk in
        # one field. Keep the organisation where it is — it is the only name
        # the record has — and give the desk its own slot. Replacing the whole
        # field, the way a desk-only value is replaced below, would throw the
        # customer away and leave the record with nothing to enrich.
        # The delimited form first, then the same value written without a
        # separator. Both mean "an organisation and a desk in one field", and
        # both keep the organisation where it is.
        organisation = split_ap_suffix(val) or trailing_ap_phrase(val)
        if organisation:
            target = first_empty_name_slot(res)
            if target is None:
                res.note(
                    6,
                    f"accounts-payable desk embedded in {field_name} but "
                    f"{'/'.join(DEPT_SLOTS)} full — left in place",
                )
                continue
            setattr(res, field_name, organisation)
            setattr(res, target, "Accounts Payable")
            res.note(
                6,
                f"split Accounts Payable out of {field_name} to {target} (was {val!r})",
            )
            continue
        if is_ap_reference(val):
            setattr(res, field_name, "Accounts Payable")
            res.note(6, f"{field_name} normalised to Accounts Payable (was {val!r})")
            continue
        # The receiving desk, with whatever attention marker or reference
        # label was written around it ("REF# , Receiving" once UC 7 has taken
        # the Attn prefix off "REF# , Attn: RECG"). The label names nothing
        # once the desk is its own value, so the field is the desk alone.
        if is_labelled_receiving_desk(val) and val.strip() != RECG_CANONICAL:
            setattr(res, field_name, RECG_CANONICAL)
            res.note(6, f"{field_name} normalised to {RECG_CANONICAL} (was {val!r})")


def _extract_emails_and_addresses(house_number: str | None, res):
    """UC 8 email copy and UC 9 address extraction from name and street slots."""
    # ---------------------------------------------------------------
    # UC 8 — Email copy. Scan name and address fields for email addresses,
    # move every one of them to the dedicated email field, and strip them
    # from the source field so the cleaned name/street value is not polluted
    # with a stray address.
    #
    # A SECOND, different address does not displace the first and is no
    # longer left where it was found: `add_email` appends it and the record
    # carries both, with `email-conflict` raised so a steward decides which
    # one the mail is for. Leaving it in place shipped an email in a Name
    # column, where nothing downstream looks for one.
    # ---------------------------------------------------------------
    for field_name in (*NAME_SLOTS, *STREET_SLOTS):
        val = getattr(res, field_name)
        if not val:
            continue
        found = find_emails(val)
        if not found:
            continue
        for address in found:
            outcome = res.add_email(address)
            if outcome == "conflict":
                res.note(
                    8,
                    f"second email {address!r} found in {field_name} — kept "
                    f"alongside the address already captured, flag for review",
                )
                if "email-conflict" not in res.flags:
                    res.flags.append("email-conflict")
            elif outcome == "new":
                res.note(8, f"copied email from {field_name}")
        # Remove the email token(s) from the source field and tidy residue.
        stripped = EMAIL_RE.sub("", val)
        stripped = re.sub(r"\s+", " ", stripped).strip(" ,;:/|-")
        # "email invoices to: ap@acme.com" leaves "email invoices to", which
        # is the label and not a value. The address it introduced is in the
        # Email column; the label has nothing left to introduce.
        if is_email_label_only(stripped):
            res.note(
                8,
                f"{field_name} cleared — routing label with no value left (was {val!r})",
            )
            stripped = ""
        if stripped != val:
            setattr(res, field_name, stripped or None)
            if stripped:
                res.note(8, f"removed email from {field_name}")

    # ---------------------------------------------------------------
    # UC 9 — A street line and a delivery instruction sharing one department
    # slot ("Crystalline Dr. Loading Dock"). Both halves are address content
    # and neither is a department: the street goes to a street slot, and the
    # instruction goes to one too, where the address stage's logistics
    # extractor moves it on to Unloading Point. Runs BEFORE the extraction
    # loop below, which cannot see this shape at all — see
    # `split_street_access_qualifier`. Name 1 is the organisation and is
    # never touched.
    # ---------------------------------------------------------------
    for field_name in DEPT_SLOTS:
        val = getattr(res, field_name)
        split = split_street_access_qualifier(val)
        if not split:
            continue
        parts = [part for part in split if not duplicates_existing_street(part, res, house_number)]
        free = [slot for slot in STREET_SLOTS if not (getattr(res, slot) or "").strip()]
        if len(free) < len(parts):
            # Nothing moves unless every half has somewhere to go. Splitting a
            # value and placing only one half is the silent loss this block
            # exists to stop, in a second form.
            if "street-slots-full" not in res.flags:
                res.flags.append("street-slots-full")
            res.note(
                9,
                f"street + delivery instruction in {field_name} but too few "
                f"free street slots — left in place ({val!r})",
            )
            continue
        for slot, part in zip(free, parts):
            setattr(res, slot, part)
        setattr(res, field_name, None)
        res.note(
            9,
            f"street + delivery instruction split out of {field_name} "
            f"(was {val!r}) → " + ", ".join(f"{s}={p!r}" for s, p in zip(free, parts)),
        )

    # ---------------------------------------------------------------
    # UC 9 — Address extraction
    # ---------------------------------------------------------------
    for field_name in NAME_SLOTS:
        val = getattr(res, field_name)
        if not val:
            continue
        addrs, cleaned = extract_addresses(val)
        if not addrs:
            continue
        for addr in addrs:
            # Item 5: never write a fragment that duplicates an existing street
            # field (or that field + House Number). "4200 Research Blvd" from a
            # name field is dropped when Street 1 already holds "RESEARCH BLVD"
            # and House Number is "4200".
            if duplicates_existing_street(addr, res, house_number):
                res.note(
                    9,
                    f"address '{addr}' from {field_name} duplicates an existing street field — discarded",
                )
                continue
            slot = first_empty_street_slot(res)
            if slot is None:
                res.note(
                    9,
                    f"address '{addr}' found in {field_name} but all street slots full — flag for review",
                )
                res.flags.append("street-slots-full")
                continue
            setattr(res, slot, addr)
            res.note(9, f"extracted address to {slot} from {field_name}")
        setattr(res, field_name, cleaned or None)


def _normalise_name_forms(city: str | None, region: str | None, res):
    """UC 12 brackets, UC 11 DBA, UC 17 legal suffixes and UC 10 opaque codes."""
    # ---------------------------------------------------------------
    # UC 12 — Bracketed spans dropped from every name slot. A "(Detroit)"
    # / "(United States)" / "(MIT)" tail is a source-system disambiguator,
    # not part of the name, and keeping it splits one organisation across
    # several spellings. Runs AFTER UC 8 (email) and UC 9 (address) so a
    # bracketed email or street is still routed to its own field before
    # the span is discarded, and BEFORE the slot dedupe below so
    # "3M (Detroit)" and "3M" in adjacent slots collapse to one value.
    # ---------------------------------------------------------------
    for field_name in NAME_SLOTS:
        val = getattr(res, field_name)
        if not val:
            continue
        # "(Julius-Maximilians Universität Würzburg) Gieshügeler Str.46" — the
        # brackets LEAD and hold the organisation, so dropping the span would
        # throw the name away and keep the street. Rescue it first: the
        # bracketed org becomes the slot value and the trailing remainder is
        # routed to the block it belongs to.
        led = leading_bracketed_name(val)
        if led:
            org, rest = led
            setattr(res, field_name, org)
            if looks_like_name_content(rest):
                target = first_empty_name_slot(res)
                block = "name"
            else:
                target = first_empty_street_slot(res)
                block = "street"
            if target is None:
                res.flags.append(f"{block}-slots-full")
                res.note(
                    12,
                    f"leading bracketed org kept in {field_name}; "
                    f"remainder has no free {block} slot ({rest!r})",
                )
            else:
                setattr(res, target, rest)
                res.note(
                    12,
                    f"leading bracketed org kept in {field_name} "
                    f"({org!r}); remainder moved to {target} ({rest!r})",
                )
            continue
        # The dash form of the same disambiguator: "Veracyte, Inc. - South
        # San Francisco, CA", "Merck Research Laboratories - Rahway, NJ". It
        # says which SITE the record is about, which the address block already
        # says, and it costs the name twice over: no registry matches it, and
        # the identity guard reads the canonical form that drops it as naming
        # a DIFFERENT unit — so the record shipped its own input back with
        # "the canonical form could not be established". Dropped BEFORE the
        # parenthetical strip so a value carrying both loses both.
        site = split_site_suffix(val, city=city, region=region)
        if site:
            core, place = site
            setattr(res, field_name, core)
            res.note(
                12,
                f"site qualifier {place!r} dropped from {field_name} (was {val!r})",
            )
            record_site_conflict(res, field_name, place, city, region)
            val = core
        stripped = strip_parentheticals(val)
        if stripped != val:
            setattr(res, field_name, stripped or None)
            res.note(12, f"parenthetical dropped from {field_name} (was {val!r})")

    # ---------------------------------------------------------------
    # UC 11 — DBA normalisation (rewrite any variant to "DBA")
    # ---------------------------------------------------------------
    for field_name in NAME_SLOTS:
        val = getattr(res, field_name)
        if not val:
            continue
        normalised, changed = normalise_dba(val)
        if changed:
            setattr(res, field_name, normalised or None)
            res.dba_fields.add(field_name)
            res.note(11, f"{field_name} DBA variant normalised to 'DBA' (was {val!r})")

    # ---------------------------------------------------------------
    # UC 17 — Long-form legal-suffix normalisation. Collapse
    # "Aktiengesellschaft" → "AG", "Incorporated" → "Inc", etc. so a
    # company name resolves on the same path regardless of which legal
    # form the source system recorded.
    # ---------------------------------------------------------------
    for field_name in NAME_SLOTS:
        val = getattr(res, field_name)
        if not val:
            continue
        normalised, changed = normalise_legal_suffix(val)
        if changed:
            setattr(res, field_name, normalised or None)
            res.note(17, f"{field_name} legal suffix normalised (was {val!r})")

    # ---------------------------------------------------------------
    # UC 10 — Opaque code / meaningless identifier clearing
    # ---------------------------------------------------------------
    for field_name in DEPT_SLOTS:
        val = getattr(res, field_name)
        if val and is_opaque_code(val):
            res.note(10, f"{field_name} cleared — opaque code {val!r}")
            setattr(res, field_name, None)


def _extract_contact_and_units(llm_person_verdicts: dict[str, str] | None, res):
    """UC 7 contact extraction, UC 16 institution + department split, UC 13 residual cleanup."""
    # ---------------------------------------------------------------
    # UC 7 — Contact extraction
    # ---------------------------------------------------------------
    for field_name in NAME_SLOTS:
        val = getattr(res, field_name)
        if not val:
            continue

        # Pattern A + B1 (deterministic)
        extracted, remaining, reason = extract_contact_from_field(val)

        # Pattern B2: check LLM verdict if available — against the raw value,
        # then against a normalised person candidate (credentials stripped,
        # "Last, First" reordered) so "Smith, John" and "John Anderson, PhD"
        # are extracted too.
        if not extracted and val.strip().rstrip(",").strip().lower() in llm_person_verdicts:
            if llm_person_verdicts[val.strip().rstrip(",").strip().lower()] == "person":
                # Title-case the raw (possibly ALL-CAPS) value for the Contact field.
                extracted = titlecase_person(val.strip().rstrip(",").strip())
                remaining = ""
                reason = "llm-person"
        if not extracted:
            cand = person_candidate(val)
            if cand and llm_person_verdicts.get(cand.lower()) == "person":
                extracted = cand
                remaining = ""
                reason = "llm-person-normalised"

        # Defensive: never extract an Accounts Payable reference as a
        # contact, regardless of which pattern matched. The AP detector
        # catches "Accounts Payable", "A/P", "Accts Payable" and similar
        # variants that are department labels, not people.
        if extracted and (is_ap_reference(extracted) or is_recg_reference(extracted)):
            extracted = None
            remaining = val
            reason = None

        if extracted:
            if res.contact and res.contact.strip():
                res.note(
                    7,
                    f"contact '{extracted}' in {field_name} but Contact already populated — flag for review",
                )
                res.flags.append("contact-conflict")
            else:
                res.contact = extracted
                res.note(7, f"extracted contact from {field_name} ({reason})")
            setattr(res, field_name, remaining or None)
            # Name 1 held only a person → signal the affiliation lookup so the
            # institution + department can be fetched from the web.
            if field_name == "name1" and not (remaining and remaining.strip()):
                res.name1_was_person = True

    # ---------------------------------------------------------------
    # UC 16 — Split an institution + embedded department in Name 1.
    # "University of Miami Department of Chemistry" → name1="University
    # of Miami", name2="Department of Chemistry". Only fires when the
    # prefix carries an institution keyword, so government agencies
    # ("United States Department of Agriculture", "Florida Department of
    # Health") are left intact. The department goes to the first empty
    # name slot; if none is free, Name 1 is left unchanged and flagged.
    # ---------------------------------------------------------------
    if res.name1 and res.name1.strip():
        m = DEPT_PHRASE_RE.search(res.name1)
        if m:
            prefix = res.name1[: m.start()].strip(" ,;-")
            dept = m.group(1).strip(" ,;-")
            if prefix and INSTITUTION_PREFIX_RE.search(prefix):
                target = first_empty_name_slot(res)
                if target:
                    setattr(res, target, dept)
                    res.name1 = prefix
                    res.split_values.append(dept)
                    res.note(16, f"split department {dept!r} from name1 to {target}")
                else:
                    res.flags.append("name1-embedded-department")
                    res.note(
                        16,
                        f"department {dept!r} embedded in name1 but {'/'.join(DEPT_SLOTS)} full",
                    )

    # ---------------------------------------------------------------
    # UC 13 — department-slot residual junk cleanup. After the structured
    # extractors above, any slot below Name 1 can still carry stray URLs,
    # phone/fax numbers, or opaque codes. Strip them so every unit value is
    # clean. Runs before UC 14 so a junk-only slot is not promoted upward.
    # ---------------------------------------------------------------
    for slot in DEPT_SLOTS:
        val = getattr(res, slot)
        if not (val and val.strip()):
            continue
        cleaned = strip_dept_slot_junk(val)
        if cleaned != val:
            res.note(13, f"{slot} junk stripped (was {val!r})")
            setattr(res, slot, cleaned)

    # Same residual cleanup for the street slots — URLs and phone/fax
    # numbers only (opaque codes are left alone so street numbers survive).
    for slot in STREET_SLOTS:
        val = getattr(res, slot)
        if not (val and val.strip()):
            continue
        # A person sitting in a street slot → move to Contact, clear slot.
        person = street_person_name(val)
        if person:
            if res.contact and res.contact.strip():
                res.note(
                    13,
                    f"person {person!r} in {slot} but Contact already populated — flag for review",
                )
                res.flags.append("contact-conflict")
            else:
                res.contact = person
                res.note(13, f"moved person from {slot} to contact ({person!r})")
                setattr(res, slot, None)
                continue
        cleaned = strip_street_junk(val)
        if cleaned != val:
            res.note(13, f"{slot} junk stripped (was {val!r})")
            setattr(res, slot, cleaned)


def _consolidate_name_slots(res):
    """UC 14 name-slot consolidation and UC 12 duplicate name fields."""
    # ---------------------------------------------------------------
    # UC 14 — Name-slot consolidation.
    # Close any gap in the department block by packing it leftward, so a
    # value in a lower slot moves up into the first empty one above it.
    # The dept-lookup logic (Tier 1 ROR child match, Tier 2 canonical)
    # operates on name2; a record with the dept in name3 (or name5) and
    # name2 blank would skip those tiers entirely. Move the value into the
    # slot the pipeline expects.
    # Runs after UC 7/8/9 so a slot cleared by contact/email/address
    # extraction is not promoted, and before UC 12 so dedup sees the
    # post-shift state.
    # ---------------------------------------------------------------
    # When Name 1 was ONLY a person (now moved to Contact) and the street→name
    # routing had to park the organisation in Name 2 (because Name 1 was still
    # occupied by the person at routing time), promote that organisation into
    # the now-empty Name 1 — the org, not the person's absence, must drive
    # enrichment. Gated so a bare department is left in place (a person + dept
    # record with no institution still flags for a lookup rather than treating
    # the department as the institution).
    if (
        res.name1_was_person
        and not (res.name1 and res.name1.strip())
        and res.name2
        and res.name2.strip()
        and (looks_like_institution(res.name2) or looks_like_org_acronym(res.name2))
    ):
        res.note(
            14,
            f"organisation promoted from name2 to empty name1 after person extraction ({res.name2!r})",
        )
        res.name1 = res.name2
        res.name2 = None

    # Pack the dept slots (every slot below Name 1) leftward so any gap left
    # by a cleared field is closed and the dept lands in name2 where the
    # tiers look for it. With only name3 populated this reduces to the
    # original name3 -> name2 shift.
    current = [
        (v.strip() if (v := getattr(res, slot)) and v.strip() else None) for slot in DEPT_SLOTS
    ]
    packed = [v for v in current if v]
    packed += [None] * (len(DEPT_SLOTS) - len(packed))
    if current != packed:
        before = ", ".join(f"{slot}={getattr(res, slot)!r}" for slot in DEPT_SLOTS)
        res.note(14, f"name slots packed leftward ({before})")
        for slot, value in zip(DEPT_SLOTS, packed):
            setattr(res, slot, value)

    # ---------------------------------------------------------------
    # UC 12 — Identical duplicate name fields cleared silently.
    # Runs LAST so that it sees the post-normalisation values
    # (e.g. name1 and name2 both collapsed to "Accounts Payable" by
    # UC 6 will be deduped here). Lower slots are evaluated before higher
    # ones so an all-equal case collapses cleanly: ("A","A","A") → name3
    # cleared first, then name2 cleared.
    # No flag is added — duplicate clearing is informational only.
    # ---------------------------------------------------------------
    # Compare on the CANONICAL unit form so surface variants of the same
    # department are recognised as duplicates ("Department of Main Receiving"
    # == "Main Receiving Department" == "Main Receiving Dept").
    def _norm(v: str | None) -> str:
        if not v or not v.strip():
            return ""
        canon = canonicalise_unit_name(v) or v
        return re.sub(r"\s+", " ", canon.strip()).lower()

    # Equivalent when the canonical forms match exactly OR are near-identical
    # (a typo / one-off character difference, e.g. "Department of Main
    # Receiving" vs "Department of Main Receivingt"). The 92 threshold is
    # strict enough that genuinely different units ("Physics" vs "Physiology")
    # are not merged.
    def _equiv(a: str | None, b: str | None) -> bool:
        na, nb = _norm(a), _norm(b)
        if not na or not nb:
            return False
        return na == nb or fuzz.ratio(na, nb) >= 92

    # Clear later slots first so an all-equal case collapses cleanly:
    # every slot is compared against every slot above it, walking the block
    # from the bottom up, so ("A","A","A") clears name3 then name2 and
    # leaves name1 holding the single value.
    for i in range(len(NAME_SLOTS) - 1, 0, -1):
        lower = NAME_SLOTS[i]
        lower_val = getattr(res, lower)
        if not lower_val:
            continue
        for upper in NAME_SLOTS[:i]:
            upper_val = getattr(res, upper)
            if upper_val and _equiv(upper_val, lower_val):
                res.note(
                    12,
                    f"{lower} cleared — duplicate of {upper} ({lower_val!r})",
                )
                setattr(res, lower, None)
                break


def _resolve_slot_origins(res, supplied_block):
    """Street-sourced values, slot origins and the department block's authority, at preprocessing's exit."""
    # ---------------------------------------------------------------
    # Resolve the street-sourced VALUES the routers recorded to the slots that
    # ended up holding them. Last, because everything above — the person /
    # organisation promotion, UC 14's leftward pack, UC 12's dedupe — can move
    # a value into a different slot or drop it entirely, and a value that no
    # longer sits anywhere in the block must not mark a slot.
    # ---------------------------------------------------------------
    if res.street_sourced_values:
        sourced = {v.lower() for v in res.street_sourced_values}
        for slot in NAME_SLOTS:
            val = getattr(res, slot)
            if val and re.sub(r"\s+", " ", val.strip()).lower() in sourced:
                res.names_from_street.add(slot)

    # ---------------------------------------------------------------
    # Slot origins, resolved the same way and for the same reason: what a slot
    # holds is only settled once every router, the UC 14 pack and the UC 12
    # dedupe have run. Three answers, in the order that makes them
    # distinguishable — a value can be both split off Name 1 and then moved by
    # the pack, and the SPLIT is the more specific fact about where it came
    # from.
    # ---------------------------------------------------------------
    def _flat(value: str | None) -> str:
        return re.sub(r"\s+", " ", (value or "").strip()).lower()

    supplied_at = {_flat(v): slot for slot, v in zip(NAME_SLOTS, supplied_block) if _flat(v)}
    split = {_flat(v) for v in res.split_values}
    for slot in NAME_SLOTS:
        flat = _flat(getattr(res, slot, None))
        if not flat:
            continue
        if slot in res.names_from_street:
            res.slot_origins[slot] = "preprocess:street"
        elif flat in split:
            res.slot_origins[slot] = "preprocess:split"
        elif supplied_at.get(flat) not in (None, slot):
            # The record stated this value, in a DIFFERENT slot. The UC 14
            # pack, the person/organisation promotion or the dedupe moved it.
            res.slot_origins[slot] = "preprocess:moved"

    # ---------------------------------------------------------------
    # Phase 4 — the department block's authority, at preprocessing's exit.
    #
    # UC 16 keeps placing a split department into the first empty slot; what
    # changes is that the placement is no longer the last word on it. The
    # Wayne State row states "Wayne State University Dept of Biologica" /
    # "Dept of Biological Sciences" / "Greenberg Lab": UC 16 splits the
    # truncated "Dept of Biologica" out of Name 1 into the first free slot,
    # and the block then holds one unit twice — once complete, once cut off by
    # the field width. Neither UC 12's dedupe nor finalise's saw it, because
    # the two spellings score 82 against each other.
    #
    # Runs after UC 12, the last block-mutating step, so the authority sees
    # the block the record will carry into the tiers rather than an
    # intermediate one.
    # ---------------------------------------------------------------
    _dept_slots = NAME_SLOTS[1:]
    _block = [getattr(res, slot, None) for slot in _dept_slots]
    _origins = [res.slot_origins.get(slot, dept_block.ORIGIN_INPUT) for slot in _dept_slots]
    _settled, _settled_origins, _log = dept_block.normalise(_block, _origins)
    if _settled != _block:
        # Only the slots that actually moved. Writing every slot back — even
        # unchanged — makes preprocessing report a rewrite it did not perform,
        # and the orchestrator turns that into a `preprocess:value-rewritten`
        # event: four records gained a Name 2 provenance and two a flag,
        # without a single department slot changing.
        for _slot, _before, _after in zip(_dept_slots, _block, _settled):
            if _before != _after:
                setattr(res, _slot, _after)
        for _slot, _origin, _value in zip(
            _dept_slots,
            _settled_origins,
            _settled,
        ):
            if _value is None:
                res.slot_origins.pop(_slot, None)
            elif _slot in res.slot_origins or _origin != dept_block.ORIGIN_INPUT:
                res.slot_origins[_slot] = _origin
        # The street mark names a SLOT, and the authority may have moved a
        # value out of a marked one. Re-resolved from the values, exactly as
        # it was resolved above, so a mark never names the wrong value.
        if res.street_sourced_values:
            _sourced = {v.lower() for v in res.street_sourced_values}
            res.names_from_street = {
                slot
                for slot in NAME_SLOTS
                if (val := getattr(res, slot, None))
                and re.sub(r"\s+", " ", val.strip()).lower() in _sourced
            }
        for _entry in _log:
            res.note(
                12,
                f"dept block {_entry['step']}: {_entry['value']!r} ({_entry['reason']})",
            )
