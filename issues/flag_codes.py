"""Flag for Review and the enrichment flag codes as issue input (read by the API and the G6/G7 codes)."""

from __future__ import annotations

import re
from collections.abc import Iterable

from enrichment.output.confidence import LOW as _CONFIDENCE_LOW
from enrichment.output.confidence import ProvenanceGrammarError
from enrichment.output.confidence import parse as _parse_provenance

# Spreadsheet spellings of a true "Flag for Review" cell. Everything else —
# including a blank, "FALSE", "N", "0" — is false.
_TRUTHY = frozenset({"true", "yes", "y", "x", "1"})


def flag_for_review_is_set(value: object) -> bool:
    """Interpret a ``Flag for Review`` cell as a boolean.

    Accepts the real spellings an XLSX round-trip produces: a Python ``bool``
    from a checkbox cell, ``1``/``0`` from a numeric one, and the string forms
    openpyxl hands back for text cells.
    """
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return str(value).strip().lower() in _TRUTHY


#: Enrichment flag code -> Issue-Catalogue code.
#:
#: The pipeline's ``flag_codes`` vocabulary (``enrichment.output.flags.ALL_CODES``)
#: says what is in doubt and which column it concerns. The catalogue says what
#: a DATAshaper reviewer is being asked to DO. This is the join between them,
#: and it is many-to-one on purpose: three flags that all mean "no automated
#: path exists, a human must supply the value" are one queue, not three.
#:
#: Every code here is derived from enrichment OUTPUT — it is read off the
#: enriched file's ``Flag Codes`` column, never computed from record content —
#: so none of the three can fire on a raw input audit.
#:
#: Both entries this table once carried for flags the pipeline did not emit
#: as tokens — ``dept-via-contact`` and ``low-confidence-unchanged`` — are now
#: emitted, and the mapping did not have to change to accommodate either. The
#: first was reported under ``dept-via-lab`` with "the contact's own
#: affiliation" in the reason and has its own code; the second is derived from
#: the record's provenance by ``enrichment.output.flags.render`` rather than raised
#: by a tier. An audit of an enriched file still supplies
#: ``low-confidence-unchanged`` from the ``Name 1 / Name 2 Provenance``
#: columns when ``Flag Codes`` does not carry it (see
#: :func:`provenance_is_low`), because a file exported before that change has
#: the state in the provenance column and nowhere else.
#:
#: Four flag codes map to NOTHING, and each is a decision:
#:
#: * ``name3-not-demoted`` is already reported as ``G4-NAME-015`` from the
#:   record's own content, so raising it again from the flag would count one
#:   defect twice;
#: * ``registry-location-mismatch`` is advisory in the pipeline
#:   (``enrichment.output.flags.ADVISORY_CODES``) — a registered address differing
#:   from an operating site is ordinary and asks nobody for anything — and a
#:   code that put it in a reviewer's queue would contradict that;
#: * ``entity-superseded`` and ``source-conflict`` ask a business question,
#:   not a data-quality one. Which legal entity a customer record should point
#:   at after a merger, and which of two disagreeing registries is the
#:   identity of record, are decisions about contracts and open orders that no
#:   catalogue code carries the meaning for. They ship in ``Flag Codes`` with
#:   the successor named in the reason, and are deliberately not laundered
#:   into "confirm this value".
FLAG_CODE_ISSUES: dict[str, str] = {
    # Nothing the pipeline can do resolves these — a name column holding an
    # internal code, two email addresses both of which are the record's own,
    # two people in one Contact field, a record that states two places and
    # cannot say which one it is for. Each now names the code for the defect
    # itself rather than a shared "could not resolve" bucket: the group that
    # held that bucket was dissolved, and "which defect" is what a reviewer
    # needed from the code anyway.
    #
    # Three of the four have a content detector as well, so the same defect
    # can arrive by two routes on one record. `detect_issues` accumulates
    # into a set, so it is reported once.
    "opaque-code": "G1-NAME-013",
    "multiple-contacts": "G3-CONTACT-007",
    "email-conflict": "G3-CONTACT-010",
    "name-states-another-site": "G3-NAME-006",
    # A value was written; nothing independent backs it. `relocated-unverified`
    # belongs here for the same reason as the rest: preprocessing MOVED the
    # value into the slot it ships in, which is a write, and no registry, page
    # or model vouched for the placement.
    "domain-unverified": "G6-CONFIRM-001",
    "unverified-inference": "G6-CONFIRM-001",
    "dept-via-lab": "G6-CONFIRM-001",
    "dept-via-contact": "G6-CONFIRM-001",
    "relocated-unverified": "G6-CONFIRM-001",
    # A name that does not fit the block it has to ship in. Both routes to
    # G4-NAME-015 are real and they test different things:
    #
    #   content — the combined name block is longer than the SAP 140-char
    #             limit, measured on the record as it stands;
    #   flag    — UC 0 repacked the name block and had to DROP what would not
    #             fit, or preprocessing found every slot already full. That is
    #             the post-repack block, which no raw-side rule can see.
    #
    # Two paths to one defect, and `detect_issues` accumulates into a set, so
    # a record that trips both reports the code once. (`overflow` has a second
    # raise site — a value split across adjacent slots, scoped to that pair.
    # One token maps to one code, and the code it maps to is the one the
    # token is named for.)
    "overflow": "G4-NAME-015",
    # The pipeline could not establish the value at all.
    "low-confidence-unchanged": "G7-UNCHANGED-001",
    "no-match": "G7-UNCHANGED-001",
    "person-unresolved": "G7-UNCHANGED-001",
}


#: The flag codes that deliberately map to no catalogue code. Declared rather
#: than left implicit so the pairing is a decision a test can hold the
#: vocabulary to: a code added to ``enrichment.output.flags.ALL_CODES`` is either
#: mapped above or named here, and never silently neither. The reasons are in
#: the comment on :data:`FLAG_CODE_ISSUES`.
UNMAPPED_FLAG_CODES: frozenset[str] = frozenset(
    {
        "name3-not-demoted",
        "registry-location-mismatch",
        "entity-superseded",
        "source-conflict",
    }
)


# `Flag Codes` ships as a semicolon-joined string in XLSX and as a list in
# JSON; a comma-joined cell is what a hand-edited sheet produces. All three
# split the same way.
_FLAG_CODE_SPLIT_RE = re.compile(r"[;,]")


def split_flag_codes(value: object) -> list[str]:
    """The enrichment flag codes in a ``Flag Codes`` cell, in order.

    The counterpart of :func:`flag_for_review_is_set` for the other column the
    enriched file carries: accepts the joined string an XLSX round-trip
    produces and the list a JSON payload does, and drops blanks. Unknown
    tokens come back unchanged — :data:`FLAG_CODE_ISSUES` decides what maps,
    and a vocabulary this module has not been taught about must not be
    silently reshaped here.
    """
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        parts: Iterable[str] = [str(v) for v in value]
    else:
        parts = _FLAG_CODE_SPLIT_RE.split(str(value))
    return [part.strip() for part in parts if part and part.strip()]


def provenance_is_low(value: object) -> bool:
    """Whether a provenance scalar reads ``low`` confidence.

    ``low-confidence-unchanged`` says "left exactly as supplied — the
    canonical form could not be established", which is what ``input:low`` on
    the field says, and the pipeline derives the one from the other. The token
    is in ``Flag Codes`` again, so an audit of a current export finds it
    there; this reads the state where it lives instead, which is what an
    export taken while the token was withdrawn carries and the only thing a
    file without a ``Flag Codes`` column at all can offer.

    Parsed through the provenance grammar rather than by string prefix:
    ``web:acme.com:low`` contains two colons and a naive split puts the domain
    in the confidence slot. A cell that is not provenance at all is not low —
    an audit reports what it can read and never guesses.
    """
    text = str(value or "").strip()
    if not text:
        return False
    try:
        return _parse_provenance(text)[1] == _CONFIDENCE_LOW
    except ProvenanceGrammarError:
        return False


def _detect_enrichment_flags(
    found: set[str],
    flag_codes: Iterable[str] | None,
) -> None:
    """The catalogue codes reachable from the pipeline's own review flags.

    Six of them, through :data:`FLAG_CODE_ISSUES`. Three — ``G3-NAME-006``,
    ``G6-CONFIRM-001``, ``G7-UNCHANGED-001`` — cannot be computed from record
    content at all and arrive only here; the other three (``G1-NAME-013``,
    ``G3-CONTACT-007``, ``G3-CONTACT-010``) have a content detector as well
    and this is a second route to the same defect. ``found`` is a set, so a
    record reached both ways carries the code once.

    ``flag_codes`` is ``None`` for a raw audit (the file has no such column)
    and nothing can be raised from here on one.

    A flag this table does not map raises nothing. The pipeline's vocabulary
    is larger than the reviewer-facing catalogue — ``overflow`` and
    ``name3-not-demoted`` are already reported as ``G4-NAME-015`` from the
    record's own content, and reporting them twice from two directions would
    double-count the same defect.
    """
    for code in flag_codes or ():
        issue = FLAG_CODE_ISSUES.get(code.strip().lower())
        if issue:
            found.add(issue)
