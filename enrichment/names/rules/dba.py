"""UC 11: "doing business as" lines."""

from __future__ import annotations

import re

from enrichment.names.text_utils import expand_abbreviations

# Match any variant of the "doing business as" marker and rewrite it to
# the canonical short form "DBA". Order matters: longest phrases first
# so that "Doing Business As" wins over a partial "D B A" match inside it.
_DBA_PATTERNS = [
    # "Doing Business As" — full phrase, any case, any whitespace.
    re.compile(r"\bdoing\s+business\s+as\b", re.IGNORECASE),
    # "D Business As" / "D. Business As" — typo'd / split form where
    # only the leading initial of "Doing" survives.
    re.compile(r"\bd\.?\s+business\s+as\b", re.IGNORECASE),
    # "D/B/A" with slashes, optional dots and inner whitespace.
    re.compile(r"\bd\s*\.?\s*/\s*b\s*\.?\s*/\s*a\b\.?", re.IGNORECASE),
    # "D.B.A." / "D. B. A." with dots.
    re.compile(r"\bd\.\s*b\.\s*a\.?", re.IGNORECASE),
    # "DBA" / "D B A" — letters with optional inner whitespace, last so
    # the dotted/slashed forms above match first.
    re.compile(r"\bd\s*b\s*a\b", re.IGNORECASE),
]


def _normalise_dba(text: str) -> tuple[str, bool]:
    """Replace any DBA variant in *text* with the canonical "DBA".

    Returns ``(normalised_text, changed)``. Surrounding text is preserved;
    only the DBA token itself is rewritten. Collapses any double spaces
    that result from the substitution.
    """
    if not text:
        return text, False
    result = text
    changed = False
    for pat in _DBA_PATTERNS:
        new_result, n = pat.subn("DBA", result)
        if n > 0:
            changed = True
            result = new_result
    if changed:
        result = re.sub(r"\s+", " ", result).strip(" ,;/|-")
    return result, changed


#: The canonical marker `_normalise_dba` leaves behind, at the head of a value
#: or after a separator. Stripped only to build a COMPARISON key — never from
#: the shipped value, which UC 11 restores intact because the marker is user
#: intent (legal name vs. trading name).
_DBA_MARKER_RE = re.compile(r"^\s*DBA\b[\s:,\-/]*", re.IGNORECASE)


def dba_payload(text: str | None) -> str | None:
    """The trading name a DBA-marked value carries, or None.

    "DBA Olin E Teague Vet CTR" -> "Olin E Teague Vet Center". The marker
    comes off and abbreviations are expanded, because every consumer of this
    is comparing against a canonical form: `subject_preserved` and
    `classify_name_change` both read "DBA" as a token the candidate failed to
    account for, and "CTR" as a word the candidate replaced. Neither is a
    statement about which entity the record names.

    Returns None when the value carries no marker or no payload behind it.
    """
    if not text or not str(text).strip():
        return None
    normalised, _changed = _normalise_dba(str(text))
    stripped = _DBA_MARKER_RE.sub("", normalised).strip(" ,;:/|-")
    if not stripped or stripped == normalised.strip():
        return None
    return (expand_abbreviations(stripped) or stripped).strip() or None
