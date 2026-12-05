"""G3: duplicate or conflicting data."""

from __future__ import annotations

from api.models.enrichment import EnrichmentRecord
from enrichment.address.extractors import _PO_BOX_RE
from enrichment.names.name_slots import ADJACENT_RECORD_NAME_PAIRS, RECORD_NAME_FIELDS
from enrichment.names.rules.contacts import has_multiple_contacts
from enrichment.names.rules.dba import _normalise_dba
from enrichment.names.rules.emails import _EMAIL_RE
from enrichment.names.text_utils import is_blank
from issues.checks import (
    _address_key,
    _is_street_line,
    _names,
    _near_same_street,
    _norm,
    _po_box_ids,
    _same_address,
    _streets,
)


def _detect_duplicate(
    record: EnrichmentRecord,
    found: set[str],
    continuations: frozenset[str] = frozenset(),
) -> None:
    names = _names(record)
    judged = [
        None if field in continuations else value for field, value in zip(RECORD_NAME_FIELDS, names)
    ]
    streets = _streets(record)

    # G3-NAME-003 — DBA pattern present in a Name field.
    for nm in judged:
        if nm and _normalise_dba(nm)[1]:
            found.add("G3-NAME-003")
            break

    # G3-NAME-005 — same value in two adjacent name fields, at any slot
    # boundary in the block.
    for upper, lower in ADJACENT_RECORD_NAME_PAIRS:
        upper_norm = _norm(getattr(record, upper, None))
        if upper_norm and upper_norm == _norm(getattr(record, lower, None)):
            found.add("G3-NAME-005")
            break

    # PO boxes across street slots + the dedicated PO Box field.
    po_box_count = sum(1 for st in streets if st and _PO_BOX_RE.search(st))
    if not is_blank(record.po_box):
        po_box_count += 1

    # G3-ADDR-005 — more than one DISTINCT PO Box on the record. The same box
    # written in a street line and in the PO Box field is one box.
    if len(_po_box_ids(record, streets)) >= 2:
        found.add("G3-ADDR-005")

    # G3-ADDR-012 — the same street address appears in more than one slot.
    # Catches SAP's house-number split: Street 1 holds the street name with the
    # number in the dedicated House Number field, while another Street slot
    # repeats the combined "<number> <name>" — e.g. Street 1 "Innovation Blvd"
    # + House Number "500" duplicates Street 2 "500 Innovation Blvd". Plain
    # exact duplicates across slots are caught too.
    keyed = [
        (key, _is_street_line(st, record.house_number, idx))
        for idx, st in enumerate(streets)
        # House Number conventionally pairs with Street 1 only.
        if (key := _address_key(st, record.house_number if idx == 0 else None)) is not None
    ]
    if any(
        _same_address(a, b, either_is_street=a_street or b_street)
        for i, (a, a_street) in enumerate(keyed)
        for b, b_street in keyed[i + 1 :]
    ):
        found.add("G3-ADDR-012")

    # G3-ADDR-013 — two distinct real street addresses across street slots.
    #
    # Street 1 is tested folded, for the same reason -012 folds: with the number
    # in the House Number field, "COMMONWEALTH AVE" alone does not read as a
    # street at all, so a record holding two genuinely different addresses
    # reported neither.
    #
    # Distinctness is ``_street_signature`` — -012's own helper, called on the
    # RAW slot plus the house number exactly as -012 calls it. Two slots the
    # signature cannot tell apart are the same address (-012's business); only
    # slots it CAN tell apart are two addresses (this code's). Sharing the one
    # comparison is what keeps the pair mutually exclusive; comparing folded
    # text here instead would drift the moment a house number carried a letter
    # ("809-C" tokenises to an extra word the -012 signature does not have).
    street_lines = [
        (key, st)
        for idx, st in enumerate(streets)
        if _is_street_line(st, record.house_number, idx)
        and (key := _address_key(st, record.house_number if idx == 0 else None)) is not None
    ]
    if any(
        not _same_address(a, b, either_is_street=True) and not _near_same_street(sa, sb)
        for i, (a, sa) in enumerate(street_lines)
        for b, sb in street_lines[i + 1 :]
    ):
        found.add("G3-ADDR-013")

    # G3-ADDR-014 — a PO Box and a real street both present on the record.
    # ``_is_street_line`` reads Street 1 with its House Number field: SAP
    # stores "1400" / "BRUSH ROW RD", and tested without the number that line
    # was not a street, so 9 in 10 of these records reported nothing.
    if po_box_count >= 1 and any(
        _is_street_line(st, record.house_number, idx) for idx, st in enumerate(streets)
    ):
        found.add("G3-ADDR-014")

    # G3-CONTACT-007 — more than one contact in the Contact field.
    if has_multiple_contacts(record.contact):
        found.add("G3-CONTACT-007")

    # G3-CONTACT-010 — two or more distinct email addresses on the record,
    # wherever they sit. Email lands in the name and street slots as often as
    # in its own column (that misplacement is G1-CROSS-003's business, not
    # this rule's), so all three are read and the addresses pooled.
    #
    # Deliberately independent of G3-CONTACT-007: two people in one Contact
    # field and two addresses with nothing to choose between them are
    # different defects with different remedies, and a record can carry
    # either without the other. Distinctness is case-folded — SAP round-trips
    # upper-case one row and not the next, and one address in two spellings
    # is one address.
    emails = {
        match.lower()
        for value in [record.email, *_names(record), *_streets(record)]
        if value
        for match in _EMAIL_RE.findall(value)
    }
    if len(emails) >= 2:
        found.add("G3-CONTACT-010")
