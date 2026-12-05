"""Title casing of names, the acronym tables it depends on, and initials / acronym matching."""

from __future__ import annotations

import re

# Connectors kept lowercase when title-casing an ALL-CAPS org name.
_TITLE_CASE_CONNECTORS = {"of", "and", "for", "the", "in", "at", "&"}


# A 3-letter token is ambiguous: "MRI"/"IBM"/"LLC" are acronyms (keep upper)
# but "BAY"/"NEW" are words and "INC" reads better title-cased. Length alone
# defaults short tokens to acronyms; these allowlists carve out the exceptions.
#
# Short tokens (≤3 letters) that should be title-cased despite the default:
# common short words and legal forms that read better capitalised.
_FORCE_TITLE_SHORT = {
    "INC",
    "LTD",
    "CO",
    "BAY",
    "NEW",
    "OLD",
    "SUN",
    "OAK",
    "BIG",
    "RED",
    "SKY",
    "SEA",
    "AIR",
    "SON",
    "TWO",
    "ONE",
    "KEY",
    "TOP",
    "BOX",
    # "SOUTHWEST GAS" shipped one word title-cased and one shouting. This is
    # the <=3-token escape hatch — a different set from `_SHORT_ORG_WORDS`,
    # which already holds "gas" and which `_case_core` does not consult for a
    # token this short. That the two paths keep two allowlists for one
    # question is the remaining divergence; it is on the post-thesis list.
    "GAS",
}


# ---------------------------------------------------------------------------
# Parent-organisation acronyms
# ---------------------------------------------------------------------------
# Acronyms that name a PARENT organisation whose sub-units are routinely
# prefixed with them in SAP master data ("USDA - Kerrville MLRA Office",
# "NASA Ames Research Center"). The value is the organisation's official full
# name.
#
# This map answers a question no heuristic can: is the short token an
# abbreviation OF the rest of the value, or the name of a DIFFERENT
# organisation that owns it? "CALIBR - California Institute for Biomedical
# Research" is the first (one entity, written twice); "USDA - Kerrville MLRA
# Office" is the second (a department and one of its field offices). Both look
# identical to `_acronym_matches_phrase` — neither acronym is an initialism of
# the phrase beside it — so `preprocess._strip_redundant_acronym` used to drop
# the acronym in both cases. Dropping it is right for CALIBR and loses the
# owning organisation for USDA.
#
# Membership here is therefore a deliberate assertion, not a lookup table of
# convenience: an entry says "this token names an organisation in its own
# right". Only add an acronym whose dominant use is as a parent prefix. Two
# kinds are deliberately EXCLUDED:
#   * ambiguous short forms that collide with ordinary words or postal codes
#     ("VA" is both Veterans Affairs and Virginia, "ARS" and "NPS" are short
#     enough to collide with unrelated initialisms);
#   * organisations that are normally written as the acronym and are not
#     parents of prefixed units ("CERN", "EMSL", "IEEE") — expanding those
#     would replace the name people actually use.
PARENT_ORG_ACRONYMS: dict[str, str] = {
    "USDA": "United States Department of Agriculture",
    "NASA": "National Aeronautics and Space Administration",
    "NOAA": "National Oceanic and Atmospheric Administration",
    "NIH": "National Institutes of Health",
    "FDA": "Food and Drug Administration",
    "CDC": "Centers for Disease Control and Prevention",
    "EPA": "United States Environmental Protection Agency",
    "USGS": "United States Geological Survey",
    "NSF": "National Science Foundation",
    "NIST": "National Institute of Standards and Technology",
    "FAA": "Federal Aviation Administration",
    "NRCS": "Natural Resources Conservation Service",
    "USACE": "United States Army Corps of Engineers",
    "DOE": "United States Department of Energy",
    "HHS": "United States Department of Health and Human Services",
    "CNRS": "Centre National de la Recherche Scientifique",
    "CSIRO": "Commonwealth Scientific and Industrial Research Organisation",
}


# Longer tokens (≥4 letters, vowel-bearing) that should stay uppercase.
_KEEP_UPPER_ACRONYMS = {
    "NASA",
    "NOAA",
    "NIH",
    "FDA",
    "USDA",
    "EMSL",
    "IEEE",
    # "DBA" is uppercase by definition — it is a marker, not a word, and it is
    # the marker UC 11 keys on. Needed in this set rather than the length
    # heuristics because the ADDRESS casing path treats a <=3-letter token as
    # a word ("WAY", "OAK"), which shipped "Dba Waco Family Medicine" on
    # 13333920 while the NAME path had it right all along.
    "DBA",
    # Vowel-bearing institution acronyms that the length/vowel heuristics would
    # otherwise title-case ("NREL" → "Nrel"). Extend as they come up. The ones
    # that are universities live in `_UNIVERSITY_ACRONYMS` below.
    "NIST",
    "NREL",
    "SLAC",
    "CERN",
    "CNRS",
    "CSIRO",
}


# University acronyms written as the whole Name 1 ("UCSF"). They keep their
# casing (the heuristics would otherwise lower-case "UCSF" → "Ucsf"; they
# surface directly from a street field, e.g. "UCSF; 600 16th Ave", before ROR
# resolves them) AND they count as a university for the missing-department
# issue codes, whose word regex cannot see a university in "UCSF".
#
# The 3-char campuses (UCI, UCR, UCB, UCD) are left out: they are already
# kept upper by the length rule, and as org signals they collide with company
# initialisms — UCB is UCB Pharma. `PARENT_ORG_ACRONYMS` is left out too:
# NASA, NIH and USDA are agencies whose centres are units in their own right,
# not labs short of a department.
_UNIVERSITY_ACRONYMS: frozenset[str] = frozenset(
    {
        "UCSF",
        "UCSD",
        "UCLA",
        "UCSB",
        "UCSC",
        "SUNY",
        "CUNY",
        "UMASS",
        "UPENN",
        "UCONN",
        "NJIT",
        "TUHH",
        "CCSF",
    }
)


_KEEP_UPPER_ACRONYMS |= _UNIVERSITY_ACRONYMS


# Every parent-org acronym is by definition an acronym, so it keeps its casing
# too. Folded in rather than duplicated: one edit to PARENT_ORG_ACRONYMS is
# enough, and the two lists can never disagree about whether "USDA" is a word.
_KEEP_UPPER_ACRONYMS |= set(PARENT_ORG_ACRONYMS)


_VOWELS = set("AEIOU")


# Short English words that occur in organisation names. The casing rule below
# needs to tell "GAS" (a word) from "RECG" (a code), and length alone cannot:
# both are short, both are all-caps in an ALL-CAPS field. Before this list the
# rule guessed from shape — length, vowels, pronounceability — and guessed
# wrongly in both directions, title-casing "IDEXX" into "Idexx" and leaving
# "SOUTHWEST GAS" as "Southwest GAS".
#
# Deliberately a wordlist and not a dictionary: the question is not "is this
# an English word" but "does this word appear in organisation names", and a
# full dictionary answers the first at the cost of the second — "ipso", "avid"
# and "iota" are dictionary words and are also company names.
_SHORT_ORG_WORDS = {
    # Materials, utilities, industry
    "gas",
    "oil",
    "coal",
    "steel",
    "iron",
    "gold",
    "zinc",
    "lead",
    "wood",
    "pulp",
    "paper",
    "glass",
    "brick",
    "sand",
    "salt",
    "lime",
    "clay",
    "water",
    "power",
    "solar",
    "wind",
    "grid",
    "fuel",
    "auto",
    "tire",
    "tyre",
    "rail",
    "road",
    "port",
    "dock",
    "farm",
    "food",
    "meat",
    "milk",
    "corn",
    "rice",
    "seed",
    "crop",
    "fish",
    "wine",
    "beer",
    "malt",
    # Science, health, education
    "gene",
    "cell",
    "bone",
    "skin",
    "eye",
    "ear",
    "lung",
    "brain",
    "heart",
    "blood",
    "drug",
    "care",
    "aid",
    "med",
    "labs",
    "data",
    "tech",
    "web",
    "arts",
    "art",
    "law",
    "math",
    "phys",
    "chem",
    "bio",
    "eco",
    "soil",
    "star",
    "space",
    "earth",
    "ocean",
    "river",
    "lake",
    "hill",
    "rock",
    # Business, structure, place
    "bank",
    "fund",
    "trust",
    "trade",
    "shop",
    "store",
    "mall",
    "works",
    "plant",
    "mill",
    "yard",
    "shed",
    "hall",
    "home",
    "house",
    "park",
    "field",
    "green",
    "grove",
    "ridge",
    "creek",
    "brook",
    "bend",
    "cove",
    "point",
    "cape",
    "isle",
    "bay",
    "gulf",
    "peak",
    "vale",
    "glen",
    "north",
    "south",
    "east",
    "west",
    "main",
    "high",
    "low",
    "old",
    "new",
    "first",
    "great",
    "grand",
    "royal",
    "prime",
    "core",
    "edge",
    "apex",
    "unit",
    "team",
    "crew",
    "line",
    "link",
    "path",
    "way",
    "gate",
    "key",
    # Four-letter words whose final pair carries no vowel. The shape rule in
    # `_shape_says_acronym` reads those as acronyms — which is right for
    # "VAMC" and "UTSW" and wrong for these, and the wordlist is where that
    # is settled. Surfaced by "ICB&DD MASS SPECTROMETRY" and "Building C
    # WING"; `smart_title_case` was already mangling both before the two
    # casing paths shared one rule.
    "mass",
    "wing",
    "comm",
    "sun",
    "moon",
    "sky",
    "fire",
    "ice",
    "snow",
    "rain",
    "wave",
    "life",
    "mind",
    "body",
    "hope",
    "peace",
    "youth",
    "child",
    "kids",
    "women",
    "men",
    "boys",
    "girls",
    "baby",
    "one",
    "two",
    "six",
    "ten",
    "five",
    "four",
    "nine",
    "best",
    "true",
    "safe",
    "pure",
    "fine",
    # Organisational structure words that are themselves short. "GROUP" is a
    # word wherever it appears; leaving it upper because it is five characters
    # would ship "RECG GROUP" for a record whose only acronym is the first
    # token.
    "group",
    "corp",
    "dept",
    "lab",
    "mills",
    "foods",
    "parts",
    "tools",
    "metal",
    "media",
    "press",
    "hotel",
    "club",
    "svcs",
    "mfg",
    "intl",
    "natl",
    "assoc",
    "inst",
    "univ",
    "ctr",
    "hosp",
    "org",
    "co",
    "and",
    "of",
    "the",
    "for",
    "at",
    "in",
    "on",
    # Four-letter words that really are words, so the acronym rule above does
    # not shout them.
    "sons",
    "eyes",
}


# The forced-title short tokens are words by the same test, so one list can
# answer for both rather than two that may disagree.
_SHORT_ORG_WORDS |= {w.lower() for w in _FORCE_TITLE_SHORT}


# Consonant clusters that can BEGIN an English syllable. Used by the
# pronounceability test below; "Y" counts as a vowel throughout, which makes
# the test conservative ("XYLOS", "MYRRH" read as words, not acronyms).
_VALID_ONSETS = {
    "BL",
    "BR",
    "CH",
    "CL",
    "CR",
    "CZ",
    "DR",
    "DV",
    "DW",
    "FL",
    "FR",
    "GH",
    "GL",
    "GN",
    "GR",
    "KL",
    "KN",
    "KR",
    "KV",
    "MN",
    "PF",
    "PH",
    "PL",
    "PN",
    "PR",
    "PS",
    "QU",
    "RH",
    "SC",
    "SH",
    "SK",
    "SL",
    "SM",
    "SN",
    "SP",
    "SQ",
    "ST",
    "SV",
    "SW",
    "SZ",
    "TH",
    "TR",
    "TS",
    "TW",
    "TZ",
    "VL",
    "VR",
    "WH",
    "WR",
    "ZH",
    "ZL",
    "SCH",
    "SCR",
    "SHR",
    "SPH",
    "SPL",
    "SPR",
    "STR",
    "THR",
}


# Consonant runs that a borrowed proper noun opens with. English has no
# three-consonant onset outside `_VALID_ONSETS`, but names carried into
# English do — and mangling a surname is worse than leaving one acronym
# title-cased, so these are checked as PREFIXES rather than whole runs
# ("SCH" clears "SCHM" in Schmidt, "MC" clears "MCK" in McKay).
_NAME_ONSET_PREFIXES = ("SCH", "MAC", "MC")


def _unpronounceable(letters: str) -> bool:
    """True when *letters* (upper-case) cannot open an English syllable, and so
    cannot be a word however many vowels it carries.

    The allowlist above can only ever hold the acronyms someone has already
    hit. This rule generalises for the common case: an acronym's letters are
    the initials of unrelated words, so it routinely opens with a consonant run
    no word could ("MLRA", "NRLF", "SPTF"). A word cannot — every English onset
    is one consonant or one of the clusters in `_VALID_ONSETS`.

    Deliberately narrow, in three ways, because the cost of a false positive
    (a mangled surname) is higher than the cost of a false negative (an acronym
    that needs an allowlist entry):

    * only 3-5 letters — the band where a token is ambiguous at all. Longer
      all-caps tokens are overwhelmingly words or names ("SCHNEIDER",
      "MCDONALD"), and an acronym that long usually reads as one anyway;
    * only runs of THREE or more consonants. Two is where the borrowed proper
      nouns live ("DVORAK", "SVEN", "TSANG") and an onset list is a weaker
      guarantee there than the allowlist already is;
    * never after a name-onset prefix, so the German and Gaelic families that
      genuinely do open with three consonants are left alone.

    Not a claim about pronounceable acronyms: "NASA" and "MESA" are
    indistinguishable by this test and both read as words, which is exactly
    what `_KEEP_UPPER_ACRONYMS` is still for.
    """
    if not (3 <= len(letters) <= 5):
        return False
    if letters.startswith(_NAME_ONSET_PREFIXES):
        return False
    run = ""
    for ch in letters:
        if ch in _VOWELS or ch == "Y":
            break
        run += ch
    return len(run) >= 3 and run not in _VALID_ONSETS


# Whole-token known mixed forms — checked case-insensitively before the
# heuristics so a hyphenated proper noun whose segments would misfire is emitted
# exactly. Extend as they come up.
_CASE_EXCEPTIONS = {
    "bio-rad": "Bio-Rad",
    "abx-cro": "ABX-CRO",
    "dana-farber": "Dana-Farber",
    "at&t": "AT&T",
}


def _mc_name(word: str) -> str:
    """Restore the internal capital in an "Mc" surname ("Mcintyre" → "McIntyre").
    ``word`` is already Capitalized. "Mac" is intentionally left alone — blindly
    capitalising after it mangles ordinary words ("Macron", "Macmillan")."""
    m = re.match(r"^(Mc)([a-z])(.+)$", word)
    return f"{m.group(1)}{m.group(2).upper()}{m.group(3)}" if m else word


def _shape_says_acronym(letters: str) -> bool:
    """The SHAPE half of "is this ALL-CAPS token an acronym or a word?".

    One rule, consulted by both casing paths. `smart_title_case` reaches a name
    through `_case_segment` and `normalise_output_fields` reaches the same name
    through `_case_core`, and the second runs LAST — so a token the first got
    right was being re-cased wrong on the way out. "VAMC REDDING VISN 21" left
    `smart_title_case` as "VAMC Redding VISN 21" and shipped as "Vamc Redding
    Visn 21", because only `_case_segment` carried the four-letter rule.

    Shape only: the caller asks the wordlist first. A KNOWN word is a word
    whatever its shape — "LABS" and "BANK" both end in two consonants.
    """
    if not letters:
        return False
    upper = letters.upper()
    # A four-letter token ending in two consonants: "UTSW", "VAMC", "VISN",
    # "RECG". A four-letter WORD carries a vowel in its final pair — "Ames",
    # "Sven", "Labs" — which is what separates the two without asking length
    # to decide something length cannot see.
    if len(letters) == 4 and not (set(upper[-2:]) & _VOWELS):
        return True
    # Vowel-less and short: IBM, MRI, PLLC.
    if len(letters) <= 5 and not (set(upper) & _VOWELS):
        return True
    # Vowel-bearing but unsayable: "MLRA", "NRLF".
    return _unpronounceable(upper)


# Characters that JOIN two independently-cased segments rather than sitting
# inside one word. "CALM/UCSD" is two acronyms, and casing the joined token as
# a single word lower-cased the second half — "Calm/ucsd", and "UCLA/USC" ->
# "Ucla/usc". The hyphen was already treated this way ("DANA-FARBER"); "/" is
# the same relationship written with a different character.
#
# One definition, consulted by both casing paths, for the same reason
# `_shape_says_acronym` is: `smart_title_case` reaches a name through
# `_case_segment` and `normalise_output_fields` reaches it through
# `_case_core`, and a separator handled in only one of them is a token the
# second pass re-cases wrong on the way out.
_SEGMENT_JOINERS = "-/"


def _split_on_joiners(token: str, joiners: str) -> list[str]:
    """Split *token* into segments AND the joiners between them, in order.

    The interleaved form `re.split` with a capturing group returns, so a caller
    can case the segments and rejoin without losing which separator sat where.
    """
    return re.split(f"([{re.escape(joiners)}])", token)


def _case_segment(seg: str) -> str:
    """Case one hyphen-free segment, preserving acronyms/connectors."""
    letters = re.sub(r"[^A-Za-z]", "", seg)
    upper = letters.upper()
    if not letters:
        return seg
    if seg.lower() in _TITLE_CASE_CONNECTORS:
        return seg.lower()
    if upper in _FORCE_TITLE_SHORT:
        return _mc_name(seg.capitalize())
    if upper in _KEEP_UPPER_ACRONYMS:
        return seg
    # §3 — a KNOWN word is cased as a word, whatever its length. This is the
    # half of the rule that shape cannot supply: "GAS" is three characters, so
    # every length heuristic reads it as an acronym and "SOUTHWEST GAS" ships
    # with one word title-cased and one shouting. Consulted before the length
    # rules below precisely so that length no longer decides it.
    if letters.lower() in _SHORT_ORG_WORDS:
        return _mc_name(seg.capitalize())
    # Unknown and short: keep the case the record supplied. Guessing a shape
    # for a token this function does not know is what turns "UTSW" into
    # "Utsw"; an acronym that survives unchanged costs a reviewer nothing,
    # and a mangled one costs the record its identity.
    if len(letters) <= 3:
        return seg  # short → assume acronym: IBM, MRI, LLC, USA, HCA
    if _shape_says_acronym(letters):
        return seg
    return _mc_name(seg.capitalize())


def smart_title_case(value: str | None) -> str | None:
    """Title-case an ALL-CAPS value, preserving acronyms and connectors.

    "CHEMISTRY DEPARTMENT" → "Chemistry Department"
    "SOUTH BAY HOSPITAL"   → "South Bay Hospital"      (word "Bay" cased)
    "STERLING INDUSTRY LLC" → "Sterling Industry LLC"  (acronym kept)
    "MRI DEPARTMENT"       → "MRI Department"          (acronym kept)
    "DANA-FARBER"          → "Dana-Farber"             (each hyphen segment cased)
    "MCINTYRE"             → "McIntyre"                (Mc surname preserved)

    Each hyphen-separated segment is cased independently, so the part after a
    hyphen is no longer lower-cased. Mixed-case input is returned unchanged, so
    canonical ROR / LLM names (never ALL-CAPS) are never altered.
    """
    if not value or not value.strip() or not value.isupper():
        return value
    out = []
    for w in value.split():
        key = w.lower()
        if key in _CASE_EXCEPTIONS:
            out.append(_CASE_EXCEPTIONS[key])
        elif any(ch in w for ch in _SEGMENT_JOINERS):
            out.append(
                "".join(
                    seg if (seg in _SEGMENT_JOINERS or not seg) else _case_segment(seg)
                    for seg in _split_on_joiners(w, _SEGMENT_JOINERS)
                )
            )
        else:
            out.append(_case_segment(w))
    return " ".join(out)


# Stopwords skipped when reading the initials of a name (same convention as
# search_terms.derive_acronym).
_INITIALS_STOPWORDS = {
    "of",
    "for",
    "the",
    "and",
    "in",
    "on",
    "at",
    "to",
    "a",
    "an",
    "de",
    "du",
    "des",
    "la",
    "le",
    "les",
    "&",
}


_INITIALS_WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9&\-]*")


def name_initials(name: str | None) -> str:
    """Uppercase initials of *name*'s significant (non-stopword) words.

    ``'National Institute of Standards and Technology'`` → ``'NIST'``
    ``'University of Florida'``                          → ``'UF'``
    """
    if not name:
        return ""
    out: list[str] = []
    for tok in _INITIALS_WORD_RE.findall(name):
        if tok.lower() in _INITIALS_STOPWORDS:
            continue
        if tok[0].isalpha():
            out.append(tok[0].upper())
    return "".join(out)


def acronym_matches_name(acronym: str | None, name: str | None) -> bool:
    """True when *acronym*'s letters equal the initials of *name*.

    Used to pick the CURRENT acronym from ROR's several ``acronym`` entries
    (``NIST`` matches ``National Institute of Standards and Technology``; the
    historical ``NBS`` does not).
    """
    if not acronym or not name:
        return False
    letters = "".join(ch for ch in acronym.upper() if ch.isalpha())
    return bool(letters) and letters == name_initials(name)


def seg_matches_needle(seg: str | None, needle: str | None) -> bool:
    """Match a host/subdomain segment against a token/acronym: substring, or a
    shared leading prefix of ≥3 chars in either direction ("chem" ← "chemistry").
    Shared by the department probe and the subdomain-acronym search-term rule.
    """
    seg = (seg or "").lower()
    needle = (needle or "").lower()
    if not seg or not needle:
        return False
    if needle in seg:
        return True
    return min(len(seg), len(needle)) >= 3 and (needle.startswith(seg) or seg.startswith(needle))
