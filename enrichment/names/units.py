"""Organisational units: unit-type canonicalisation, granular and lab units, unit constructions, and administrative units."""

from __future__ import annotations

import re

from enrichment.names.text_utils import expand_abbreviations
from enrichment.names.title_case import _UNIVERSITY_ACRONYMS

# Unit-type canonicalisation — maps every variant wording to the
# "X of Y" construction.  Keyed by the unit word; the tuple is
# (regex for suffix form, regex for prefix form).  Applied after
# abbreviation expansion, so "Dept" has already become "Department".
_UNIT_CANONICAL_FORMS: list[tuple[str, str]] = [
    ("Department", "of"),
    ("Division", "of"),
    ("School", "of"),
    ("Faculty", "of"),
    ("College", "of"),
    ("Institute", "of"),
    ("Center", "for"),
    ("Centre", "for"),
    ("Laboratory", "of"),
]


# Specific unit words — these name the actual organizational unit
# a person belongs to.  Parent-level words (School, College, Faculty)
# are handled separately because they usually describe the enclosing
# institution rather than the person's specific affiliation.
_SPECIFIC_UNIT_WORDS = {"Department", "Division", "Institute", "Center", "Centre", "Laboratory"}


_PARENT_UNIT_WORDS = {"School", "College", "Faculty"}


_RESEARCH_NAME_SIGNALS_RE = re.compile(
    r"\b(?:University|College|Institute|Hospital|Clinic|Research|"
    r"Medical\s+School|School\s+of|Faculty\s+of|College\s+of|"
    r"Laboratory|Observatory|Academy|"
    r"Health\s+System|Health\s+Center|Regional\s+Health|"
    r"Medical\s+Center|Cancer\s+Center|"
    r"Schule|Universit[aä]t|Université|Universidade)\b",
    re.IGNORECASE,
)


def looks_like_research_institution(name: str | None) -> bool:
    """Heuristic: does *name* read as a research institution?

    Used to route ROR-miss cases. Research-institution names that
    didn't match ROR should NOT be passed to the company canonical
    LLM (which would return a legal entity name like 'President and
    Fellows of Harvard College'). They should pass through and be
    flagged for manual review instead.
    """
    if not name or not name.strip():
        return False
    return bool(_RESEARCH_NAME_SIGNALS_RE.search(name))


# A narrower signal than the ROR-miss one above: universities, research
# institutes, colleges and academies — the org types where a department
# is genuinely expected somewhere in the name block, so its absence from
# every slot is a reportable issue.
# Clinical types (hospitals, clinics, medical/cancer centres, health
# systems) and bare labs/observatories are deliberately excluded: they
# routinely carry no department and should not raise the missing-department
# issue codes.
# ``Research`` is deliberately NOT a bare alternative here. As a standalone
# token it is an ordinary commercial-name word — "Cardinal Research GRP" is a
# company, not a research institute — and matching it raised the
# missing-department codes against exactly the org type that has no departments
# to miss. It qualifies only inside the phrases that name an institution
# ("Research Institute", "Research Center", "Research Laboratory").
#
# ``Hochschule`` is matched with an optional compound prefix so the German
# forms that carry it as a suffix ("Fachhochschule", "Musikhochschule") are
# recognised; the previous bare ``Schule`` alternative matched neither those
# nor "Hochschule" itself, since neither offers a word boundary before it.
_UNIVERSITY_OR_RESEARCH_SIGNALS_RE = re.compile(
    r"\b(?:Universit(?:y|ies)|Universit[aä]t|Université|Universidade|"
    r"[A-Za-zÄÖÜäöüß]*[Hh]ochschule|"
    r"Institut(?:e|es|s)?|Academy|College|"
    r"Medical\s+School|School\s+of|Faculty\s+of|"
    r"Research\s+(?:Institut(?:e|es)?|Cent(?:er|re)|"
    r"Laborator(?:y|ies)|Council|Foundation))\b",
    re.IGNORECASE,
)


# A university acronym is not enough on its own when the rest of the name says
# hospital: "Ronald Reagan UCLA Medical Center" and "UCSF Health" are the
# clinical enterprise, which routinely has no department. Applied only to the
# acronym path — the word regex above already decides "University of X Medical
# Center" and this does not revisit that.
_CLINICAL_SIGNALS_RE = re.compile(
    r"\b(?:Hospitals?|Clinics?|Health|Healthcare|"
    r"Med(?:ical)?\.?\s+(?:Cent(?:er|re)|Ctr))\b",
    re.IGNORECASE,
)


def looks_like_university_or_research_institute(name: str | None) -> bool:
    """Heuristic: does *name* read as a university, research institute,
    college or academy?

    Narrower than :func:`looks_like_research_institution` — it excludes
    clinical organisations (hospitals, clinics, medical/cancer centres,
    health systems) and standalone labs/observatories. Used to gate the
    missing-department issue codes so they only fire for org types where
    a department is actually expected.

    A university acronym standing as a whole word ("UCSF", "CALM/UCSD")
    counts too — see ``_UNIVERSITY_ACRONYMS`` — unless the name reads as
    the university's clinical arm ("UCSF Health", "Harbor-UCLA Medical
    Center"), which is the org type this gate exists to leave out.
    """
    if not name or not name.strip():
        return False
    if _UNIVERSITY_OR_RESEARCH_SIGNALS_RE.search(name):
        return True
    if _CLINICAL_SIGNALS_RE.search(name):
        return False
    return any(tok in _UNIVERSITY_ACRONYMS for tok in re.split(r"[^A-Z0-9]+", name.upper()))


def is_granular_unit(text: str | None) -> bool:
    """Return True when *text* names a unit that is too granular for
    UC 5 scope — labs, groups, centres, or facilities.

    UC 5 explicitly excludes these: department/division/school/college/
    faculty are the only levels a present department slot may be
    corrected to. If the LLM canonicalises 'NMR Lab' to 'NMR Facility',
    we must not overwrite — leave the original value as-is.

    Important: if the name is already an in-scope construction
    (starts with 'Department of', 'Division of', 'School of',
    'College of', or 'Faculty of'), it is NEVER granular regardless
    of what words follow in the subject. Example:
    'Department of Pathology, Immunology and Laboratory Medicine' is
    a department, not a laboratory, even though the word 'laboratory'
    appears inside it.
    """
    if not text or not text.strip():
        return False
    cleaned = (expand_abbreviations(text) or text).strip()
    lowered = cleaned.lower()

    import re as _re

    # In-scope heads are never granular, regardless of subject content.
    if _re.match(
        r"^(?:department|division|school|college|faculty)\s+(?:of|for)\s+",
        lowered,
    ):
        return False

    # Granular head constructions — the unit word is the HEAD.
    # Form 1: "X Laboratory" / "X Lab" / "X Facility" / "X Group" /
    #         "X Center" / "X Core" (unit word as suffix).
    # Form 2: "Laboratory of X" / "Center for X" / "Centre for X"
    #         (unit word as prefix, no department/division qualifier
    #         before it).
    granular_words = [
        "laboratory",
        "laboratories",
        "lab",
        "facility",
        "facilities",
        "center",
        "centre",
        "core",
    ]
    # Group is handled specially — "NMR Group" is granular, but
    # "Research Group" inside "Department of X Research Group" was
    # already filtered by the in-scope check above.
    # unit/program/programme are suffix-only (rule A-15): "Trauma
    # Research Unit", "Alpha-1 Research Program". The prefix forms
    # "Unit of X" / "Program of X" are not idiomatic and would
    # over-match common phrases.
    suffix_words = granular_words + ["group", "unit", "program", "programme"]

    for word in suffix_words:
        # Suffix form: "… X Laboratory", "… NMR Lab"
        if _re.search(rf"\b\S+\s+{word}\b\.?$", lowered):
            return True

    # Prefix form: "Laboratory of X" (only when not preceded by a
    # dept/div/etc. qualifier — handled by the early return above).
    for word in granular_words:
        if _re.match(rf"^{word}\s+(?:of|for)\s+", lowered):
            return True

    return False


# The laboratory vocabulary — the only granular units UC 13 asks a parent
# department for. A deliberate subset of `is_granular_unit`: centres, cores,
# facilities, groups, units and programmes are still granular (UC 4 / UC 5
# still refuse them as a department) but they are not sent to the lab
# resolver. "Lab" / "Lab." reach here already expanded to "Laboratory" by
# `expand_abbreviations`; "Labs" is not expanded, so it is listed itself.
# `laborat\w*` rather than the two whole words because SAP's 35-character
# field cuts the word where it falls ("Fermi National Accelerator Laborato").
# It stops short of "Labor", which is "Department of Labor", not a lab.
_LAB_WORDS = r"(?:labs?|laborat\w*)"


_IN_SCOPE_HEAD_RE = re.compile(
    r"^(?:department|division|school|college|faculty)\s+(?:of|for)\s+",
)


_LAB_SUFFIX_RE = re.compile(rf"\b\S+\s+{_LAB_WORDS}\.?$")


_LAB_PREFIX_RE = re.compile(rf"^{_LAB_WORDS}\s+(?:of|for)\s+")


def is_lab_unit(text: str | None) -> bool:
    """Return True when *text* names a laboratory — "Smith Lab",
    "NMR Labs", "Bronson Diagnostic Laboratories", "Laboratory of X".

    Same two shapes as :func:`is_granular_unit` (lab word as the last word
    after at least one other, or as the first word followed by of/for), and
    the same exemption for department-level heads: "Department of Pathology
    and Laboratory Medicine" is a department.
    """
    if not text or not text.strip():
        return False
    lowered = (expand_abbreviations(text) or text).strip().lower()
    if _IN_SCOPE_HEAD_RE.match(lowered):
        return False
    return bool(_LAB_SUFFIX_RE.search(lowered) or _LAB_PREFIX_RE.match(lowered))


def is_unit_construction(text: str | None) -> bool:
    """Return True if *text* is (or can be canonicalised into) a
    recognised academic unit construction — e.g. 'Department of X',
    'Division of X', 'School of X', 'Chemistry Department'.

    Used to reject bare subject words ('Anesthesia', 'Chemistry')
    and job-title phrases ('Professor of Anesthesia') which are NOT
    department names.
    """
    if not text or not text.strip():
        return False
    cleaned = (expand_abbreviations(text) or text).strip()

    if re.match(
        r"^(?:professor|prof|dr|doctor|lecturer|chair|dean|director)\b", cleaned, re.IGNORECASE
    ):
        return False

    unit_words = [u for u, _ in _UNIT_CANONICAL_FORMS]
    unit_alt = "|".join(unit_words)

    prefix_re = re.compile(
        rf"^(?:{unit_alt})\s+(?:of|for)\s+\S+",
        re.IGNORECASE,
    )
    suffix_re = re.compile(
        rf"^\S.*\s+(?:{unit_alt})\b\.?$",
        re.IGNORECASE,
    )
    return bool(prefix_re.match(cleaned) or suffix_re.match(cleaned))


def is_specific_unit_construction(text: str | None) -> bool:
    """Return True only if *text* is a SPECIFIC unit construction —
    i.e. Department/Division/Institute/Center/Laboratory of X.

    Rejects parent-level enclosing units like 'School of Medicine'
    or 'College of Engineering' which are almost never the answer
    to 'which department does this person work in'.
    """
    if not is_unit_construction(text):
        return False
    cleaned = (expand_abbreviations(text) or text).strip()

    # Check which unit word this construction uses
    for unit in _SPECIFIC_UNIT_WORDS:
        if re.match(rf"^{unit}\s+(?:of|for)\s+", cleaned, re.IGNORECASE):
            return True
        if re.match(rf"^\S.*\s+{unit}\b\.?$", cleaned, re.IGNORECASE):
            return True
    return False


# Unit words the name block is ORDERED on, most-senior slot first. The block
# writes the division above the department: "State Of Ohio" / "Division of
# Animal Health" / "Department of Agriculture", never the other way round.
# This is a slot-layout convention of this data, not a claim about which unit
# encloses which — it fixes where each value is written, never what it says.
# A value built on neither word is not ordered by this rule and keeps the slot
# it already has.
_ORDERED_UNIT_WORDS: tuple[str, ...] = ("Division", "Department")


def ordered_unit_word(text: str | None) -> str | None:
    """Return the unit word *text* is built on, or None.

    Both constructions count, because a slot can hold either: the canonical
    prefix form ("Division of Animal Health") and the suffix form the
    canonicaliser leaves alone on a granular unit ("Animal Health Division").
    Abbreviations are expanded first, so "Div Of Animal Health" answers
    "Division".

        "Division of Animal Health"   -> "Division"
        "Animal Health Div"           -> "Division"
        "Dept Of Agriculture"         -> "Department"
        "Ohio Veterinary Laboratory"  -> None
    """
    if not text or not text.strip():
        return None
    cleaned = (expand_abbreviations(text) or text).strip()
    for word in _ORDERED_UNIT_WORDS:
        if re.match(rf"^{word}\s+(?:of|for)\s+\S", cleaned, re.IGNORECASE):
            return word
        if re.match(rf"^\S.*\s+{word}\b\.?$", cleaned, re.IGNORECASE):
            return word
    return None


#: Unit words whose trailing form is INTERCHANGEABLE with "<Unit> of <Subject>".
#: "Chemistry Department" and "Department of Chemistry" are one unit written
#: two ways, so normalising to one of them loses nothing.
#:
#: The unit words deliberately absent — Institute, Laboratory, Center, Centre,
#: College, School — are the ones that NAME an organisation when they trail:
#: the Salk Institute is not the "Institute of Salk", and the Texas Heart
#: Institute is not the "Institute of Texas Heart". A record stating one of
#: those is stating a name, and the canonical form is the one it supplied.
#:
#: School joined them last, and for the same reason read off the corpus: a
#: trailing "School" is far more often the last word of a name than a unit
#: word after its subject. "Harvard Medical School" shipped as "School of
#: Harvard Medical" — which nobody calls it, which no registry lists, and
#: which the record still carried the `input:low` provenance of, because the
#: inversion runs in finalise as a `transform`. "Wharton School", "Stanford
#: Law School" and "London Business School" invert into the same nonsense.
#: What is given up is "Nursing School" → "School of Nursing", where the two
#: forms genuinely are interchangeable; there is no test that separates that
#: case from "Wharton School" on the text alone, and between fabricating a
#: name and leaving the record's own wording, the module's rule everywhere
#: else is to leave it. An already-canonical "School of X" is still normalised
#: by the prefix pass, which is a casing fix and not an invention.
_INVERTIBLE_UNITS: frozenset[str] = frozenset(
    {"Department", "Division", "Faculty"},
)


#: Rank of each ordered unit word — lower sits in the higher (earlier) slot.
UNIT_SLOT_RANK: dict[str, int] = {word: index for index, word in enumerate(_ORDERED_UNIT_WORDS)}


# Truncated / abbreviated department subjects that must NOT be reordered into
# a fabricated "Department of <X>" (e.g. "Biomed" → there is no "Department of
# Biomed"; the real unit is Biomedical Engineering/Sciences/etc.). When the
# subject is one of these, canonicalise_unit_name leaves the value unchanged.
# Extend this set as more truncations are observed.
_TRUNCATED_SUBJECTS = {
    "biomed",
    "anesth",
    "ortho",
    "rehab",
    "neuro",
    "cardio",
    "derm",
    "psych",
    "ophth",
    "peds",
    "gastro",
    "endo",
    "pulm",
    "rad",
}


def canonicalise_unit_name(text: str | None) -> str | None:
    """Normalise academic unit names to the 'Unit of/for Subject' form.

    Examples:
        "Chemistry Department"           → "Department of Chemistry"
        "Department of Chemistry"        → "Department of Chemistry"
        "Dept of Chemistry"              → "Department of Chemistry"
        "Radiology Dept"                 → "Department of Radiology"
        "Biology Division"               → "Division of Biology"
        "School of Medicine"             → "School of Medicine"
        "Cancer Research Center"         → "Center for Cancer Research"

    Rules:
    1. Expands abbreviations first (Dept → Department, etc.).
    2. If the text already starts with "<Unit> of/for ...", returns as-is.
    3. If the text ends with a known unit word, rewrites as
       "<Unit> <connector> <rest>".
    4. Otherwise returns the text unchanged.
    """
    if not text or not text.strip():
        return text

    cleaned = expand_abbreviations(text) or text
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" ,;.-")
    if not cleaned:
        return text

    for unit, connector in _UNIT_CANONICAL_FORMS:
        # Already canonical: "Department of X" / "Center for X"
        prefix_re = re.compile(
            rf"^{unit}\s+(?:of|for)\s+",
            re.IGNORECASE,
        )
        if prefix_re.match(cleaned):
            # Normalise the unit-word casing only
            return prefix_re.sub(f"{unit} {connector} ", cleaned, count=1)

    for unit, connector in _UNIT_CANONICAL_FORMS:
        if unit not in _INVERTIBLE_UNITS:
            # "Salk Institute", "Greenberg Laboratory", "Texas Heart
            # Institute", "Baylor College" — here the trailing word is part of
            # the organisation's NAME, and inverting it fabricates something
            # nobody calls it ("Institute of Texas Heart"). Only the unit
            # words below genuinely carry the "<Unit> of <Subject>" convention.
            # The prefix pass above still normalises an already-canonical
            # "Institute of X", which is a casing fix, not an invention.
            continue
        # Suffix form: "X Department", "X Division", ...
        suffix_re = re.compile(
            rf"^(.+?)\s+{unit}\b\.?$",
            re.IGNORECASE,
        )
        m = suffix_re.match(cleaned)
        if m:
            subject = m.group(1).strip(" ,;.-")
            if not subject:
                continue
            # Do NOT fabricate a "Department of <X>" when the subject is a
            # single truncated/abbreviated token ("Biomed Dept" → would give
            # the non-existent "Department of Biomed"). Leave the original
            # value unchanged instead. Real subjects ("Chemistry Dept" →
            # "Department of Chemistry") canonicalise normally.
            if " " not in subject and subject.lower() in _TRUNCATED_SUBJECTS:
                return text
            return f"{unit} {connector} {subject}"

    return cleaned


# Administrative / back-office units. English only (German deferred). Matched
# after stripping a leading "Office of" / "Department of" style prefix, so
# "Office of Finance" is admin but "Office of Research" is not.
#
# The test each entry has to pass: is there anything a reviewer could open to
# confirm this unit? A chemicals company has no web page, registry entry or
# institutional spelling for its accounts-payable desk or its receiving bay —
# the phrase says WHERE IN the customer the mail goes, not which unit the
# record is. Anything with a checkable existence (a named lab, a faculty, a
# product division) stays out.
_ADMIN_UNIT_TERMS = {
    # Finance / procurement back office.
    "accounts payable",
    "accounts receivable",
    "ap",
    "ar",
    # The clipped SAP spellings of the same desk. `_admin_token_stem` folds
    # "accts"→"acct", so one entry per phrase covers both plural forms.
    "acct pay",
    "acct payable",
    "acct receivable",
    "finance",
    "financial services",
    "billing",
    "invoicing",
    "invoice processing",
    "purchasing",
    "procurement",
    "controlling",
    "treasury",
    "bursar",
    "comptroller",
    "general accounting",
    "shared services",
    # Goods-in / goods-out and mail. Every site has these and none of them
    # says whose site it is. `search_terms.has_identifying_token` already
    # emptied Search Term 2 for most of them; listing them here extends the
    # same judgement to the review flags and the department-domain probe,
    # which that rule does not reach.
    "receiving",
    "shipping",
    "shipping and receiving",
    "shipping & receiving",
    "shipping/receiving",
    "stores",
    "storeroom",
    "stockroom",
    "mail",
    "mail room",
    "mailroom",
    # Undifferentiated administration. "Business Administration" and
    # "Administrative Sciences" survive: they carry a second word, so they
    # reduce to something this vocabulary does not state.
    "administration",
    "administrative",
    "admin",
}


#: Desks that are only desks WITH their generic word. "Business Office" is the
#: campus bursar; a bare "Business" is a school of business, and stripping the
#: trailing "Office" the way :func:`_admin_canonical` does would collapse the
#: two. These are matched on :func:`_admin_phrase_form` instead — prefix and
#: plurals removed, but the qualifier and the generic word both kept — so the
#: phrase has to arrive whole.
_ADMIN_UNIT_PHRASES = {
    "business office",
    "main office",
    "front office",
    "corporate office",
    "general office",
    "administrative office",
}


_ADMIN_PREFIXES = (
    "office of ",
    "department of ",
    "dept of ",
    "dept. ",
    "dept ",
    "division of ",
    "div of ",
    "div. ",
)


#: Generic organisational words that carry no meaning of their own in a unit
#: name. "Procurement" and "Procurement Services" are one desk; so are
#: "Accounts Payable" and "Accounts Payable Department". Stripped from the END
#: repeatedly, so "Billing Services Department" reduces to "billing".
_ADMIN_SUFFIX_WORDS = frozenset(
    {
        "services",
        "service",
        "department",
        "departments",
        "dept",
        "office",
        "offices",
        "team",
        "teams",
        "group",
        "unit",
        "units",
        "division",
        "div",
        "desk",
        "section",
        "center",
        "centre",
        "centres",
        "centers",
    }
)


#: Generic qualifiers that scope a desk without changing which desk it is —
#: "Central Purchasing" and "Corporate Finance" are the purchasing and finance
#: desks. Stripped from the FRONT, repeatedly.
_ADMIN_QUALIFIERS = frozenset(
    {
        "central",
        "centralised",
        "centralized",
        "corporate",
        "global",
        "regional",
        "main",
        "general",
        "shared",
        "group",
    }
)


def _admin_token_stem(token: str) -> str:
    """A token with a trailing plural "s" removed, so "accounts" and "account"
    — and "payables" and "payable" — are one word. Two-letter tokens are left
    alone: "ap" and "ar" are the abbreviations themselves."""
    if len(token) > 3 and token.endswith("s") and not token.endswith("ss"):
        return token[:-1]
    return token


def _admin_canonical(text: str) -> str:
    """*text* reduced to the words that say WHICH desk it is.

    Leading "Office of"/"Department of", leading generic qualifiers, trailing
    generic organisational words, punctuation, and plurals all removed. What
    is left is compared against :data:`_ADMIN_UNIT_TERMS` in the same reduced
    form, so the vocabulary states each desk once instead of once per spelling
    a source system happens to use.
    """
    t = text.strip().lower()
    for pref in _ADMIN_PREFIXES:
        if t.startswith(pref):
            t = t[len(pref) :].strip()
            break
    t = re.sub(r"[^a-z/& ]", " ", t)
    words = [w for w in t.split() if w]
    while len(words) > 1 and words[0] in _ADMIN_QUALIFIERS:
        words = words[1:]
    while len(words) > 1 and words[-1] in _ADMIN_SUFFIX_WORDS:
        words = words[:-1]
    return " ".join(_admin_token_stem(w) for w in words)


def _admin_phrase_form(text: str) -> str:
    """*text* normalised only as far as spelling, for :data:`_ADMIN_UNIT_PHRASES`.

    A leading "Office of"/"Department of", punctuation and plurals go; the
    leading qualifier and the trailing generic word STAY. "Business Office"
    stays "business office" here, where :func:`_admin_canonical` would reduce
    it to "business" and take a business school with it.
    """
    t = text.strip().lower()
    for pref in _ADMIN_PREFIXES:
        if t.startswith(pref):
            t = t[len(pref) :].strip()
            break
    t = re.sub(r"[^a-z/& ]", " ", t)
    return " ".join(_admin_token_stem(w) for w in t.split() if w)


#: The vocabulary in the same reduced form the input is reduced to, built once.
_ADMIN_UNIT_STEMS = frozenset(_admin_canonical(term) for term in _ADMIN_UNIT_TERMS) | {"a/p", "a/r"}


#: The whole-phrase vocabulary, in its own reduced form.
_ADMIN_UNIT_PHRASE_FORMS = frozenset(_admin_phrase_form(phrase) for phrase in _ADMIN_UNIT_PHRASES)


def is_admin_unit(text: str | None) -> bool:
    """True when *text* names an administrative / back-office desk (accounts
    payable, finance, billing, procurement, treasury, …). English only.

    Matched on the words that say WHICH desk it is: a leading "Office of",
    a leading generic qualifier, a trailing generic organisational word and a
    plural are all removed first, so the vocabulary states each desk once
    rather than once per spelling an SAP operator used.

    ``'Accounts Payable'``            → True
    ``'Accounts Payable Department'`` → True
    ``'Account Payable'``             → True
    ``'Procurement Services'``        → True
    ``'Central Purchasing'``          → True
    ``'Office of Finance'``           → True
    ``'Central Receiving'``           → True
    ``'Business Office'``             → True
    ``'Office of Research'``          → False
    ``'School of Business'``          → False
    ``'Business Administration'``     → False
    ``'Oncology Lab'``                → False

    A second vocabulary (:data:`_ADMIN_UNIT_PHRASES`) holds the desks that are
    only desks with their generic word attached, and is matched on the whole
    phrase rather than on the reduced form.
    """
    if not text or not text.strip():
        return False
    if _admin_canonical(text) in _ADMIN_UNIT_STEMS:
        return True
    return _admin_phrase_form(text) in _ADMIN_UNIT_PHRASE_FORMS


#: Unit words a record may state, mapped to the form they are completed to.
#: The KEY set is what counts as "the input carries a unit construction"; the
#: value is what gets written. Nothing here is a synonym of anything else — a
#: School is not a Department — so the completion can only ever restore the
#: word the record itself used.
_UNIT_WORD_FORMS: dict[str, str] = {
    "dept": "Department",
    "dept.": "Department",
    "department": "Department",
    "div": "Division",
    "div.": "Division",
    "division": "Division",
    "school": "School",
    "college": "College",
    "faculty": "Faculty",
    "office": "Office",
    "inst": "Institute",
    "inst.": "Institute",
    "institute": "Institute",
    "ctr": "Center",
    "center": "Center",
    "centre": "Centre",
    "lab": "Laboratory",
    "laboratory": "Laboratory",
    "program": "Program",
    "programme": "Programme",
}


#: The prepositions a unit construction uses. Read off the RECORD rather than
#: chosen: "Institute for Memory Impairments" and "Institute of Technology"
#: are both right and only the record knows which one it said.
_UNIT_PREPOSITIONS: frozenset[str] = frozenset({"of", "for"})


def _unit_tokens(text: str) -> list[str]:
    return [t for t in re.split(r"[\s,]+", str(text or "").strip()) if t]


def carries_unit_word(text: str | None) -> bool:
    """True when *text* states what KIND of unit it is."""
    return any(t.strip(".,").lower() in _UNIT_WORD_FORMS for t in _unit_tokens(text or ""))


def complete_unit_construction(
    supplied: str | None,
    proposal: str | None,
) -> str | None:
    """Give *proposal* back the unit construction *supplied* states.

    A department that arrives split across two SAP columns — "ENGINEERING Dept
    of Mechanical" / "Engineering" — is reassembled by the lanes into
    "Mechanical Engineering", which names the subject and drops the record's
    own statement that this is a *Department*. The record said "Dept of"; no
    lane is entitled to decide it did not.

    Deterministic and closed: the unit word and its preposition come from
    *supplied* and nowhere else, so this can restore only what the record
    already stated. It cannot invent one — a bare input with a bare proposal
    is returned unchanged — and it cannot change one, because the map holds no
    synonyms.

    Returns *proposal* unchanged where the rule does not apply.
    """
    prop = str(proposal or "").strip()
    sup = str(supplied or "").strip()
    if not prop or not sup:
        return proposal
    # The proposal already says what kind of thing it is.
    if carries_unit_word(prop):
        return proposal
    tokens = _unit_tokens(sup)
    for i, raw in enumerate(tokens):
        word = _UNIT_WORD_FORMS.get(raw.strip(".,").lower())
        if not word:
            continue
        nxt = tokens[i + 1].strip(".,").lower() if i + 1 < len(tokens) else ""
        # The record must state the construction as a PREFIX — "Dept of X",
        # "Inst for X". A trailing unit word states it the other way round
        # ("Baytown Refinery Lab", "Dairy Diagnostics Laboratory"), and
        # turning that into "Laboratory of Baytown Refinery" is not restoring
        # the record's construction, it is rewriting it into a different one.
        # The preposition is what marks the prefix form, and it is read off
        # the record rather than supplied — "Institute for" and "Institute of"
        # are both right and only the record knows which it said.
        if nxt not in _UNIT_PREPOSITIONS:
            continue
        return f"{word} {nxt} {prop}"
    return proposal
