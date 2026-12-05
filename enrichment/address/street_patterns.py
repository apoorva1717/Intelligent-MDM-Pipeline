"""Street-shape patterns shared by the extractors and the cross-field checks."""

from __future__ import annotations

import re

_STREET_TYPE_WORD_RE = re.compile(
    r"\b(?:St|Street|Ave|Avenue|Blvd|Boulevard|Rd|Road|Dr|Drive|Ln|Lane|"
    r"Hwy|Highway|Pkwy|Parkway|Ct|Court|Way|Pl|Place|Ter|Terrace)\b\.?",
    re.IGNORECASE,
)


# German street types are compounds: the type is a *suffix* on the street name
# ("Schellingstr", "Werner-von-Siemens-Str", "Kurfürstendamm"), not a separate
# token, so ``_STREET_TYPE_WORD_RE``'s standalone-token matching cannot see
# them and every German address reads as "not a street".
#
# ``-ring`` is the one suffix that collides with ordinary English: every
# gerund ends in it ("Engineering", "Manufacturing", "Monitoring"). German
# ring-roads put a consonant before the suffix ("Ostring", "Nordring") while
# the English gerunds put a vowel there, so requiring a consonant removes that
# whole class; the handful of consonant-preceded English words that remain are
# excluded by name. The other suffixes have no English collisions to guard.
_STREET_TYPE_SUFFIX_RE = re.compile(
    r"\b[A-Za-zÄÖÜäöüß-]*(?:stra(?:ss|ß)e|str|weg|allee|platz|gasse|damm)\b\.?"
    r"|\b(?!(?:spring|string|bring|ring|herring)\b)"
    r"[A-Za-zÄÖÜäöüß-]*[bcdfgjklmnpqstvwxz]ring\b",
    re.IGNORECASE,
)


def _has_street_type(value: str) -> bool:
    """True when *value* carries a street-type word in either supported form:
    a standalone English token ("Main **St**") or a German compound suffix
    ("Schelling**str**")."""
    return bool(_STREET_TYPE_WORD_RE.search(value) or _STREET_TYPE_SUFFIX_RE.search(value))


# Splitting a street value that carries a trailing access / location
# qualifier after the street address: "300 Tech Park Dr NEAR LOADING DOCK B",
# "1100 Commerce Way BEHIND WAREHOUSE 4", "750 Industrial Pkwy GATE C EAST
# ENTRANCE". The qualifier starts right after the street-type word with a
# positional preposition or an access/logistics noun, and is moved verbatim
# to the next empty street slot (kept as a street line, NOT pulled into
# unloading_point — a bare "Loading Dock B" with no street is still routed
# there by _extract_logistics).
_STREET_TYPES_ALT = (
    r"St|Street|Ave|Avenue|Blvd|Boulevard|Rd|Road|Dr|Drive|Ln|Lane|"
    r"Hwy|Highway|Pkwy|Parkway|Ct|Court|Way|Pl|Place|Ter|Terrace|Cir|Circle"
)


# Start of a street address inside a longer string: a house number, then one or
# more words, then a street-type word. Used by ``_extract_care_of`` to split the
# street part off a c/o / Attn payload. Defined here (after _STREET_TYPES_ALT)
# but only USED at call time, so definition order is fine.
_STREET_START_RE = re.compile(
    rf"\b\d+\s+.*?\b(?:{_STREET_TYPES_ALT})\b\.?",
    re.IGNORECASE,
)
