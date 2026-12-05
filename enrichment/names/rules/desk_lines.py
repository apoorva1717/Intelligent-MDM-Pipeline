"""UC 6: accounts-payable and receiving-desk lines in name fields."""

from __future__ import annotations

import re

from enrichment.names.rules.common import _AP_PATTERNS, RECG_CANONICAL, RECG_CODE, _is_ap_reference

_RECG_WORD_RE = re.compile(r"\bRECG\b", re.IGNORECASE)


#: Words that may sit beside the desk without naming anything themselves: the
#: attention / care-of marker and the reference label a source system writes
#: in front of the desk it routes to ("REF# , Attn: RECG"). A label WITH a
#: value ("REF# 4471") keeps its digits and is therefore not all label.
_DESK_LABEL_WORDS = {
    "attn",
    "att",
    "attention",
    "c",
    "o",
    "care",
    "of",
    "ref",
    "reference",
    "no",
    "nbr",
    "num",
    "number",
    "id",
    "po",
    "acct",
    "account",
}


def _normalise_recg(value: str | None) -> str | None:
    """Spell every "RECG" word in *value* out as "Receiving".

    The code is written one way and means one thing wherever it stands in a
    field — "RECG Warehouse" is the receiving warehouse, "REF# , Attn: RECG"
    addresses the receiving desk. Whole-field matching left both as codes and
    let the second reach Contact as if "RECG" were a person.
    """
    if not value:
        return value
    return _RECG_WORD_RE.sub(RECG_CANONICAL, value)


def _is_labelled_receiving_desk(value: str | None) -> bool:
    """True when *value* is the receiving desk plus nothing but an attention
    marker or reference label: "Receiving", "Attn: RECG", "REF# , Attn:
    Receiving", "c/o Receiving". The desk is a unit of the organisation, so
    the whole field ships as "Receiving" in a Name slot — never as a contact
    or a Care Of, whatever marker was written in front of it.
    """
    words = [w.lower() for w in re.findall(r"[A-Za-z0-9]+", value or "")]
    desk = [w for w in words if w not in _DESK_LABEL_WORDS]
    return desk in ([RECG_CODE], [RECG_CANONICAL.lower()])


#: A segment that is the accounts-payable desk and nothing else. A bare "AP"
#: is too ambiguous to match anywhere in a name ("AP Moller", "AP Chemicals"),
#: but a delimited segment of its own, sitting after a real organisation
#: name, is only ever the desk.
_BARE_AP_SEGMENTS = frozenset({"ap", "a/p", "a.p.", "acctpay", "acctspay"})


def _segment_is_ap(segment: str) -> bool:
    """True when a single delimited segment names the accounts-payable desk."""
    stripped = segment.strip().strip(".").lower()
    return stripped in _BARE_AP_SEGMENTS or _is_ap_reference(segment)


# Delimiters that separate an organisation from a trailing administrative desk
# inside one field: "McLaren HealthCare Corp/Acct Pay", "Acme Corp - A/P".
# A hyphen counts only with whitespace on both sides, so a hyphenated name
# ("Coca-Cola") is never a split point.
_AP_DELIM_RE = re.compile(r"\s*[|,;]\s*|\s+[-\u2013\u2014]\s+|\s*/\s*")


#: A slash between two single letters is the "A/P" abbreviation, not a
#: delimiter — "Acme Corp/A/P" splits once, before the "A/P".
_ABBREV_SLASH_RE = re.compile(r"(?<![A-Za-z])[A-Za-z]\s*/\s*[A-Za-z](?![A-Za-z])")


def _trailing_ap_phrase(text: str) -> str | None:
    """The organisation when *text* ends with an undelimited AP desk.

    ``"Wyss Inst Accounts Payable"`` → ``"Wyss Inst"``. The delimited form is
    :func:`_split_ap_suffix`'s job; this is the same value written without the
    separator, which SAP records routinely are.

    Why it matters: `_is_ap_reference` matches anywhere in the field, and the
    caller used to replace the WHOLE field on a match. For a value that is
    only a desk ("Accounts Payable Department") that is right. For a value
    that names an organisation AND a desk it threw the organisation away —
    "Wyss Inst Accounts Payable" shipped as "Accounts Payable", and the record
    lost the only name it had. Returns None when the remainder is not a
    plausible organisation, so a desk-only value still flattens as before.
    """
    if not text or not text.strip():
        return None
    best: int | None = None
    for pattern in _AP_PATTERNS:
        for match in pattern.finditer(text):
            # Only a TRAILING desk. An AP phrase in the middle is part of
            # whatever the field is really saying, and cutting there would
            # leave a fragment.
            if text[match.end() :].strip(" .,-/|;"):
                continue
            best = match.start() if best is None else min(best, match.start())
    if best is None:
        return None
    remainder = text[:best].strip(" .,-/|;")
    if not remainder:
        return None  # the value was the desk and nothing else
    if _is_ap_reference(remainder) or _segment_is_ap(remainder):
        return None  # still all desk after the cut
    # The remainder has to read as an organisation, or the split trades one
    # loss for another. "LSG Accts Payable" leaves "LSG" — a three-letter
    # internal code that names no customer, and the record is better served by
    # the desk it really states than by a fragment of one. Two tokens, or one
    # long enough to be a name, is the line: "Wyss Inst" and "Acme Corp" pass,
    # a bare code does not.
    words = re.findall(r"[A-Za-z0-9&.]+", remainder)
    if not words or not re.search(r"[A-Za-z]{2,}", remainder):
        return None
    if len(words) < 2 and len(re.sub(r"[^A-Za-z]", "", remainder)) < 5:
        return None
    return remainder


def _split_ap_suffix(text: str) -> str | None:
    """Return the organisation when *text* is "<organisation><delim><AP desk>".

    ``"McLaren HealthCare Corp/Acct Pay"`` → ``"McLaren HealthCare Corp"``,
    the caller then putting the desk in its own name slot. Returns None when
    the value is an AP reference through and through ("Accounts Payable
    Department") — UC 6 replaces the whole field in that case, as it always
    has — or when the desk is not a trailing segment, which would make the
    prefix an incomplete name rather than a whole one.
    """
    abbrev_spans = [m.span() for m in _ABBREV_SLASH_RE.finditer(text)]

    def _inside_abbrev(m: re.Match[str]) -> bool:
        return any(s < m.start() and m.end() <= e for s, e in abbrev_spans)

    segments: list[tuple[int, str]] = []
    pos = 0
    for m in _AP_DELIM_RE.finditer(text):
        if _inside_abbrev(m):
            continue
        segments.append((pos, text[pos : m.start()]))
        pos = m.end()
    segments.append((pos, text[pos:]))
    segments = [(start, seg) for start, seg in segments if seg.strip()]
    if len(segments) < 2:
        return None

    first_ap = next((i for i, (_, seg) in enumerate(segments) if _segment_is_ap(seg)), None)
    # The desk must trail a real name: nothing to keep if it leads, and a
    # non-desk segment after it means the value is a longer chain this rule
    # has no reading of.
    if not first_ap:
        return None
    if not all(_segment_is_ap(seg) for _, seg in segments[first_ap:]):
        return None
    organisation = text[: segments[first_ap][0]].strip(" \t,;:/|-\u2013\u2014")
    return organisation or None
