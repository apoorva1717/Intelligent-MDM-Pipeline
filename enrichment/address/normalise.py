"""Address step 5: street-type and directional abbreviation normalisation."""

from __future__ import annotations

import re

from enrichment.address.address_result import DIRECTIONAL_ABBREVIATIONS, STREET_TYPE_ABBREVIATIONS
from enrichment.address.extractors import _strip_residue

_STREET_TYPE_NORMALISE_RE = re.compile(
    r"\b(" + "|".join(re.escape(k) for k in STREET_TYPE_ABBREVIATIONS) + r")\b\.?",
    re.IGNORECASE,
)


_DIRECTIONAL_TOKENS = list(DIRECTIONAL_ABBREVIATIONS.keys())


_DIRECTIONAL_START_RE = re.compile(
    r"^(" + "|".join(_DIRECTIONAL_TOKENS) + r")\b",
    re.IGNORECASE,
)


_DIRECTIONAL_END_RE = re.compile(
    r"\b(" + "|".join(_DIRECTIONAL_TOKENS) + r")$",
    re.IGNORECASE,
)


def _normalise_street_value(value: str | None) -> str | None:
    if value is None:
        return None
    out = value

    def _swap_type(m: re.Match[str]) -> str:
        return STREET_TYPE_ABBREVIATIONS[m.group(1).upper()]

    out = _STREET_TYPE_NORMALISE_RE.sub(_swap_type, out)

    def _swap_dir(m: re.Match[str]) -> str:
        return DIRECTIONAL_ABBREVIATIONS[m.group(1).upper()]

    out = _DIRECTIONAL_START_RE.sub(_swap_dir, out)
    out = _DIRECTIONAL_END_RE.sub(_swap_dir, out)
    return _strip_residue(out) or None
