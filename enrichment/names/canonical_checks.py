"""Checks that a canonical name keeps the original's identity: legal-suffix collapse, identity tokens, spelling variants."""

from __future__ import annotations

import re

from rapidfuzz import fuzz

# Generic company words that carry no identity — ignored when comparing a
# canonicalised name against the original. Deliberately limited to legal /
# structural suffixes; distinctive words like "Technology", "International",
# or "Sciences" are NOT generic (dropping or swapping them changes the
# entity), so they must be preserved by a valid canonicalisation.
_GENERIC_COMPANY_WORDS = {
    "group",
    "inc",
    "incorporated",
    "llc",
    "llp",
    "lp",
    "corp",
    "corporation",
    "company",
    "co",
    "ltd",
    "limited",
    "holdings",
    "holding",
    "plc",
    "gmbh",
    "ag",
    "sa",
    "nv",
    "bv",
    "spa",
    "srl",
    "pty",
    "the",
    "and",
    "of",
    "for",
}


# Long-form legal designators → the abbreviation the pipeline normalises to.
# Collapsing these before comparison means "SAP Aktiengesellschaft" and
# "SAP AG" compare as the same entity (both reduce to {"sap"}), and the
# short form is what surfaces in output. Mirrors preprocess UC 17; kept here
# (the lower-level module) so the identity guard and finalise share it
# without a circular import. Case-insensitive; replacements are the
# conventionally-cased short forms.
_LONGFORM_LEGAL_SUBS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\bgesellschaft\s+mit\s+beschr[aä]nkter\s+haftung\b", re.IGNORECASE), "GmbH"),
    (re.compile(r"\blimited\s+liability\s+company\b", re.IGNORECASE), "LLC"),
    (re.compile(r"\blimited\s+liability\s+partnership\b", re.IGNORECASE), "LLP"),
    (re.compile(r"\baktiengesellschaft\b", re.IGNORECASE), "AG"),
    (re.compile(r"\bincorporated\b", re.IGNORECASE), "Inc"),
    (re.compile(r"\bcorporation\b", re.IGNORECASE), "Corp"),
]


def collapse_legal_suffix(text: str | None) -> str | None:
    """Collapse long-form legal suffixes to their abbreviation, preserving
    the casing of the rest of the name.

    "SAP Aktiengesellschaft" → "SAP AG", "Acme Incorporated" → "Acme Inc".
    Bare ambiguous words ("Limited", "Company") are left alone — they occur
    as real name components ("The Walt Disney Company"). Returns *text*
    unchanged when nothing matches.
    """
    if not text or not text.strip():
        return text
    out = text
    for pat, repl in _LONGFORM_LEGAL_SUBS:
        out = pat.sub(repl, out)
    return re.sub(r"\s+", " ", out).strip()


def _identity_tokens(name: str | None) -> set[str]:
    # Collapse long-form legal suffixes first so "SAP Aktiengesellschaft" and
    # "SAP AG" both reduce to {"sap"} rather than differing on a spurious
    # "aktiengesellschaft" token.
    text = name or ""
    for pat, repl in _LONGFORM_LEGAL_SUBS:
        text = pat.sub(repl, text)
    toks = re.findall(r"[A-Za-z0-9]+", text.lower())
    return {t for t in toks if len(t) >= 2 and t not in _GENERIC_COMPANY_WORDS}


# A logistics / shipping facility — a distribution or fulfillment centre,
# warehouse, depot, etc. These are unloading points (address logistics),
# NOT departments or organisations, even though "...Center/Ctr" reads as a
# unit. Used to keep "Southeast Distribution Ctr" out of the name block and
# route it to the unloading_point field instead.
_LOGISTICS_LOCATION_RE = re.compile(
    r"\b(?:Distribution|Fulfil?lment|Logistics)\s+(?:Center|Centre|Ctr|Warehouse)\b",
    re.IGNORECASE,
)


def is_logistics_location(value: str | None) -> bool:
    """True when *value* names a distribution/fulfillment/logistics facility."""
    return bool(value and _LOGISTICS_LOCATION_RE.search(value))


# Institution-type words a valid canonicalisation MAY add to complete a name
# ("Harvard" → "Harvard University", "Mayo" → "Mayo Clinic"). Adding any
# OTHER distinctive word — a brand/scope qualifier like "World" or "Global"
# ("Precision Instruments Co." → "World Precision Instruments") — signals a
# different entity and is rejected.
_ORG_TYPE_ADDABLE = {
    "university",
    "universities",
    "college",
    "colleges",
    "school",
    "schools",
    "institute",
    "institutes",
    "laboratory",
    "laboratories",
    "foundation",
    "center",
    "centre",
    "centers",
    "hospital",
    "hospitals",
    "clinic",
    "academy",
    "conservatory",
    "seminary",
    "polytechnic",
}


def _token_covers(a: str, b: str) -> bool:
    """True if tokens *a* and *b* are the same word or an abbreviation of it
    (prefix relation, e.g. 'univ'↔'university', 'science'↔'sciences')."""
    if a == b:
        return True
    return min(len(a), len(b)) >= 4 and (a.startswith(b) or b.startswith(a))


def canonical_preserves_identity(original: str | None, canonical: str | None) -> bool:
    """Return True if *canonical* plausibly names the SAME entity as *original*.

    Guards LLM canonicalisation against silently replacing a company with a
    completely different one (e.g. "Iso Group Inc" → "CoStar Group", or
    "Liberty Health Sciences" → "Liberty Science Center"). It accepts a
    result when:
      * EVERY distinctive (non-generic) token of the original is covered by
        the canonical AND the canonical adds no new distinctive word beyond
        generic suffixes or institution-type words — i.e. the change only
        reformats, adds a legal suffix / "University"-style word, or expands
        an abbreviation. It never drops, swaps, OR prepends a distinctive
        word. Sharing just one word ("Liberty"), or adding a brand qualifier
        ("World" in "World Precision Instruments"), is NOT enough. OR
      * it is a legitimate acronym expansion — the original is a single
        all-caps acronym (2–6 letters) whose letters match the initials of
        the canonical's words ("IBM" → "International Business Machines").

    Conservative: when the original has no distinctive tokens to compare
    (e.g. only generic words), it returns True so legitimate reformatting is
    never blocked. The aim is to catch identity *replacement*, not to police
    wording.
    """
    if not (original and original.strip()) or not (canonical and canonical.strip()):
        return True
    o = _identity_tokens(original)
    c = _identity_tokens(canonical)
    if not o or not c:
        return True
    # Every distinctive token of the original must survive in the canonical,
    # and the canonical must not introduce a new distinctive word other than
    # an institution-type word (a brand/scope qualifier like "World" changes
    # the entity).
    if all(any(_token_covers(t, u) for u in c) for t in o):
        extras = [u for u in c if not any(_token_covers(t, u) for t in o)]
        return all(u in _ORG_TYPE_ADDABLE for u in extras)
    # Acronym expansion: original is a single all-caps token (in the raw
    # string), 2–6 letters, matching the initials of the canonical's words.
    # Use ALL canonical words for the initials (a generic word like
    # "International" is still the "I" in "IBM"), dropping only a leading
    # article.
    raw = [
        t
        for t in re.findall(r"[A-Za-z&]+", original.strip())
        if t.lower() not in _GENERIC_COMPANY_WORDS
    ]
    if len(raw) == 1 and raw[0].isupper() and 2 <= len(raw[0]) <= 6:
        acro = raw[0].lower()
        # Build initials from the canonical's words, skipping connector
        # stopwords ("University of Florida" → "uf", not "uof").
        _stop = {"the", "of", "and", "for", "de", "la", "le"}
        canon_words = [t for t in re.findall(r"[A-Za-z0-9]+", canonical) if t.lower() not in _stop]
        initials = "".join(t[0].lower() for t in canon_words if t)
        if initials == acro or initials.startswith(acro):
            return True
    return False


# Minimum per-token fuzz ratio for two tokens to count as spelling variants of
# each other ("bayr" ↔ "bayer"). High enough that a distinct word ("bayer" ↔
# "baker") does not qualify.
_SPELLING_VARIANT_TOKEN_RATIO = 85.0


def _fuzzy_token_covers(a: str, b: str) -> bool:
    """Like ``_token_covers`` but also accepts a minor spelling difference.

    Two tokens cover each other when they are equal, in a prefix relation, OR
    (both ≥4 chars) their rapidfuzz ratio clears
    ``_SPELLING_VARIANT_TOKEN_RATIO`` — i.e. one is a typo of the other. The
    ≥4-char floor stops short tokens ("abc"↔"abd") from colliding.
    """
    if _token_covers(a, b):
        return True
    return min(len(a), len(b)) >= 4 and fuzz.ratio(a, b) >= _SPELLING_VARIANT_TOKEN_RATIO


def canonical_is_spelling_variant(
    original: str | None,
    canonical: str | None,
) -> bool:
    """True if *canonical* is *original* modulo a minor spelling correction.

    A stricter, fuzzy cousin of :func:`canonical_preserves_identity`, used to
    gate registry re-verification of an LLM-proposed name: every distinctive
    token of the original must be covered by a canonical token exactly, by
    prefix, OR by a high fuzzy ratio (a typo fix like "Bayr"→"Bayer"), and the
    canonical may add only generic org-type words. Entity swaps where the
    tokens do not align ("Iso Group"→"CoStar Group") return False, so this can
    never launder an LLM hallucination — GLEIF confirmation is still required
    downstream, but only for proposals that pass this gate.
    """
    if not (original and original.strip()) or not (canonical and canonical.strip()):
        return False
    o = _identity_tokens(original)
    c = _identity_tokens(canonical)
    if not o or not c:
        return False
    # No exact/prefix-only match (that is canonical_preserves_identity's job);
    # require a genuine spelling difference in at least one token so this stays
    # a typo-correction gate, not a second identity check.
    if all(any(_token_covers(t, u) for u in c) for t in o):
        return False
    if not all(any(_fuzzy_token_covers(t, u) for u in c) for t in o):
        return False
    extras = [u for u in c if not any(_fuzzy_token_covers(t, u) for t in o)]
    return all(u in _ORG_TYPE_ADDABLE for u in extras)
