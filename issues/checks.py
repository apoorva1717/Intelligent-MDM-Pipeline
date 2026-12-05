"""Predicates and patterns shared by the issue detectors."""

from __future__ import annotations

import difflib
import logging
import re
from collections.abc import Callable, Iterable
from functools import lru_cache

from pydantic import AliasChoices

from api.models.enrichment import EnrichmentRecord
from enrichment.address.cross_field import _looks_like_street
from enrichment.address.extractors import _PO_BOX_RE, _SUITE_PATTERNS, _is_identifier_like
from enrichment.address.locality import _REGION_SPELLINGS, split_site_suffix
from enrichment.address.street_patterns import _STREET_TYPE_WORD_RE, _has_street_type
from enrichment.names.name_slots import ADJACENT_RECORD_NAME_PAIRS, RECORD_NAME_FIELDS
from enrichment.names.rules.address_in_name import _norm_street_key
from enrichment.names.rules.care_of import _has_legal_suffix
from enrichment.names.rules.common import _CO_ATTN_MARKER, _STATE_ZIP_RE, _extract_addresses
from enrichment.names.rules.emails import _EMAIL_RE
from enrichment.names.rules.opaque_codes import _PHONE_RE, _URL_RE
from enrichment.names.text_utils import is_blank

logger = logging.getLogger(__name__)

# SAP name-field length limit (the whole name block combined).
_SAP_NAME_LIMIT = 140


# Required-field rules (G2-VAL family): EnrichmentRecord field -> issue code.
# These are gated on column presence (see ``detect_issues``): a "missing"
# rule fires only when the column exists in the file but is blank. When the
# column is absent from the file entirely, the rule is skipped — otherwise an
# enriched export that simply doesn't carry a column (e.g. Postal Code) would
# be reported as "missing" it.
#
# The third element is an optional *predicate* on the record: the rule fires
# only when it returns True. **No entry currently carries one**, and the
# mechanism is kept only as the place to put a genuine per-code condition if
# the catalogue ever states one.
#
# G2-VAL-004 used to carry ``lambda r: _is_us(r)``, on the stated grounds that
# "Catalogue v2 gates Region Missing on US records only". That sentence appears
# nowhere except the comment that asserted it and the measurement script that
# copied it — no catalogue extract, no Notion row, no README table states it.
# What the traceability record does state is the opposite: 03_ALGORITHMS.md
# §"G2-VAL-004 | G2 | ``region`` blank (column-gated)" documents this table as
# plain ``(field, code)`` pairs and the loop as unconditional. The predicate and
# the three tests pinning it landed in a single commit (8d5f5f9), so the tests
# were a restatement of the change rather than independent evidence for it.
#
# Its effect was total: every record with a blank Region in the demo corpus is
# German, so the code could not fire on any file anybody actually ran, and a
# mandatory DS-origin rule sat permanently dark while reading as clean. That is
# the defect — a rule silently conditioned out of existence is indistinguishable
# from a rule with nothing to report. If Region really is optional outside the
# US, that belongs in the catalogue first and comes back here as a documented
# condition with a source.
_REQUIRED_FIELD_CODES: list[tuple[str, str, Callable[[EnrichmentRecord], bool] | None]] = [
    ("name_1", "G2-VAL-001", None),
    ("postal_code", "G2-VAL-002", None),
    ("region", "G2-VAL-004", None),
    ("search_term_1", "G2-VAL-007", None),
    ("country_region_key", "G2-VAL-008", None),
]


def _input_aliases(field_name: str) -> list[str]:
    """Every header spelling that routes onto *field_name* on EnrichmentRecord.

    Mirrors ``services.enrichment_service.input_alias_to_field`` without importing it — that
    module imports this one, so the dependency only runs one way.
    """
    field = EnrichmentRecord.model_fields.get(field_name)
    if field is None:
        return []
    alias = field.validation_alias
    if isinstance(alias, AliasChoices):
        names = [str(c) for c in alias.choices]
    elif isinstance(alias, str):
        names = [alias]
    else:
        names = []
    names.append(field_name)  # populate_by_name is enabled on the model
    return names


def _validate_required_field_mapping() -> list[str]:
    """Warn about any required-field rule whose column can never be seen.

    ``detect_issues`` gates the G2-VAL-* rules on ``present_fields``, which is
    built by matching the file's headers against EnrichmentRecord's input
    aliases. That gate is silent by construction: a rule keyed on a field the
    model does not declare — or declares with no header alias — is skipped on
    every record and every file, and looks exactly like a clean run. A rule
    that never fires because its column was never mapped is worse than one that
    errors, so the mismatch is reported at import rather than discovered by
    diffing a detector run against a hand-built key.

    Returns the problem descriptions (also emitted through ``logger.warning``)
    so a test can assert the table is intact.
    """
    problems: list[str] = []
    for field_name, code, _condition in _REQUIRED_FIELD_CODES:
        if field_name not in EnrichmentRecord.model_fields:
            problems.append(
                f"{code}: '{field_name}' is not a field on EnrichmentRecord — "
                f"the rule can never fire",
            )
        elif not _input_aliases(field_name):
            problems.append(
                f"{code}: field '{field_name}' carries no input alias — no "
                f"column header can map onto it, so the rule can never fire",
            )
    for problem in problems:
        logger.warning("Required-field rule has no column mapping — %s", problem)
    return problems


_REQUIRED_FIELD_MAPPING_PROBLEMS = _validate_required_field_mapping()


# Continuation connectors that suggest one name has been split across two
# adjacent slots. One list, read by both arms of
# ``_overflow_slots`` — a connector that opens a tail is the same connector
# that dangles off a head, and two lists would drift.
#
# Word connectors keep their ``\b`` so "Andover" is not read as "and". The
# symbols must NOT have one: ``&\b`` requires a word character immediately
# after the ampersand, so "& Materials Science" — the normal spacing — never
# matched and the branch was dead for every real value.
_NAME_CONNECTOR_WORDS: tuple[str, ...] = (
    "and",
    "of",
    "for",
    "the",
    "de",
    "der",
    "und",
    "et",
)


_NAME_CONNECTOR_SYMBOLS: tuple[str, ...] = ("&", "-")


_CONNECTOR_WORD_ALT = "|".join(_NAME_CONNECTOR_WORDS)


_CONNECTOR_SYMBOL_ALT = "|".join(re.escape(c) for c in _NAME_CONNECTOR_SYMBOLS)


# The TAIL arm: the lower slot opens on a connector, or on a lowercase word.
# Deliberately case-SENSITIVE — the ``[a-z]`` branch is a case test and
# ``re.IGNORECASE`` would make it match every value.
_NAME_CONTINUATION_RE = re.compile(
    rf"^\s*(?:{_CONNECTOR_WORD_ALT})\b"
    rf"|^\s*(?:{_CONNECTOR_SYMBOL_ALT})"
    rf"|^\s*[a-z]",
)


# The HEAD arm: the upper slot ends on a dangling connector. Case-insensitive,
# because SAP name blocks are routinely upper-cased ("… EMERGENCY ROOM AND").
_NAME_HEAD_CONNECTOR_RE = re.compile(
    rf"(?:\b(?:{_CONNECTOR_WORD_ALT})\b|(?:{_CONNECTOR_SYMBOL_ALT}))\s*$",
    re.IGNORECASE,
)


def _ends_on_connector(value: str) -> bool:
    """True when *value* trails off on a connector and is therefore unfinished.

    Trailing whitespace and one trailing period are dropped first: "College of."
    is the same dangling head as "College of".
    """
    text = value.rstrip()
    if text.endswith("."):
        text = text[:-1].rstrip()
    return bool(_NAME_HEAD_CONNECTOR_RE.search(text))


# The COMMA form of the site qualifier: "Bruker BioSpin, Billerica, MA".
# ``locality._SITE_SUFFIX_RE`` covers the spaced-dash form only, and widening it
# would change what preprocessing STRIPS off a name — a pipeline change. This is
# detection-only, so the shape lives here; the region vocabulary does not, and
# is locality's own ``_REGION_SPELLINGS``.
#
# TWO commas are required, which is what makes the extra evidence
# ``split_site_suffix`` demands unnecessary here. Its one-separator form has to
# rule out "Jones, PA" — a professional association, not Pennsylvania — by
# checking the place against the record's own city/region. Both "Jones, PA" and
# "University of California, San Diego" carry a single comma and never reach the
# region test at all.
_SITE_SUFFIX_COMMA_RE = re.compile(
    r"^.+?,\s*"
    r"(?P<city>[A-Za-z][A-Za-z.'’-]*(?:\s+[A-Za-z][A-Za-z.'’-]*)*)"
    r"\s*,\s*(?P<region>[A-Za-z][A-Za-z ]*?)\s*\.?$",
)


def _has_site_qualifier(value: str | None) -> bool:
    """True when *value* ends in a place the address block should be carrying.

    Three shapes, none of which ``_extract_addresses`` recognises because none
    is a street: the dash form the pipeline already strips ("- La Jolla, CA"),
    its comma form ("Bruker BioSpin, Billerica, MA"), and a bare state+zip tail
    ("San Jose CA 95134").

    A place with no state code is not one of them: "University of California,
    San Diego" is the university's name.
    """
    if not value:
        return False
    text = value.strip()
    if split_site_suffix(text):
        return True
    m = _SITE_SUFFIX_COMMA_RE.match(text)
    if m and m.group("region").strip(" .").lower() in _REGION_SPELLINGS:
        return True
    return bool(_STATE_ZIP_RE.search(text))


# The c/o | ATTN marker ANYWHERE in the field, not only at its start.
#
# ``_CO_ATTN_PREFIX_RE`` is the same marker anchored with ``^\s*``, and the
# anchor is why "Accounts Payable - ATTN: Christina Boske" reported nothing —
# UC 7 Pattern A finds that clause mid-field (preprocess.py:2159-2168) and
# routes the contact out of it, so the detector was silent about a value the
# pipeline acts on.
#
# The marker STRING is ``preprocess._CO_ATTN_MARKER`` — one definition, shared,
# no second vocabulary. Its ``\b`` on both sides is load-bearing and is why
# this can be unanchored at all: unbounded, ``att?n+`` matches the "ATN" inside
# "BOATNER RD" and the "ATTN" inside "CATTNER Blvd".
_CO_ATTN_ANYWHERE_RE = re.compile(_CO_ATTN_MARKER, re.IGNORECASE)


def _is_contact_content(value: str | None) -> bool:
    """True when *value* is contact information rather than name content.

    Exactly the predicate G1-CROSS-003 reports on, factored out so the two
    rules cannot answer the question differently: the four patterns are
    ``enrichment.names.preprocess``'s, already imported here for that rule, and this
    is the only place they are combined.
    """
    if not value:
        return False
    return bool(
        _EMAIL_RE.search(value)
        or _PHONE_RE.search(value)
        or _URL_RE.search(value)
        or _CO_ATTN_ANYWHERE_RE.search(value)
    )


def _continuation_slots(slots: Iterable[str] | None) -> frozenset[str]:
    """Record-field names of the slots *slots* names, in either spelling.

    The pipeline talks about name slots as ``name2`` (that is what a flag
    scope and ``_slot_origin`` are keyed on); an ``EnrichmentRecord`` field is
    ``name_2``. A caller holding one and calling a detector that reads the
    other should not have to know which side of that line it is on, so both
    are accepted and normalised here rather than at each of the four call
    sites below.
    """
    out = set()
    for slot in slots or ():
        text = str(slot).strip()
        if text in RECORD_NAME_FIELDS:
            out.add(text)
        elif text.replace("name", "name_", 1) in RECORD_NAME_FIELDS:
            out.add(text.replace("name", "name_", 1))
    return frozenset(out)


def _overflow_slots(record: EnrichmentRecord) -> set[str]:
    """Record-field names of every name slot that is one half of a split value.

    Both slots must be populated, and then EITHER end of the seam can betray
    the split:

    *tail arm* — the lower slot opens on a connector or a lowercase word, and
    the upper carries no legal suffix that would have closed the entity.

    *head arm* — the upper slot trails off on a connector ("Dept of Chemical
    Engineering &"). This one needs no legal-suffix guard: a value ending on a
    dangling connector is unfinished by construction, and a suffix earlier in
    the string does not close it ("Acme Corp &" / "Sons" is still one name).

    The head arm exists because it is the shape the data actually has. The tail
    arm alone reads only the lower slot, so a head that ends mid-phrase went
    unreported whenever its continuation happened to start with a capital —
    "Dept of Chemical Engineering &" / "Materials Science" scored nothing.

    BOTH members of a qualifying pair are returned, because neither half is a
    whole name: the head is a value with its tail cut off and the tail is a
    fragment. Callers that judge the *form* of a slot's contents (G5) have
    nothing meaningful to say about either one, and skip both.

    Pure: reads the record and returns a set.
    """
    slots: set[str] = set()
    for upper, lower in ADJACENT_RECORD_NAME_PAIRS:
        upper_val = getattr(record, upper, None)
        lower_val = getattr(record, lower, None)
        if is_blank(upper_val) or is_blank(lower_val):
            continue
        # A tail that is contact information is not a continuation of the name
        # above it. "accountspayable@calstatela.edu" opens lowercase and so
        # satisfied the ``[a-z]`` branch, but an email is not the second half
        # of an organisation name — it is contact content in a name field,
        # which is G1-CROSS-003 and is already reported there. The head arm is
        # unaffected: if the upper slot trails off on a connector, the pair is
        # a split value regardless of what landed in the slot below.
        tail_arm = (
            not _has_legal_suffix(upper_val or "")
            and not _is_contact_content(lower_val)
            and _NAME_CONTINUATION_RE.search(lower_val or "")
        )
        head_arm = _ends_on_connector(upper_val or "")
        if tail_arm or head_arm:
            slots.add(upper)
            slots.add(lower)
    return slots


# Common abbreviation tokens marking a non-canonical org / unit name
# (heuristic for G5). Anchored on word boundaries to avoid matching inside
# longer words ("Univ" not inside "University", "Hosp" not inside "Hospital",
# "Inc" not inside "Incorporated" — in every case the expanded spelling is the
# official form the rule is asking for, so it must not match).
#
# Abbreviated legal suffixes (Corp, Inc, Ltd) are in the set and STAY in it,
# but they no longer report on their own. They were absent once, while "Co"
# was present, so "Smith Co." fired the rule and "Smith Corp." did not — an
# inconsistency rather than a decision. Adding them ended that inconsistency
# in the wrong direction: it made the rule fire on the legal form itself,
# which is not what G5 asks. "Pfizer Inc." is Pfizer's registered name; there
# is no expanded spelling for the detector to prefer.
#
# The consequence was worst exactly where the pipeline works. Across the six
# stratum workbooks the code raised on 107 enriched rows, and 75 of those — 70%
# — were legal-suffix form: GLEIF having written the registered name, scored by
# the detector as LESS canonical than the abbreviated input it replaced. All
# thirteen S2 rows that raised on the enriched side but not on the input side
# were of that shape, and all thirteen clear.
#
# The split named here as pending is therefore taken, and taken as a guard on
# the MATCH rather than a removal from the set: see ``_LEGAL_SUFFIX_TOKENS``
# and the trailing-run walk in ``_is_non_canonical_name``. A trailing suffix
# is exempt; the same letters mid-name are not, because there the word is not
# the entity's legal form. Nothing else in the lexicon changed, and no new
# code was introduced — a row whose only defect was the suffix simply stops
# raising.
#
# The clipped organisational words (Hosp, Grp, Fla, Uni) each have a witness in
# the demo corpus: "BRIGHAM & WOMENS HOSP" (40000014), "Cardinal Research GRP"
# (41000008), "MAYO CLINIC FLA" (40000008), "UNI STUTTGART" (42000001).
#
# The lexicon is a set, not a hand-written alternation, because no two slots
# read quite the same one: ``Dept``, ``Div`` and ``Inst`` are accepted SAP forms
# for a *unit* name, so "Dept of Chemistry" in Name 2 is already official and
# must not raise G5-NAME-002, while Name 1 accepts only ``Inst``. The set below
# is the union neither slot uses directly — see ``_NONCANON_TOKENS_ORG`` and
# ``_NONCANON_TOKENS_UNIT``. One tokeniser serves both: the regex is derived
# from whichever set is passed, so case-insensitivity and the optional trailing
# period ("Dept", "dept", "Dept.") are defined in exactly one place.
_NONCANON_TOKENS = frozenset(
    {
        "univ",
        "uni",
        "dept",
        "dep",
        "div",
        "inst",
        "natl",
        "nat'l",
        "intl",
        # "labs" removed 2026-12-03: the enrichment never expands it, and a
        # stand-alone "Labs" is usually part of the organisation's own name.
        # "lab" removed the same day: an accepted form, in every slot.
        "int'l",
        "assoc",
        "assn",
        "ctr",
        "tech",
        "sch",
        "mgmt",
        "engrg",
        "eng",
        "sci",
        "med",
        "svcs",
        "svc",
        "co",
        "corp",
        "inc",
        "ltd",
        "mfg",
        "hosp",
        "grp",
        "fla",
        # Forms the enrichment's own table (``text_utils._ABBREV_MAP``) expands and
        # this lexicon did not list: a name the pipeline rewrites is by definition
        # not in its standard form.
        "chem",
        "biol",
        "phys",
        "org",
    }
)


# Accepted forms, per slot. Each set is removed from the lexicon its slot is
# matched against and from nothing else — "Dep" stays in both, because it is a
# clipping of "Dept" and not a form SAP writes, and the word-boundary anchor
# keeps it from matching inside "Dept" anyway.
#
# The two sets differ because the slots mean different things. A unit name is
# officially written "Dept of Chemistry", "Div of Cardiology" or "Inst for
# Advanced Study", so all three are exempt below Name 1. An organisation name
# takes only "Inst" — "Inst" heads an organisation in its own right ("Inst of
# Technology"), while "Dept" and "Div" name a part of one and remain
# abbreviations of "Department" / "Division" when they sit in Name 1.
_UNIT_EXEMPT_TOKENS = frozenset({"dept", "div", "inst"})


_ORG_EXEMPT_TOKENS = frozenset({"inst"})


_NONCANON_TOKENS_UNIT = _NONCANON_TOKENS - _UNIT_EXEMPT_TOKENS


_NONCANON_TOKENS_ORG = _NONCANON_TOKENS - _ORG_EXEMPT_TOKENS


# The legal-entity suffixes among the tokens above. Exempt when they TRAIL the
# name and only then — "Pfizer Inc." is a legal form, while the "Inc" in
# "Value Plastics Inc dba Nordson Medical" is a word in the middle of a name
# and reports as before. Position is the entire distinction, which is why this
# is a guard on the match and not a removal from the set: the letters are
# identical in both cases, so a set cannot tell them apart.
_LEGAL_SUFFIX_TOKENS = frozenset({"co", "corp", "inc", "ltd"})


# The punctuated legal forms. None of these ever reached the token arm — they
# are single letters, so only ``_DOTTED_ACRONYM_RE`` sees them, and that arm
# does not read a token set at all. That was the sharpest edge of the old
# behaviour: "Acme LLC" never raised and "Acme L.L.C." always did, for the
# same company, decided by punctuation. Bare "LLC", "GmbH", "AG" and "PLC" are
# absent from the lexicon entirely and need no entry here; only the dotted
# spellings do.
_LEGAL_DOTTED_FORMS = frozenset(
    {
        "SA",
        "SAS",
        "SPA",
        "LLC",
        "LLP",
        "LP",
        "BV",
        "NV",
        "AG",
        "CA",
        "PC",
        "PLC",
    }
)


@lru_cache(maxsize=None)
def _abbrev_token_re(tokens: frozenset[str]) -> re.Pattern[str]:
    """The abbreviation-token regex over *tokens*, built once per set."""
    alternation = "|".join(re.escape(t) for t in sorted(tokens))
    return re.compile(rf"\b(?:{alternation})\b\.?", re.IGNORECASE)


# The full-set regex. No slot is matched against it any more — Name 1 reads
# ``_NONCANON_TOKENS_ORG`` and Name 2-5 ``_NONCANON_TOKENS_UNIT`` — but it is
# kept named because the rule bodies in ``docs/15_ISSUES_DOSSIER.md`` refer to
# it and it is the union the two slot sets are derived from. Callers go through
# ``_is_non_canonical_name``, which picks the set for the slot.
_ABBREV_TOKEN_RE = _abbrev_token_re(_NONCANON_TOKENS)


# A dotted acronym — two or more single letters separated by periods, with or
# without a trailing one ("U.C.L.A", "U.S.A."). The token regex above cannot
# express this: every letter is its own token, so there is no multi-character
# word for ``\b...\b`` to anchor on. Single letters are required throughout,
# which is what keeps "St. Louis" and "Ave. B" out of it.
_DOTTED_ACRONYM_RE = re.compile(r"\b[A-Za-z](?:\.[A-Za-z]){1,}\.?(?![A-Za-z])")


# What may sit between two suffixes in the trailing run, and after the last of
# them: whitespace and the punctuation a name block ends on. "Merck & Co.,
# Inc." is TWO trailing suffixes separated by a comma, not one suffix behind
# one word — and it is GLEIF's registered form for that customer, so a walk
# that absorbed only the last match would leave "Co." reporting on the very
# row this exemption exists for.
_TRAILING_FILLER = re.compile(r"[\s.,;:)\]]*")


def _is_legal_suffix_match(text: str) -> bool:
    """True when a matched span is a legal-entity suffix in either spelling —
    the token form ("Inc", "Corp.") or the dotted form ("L.L.C.", "C.A.")."""
    bare = text.rstrip(".").strip()
    return (
        bare.lower() in _LEGAL_SUFFIX_TOKENS or bare.replace(".", "").upper() in _LEGAL_DOTTED_FORMS
    )


def _abbrev_spans(
    value: str,
    tokens: frozenset[str],
) -> list[tuple[int, int, str]]:
    """Every mark of a non-official form in *value*, both arms, in position
    order. The two arms are collected together because the trailing-suffix
    walk has to see them interleaved: "Infineum USA L.P." ends on a dotted
    form and "Merck & Co., Inc." on a token one, and a name can end on a run
    that mixes the two.
    """
    spans = [(m.start(), m.end(), m.group(0)) for m in _abbrev_token_re(tokens).finditer(value)]
    spans += [(m.start(), m.end(), m.group(0)) for m in _DOTTED_ACRONYM_RE.finditer(value)]
    return sorted(spans)


def _is_non_canonical_name(
    value: str | None,
    tokens: frozenset[str] = _NONCANON_TOKENS,
) -> bool:
    """True when *value* carries a mark of a non-official name form: an
    abbreviation token from *tokens* or a dotted acronym.

    The dotted-acronym check does not vary with *tokens*: "U.C.L.A" is no more
    an official unit name than it is an official organisation name.

    A legal-entity suffix in the name's trailing run is not such a mark and is
    discarded — see ``_LEGAL_SUFFIX_TOKENS``. Both arms carry the exemption,
    which is the point: the old behaviour let punctuation decide, raising on
    "Acme L.L.C." and not on "Acme LLC".
    """
    if not value:
        return False
    spans = _abbrev_spans(value, tokens)
    if not spans:
        return False
    # Walk in from the end, absorbing legal-suffix matches separated only by
    # filler, and stop at the first span that is not one. Everything from
    # ``cut`` onwards is the trailing legal-form run; a match that starts
    # before it is a mark of a non-official name and still reports. On
    # "E.R. Squibb & Sons, L.L.C." the walk absorbs L.L.C., meets " Squibb &
    # Sons, " and stops, so E.R. — a dotted acronym in the trade name —
    # reports exactly as it did before.
    cut = len(value)
    for start, end, text in reversed(spans):
        if end > cut or not _TRAILING_FILLER.fullmatch(value, end, cut):
            break
        if not _is_legal_suffix_match(text):
            break
        cut = start
    return any(start < cut for start, _, _ in spans)


# Company/organisation words that, when sitting in a Street field with no
# street-type word, signal an org name in the address (heuristic for
# G1-CROSS-002, broader than the pipeline's narrow _ORG_KEYWORD_RE).
_ORG_IN_STREET_RE = re.compile(
    r"\b(?:University|Universit[äa]t|Institute|Institut|College|Faculty|"
    r"School|Hospital|Clinic|Corp(?:oration)?|Inc|Incorporated|LLC|Ltd|"
    r"Limited|Company|GmbH|Technolog(?:y|ies)|Systems|Solutions|"
    r"Laborator(?:y|ies)|Labs|Industries|Sciences|Instruments|"
    r"Pharmaceuticals?|Pharma)\b",
    re.IGNORECASE,
)


# Site-access sub-locations that ``_SUITE_PATTERNS`` does not carry, because the
# pipeline routes them by a different mechanism: a trailing "GATE C" is moved to
# the next street slot by ``_split_location_qualifier`` and a leading "Gate C" is
# pulled into ``unloading_point`` by ``_extract_logistics``, so neither needs an
# entry in the suite/building/floor/room/unit extraction table. For G1-ADDR-003
# ("Sub-location Embedded in Street") the routing is beside the point — the
# marker is sitting in a Street field either way, which is exactly what the code
# reports. Detection-only, therefore: extending ``_SUITE_PATTERNS`` itself would
# change what the enrichment pipeline extracts and into which SAP column.
#
# The vocabulary is the set with a witness in the corpus, not a generic list:
#
#   Gate  — 40000008 "4500 SAN PABLO RD S GATE C"
#   Wing  — 41000007 "2200 LAKE BLVD STE 300 BLDG 4 WING C RM 412A MS K-12"
#
# Dock / Bay / Annex / Block / Entrance were considered and left out: no record
# in the corpus carries one, so adding them would be speculation with a false
# positive cost and no demonstrated recall gain. Mail Stop / MS needs nothing —
# ``_MAIL_STOP_RE`` already matches all three of its occurrences (40000007,
# 40000015, 41000007).
#
# The value must be identifier-like (``_is_identifier_like``: a digit, or one
# to two characters) for the same reason the extractor demands it — it is what
# keeps a street *name* containing the word ("Golden Gate Ave") from reading as
# a sub-location.
_DETECTION_ONLY_SUBLOCATION_RE = re.compile(
    r"\b(?:Gate|Wing)\s+(\w[\w\-]*)\b",
    re.IGNORECASE,
)


def _has_detection_only_sublocation(value: str) -> bool:
    """True when *value* carries a site-access sub-location marker with an
    identifier-like value attached."""
    return any(
        _is_identifier_like(m.group(1).strip())
        for m in _DETECTION_ONLY_SUBLOCATION_RE.finditer(value)
    )


# Mail-stop / mail-code markers, for G1-ADDR-006.
#
# The pipeline's ``_extract_mail_code`` recognises only three shapes, and none
# of them is the form the corpus actually carries:
#
#   ``_MAIL_CODE_EXPLICIT_RE``  the literal words "Mail Code" — but the records
#                               say "MS" or "Mail Stop", never "Mail Code".
#   ``_MAIL_CODE_COMPLEX_RE``   ``[A-Z]\d-\d{4}`` ("K2-1234") — "MS-4" is two
#                               letters and one digit, "K-12" is two digits.
#   ``_MAIL_CODE_BARE_RE``      ``[A-Z]{2,4}\d{1,4}`` with the digits welded to
#                               the letters ("RD45") — every corpus value has a
#                               hyphen or a space in between.
#
# So "500 TECH DR STE 210 **MS-4**", "2301 Erwin Rd **Mail Stop 100**" and
# "… RM 412A **MS K-12**" all read as carrying no mail code at all.
#
# Detection-only, and deliberately not folded into ``_extract_mail_code``: that
# function decides which SAP *column* a value lands in, and these values are
# already routed — ``_MAIL_STOP_RE`` sends them to Mail Stop. Teaching the mail
# *code* extractor to swallow them would move them into the Mail Code column
# and empty Mail Stop. Which column they belong in is settled and correct; the
# only thing missing was the report that the value is sitting in a Street field,
# which is all G1-ADDR-006 says.
#
# A bare "MS" with no value never fires — the marker alone is the postal
# abbreviation for Mississippi. Two further guards apply to that spelling only,
# since it is the one that collides with ordinary text:
#
#   * a five-digit value is a ZIP, so "Jackson MS 39201" is a state and a
#     postal code, not a mail stop;
#   * the value must be identifier-like (``_is_identifier_like`` — a digit, or
#     one to two characters), which is what separates the mail stop in
#     "MS K-12" from the honorific in "Ms Johnson Way".
#
# The spelled-out markers carry neither ambiguity and are not restricted: if a
# line says "Mail Stop", the value after it is a mail stop.
_MAIL_CODE_MARKER_RE = re.compile(
    r"\b(?P<marker>Mail\s*Stop|Mailstop|Mail\s*Code|M\s*[./]\s*S|MS)\b\.?"
    r"\s*[:#\-]?\s*(?P<value>[A-Za-z0-9][\w\-]*)\b",
    re.IGNORECASE,
)


def _sublocation_values(value: str) -> set[str]:
    """Upper-cased values that a sub-location marker in *value* claims.

    "Rm. EC2614" -> ``{"EC2614"}``. Reuses ``_SUITE_PATTERNS`` — the pipeline's
    own marker table, already imported here for G1-ADDR-003 — so a marker
    recognised there is recognised here, with no second vocabulary to drift.
    """
    claimed: set[str] = set()
    for pattern, _target in _SUITE_PATTERNS:
        for m in pattern.finditer(value):
            if m.lastindex:
                claimed.add(m.group(1).strip().upper())
    return claimed


def _has_mail_code(value: str) -> bool:
    """True when *value* carries a mail-stop / mail-code marker **with a value
    attached**."""
    for m in _MAIL_CODE_MARKER_RE.finditer(value):
        marker = re.sub(r"[^a-z]", "", m.group("marker").lower())
        value = m.group("value")
        if marker == "ms" and (re.fullmatch(r"\d{5}", value) or not _is_identifier_like(value)):
            continue
        return True
    return False


# Postal-code format checks keyed by ISO country.
#
# **Coverage is US, CA and DE — and nothing else.** G4-ADDR-026 fires only for a
# country in this table, so a postal code on a record from any other country is
# not "valid", it is *unchecked*: a French, British or Japanese record can carry
# any string at all in Postal Code and this rule will stay silent. Read a clean
# G4-ADDR-026 count as "no defect found in three countries", never as "the
# postal codes are good". Adding a country here is what converts its rows from
# unchecked to checked.
_POSTAL_FORMATS: dict[str, re.Pattern[str]] = {
    "US": re.compile(r"^\d{5}(?:-\d{4})?$"),
    "CA": re.compile(r"^[A-Za-z]\d[A-Za-z] ?\d[A-Za-z]\d$"),
    # Exactly five digits — no separator, no country prefix. The "D-70174"
    # form still in circulation is pre-1993 and not the SAP-canonical value,
    # so it is reported rather than accepted.
    "DE": re.compile(r"^\d{5}$"),
}


def _names(record: EnrichmentRecord) -> list[str | None]:
    return [getattr(record, f, None) for f in RECORD_NAME_FIELDS]


def _streets(record: EnrichmentRecord) -> list[str | None]:
    return [
        record.street_1,
        record.street_2,
        record.street_3,
        record.street_4,
        record.street_5,
    ]


def _norm(value: str | None) -> str:
    """Case/whitespace-folded value for equality comparison."""
    return re.sub(r"\s+", " ", value.strip().lower()) if value else ""


def _fold_house_number(street: str | None, house_number: str | None) -> str | None:
    """Street 1 with its House Number put back in front of it.

    SAP splits "140 Commonwealth Ave" into House Number "140" and Street 1
    "COMMONWEALTH AVE". Any rule that asks "is this a street?" has to see the
    number, because ``_looks_like_street`` requires one — so read from this,
    not from the raw slot.

    The condition is ``_street_signature``'s: fold only when the line carries
    no digit of its own. A line that already has a number is complete, and
    prepending to it would invent an address neither field states. Streets 2-5
    are never folded — SAP has no house-number field for them.
    """
    if not street or not street.strip():
        return street
    if re.search(r"\d", street):
        return street
    hn = (house_number or "").strip()
    return f"{hn} {street.strip()}" if hn else street


def _street_signature(
    value: str | None,
    house_number: str | None = None,
) -> tuple[frozenset[str], tuple[str, ...]] | None:
    """An order- and case-independent (numbers, words) signature for a street
    line, used to spot the same address repeated across slots.

    The dedicated House Number is folded in when the line carries no inline
    number, so "Innovation Blvd" + House Number "500" produces the same
    signature as a sibling slot "500 Innovation Blvd". Returns None for a
    blank line.
    """
    if not value or not value.strip():
        return None
    # ``_norm_street_key`` is the pipeline's own comparison key (UC 9's dedupe
    # reads the same one): lowercased, punctuation dropped, street-type and
    # directional words canonicalised. Reusing it is what makes "S Main St" and
    # "South Main St" one address here as well.
    #
    # It also keeps a mixed letter-digit token whole. The tokeniser this
    # replaced shredded "72B20" into "72", "b" and "20" and put two invented
    # numbers into the digit set; a unit code is one token and is now compared
    # as one.
    tokens = _norm_street_key(value).split()
    if not tokens:
        return None
    nums = {t for t in tokens if t.isdigit()}
    words = tuple(sorted(t for t in tokens if not t.isdigit()))
    if not nums and house_number and house_number.strip():
        hn_nums = re.findall(r"\d+", house_number)
        if hn_nums:
            nums = set(hn_nums)
    return (frozenset(nums), words)


# Street-type spellings ``_norm_street_key`` leaves apart. Detection-only: the
# key is the pipeline's own and is not changed here. Without this, House Number
# "301" + "S MAIN STR" beside "301 SOUTH MAIN STREET" read as two addresses.
_STREET_TYPE_ALIASES = {"str": "st", "av": "ave", "blv": "blvd", "pky": "pkwy"}


def _has_inner_street_type(value: str) -> bool:
    """A street-type word that is not the line's first word. "Dr. Rosenstein
    lab #5532" and "St. Joseph Hospital" open on a title / a saint, not on a
    street type."""
    return any(m.start() > 0 for m in _STREET_TYPE_WORD_RE.finditer(value)) or (
        _has_street_type(value) and not _STREET_TYPE_WORD_RE.search(value)
    )


def _is_street_line(st: str | None, house_number: str | None, idx: int) -> bool:
    """True when street slot *idx* holds a real street line.

    Street 1 is read the way SAP stores it: the number is usually in the House
    Number field, so "S BAYSHORE BLVD" (a type word, no number) and "LETELLIER
    SW" beside House Number "601" (a number, no type word) are both streets.
    ``_looks_like_street`` alone needs number AND type inside the one cell,
    which is why a PO Box beside such a line reported nothing. Streets 2-5
    have no house-number field and keep the stricter test.
    """
    if not st or not st.strip() or _PO_BOX_RE.search(st):
        return False
    if _is_contact_content(st):
        return False
    if idx == 0:
        if _looks_like_street(_fold_house_number(st, house_number)) and (
            _has_inner_street_type(st)
        ):
            return True
        if _has_inner_street_type(st):
            return True
        return bool((house_number or "").strip() and re.search(r"[A-Za-z]", st))
    return bool((_looks_like_street(st) and _has_inner_street_type(st)) or _is_bare_street_name(st))


# A street written without its number in Street 2-5 ("Crystalline Dr",
# "Industrial Dr", "Kodak Boulevard"): one to four words ending on a street
# type, optionally with a direction. Held back (2026-12-03, measured on the
# exports): a plaza ("Life Science Plaza" names a building complex), a
# delivery direction ("Enter On Portland St", "Truck entrance on Coastwise
# St"), and any line with a building, unit or delivery word.
_BARE_DIRS = r"(?:N|S|E|W|NE|NW|SE|SW|North|South|East|West)"


_BARE_TYPES = (
    r"(?:St|Street|Str|Ave|Av|Avenue|Rd|Road|Dr|Drive|Blvd|Boulevard|Ln|Lane|Way|"
    r"Pkwy|Parkway|Hwy|Highway|Ct|Court|Pl|Place|Cir|Circle|Ter|Terrace|Trl|Trail|"
    r"Pike|Sq|Square|Expy|Fwy|Tpke|Loop|Row)"
)


_BARE_STREET_RE = re.compile(
    rf"^\s*(?:{_BARE_DIRS}\.?\s+)?[A-Za-z][A-Za-z'\-]*(?:\s+[A-Za-z][A-Za-z'\-]*){{0,3}}"
    rf"\s+{_BARE_TYPES}\.?(?:\s+{_BARE_DIRS}\.?)?\s*$",
    re.IGNORECASE,
)


_NOT_A_BARE_STREET_RE = re.compile(
    r"\b(?:Lab|Labs|Laboratory|Bldg|Building|Hall|Center|Centre|Tower|House|Dept|"
    r"Department|Room|Rm|Suite|Ste|Floor|Fl|Receiving|Dock|Plaza|Plz|Enter|Entrance|"
    r"Via|On|Truck|Use|Deliver|Delivery|Gate)\b",
    re.IGNORECASE,
)


def _is_bare_street_name(st: str | None) -> bool:
    """True when a Street 2-5 line is a street name with no number."""
    return bool(st and _BARE_STREET_RE.match(st) and not _NOT_A_BARE_STREET_RE.search(st))


def _near_same_street(a: str | None, b: str | None) -> bool:
    """Two street lines that differ only by a typo ("VIA DEL CAMP COURT" /
    "VIA DEL CAMPO COURT"): one address written twice, not two addresses."""
    norm = lambda s: " ".join(re.sub(r"[^a-z0-9 ]", " ", (s or "").lower()).split())  # noqa: E731
    x, y = norm(a), norm(b)
    return bool(x and y and difflib.SequenceMatcher(None, x, y).ratio() >= 0.9)


def _address_key(
    value: str | None,
    house_number: str | None = None,
) -> tuple[frozenset[str], tuple[str, ...]] | None:
    """``_street_signature`` with the street-type spellings folded."""
    sig = _street_signature(value, house_number)
    if sig is None:
        return None
    nums, words = sig
    return nums, tuple(sorted(_STREET_TYPE_ALIASES.get(w, w) for w in words))


def _same_address(a, b, *, either_is_street: bool) -> bool:
    """Two street slots state one address: the same words and the same
    numbers, or — when one of them is a real street line — the same words with
    the number stated on one side only ("6860 N Dallas Pkwy" / "N DALLAS
    PKWY", the pair the address stage now drops as a duplicate)."""
    if a[1] != b[1]:
        return False
    if a[0] == b[0]:
        return True
    return either_is_street and (not a[0] or not b[0])


def _box_id(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", value.lower()).lstrip("0") or "0"


def _po_box_ids(record: EnrichmentRecord, streets: list[str | None]) -> set[str]:
    """The distinct PO Box identifiers the record states, across the street
    slots and the PO Box field. "PO BOX 4500" in Street 1 beside PO Box "4500"
    is one box written twice, not two boxes."""
    ids: set[str] = set()
    for st in streets:
        for m in _PO_BOX_RE.finditer(st or ""):
            ids.add(_box_id(m.group(1)))
    if not is_blank(record.po_box):
        raw = (record.po_box or "").strip()
        m = _PO_BOX_RE.search(raw)
        ids.add(_box_id(m.group(1) if m else raw))
    return ids


# "Division St" is a street, not a division.
_DIVISION_STREET_RE = re.compile(
    r"\bDivision\s+(?:St|Str|Street|Ave|Av|Avenue|Rd|Road|Blvd|Boulevard|Dr|"
    r"Drive|Hwy|Highway|Ln|Lane|Way|Pkwy|Parkway|Ct|Court|Pl|Place)\b\.?",
    re.IGNORECASE,
)


# G1-CROSS-002 guards. A street type ``_STREET_TYPE_WORD_RE`` does not carry
# ("Technology Sq"), and a building / sub-location word: "College Hall" and
# "Biomedical Sciences Building, Room BMSB" are places on a campus, not
# organisations.
_STREET_TYPE_EXTRA_RE = re.compile(
    r"\b(?:Av|Str|Sq|Square|Plaza|Plz|Pike|Tpk|Tpke|Turnpike|Cir|Circle|Trl|Trail|"
    r"Row|Loop|Expy|Expwy|Fwy)\b\.?",
    re.IGNORECASE,
)


_BUILDING_WORD_RE = re.compile(
    r"\b(?:Building|Bldg|Hall|Tower|Pavilion|Room|Rm|Floor|Flr|Wing|Annex|"
    r"Suite|Ste)\b\.?",
    re.IGNORECASE,
)


# The org words that also name a campus building or a lab ("Hoffman
# Laboratory", "Chemical Sciences Lab"). On their own they report only for a
# non-academic Name 1 and a line with no number.
_ORG_IN_STREET_WEAK_RE = re.compile(
    r"\b(?:Laborator(?:y|ies)|Labs|Sciences)\b",
    re.IGNORECASE,
)


_LAB_OR_GROUP_RE = re.compile(
    r"\b(?:Lab|Labs|Laboratory|Laboratories|Group|Grp)\b",
    re.IGNORECASE,
)


_CENTRE_RE = re.compile(r"\b(?:Center|Centre|Ctr)\b", re.IGNORECASE)


# G2-NAME-009: an institution-level name is not a research group.
_INSTITUTION_LEVEL_RE = re.compile(
    r"\b(?:Hospital|Clinic|College|School|Institute|University|"
    r"(?:Medical|Cancer|Health\s+Science)\s+(?:Center|Centre|Ctr))\b",
    re.IGNORECASE,
)


# G1-CROSS-003: a titled person filling a whole line ("Dr. Emily Carter").
# "MS"/"MR" in capitals without a period are a mail stop / an instrument far
# more often than a title, so only "Ms"/"Mr" or the dotted forms count.
_TITLED_PERSON_RE = re.compile(
    r"^\s*(?:(?i:Dr|Prof|Professor|Mrs)\.?|(?:Mr|Ms)\.?|(?:MR|MS)\.)[,]?\s+"
    r"[A-Za-z][A-Za-z\-']+(?:\s+[A-Za-z]\.?)?(?:\s+[A-Za-z][A-Za-z\-']+){0,2}\s*$"
)


_NOT_A_PERSON_RE = re.compile(
    r"\b(?:lab|labs|laboratory|group|core|facility|dept|department|division|"
    r"center|centre|ctr|office|unit|receiving|services?|pepper|institute)\b",
    re.IGNORECASE,
)


def _is_titled_person(value: str | None) -> bool:
    return bool(
        value
        and not re.search(r"\d", value)
        and _TITLED_PERSON_RE.match(value)
        and not _NOT_A_PERSON_RE.search(value)
    )


# G1-CROSS-001: "Building" as a word in a company name ("Foundation Building
# Materials"), which the address extractor reads as a building.
_BUILDING_TRADE_RE = re.compile(
    r"^(?:Building|Bldg)\.?\s+[A-Za-z]{3,}(?:\s+[A-Za-z]+)*$",
    re.IGNORECASE,
)


def _after_marker(building: str, marker: str) -> str:
    """The part of *building* after its last building word ("WATER TOWER DR"
    with marker "TOWER" -> "DR"); empty when the building word ends it."""
    idx = building.lower().rfind(marker.lower())
    return building[idx + len(marker) :].strip() if idx >= 0 else ""


def _building_word_names_a_street(rest: str | None) -> bool:
    """True when the text after a building word starts with a street type, so
    the building word is part of a street name ("Tower Dr", "House Drive")."""
    first = re.split(r"[\s,;/]+", (rest or "").strip(), maxsplit=1)[0]
    if not first:
        return False
    first = first.rstrip(".")
    first = _STREET_TYPE_ALIASES.get(first.lower(), first)
    return bool(_has_street_type(first) or _STREET_TYPE_EXTRA_RE.fullmatch(first))


def _name_holds_address(value: str, slot_index: int) -> bool:
    parts = _extract_addresses(value)[0]
    if slot_index == 0:
        parts = [p for p in parts if not _BUILDING_TRADE_RE.match(p.strip())]
    return bool(parts)
