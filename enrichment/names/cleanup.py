"""Name cleanup: punctuation, bracketed spans and address fragments in name fields."""

from __future__ import annotations

import re

from enrichment.names.text_utils import expand_abbreviations
from enrichment.names.title_case import smart_title_case

# ---------------------------------------------------------------------------
# Name punctuation (standardisation rule, 2026-12-02)
# ---------------------------------------------------------------------------
# A standardised name carries no punctuation except the ampersand and the
# apostrophe: "Merck & Co., Inc." ships as "Merck & Co Inc", "McKesson
# Medical-Surgical Inc." as "McKesson Medical Surgical Inc", "U.S.A." as "USA".
# A full stop is deleted, so the letters of a dotted acronym close up; every
# other mark becomes a space, so the words it separated stay separate.
_APOSTROPHE_LOOKALIKES = str.maketrans({"`": "'", "\u00b4": "'", "\u2018": "'"})


_NAME_PUNCT_DELETE_RE = re.compile(r"\.")


_NAME_PUNCT_TO_SPACE_RE = re.compile(r"[^\w\s&'\u2019]|_")


def strip_name_punctuation(value: str | None) -> str | None:
    """Remove every punctuation mark except ``&`` and the apostrophe from a
    name value. Returns the value unchanged when nothing would be left."""
    if not value or not str(value).strip():
        return value
    text = str(value).translate(_APOSTROPHE_LOOKALIKES)
    text = _NAME_PUNCT_DELETE_RE.sub("", text)
    text = _NAME_PUNCT_TO_SPACE_RE.sub(" ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text or value


# One non-nested bracketed span. Applied repeatedly so nested spans are
# removed innermost-first: "A (B (C) D) E" -> "A E".
_BRACKETED_SPAN_RE = re.compile(r"\s*[(\[{][^(){}\[\]]*[)\]}]\s*")


# An opening bracket with no closing partner, to end of string. SAP name
# columns are 40 characters (SAP `ADRC-NAME1`), so "Bayer (Leverkusen Werk" — a truncated
# disambiguator — is as common as the closed form.
_UNCLOSED_BRACKET_RE = re.compile(r"\s*[(\[{][^(){}\[\]]*$")


# Residue left behind once a span is cut out ("Acme, (US)" -> "Acme,").
# Periods are NOT stripped: they are load-bearing for "Inc.".
_BRACKET_RESIDUE = " ,;:-/|"


# Cutting a span out mid-string leaves the separators that framed it stranded:
# "Dept of Physics (Rm 210), Bldg 6" -> "Dept of Physics , Bldg 6" (space before
# the comma) and "Acme, (US), Ltd" -> "Acme, , Ltd" (two commas in a row).
_SPACE_BEFORE_PUNCT_RE = re.compile(r"\s+([,;:])")


_REPEATED_PUNCT_RE = re.compile(r"([,;:])\s*(?=[,;:])")


def _tidy_bracket_residue(text: str) -> str:
    cleaned = re.sub(r"\s+", " ", text)
    cleaned = _SPACE_BEFORE_PUNCT_RE.sub(r"\1", cleaned)
    cleaned = _REPEATED_PUNCT_RE.sub("", cleaned)
    return cleaned.strip().strip(_BRACKET_RESIDUE).strip()


def strip_parentheticals(value: str | None) -> str | None:
    """Drop every bracketed span from a name, brackets and contents alike.

    "3M (Detroit)"                -> "3M"
    "3M Corporate (Saint Paul)"   -> "3M Corporate"
    "Pfizer (United States)"      -> "Pfizer"
    "Bayer (Leverkusen Werk"      -> "Bayer"        (unclosed, truncated)

    A value with no bracket is returned byte-identical — the rule must be a
    no-op on the overwhelming majority of names. A value that is ENTIRELY
    bracketed ("(Research Division)") is unwrapped rather than emptied: the
    brackets are still noise, but the text inside them is all the field has.
    """
    if value is None:
        return None
    text = str(value)
    if not any(ch in text for ch in "([{"):
        return value

    cleaned = text
    while True:
        collapsed = _BRACKETED_SPAN_RE.sub(" ", cleaned)
        if collapsed == cleaned:
            break
        cleaned = collapsed
    cleaned = _UNCLOSED_BRACKET_RE.sub(" ", cleaned)
    cleaned = _tidy_bracket_residue(cleaned)

    if not cleaned:
        # Nothing survived — keep the payload, lose only the brackets.
        cleaned = _tidy_bracket_residue(re.sub(r"[(){}\[\]]", " ", text))

    return cleaned or None


def clean_passthrough_org_name(name: str | None) -> str | None:
    """Normalise an org name that passed through enrichment uncanonicalised.

    ROR misses are returned verbatim from the source — often ALL-CAPS and
    full of abbreviations ("LARGO MEDICAL CTR", "Capital Regional Med Ctr").
    Title-case any ALL-CAPS form first, then expand common abbreviations, so
    the output is consistent with ROR-matched rows. Order matters: title-case
    must run before expansion, otherwise expanding "CTR"→"Center" would make
    the string mixed-case and defeat the ALL-CAPS title-case guard.
    """
    if not name or not name.strip():
        return name
    cleaned = smart_title_case(name) or name
    cleaned = expand_abbreviations(cleaned) or cleaned
    return cleaned


def strip_address_fragments(
    name: str | None,
    street: str | None = None,
    city: str | None = None,
    state: str | None = None,
    zip_code: str | None = None,
) -> str | None:
    """Remove address fragments that leaked into a name field.

    Uses the record's own structured address fields to detect and
    strip substrings — no hardcoded street-suffix lists. All matches
    are whole-word (``\\b``-bounded) so short codes like "FL" cannot
    match inside "Florida".

    Conservatism rules (to avoid destroying legitimate names that
    happen to share words with the city/state):
      * ``street`` and ``zip`` are always stripped when present — they
        are unambiguous address noise.
      * ``city`` and ``state`` are stripped ONLY if ``street`` or
        ``zip`` was also present in the name (i.e. the address is
        clearly leaking as a group), AND removal still leaves a
        non-empty residue.

    Examples:
        "Johns Hopkins Hospital 600 N Wolfe St" + street "600 N Wolfe St"
            → "Johns Hopkins Hospital"
        "Stanford Uni" + city "Stanford"
            → "Stanford Uni"  (unchanged — no street/zip in name)
        "University of Florida" + state "FL"
            → "University of Florida"  (unchanged — word-bounded)
    """
    if not name or not name.strip():
        return name

    original = name.strip()

    def _strip_fragment(text: str, frag: str) -> str:
        pattern = re.compile(r"\b" + re.escape(frag) + r"\b", re.IGNORECASE)
        return pattern.sub(" ", text)

    result = original
    address_like_hit = False

    # Always strip street and zip (unambiguous noise)
    if street and street.strip():
        before = result
        result = _strip_fragment(result, street.strip())
        if result != before:
            address_like_hit = True
    if zip_code and zip_code.strip():
        before = result
        result = _strip_fragment(result, zip_code.strip())
        if result != before:
            address_like_hit = True

    # Strip standalone long digit runs (street numbers not in `street` field)
    if re.search(r"\b\d{3,}\b", result):
        address_like_hit = True
        result = re.sub(r"\b\d{3,}\b", " ", result)

    # A trailing ", <city>" / ", <state>" segment that matches the record's
    # own City/State is a location suffix on the org name — noise even when
    # no street/zip is present (e.g. "HCA Florida University Hospital, Davie"
    # with City "Davie"). Strip it as a trailing comma-delimited segment only,
    # so interior words (e.g. "Florida" in the org name) are never touched.
    # Repeated to peel "..., City, State". This does NOT set address_like_hit,
    # so it can't trigger the broader whole-word removal below.
    changed = True
    while changed:
        changed = False
        for frag in (city, state):
            if not (frag and frag.strip()):
                continue
            m = re.search(
                r",\s*" + re.escape(frag.strip()) + r"\s*$",
                result,
                re.IGNORECASE,
            )
            if m:
                candidate = result[: m.start()].strip(" ,;.-")
                if candidate:
                    result = candidate
                    changed = True

    # Only strip city/state if we already saw address-like content
    if address_like_hit:
        for frag in (city, state):
            if frag and frag.strip():
                candidate = _strip_fragment(result, frag.strip())
                # Require the residue to still be non-trivial
                residue = re.sub(r"\s+", " ", candidate).strip(" ,;.-")
                if residue:
                    result = candidate

    # Collapse whitespace and trim trailing punctuation
    result = re.sub(r"\s+", " ", result).strip(" ,;.-")
    return result if result else original
